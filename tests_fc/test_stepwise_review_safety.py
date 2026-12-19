"""Confirmed review regressions; synthetic identities, denied exchange transport."""
import asyncio
from dataclasses import replace
import json
import sqlite3
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from funding_collector.domain import Reject
from funding_collector.live import OrderLedger, Order
from funding_collector.signer_session import SignerSession, stepwise_budget
from funding_collector.supervised import load_config
from tests_fc.test_stepwise_entry import policy, sample, venues
from tests_fc.test_supervised import config, KEYS, PASSWORD


def parsed(tmp_path, *, side='buy', total='.2', cap='5000'):
    c = config()
    pol = policy(); pol['total_target'] = total
    c.update(version=2, intent=dict(id='review', quantity=total, side=side, stepwise=pol))
    for n, leg in enumerate(c['legs']):
        leg['max_notional'] = cap[n] if isinstance(cap, tuple) else cap
    path = tmp_path/'public.json'; path.write_text(json.dumps(c))
    return load_config(path, tmp_path/'private')


def test_versioned_empty_journal_cannot_reopen_as_v1_signer(tmp_path):
    from funding_collector.keystore import KeyStore
    from tests_fc.stepwise_probe import factory
    spec = parsed(tmp_path).specs[0]
    ledger = OrderLedger(spec.journal, spec.identity)
    ledger.bind_budget(stepwise_budget(spec), guard=lambda order: None)
    ledger.close()  # startup crash, no Worker and no reserved order
    vault = KeyStore(tmp_path/'vault'); vault.create(spec.identity, KEYS[0], PASSWORD)
    session = SignerSession(vault, replace(spec, stepwise=None), factory=factory)
    try:
        with pytest.raises(Reject):
            session.unlock(PASSWORD, confirmation='ARM EXACT SCOPED ORDERS', lifetime=30)
        with sqlite3.connect(str(spec.journal)+'/orders.sqlite3') as db:
            assert db.execute('SELECT COUNT(*) FROM orders').fetchone()[0] == 0
        assert not (tmp_path/'private'/'synthetic-sends.jsonl').exists()
        session.unlock_readonly(PASSWORD, lifetime=30)
        assert asyncio.run(session.registration()) is True
        session.close(); vault.lock()
        session = SignerSession(vault, spec, factory=factory)
        session.unlock(PASSWORD, confirmation='ARM EXACT SCOPED ORDERS', lifetime=30)
        assert session.alive  # identical guarded grant can rearm; no orders submitted
    finally:
        session.close(); vault.lock()



def test_saved_versioned_grant_needs_identical_guard_rebind(tmp_path):
    spec = parsed(tmp_path).specs[0]
    grant = stepwise_budget(spec)
    ledger = OrderLedger(spec.journal,spec.identity)
    ledger.bind_budget(grant,guard=lambda order: None);ledger.close()
    ledger = OrderLedger(spec.journal,spec.identity)
    order = Order('0x'+'10'*16,'buy',D('.2'),D('100'),D('100'),'LIMIT')
    try:
        with pytest.raises(Reject): ledger.reserve(order,1)
        with pytest.raises(Reject): ledger.bind_budget(grant)
        with pytest.raises(Reject): ledger.bind_budget(dict(grant,total_quantity='.3'),guard=lambda order:None)
        ledger.bind_budget(grant,guard=lambda order: (_ for _ in ()).throw(Reject('exact child only')))
        with pytest.raises(Reject): ledger.reserve(order,1)
        assert ledger.db.execute('SELECT COUNT(*) FROM orders').fetchone()[0]==0
    finally: ledger.close()


@pytest.mark.parametrize('side', ['buy', 'sell'])
def test_preflight_rejects_unfundable_hedge_before_custody(tmp_path, side):
    from funding_collector.supervised import validate_public
    c = parsed(tmp_path, side=side, total='.1', cap=('100', '10.15' if side=='buy' else '10.05'))
    samples = (sample(), sample('102','103',asset=0)) if side=='buy' else (sample('102','103'), sample(asset=0))
    with pytest.raises(Reject):
        validate_public(c, reader=lambda spec: samples[0 if spec.asset_id==1 else 1])
    assert not (tmp_path/'private').exists()


@pytest.mark.parametrize('side', ['buy', 'sell'])
@pytest.mark.parametrize('later', [False, True])
@pytest.mark.parametrize('limited_leg', ['primary', 'hedge'])
def test_worker_checks_both_remaining_budgets_before_maker(tmp_path, side, later, limited_leg):
    from funding_collector.stepwise_worker import StepwiseWorker
    p,h = venues()
    if side=='sell': p.sample,h.sample = sample('102','103'),sample(asset=2)
    p.authority.max_notional = h.authority.max_notional = D('100')
    limited = p if limited_leg=='primary' else h
    limited.authority.max_notional = D('15') if later else D('10.05')
    intent = dict(id='remaining', quantity='.2', side=side, stepwise=policy())
    async def run():
        with StepwiseWorker(tmp_path/'worker',p,h,snapshots=lambda:(p.sample,h.sample)) as w:
            w.add(intent);w.arm('ARM EXACT SCOPED ORDERS',lifetime=60)
            if later:
                await w.tick('remaining');p.done.add(p.calls[-1].client_id)
                await w.tick('remaining');h.done.add(h.calls[-1].client_id)
                await w.tick('remaining')
            before = len(p.calls)
            await w.tick('remaining')
            assert len(p.calls)==before, 'unfundable hedge must not leave a new maker/exposure'
            assert w.state('remaining')['status']=='ATTENTION'
    asyncio.run(run())


@pytest.mark.parametrize('change', ['hedge_budget', 'hedge_protection'])
def test_resumed_primary_rechecks_fresh_full_hedge_before_send(tmp_path, change):
    from funding_collector.stepwise_worker import StepwiseWorker
    p,h = venues();h.authority.max_notional = D('10.3') if change=='hedge_budget' else D('1000')
    intent = dict(id='resume',quantity='.2',side='buy',stepwise=policy())
    def crash(stage):
        if stage=='CHILD_PRICED': raise SystemExit()
    async def run():
        with StepwiseWorker(tmp_path/'worker',p,h,snapshots=lambda:(p.sample,h.sample),checkpoint=crash) as w:
            w.add(intent);w.arm('ARM EXACT SCOPED ORDERS',lifetime=60)
            with pytest.raises(SystemExit): await w.tick('resume')
        h.sample = sample('104','105',asset=2) if change=='hedge_budget' else sample('101.5','102.5',asset=2)
        with StepwiseWorker(tmp_path/'worker',p,h,snapshots=lambda:(p.sample,h.sample)) as w:
            w.arm('ARM EXACT SCOPED ORDERS',lifetime=60)
            state = await w.tick('resume')
            assert not p.calls and not h.calls
            assert state['status']=='ATTENTION'
    asyncio.run(run())


@pytest.mark.parametrize('status', ['ACK_ONLY', 'PENDING', 'UNKNOWN'])
def test_preflight_includes_consumed_counter_reservations(tmp_path, status):
    from funding_collector.supervised import validate_public
    from funding_collector.stepwise_worker import client_id
    c = parsed(tmp_path, cap=('100','15'))
    for n, spec in enumerate(c.specs):
        ledger = OrderLedger(spec.journal, spec.identity)
        try:
            ledger.bind_budget(stepwise_budget(spec), guard=lambda order: None)
            role = spec.stepwise['role']
            order = Order(client_id(spec.stepwise['scope'],'review',0,role), 'buy' if n==0 else 'sell', D('.1'), D('100.99' if n==0 else '102'), D('100.5' if n==0 else '102.5'), 'LIMIT' if n==0 else 'MARKET')
            ledger.reserve(order,1); ledger.status(order.client_id,status)
        finally: ledger.close()
    with pytest.raises(Reject):
        validate_public(c, reader=lambda spec: sample() if spec.asset_id==1 else sample('102','103',asset=0))



@pytest.mark.parametrize('same_attempt', [True, False])
@pytest.mark.parametrize('retry', [False, True])
def test_preflight_resume_unknown_hedge_requires_matching_worker_journal(tmp_path, same_attempt, retry):
    from contextlib import closing
    from funding_collector.stepwise import INDEPENDENT
    from funding_collector.stepwise_worker import StepwiseWorker
    from funding_collector.supervised import validate_public
    from tests_fc.test_stepwise_entry import Venue

    raw = config()
    entry_policy = policy() if retry else dict(mode=INDEPENDENT, total_target='.2', per_order_step='.1', maker_timeout_seconds=60)
    raw.update(version=2, intent=dict(id='resume', quantity='.2', side='buy', stepwise=entry_policy))
    path = tmp_path / 'public.json'
    path.write_text(json.dumps(raw))
    root = tmp_path / 'private'
    c = load_config(path, root)
    books = (sample(), sample('102', '103', asset=0))
    p, h = [Venue(spec.identity, book) for spec, book in zip(c.specs, books)]
    for venue, spec in zip((p, h), c.specs):
        venue.authority = spec.authority()
    from tests_fc.test_mvp_hedge_completion import Exchange
    hedges = Exchange(h)
    with StepwiseWorker(root/'worker', p, h, snapshots=lambda: books) as worker:
        worker.add(c.intent)
        worker.arm('ARM EXACT SCOPED ORDERS', lifetime=60)
        asyncio.run(worker.tick('resume'))
        p.done.add(p.calls[0].client_id)
        assert asyncio.run(worker.tick('resume'))['phase'] == 'HEDGE_PENDING'
        if retry:
            hedges.record(h.calls[0], 'canceled', '.06')
            asyncio.run(worker.tick('resume'))
            assert [o.quantity for o in h.calls] == [D('.1'), D('.04')]
    for spec, calls in zip(c.specs, (p.calls, h.calls)):
        with closing(OrderLedger(spec.journal, spec.identity)) as signer:
            signer.bind_budget(stepwise_budget(spec), guard=lambda _: None)
            for nonce, order in enumerate(calls, 1):
                pending = order is h.calls[-1]
                if pending and not same_attempt:
                    order = replace(order, client_id='0x' + '99' * 16)
                signer.reserve(order, nonce)
                signer.status(order.client_id, 'UNKNOWN' if pending else 'ACK_ONLY')
    reader = lambda spec: books[c.specs.index(spec)]
    if same_attempt:
        validate_public(c, reader=reader)
    else:
        with pytest.raises(Reject, match='unresolved reservation'):
            validate_public(c, reader=reader)


def test_cli_v2_unlock_refuses_before_custody_or_signers(tmp_path, monkeypatch, capsys):
    from funding_collector import supervised
    c = parsed(tmp_path)
    opened = Mock(side_effect=AssertionError('must not open custody/signers'))
    monkeypatch.setattr(supervised, 'open_sessions', opened)
    monkeypatch.setattr(supervised.sys.stdin, 'isatty', lambda: True)
    monkeypatch.setattr(supervised.sys.stderr, 'isatty', lambda: True)
    with pytest.raises(Reject, match='browser'):
        supervised.interactive(SimpleNamespace(live_action='unlock',root=tmp_path/'private'), c)
    assert supervised.main(SimpleNamespace(live_action='unlock',root=tmp_path/'private',config=tmp_path/'public.json'))==1
    assert 'browser' in capsys.readouterr().err
    opened.assert_not_called()
    assert not (tmp_path/'private').exists()


@pytest.mark.parametrize('status,phase', [('WAITING','BASELINE'),('RUNNING','PRIMARY_READY'),
                                         ('ENTRY_PAUSED','BASELINE'),('ENTRY_FINISHED','COMPLETE')])
def test_cli_status_accepts_exact_v2_observations(tmp_path, status, phase):
    from funding_collector.stepwise_worker import StepwiseWorker
    from funding_collector.supervised import status as durable_status
    p,h = venues()
    with StepwiseWorker(tmp_path/'worker',p,h,snapshots=lambda:(p.sample,h.sample)) as w:
        w.add(dict(id='status',quantity='.2',side='buy',stepwise=policy()))
        state = w.state('status');state.update(status=status,phase=phase);w._save(state)
    observation = durable_status(tmp_path)
    assert observation['tasks'][0]['status']==status
    assert observation['tasks'][0]['phase']==phase
    assert observation['tasks'][0]['mode']==policy()['mode']
    assert not observation['credentials_loaded'] and not observation['trading_enabled']


@pytest.mark.parametrize('change', [dict(status='ARBITRARY'), dict(phase='ARBITRARY'),
                                   dict(version=1,status='WAITING'), dict(mode='ARBITRARY',status='WAITING'),
                                   dict(status='WAITING',phase='PRIMARY_READY'),
                                   dict(status='ENTRY_PAUSED',phase='HEDGE_PENDING'),
                                   dict(status='ENTRY_FINISHED',phase='BASELINE')])
def test_cli_status_does_not_expand_unknown_state_allowlist(tmp_path, change):
    from funding_collector.stepwise_worker import StepwiseWorker
    from funding_collector.supervised import status as durable_status
    p,h = venues()
    with StepwiseWorker(tmp_path/'worker',p,h,snapshots=lambda:(p.sample,h.sample)) as w:
        w.add(dict(id='status',quantity='.2',side='buy',stepwise=policy()))
        state = w.state('status');state.update(change)
        w.db.execute('UPDATE tasks SET data=?',(json.dumps(state),));w.db.commit()
    with pytest.raises(Reject): durable_status(tmp_path)


@pytest.mark.parametrize('side', ['buy', 'sell'])
@pytest.mark.parametrize('reason', ['budget', 'missing_counter', 'hedge_ahead', 'wrong_child'])
def test_default_spawned_sdk_rejects_unfundable_counter_before_reserve(tmp_path, side, reason):
    from funding_collector.keystore import KeyStore
    from tests_fc.stepwise_sdk_probe import configuration, factory, reader, HL
    from funding_collector.stepwise_worker import client_id
    pair = (HL, 'lighter-core-mainnet') if side=='buy' else ('lighter-core-mainnet', HL)
    raw, keys = configuration(tmp_path, *pair)
    raw['intent']['side'] = side
    if reason=='budget': raw['legs'][1]['max_notional'] = '60.1' if side=='buy' else '60.01'
    path = tmp_path/'sdk.json';path.write_text(json.dumps(raw))
    c = load_config(path, tmp_path/'private')
    sessions = []
    try:
        for n, (spec, key) in enumerate(zip(c.specs, keys)):
            if n==1 and reason=='missing_counter': break
            vault = KeyStore(tmp_path/f'vault-{n}'); vault.create(spec.identity, key, PASSWORD)
            s = SignerSession(vault, spec, factory=factory); sessions.append(s)
            s.unlock(PASSWORD, confirmation='ARM EXACT SCOPED ORDERS', lifetime=60)
        spec = c.specs[0]
        price = D('3000.9') if side=='buy' else D('3010.01')
        reference = D('3000') if side=='buy' else D('3011')
        order = Order(client_id(spec.stepwise['scope'], 'sdk-v2', 0, 'primary'), side, D('.02'), price, reference, 'LIMIT')
        target = sessions[0]
        if reason=='hedge_ahead':
            spec = c.specs[1]; target = sessions[1]
            order = Order(client_id(spec.stepwise['scope'],'sdk-v2',0,'hedge'), 'sell' if side=='buy' else 'buy', D('.02'), D('3010' if side=='buy' else '3001'), D('3011' if side=='buy' else '3000'), 'MARKET')
        elif reason=='wrong_child':
            order = replace(order, client_id='0x'+'00'*16)
        with pytest.raises(Reject): asyncio.run(target.submit(order))
        assert not target.alive  # refusal fences authority; tests never retry it
        for s in sessions:
            with sqlite3.connect(str(s.spec.journal)+'/orders.sqlite3') as db:
                assert db.execute('SELECT COUNT(*) FROM orders').fetchone()[0]==0
    finally:
        for s in sessions: s.close(); s.vault.lock()


@pytest.mark.parametrize('side', ['buy', 'sell'])
@pytest.mark.parametrize('outcome', ['insufficient', 'exact_boundary', 'PENDING', 'UNKNOWN'])
def test_default_sdk_next_maker_uses_durable_counter_remainder(tmp_path, side, outcome):
    from funding_collector.keystore import KeyStore
    from tests_fc.stepwise_sdk_probe import configuration, factory, HL
    from funding_collector.stepwise_worker import client_id
    pair = (HL, 'lighter-core-mainnet') if side=='buy' else ('lighter-core-mainnet', HL)
    raw, keys = configuration(tmp_path, *pair)
    raw['intent']['side'] = side
    raw['legs'][1]['max_notional'] = ('120.4' if side=='buy' else '120.04') if outcome=='exact_boundary' else '100' if outcome=='insufficient' else '500'
    path = tmp_path/'sdk.json';path.write_text(json.dumps(raw))
    c = load_config(path, tmp_path/'private')
    sessions = []
    def order(step, primary):
        spec = c.specs[0 if primary else 1]
        role = 'primary' if primary else 'hedge'
        price = ('3000.9' if side=='buy' else '3010.01') if primary else ('3010' if side=='buy' else '3001')
        reference = ('3000' if side=='buy' else '3011') if primary else ('3011' if side=='buy' else '3000')
        return Order(client_id(spec.stepwise['scope'],'sdk-v2',step,role), side if primary else ('sell' if side=='buy' else 'buy'), D('.02'), D(price), D(reference), 'LIMIT' if primary else 'MARKET')
    def reconcile(session, child):
        status = asyncio.run(session.order_status(child.client_id))
        asyncio.run(session.fills(status['order_id']))
    try:
        for n, (spec,key) in enumerate(zip(c.specs,keys)):
            vault = KeyStore(tmp_path/f'vault-{n}');vault.create(spec.identity,key,PASSWORD)
            s = SignerSession(vault,spec,factory=factory);sessions.append(s)
            s.unlock(PASSWORD,confirmation='ARM EXACT SCOPED ORDERS',lifetime=60)
        asyncio.run(sessions[0].submit(order(0,True)))
        reconcile(sessions[0], order(0,True))
        asyncio.run(sessions[1].submit(order(0,False)))
        reconcile(sessions[1], order(0,False))
        if outcome in ('PENDING','UNKNOWN'):
            with sqlite3.connect(c.specs[1].journal+'/orders.sqlite3') as db:
                db.execute('UPDATE orders SET status=?',(outcome,))
        if outcome=='exact_boundary':
            asyncio.run(sessions[0].submit(order(1,True)))
            reconcile(sessions[0], order(1,True))
            asyncio.run(sessions[1].submit(order(1,False)))
        else:
            with pytest.raises(Reject): asyncio.run(sessions[0].submit(order(1,True)))
        for spec in c.specs:
            with sqlite3.connect(spec.journal+'/orders.sqlite3') as db:
                assert db.execute('SELECT COUNT(*) FROM orders').fetchone()[0]==(2 if outcome=='exact_boundary' else 1)
    finally:
        for s in sessions: s.close();s.vault.lock()
