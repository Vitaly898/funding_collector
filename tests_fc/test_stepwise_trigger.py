"""Synthetic trigger-window checks; measured local latency is NOT a venue SLA."""
import asyncio
import json
import time
from decimal import Decimal as D

import pytest
from funding_collector.domain import Book, Reject
from funding_collector.stepwise import price_step
from funding_collector.stepwise_worker import StepwiseWorker, client_id
from tests_fc.test_stepwise_entry import policy, sample, venues


def test_favorable_window_sends_same_tick_once_and_records_local_latency(tmp_path):
    p,h=venues();current={'favorable':False};trace=[]
    original=p.submit
    async def submit(order):
        trace.append(('submit',time.perf_counter()))
        return await original(order)
    p.submit=submit
    def snapshots():
        trace.append(('book_read',time.perf_counter()))
        return sample(),sample('102','103',asset=2) if current['favorable'] else sample('99','100',asset=2)
    async def run():
        with StepwiseWorker(tmp_path,p,h,snapshots=snapshots) as worker:
            worker.add(dict(id='window',quantity='.2',side='buy',stepwise=policy()))
            worker.arm('ARM EXACT SCOPED ORDERS',lifetime=60)
            await worker.tick('window')
            assert worker.state('window')['status']=='WAITING' and not p.calls and not h.calls
            current['favorable']=True;observed=time.perf_counter()
            await worker.tick('window')
            ack=time.perf_counter()
            assert len(p.calls)==1 and not h.calls
            assert observed<=trace[-1][1]<=ack and trace[-1][0]=='submit'
            current['favorable']=False
            for _ in range(3):await worker.tick('window')
            assert len(p.calls)==1 and not h.calls
            print(json.dumps({'measurement':'synthetic_local_same_tick_not_live_latency',
                'observed_to_submit_ms':(trace[-1][1]-observed)*1000,
                'observed_to_ack_ms':(ack-observed)*1000}))
    asyncio.run(run())


@pytest.mark.parametrize('side',['buy','sell'])
def test_midpoint_gap_is_not_trigger_when_depth_fees_or_age_fail(side):
    p=policy();own=sample();other=sample('102','103',asset=2) if side=='buy' else sample('98','99',asset=2)
    assert price_step(p,side,D('.1'),own,other) is not None
    assert price_step(dict(p,maker_fee_bps='100',taker_fee_bps='100',reserve_bps='100'),side,D('.1'),own,other) is None
    assert price_step(p,side,D('.1'),own,sample('102','103',depth='.01',asset=2)) is None
    other[1].observed_at=time.time()-4
    assert price_step(p,side,D('.1'),own,other) is None


def test_full_step_counter_depth_not_best_bid_alone():
    market,_,provenance=sample('102','103',asset=2)
    book=Book({'bids':[{'price':'102','remaining_base_amount':'.01'},
                       {'price':'90','remaining_base_amount':'10'}],
               'asks':[{'price':'103','remaining_base_amount':'10'}]},time.time())
    assert price_step(policy(),'buy',D('.1'),sample(),(market,book,provenance)) is None


@pytest.mark.parametrize('failure',['edge_vanished','stale','depth','revoked'])
def test_lost_window_rejected_at_durable_reservation_before_send(tmp_path,failure):
    from funding_collector.live import OrderLedger,Order
    from funding_collector.signer_session import validate_stepwise_order
    from funding_collector.supervised import load_config
    from tests_fc.test_supervised import config
    c=config();c.update(version=2,intent=dict(id='recheck',quantity='.2',side='buy',stepwise=policy()))
    path=tmp_path/'config.json';path.write_text(json.dumps(c));spec=load_config(path,tmp_path/'root').specs[0]
    p,_=venues();p.authority.arm('ARM EXACT SCOPED ORDERS',lifetime=60)
    primary=sample();counter=sample('102','103',asset=0)
    quote=price_step(policy(),'buy',D('.1'),primary,counter)
    order=Order(client_id(spec.stepwise['scope'],'recheck',0,'primary'),'buy',D('.1'),quote['primary_price'],quote['primary_reference'],'LIMIT')
    if failure=='edge_vanished':counter=sample('99','100',asset=0)
    if failure=='stale':counter[1].observed_at=time.time()-4
    if failure=='depth':counter=sample('102','103',depth='.01',asset=0)
    if failure=='revoked':p.authority.lock()
    def guard(o):
        validate_stepwise_order(spec,p,primary,counter,o)
        p.authority.check(p.identity,p.market.symbol,p.market.market_id,o)
    ledger=OrderLedger(tmp_path/'ledger',p.identity)
    try:
        ledger.bind_budget(dict(grant_id='synthetic-recheck',total_quantity='.2',total_notional='100',max_orders=2),guard=guard)
        with pytest.raises(Reject):ledger.reserve(order,1)
        assert ledger.db.execute('SELECT COUNT(*) FROM orders').fetchone()[0]==0
    finally:ledger.close()


def test_hidden_between_poll_opportunity_is_not_claimed_captured(tmp_path):
    """Explicit sampling limitation: no event wakeup exists for execution yet."""
    p,h=venues();counter={'sample':sample('99','100',asset=2)}
    async def run():
        with StepwiseWorker(tmp_path,p,h,snapshots=lambda:(sample(),counter['sample'])) as w:
            w.add(dict(id='between',quantity='.2',side='buy',stepwise=policy()))
            w.arm('ARM EXACT SCOPED ORDERS',lifetime=60)
            await w.tick('between')
            counter['sample']=sample('102','103',asset=2)
            # A positive window starts AND ends before the next executor sample.
            counter['sample']=sample('99','100',asset=2)
            await w.tick('between')
            assert w.state('between')['status']=='WAITING' and not p.calls
    asyncio.run(run())
