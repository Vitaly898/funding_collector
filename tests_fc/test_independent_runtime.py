"""Operator-responsibility operations; synthetic local execution only."""
from decimal import Decimal as D
import json
import pytest
from funding_collector.domain import Reject
from tests_fc.test_supervised import config, PASSWORD, KEYS

MODE='DN_PRIVATE_INDEPENDENT_V1'

def independent_config(ident='independent', total='10.1', step='.1'):
    raw=config()
    raw['version']=2
    raw['intent']=dict(id=ident,quantity=total,side='buy',stepwise=dict(mode=MODE,total_target=total,per_order_step=step))
    return raw


def test_configuration_has_explicit_fee_independent_policy_and_lazy_plan(tmp_path):
    from funding_collector.supervised import load_config
    from funding_collector.stepwise import quantities
    raw=independent_config(total='1000000',step='.1')
    path=tmp_path/'config.json';path.write_text(json.dumps(raw))
    resolved=load_config(path,tmp_path)
    assert resolved.auto_cost is None
    assert resolved.intent['stepwise']['mode']==MODE
    assert 'maker_fee_bps' not in resolved.intent['stepwise']
    plan=quantities(resolved.intent['stepwise'],())
    assert not isinstance(plan,list)
    assert len(plan)==10000000 and plan[0]==D('.1') and plan[-1]==D('.1')
    assert all(s.stepwise['policy']==resolved.intent['stepwise'] for s in resolved.specs)
    assert all(s.authority().independent for s in resolved.specs)


def test_real_service_ignores_fees_existing_inventory_and_shallow_entry_depth(tmp_path):
    import time
    from funding_collector.live_web_service import LiveService
    from tests_fc.test_stepwise_entry import Venue, sample
    from tests_fc.test_live_web_service import wait_for
    sessions=[]
    def reader(spec):
        row=sample('99','100',depth='.01',asset=spec.asset_id) if spec.identity.deployment=='hyperliquid-mainnet-native' else sample('101','102',depth='.01',asset=spec.asset_id)
        if spec.identity.deployment=='hyperliquid-mainnet-native':
            row[1].observed_at=0  # Legacy entry; the executable hedge book is fresh.
        return row
    class Private(Venue):
        def __init__(self,vault,spec):
            super().__init__(spec.identity,reader(spec))
            self.spec=spec;self.authority=spec.authority();self.vault=vault;self.alive=False
            sessions.append(self)
        def unlock(self,*a,**k):self.alive=True
        unlock_readonly=unlock
        unlock_operation=unlock
        def close(self):self.alive=False;self.authority.lock()
        async def registration(self):return True
        async def account_fees(self):raise AssertionError('fee reader forbidden')
        async def positions(self):return [dict(symbol='ETH',quantity='42'),dict(symbol='OTHER',quantity='5')]
        async def open_orders(self):return [dict(foreign=True)]
        async def cancel_maker(self, cid):
            assert cid == self.calls[-1].client_id
            return True  # maker fills in the cancellation race below
        async def fills(self,ident):
            rows=await super().fills(ident)
            if ident in self.partial:
                order=next(o for o in self.calls if o.client_id==ident)
                rows=[dict(id=ident+'-first',quantity=str(order.quantity/2),price=str(order.price),fee='.01',fee_currency='USDC')]
                if ident in self.done:rows.append(dict(rows[0],id=ident+'-last'))
            return rows
    s=LiveService(tmp_path/'private',session_factory=Private,public_reader=reader)
    try:
        s.configure(independent_config(total='.2'))
        for n,key in enumerate(KEYS):s.setup(n,key,PASSWORD)
        with pytest.raises(Reject):s.launch('independent',False,authority_id='a'*64,epoch=s._epoch)
        checked=s.check([PASSWORD]*2)
        assert checked['checked'] and checked['entry_cost_policy']['state']=='UNAVAILABLE'
        assert s.launch('independent',True,authority_id='a'*64,epoch=s._epoch)['running']
        p,h=sessions[-2:]
        wait_for(lambda:len(p.calls)==1)
        assert p.calls[0].price==D('99.9') and not h.calls
        assert s.status()['state']['primary_filled']=='0'
        p.partial[p.calls[0].client_id]=D('.5');time.sleep(.25)
        assert not h.calls
        for index in range(2):
            p.done.add(p.calls[index].client_id)
            wait_for(lambda:len(h.calls)==index+1)
            assert h.calls[index].quantity==D('.1') and h.calls[index].price==D('101')
            if index==0:
                time.sleep(.25);assert len(p.calls)==1
            h.done.add(h.calls[index].client_id)
            if index==0:wait_for(lambda:len(p.calls)==2)
        wait_for(lambda:not s.status()['running'])
        state=s.status()['state']
        assert state['status']=='COMPLETED_CONFIRMED' and D(state['primary_filled'])==D('.2')
        assert D(state['hedge_filled'])==D('.2') and D(state['residual_base'])==0
        assert len(p.calls)==len(h.calls)==2
    finally:s.close()


@pytest.mark.parametrize('pair',[('hyperliquid-mainnet-native','lighter-core-mainnet'),('hyperliquid-mainnet-native','lighter-rh-mainnet'),('entropy-mainnet-io','aster-mainnet'),('hyperliquid-mainnet-native','extended-mainnet-starknet')])
def test_actual_sdk_child_rpc_new_policy_never_reads_account_fees(tmp_path,pair):
    import time
    from funding_collector.live_web_service import LiveService
    from funding_collector.signer_session import SignerSession
    from tests_fc.stepwise_sdk_probe import configuration,reader,HL
    raw,keys=configuration(tmp_path,*pair)
    raw['intent']['stepwise']=dict(mode=MODE,total_target='.04',per_order_step='.02')
    service=LiveService(tmp_path/'private',session_factory=lambda v,s:SignerSession(v,s,factory=independent_sdk_factory),public_reader=reader)
    try:
        service.configure(raw)
        for n,key in enumerate(keys):
            if not isinstance(key,str):key={name:str(getattr(key,name)) for name in ('api_key','stark_private_key','stark_public_key','vault')}
            service.setup(n,key,PASSWORD)
        assert service.check([PASSWORD]*2)['checked']
        service.launch(raw['intent']['id'],True,authority_id='a'*64,epoch=service._epoch)
        deadline=time.monotonic()+30
        while service.status()['running'] and time.monotonic()<deadline:time.sleep(.05)
        state=service.status()['state']
        assert state and state['status']=='COMPLETED_CONFIRMED',state
        assert D(state['primary_filled'])==D('.04') and D(state['hedge_filled'])==D('.04')
    finally:service.close()


def independent_sdk_factory(spec,secret):
    import tests_fc.stepwise_sdk_probe as probe
    original=probe.ExtendedHTTP
    class NoFeesHTTP(original):
        def request(self,method,url,**kw):
            if url.endswith('/user/fees'):raise AssertionError('no fee endpoint')
            return super().request(method,url,**kw)
    probe.ExtendedHTTP=NoFeesHTTP
    from tests_fc.stepwise_sdk_probe import factory
    bridge,snapshot=factory(spec,secret)
    async def forbidden():raise AssertionError('account fees must not be called')
    bridge.account_fees=forbidden
    from funding_collector import supervised
    def no_paired_recheck(*args):raise AssertionError('no redundant paired public recheck in signer')
    supervised.public_snapshot=no_paired_recheck
    # App limits must not reject an approved step or require near-mid references.
    bridge.authority.max_notional=D('1')
    return bridge,snapshot


def test_operation_has_no_worker_signer_or_vault_lifetime_cap(tmp_path,monkeypatch):
    import time
    from funding_collector.live_web_service import LiveService
    from funding_collector.signer_session import SignerSession
    from tests_fc.stepwise_sdk_probe import configuration,reader,HL
    raw,keys=configuration(tmp_path,HL,'lighter-core-mainnet')
    raw['intent']['stepwise']=dict(mode=MODE,total_target='.04',per_order_step='.02')
    sessions=[]
    def factory(v,s):
        item=SignerSession(v,s,factory=clock_shift_sdk_factory);sessions.append(item);return item
    service=LiveService(tmp_path/'private',session_factory=factory,public_reader=reader)
    try:
        service.configure(raw)
        for n,key in enumerate(keys):
            if not isinstance(key,str):key={name:str(getattr(key,name)) for name in ('api_key','stark_private_key','stark_public_key','vault')}
            service.setup(n,key,PASSWORD)
        service.launch(raw['intent']['id'],True,authority_id='a'*64,epoch=service._epoch)
        assert service._timer is None
        assert all(s._timer is None and s.authority._until is None for s in sessions[-2:])
        deadline=time.monotonic()+30
        while service.status()['running'] and time.monotonic()<deadline:time.sleep(.05)
        state=service.status()['state']
        assert state and state['status']=='COMPLETED_CONFIRMED',state
        assert all(not s.alive and not s.vault.unlocked for s in sessions)
    finally:service.close()


def clock_shift_sdk_factory(spec,secret):
    bridge,snapshot=independent_sdk_factory(spec,secret)
    submit=bridge.submit
    async def shifted(order):
        result=await submit(order)
        import time
        original=time.monotonic
        time.monotonic=lambda:original()+2000
        return result
    bridge.submit=shifted
    return bridge,snapshot


@pytest.mark.parametrize('old_id',['old-completed','old-unknown'])
def test_actual_sdk_sequential_operations_preserve_nonce_and_wire_ids(tmp_path,old_id):
    import time,sqlite3
    from funding_collector.live_web_service import LiveService
    from funding_collector.signer_session import SignerSession
    from tests_fc.stepwise_sdk_probe import configuration,reader,HL
    raw,keys=configuration(tmp_path,HL,'lighter-core-mainnet')
    raw['intent']['id']=old_id
    raw['intent']['stepwise']=dict(mode=MODE,total_target='.04',per_order_step='.02')
    service=LiveService(tmp_path/'private',session_factory=lambda v,s:SignerSession(v,s,factory=sequential_sdk_factory),public_reader=reader)
    def finish():
        deadline=time.monotonic()+30
        while service.status()['running'] and time.monotonic()<deadline:time.sleep(.05)
        assert not service.status()['running']
    try:
        service.configure(raw)
        for n,key in enumerate(keys):service.setup(n,key,PASSWORD)
        service.launch(old_id,True,authority_id='a'*64,epoch=service._epoch);finish()
        assert service.status()['state']['status']==('UNKNOWN' if old_id.endswith('unknown') else 'COMPLETED_CONFIRMED')
        service.delete_strategy(old_id,True,authority_id='a'*64,epoch=service._epoch)
        archive=next((service.root/'archives').iterdir())
        oldbytes={p:p.read_bytes() for p in archive.rglob('*') if p.is_file()}
        raw['intent']['id']='fresh-after-'+old_id
        service.configure(raw)
        service.launch(raw['intent']['id'],True,authority_id='a'*64,epoch=service._epoch);finish()
        assert service.status()['state']['status']=='COMPLETED_CONFIRMED'
        for n in (0,1):
            with sqlite3.connect(archive/f'signer-{n}'/'orders.sqlite3') as old,sqlite3.connect(service.root/f'signer-{n}'/'orders.sqlite3') as fresh:
                assert fresh.execute('SELECT COUNT(*) FROM orders').fetchone()[0]==2
                oldnonce=old.execute('SELECT nonce FROM scope').fetchone()[0]
                assert fresh.execute('SELECT MIN(nonce) FROM orders').fetchone()[0]>oldnonce
                if n==1:
                    assert fresh.execute('SELECT MIN(n) FROM client_map').fetchone()[0]>old.execute('SELECT COALESCE(MAX(n),0) FROM client_map').fetchone()[0]
        assert all(p.read_bytes()==data for p,data in oldbytes.items())
    finally:service.close()


def sequential_sdk_factory(spec,secret):
    bridge,snapshot=independent_sdk_factory(spec,secret)
    if spec.identity.deployment.startswith('lighter-'):
        from types import SimpleNamespace
        async def nonce(**kw):
            history=bridge.ledger.nonce_history
            last=history.db.execute('SELECT last FROM nonces WHERE scope=?',(history.scope,)).fetchone()[0]
            return SimpleNamespace(code=200,nonce=max(1,last+1))
        bridge.signer.tx_api.next_nonce=nonce
    if spec.stepwise and spec.stepwise['intent_id']=='old-unknown' and spec.stepwise['role']=='primary':
        original=bridge.submit
        async def unknown(order):
            await original(order)
            bridge.ledger.status(order.client_id,'UNKNOWN')
            return dict(status='UNKNOWN')
        bridge.submit=unknown
    return bridge,snapshot


@pytest.mark.parametrize('old_status',['ATTENTION','UNKNOWN','COMPLETED_CONFIRMED'])
def test_archived_evidence_never_blocks_new_operation_or_leaks_budget(tmp_path,old_status):
    from funding_collector.live_web_service import LiveService
    from tests_fc.test_simple_launch_backend import make_history,OWNER
    from tests_fc.independent_probe import Private,reader
    from tests_fc.test_live_web_service import wait_for
    sessions=[]
    def factory(v,s):
        item=Private(v,s);sessions.append(item);return item
    root=tmp_path/'private';service=LiveService(root,session_factory=factory,public_reader=reader)
    try:
        service.configure(config())
        for n,key in enumerate(KEYS):service.setup(n,key,PASSWORD)
        make_history(service,sent=True)
        import sqlite3
        with sqlite3.connect(root/'worker'/'orders.sqlite3') as db:
            state=json.loads(db.execute('SELECT data FROM tasks').fetchone()[0]);state['status']=old_status
            db.execute('UPDATE tasks SET data=?',(json.dumps(state),))
        original=(root/'worker'/'orders.sqlite3').read_bytes()
        service.delete_strategy(config()['intent']['id'],True,authority_id=OWNER,epoch=service._epoch)
        archived=next((root/'archives').glob('*/worker/orders.sqlite3'))
        assert archived.read_bytes()==original
        service.close();service=LiveService(root,session_factory=factory,public_reader=reader)
        assert service.status()['deletion_warning'] is None
        service.configure(independent_config('fresh',total='.1'))
        service.launch('fresh',True,authority_id=OWNER,epoch=service._epoch)
        p,h=sessions[-2:];wait_for(lambda:len(p.calls)==1)
        assert service.status()['state']['primary_filled']=='0'
        p.done.add(p.calls[0].client_id);wait_for(lambda:len(h.calls)==1)
        h.done.add(h.calls[0].client_id);wait_for(lambda:not service.status()['running'])
        assert service.status()['state']['status']=='COMPLETED_CONFIRMED'
        assert archived.read_bytes()==original
        with pytest.raises(Reject):service.configure(config())
    finally:service.close()


def test_nonce_and_lighter_mapping_survive_distinct_operation_journals(tmp_path):
    from contextlib import closing
    from funding_collector.live import OrderLedger,Order
    from tests_fc.test_stepwise_entry import venues
    identity=venues()[1].identity
    root=tmp_path/'private';root.mkdir(mode=0o700)
    order=lambda i:Order('0x'+format(i,'032x'),'buy',D('.1'),D('100'),D('100'),'LIMIT')
    with closing(OrderLedger(root/'signer-1',identity)) as old:
        old.bind_nonce_history(root)
        old.reserve(order(1),100)
        assert old.client_index(order(1).client_id)==1
        old.status(order(1).client_id,'UNKNOWN')
    archive=root/'archives'/'a';archive.mkdir(parents=True,mode=0o700)
    (root/'signer-1').rename(archive/'signer-1')
    with closing(OrderLedger(root/'signer-1',identity)) as fresh:
        fresh.bind_nonce_history(root)
        with pytest.raises(Reject):fresh.reserve(order(2),100)
        assert fresh.reserve(order(2),101)==101
        assert fresh.client_index(order(2).client_id)==2
        assert fresh.db.execute('SELECT COUNT(*) FROM orders').fetchone()[0]==1
        fresh.status(order(2).client_id,'ACK_ONLY')
        with pytest.raises(Reject):fresh.reserve(order(1),102)


def test_quantity_plan_preserves_large_target_and_tiny_final_remainder():
    from decimal import getcontext, localcontext
    from funding_collector.stepwise import quantities
    total = '10000000000.000000000000000001'
    precision = getcontext().prec
    plan = quantities(independent_config(total=total, step='1')['intent']['stepwise'], ())
    assert len(plan) == 10000000001
    assert plan[0] == plan[-2] == D('1')
    assert plan[-1] == plan[len(plan)-1] == D('0.000000000000000001')
    # Theoretical sum only: never traverse/materialize ten billion steps.
    with localcontext() as context:
        context.prec = 100
        assert plan.step * (len(plan)-1) + plan[-1] == D(total)
    assert getcontext().prec == precision
    for index in (len(plan), -len(plan)-1):
        with pytest.raises(IndexError):
            plan[index]
    with pytest.raises(TypeError):
        plan['0']


@pytest.mark.parametrize('bad_leg', [0, 1])
@pytest.mark.parametrize('constraint', ['size_step', 'min_size'])
def test_quantity_plan_rejects_tiny_final_dust_on_either_market(bad_leg, constraint):
    from types import SimpleNamespace
    from funding_collector.stepwise import quantities
    markets = [SimpleNamespace(size_step=D('1e-18'), min_size=D('1e-18')) for _ in range(2)]
    setattr(markets[bad_leg], constraint, D('.1'))
    policy = independent_config(total='10000000000.000000000000000001', step='1')['intent']['stepwise']
    with pytest.raises(Reject, match='invalid common step or final remainder'):
        quantities(policy, markets)


def test_quantity_plan_accepts_full_48_character_input_without_decimal_rounding():
    from decimal import getcontext, localcontext
    from types import SimpleNamespace
    from funding_collector.stepwise import quantities
    total = '12345678901234567890123456789.000000000000000001'
    assert len(total) == 48
    step = total.split('.')[0]
    market = SimpleNamespace(size_step=D('1e-18'), min_size=D('1e-18'))
    precision = getcontext().prec
    plan = quantities(independent_config(total=total, step=step)['intent']['stepwise'], [market, market])
    assert len(plan) == 2 and plan[0] == D(step) and plan[-1] == D('1e-18')
    with localcontext() as context:
        context.prec = 100
        assert plan[0] + plan[-1] == D(total)
    assert getcontext().prec == precision
    # Invalid common step must still fail even when the last step is valid.
    with pytest.raises(Reject, match='invalid common step or final remainder'):
        quantities(independent_config(total='1', step='.15')['intent']['stepwise'],
                   [SimpleNamespace(size_step=D('.1'), min_size=D('.1'))])


@pytest.mark.parametrize('symbol,market_id', [('XRP', 1), ('DOGE', 2)])
@pytest.mark.parametrize('intent_id', ['old-unknown', 'fresh'])
def test_browser_synthetic_submit_keeps_actual_market_guard(symbol, market_id, intent_id):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import patch
    from funding_collector.live import Authority, Identity, Order
    from tests_fc.test_stepwise_entry import sample
    from tests_fc.independent_runtime_browser import SyntheticSession
    identity = Identity('hyperliquid-mainnet-native', '0x'+'11'*20, '0x'+'22'*20)
    snapshot = sample(asset=market_id)
    snapshot[0].symbol = symbol
    authority = Authority(identity, symbol, market_id, '1', '1000', '100', independent=True)
    spec = SimpleNamespace(identity=identity, authority=lambda: authority,
                           stepwise={'intent_id': intent_id})
    order = Order('0x'+'01'*16, 'buy', D('.02'), D('100'), D('100'), 'LIMIT')
    with patch('tests_fc.independent_runtime_browser.reader', return_value=snapshot):
        session = SyntheticSession(None, spec)
    try:
        authority.arm_operation('ARM EXACT SCOPED ORDERS')
        result = asyncio.run(session.submit(order))
        assert result == {'status': 'UNKNOWN' if intent_id == 'old-unknown' else 'ACK_ONLY'}
        assert session.calls == [order]
        # Do not weaken the real guard to make the fake work.
        authority.symbol = 'FOREIGN'
        with pytest.raises(Reject, match='market or typed intent mismatch'):
            asyncio.run(session.submit(order))
        assert session.calls == [order]
    finally:
        session.close()
        SyntheticSession.instances.remove(session)


@pytest.mark.parametrize('bad',['1e9999','9'*100,'.'+'1'*49,'-1','NaN'])
def test_independent_quantity_resource_syntax_is_bounded(bad):
    from funding_collector.stepwise import validate_policy
    with pytest.raises(Reject):validate_policy(dict(mode=MODE,total_target=bad,per_order_step='.1'))


@pytest.mark.parametrize('outcome',['partial','unknown'])
def test_open_partial_or_unknown_ioc_only_observes_same_order(tmp_path,outcome):
    import asyncio
    from tests_fc.test_stepwise_entry import venues,sample
    from funding_collector.stepwise_worker import StepwiseWorker
    p,h=venues()
    p.sample=sample('99','100')
    for venue in (p,h):venue.authority.independent=True
    intent=independent_config(total='.2')['intent']
    async def run():
        with StepwiseWorker(tmp_path,p,h,snapshots=lambda:(p.sample,h.sample)) as w:
            w.add(intent);w.arm_operation('ARM EXACT SCOPED ORDERS')
            await w.tick(intent['id']);p.done.add(p.calls[0].client_id)
            await w.tick(intent['id'])
            if outcome=='partial':h.partial[h.calls[0].client_id]=D('.5')
            else:h.unknown=True
            state=await w.tick(intent['id'])
            assert state['status']=='RUNNING' and state['phase']=='HEDGE_PENDING'
            for _ in range(3):await w.tick(intent['id'])
            assert len(p.calls)==len(h.calls)==1
    asyncio.run(run())


def test_more_than_100_real_worker_steps_conserve_target(tmp_path):
    import asyncio
    from tests_fc.test_stepwise_entry import venues,sample
    from funding_collector.stepwise_worker import StepwiseWorker
    p,h=venues();p.sample=sample('99','100')
    for venue in (p,h):venue.authority.independent=True
    intent=independent_config(total='10.1')['intent']
    def snapshots():
        return sample('99','100'), sample('102','103',asset=2)
    async def run():
        with StepwiseWorker(tmp_path,p,h,snapshots=snapshots) as w:
            w.add(intent);w.arm_operation('ARM EXACT SCOPED ORDERS')
            for index in range(101):
                await w.tick(intent['id'])
                assert len(p.calls)==index+1 and len(h.calls)==index
                p.done.add(p.calls[-1].client_id)
                await w.tick(intent['id']);h.done.add(h.calls[-1].client_id)
                state=await w.tick(intent['id'])
            assert state['status']=='COMPLETED_CONFIRMED'
            assert D(state['primary_filled'])==D(state['hedge_filled'])==D('10.1')
            await w.tick(intent['id'])
            assert len(p.calls)==len(h.calls)==101
    asyncio.run(run())
