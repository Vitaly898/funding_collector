"""Synthetic matching transport; real default SDK constructors/signatures.
All keys come from existing public dummy fixtures. No exchange connections.
"""
import time,json,socket
from decimal import Decimal as D
from types import SimpleNamespace as NS
from unittest.mock import patch,Mock,AsyncMock
from urllib.parse import urlsplit,parse_qs
from tests_fc.all_venues_probe import public as original_public,HL,ENT,ASTER,EXT
from tests_fc.test_extended_private_worker import HTTP,Response,order_row,trade_row
from funding_collector.domain import Book


def public(root,dep):
    p=original_public(root,dep);original=p.snapshot
    def snapshot(symbol):
        m,_,meta=original(symbol)
        bid,ask=('2999','3001') if dep in (HL,ENT) else ('3010','3012')
        if dep == ASTER:
            bid,ask='3020','3022'
        return m,Book({k:[dict(price=v,remaining_base_amount='100')] for k,v in [('bids',bid),('asks',ask)]},time.time()),meta
    p.snapshot=snapshot
    return p


def reader(spec):
    from funding_collector.signer_factory import aster_snapshot,extended_snapshot
    p=public(spec.artifacts,spec.identity.deployment)
    if spec.identity.deployment==ASTER:return aster_snapshot(p,spec)
    if spec.identity.deployment==EXT:return extended_snapshot(p,spec)
    return p.snapshot(spec.symbol)


class AsterWire:
    def __init__(self):self.orders=[]
    async def send(self,method,url,*,body,headers):
        parts=urlsplit(url);p={k:v[0] for k,v in parse_qs(body if method=='POST' else parts.query).items()};route=parts.path
        if route.endswith('/positionSide/dual'):return dict(dualSidePosition=False)
        if route.endswith('/account'):return dict(canTrade=True)
        if route.endswith('/positionRisk'):
            q=sum((D(o['quantity'])*(1 if o['side']=='BUY' else -1) for o in self.orders),D(0))
            return [] if not q else [dict(symbol='DOGEUSDT',positionSide='BOTH',positionAmt=str(q))]
        if route.endswith('/openOrders'):return []
        if route.endswith('/order'):
            if method=='POST':
                assert p['signature'] and all(o['newClientOrderId']!=p['newClientOrderId'] for o in self.orders)
                self.orders.append(p);index=len(self.orders)
            else:index=next(n for n,o in enumerate(self.orders,1) if o['newClientOrderId']==p['origClientOrderId'])
            o=self.orders[index-1]
            return dict(symbol=o['symbol'],clientOrderId=o['newClientOrderId'],orderId=index,side=o['side'],origQty=o['quantity'],positionSide='BOTH',status='FILLED')
        if route.endswith('/userTrades'):
            index=int(p['orderId']);o=self.orders[index-1]
            return [dict(symbol=o['symbol'],orderId=index,id=index,qty=o['quantity'],price=o['price'],commission='.01',commissionAsset='USDT',side=o['side'],positionSide='BOTH')]
        raise AssertionError('unreviewed synthetic Aster route')


class ExtendedHTTP(HTTP):
    def __init__(self):super().__init__();self.orders=[]
    async def close(self):pass
    def request(self,method,url,**kw):
        from tests_fc.all_venues_probe import extended_raw
        route=url.split('/api/v1/')[1]
        if method=='POST':
            o=kw['json'];assert o['settlement']['signature'] and all(old['id']!=o['id'] for old in self.orders)
            self.orders.append(o);return Response(dict(status='OK',data=dict(id=len(self.orders),externalId=o['id'])))
        if route=='info/markets':return Response(dict(status='OK',data=[extended_raw()]))
        if route=='user/fees':return Response(dict(status='OK',data=[dict(market='XRP-USD',makerFeeRate='0',takerFeeRate='0.0001',builderFeeRate='0')]))
        if route=='user/orders':return Response(dict(status='OK',data=[]))
        if route=='user/positions':
            q=sum((D(o['qty'])*(1 if o['side']=='BUY' else -1) for o in self.orders),D(0))
            rows=[] if not q else [dict(id=1,accountId=23,market='XRP-USD',status='OPENED',side='LONG' if q>0 else 'SHORT',leverage='1',size=str(abs(q)),value=str(abs(q)*3000),openPrice='3000',markPrice='3000',unrealisedPnl='0',realisedPnl='0',createdAt=1,updatedAt=1)]
            return Response(dict(status='OK',data=rows))
        if route.startswith('user/orders/external/'):
            index=next(n for n,o in enumerate(self.orders,1) if o['id']==route.split('/')[-1]);o=self.orders[index-1]
            return Response(dict(status='OK',data=[order_row(id=index,market=o['market'],externalId=o['id'],qty=o['qty'],filledQty=o['qty'],price=o['price'],side=o['side'],type=o['type'],timeInForce=o['timeInForce'],postOnly=o['postOnly'],reduceOnly=o.get('reduceOnly',False),status='FILLED')]))
        if route=='user/trades':
            return Response(dict(status='OK',data=[trade_row(id=n,orderId=n,market=o['market'],qty=o['qty'],price=o['price'],side=o['side'],value=str(D(o['qty'])*D(o['price']))) for n,o in enumerate(self.orders,1)]))
        return super().request(method,url,**kw)


def configuration(root,primary,hedge):
    from dataclasses import asdict
    from funding_collector.keystore import _binding
    from funding_collector.extended import private_market
    from tests_fc.all_venues_probe import KEYS,extended_raw
    from tests_fc.test_extended_integration import bundle,identity
    from tests_fc.test_stepwise_entry import policy
    legs=[];keys=[]
    for n,dep in enumerate((primary,hedge)):
        key=bundle() if dep==EXT else ('04'*40 if dep=='lighter-core-mainnet' else '05'*40 if dep=='lighter-rh-mainnet' else KEYS[dep])
        ident=identity() if dep==EXT else _binding(dep,'123' if dep.startswith('lighter-') else '0x'+'11'*20,4 if dep.startswith('lighter-') else None,key)
        symbol='io:OAI' if dep==ENT else 'DOGE' if dep.startswith('lighter-') or dep==ASTER else 'XRP'
        p=public(str(root/'metadata'),dep)
        m=private_market(extended_raw()) if dep==EXT else p.snapshot(symbol+'USDT' if dep==ASTER else symbol)[0]
        leg=dict(identity=asdict(ident),symbol=symbol,asset_id=str(m.market_id),max_quantity='.04',max_notional='500',max_slippage_bps='100')
        if dep==EXT:leg['fee_rate_cap']='0.0005'
        legs.append(leg);keys.append(key)
    pol=policy();pol.update(total_target='.04',per_order_step='.02')
    return dict(version=2,legs=legs,intent=dict(id='sdk-v2',quantity='.04',side='buy',stepwise=pol),lifetime=90,poll_seconds=.1),keys


def factory(spec,secret,*,public_source=public,first_lighter_fill=None):
    from funding_collector.signer_factory import sdk_factory
    from funding_collector import supervised
    patch.object(socket.socket,'connect',side_effect=AssertionError('NO EXCHANGE NETWORK')).start()
    supervised.public_snapshot=reader
    dep=spec.identity.deployment
    bridge,snapshot=sdk_factory(spec,secret,public_factory=lambda *args:public_source(spec.artifacts,dep),aster_transport=AsterWire(),http_session_factory=ExtendedHTTP)
    if dep in (HL,ENT):
        wires=[]
        def info(route,payload):
            kind=payload['type']
            if kind=='extraAgents':return [dict(name='funding-collector:entropy:io' if dep==ENT else 'synthetic-native-agent',address=spec.identity.signer,validUntil=int(time.time()*1000)+60000)]
            if kind=='clearinghouseState':
                q=sum((D(w['s'])*(1 if w['b'] else -1) for w in wires),D(0))
                return dict(assetPositions=[] if not q else [dict(position=dict(coin=spec.symbol,szi=str(q)))])
            if kind=='openOrders':return []
            if kind=='orderStatus':
                found=[(n,w) for n,w in enumerate(wires,1) if w['c']==payload['oid']]
                if not found:return dict(status='unknownOid')
                n,w=found[0];return dict(status='order',order=dict(status='filled',order=dict(coin=spec.symbol,cloid=w['c'],oid=n)))
            if kind=='userFills':return [dict(oid=n,coin=spec.symbol,feeToken='USDC',tid=n,sz=w['s'],px=w['p'],fee='.01') for n,w in enumerate(wires,1)]
            raise AssertionError('unreviewed synthetic HL route')
        def exchange(route,payload):
            assert payload['signature'];w=payload['action']['orders'][0]
            assert w['a']==spec.asset_id and all(old['c']!=w['c'] for old in wires)
            assert w['t']['limit']['tif'] in ('Alo','Ioc')
            wires.append(w);return dict(status='ok',response=dict(data=dict(statuses=[dict(resting=dict(oid=len(wires)))])))
        bridge.info.post=info;bridge.exchange.post=exchange
    elif dep.startswith('lighter-'):
        signed=[];original=bridge.signer.sign_create_order
        bridge.signer.check_client=Mock(return_value=None)
        async def nonce(**kw):return NS(code=200,nonce=len(signed)+1)
        async def send(**kw):return NS(code=200)
        def sign(**kw):
            result=original(**kw);assert not result[3];wire=json.loads(result[1]);assert wire['MarketIndex']==spec.asset_id
            limit=D(spec.stepwise['policy']['per_order_step']) / bridge.market.size_step
            if spec.stepwise['policy'].get('maker_timeout_seconds'):
                assert 0 < wire['BaseAmount'] <= limit
            else:
                assert wire['BaseAmount'] == limit
            signed.append(dict(wire=wire,kwargs=kw));return result
        bridge.signer.tx_api.next_nonce=nonce;bridge.signer.tx_api.send_tx=send;bridge.signer.sign_create_order=sign
        def filled_size(n):
            requested = D(signed[n-1]['kwargs']['base_amount']) * bridge.market.size_step
            return min(requested, first_lighter_fill) if n == 1 and first_lighter_fill is not None else requested
        async def account(**kw):
            q=sum((filled_size(n)*(-1 if row['kwargs']['is_ask'] else 1) for n,row in enumerate(signed,1)),D(0))
            return NS(code=200,accounts=[NS(account_index=int(spec.identity.account),positions=[] if not q else [NS(symbol=spec.symbol,position=str(abs(q)),sign=-1 if q<0 else 1)])])
        async def active(**kw):return NS(code=200,orders=[])
        async def inactive(**kw):
            orders = []
            for n, row in enumerate(signed, 1):
                requested = D(row['kwargs']['base_amount']) * bridge.market.size_step
                size = filled_size(n)
                orders.append(NS(client_order_index=row['kwargs']['client_order_index'], order_index=n,
                                 owner_account_index=int(spec.identity.account), market_index=spec.asset_id,
                                 status='filled' if size == requested else 'canceled-too-much-slippage',
                                 filled_base_amount=str(size)))
            return NS(code=200, next_cursor=None, orders=orders)
        async def trades(**kw):
            n=kw['order_index'];r=signed[n-1]['kwargs'];q=filled_size(n);price=D(r['price'])*bridge.market.price_step;ask=r['is_ask']
            trade=NS(ask_account_id=int(spec.identity.account) if ask else 999,ask_id=n if ask else 999,bid_account_id=999 if ask else int(spec.identity.account),bid_id=999 if ask else n,market_id=spec.asset_id,is_maker_ask=False,maker_fee=0,taker_fee=100,integrator_maker_fee=0,integrator_taker_fee=0,usd_amount=str(q*price),trade_id=n,size=str(q),price=str(price))
            if dep=='lighter-rh-mainnet':
                trade.ask_client_id=r['client_order_index'] if ask else 999
                trade.bid_client_id=999 if ask else r['client_order_index']
                trade.integrator_taker_fee=trade.integrator_maker_fee=None
            return NS(code=200,next_cursor=None,trades=[trade])
        bridge.accounts.account=account;bridge.signer.order_api.account_active_orders=active;bridge.signer.order_api.account_inactive_orders=inactive;bridge.signer.order_api.trades=trades
        # Close both adapter ledger and SDK HTTP client.
        original_close=bridge.close
        async def close():original_close();await bridge.signer.close()
        bridge.close=close
    return bridge,snapshot
