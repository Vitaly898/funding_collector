"""Offline synthetic contracts; never exchange acceptance."""
import time
from decimal import Decimal as D
import pytest
from funding_collector.domain import Instrument, Book, Reject


def sample(bid='100', ask='101', depth='10', asset=1):
    from funding_collector.lighter import LighterInstrument
    market=LighterInstrument('ETH',asset,'ETH','USD','linear_perpetual','base',1,True,'.01','.01','.01',1)
    book=Book({name:[dict(price=price,remaining_base_amount=depth)] for name,price in [('bids',bid),('asks',ask)]},time.time())
    return market,book,{}


def policy():
    return dict(mode='DN_PRIVATE_STEPWISE_PAIR_COST_V2',total_target='.2',per_order_step='.1',maker_fee_bps='2',taker_fee_bps='4',reserve_bps='3',min_entry_edge_bps='5',max_steps=100)


def test_pair_cost_price_uses_countervenue_full_depth_and_explicit_costs():
    from funding_collector.stepwise import price_step
    q=price_step(policy(),'buy',D('.1'),sample(),sample('102','103',asset=2))
    assert q['primary_price'] > D('100')
    assert q['primary_price'] < D('101')
    assert q['entry_advantage'] >= q['minimum_edge']
    assert q['hedge_price']==D('102')
    assert price_step(policy(),'buy',D('.1'),sample(),sample('99','100',depth='.01',asset=2)) is None


class Venue:
    def __init__(self, identity, snapshot):
        from funding_collector.live import Authority
        self.identity=identity;self.sample=snapshot;self.market=snapshot[0]
        self.authority=Authority(identity,'ETH',self.market.market_id,'1','1000','100')
        self.calls=[];self.done=set();self.partial={};self.unknown=False
    async def positions(self):
        amount=sum((o.quantity*(1 if o.side=='buy' else -1)*(D(1) if o.client_id in self.done else self.partial.get(o.client_id,D(0))) for o in self.calls),D(0))
        return [dict(symbol='ETH',quantity=str(amount))] if amount else []
    async def open_orders(self):return [{} for o in self.calls if o.client_id not in self.done]
    async def submit(self,o):
        self.authority.check(self.identity,'ETH',self.market.market_id,o);self.calls.append(o)
        return dict(status='ACK_ONLY')
    async def order_status(self,c):
        if self.unknown or not any(o.client_id==c for o in self.calls):return dict(status='UNKNOWN')
        return dict(status='filled' if c in self.done else 'open',order_id=c)
    async def fills(self,c):
        o=next(o for o in self.calls if o.client_id==c)
        fraction=D(1) if c in self.done else self.partial.get(c,D(0))
        return [dict(id=c,quantity=str(o.quantity*fraction),price=str(o.price),fee='.01',fee_currency='USDC')] if fraction else []


def venues():
    from funding_collector.live import Identity
    return (Venue(Identity('hyperliquid-mainnet-native','0x'+'11'*20,'0x'+'22'*20),sample()),
            Venue(Identity('lighter-core-mainnet','123','synthetic',4),sample('102','103',asset=2)))


def test_two_steps_hedged_before_next_primary_and_restart_no_duplicate(tmp_path):
    import asyncio
    from funding_collector.stepwise_worker import StepwiseWorker
    p,h=venues()
    intent=dict(id='two-step',quantity='.2',side='buy',stepwise=policy())
    async def run():
        with StepwiseWorker(tmp_path,p,h,snapshots=lambda:(p.sample,h.sample)) as w:
            w.add(intent);w.arm('ARM EXACT SCOPED ORDERS',lifetime=60)
            await w.tick(intent['id']);assert len(p.calls)==1 and not h.calls
            p.done.add(p.calls[-1].client_id)
            await w.tick(intent['id']);assert len(h.calls)==1 and len(p.calls)==1
            assert h.calls[0].quantity==D('.1')
            await w.tick(intent['id']);assert len(p.calls)==1
            h.done.add(h.calls[-1].client_id)
            await w.tick(intent['id']);await w.tick(intent['id'])
            assert len(p.calls)==2 and p.calls[0].client_id!=p.calls[1].client_id
        with StepwiseWorker(tmp_path,p,h,snapshots=lambda:(p.sample,h.sample)) as w:
            w.add(intent);w.arm('ARM EXACT SCOPED ORDERS',lifetime=60)
            p.done.add(p.calls[-1].client_id);await w.tick(intent['id'])
            h.done.add(h.calls[-1].client_id);state=await w.tick(intent['id'])
            assert state['status']=='COMPLETED_CONFIRMED'
            assert D(state['primary_filled'])==D('.2') and D(state['residual_base'])==0
            assert state['fees_by_currency']=={'USDC':'0.04'}
            await w.tick(intent['id']);assert len(p.calls)==len(h.calls)==2
    asyncio.run(run())


def test_signer_ledger_cumulative_budget_durable_not_per_order(tmp_path):
    from funding_collector.live import OrderLedger,Order
    p,_=venues()
    o=lambda n:Order('0x'+format(n,'032x'),'buy',D('.1'),D('100'),D('100'),'LIMIT')
    with pytest.raises(Reject):
        with __import__('contextlib').closing(OrderLedger(tmp_path,p.identity)) as ledger:
            ledger.bind_budget(dict(grant_id='synthetic',total_quantity='.2',total_notional='20',max_orders=2))
            ledger.reserve(o(1),1);ledger.status(o(1).client_id,'ACK_ONLY')
            ledger.reserve(o(2),2);ledger.status(o(2).client_id,'ACK_ONLY')
            ledger.reserve(o(3),3)
    with __import__('contextlib').closing(OrderLedger(tmp_path,p.identity)) as ledger:
        ledger.bind_budget(dict(grant_id='synthetic',total_quantity='.2',total_notional='20',max_orders=2))
        with pytest.raises(Reject):ledger.reserve(o(4),4)
        with pytest.raises(Reject):ledger.bind_budget(dict(grant_id='changed',total_quantity='1',total_notional='100',max_orders=10))


def test_v2_browser_configuration_builds_scoped_grants_rejects_farming(tmp_path):
    import json
    from tests_fc.test_supervised import config
    from funding_collector.supervised import load_config
    from funding_collector.live_web_service import LiveService
    c=config();c.update(version=2,intent=dict(id='v2-config',quantity='.2',side='buy',stepwise=policy()))
    path=tmp_path/'public.json';path.write_text(json.dumps(c))
    parsed=load_config(path,tmp_path/'root')
    assert parsed.specs[0].stepwise['role']=='primary'
    assert parsed.specs[1].stepwise['policy']==policy()
    service=LiveService(tmp_path/'web')
    try:
        assert service.configure(c)['configured']
        from tests_fc.test_farming import policy as farming_policy
        with pytest.raises(Reject):service.configure(dict(c,farming=farming_policy()))
    finally:service.close()


def test_v2_public_preflight_and_signer_guard_fresh_pair_cost(tmp_path):
    import json
    from tests_fc.test_supervised import config
    from funding_collector.supervised import load_config,validate_public
    from funding_collector.signer_session import validate_stepwise_order
    from funding_collector.live import Order
    c=config();c.update(version=2,intent=dict(id='guard',quantity='.2',side='buy',stepwise=policy()))
    path=tmp_path/'public.json';path.write_text(json.dumps(c));parsed=load_config(path,tmp_path/'root')
    samples=(sample(),sample('102','103',asset=0))
    validate_public(parsed,reader=lambda spec:samples[0 if spec.asset_id==1 else 1])
    from funding_collector.stepwise_worker import client_id
    spec=parsed.specs[0]
    ident=client_id(spec.stepwise['scope'],'guard',0,'primary')
    order=Order(ident,'buy',D('.1'),D('100.99'),D('100.5'),'LIMIT')
    p,_=venues()
    assert validate_stepwise_order(spec,p,samples[0],samples[1],order)==0
    with pytest.raises(Reject):validate_stepwise_order(spec,p,samples[0],sample('99','100',asset=0),order)
    with pytest.raises(Reject):validate_stepwise_order(spec,p,samples[0],samples[1],Order(ident,'buy',D('.2'),D('100.99'),D('100.5'),'LIMIT'))


def test_v2_service_encrypted_setup_to_two_completed_steps(tmp_path):
    import time
    from funding_collector.live_web_service import LiveService
    from tests_fc.test_supervised import config,KEYS,PASSWORD
    sessions=[]
    class Session(Venue):
        def __init__(self,vault,spec):
            super().__init__(spec.identity,reader(spec));self.vault=vault;self.alive=False
            self.authority=spec.authority();sessions.append(self)
        def unlock(self,*args,**kwargs):self.alive=True
        def unlock_readonly(self,*args,**kwargs):self.alive=True
        def close(self):self.alive=False;self.authority.lock()
        async def registration(self):return True
        async def submit(self,o):
            ack=await super().submit(o);self.done.add(o.client_id);return ack
    def reader(spec):return sample() if spec.asset_id==1 else sample('102','103',asset=0)
    c=config();c.update(version=2,intent=dict(id='service-v2',quantity='.2',side='buy',stepwise=policy()))
    service=LiveService(tmp_path/'service',session_factory=Session,public_reader=reader)
    try:
        service.configure(c)
        for n,key in enumerate(KEYS):service.setup(n,key,PASSWORD)
        assert service.check([PASSWORD]*2)['checked']
        service.start([PASSWORD]*2,'ARM EXACT SCOPED ORDERS')
        deadline=time.monotonic()+5
        while service.status()['running'] and time.monotonic()<deadline:time.sleep(.02)
        state=service.status()['state']
        assert state['status']=='COMPLETED_CONFIRMED'
        assert D(state['primary_filled'])==D('.2')
        assert len(sessions[-2].calls)==len(sessions[-1].calls)==2
    finally:service.close()


def test_v2_real_spawned_signer_binds_aggregate_budget_before_send(tmp_path):
    import sqlite3,json
    from funding_collector.live_web_service import LiveService
    from funding_collector.signer_session import SignerSession
    from tests_fc.stepwise_probe import factory,reader
    from tests_fc.test_supervised import config,KEYS,PASSWORD
    c=config();c.update(version=2,intent=dict(id='spawn-v2',quantity='.2',side='buy',stepwise=policy()))
    service=LiveService(tmp_path/'spawn',session_factory=lambda v,s:SignerSession(v,s,factory=factory),public_reader=reader)
    try:
        service.configure(c)
        for n,key in enumerate(KEYS):service.setup(n,key,PASSWORD)
        service.start([PASSWORD]*2,'ARM EXACT SCOPED ORDERS')
        deadline=time.monotonic()+12
        while service.status()['running'] and time.monotonic()<deadline:time.sleep(.02)
        assert service.status()['state']['status']=='COMPLETED_CONFIRMED'
        for n in (0,1):
            with sqlite3.connect(service.root/f'signer-{n}'/'orders.sqlite3') as db:
                budget=json.loads(db.execute('SELECT value FROM budget').fetchone()[0])
                assert budget['total_quantity']=='.2'
                assert db.execute('SELECT COUNT(*) FROM orders').fetchone()[0]==2
    finally:service.close()


@pytest.mark.parametrize('stage',['CHILD_PRICED','PRIMARY_PENDING','PRIMARY_SENT','PRIMARY_FILLS_SAVED','HEDGE_PENDING','HEDGE_SENT','HEDGE_FILLS_SAVED'])
def test_v2_checkpoint_restart_never_duplicates(tmp_path,stage):
    import asyncio
    from funding_collector.stepwise_worker import StepwiseWorker
    p,h=venues();i=dict(id='checkpoint',quantity='.2',side='buy',stepwise=policy());crashed=[]
    def hook(current):
        if stage==current:crashed.append(current);raise SystemExit()
    async def run():
        with StepwiseWorker(tmp_path,p,h,snapshots=lambda:(p.sample,h.sample),checkpoint=hook) as w:
            w.add(i);w.arm('ARM EXACT SCOPED ORDERS',lifetime=60)
            with pytest.raises(SystemExit):
                for _ in range(4):
                    await w.tick(i['id'])
                    p.done.update(o.client_id for o in p.calls);h.done.update(o.client_id for o in h.calls)
        assert crashed
        with StepwiseWorker(tmp_path,p,h,snapshots=lambda:(p.sample,h.sample)) as w:
            w.arm('ARM EXACT SCOPED ORDERS',lifetime=60)
            await w.tick(i['id'])
            assert len(p.calls)<=1 and len(h.calls)<=1
            assert len(w.state(i['id'])['children'])==1
    asyncio.run(run())
