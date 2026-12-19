"""Offline browser service acceptance; synthetic execution keys only."""
import json
import time
import pytest
from funding_collector.domain import Reject, number
from funding_collector.live_web_service import LiveService
from tests_fc.test_supervised import config, PASSWORD, KEYS
from tests_fc.supervised_probe import public_reader

def test_configure_persists_and_locks_root(tmp_path):
    root=tmp_path/'private'
    s=LiveService(root)
    try:
        assert s.configure(config())['configured']
        with pytest.raises(Reject): LiveService(root)
        with pytest.raises(Reject): s.configure(dict(config(),secret='not-allowed'))
    finally: s.close()
    s=LiveService(root)
    assert s.status()['configured'] and not s.status()['checked']
    s.close()

class Session:
    def __init__(self,vault,spec):
        from tests_fc.test_live_worker import FakeVenue
        self.__dict__.update(FakeVenue(spec.identity,spec.asset_id).__dict__)
        self.vault=vault;self.alive=False;self.closed=False
    def unlock(self,password,**kwargs):self.alive=True
    def unlock_readonly(self,password,**kwargs):self.alive=True
    def close(self):self.closed=True;self.alive=False;self.authority.lock()
    async def registration(self):return True
    from tests_fc.test_live_worker import FakeVenue
    positions=FakeVenue.positions;open_orders=FakeVenue.open_orders
    submit=FakeVenue.submit;order_status=FakeVenue.order_status;fills=FakeVenue.fills

def wait_for(predicate):
    end=time.monotonic()+5
    while time.monotonic()<end:
        if predicate():return
        time.sleep(.02)
    raise AssertionError('worker timed out')

def test_check_and_real_worker_full_primary_before_one_hedge(tmp_path):
    sessions=[]
    def factory(v,s):
        session=Session(v,s);sessions.append(session);return session
    service=LiveService(tmp_path/'private',session_factory=factory,public_reader=public_reader)
    try:
        service.configure(config())
        for n,key in enumerate(KEYS):service.setup(n,key,PASSWORD)
        row=service.check([PASSWORD]*2)
        assert row['checked'] and len(row['accounts'])==2
        assert all(s.closed for s in sessions)
        assert not (service.root/'worker').exists()
        service.start([PASSWORD]*2,'ARM EXACT SCOPED ORDERS')
        wait_for(lambda:len(sessions[-2].calls)==1)
        p,h=sessions[-2:]
        from decimal import Decimal as D
        p.fraction=D('.5');time.sleep(.25);assert not h.calls
        p.fraction=D(1);p.result='filled'
        wait_for(lambda:len(h.calls)==1)
        h.fraction=D(1);h.result='filled'
        wait_for(lambda:not service.status()['running'])
        row=service.status()
        assert row['state']['status']=='COMPLETED_CONFIRMED'
        assert row['state']['residual_base']=='0.00'
        assert len(p.calls)==len(h.calls)==1
        assert not row['trading_enabled']
    finally:service.close()


def test_farming_config_opt_in_persists_scoped_authority_and_observation_only_restart(tmp_path):
    from tests_fc.test_farming import policy
    c=dict(config(),farming=policy())
    service=LiveService(tmp_path/'private')
    try:
        service.configure(c)
        assert all(spec.allow_close for spec in service._config.specs)
        assert service.status()['farming']['policy']==policy()
    finally:service.close()
    service=LiveService(tmp_path/'private')
    try:
        assert service.status()['farming']['configured']
    finally:service.close()


def test_service_runs_bounded_farming_through_actual_worker(tmp_path,monkeypatch):
    from tests_fc.test_farming import Venue,policy
    from tests_fc.test_live_worker import pair
    from funding_collector.farming import FarmingWorker
    import funding_collector.farming as module
    sessions=[];now=[1000]
    class FarmingSession(Venue):
        def __init__(self,vault,spec):
            super().__init__(pair()[len(sessions)%2]);self.vault=vault;self.alive=False;sessions.append(self)
        def unlock(self,*args,**kwargs):self.alive=True
        def close(self):self.alive=False;self.authority.lock()
        async def registration(self):return True
    monkeypatch.setattr(module,'FarmingWorker',lambda *a,**k:FarmingWorker(*a,clock=lambda:now[0],**k))
    service=LiveService(tmp_path/'private',session_factory=FarmingSession,public_reader=public_reader)
    try:
        service.configure(dict(config(),farming=policy()))
        for n,key in enumerate(KEYS):service.setup(n,key,PASSWORD)
        service.start([PASSWORD]*2,'ARM EXACT SCOPED ORDERS')
        wait_for(lambda:service.status()['state']['phase']=='HOLDING')
        now[0]=1060
        wait_for(lambda:not service.status()['running'])
        row=service.status()['state']
        assert row['status']=='DONE' and row['farming']['cycle']==1
        assert len(sessions[-2].calls)==len(sessions[-1].calls)==2
        assert row['analytics']['primary']['signed_base']=='0.00'
    finally:service.close()


def test_continue_after_restart_runs_worker_with_fresh_sessions_and_new_deadline(tmp_path, monkeypatch):
    from contextlib import closing
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event, Thread
    from types import SimpleNamespace
    from funding_collector import stepwise_worker
    from funding_collector.live_web import make_server
    from funding_collector.web_auth import initialize_owner
    from tests_fc.test_live_strategies import FillingSigner, sample, snapshot, strategy
    from tests_fc.test_live_web_http import login, request

    offset = [0]
    monkeypatch.setattr(stepwise_worker, 'time', SimpleNamespace(
        time=lambda: time.time() + offset[0], monotonic=time.monotonic))
    opened = []
    sent = []
    eligible, block_registration, checking, release = (Event() for _ in range(4))

    class Signer(FillingSigner):
        def unlock_operation(self, *args, **kwargs):
            super().unlock_operation(*args, **kwargs)
            opened.append('operation')

        def unlock_readonly(self, *args, **kwargs):
            super().unlock_readonly(*args, **kwargs)
            opened.append('readonly')

        async def registration(self):
            if block_registration.is_set():
                checking.set()
                assert release.wait(5)
            return True

        async def submit(self, order):
            sent.append(order)
            return await super().submit(order)

    def books(spec):
        market, book, meta = snapshot(spec)
        if eligible.is_set() and spec.stepwise['role'] == 'hedge':
            book = sample('102', '102.02')[1]
        return market, book, meta

    def app(path):
        return LiveService(path, session_factory=Signer, public_reader=books)

    grant = dict(authority_id='a'*64, epoch=0)
    root = tmp_path/'private'
    initialize_owner(root, 'synthetic-owner-password')
    with closing(app(root)) as service:
        service.configure(strategy('waiting', 'ETH'))
        for n, key in enumerate(KEYS):
            service.setup(n, key, PASSWORD)
        first = service.launch('waiting', True, **grant)['state']
        assert first['status'] == 'WAITING' and first['entry_attempt'] == 1
        offset[0] = 3601
        service._wake.set()
        wait_for(lambda: not service.status()['running'])
        assert service.status()['state']['status'] == 'ENTRY_PAUSED'
    offset[0] = 0
    server = make_server(root, port=0, service_factory=app)
    thread = Thread(target=server.serve_forever)
    thread.start()
    try:
        service = server.service
        paused = service.status()['state']
        assert paused['status'] == 'ENTRY_PAUSED' and paused['entry_deadline'] == first['entry_deadline']
        with pytest.raises(Reject):
            service.start([PASSWORD]*2, 'ARM EXACT SCOPED ORDERS')
        with pytest.raises(Reject):
            service.launch('waiting', True, **grant)
        cookie, csrf = login(server)

        def resume(attempt):
            body = dict(strategy_id='waiting', decision='continue', attempt=attempt)
            return request(server, '/api/live/entry-decision', 'POST', body, cookie, csrf, timeout=10)

        before = len(opened)
        assert resume(2)[0] == 409 and len(opened) == before
        block_registration.set()
        with ThreadPoolExecutor(max_workers=1) as pool:
            response = pool.submit(resume, 1)
            assert checking.wait(5)
            assert request(server, '/api/auth/logout', 'POST', {}, cookie, csrf)[0] == 200
            release.set()
            assert response.result()[0] == 401
        assert service.status()['state']['entry_attempt'] == 1
        assert opened[before:] == ['readonly']*2 and not sent
        block_registration.clear()
        before = len(opened)
        cookie, csrf = login(server)
        code, _, resumed = resume(1)
        assert code == 200, resumed
        assert opened[before:] == ['readonly']*2 + ['operation']*2
        assert resumed['running'] and resumed['state']['status'] == 'WAITING'
        assert resumed['state']['entry_attempt'] == 2
        assert resumed['state']['entry_deadline'] == pytest.approx(time.time()+3600, abs=5, rel=0)
        assert resume(1)[0] == 409
        eligible.set()
        service._wake.set()
        wait_for(lambda: not service.status()['running'])
        completed = service.status()['state']
        assert completed['status'] == 'COMPLETED_CONFIRMED' and completed['entry_attempt'] == 2
        assert [(order.kind, str(order.quantity)) for order in sent] == [('LIMIT', '0.5'), ('MARKET', '0.5')]
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        thread.join()


def test_finish_during_pause_publication_waits_for_previous_signers(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import closing
    from threading import Event
    from types import SimpleNamespace
    from funding_collector import stepwise_worker
    from tests_fc.test_live_strategies import WaitingSigner, snapshot, strategy

    draining, release, joining = Event(), Event(), Event()
    offset = [0]
    monkeypatch.setattr(stepwise_worker, 'time', SimpleNamespace(
        time=lambda: time.time() + offset[0], monotonic=time.monotonic))

    class SlowClose(WaitingSigner):
        def close(self):
            draining.set()
            release.wait(5)
            super().close()

    with closing(LiveService(tmp_path/'private', session_factory=SlowClose, public_reader=snapshot)) as service:
        service.configure(strategy('waiting', 'ETH'))
        for n, key in enumerate(KEYS):
            service.setup(n, key, PASSWORD)
        service.start([PASSWORD]*2, 'ARM EXACT SCOPED ORDERS')
        offset[0] = 3601
        service._wake.set()
        assert draining.wait(5)
        assert service.status()['state']['status'] == 'ENTRY_PAUSED'
        old_thread = service._thread
        join = old_thread.join

        def observed_join(*args, **kwargs):
            joining.set()
            return join(*args, **kwargs)

        monkeypatch.setattr(old_thread, 'join', observed_join)
        with ThreadPoolExecutor(max_workers=1) as pool:
            response = pool.submit(service.entry_decision, 'waiting', 'finish', 1,
                                   authority_id='a'*64, epoch=service._epoch)
            try:
                assert joining.wait(3)
                assert not response.done()
            finally:
                release.set()
            finished = response.result(timeout=5)
        assert finished['state']['status'] == 'ENTRY_FINISHED'
        assert not finished['running'] and not old_thread.is_alive()


def test_entry_deadline_wakes_a_worker_with_a_long_poll_interval(tmp_path, monkeypatch):
    from contextlib import closing
    from funding_collector import stepwise_worker
    from tests_fc.test_live_strategies import WaitingSigner, snapshot, strategy

    monkeypatch.setattr(stepwise_worker, 'ENTRY_WINDOW_SECONDS', .3)
    with closing(LiveService(tmp_path/'private', session_factory=WaitingSigner, public_reader=snapshot)) as service:
        service.configure(dict(strategy('waiting', 'ETH'), poll_seconds=60))
        for n, key in enumerate(KEYS):
            service.setup(n, key, PASSWORD)
        first = service.start([PASSWORD]*2, 'ARM EXACT SCOPED ORDERS')
        assert first['state']['status'] == 'WAITING'
        wait_for(lambda: not service.status()['running'])
        assert service.status()['state']['status'] == 'ENTRY_PAUSED'


@pytest.mark.parametrize('quantity', ['.5', '.25'])
def test_target_exit_survives_pre_worker_failure_and_archive(tmp_path, monkeypatch, quantity):
    from contextlib import closing
    import sqlite3
    from funding_collector import signer_session
    from funding_collector.live_strategies import StrategyService
    from funding_collector.stepwise import MODE
    from tests_fc.test_live_strategies import WaitingSigner, snapshot, strategy

    root = tmp_path/'private'
    ident = 'second'
    owner = dict(authority_id='a'*64, epoch=0)
    grants = []

    class Signer(WaitingSigner):
        def __init__(self, vault, spec):
            super().__init__(vault, spec)
            self.spec = spec
            grants.append(spec.stepwise)
            if spec.stepwise['role'] == 'primary':
                self.supports_target_exit = True

    def app():
        return StrategyService(root, session_factory=Signer, public_reader=snapshot)

    monkeypatch.setattr(signer_session, 'read_stepwise_reservations',
                        lambda spec, *, settled: [('proof', quantity)])
    raw = strategy(ident, 'BTC', 100)
    with closing(app()) as service:
        service.configure(strategy('first', 'ETH'))
        for n, key in enumerate(KEYS):
            service.setup(n, key, PASSWORD)
        service.configure(raw)
        runtime = service._runtime(ident)
        worker = runtime.root/'worker'
        worker.mkdir(mode=0o700)
        opening = dict(version=2, mode=MODE, intent=raw['intent'], scope=runtime._config.specs[0].stepwise['scope'],
                       status='COMPLETED_CONFIRMED', phase='COMPLETE', primary_filled=quantity,
                       hedge_filled=quantity, residual_base='0', journal=[], fills={'primary': [], 'hedge': []})
        if quantity == '.25':
            opening['accepted_quantity'] = quantity
        with sqlite3.connect(worker/'orders.sqlite3') as db:
            db.execute('CREATE TABLE tasks(id TEXT PRIMARY KEY, data TEXT NOT NULL)')
            db.execute('INSERT INTO tasks VALUES (?, ?)', (ident, json.dumps(opening)))
        runtime._load_observation()
        from threading import RLock
        from funding_collector import spread_exit
        authorized = True
        service._authorization = lambda: authorized
        service._authorization_lock = RLock()
        make_exit = spread_exit.exit_config
        def expire_during_setup(*args, **kwargs):
            nonlocal authorized
            result = make_exit(*args, **kwargs)
            authorized = False
            return result
        with monkeypatch.context() as mp:
            mp.setattr(spread_exit, 'exit_config', expire_during_setup)
            with pytest.raises(Reject, match='authority_revoked'):
                service.launch_exit(ident, confirmed=True, target_spread_bps='7', **owner)
        assert not grants and 'exit' not in runtime.status()['state']
        with sqlite3.connect(worker/'orders.sqlite3') as db:
            assert json.loads(db.execute('SELECT data FROM tasks').fetchone()[0]) == opening
        authorized = True
        started = time.time()
        unlock_started = []
        original = runtime._automatic_runtime
        def capture_unlock_time(*args):
            unlock_started.append(time.time())
            original(*args)
        monkeypatch.setattr(runtime, '_automatic_runtime', capture_unlock_time)
        with pytest.raises(Reject, match='exit_adapter_unsupported'):
            service.launch_exit(ident, confirmed=True, target_spread_bps='-1.5', **owner)
        result = service.status()['strategy_runs']
        assert result['first']['state'] is None
        assert result[ident]['last_error'] == 'exit_adapter_unsupported'
        pending = result[ident]['state']['exit']
        assert started + 3600 <= pending['exit_deadline'] <= unlock_started[0] + 3600
        assert not (runtime.root/'exit-worker').exists()
        assert pending['exit_target_bps'] == '-1.5'
        assert pending['remaining_primary'] == pending['remaining_hedge'] == str(number(quantity))
        assert len(grants) == 2
        for grant in grants:
            assert grant['exit_deadline'] == pending['exit_deadline']
            assert grant['exit_target_bps'] == grant['exit_spread'] == '-1.5'
            assert 'entry_basis' not in grant and 'staged_exit' not in grant
        # Cover the two crash windows during initial worker creation: before
        # creating tasks and before ExitWorker.add binds the terms to a NEW task.
        exit_folder = runtime.root/'exit-worker'
        exit_folder.mkdir(mode=0o700)
        with sqlite3.connect(exit_folder/'orders.sqlite3') as db:
            if quantity == '.25':
                db.execute('CREATE TABLE tasks(id TEXT PRIMARY KEY, data TEXT NOT NULL)')
                bare = dict(opening, intent=pending['intent'], scope=grants[0]['scope'],
                            status='NEW', phase='BASELINE', children=[], primary_filled='0', hedge_filled='0')
                db.execute('INSERT INTO tasks VALUES (?, ?)', (ident, json.dumps(bare)))
    with closing(app()) as service:
        run = service.status()['strategy_runs'][ident]
        assert not run['running'] and run['last_error'] == 'exit_adapter_unsupported'
        assert run['state']['exit']['exit_deadline'] == pending['exit_deadline']
        for replacement in ({'min_spread_bps':'-1.5'}, {'target_spread_bps':'2'}):
            with pytest.raises(Reject):
                service.launch_exit(ident, confirmed=True, **replacement, **owner)
        assert len(grants) == 2
        with pytest.raises(Reject, match='exit_adapter_unsupported'):
            service.launch_exit(ident, confirmed=True, target_spread_bps='-1.5', **owner)
        assert grants[:2] == grants[2:]
        monkeypatch.setattr(Signer, 'supports_target_exit', True, raising=False)
        run = service.launch_exit(ident, confirmed=True, target_spread_bps='-1.5', **owner)['strategy_runs'][ident]
        assert run['running'] and run['state']['exit']['status'] == 'WAITING'
        assert run['state']['exit']['exit_deadline'] == pending['exit_deadline']
        assert grants[:2] == grants[-2:]
    with closing(app()) as service:
        run = service.status()['strategy_runs'][ident]
        assert not run['running'] and run['last_error'] is None
        assert run['state']['exit']['remaining_primary'] == pending['remaining_primary']
        assert run['state']['exit']['exit_deadline'] == pending['exit_deadline']
        service.delete_strategy(ident, confirmed=True, **owner)
        service.configure(strategy('replacement', 'BTC', 100))
        assert service.status()['strategy_runs']['replacement']['state'] is None


def test_target_exit_remaining_is_exact_for_each_physical_leg_after_reload():
    state = dict(intent=dict(id='target', quantity='0.5', side='sell', stepwise={}),
                 phase='HEDGE_PENDING', status='RUNNING', residual_base='-0.1',
                 fills={'primary': [], 'hedge': []}, journal=[],
                 primary_filled='0.19999999999999999999999999999999999',
                 hedge_filled='0.09999999999999999999999999999999999',
                 exit_target_bps='-1', exit_deadline=15000, min_spread_bps='-1')
    projected = LiveService._project(state, loaded=True)
    assert projected['remaining_primary'] == '0.30000000000000000000000000000000001'
    assert projected['remaining_hedge'] == '0.40000000000000000000000000000000001'
    assert projected['exit_mode'] == 'target_spread'


@pytest.mark.parametrize('side,buy,sell', [('buy', 'primary', 'hedge'), ('sell', 'hedge', 'primary')])
def test_executed_target_exit_spread_uses_chart_direction(side, buy, sell):
    fill = dict(id='confirmed', quantity='.5', fee='0', fee_currency='USDC')
    closed = dict(intent=dict(id='target', quantity='.5', side=side), phase='COMPLETE',
                  status='COMPLETED_CONFIRMED', primary_filled='.5', hedge_filled='.5',
                  residual_base='0', min_spread_bps='1', journal=[],
                  fills={buy:[dict(fill, price='105')], sell:[dict(fill, price='100')]})
    target = LiveService._project(dict(closed, exit_target_bps='1', exit_deadline=15000), loaded=True)
    assert number(target['executed_spread_bps']) == 500
    legacy = LiveService._project(closed, loaded=True)
    assert number(legacy['executed_spread_bps']) == number(-50000) / 105
