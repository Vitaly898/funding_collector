"""Official SDK 0.24.0 native private bridge. No owner key or generic signing API.

Injected SDK objects must already use the exact owner account and dedicated agent.
No HTTP registration, approvals, builder attribution, leverage, transfers or exit.
"""
import time
from .domain import Reject, number
from .hyperliquid import HyperliquidInstrument
from .live import DEPLOYMENTS, OrderLedger


class HyperliquidPrivate:
    supports_target_exit = True
    reserves_cancel_nonce = True
    deployment='hyperliquid-mainnet-native'
    dex=''
    instrument_type=HyperliquidInstrument

    def __init__(self, exchange, info, identity, market, authority, journal):
        authority.require_read(identity)
        expected=DEPLOYMENTS[self.deployment][0]
        if (identity.deployment!=self.deployment or not isinstance(market,self.instrument_type)
                or exchange.base_url != expected or info.base_url != expected
                or exchange.vault_address is not None
                or exchange.account_address != identity.account
                or exchange.wallet.address.lower()!=identity.signer.lower()
                or exchange.info.name_to_asset(market.symbol)!=market.market_id
                or info.name_to_asset(market.symbol)!=market.market_id):
            raise Reject('HL SDK account/agent/native deployment/metadata mismatch')
        self.exchange,self.info,self.identity,self.market,self.authority=exchange,info,identity,market,authority
        self.ledger=OrderLedger(journal,identity)
        self._last_ack = None

    async def leverage_state(self,target):
        from .leverage import observation
        raw=self.info.post('/info',dict(type='activeAssetData',user=self.identity.account,coin=self.market.symbol))
        if raw['coin']!=self.market.symbol or raw['user'].lower()!=self.identity.account.lower():
            raise Reject('active asset identity mismatch')
        lev=raw['leverage']
        return observation(lev['value'],self.market.raw['raw']['maxLeverage'],lev['type'],target)

    async def set_leverage(self,target,mode):
        from uuid import uuid4
        from hyperliquid.utils.signing import sign_l1_action
        nonce=self.ledger.nonce_history.reserve('leverage:'+uuid4().hex,int(time.time()*1000),monotonic=True)
        action=dict(type='updateLeverage',asset=self.market.market_id,isCross=mode=='cross',leverage=target)
        expiry=nonce+30000
        sig=sign_l1_action(self.exchange.wallet,action,None,nonce,expiry,True)
        raw=self.exchange.post('/exchange',dict(action=action,nonce=nonce,signature=sig,vaultAddress=None,expiresAfter=expiry))
        if raw.get('status')!='ok':raise Reject('leverage update refused')

    async def positions(self):
        self.authority.require_read(self.identity)
        raw=self.info.user_state(self.identity.account,dex=self.dex)
        if not isinstance(raw,dict) or not isinstance(raw.get('assetPositions'),list):
            raise Reject('invalid positions response, not empty')
        return [dict(symbol=r['position']['coin'],quantity=str(number(r['position']['szi']))) for r in raw['assetPositions']]

    async def open_orders(self):
        self.authority.require_read(self.identity)
        raw=self.info.open_orders(self.identity.account,dex=self.dex)
        if not isinstance(raw,list):raise Reject('invalid working orders response')
        return raw

    async def order_status(self, client_id):
        from hyperliquid.utils.types import Cloid
        self.authority.require_read(self.identity)
        raw=self.info.query_order_by_cloid(self.identity.account,Cloid.from_str(client_id))
        recovered = False
        if raw.get('status')=='unknownOid' and self._last_ack and self._last_ack[0]==client_id:
            oid = self._last_ack[1]
            raw = self.info.query_order_by_oid(self.identity.account, oid)
            if raw.get('status')=='unknownOid':
                return dict(status='UNKNOWN', filled_base=None, order_id=oid, lookup_result='both_unknown')
            recovered = True
        if raw.get('status')=='unknownOid':
            return dict(status='UNKNOWN', filled_base=None, lookup_result='unknownOid')
        if raw.get('status')!='order':raise Reject('invalid order status')
        row=raw['order'];o=row['order']
        if recovered and (type(o.get('oid')) is not int or o['oid'] != oid):
            raise Reject('order market/client identity mismatch')
        if o.get('coin')!=self.market.symbol or o.get('cloid')!=client_id:
            raise Reject('order market/client identity mismatch')
        filled = None
        if row['status'].lower() in ('canceled','cancelled','expired','badalopxrejected') and 'origSz' in o and 'sz' in o:
            from .domain import exact_sum
            original, remaining = number(o['origSz'], True), number(o['sz'])
            if not 0 <= remaining <= original:
                raise Reject('invalid remaining order size')
            filled = str(exact_sum((original, remaining.copy_negate())))
        result = {'status':row['status'],'order_id':o['oid'],'filled_base':filled}
        if recovered:
            result['lookup_result'] = 'found_by_oid'
        return result

    async def cancel_maker(self, client_id, order_id):
        from hyperliquid.utils.signing import sign_l1_action
        nonce = self.ledger.nonce_history.reserve('cancel:'+client_id,int(time.time()*1000),monotonic=True)
        action = dict(type='cancelByCloid', cancels=[dict(asset=self.market.market_id,cloid=client_id)])
        expiry = nonce + 30000
        sig = sign_l1_action(self.exchange.wallet,action,None,nonce,expiry,True)
        self.exchange.post('/exchange',dict(action=action,nonce=nonce,signature=sig,vaultAddress=None,expiresAfter=expiry))

    async def reconcile_maker(self, request, order_id):
        """Recover an acknowledged limit order when both status lookups miss."""
        from .domain import exact_sum
        from .stepwise import maker_terminal

        quantity = number(request['quantity'], True)
        client_id = request['client_id']

        def verify(row):
            if (row.get('coin') != self.market.symbol
                    or row.get('cloid') not in (None, client_id)
                    or row.get('side') != {'buy':'B','sell':'A'}[request['side']]
                    or number(row['limitPx'], True) != number(request['price'], True)):
                raise Reject('maker reconciliation identity mismatch')

        fills = await self.fills(order_id)
        total = exact_sum(number(row['quantity'], True) for row in fills)
        if total > quantity:
            raise Reject('maker reconciliation overfill')
        if total == quantity:
            return dict(status='filled', order_id=order_id, filled_base=None)

        for row in await self.open_orders():
            if row.get('oid') == order_id:
                verify(row)
                if not 0 < number(row['sz']) <= quantity:
                    raise Reject('maker reconciliation remaining size mismatch')
                return dict(status='open', order_id=order_id, filled_base=None,
                            lookup_result='found_in_open_orders')

        # Absence from the open list cannot prove cancellation: the order
        # could have filled, and fills and history can lag independently.
        history = self.info.historical_orders(self.identity.account)
        if not isinstance(history,list):
            raise Reject('invalid historical orders response')
        for row in history:
            order = row['order']
            if order.get('oid') != order_id:
                continue
            verify(order)
            if number(order['origSz'], True) != quantity:
                raise Reject('maker reconciliation original size mismatch')
            status = row['status']
            if maker_terminal(status.lower()):
                reported = exact_sum((quantity, number(order['sz']).copy_negate()))
                if reported < total or reported > quantity:
                    raise Reject('maker reconciliation cumulative size mismatch')
                if reported == total:
                    return dict(status=status, order_id=order_id, filled_base=str(reported))
            break
        return None

    async def fills(self, order_id):
        self.authority.require_read(self.identity)
        rows=self.info.user_fills(self.identity.account)
        if not isinstance(rows,list) or len(rows)>=2000:
            raise Reject('fill history incomplete; time-window pagination required')
        return self._normalize_fills(order_id, rows)

    def _normalize_fills(self, order_id, rows):
        out=[]
        for r in rows:
            if r['oid']==order_id:
                if r['coin']!=self.market.symbol:
                    raise Reject('fill market/fee currency mismatch')
                from .fill_fees import fee_fields
                out.append(dict(id=str(r['tid']),quantity=str(number(r['sz'],True)),
                                price=str(number(r['px'],True)),**fee_fields(r.get('fee'),r.get('feeToken'),'USDC',
                                    optional=getattr(self.authority,'independent',False))))
                if type(r.get('time')) is int and r['time']>0:
                    out[-1]['executed_at']=str(number(r['time'])/1000)
        if len({r['id'] for r in out})!=len(out):raise Reject('duplicate fill ids')
        return out

    async def submit(self, order):
        from hyperliquid.utils.signing import order_request_to_order_wire,order_wires_to_order_action,sign_l1_action
        from hyperliquid.utils.types import Cloid
        self.authority.check(self.identity,self.market.symbol,self.market.market_id,order)
        self.market.validate(order.quantity,order.price)
        request=dict(coin=self.market.symbol,is_buy=order.side=='buy',sz=float(order.quantity),
                     limit_px=float(order.price),order_type={'limit':{'tif':'Alo' if order.kind=='LIMIT' else 'Ioc'}},
                     reduce_only=order.reduce_only,cloid=Cloid.from_str(order.client_id))
        wire=order_request_to_order_wire(request,self.market.market_id)
        if number(wire['s'])!=order.quantity or number(wire['p'])!=order.price:
            raise Reject('SDK float conversion changed exact asset units')
        action=order_wires_to_order_action([wire],None,'na')
        nonce=self.ledger.reserve(order,int(time.time()*1000),monotonic=True)
        # Official signing, explicit expiry. Skip SDK _post_action debug(payload).
        expiry=int(time.time()*1000)+30000
        signature=sign_l1_action(self.exchange.wallet,action,None,nonce,expiry,True)
        try:
            raw=self.exchange.post('/exchange',dict(action=action,nonce=nonce,signature=signature,
                                                    vaultAddress=None,expiresAfter=expiry))
            statuses=raw['response']['data']['statuses'] if raw.get('status')=='ok' else []
            if len(statuses)!=1:raise ValueError('ambiguous ack')
            s=statuses[0]
            if 'error' in s:
                self.ledger.status(order.client_id,'REJECTED')
                return dict(status='REJECTED',filled_base=None)
            oid=s.get('resting',s.get('filled',{})).get('oid')
            if type(oid) is not int:raise ValueError('missing oid')
            self.ledger.status(order.client_id,'ACK_ONLY')
            self._last_ack = (order.client_id, oid)
            return dict(status='ACK_ONLY',order_id=oid,filled_base=None)
        except Exception:
            self.ledger.status(order.client_id,'UNKNOWN')
            return dict(status='UNKNOWN',filled_base=None)

    def close(self):
        self.ledger.close()
