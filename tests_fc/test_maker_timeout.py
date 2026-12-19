"""Timed maker attempts through separate real signer processes and offline transports."""
import json
import sqlite3
import time
from decimal import Decimal

import pytest

from funding_collector.live_web_service import LiveService
from funding_collector.signer_session import SignerSession
from funding_collector.stepwise_worker import StepwiseWorker
from tests_fc.stepwise_sdk_probe import ENT, configuration, factory, reader
from tests_fc.test_supervised import PASSWORD


def timeout_reader(spec):
    market, book, metadata = reader(spec)
    if spec.stepwise and spec.stepwise['intent_id'] == 'lost-status' and spec.stepwise['role'] == 'primary':
        # SELL spread vs the peer mid 3011 is -3.32 bps; only the relaxed
        # stage may enter. The default 3000 mid would never reach -10 bps.
        from funding_collector.domain import Book
        book = Book({side: [dict(price=price, remaining_base_amount='100')]
                     for side, price in [('bids', '3009'), ('asks', '3011')]}, time.time())
    return market, book, metadata


def timeout_factory(spec, secret):
    bridge,snapshot=factory(spec,secret)
    if spec.stepwise['intent_id'] == 'lost-status':
        from funding_collector import supervised
        supervised.public_snapshot = timeout_reader
        snapshot = lambda: timeout_reader(spec)
    if spec.stepwise['role']=='hedge':
        return bridge,snapshot
    places=[]
    cancelled=set()
    scenario=spec.stepwise['intent_id']
    lost_status=scenario=='lost-status'
    fills_on_cancel=scenario=='race' or lost_status
    partial='.0001' if scenario=='dust' else '.01'
    exchange,info=bridge.exchange.post,bridge.info.post
    wires=[]

    def submit(route,payload):
        action=payload['action']
        if action['type']=='cancelByCloid':
            assert payload['signature'] and len(action['cancels'])==1
            row=action['cancels'][0]
            assert row==dict(asset=spec.asset_id,cloid=places[-1])
            assert places[-1] not in cancelled
            cancelled.add(places[-1])
            if scenario=='race' and len(places)==1:
                raise TimeoutError('no cancellation acknowledgement')
            return dict(status='ok')
        places.append(action['orders'][0]['c'])
        wires.append(action['orders'][0])
        return exchange(route,payload)

    def observe(route,payload):
        if lost_status and payload['type']=='orderStatus':
            return dict(status='unknownOid')
        if lost_status and payload['type']=='openOrders' and places and not cancelled:
            w=wires[0]
            return [dict(coin=spec.symbol,oid=1,cloid=w['c'],side='B' if w['b'] else 'A',
                         limitPx=w['p'],sz=w['s'])]
        reply=info(route,payload)
        if payload['type']=='orderStatus' and payload['oid'] in places[:2]:
            ident=payload['oid']
            row=reply['order']
            row['status']='canceled' if ident in cancelled else 'open'
            rest=Decimal('.02')-(0 if ident==places[0] else Decimal(partial))
            row['order'].update(origSz='.02',sz=str(rest))
            if scenario=='race' and ident in cancelled:
                row['status']='filled'
        if payload['type']=='userFills':
            reply=[row for row in reply if row['oid']!=1 or fills_on_cancel and places[0] in cancelled]
            for row in reply:
                if row['oid']==2:
                    row['sz']=partial
                    if spec.stepwise['intent_id']=='inconsistent' and places[1] in cancelled:
                        return []
        return reply
    bridge.exchange.post,bridge.info.post=submit,observe
    return bridge,snapshot


@pytest.mark.parametrize('ident',['confirmed','inconsistent','dust','race','lost-status'])
def test_cancel_zero_then_partial_before_replacement(tmp_path,monkeypatch,ident):
    submit=StepwiseWorker._submit
    async def elapsed(worker,child,label):
        await submit(worker,child,label)
        if label=='primary':
            child['orders'][label]['accepted_at']=time.time()-61
            worker._save(child)
    monkeypatch.setattr(StepwiseWorker,'_submit',elapsed)
    c,keys=configuration(tmp_path,ENT,'lighter-rh-mainnet')
    c['intent'].update(id=ident,quantity='.02',stepwise=dict(mode='DN_PRIVATE_INDEPENDENT_V1',
        total_target='.02',per_order_step='.02',maker_timeout_seconds=60))
    if ident=='lost-status':
        c['intent']['side']='sell'
        c['intent']['stepwise'].update(pricing_rule='HEDGE_BOUND_V1',buffer_bps='0',
                                       staged_entry=True,maker_placement='near_taker')
        add=StepwiseWorker.add
        def start_in_final_tier(worker,intent):
            add(worker,intent)
            state=worker.state(intent['id'])
            state['entry_started_at']=time.time()-421
            worker._save(state)
        monkeypatch.setattr(StepwiseWorker,'add',start_in_final_tier)
    service=LiveService(tmp_path/'private',session_factory=lambda v,s:SignerSession(v,s,factory=timeout_factory),public_reader=timeout_reader)
    try:
        service.configure(c)
        for n,key in enumerate(keys):
            service.setup(n,key,PASSWORD)
        service.check([PASSWORD]*2)
        service.start([PASSWORD]*2,'ARM EXACT SCOPED ORDERS')
        deadline=time.monotonic()+35
        while service.status()['running'] and time.monotonic()<deadline:
            time.sleep(.05)
        state=service.status()['state']
        assert state['status']==('ATTENTION' if ident in ('inconsistent','dust') else 'COMPLETED_CONFIRMED'),state
        if ident=='dust':
            assert state['journal'][-1]['event']=='partial_hedge_below_minimum'
            assert Decimal(state['primary_filled'])==Decimal('.0001')
        counts={'confirmed':[3,2], 'inconsistent':[2,0], 'dust':[2,0], 'race':[1,1], 'lost-status':[1,1]}
        for n,expected in enumerate(counts[ident]):
            with sqlite3.connect(service.root/f'signer-{n}'/'orders.sqlite3') as db:
                orders=[json.loads(r[0]) for r in db.execute('select request from orders order by rowid')]
            assert len(orders)==expected
            if n==0 and ident=='lost-status':
                assert state['active_entry_min_bps']=='-10'
                assert Decimal(orders[0]['price'])<Decimal('3012')
            if n==1 and ident=='confirmed':
                assert [Decimal(o['quantity']) for o in orders]==[Decimal('.01')]*2
    finally:
        service.close()
