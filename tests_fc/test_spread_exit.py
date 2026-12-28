import json
import sqlite3
import time
from decimal import Decimal
from pathlib import Path

import pytest

from funding_collector.live_web_service import LiveService
from funding_collector.signer_session import SignerSession, ACK
from tests_fc.stepwise_sdk_probe import ENT, ASTER, EXT, configuration, factory, reader
from tests_fc.test_stepwise_sdk import PASSWORD


@pytest.fixture
def settled_entry(tmp_path):
    from contextlib import closing
    from funding_collector.live import Order, OrderLedger
    from funding_collector.signer_session import StepwiseFillProof, stepwise_budget
    from funding_collector.stepwise_worker import client_id
    from funding_collector.supervised import load_config
    raw, _ = configuration(tmp_path, ENT, 'lighter-rh-mainnet')
    raw['intent']['stepwise'] = dict(mode='DN_PRIVATE_INDEPENDENT_V1', total_target='.04',
                                     per_order_step='.02', maker_timeout_seconds=60)
    path = tmp_path/'config.json'
    path.write_text(json.dumps(raw))
    config = load_config(path, tmp_path)

    def settle(quantities):
        state = dict(intent=config.intent, status='COMPLETED_CONFIRMED', fills={}, residual_base='0')
        for leg, (spec, quantity) in enumerate(zip(config.specs, quantities)):
            role = spec.stepwise['role']
            q = Decimal(quantity)
            state['fills'][role] = []
            state[role+'_filled'] = quantity
            with closing(OrderLedger(spec.journal, spec.identity)) as ledger:
                ledger.bind_budget(stepwise_budget(spec), guard=lambda _: Decimal(0))
                proof = StepwiseFillProof(spec, ledger)
                step = 0
                while q:
                    size = min(q, Decimal('.02'))
                    ident = client_id(spec.stepwise['scope'], config.intent['id'], step, role)
                    order = Order(ident, ('buy','sell')[leg], size if leg else Decimal('.02'),
                                  Decimal('100'), Decimal('100'), ('LIMIT','MARKET')[leg])
                    ledger.reserve(order, step+1)
                    fill = dict(id=ident, quantity=str(size), price=('100','101')[leg], fee='0', fee_currency='USDC')
                    proof.status(ident, dict(order_id=ident, filled_base=str(size),
                                             status='filled' if order.quantity==size else 'canceled'))
                    proof.fills(ident, [fill])
                    state['fills'][role].append(fill)
                    q -= size
                    step += 1
        return state
    return config, settle


@pytest.mark.parametrize('accepted,step', [('.01','.01'), ('.03','.02'), ('1E-8','.00000001')])
def test_exit_uses_proven_accepted_quantity_and_step(tmp_path, settled_entry, accepted, step):
    from funding_collector.spread_exit import exit_config
    from funding_collector.stepwise import validate_policy
    config, settle = settled_entry
    opening = dict(settle([accepted]*2), accepted_quantity=accepted)
    closing = exit_config(config, tmp_path, opening, '0', round_trip=True, staged_exit=True)
    assert opening['intent']['quantity'] == opening['intent']['stepwise']['total_target'] == '.04'
    assert Decimal(closing.intent['quantity']) == Decimal(accepted)
    for spec in closing.specs:
        policy = spec.stepwise['policy']
        validate_policy(policy)
        assert spec.allow_close and closing.intent['stepwise'] == policy
        assert Decimal(policy['total_target']) == Decimal(accepted)
        assert Decimal(policy['per_order_step']) == Decimal(step)
        assert spec.stepwise['entry_basis'] == dict(buy='100', difference='1')


@pytest.mark.parametrize('amounts,accepted,overrides', [
    (['.01','.02'], '.01', {'hedge_filled':'.01'}), (['.02','.01'], '.01', {'primary_filled':'.01'}),
    (['.01','.01'], '.01', {'primary_filled':'.02'}),
    (['.01','.01'], '.01', {'hedge_filled':'.02'}),
    (['.01','.01'], '.01', {'residual_base':'.01'}),
    (['0','0'], '0', {}), (['.04','.04'], '.05', {}),
    (['.04','.04'], '0', {}), (['.04','.04'], '.01', {}),
])
def test_accepted_exit_rejects_inconsistent_evidence(tmp_path, settled_entry, amounts, accepted, overrides):
    from funding_collector.domain import Reject
    from funding_collector.spread_exit import exit_config
    config, settle = settled_entry
    opening = dict(settle(amounts), accepted_quantity=accepted, **overrides)
    with pytest.raises(Reject):
        exit_config(config, tmp_path, opening, '0')


def test_resume_preserves_legacy_full_exit_intent_and_grant_decimal_spellings(tmp_path, settled_entry):
    from funding_collector.domain import Reject
    from funding_collector.spread_exit import exit_config
    config, settle = settled_entry
    opening = settle(['.04','.04'])
    legacy_policy = dict(mode='DN_PRIVATE_INDEPENDENT_V1', total_target='0.04',
                         per_order_step='.02', maker_timeout_seconds=60)
    legacy_intent = dict(id=config.intent['id'], side='sell', quantity='.04', stepwise=legacy_policy)
    opening['exit'] = dict(intent=legacy_intent)
    closing = exit_config(config, tmp_path, opening, '0', exit_ioc_retry=False)
    assert closing.intent == legacy_intent
    assert all(s.stepwise['policy'] == legacy_policy for s in closing.specs)
    opening['exit']['intent'] = dict(legacy_intent, quantity='.01')
    with pytest.raises(Reject):
        exit_config(config, tmp_path, opening, '0', exit_ioc_retry=False)


@pytest.mark.parametrize('retry', [True, False])
def test_legacy_exit_signer_bound_before_worker_recovers_only_identical_grant(tmp_path, settled_entry, retry):
    from contextlib import closing
    from funding_collector.domain import Reject
    from funding_collector.live import OrderLedger
    from funding_collector.signer_session import stepwise_budget
    from funding_collector.spread_exit import exit_config

    config, settle = settled_entry
    opening = settle(['.04', '.04'])
    old = exit_config(config, tmp_path, opening, '0', exit_ioc_retry=retry)
    spec = old.specs[0]
    with closing(OrderLedger(spec.journal, spec.identity)) as ledger:
        ledger.bind_budget(stepwise_budget(spec), guard=lambda _: Decimal(0))
    for spread, options in [('0', dict(exit_target_bps='0', exit_deadline=15000)), ('1', {}), ('0', dict(round_trip=True))]:
        with pytest.raises(Reject):
            exit_config(config, tmp_path, opening, spread, **options)
    recovered = exit_config(config, tmp_path, opening, '0')
    assert recovered.specs == old.specs


@pytest.mark.parametrize('artifact,pristine', [
    ('empty_file', True), ('scope_table', True), ('before_scope_insert', True),
    ('order_without_scope', False), ('foreign_scope', False), ('nonce_consumed', False),
    ('fill_without_budget', False), ('unknown_table', False),
])
def test_target_resume_after_interrupted_signer_database_init(tmp_path, settled_entry, artifact, pristine):
    from funding_collector.domain import Reject
    from funding_collector.spread_exit import exit_config

    config, settle = settled_entry
    opening = settle(['.04', '.04'])
    options = dict(exit_target_bps='1', exit_deadline=15000)
    original = exit_config(config, tmp_path, opening, '1', **options)
    opening['exit'] = dict(intent=original.intent, min_spread_bps='1', exit_ioc_retry=True, **options)
    folder = Path(original.specs[0].journal)
    folder.mkdir(mode=0o700)
    with sqlite3.connect(folder/'orders.sqlite3') as db:
        if artifact != 'empty_file':
            db.execute('CREATE TABLE scope (id INTEGER PRIMARY KEY CHECK(id=1), value TEXT, nonce INTEGER)')
        if artifact not in ('scope_table', 'empty_file'):
            db.execute('CREATE TABLE orders (id TEXT PRIMARY KEY, request TEXT NOT NULL, nonce INTEGER NOT NULL, status TEXT NOT NULL)')
        if artifact == 'order_without_scope':
            db.execute("INSERT INTO orders VALUES ('id','{}',1,'PENDING')")
        if artifact in ('nonce_consumed', 'foreign_scope', 'fill_without_budget'):
            scope = [] if artifact == 'foreign_scope' else original.specs[0].identity.nonce_scope
            db.execute('INSERT INTO scope VALUES (1, ?, ?)', (json.dumps(scope), 1 if artifact == 'nonce_consumed' else -1))
        if artifact == 'fill_without_budget':
            db.execute('CREATE TABLE stepwise_fills (id TEXT PRIMARY KEY, evidence TEXT NOT NULL)')
            db.execute("INSERT INTO stepwise_fills VALUES ('id', '{}')")
        if artifact == 'unknown_table':
            db.execute('CREATE TABLE foreign_ledger (id TEXT PRIMARY KEY)')
    if pristine:
        assert exit_config(config, tmp_path, opening, '1', **options).specs == original.specs
    else:
        with pytest.raises(Reject):
            exit_config(config, tmp_path, opening, '1', **options)


def test_unbound_legacy_worker_requires_both_exact_signer_budgets(tmp_path, settled_entry, monkeypatch):
    from contextlib import closing
    from funding_collector.domain import Reject
    from funding_collector.live import OrderLedger
    from funding_collector.signer_session import stepwise_budget
    from funding_collector.spread_exit import exit_config
    from funding_collector.stepwise import MODE

    config, settle = settled_entry
    opening = dict(settle(['.04']*2), version=2, mode=MODE, phase='COMPLETE', journal=[],
                   scope=config.specs[0].stepwise['scope'])
    expected = exit_config(config, tmp_path, opening, '-5', round_trip=True, staged_exit=True)
    initial = dict(version=2, mode=MODE, intent=expected.intent, scope=expected.specs[0].stepwise['scope'],
                   status='NEW', phase='BASELINE', primary_filled='0', hedge_filled='0', residual_base='0',
                   children=[], fills={'primary': [], 'hedge': []}, journal=[])
    ident = config.intent['id']
    for folder, state in [('worker', opening), ('exit-worker', initial)]:
        path = tmp_path/folder
        path.mkdir(mode=0o700)
        with sqlite3.connect(path/'orders.sqlite3') as db:
            db.execute('CREATE TABLE tasks(id TEXT PRIMARY KEY, data TEXT NOT NULL)')
            db.execute('INSERT INTO tasks VALUES (?, ?)', (ident, json.dumps(state)))
    with closing(LiveService(tmp_path)) as service:
        projected = service.status()['state']['exit']
        assert projected['legacy_exit_unbound'] is True
        assert 'exit_target_bps' not in projected and 'min_spread_bps' not in projected
        opened = []
        def capture(*args, exit_config, **kwargs):
            opened.append(exit_config)
            raise Reject('synthetic stop before worker initialization')
        monkeypatch.setattr(service, '_open', capture)
        options = dict(exit_spread='-5', round_trip=True, staged_exit=True)
        for spec in expected.specs:
            with pytest.raises(Reject):
                service.start([PASSWORD]*2, ACK, **options)
            assert not opened
            with closing(OrderLedger(spec.journal, spec.identity)) as ledger:
                ledger.bind_budget(stepwise_budget(spec), guard=lambda _: Decimal(0))
        for changed in [dict(exit_spread='-5', target_deadline=15000), dict(options, staged_exit=False),
                        dict(options, exit_spread='0'), dict(exit_spread='-5')]:
            with pytest.raises(Reject):
                service.start([PASSWORD]*2, ACK, **changed)
        assert not opened
        with pytest.raises(Reject):
            service.start([PASSWORD]*2, ACK, **options)
        assert opened == [expected]
        restored = service.status()['state']['exit']
        assert restored['min_spread_bps'] == '-5' and restored['staged_exit'] and restored['entry_basis']


@pytest.mark.parametrize('side,bid,ask,other_bid,other_ask,minimum,expected',[
    ('buy','100','101','102','103','0','100.99'),
    ('sell','99','100','98','98.5','0','99.01'),
    ('buy','100','101','100.50','101','10','100.39'),
    ('sell','99','100','99','99.50','10','99.60'),
    ('buy','100','100.01','103','104','-5','100'),
])
def test_exit_near_taker_uses_exit_threshold(side,bid,ask,other_bid,other_ask,minimum,expected):
    from funding_collector.spread_exit import candidate
    from tests_fc.test_stepwise_entry import sample
    samples=(sample(bid,ask),sample(other_bid,other_ask))
    now=max(book.observed_at for _,book,_ in samples)
    quote=candidate(samples,0,side,Decimal('.1'),now,near_taker=True,minimum=minimum)
    assert quote['primary_price']==Decimal(expected)
    assert quote['spread']>=Decimal(minimum)


@pytest.mark.parametrize('side,bid,ask,expected',[('buy','99','101','100.20'),('sell','99','101','99.90')])
def test_round_trip_accepts_only_admissible_exit_loss(side,bid,ask,expected):
    from funding_collector.spread_exit import candidate
    from tests_fc.test_stepwise_entry import sample
    # +0.30 per unit at entry, retain +0.10 (10 bps on entry buy 100).
    samples=(sample(bid,ask),sample('100','100.10'))
    quote=candidate(samples,0,side,Decimal('.1'),time.time(),near_taker=True,minimum='10',
                    entry_basis={'difference':'.30','buy':'100'})
    assert quote['primary_price']==Decimal(expected)
    assert quote['spread']==Decimal('10')


def test_staged_exit_uses_persisted_start_across_journal_rotation():
    from funding_collector.spread_exit import exit_minimum
    state = dict(min_spread_bps='0', staged_exit=True, exit_started_at=1000,
                 journal=[{'at': 1800}])
    assert [exit_minimum(state, at) for at in (1000, 1299.9, 1300, 1899.9, 1900, 2000)] == [0, 0, -5, -5, -10, -10]
    fast = dict(state, min_spread_bps='-5')
    assert [exit_minimum(fast, at) for at in (1000, 1299.9, 1300, 2000)] == [-5, -5, -10, -10]
    assert exit_minimum(dict(min_spread_bps='0'), 2000) == 0
    assert exit_minimum(dict(min_spread_bps='-3.5'), 2000) == Decimal('-3.5')


def exit_factory(spec, secret):
    bridge, snapshot = factory(spec, secret)
    if spec.stepwise and 'exit_spread' in spec.stepwise:
        partial=spec.stepwise['intent_id']=='partial-exit' and spec.identity.deployment.startswith('lighter-')
        retry=spec.stepwise['intent_id']=='retry-exit' and spec.identity.deployment==ENT
        cancelled=False
        if spec.identity.deployment.startswith('lighter-'):
            next_nonce=bridge.signer.tx_api.next_nonce
            async def carried_nonce(**kw):
                result=await next_nonce(**kw)
                result.nonce+=2+int(cancelled)
                return result
            bridge.signer.tx_api.next_nonce=carried_nonce
        if partial:
            trades=bridge.signer.order_api.trades
            inactive=bridge.signer.order_api.account_inactive_orders
            cancel=bridge.cancel_maker
            async def partial_trades(**kw):
                result=await trades(**kw)
                if kw['order_index']==1:result.trades[0].size='.01'
                return result
            async def partial_status(**kw):
                result=await inactive(**kw)
                if result.orders:
                    result.orders[0].status='canceled' if cancelled else 'open'
                    result.orders[0].filled_base_amount='.01'
                return result
            async def cancel_remainder(client_id,order_id):
                nonlocal cancelled
                assert not cancelled and str(order_id)=='1'
                await cancel(client_id,order_id)
                cancelled=True
            bridge.signer.order_api.trades=partial_trades
            bridge.signer.order_api.account_inactive_orders=partial_status
            bridge.cancel_maker=cancel_remainder
        if retry:
            original_post=bridge.info.post

            def canceled_order():
                requests=[json.loads(raw) for (raw,) in bridge.ledger.db.execute('SELECT request FROM orders ORDER BY rowid')]
                return next(((index,request) for index,request in enumerate(requests,1) if request['kind']=='MARKET'),(None,None))

            def post(route,payload):
                result=original_post(route,payload)
                order_id,request=canceled_order()
                if payload['type']=='orderStatus' and result.get('status')=='order':
                    row=result['order']
                    if row['order']['oid']==order_id:
                        row['status']='canceled'
                        row['order'].update(origSz=request['quantity'],sz=request['quantity'])
                elif payload['type']=='userFills':
                    result=[row for row in result if row['oid']!=order_id]
                return result

            bridge.info.post=post
        positions = bridge.positions
        async def carried_inventory():
            rows = await positions()
            delta = sum(Decimal(r['quantity']) for r in rows)
            selling = (spec.stepwise['side']=='sell') == (spec.stepwise['role']=='primary')
            carried = Decimal('.04') if selling else Decimal('-.04')
            if partial and cancelled:delta-=Decimal('.01')
            if retry:
                _,request=canceled_order()
                if request:
                    delta+=Decimal(request['quantity'])*(1 if request['side']=='sell' else -1)
            return [dict(symbol=spec.symbol,quantity=str(carried+delta))]
        bridge.positions = carried_inventory
    return bridge, snapshot


def switching_reader(spec):
    sample=reader(spec)
    if spec.stepwise and spec.stepwise.get('exit_spread') and spec.identity.deployment==ENT:
        db=sqlite3.connect(Path(spec.journal)/'orders.sqlite3')
        try:
            completed_first_step=2 if spec.stepwise['intent_id']=='retry-exit' else 1
            if db.execute('SELECT COUNT(*) FROM orders').fetchone()[0]==completed_first_step:
                # The first route used RH maker + Entropy taker. Remove
                # sufficient sell depth on Entropy to force roles to switch.
                book=sample[1]
                book.sides['bids']=[(book.sides['bids'][0][0], Decimal('.001'))]
        finally:db.close()
    return sample


@pytest.mark.parametrize('pair,scenario',[((ENT,'lighter-rh-mainnet'),'normal'),((ASTER,EXT),'normal'),
                                          ((ENT,'lighter-rh-mainnet'),'partial'),((ENT,'lighter-rh-mainnet'),'retry')])
def test_exit_after_two_confirmed_steps(tmp_path,pair,scenario):
    from funding_collector.spread_exit import EXIT_HEDGE_ALLOWANCE
    config,keys=configuration(tmp_path,*pair)
    config['intent']['stepwise']=dict(mode='DN_PRIVATE_INDEPENDENT_V1',total_target='.04',per_order_step='.02')
    if pair[0]==ASTER:
        config['intent']['side']='sell'
        config['intent']['stepwise'].update(maker_timeout_seconds=60,pricing_rule='HEDGE_BOUND_V1',
                                            maker_placement='near_taker',buffer_bps='3')
    if scenario!='normal':config['intent']['id']=scenario+'-exit'
    service=LiveService(tmp_path/'private',session_factory=lambda v,s:SignerSession(v,s,factory=exit_factory),public_reader=switching_reader)
    def finish():
        deadline=time.monotonic()+30
        while service.status()['running'] and time.monotonic()<deadline:time.sleep(.05)
        return service.status()['state']
    try:
        service.configure(config)
        for i,key in enumerate(keys):
            if not isinstance(key,str):key={k:str(getattr(key,k)) for k in ('api_key','stark_private_key','stark_public_key','vault')}
            service.setup(i,key,PASSWORD)
        service.start([PASSWORD]*2,ACK)
        assert finish()['status']=='COMPLETED_CONFIRMED'
        service.launch_exit(config['intent']['id'],'-100',True,authority_id='a'*64,epoch=service._epoch,round_trip=pair[0]==ASTER)
        state=finish()['exit']
        assert state['status']=='COMPLETED_CONFIRMED',state
        if pair[0]==ASTER:assert 'executed_round_trip_bps' in state
        assert Decimal(state['primary_filled'])==Decimal(state['hedge_filled'])==Decimal('.04')
        for i,side in enumerate(('sell','buy') if pair[0]==ENT else ('buy','sell')):
            with sqlite3.connect(service.root/f'exit-signer-{i}'/'orders.sqlite3') as db:
                orders=[json.loads(r[0]) for r in db.execute('SELECT request FROM orders')]
            assert len(orders)==(3 if scenario=='partial' or (scenario=='retry' and i==0) else 2)
            if scenario=='partial' and i==0:assert Decimal(orders[0]['quantity'])==Decimal('.01')
            if pair[0]==ENT and scenario!='retry':assert orders[0]['kind']!=orders[1]['kind']
            if scenario=='retry' and i==0:
                first,retry=[order for order in orders if order['kind']=='MARKET']
                assert first['client_id']!=retry['client_id'] and first['price']==retry['price']
            assert all(o['reduce_only']=='True' and o['side']==side for o in orders)
            market,book,_=reader(service._config.specs[i])
            depth_price=book.sides['asks' if side=='buy' else 'bids'][0][0]
            for order in orders:
                if order['kind']=='MARKET':
                    limit=depth_price*(1+EXIT_HEDGE_ALLOWANCE if side=='buy' else 1-EXIT_HEDGE_ALLOWANCE)
                    expected=market.protected_ioc_price(Decimal(order['quantity']),side,depth_price,limit)
                    assert Decimal(order['price'])==expected
    finally:service.close()
