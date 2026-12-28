"""Full two-signer entry and native market close, with exchange I/O replaced."""
import json
import sqlite3
import time
from dataclasses import asdict
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from funding_collector import supervised
from funding_collector.evedex import LIVE, live_market
from funding_collector.keystore import _binding
from funding_collector.live_web_service import LiveService
from funding_collector.signer_factory import evedex_snapshot, sdk_factory
from funding_collector.signer_session import ACK, SignerSession
from tests_fc.stepwise_sdk_probe import factory
from tests_fc.test_dynamic_native import dynamic_adapters
from tests_fc.test_evedex import market
from tests_fc.test_stepwise_entry import sample
from tests_fc.test_supervised import PASSWORD

CORE = 'lighter-core-mainnet'
OWNER = '0x'+'22'*20
BASE = 'SOL'


def sol_market():
    return live_market(dict(market(), id='sol-usd', name='SOLUSD', maxLeverage=20,
                            **{'from': dict(id='sol', symbol=BASE)}))


def public(root, dep):
    if dep == CORE:
        return dynamic_adapters(root, CORE, BASE, '3000', '3001')
    return SimpleNamespace(snapshot=lambda symbol: (
        sol_market(), sample('2999', '3000')[1], {}))


def reader(spec):
    source = public(spec.artifacts, spec.identity.deployment)
    if spec.identity.deployment == LIVE:
        return evedex_snapshot(source, spec)
    return source.snapshot(spec.symbol)


def pair_factory(spec, secret):
    closing = 'market_close_slot' in spec.stepwise
    sign = 1 if (spec.stepwise['side'] == 'sell') == (spec.stepwise['role'] == 'primary') else -1
    if spec.identity.deployment == CORE:
        bridge, snapshot = factory(spec, secret, public_source=public)
        if closing:
            nonce = bridge.signer.tx_api.next_nonce
            positions = bridge.positions

            async def carried_nonce(**kw):
                result = await nonce(**kw)
                result.nonce += 2
                return result

            async def carried_inventory():
                delta = sum(D(r['quantity']) for r in await positions())
                return [dict(symbol=BASE, quantity=str(sign*D('.04')+delta))]

            bridge.signer.tx_api.next_nonce = carried_nonce
            bridge.positions = carried_inventory
    else:
        bridge, snapshot = sdk_factory(spec, secret, public_factory=lambda *args: public(spec.artifacts, LIVE))
        orders = {}
        failed_reads = set()
        position = sign*D('.34') if closing else D(0)
        if closing and spec.stepwise['intent_id'] == 'short-inventory':
            position = sign*D('.03')

        def exchange(method, path, body=None):
            nonlocal position
            if path == 'user/me':
                return dict(id=spec.identity.account, wallet=OWNER, exchangeId=42, disabledPFTrading=False)
            if path == 'user/oct/delegate':
                return dict(list=[dict(delegate=spec.identity.signer)])
            if path == 'order/opened':
                return []
            if path == 'position':
                return [dict(user='42', instrument='SOLUSD', side='BUY' if position > 0 else 'SELL',
                             quantity=str(abs(position)))] if position else []
            if method == 'POST':
                assert path == ('v2/position/SOLUSD/close' if closing else 'v2/order/limit')
                assert body['signature'] and body['id'] not in orders
                if closing:
                    assert {'side', 'limitPrice', 'postOnly', 'timeInForce'}.isdisjoint(body)
                    assert body['leverage'] == 1
                size = D(body['quantity'])
                lost_ack = closing and not orders
                filled = D('.01') if lost_ack else size
                if closing and spec.stepwise['intent_id'] == 'zero-close':
                    filled = D(0)
                side = ('SELL' if position > 0 else 'BUY') if closing else body['side']
                assert not closing or abs(position) >= size
                position += filled * (1 if side == 'BUY' else -1)
                row = dict(body, user='42', type='MARKET' if closing else 'LIMIT', side=side,
                           status='CANCELLED' if filled != size else 'FILLED', unFilledQuantity=str(size-filled))
                orders[body['id']] = row
                if lost_ack:
                    raise TimeoutError('accepted but response lost')
                return row
            _, ident, *tail = path.split('/')
            row = orders[ident]
            if not closing and spec.stepwise['intent_id'] == 'read-outage' and len(orders) == 1 and path not in failed_reads:
                from funding_collector.execution_failure import VenueReadError
                failed_reads.add(path)
                raise VenueReadError('read_timeout' if tail else 'read_not_found')
            if not tail:
                return row
            assert tail == ['fill']
            if D(row['quantity']) == D(row['unFilledQuantity']):
                return []
            return [dict(id=ident, fillQuantity=str(D(row['quantity'])-D(row['unFilledQuantity'])),
                         fillPrice='3000', fee=[], createdAt='2026-12-01T10:00:00Z')]

        bridge._request = exchange
    supervised.public_snapshot = reader
    return bridge, snapshot


@pytest.mark.parametrize('slot,ident', [(0, 'native-exit'), (1, 'native-exit'), (1, 'short-inventory'),
                                       (0, 'zero-close'), (0, 'read-outage')])
def test_native_close_pair(tmp_path, slot, ident):
    creds = dict(owner=OWNER, api_key='dummy-api', oct_private_key='11'*32)
    legs, keys = [], []
    for i in range(2):
        dep = LIVE if i == slot else CORE
        key = creds if dep == LIVE else '04'*40
        identity = (_binding(dep, 'user', None, json.dumps(key)) if dep == LIVE
                    else _binding(dep, '123', 4, key))
        asset = sol_market().market_id if dep == LIVE else 77
        legs.append(dict(identity=asdict(identity), symbol=BASE, asset_id=str(asset),
                         max_quantity='.04', max_notional='500', max_slippage_bps='100'))
        keys.append(key)
    config = dict(version=2, legs=legs, lifetime=90, poll_seconds=.1,
                  intent=dict(id=ident, quantity='.04', side='buy', stepwise=dict(
                      mode='DN_PRIVATE_INDEPENDENT_V1', total_target='.04', per_order_step='.02',
                      maker_timeout_seconds=60, entry_target_bps='-50', wait_until_stopped=True)))
    service = LiveService(tmp_path/'private', public_reader=reader,
                          session_factory=lambda v,s: SignerSession(v,s,factory=pair_factory))

    def finish():
        deadline = time.monotonic()+25
        while service.status()['running'] and time.monotonic() < deadline:
            time.sleep(.05)
        return service.status()['state']

    try:
        service.configure(config)
        for i, key in enumerate(keys):
            service.setup(i, key, PASSWORD)
        service.start([PASSWORD]*2, ACK)
        opened = finish()
        assert opened['status'] == 'COMPLETED_CONFIRMED'
        if ident == 'read-outage':
            events = [entry['event'] for entry in opened['journal']]
            assert events.count('primary_read_retry') == 2
            assert events.count('primary_read_recovered') == 1
            assert events.count('write_ahead_primary') == events.count('write_ahead_hedge') == 2
            assert D(opened['primary_filled']) == D(opened['hedge_filled']) == D('.04')
        service.launch_exit(ident, confirmed=True, exit_mode='evedex_market', authority_id='a'*64, epoch=service._epoch)
        closed = finish()['exit']
        assert closed['exit_mode'] == 'evedex_market'
        assert closed['status'] == ('ATTENTION' if ident in ('short-inventory','zero-close') else 'COMPLETED_CONFIRMED'), closed
        for i in range(2):
            with sqlite3.connect(service.root/f'exit-signer-{i}'/'orders.sqlite3') as db:
                requests = [json.loads(v) for v, in db.execute('select request from orders order by rowid')]
            expected = ['.02', '.02', '.01'] if i == slot else ['.01', '.02', '.01']
            if ident == 'short-inventory':
                expected = []
            if ident == 'zero-close':
                expected = ['.02'] if i == slot else []
            assert [D(r['quantity']) for r in requests] == list(map(D, expected))
            assert all(r['reduce_only'] == 'True' and r['kind'] == 'MARKET' for r in requests)
        if ident == 'native-exit':
            assert D(closed['primary_filled']) == D(closed['hedge_filled']) == D('.04')
    finally:
        service.close()
    restored = LiveService(tmp_path/'private', public_reader=reader)
    try:
        state = restored.status()['state']['exit']
        assert not restored.status()['running']
        assert state['market_close_slot'] == slot and state['status'] == closed['status']
    finally:
        restored.close()
