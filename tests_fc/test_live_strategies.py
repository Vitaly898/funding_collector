from contextlib import closing
from copy import deepcopy
from threading import Event, Thread
import time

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


@pytest.mark.parametrize('old_in_child',[False,True])
def test_hidden_predecessor_releases_connection_after_successor_deleted(tmp_path,old_in_child):
    from tests_fc.test_supervised import KEYS
    root = tmp_path/'live'
    grant = dict(authority_id='a'*64, epoch=0)
    old = strategy('first','XMR')
    identity = old['legs'][1]['identity']
    with closing(StrategyService(root)) as app:
        if old_in_child:
            app.configure(strategy('placeholder','BTC'))
        app.configure(old)
        app.prepare(None, identity['deployment'], identity['account'], identity['api_key_index'], KEYS[1], PASSWORD)
        app.configure(strategy('second','XMR'), restart_of='first')
        with pytest.raises(Reject,match='connection_in_use'):
            app.delete_connection(identity, True, **grant)
        app.delete_strategy('second',True,**grant)
        if old_in_child:
            app.delete_strategy('placeholder',True,**grant)
    with closing(StrategyService(root)) as app:
        assert app.status()['strategies'] == []
        prior = app._runtime('first')
        prior._state = {'status':'UNKNOWN'}
        with pytest.raises(Reject,match='connection_in_use'):
            app.delete_connection(identity, True, **grant)
        prior._state = None
        assert app.delete_connection(identity,True,**grant)['connection_catalog'] == []
        with pytest.raises(Reject,match='strategy_mismatch'):
            app.launch('first',True,**grant)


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


class FillingSigner(WaitingSigner):
    """ACK and trade confirmation are separate calls, as at the venue boundary."""
    def __init__(self, vault, spec):
        super().__init__(vault, spec)
        self.orders = {}

    async def submit(self, order):
        assert order.client_id not in self.orders
        self.orders[order.client_id] = order
        return dict(status='ACK_ONLY', order_id=order.client_id)

    async def order_status(self, cid):
        return dict(status='filled', order_id=cid, filled_base=str(self.orders[cid].quantity))

    async def fills(self, oid):
        order = self.orders[oid]
        return [dict(id=oid, quantity=str(order.quantity), price=str(order.price),
                     fee='.01', fee_currency='USDC', executed_at=time.time())]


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


def test_save_restart_preserves_execution_and_restores_entire_queue(tmp_path):
    root = tmp_path / 'live'
    original = strategy('finished', 'NVDA')
    configs = [strategy('next', symbol, index) for index, symbol in enumerate(('ETH', 'NVDA'))]
    schedule = dict(cycles=4, hold_min=5, hold_max=6, pause_min=1, pause_max=2)
    for config in configs:
        policy = config['intent']['stepwise']
        del policy['buffer_bps']
        policy['pricing_rule'] = 'POINTS_V1'
        config['sizing_usd'] = dict(notional_usd='250', order_notional_usd='25')
    with closing(StrategyService(root)) as app:
        app.configure(original)
        row = app.save_restart('finished', configs, schedule, epoch=app._epoch, authority_id='test')
        card, = row['strategies']
        assert card['legs'][0]['symbol'] == 'NVDA' and not row['running']
        draft = card['restart_settings']
        assert draft['schedule'] == schedule and draft['sizing_usd'] == configs[0]['sizing_usd']
        assert [p[0]['symbol'] for p in draft['pairs']] == ['ETH', 'NVDA']
        assert not (root / 'worker' / 'orders.sqlite3').exists()
    with closing(StrategyService(root)) as app:
        assert app.status()['strategies'][0]['restart_settings'] == draft


def test_series_cycles_and_restarts_share_card_but_keep_named_history(tmp_path, monkeypatch):
    from funding_collector.live_web_service import LiveService
    root = tmp_path / 'live'
    grant = dict(authority_id='test', epoch=0)
    schedule = dict(cycles=2, hold_min=1, hold_max=1, pause_min=0, pause_max=0)
    configs = [strategy('night', symbol, index) for index, symbol in enumerate(('NVDA','ETH'))]
    for config in configs:
        policy = config['intent']['stepwise']
        del policy['buffer_bps']
        policy['pricing_rule'] = 'POINTS_V1'

    def completed(runtime, ident, *args, **kwargs):
        closing = bool(kwargs.get('exit_mode'))
        state = dict(intent=dict(runtime._config.intent, side='sell' if closing else 'buy'),
                     status='COMPLETED_CONFIRMED', phase='COMPLETE', primary_filled='.5',
                     hedge_filled='.5', residual_base='0', analytics={}, journal=[],
                     fills={k:[dict(quantity='.5',price='100',fee='.25',fee_currency='USD',executed_at=1)]
                            for k in ('primary','hedge')})
        if closing:
            runtime._state['exit'] = state
        else:
            runtime._state = state

    with closing(StrategyService(root, settlement_reader=lambda *_: '.20')) as app:
        app.configure(strategy('morning', 'ETH'))
        monkeypatch.setattr(LiveService, 'launch', completed)
        monkeypatch.setattr(LiveService, 'launch_exit', completed)
        monkeypatch.setattr(app.points_series, '_wait', lambda *_: None)
        app.launch_points('night', configs, schedule, True, restart_of='morning', **grant)
        app.points_series.thread.join(3)
        assert app.points_series.snapshot()['phase'] == 'DONE'
        card, = app.status()['strategies']
        assert (card['card_id'],card['name_id'],card['run_number'],card['points_cycle']['cycle']) == ('morning','night',2,2)
        cost = app.points_cost(card['id'])
        from decimal import Decimal
        assert cost['series']['closed'] == 2 and Decimal(cost['series']['cost']) == Decimal('1.60')
        assert cost['all_runs'] == cost['series'] and not cost['has_other_runs']
        app.configure(strategy('day', 'BTC'), restart_of=card['id'])
        latest, = app.status()['strategies']
        assert (latest['card_id'],latest['id'],latest['run_number']) == ('morning','day',3)
        history = app.trade_history()['strategies']
        assert {(r['cycle'],r['legs'][0]['symbol']) for r in history} == {(1,'NVDA'),(2,'ETH')}
        assert all((r['name_id'],r['run_number'],r['card_id']) == ('night',2,'morning') for r in history)
        app.launch_points('again', configs, schedule, True, restart_of='day', **grant)
        app.points_series.thread.join(3)
        costs = app.points_cost('again')
        assert costs['has_other_runs'] and costs['all_runs']['closed'] == 4
        assert Decimal(costs['all_runs']['cost']) == Decimal('3.20')
        app.delete_trade_history(card['id'], True)
        assert app.points_cost('again') == costs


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


@pytest.mark.parametrize('partial', [False, True])
def test_scoped_entry_decision_after_restart_respects_writer_and_market_ownership(tmp_path, monkeypatch, partial):
    from concurrent.futures import ThreadPoolExecutor
    from types import SimpleNamespace
    from threading import Barrier, RLock
    from funding_collector import stepwise_worker
    from funding_collector.strategy_archive import writers_stopped
    from tests_fc.test_live_web_service import wait_for
    from tests_fc.test_supervised import KEYS

    offset = [0]
    monkeypatch.setattr(stepwise_worker, 'time', SimpleNamespace(
        time=lambda: time.time() + offset[0], monotonic=time.monotonic))
    orders = []

    def books(spec):
        market, book, meta = snapshot(spec)
        if partial and not orders and spec.stepwise['role'] == 'hedge':
            book = sample('102', '102.02')[1]
        return market, book, meta

    class Signer(FillingSigner):
        async def submit(self, order):
            orders.append(order)
            return await super().submit(order)

    root = tmp_path/'live'
    grant = dict(authority_id='a'*64, epoch=0)
    with closing(StrategyService(root, public_reader=books, session_factory=Signer)) as app:
        app.configure(strategy('competing', 'ETH'))
        for n, key in enumerate(KEYS):
            app.setup(n, key, PASSWORD)
        raw = strategy('pair', 'ETH')
        raw['intent']['stepwise']['per_order_step'] = '.1'
        app.configure(raw)
        app.launch('pair', True, **grant)
        pair = app._runtime('pair')
        wait_for(lambda: pair.status()['state']['status'] == 'WAITING')
        assert len(orders) == (2 if partial else 0)
        offset[0] = 3601
        pair._wake.set()
        wait_for(lambda: not pair.status()['running'])
        assert pair.status()['state']['status'] == 'ENTRY_PAUSED'

    # Neither a signer nor an exchange connection is available in this process.
    with closing(StrategyService(root)) as app:
        pair = app._runtime('pair')
        with pytest.raises(Reject, match='strategy_market_in_use'):
            app.launch('competing', True, **grant)
        decision = 'accept' if partial else 'finish'
        with writers_stopped(pair.root), pytest.raises(Reject):
            app.entry_decision('pair', decision, 1, **grant)
        app._authorization_lock = RLock()
        app._authorization = lambda: False
        with pytest.raises(Reject):
            app.entry_decision('pair', decision, 1, **grant)
        app._authorization = lambda: True
        with pytest.raises(Reject):
            app.entry_decision('pair', 'finish' if partial else 'accept', 1, **grant)
        with pytest.raises((Reject, ValueError)):
            app.entry_decision('pair', decision, True, **grant)
        barrier = Barrier(2)

        def decide():
            barrier.wait(timeout=3)
            try:
                app.entry_decision('pair', decision, 1, **grant)
            except Reject:
                return False
            return True

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = [pool.submit(decide) for _ in range(2)]
            assert sorted(result.result() for result in results) == [False, True]

    with closing(StrategyService(root)) as app:
        row = app.status()['strategy_runs']['pair']['state']
        assert row['phase'] == 'COMPLETE' and row['intent']['quantity'] == '.5'
        if partial:
            from decimal import Decimal
            assert row['status'] == 'COMPLETED_CONFIRMED' and Decimal(row['accepted_quantity']) == Decimal('.1')
            assert row['analytics']['primary']['quantity'] == row['primary_filled']
            def read_funding(config, state, opened, closed):
                assert opened and not closed
                assert state['accepted_quantity'] == state['hedge_filled']
                return {'id': config.intent['id'], 'funding_usdc': '1.23'}
            monkeypatch.setattr(app._runtime('pair'), '_read_position_funding', read_funding)
            assert app.position_funding('pair') == {'id': 'pair', 'funding_usdc': '1.23'}
            with pytest.raises(Reject, match='strategy_market_in_use'):
                app._check_market_ownership(app)
        else:
            assert row['status'] == 'ENTRY_FINISHED'
            app._check_market_ownership(app)
            app.configure(strategy('renamed', 'BTC', 1), restart_of='pair')
            visible = app.status()['strategies']
            assert {s['id'] for s in visible} == {'competing', 'renamed'}
            card = next(s for s in visible if s['id'] == 'renamed')
            assert (card['card_id'], card['run_number'], card['name_id']) == ('pair', 2, 'renamed')
            previous, = app.trade_history()['strategies']
            assert previous['name_id'] == 'pair' and previous['run_number'] == 1 and previous['no_fills']
            with pytest.raises(Reject, match='strategy_mismatch'):
                app.configure(strategy('duplicate', 'ETH'), restart_of='pair')
    if not partial:
        with closing(StrategyService(root)) as app:
            assert {s['card_id'] for s in app.status()['strategies']} == {'pair','competing'}
            app.delete_strategy('renamed', True, **grant)
            assert [s['id'] for s in app.status()['strategies']] == ['competing']
            assert app.trade_history('pair')['no_fills']
