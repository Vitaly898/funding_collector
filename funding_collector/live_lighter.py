"""Pinned official Lighter SDK private bridge for Core and Robinhood Chain.

Use sign_create_order + tx_api.send_tx to avoid SDK create_order debug logging of
signed payloads. Explicit nonce, API key, chain, zero attribution and base units.
The native signer library is process-global: one dedicated workload per process.
"""
import asyncio
import hashlib
import re
import threading
import time
from decimal import Decimal
from .domain import Reject,number
from .live import DEPLOYMENTS,OrderLedger


class LighterPrivate:
    supports_target_exit = True
    reserves_cancel_nonce = True

    def __init__(self, signer, account_api, identity, market, authority, journal):
        authority.require_read(identity)
        if (identity.deployment not in ('lighter-core-mainnet','lighter-rh-mainnet') or signer.url!=DEPLOYMENTS[identity.deployment][0]
                or signer.chain_id!=DEPLOYMENTS[identity.deployment][1] or signer.account_index!=int(identity.account)
                or list(signer.api_key_dict)!=[identity.api_key_index]
                or hashlib.sha256(bytes.fromhex(signer.api_key_dict[identity.api_key_index])).hexdigest()!=identity.signer
                or (market.symbol,market.market_id)!=(authority.symbol,authority.asset_id)
                or market.multiplier!=1 or not market.units_verified or market.quantity_unit!='base'
                or market.contract_type!='linear_perpetual' or market.raw.get('market_type')!='perp'):
            raise Reject('Core SDK deployment/account/API-key/market mismatch')
        self.signer,self.accounts,self.identity,self.market,self.authority=signer,account_api,identity,market,authority
        self._native_lock=threading.RLock()
        self._order_stream=None
        self.ledger=OrderLedger(journal,identity)
        self.ledger.db.execute('CREATE TABLE IF NOT EXISTS client_map (n INTEGER PRIMARY KEY AUTOINCREMENT,id TEXT UNIQUE NOT NULL)')
        self.ledger.db.commit()

    async def _call(self, awaitable):
        return await asyncio.wait_for(awaitable,timeout=15)

    def _auth(self):
        self.authority.require_read(self.identity)
        with self._native_lock:
            token,error=self.signer.create_auth_token_with_expiry(deadline=60,api_key_index=self.identity.api_key_index)
        if error or not token:raise Reject('Core auth unavailable')
        return token

    def start_order_stream(self, wake_event):
        """Signer-local notifications only: all fill proof stays on the REST path."""
        from .lighter_order_stream import OrderStream
        if self._order_stream is not None:return
        self._order_stream=OrderStream(self.identity.deployment,int(self.identity.account),
            self.market.market_id,self._auth,lambda:self.authority._until is None or time.monotonic()<self.authority._until,wake_event)
        self._order_stream.start()

    def _mapped(self, client_id, *, create=False):
        db=self.ledger.db
        if create:
            if self.ledger.nonce_history is not None:
                n=self.ledger.client_index(client_id)
                db.execute('INSERT OR IGNORE INTO client_map(n,id) VALUES (?,?)',(n,client_id))
            else:db.execute('INSERT OR IGNORE INTO client_map(id) VALUES (?)',(client_id,))
            db.commit()
        row=db.execute('SELECT n FROM client_map WHERE id=?',(client_id,)).fetchone()
        if not row or not 1 <= row[0] < 2**48:raise Reject('unmapped/out-of-range Core client id')
        return row[0]

    @staticmethod
    def _ok(response):
        if response.code!=200:raise Reject('Core response not successful; no inference of empty data')
        return response

    async def _next_nonce(self):
        response=self._ok(await self._call(self.signer.tx_api.next_nonce(
            account_index=int(self.identity.account),api_key_index=self.identity.api_key_index)))
        return response.nonce

    async def ready_nonce(self):
        history=getattr(self.ledger,'nonce_history',None)
        nonce=await self._next_nonce()
        if history is None or history.lighter_ready(nonce):return nonce
        # A lost response is not proof of rejection. Look up only the exact
        # signed transaction; even a matching transaction is not fill proof.
        pending=history.db.execute("SELECT id,tx_hash,tx_type,phase FROM lighter_dispatch WHERE scope=? AND nonce=? "
                                   "AND phase IN ('sending','ack')",(history.scope,nonce)).fetchone()
        if pending and pending[3]=='sending':
            ident,tx_hash,kind,_=pending
            try:
                tx=self._ok(await asyncio.wait_for(self.signer.tx_api.tx(by='hash',value=tx_hash),timeout=3))
                if (tx.hash,tx.type,tx.account_index,tx.api_key_index,tx.nonce)!=(
                        tx_hash,kind,int(self.identity.account),self.identity.api_key_index,nonce):
                    raise Reject('Lighter transaction scope mismatch')
            except Exception:
                raise Reject('lighter_nonce_conflict') from None
            history.lighter_ack(ident)
        if pending:
            # A successful send and the nextNonce replica may briefly disagree.
            # Retry reads only; no transaction is retried or skipped.
            for delay in (.15,.35):
                await asyncio.sleep(delay)
                updated=await asyncio.wait_for(self._next_nonce(),timeout=2)
                if history.lighter_ready(updated):return updated
        raise Reject('lighter_nonce_conflict')

    async def _send_signed(self, ident, kind, info, tx_hash):
        history=self.ledger.nonce_history
        if history is not None:
            if not isinstance(tx_hash,str) or not re.fullmatch('[0-9a-f]{80}',tx_hash):
                raise Reject('invalid signed Lighter transaction hash')
            history.lighter_sending(ident,tx_hash,kind)
        self._ok(await self._call(self.signer.tx_api.send_tx(tx_type=kind,tx_info=info)))
        if history is not None:history.lighter_ack(ident)

    async def leverage_state(self,target):
        from .leverage import observation
        raw=self._ok(await self._call(self.accounts.account(by='index',value=self.identity.account,active_only=False)))
        if len(raw.accounts)!=1 or raw.accounts[0].account_index!=int(self.identity.account) or raw.next_cursor:
            raise Reject('incomplete account settings')
        rows=[p for p in raw.accounts[0].positions if p.market_id==self.market.market_id]
        meta=self.market.raw
        if rows:
            if len(rows)!=1 or rows[0].symbol!=self.market.symbol:raise Reject('market leverage identity mismatch')
            fraction=number(rows[0].initial_margin_fraction,True)*100
            mode=rows[0].margin_mode
        else:
            fraction=number(meta['default_initial_margin_fraction'],True)
            mode=meta['market_config']['market_margin_mode']
        if mode not in (0,1):raise Reject('unknown Lighter margin mode')
        return observation(10000/fraction,10000/number(meta['min_initial_margin_fraction'],True),
            'isolated' if mode else 'cross',target,effective=number(10000)/max(1,-(-10000//target)))

    async def set_leverage(self,target,mode):
        from uuid import uuid4
        key=self.identity.api_key_index
        ident='leverage:'+uuid4().hex
        next_nonce=await self.ready_nonce()
        try:
            nonce=self.ledger.nonce_history.reserve(ident,next_nonce,lighter_dispatch=True)
        except Reject as error:
            if str(error)=='account/key nonce reused or regressed':
                raise Reject('lighter_nonce_conflict') from None
            raise
        with self._native_lock:
            kind,info,tx_hash,error=self.signer.sign_update_leverage(market_index=self.market.market_id,
                fraction=-(-10000//target),margin_mode=int(mode=='isolated'),nonce=nonce,api_key_index=key)
        if error or not info:raise Reject('leverage signing failed')
        await self._send_signed(ident,kind,info,tx_hash)

    async def positions(self):
        self.authority.require_read(self.identity)
        raw=self._ok(await self._call(self.accounts.account(by='index',value=self.identity.account)))
        if len(raw.accounts)!=1 or raw.accounts[0].account_index!=int(self.identity.account):
            raise Reject('account positions identity mismatch')
        return [dict(symbol=p.symbol,quantity=str(number(p.position)*p.sign)) for p in raw.accounts[0].positions]

    async def account_fees(self):
        """Own-account perpetual rates; official typed accountLimits, no generic RPC.

        https://docs.lighter.xyz/api/account/accountlimits
        Fee ticks use 1e6 per unit (100 ticks per basis point), as trade fees do.
        """
        import time
        from dataclasses import asdict
        self.authority.require_read(self.identity)
        client=self.signer.api_client
        if (self.accounts.api_client is not client
                or client.configuration.host.rstrip('/')!=DEPLOYMENTS[self.identity.deployment][0]
                or self.signer.url!=DEPLOYMENTS[self.identity.deployment][0]
                or self.signer.account_index!=int(self.identity.account)):
            raise Reject('fee account/deployment mismatch')
        raw=self._ok(await self._call(self.accounts.account_limits(
            account_index=int(self.identity.account),authorization=self._auth(),_request_timeout=15)))
        rates=[raw.current_maker_fee_tick,raw.current_taker_fee_tick]
        if (any(type(v) is not int or not 0<=v<=10000 for v in rates)
                or not isinstance(raw.user_tier,str) or not 1<=len(raw.user_tier)<=80):
            raise Reject('unverified account fee ticks')
        return dict(source='lighter.accountLimits',identity=asdict(self.identity),
                    symbol=self.market.symbol,asset_id=self.market.market_id,product='linear_perpetual',
                    unit='bps',maker_fee_bps=str(Decimal(rates[0])/100),
                    taker_fee_bps=str(Decimal(rates[1])/100),tier=raw.user_tier,observed_at=time.time())

    async def open_orders(self):
        raw=self._ok(await self._call(self.signer.order_api.account_active_orders(
            authorization=self._auth(),account_index=int(self.identity.account))))
        if any(o.owner_account_index!=int(self.identity.account) for o in raw.orders):
            raise Reject('working order account mismatch')
        return [o.model_dump() for o in raw.orders]

    async def _pages(self, method, field, **kwargs):
        cursor=None;rows=[];seen=set()
        for _ in range(100):
            raw=self._ok(await self._call(method(authorization=self._auth(),account_index=int(self.identity.account),
                            limit=100,cursor=cursor,**kwargs)))
            rows.extend(getattr(raw,field));cursor=raw.next_cursor
            if not cursor:return rows
            if cursor in seen:raise Reject('repeating history cursor; reconciliation incomplete')
            seen.add(cursor)
        raise Reject('history page bound exceeded; no complete fill claim')

    async def order_status(self, client_id):
        from .execution_failure import refusal_stage
        with refusal_stage('order_status_request'):
            n=self._mapped(client_id)
            if self._order_stream is not None:self._order_stream.track(n)
        with refusal_stage('lighter_active_orders'):
            active=self._ok(await self._call(self.signer.order_api.account_active_orders(
                authorization=self._auth(),account_index=int(self.identity.account),market_id=self.market.market_id)))
        with refusal_stage('order_status_validation'):
            matches=[o for o in active.orders if o.client_order_index==n]
        if not matches:
            with refusal_stage('lighter_inactive_orders'):
                inactive=await self._pages(self.signer.order_api.account_inactive_orders,'orders',market_id=self.market.market_id)
            with refusal_stage('order_status_validation'):
                matches=[o for o in inactive if o.client_order_index==n]
        with refusal_stage('order_status_validation'):
            if not matches:return dict(status='UNKNOWN',filled_base=None)
            if any(o.owner_account_index!=int(self.identity.account) or o.market_index!=self.market.market_id for o in matches):
                raise Reject('Core order account/market mismatch')
            if len({o.order_index for o in matches})!=1:raise Reject('ambiguous Core client order index')
            o=matches[-1]
            return dict(status=o.status,order_id=o.order_index,filled_base=str(number(o.filled_base_amount)))

    async def cancel_maker(self, client_id, order_id):
        from .stepwise import MAKER_OPEN, maker_terminal
        # A fill can race the worker's cancellation decision. Recheck the
        # exact owned order under the writer lock before reserving a nonce.
        current=await self.order_status(client_id)
        if str(current.get('order_id'))!=str(order_id):
            raise Reject('Lighter cancel target unavailable')
        status=current['status'].lower()
        if maker_terminal(status) or status=='filled':return
        if status not in MAKER_OPEN:raise Reject('Lighter cancel target not working')
        ident='cancel:'+client_id
        nonce=self.ledger.nonce_history.reserve(ident,await self.ready_nonce(),lighter_dispatch=True)
        with self._native_lock:
            kind,info,tx_hash,error=self.signer.sign_cancel_order(market_index=self.market.market_id,
                order_index=int(order_id),nonce=nonce,api_key_index=self.identity.api_key_index)
        if error or not info:raise Reject('cancel signing failed')
        await self._send_signed(ident,kind,info,tx_hash)

    async def fills(self, order_id):
        from .execution_failure import refusal_stage
        with refusal_stage('lighter_trade_history'):
            rows=await self._pages(self.signer.order_api.trades,'trades',sort_by='timestamp',sort_dir='desc',
                                  market_id=self.market.market_id,order_index=order_id,aggregate=False)
        with refusal_stage('fills_validation'):
            out=[];account=int(self.identity.account)
            for t in rows:
                ask=t.ask_account_id==account and t.ask_id==order_id
                bid=t.bid_account_id==account and t.bid_id==order_id
                if t.market_id!=self.market.market_id or ask==bid:raise Reject('Core fill market/account/order mismatch')
                maker=t.is_maker_ask==ask
                rate=t.maker_fee if maker else t.taker_fee
                integrator=t.integrator_maker_fee if maker else t.integrator_taker_fee
                if integrator is None:
                    # Core and RH can omit zero attribution fields. Our create-order wire
                    # always signs zero integrator fees; require the matched side's
                    # client index in our signer journal before using that fact.
                    collector=getattr(t,'integrator_maker_fee_collector_index' if maker
                                      else 'integrator_taker_fee_collector_index',None)
                    index=getattr(t,'ask_client_id' if ask else 'bid_client_id',None)
                    if type(index) is int and collector in (None,0):
                        owned=self.ledger.db.execute(
                            'SELECT 1 FROM client_map m JOIN orders o ON o.id=m.id '
                            "WHERE m.n=? AND json_extract(o.request,'$.side')=?",
                            (index,'sell' if ask else 'buy')).fetchone()
                        if owned:integrator=0
                # Fee ticks, NOT fee amounts: 1e6 = 100%; includes explicit integrator component.
                try:
                    if rate is None or integrator is None:raise Reject('Core fee data missing')
                    fee=str(number(t.usd_amount)*(number(rate)+number(integrator))/Decimal(1000000))
                except (Reject,ArithmeticError):
                    if not self.authority.independent:raise
                    fee=None
                out.append(dict(id=str(t.trade_id),quantity=str(number(t.size,True)),price=str(number(t.price,True)),
                                fee=fee,fee_currency='USDC' if fee is not None else None))
                if type(getattr(t,'timestamp',None)) is int and t.timestamp>0:
                    out[-1]['executed_at']=str(number(t.timestamp)/1000)
            if len({r['id'] for r in out})!=len(out):raise Reject('duplicate Core trade ids')
            return out

    async def submit(self, order):
        from .execution_failure import refusal_stage
        with refusal_stage('preflight_authority'):
            self.authority.check(self.identity,self.market.symbol,self.market.market_id,order)
        with refusal_stage('market_validation'):
            self.market.validate(order.quantity,order.price)
        with refusal_stage('client_mapping'):
            n=self._mapped(order.client_id,create=True)
        with refusal_stage('stream_tracking'):
            if self._order_stream is not None:self._order_stream.track(n)
        # Before any new signature fetch authoritative nextNonce. Never retry a reserved ID.
        with refusal_stage('nonce_request'):
            next_nonce=await self.ready_nonce()
        with refusal_stage('after_nonce_authority'):
            self.authority.check(self.identity,self.market.symbol,self.market.market_id,order)
        with refusal_stage('amount_encoding'):
            base=order.quantity/self.market.size_step;px=order.price/self.market.price_step
            if base!=base.to_integral_value() or px!=px.to_integral_value() or not 0 < px < 2**32 or not 0 < base < 2**63:
                raise Reject('Core integer price/base units overflow')
        with refusal_stage('reservation'):
            nonce=self.ledger.reserve(order,next_nonce,lighter_dispatch=True)
        try:
            self.authority.check(self.identity,self.market.symbol,self.market.market_id,order)
            with self._native_lock:
                self.authority.check(self.identity,self.market.symbol,self.market.market_id,order)
                tx_type,tx_info,tx_hash,error=self.signer.sign_create_order(market_index=self.market.market_id,
                client_order_index=n,base_amount=int(base),price=int(px),is_ask=order.side=='sell',
                order_type=0 if order.kind=='LIMIT' else 1,time_in_force=2 if order.kind=='LIMIT' else 0,
                reduce_only=order.reduce_only,trigger_price=0,order_expiry=-1 if order.kind=='LIMIT' else 0,
                integrator_account_index=0,integrator_taker_fee=0,integrator_maker_fee=0,
                self_trade_behavior_mode=0,self_trade_equality_mode=0,skip_nonce=0,
                nonce=nonce,api_key_index=self.identity.api_key_index)
            if error or not tx_info:raise ValueError('signing failed')
            self.authority.check(self.identity,self.market.symbol,self.market.market_id,order)
            await self._send_signed(order.client_id,tx_type,tx_info,tx_hash)
            self.ledger.status(order.client_id,'ACK_ONLY')
            return dict(status='ACK_ONLY',filled_base=None,client_order_index=n,tx_hash=tx_hash)
        except Exception:
            self.ledger.status(order.client_id,'UNKNOWN')
            return dict(status='UNKNOWN',filled_base=None,client_order_index=n)

    def close(self):
        stream,self._order_stream=self._order_stream,None
        if stream is not None:stream.close()
        self.ledger.close()
