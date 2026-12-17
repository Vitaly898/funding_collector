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
    quote=candidate(samples,0,side,Decimal('.1'),time.time(),near_taker=True,minimum=minimum)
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
