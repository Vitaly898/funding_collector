from contextlib import closing
from copy import deepcopy
from threading import Event, Thread

import pytest

from funding_collector.domain import Reject
from funding_collector.lighter import LighterInstrument
from funding_collector.live_strategies import StrategyService
from funding_collector.operation_history import NonceHistory, account_history_root
from tests_fc.test_stepwise_entry import sample
from tests_fc.test_supervised import PASSWORD, config


def strategy(ident, symbol, offset=0):
    raw = config()
    raw.update(version=2, intent=dict(id=ident, side='buy', quantity='.5', stepwise=dict(
        mode='DN_PRIVATE_INDEPENDENT_V1', pricing_rule='HEDGE_BOUND_V1', total_target='.5',
        per_order_step='.5', maker_timeout_seconds=60, buffer_bps='50')))
    for leg in raw['legs']:
        leg['symbol'] = symbol
        leg['asset_id'] = int(leg['asset_id']) + offset
    return raw


def snapshot(spec):
    return (
        LighterInstrument(spec.symbol, spec.asset_id, spec.symbol, 'USD', 'linear_perpetual',
                          'base', 1, True, '.01', '.01', '.01', 1),
        sample('99.99', '100.01')[1],
        {},
    )


class WaitingSigner:
    def __init__(self, vault, spec):
        assert vault.identity() == spec.identity
        self.identity = spec.identity
        self.authority = spec.authority()
        self.market = snapshot(spec)[0]
        self.alive = False

    def unlock_operation(self, password, *, confirmation):
        assert password == PASSWORD
        self.alive = True

    def unlock_readonly(self, password, *, lifetime):
        assert password == PASSWORD
        self.alive = True

    def close(self):
        self.alive = False

    async def registration(self):
        return True

    async def positions(self):
        return []

    async def open_orders(self):
        return []

    async def submit(self, order):
        raise AssertionError('no entry order below threshold')


def test_shared_accounts_different_markets_run_and_stop_independently(tmp_path):
    from funding_collector.live_web import make_server
    from funding_collector.web_auth import initialize_owner
    from tests_fc.test_live_web_http import login, request

    root = tmp_path / 'live'
    root.mkdir(mode=0o700)
    initialize_owner(root, 'synthetic-owner-password')
    server = make_server(root, port=0, service_factory=lambda path: StrategyService(
        path, public_reader=snapshot, session_factory=WaitingSigner))
    thread = Thread(target=server.serve_forever)
    thread.start()
    try:
        cookie, csrf = login(server)

        def mutate(route, body, expected=200):
            code, _, result = request(server, f'/api/live/{route}', 'POST', body, cookie, csrf, timeout=10)
            assert code == expected, result
            return result

        eth = strategy('eth', 'ETH')
        eth['intent']['side'] = 'sell'
        mutate('configure', {'config': eth})
        server.service.setup(0, '02'*32, PASSWORD)
        server.service.setup(1, '01'*40, PASSWORD)
        mutate('launch', {'strategy_id': 'eth', 'positions_flat_confirmed': True})
        result = mutate('configure', {'config': strategy('btc', 'BTC', 100)})
        assert result['strategy_runs']['eth']['running']
        assert all(v['automatic_ready'] for v in result['strategy_runs']['btc']['vaults'])
        result = mutate('launch', {'strategy_id': 'btc', 'positions_flat_confirmed': True})
        assert all(run['running'] and run['state']['status'] == 'WAITING'
                   for run in result['strategy_runs'].values())
        assert (root / 'worker' / 'orders.sqlite3').exists()
        assert (root / 'live-strategies' / 'btc' / 'worker' / 'orders.sqlite3').exists()

        duplicate = deepcopy(eth)
        duplicate['intent']['id'] = 'another-eth'
        mutate('configure', {'config': duplicate})
        rejected = mutate('launch', {'strategy_id': 'another-eth', 'positions_flat_confirmed': True}, 409)
        assert rejected == {'error': 'strategy_market_in_use'}

        result = mutate('stop-strategy', {'strategy_id': 'btc'})
        assert not result['strategy_runs']['btc']['running']
        assert result['strategy_runs']['eth']['running']
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
    with closing(StrategyService(root)) as app:
        runs = app.status()['strategy_runs']
        assert set(runs) == {'eth', 'btc', 'another-eth'}
        assert not any(run['running'] for run in runs.values())
        assert runs['eth']['state']['intent']['id'] == 'eth'
        assert runs['btc']['state']['intent']['id'] == 'btc'


def test_shared_nonce_history_and_writer_lock(tmp_path):
    from funding_collector.live import Identity

    a = account_history_root(tmp_path / 'signer-0')
    b = account_history_root(tmp_path / 'live-strategies' / 'btc' / 'exit-signer-1')
    assert a == b == tmp_path
    identity = Identity(**config()['legs'][1]['identity'])
    with closing(NonceHistory(a, identity)) as left, closing(NonceHistory(b, identity)) as right:
        left.reserve('eth-order', 10)
        with pytest.raises(Reject, match='nonce reused or regressed'):
            right.reserve('btc-order', 10)
        assert right.reserve('btc-order', 11) == 11
        assert left.client_index('eth-order') != right.client_index('btc-order')
        entering, entered = Event(), Event()

        def acquire_other_writer():
            entering.set()
            with right.transaction_writer():
                entered.set()

        with left.transaction_writer():
            thread = Thread(target=acquire_other_writer)
            thread.start()
            assert entering.wait(1)
            assert not entered.wait(.05)
        thread.join(1)
        assert entered.is_set()
