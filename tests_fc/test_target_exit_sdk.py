"""Drive the web service, subprocess signers and real SDK adapters on offline books."""
import json
import sqlite3
import threading
import time
from contextlib import closing, contextmanager
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from funding_collector.live_web import make_server
from funding_collector.live_web_service import LiveService
from funding_collector.signer_session import SignerSession
from funding_collector.web_auth import initialize_owner
from tests_fc.stepwise_sdk_probe import ASTER, ENT, EXT, HL, configuration, reader
from tests_fc.test_live_web_http import login, request
from tests_fc.test_spread_exit import exit_factory
from tests_fc.test_supervised import PASSWORD


def advanced_clock(root):
    wall = time.time
    clock_file = root/'after-one-hour'
    return lambda: wall() + (3601 if clock_file.exists() else 0)


def target_exit_factory(spec, secret):
    if spec.stepwise and 'exit_target_bps' in spec.stepwise:
        # Also advance all synthetic book, proof, and SDK timestamps in this child.
        time.time = advanced_clock(Path(spec.journal).parent.parent)
    bridge, snapshot = exit_factory(spec, secret)
    if (spec.stepwise and 'exit_target_bps' in spec.stepwise
            and spec.identity.deployment == 'lighter-core-mainnet'):
        # The first closing IOC on Core executes .01 of its .02, with a terminal
        # cancellation. Its position and authenticated trades report that same fill.
        api = bridge.signer.order_api
        inactive, trades, positions = api.account_inactive_orders, api.trades, bridge.positions
        async def partial_status(**kwargs):
            result = await inactive(**kwargs)
            if result.orders:
                first = result.orders[0]
                first.status = 'canceled-too-much-slippage'
                first.filled_base_amount = '.01'
            return result
        async def partial_trades(**kwargs):
            result = await trades(**kwargs)
            if kwargs['order_index'] == 1:
                trade = result.trades[0]
                trade.size = '.01'
                trade.usd_amount = str(Decimal(trade.price)*Decimal(trade.size))
            return result
        async def actual_positions():
            rows = await positions()
            signed = Decimal(rows[0]['quantity'])
            if bridge.ledger.db.execute('SELECT 1 FROM orders LIMIT 1').fetchone():
                signed -= Decimal('.01')  # the mocked venue bought .01 less
            return [dict(symbol=spec.symbol, quantity=str(signed))]
        api.account_inactive_orders, api.trades, bridge.positions = partial_status, partial_trades, actual_positions
    if spec.stepwise and 'exit_target_bps' in spec.stepwise and spec.identity.deployment == ASTER:
        wire = bridge._transport
        send = wire.send
        async def first_market_attempts(method, url, **kwargs):
            route = urlsplit(url).path
            result = await send(method, url, **kwargs)
            if route.endswith('/order'):
                if method == 'POST' and result['orderId'] == 1:
                    raise TimeoutError('synthetic lost ACK after venue received IOC')
                if method == 'GET' and result['orderId'] <= 2:
                    result.update(status='EXPIRED', executedQty='0' if result['orderId'] == 1 else '.01')
            elif route.endswith('/userTrades'):
                if result[0]['orderId'] == 1:
                    return []
                if result[0]['orderId'] == 2:
                    result[0]['qty'] = '.01'
            elif route.endswith('/positionRisk') and wire.orders:
                # The transport normally assumes every request filled in full.
                unfilled = Decimal('.02') + (Decimal('.01') if len(wire.orders) >= 2 else 0)
                result[0]['positionAmt'] = str(Decimal(result[0]['positionAmt'])-unfilled)
            return result
        wire.send = first_market_attempts
    return bridge, snapshot


def stopped(service):
    until = time.monotonic() + 25
    while service.status()['running'] and time.monotonic() < until:
        time.sleep(.05)
    assert not service.status()['running'], service.status()['state']
    return service.status()['state']


def test_points_round_trip_with_scoped_signers(tmp_path, monkeypatch):
    from funding_collector.live_strategies import StrategyService
    raw, keys = configuration(tmp_path, HL, 'lighter-core-mainnet')
    raw['intent']['stepwise'] = dict(mode='DN_PRIVATE_INDEPENDENT_V1', pricing_rule='POINTS_V1',
                                    total_target='.04', per_order_step='.02', maker_timeout_seconds=60)
    root = tmp_path/'private'
    service = StrategyService(root, public_reader=reader,
                          session_factory=lambda v, s: SignerSession(v, s, factory=exit_factory))
    try:
        service.configure(raw)
        for n, key in enumerate(keys):
            service.setup(n, key, PASSWORD)
        monkeypatch.setattr(service.points_series, '_wait', lambda phase, lo, hi: None)
        service.launch_points('test-series', [raw], dict(cycles=1, hold_min=1, hold_max=2, pause_min=0, pause_max=0),
                              positions_flat_confirmed=True, authority_id='1'*64, epoch=service._epoch)
        service.points_series.thread.join(45)
        result = service.status()
        series = result['points_series']
        assert series['phase'] == 'DONE', result['strategy_runs']
        exit_state = result['strategy_runs'][series['strategy_id']]['state']['exit']
        assert exit_state['status'] == 'COMPLETED_CONFIRMED'
        assert exit_state['exit_mode'] == 'points' and 'exit_deadline' not in exit_state
        for i, kind in enumerate(('LIMIT', 'MARKET')):
            path = root/'live-strategies'/series['strategy_id']/f'exit-signer-{i}'/'orders.sqlite3'
            with closing(sqlite3.connect(path)) as db:
                orders = [json.loads(row[0]) for row in db.execute('SELECT request FROM orders')]
            assert len(orders) == 2
            assert all(o['kind'] == kind and o['reduce_only'] == 'True' for o in orders)
    finally:
        service.close()


@pytest.mark.parametrize('pair,after_hour', [
    ((HL, 'lighter-core-mainnet'), True), ((ENT, 'lighter-rh-mainnet'), False),
    ((ASTER, EXT), True),
])
def test_target_exit_through_sdk_routes(tmp_path, monkeypatch, pair, after_hour):
    raw, keys = configuration(tmp_path, *pair)
    raw['intent']['side'] = 'sell' if pair[0] == ASTER else 'buy'
    raw['intent']['stepwise'] = dict(mode='DN_PRIVATE_INDEPENDENT_V1',
                                    total_target='.04', per_order_step='.02', maker_timeout_seconds=60)
    root = tmp_path/'private'
    initialize_owner(root, 'synthetic-owner-password')
    ident = raw['intent']['id']
    target = '-9900' if after_hour else '9900'

    @contextmanager
    def app():
        def service_factory(path):
            return LiveService(path, public_reader=reader,
                               session_factory=lambda v, s: SignerSession(v, s, factory=target_exit_factory))
        with make_server(root, port=0, service_factory=service_factory) as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                cookie, csrf = login(server)
                def launch():
                    body = dict(strategy_id=ident, confirmed=True, target_spread_bps=target)
                    status, _, result = request(server, '/api/live/launch-exit', 'POST', body, cookie, csrf, timeout=30)
                    assert status == 200, result
                    return result['state']['exit']
                yield server.service, launch
            finally:
                server.shutdown()
                thread.join()

    monkeypatch.setattr(time, 'time', advanced_clock(tmp_path))
    with app() as (service, launch):
        service.configure(raw)
        for n,key in enumerate(keys):
            if not isinstance(key,str):
                key = {k:str(getattr(key,k)) for k in ('api_key','stark_private_key','stark_public_key','vault')}
            service.setup(n,key,PASSWORD)
        service.start([PASSWORD]*2,'ARM EXACT SCOPED ORDERS')
        assert stopped(service)['status'] == 'COMPLETED_CONFIRMED'
        start = time.time()
        state = launch()
        assert start + 3600 <= state['exit_deadline'] <= time.time()+3600
        assert state['exit_target_bps'] == target
        if after_hour:
            assert state['status'] == 'WAITING'
        else:
            assert stopped(service)['exit']['status'] == 'COMPLETED_CONFIRMED'
    if after_hour:
        (tmp_path/'after-one-hour').touch()
        with app() as (service, launch):
            assert launch()['exit_deadline'] == state['exit_deadline']
            exit_state = stopped(service)['exit']
            assert exit_state['status'] == 'COMPLETED_CONFIRMED', exit_state
            assert all(Decimal(exit_state[k]) == Decimal('.04') for k in ('primary_filled','hedge_filled'))
    requests = []
    for n in range(2):
        with closing(sqlite3.connect(root/f'exit-signer-{n}'/'orders.sqlite3')) as db:
            leg = [json.loads(row[0]) for row in db.execute('SELECT request FROM orders ORDER BY rowid')]
        assert all(o['reduce_only'] == 'True' for o in leg)
        assert len({o['client_id'] for o in leg}) == len(leg)
        requests.append(leg)
    kinds = {o['kind'] for leg in requests for o in leg}
    assert kinds == ({'MARKET'} if after_hour else {'LIMIT', 'MARKET'})
    if pair[0] == HL:
        assert [Decimal(o['quantity']) for o in requests[1]] == [Decimal('.02'),Decimal('.01'),Decimal('.02')]
    if pair[0] == ASTER:
        assert [Decimal(o['quantity']) for o in requests[0]] == list(map(Decimal,['.02','.02','.02','.01']))
        assert [Decimal(o['quantity']) for o in requests[1]] == list(map(Decimal,['.01','.02','.01']))
