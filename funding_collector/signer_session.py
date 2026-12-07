"""Linux local signer isolation. No HTTP registration or generic signing RPC.

Trusted parent/child use bounded JSON frames, credentials travel once through an
anonymous pipe, never argv/environment/disk. This is process isolation, NOT an OS
sandbox: same-user/root/dependency compromise remains out of scope. Python/SDK
immutable copies cannot be reliably erased; kill fences active authority.
"""
import asyncio
import ctypes
from dataclasses import dataclass
import json
import multiprocessing as mp
import os
import resource
import signal
import threading
import time
from types import SimpleNamespace
from .domain import Reject, number, exact_sum
from .execution_failure import refusal_stage, exception_failure, validate_failure, validate_submit_ack, ExecutionRefusal
from .live import Authority, Order
from .keystore import MAX_SECRET_BYTES, _decode_secret

ACK='ARM EXACT SCOPED ORDERS'
LIMIT=1024*1024


@dataclass(frozen=True)
class SessionSpec:
    identity: object
    symbol: str
    asset_id: int
    max_quantity: str
    max_notional: str
    max_slippage_bps: str
    journal: str
    artifacts: str
    fee_rate_cap: str | None = None
    allow_close: bool = False
    stepwise: dict | None = None

    def __post_init__(self):
        asset=self.asset_id
        if isinstance(asset,str):
            import re
            if not re.fullmatch(r'0|[1-9][0-9]{0,77}',asset):raise Reject('canonical bounded metadata asset ID required')
            asset=int(asset)
        if type(asset) is not int or not 0<=asset<2**256:raise Reject('typed bounded metadata asset ID required')
        object.__setattr__(self,'asset_id',asset)
        if self.identity.deployment=='extended-mainnet-starknet':
            if self.fee_rate_cap is None or not 0<=number(self.fee_rate_cap)<=1:
                raise Reject('Extended requires explicit fractional fee rate cap')
        elif self.fee_rate_cap is not None:
            raise Reject('fee rate cap only supported for Extended')

    def authority(self):
        from .stepwise import independent
        return Authority(self.identity,self.symbol,self.asset_id,self.max_quantity,self.max_notional,self.max_slippage_bps,allow_close=self.allow_close,
                         independent=bool(self.stepwise and independent(self.stepwise['policy'])))


def stepwise_budget(spec):
    """Bind all approved scope and cost assumptions, not only aggregate totals."""
    import hashlib
    from dataclasses import asdict
    from decimal import ROUND_CEILING
    policy=spec.stepwise['policy']
    digest=hashlib.sha256(json.dumps(asdict(spec),sort_keys=True,separators=(',',':')).encode()).hexdigest()
    from .stepwise import independent, quantities, INDEPENDENT
    if independent(policy):
        return dict(grant_id=digest,total_quantity=policy['total_target'],
                    max_orders=len(quantities(policy,())),mode=INDEPENDENT)
    return dict(grant_id=digest,total_quantity=policy['total_target'],total_notional=spec.max_notional,
                max_orders=int((number(policy['total_target'])/number(policy['per_order_step'])).to_integral_value(rounding=ROUND_CEILING)))


def _send(conn, value):
    raw=json.dumps(value,separators=(',',':')).encode()
    if len(raw)>LIMIT:raise Reject('signer frame too large')
    conn.send_bytes(raw)


def _receive(conn):
    return json.loads(conn.recv_bytes(LIMIT))


def validate_read_result(method, value):
    """Validate the existing normalized read contract, never a raw SDK body.

    This grants no authority and does not infer a fill from a status or ACK.
    Unknown status tokens fail closed instead of becoming persisted remote text.
    """
    def ident(v):
        return ((type(v) is int and 0 <= v < 2**256) or
                (type(v) is str and 1 <= len(v) <= 80 and v.isascii()
                 and all(c.isalnum() or c in '-_:' for c in v)))
    def numeric(v, positive=False):
        if type(v) is not str or len(v)>256:
            raise Reject('invalid normalized observation')
        number(v, positive)
    if method=='order_status':
        statuses={'UNKNOWN','open','pending','filled','partially_filled','canceled','cancelled','expired','rejected',
                  'NEW','OPEN','PENDING','FILLED','PARTIALLY_FILLED','CANCELED','CANCELLED','EXPIRED','REJECTED','UNTRIGGERED',
                  'triggered','marginCanceled','vaultWithdrawalCanceled','openInterestCapCanceled',
                  'selfTradeCanceled','reduceOnlyCanceled','siblingFilledCanceled','delistedCanceled',
                  'liquidatedCanceled','scheduledCancel','canceled-post-only','canceled-reduce-only',
                  'canceled-position-not-allowed','canceled-margin-not-allowed','canceled-too-much-slippage',
                  'canceled-not-enough-liquidity','canceled-self-trade','canceled-expired','canceled-oco',
                  'in-progress','canceled-child','canceled-liquidation','canceled-invalid-balance'}
        if (type(value) is not dict or not {'status'} <= set(value) <= {'status','order_id','filled_base'}
                or type(value['status']) is not str or value['status'] not in statuses
                or ('order_id' in value and not ident(value['order_id']))):
            raise Reject('invalid normalized observation')
        if value.get('filled_base') is not None: numeric(value['filled_base'])
        return dict(value)
    if method!='fills' or type(value) is not list:
        raise Reject('invalid normalized observation')
    for row in value:
        required={'id','quantity','price','fee','fee_currency'}
        if (type(row) is not dict or not required <= set(row) <= required|{'executed_at'}
                or not ident(row['id']) or type(row['fee_currency']) is not str
                or row['fee_currency'] not in ('USD','USDC','USDT')):
            raise Reject('invalid normalized observation')
        for field in ('quantity','price','fee','executed_at'):
            if field in row: numeric(row[field],field!='fee')
    return [dict(row) for row in value]


class StepwiseFillProof:
    """Child-owned authenticated observations, bound to the exact reserved grant.

    No RPC accepts evidence. Status and trades come from the scoped adapter, and
    FULL sqlite commits survive signer restart. Contradictions poison evidence;
    neither ACKs nor positions nor a parent-provided flag can confirm execution.
    """
    def __init__(self, spec, ledger):
        self.spec, self.db = spec, ledger.db
        self.grant = stepwise_budget(spec)['grant_id']
        self.db.execute('CREATE TABLE IF NOT EXISTS stepwise_fills (id TEXT PRIMARY KEY, evidence TEXT NOT NULL)')
        self.db.commit()

    def save(self, ident, evidence):
        self.db.execute('INSERT OR REPLACE INTO stepwise_fills VALUES (?,?)',
                        (ident, json.dumps(evidence, sort_keys=True)))
        self.db.commit()

    def invalidate(self, *, client=None, order_id=None):
        for ident, raw in self.db.execute('SELECT id, evidence FROM stepwise_fills').fetchall():
            e = json.loads(raw)
            if ident == client or (order_id is not None and e.get('order_id') == str(order_id)):
                e.update(confirmed=False, invalid=True)
                self.save(ident, e)

    def status(self, ident, status):
        row = self.db.execute('SELECT request FROM orders WHERE id=?', (ident,)).fetchone()
        if row is None: raise Reject('status outside reserved child scope')
        old = self.db.execute('SELECT evidence FROM stepwise_fills WHERE id=?', (ident,)).fetchone()
        e: dict = json.loads(old[0]) if old else dict(grant=self.grant, request=row[0], trades={}, invalid=False)
        oid = status.get('order_id')
        oid = str(oid) if oid is not None else None
        filled = status.get('filled_base')
        filled = str(number(filled)) if filled is not None else None
        if (e['grant'] != self.grant or e['request'] != row[0]
                or ('order_id' in e and e['order_id'] != oid)
                or (filled is not None and (number(filled) < exact_sum(number(f['quantity']) for f in e['trades'].values())
                                            or number(filled) > number(json.loads(row[0])['quantity'])))):
            e['invalid'] = True
        if e.get('confirmed') and str(status['status']).lower() != 'filled': e['invalid'] = True
        e.update(status=str(status['status']).lower(), order_id=oid, filled_base=filled, confirmed=False)
        self.save(ident, e)
        if e['invalid']: raise Reject('changed authoritative order identity/history')

    def fills(self, order_id, rows):
        matches = [(ident, json.loads(raw)) for ident, raw in
                   self.db.execute('SELECT id, evidence FROM stepwise_fills')
                   if json.loads(raw).get('order_id') == str(order_id)]
        if len(matches) != 1: raise Reject('fills require one authenticated reserved order status')
        ident, e = matches[0]
        try:
            if e['invalid']: raise Reject('invalidated fill history')
            current = {r['id']: dict(r) for r in rows}
            if len(current) != len(rows) or any(not k for k in current): raise Reject('duplicate/missing trade ID')
            for key, old in e['trades'].items():
                new = current.get(key)
                economic = lambda f: {k: v for k, v in f.items() if k != 'executed_at'}
                if new is None or economic(old) != economic(new): raise Reject('trade history lost/changed')
                if 'executed_at' in old:
                    if 'executed_at' in new and old['executed_at'] != new['executed_at']: raise Reject('trade time changed')
                    new['executed_at'] = old['executed_at']
            for other, raw in self.db.execute('SELECT id, evidence FROM stepwise_fills'):
                if other != ident and set(current).intersection(json.loads(raw)['trades']): raise Reject('trade reused across children')
            target = number(json.loads(e['request'])['quantity'], True)
            total = exact_sum(number(f['quantity'], True) for f in current.values())
            if total > target: raise Reject('trade overfill')
            reported = e['filled_base']
            complete = e['status'] == 'filled' and total == target
            if complete and reported is not None and number(reported) != target:
                raise Reject('status/trade conservation mismatch')
            e.update(trades=current, confirmed=complete)
            self.save(ident, e)
        except Exception:
            self.invalidate(client=ident)
            raise


def require_stepwise_fill_proof(db, spec, ident, request):
    """Read-only boundary check; old/absent evidence is never a confirmation."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='stepwise_fills'").fetchone():
        raise Reject('child has no authenticated full-fill proof')
    row = db.execute('SELECT evidence FROM stepwise_fills WHERE id=?', (ident,)).fetchone()
    if row is None: raise Reject('child has no authenticated full-fill proof')
    e = json.loads(row[0])
    if (e['grant'] != stepwise_budget(spec)['grant_id'] or json.loads(e['request']) != request
            or not e['confirmed'] or e['invalid'] or e['status'] != 'filled' or e['order_id'] is None
            or exact_sum(number(f['quantity'], True) for f in e['trades'].values()) != number(request['quantity'], True)):
        raise Reject('child lacks exact authenticated full-fill proof')


def _child(conn, spec, factory, until, parent_pid, read_only=False, wake_event=None):
    # Fail closed on unsupported OS. Block SDK stdout/stderr and core dumps.
    try:
        resource.setrlimit(resource.RLIMIT_CORE,(0,0))
        libc=ctypes.CDLL(None,use_errno=True)
        if libc.prctl(1,signal.SIGKILL)!=0 or libc.prctl(4,0)!=0:raise RuntimeError()
        if os.getppid()!=parent_pid:os._exit(1)
        fd=os.open(os.devnull,os.O_WRONLY)
        os.dup2(fd,1);os.dup2(fd,2);os.close(fd)
        if until is not None:
            timer=threading.Timer(max(0,until-time.monotonic()),lambda:os._exit(0))
            timer.daemon=True;timer.start()
        secret=bytearray(conn.recv_bytes(MAX_SECRET_BYTES))
        async def run_bridge(bridge,snapshot):
            proof = None
            fee_observation = None
            if not read_only:
                if until is None:bridge.authority.arm_operation(ACK)
                else:bridge.authority.arm(ACK,lifetime=max(1,min(900,int(until-time.monotonic()))))
            m=bridge.market
            if (bridge.identity!=spec.identity or (m.symbol,m.market_id)!=(spec.symbol,spec.asset_id)):
                raise Reject('factory scope mismatch')
            if not read_only and getattr(getattr(bridge, 'ledger', None), 'budget', None) and not spec.stepwise:
                raise Reject('saved aggregate grant requires identical stepwise authorization')
            if spec.stepwise and not read_only:
                from decimal import ROUND_CEILING
                from .supervised import public_snapshot
                from .live import Identity
                counter_data=dict(spec.stepwise['counter'])
                counter_data['identity']=Identity(**counter_data['identity'])
                counter_spec=SessionSpec(**counter_data)
                def grant_guard(order):
                    if spec.stepwise.get('server_auto'):
                        from .entry_cost_policy import require_fee_bound
                        require_fee_bound(spec,fee_observation)
                    own=snapshot()
                    # A confirmed directional maker already passed the paired gate.
                    # Its immutable fill proof is still required below, but a maker
                    # public outage must not block the risk-reducing opposite IOC.
                    from .stepwise import independent
                    directional_hedge = (spec.stepwise['role']=='hedge'
                                         and (independent(spec.stepwise['policy']) or spec.stepwise['policy'].get('pricing_rule') in ('DIRECTIONAL_V1', 'OWN_VENUE_OFFSET_V1')))
                    counter=None if independent(spec.stepwise['policy']) or directional_hedge else public_snapshot(counter_spec)
                    step = validate_stepwise_order(spec,bridge,own,counter,order)
                    validate_stepwise_reservation(spec, bridge.ledger, own, counter, order, step)
                    validate_snapshot(bridge,own,order,stepwise_spec=spec)
                    bridge.authority.check(spec.identity,spec.symbol,spec.asset_id,order)
                bridge.ledger.bind_budget(stepwise_budget(spec),guard=grant_guard)
                proof = StepwiseFillProof(spec, bridge.ledger)
            stream_start=getattr(bridge,'start_order_stream',None)
            if not read_only and wake_event is not None and stream_start is not None:
                stream_start(wake_event)
            _send(conn,dict(ok=True,market=dict(symbol=m.symbol,market_id=m.market_id,size_step=str(m.size_step))))
            while until is None or time.monotonic()<until:
                request=_receive(conn)
                method, arg = None, None
                try:
                    if not isinstance(request,dict) or set(request)!={'method','arg'}:raise Reject('typed RPC required')
                    method,arg=request['method'],request['arg']
                    if read_only and method not in ('positions','open_orders','registration','account_fees'):
                        raise Reject('read-only signer forbids execution')
                    if method=='submit':
                        if not isinstance(arg,dict) or set(arg)!=set(Order.__dataclass_fields__):raise Reject('typed order required')
                        order=Order(**arg)
                        with refusal_stage('preflight_authority'):
                            bridge.authority.check(spec.identity,spec.symbol,spec.asset_id,order)
                        # Guard is implemented below; hydration tests never contact network.
                        with refusal_stage('initial_snapshot'):
                            validate_snapshot(bridge,snapshot(),order,stepwise_spec=spec)
                        if spec.stepwise and spec.stepwise.get('server_auto'):
                            from .entry_cost_policy import read_fees, require_fee_bound
                            with refusal_stage('account_fees'):
                                fee_observation=require_fee_bound(spec,await read_fees(bridge,spec))
                        with refusal_stage('adapter_submit'):
                            result=await bridge.submit(order)
                        # Only Lighter's known private tx hash is discarded. Every
                        # other extra field or malformed value fails closed.
                        if (type(result) is dict and spec.identity.deployment in
                                ('lighter-core-mainnet','lighter-rh-mainnet')):
                            result={k:v for k,v in result.items() if k!='tx_hash'}
                        result=validate_submit_ack(result)
                    elif method=='close_quote':
                        result=make_close_quote(bridge,snapshot(),arg)
                    elif method=='registration' and arg is None:
                        await bridge.registration()
                        result=True
                    elif method=='account_fees' and arg is None:
                        from .entry_cost_policy import read_fees
                        result=await read_fees(bridge,spec)
                    elif method in ('positions','open_orders') and arg is None:
                        result=await getattr(bridge,method)()
                        if method=='positions':result=[dict(symbol=r['symbol'],quantity=str(number(r['quantity']))) for r in result]
                        else:result=[{} for _ in result]  # worker needs only emptiness
                    elif method=='order_status' and isinstance(arg,str) and len(arg)<=80:
                        try:
                            with refusal_stage('order_status_request'):
                                result=await bridge.order_status(arg)
                            with refusal_stage('order_status_validation'):
                                result={k:result[k] for k in ('status','order_id','filled_base') if k in result}
                                result=validate_read_result('order_status',result)
                            with refusal_stage('status_proof_validation'):
                                if proof: proof.status(arg, result)
                        except Exception:
                            with refusal_stage('status_proof_validation'):
                                if proof: proof.invalidate(client=arg)
                            raise
                    elif method=='fills' and type(arg) in (int,str):
                        with refusal_stage('fills_request'):
                            rows=await bridge.fills(arg)
                        with refusal_stage('fills_validation'):
                            fee_currency={'extended-mainnet-starknet':'USD','aster-mainnet':'USDT'}.get(spec.identity.deployment,'USDC')
                            result=[dict(id=str(r['id']),quantity=str(number(r['quantity'],True)),price=str(number(r['price'],True)),
                                         fee=str(number(r['fee'])),fee_currency=fee_currency) for r in rows if r['fee_currency']==fee_currency]
                            if len(result)!=len(rows):raise Reject('unsupported fee')
                            for source,fill in zip(rows,result):
                                if source.get('executed_at') is not None:
                                    fill['executed_at']=str(number(source['executed_at'],True))
                            result=validate_read_result('fills',result)
                        with refusal_stage('fill_proof_validation'):
                            if proof: proof.fills(arg, result)
                    else:raise Reject('operation not allowlisted')
                    _send(conn,dict(ok=True,result=result))
                except Exception as error:
                    try:
                        with refusal_stage('fill_proof_validation'):
                            if proof and method == 'fills': proof.invalidate(order_id=arg)
                    except Exception as invalidation_error:
                        error=invalidation_error
                    failure=exception_failure(error) if method in ('submit','order_status','fills') else None
                    _send(conn,dict(ok=False, failure=failure) if failure else dict(ok=False))
        async def serve():
            try:
                credentials=_decode_secret(spec.identity,secret)
                bridge,snapshot=factory(spec,credentials)
            finally:
                for i in range(len(secret)):secret[i]=0
            del credentials
            try:
                await run_bridge(bridge,snapshot)
            finally:
                close=getattr(bridge,'close',None)
                if close is not None:
                    result=close()
                    if hasattr(result,'__await__'):await result
        asyncio.run(serve())
    except BaseException:
        try:_send(conn,dict(ok=False))
        except BaseException:pass
    finally:conn.close()


def validate_stepwise_order(spec, bridge, own, counter, order):
    """Signer-side fresh pair-cost gate and exact deterministic child scope."""
    from .stepwise import quantities,price_step,independent
    from .stepwise_worker import client_id
    g=spec.stepwise
    if not g:raise Reject('explicit stepwise grant required')
    if counter is None:
        if not independent(g['policy']) and (g['role']!='hedge' or g['policy'].get('pricing_rule') not in ('DIRECTIONAL_V1', 'OWN_VENUE_OFFSET_V1')):
            raise Reject('fresh countervenue required outside directional hedge')
        # Fixed quantities come from the approved policy, validated against the
        # current hedge market only; never invent substitute maker metadata.
        plan=quantities(g['policy'],(own[0],))
    else:
        counter_spec=g['counter'];cm=counter[0]
        if (cm.symbol,cm.market_id)!=(counter_spec['symbol'],counter_spec['asset_id']):raise Reject('countervenue metadata identity changed')
        plan=quantities(g['policy'],(own[0],cm))
    # Derive the only eligible index rather than scanning a user-sized plan.
    if independent(g['policy']):
        count=bridge.ledger.db.execute('SELECT COUNT(*) FROM orders').fetchone()[0]
        candidates=range(count,min(count+1,len(plan)))
    else:candidates=range(len(plan))
    matches=[n for n in candidates if order.client_id==client_id(g['scope'],g['intent_id'],n,g['role'])]
    if len(matches)!=1:raise Reject('order outside exact deterministic child grant')
    step=matches[0];primary=g['role']=='primary'
    side=g['side'] if primary else ('sell' if g['side']=='buy' else 'buy')
    if (order.side!=side or order.quantity!=plan[step] or order.reduce_only
            or order.kind!=('LIMIT' if primary else 'MARKET')):raise Reject('child role/quantity mismatch')
    if primary and not independent(g['policy']):
        quote=price_step(g['policy'],g['side'],order.quantity,own,counter,deployment=spec.identity.deployment)
        if quote is None or (side=='buy' and order.price>quote['primary_price']) or (side=='sell' and order.price<quote['primary_price']):
            raise Reject('fresh after-cost entry edge outside grant')
    return step


def paired_stepwise_spec(spec):
    """Reconstruct the reciprocal immutable grant, including its original journal."""
    from dataclasses import asdict, replace
    from .live import Identity
    data = dict(spec.stepwise['counter'])
    data['identity'] = Identity(**data['identity'])
    grant = dict(spec.stepwise, role='hedge' if spec.stepwise['role']=='primary' else 'primary',
                 counter=asdict(replace(spec, stepwise=None)))
    return replace(SessionSpec(**data), stepwise=grant)


def read_stepwise_reservations(spec, *, allow_unbound_empty=False, require_confirmed=False):
    """Read only the exact bound counter journal; absence is NOT an empty grant."""
    import sqlite3
    from pathlib import Path
    root = Path(spec.journal)
    path = root/'orders.sqlite3'
    if root.is_symlink() or path.is_symlink() or not path.is_file():
        raise Reject('counter grant journal unavailable; no maker')
    db = sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True, timeout=1)
    try:
        scope = db.execute('SELECT value FROM scope WHERE id=1').fetchone()
        if not scope or json.loads(scope[0]) != list(spec.identity.nonce_scope):
            raise Reject('counter journal scope mismatch')
        has_budget = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='budget'").fetchone()
        budget = db.execute('SELECT value FROM budget WHERE id=1').fetchone() if has_budget else None
        if budget is None and allow_unbound_empty and not db.execute('SELECT 1 FROM orders').fetchone():
            return []  # read-only account-check can have initialized an empty legacy ledger
        if not budget or json.loads(budget[0]) != stepwise_budget(spec):
            raise Reject('counter immutable grant mismatch')
        rows = [(ident, json.loads(raw), status) for ident, raw, status in
                db.execute('SELECT id, request, status FROM orders')]
        if require_confirmed:
            for ident, request, _ in rows: require_stepwise_fill_proof(db, spec, ident, request)
        return rows
    finally:
        db.close()


def validate_stepwise_reservation(spec, ledger, own, counter, order, step):
    """Called inside own BEGIN IMMEDIATE, before reserve/sign/send.

    Both journals must already be bound. Hedge n requires fully confirmed primary n;
    primary n requires exactly n fully confirmed predecessors on BOTH legs. Thus a
    concurrent hedge cannot consume the checked remainder before primary n is
    committed (and a second primary writer cannot acquire the owned ledger).
    PENDING/UNKNOWN never free budget and block a new maker. No counter writer
    is instantiated and no lock is dropped to read its committed observations.
    """
    from .stepwise import quantities, check_remaining_budget, independent, executable_depth
    from .stepwise_worker import client_id
    if counter is None and not independent(spec.stepwise['policy']) and (spec.stepwise['role']!='hedge'
                            or spec.stepwise['policy'].get('pricing_rule') not in ('DIRECTIONAL_V1', 'OWN_VENUE_OFFSET_V1')):
        raise Reject('fresh countervenue required outside directional hedge')
    markets = (own[0],) if counter is None else (own[0], counter[0])
    paired = paired_stepwise_spec(spec)
    own_rows = [(ident, json.loads(raw), status) for ident, raw, status in
                ledger.db.execute('SELECT id, request, status FROM orders')]
    counter_rows = read_stepwise_reservations(paired, require_confirmed=True)
    for ident, request, _ in own_rows:
        require_stepwise_fill_proof(ledger.db, spec, ident, request)
    primary = spec.stepwise['role']=='primary'
    for leg, rows, count in ((spec, own_rows, step), (paired, counter_rows, step if primary else step+1)):
        plan = quantities(leg.stepwise['policy'], markets)
        expected = {client_id(leg.stepwise['scope'], leg.stepwise['intent_id'], n, leg.stepwise['role']): plan[n]
                    for n in range(count)}
        if len(rows)!=count or {ident for ident, _, _ in rows}!=set(expected):
            raise Reject('nonsequential or ambiguous paired reservations')
        side = leg.stepwise['side']
        if leg.stepwise['role']=='hedge': side = 'sell' if side=='buy' else 'buy'
        for ident, request, status in rows:
            if (status in ('PENDING','UNKNOWN','REJECTED') or number(request['quantity'], True)!=expected[ident]
                    or request['side']!=side or request['kind']!=('LIMIT' if leg.stepwise['role']=='primary' else 'MARKET')
                    or request['reduce_only']!='False'):
                raise Reject('unresolved or mismatched paired reservation')
    check_remaining_budget(spec.authority(), order.quantity, order.price, [r for _, r, _ in own_rows])
    if primary and counter is not None:
        side = 'sell' if order.side=='buy' else 'buy'
        depth = executable_depth(spec.stepwise['policy'], counter[1], side, order.quantity)
        counter[0].validate(order.quantity, depth['worst_price'])
        check_remaining_budget(paired.authority(), order.quantity, depth['worst_price'], [r for _, r, _ in counter_rows])


def make_close_quote(bridge, snapshot, arg):
    if not isinstance(arg,dict) or set(arg)!={'side','quantity'} or arg['side'] not in ('buy','sell'):
        raise Reject('exact close quote required')
    market,book,_=snapshot
    quantity=number(arg['quantity'],True)
    depth=book.walk(arg['side'],quantity,time.time(),3)
    reference=(book.sides['bids'][0][0]+book.sides['asks'][0][0])/2
    order=Order('0x'+'00'*16,arg['side'],quantity,depth['worst_price'],reference,'MARKET',reduce_only=True)
    bridge.authority.check(bridge.identity,market.symbol,market.market_id,order)
    validate_snapshot(bridge,snapshot,order)
    return dict(price=str(order.price),reference_price=str(order.reference_price))


def validate_snapshot(bridge, snapshot, order, *, stepwise_spec=None):
    """Reject changed units, stale depth and unprotected/crossing orders."""
    market, book, _ = snapshot
    expected = bridge.market
    fields = ('symbol', 'market_id', 'base_asset', 'quote_asset', 'contract_type',
              'quantity_unit', 'multiplier', 'units_verified', 'size_step',
              'price_step', 'min_size', 'min_quote', 'order_quote_limit')
    if any(getattr(market, name) != getattr(expected, name) for name in fields):
        raise Reject('market metadata changed; review scope again')
    market.validate(order.quantity, order.price)
    from .stepwise import independent, executable_depth
    grant = stepwise_spec.stepwise if stepwise_spec is not None else None
    if grant is not None and independent(grant['policy']):
        executable_depth(grant['policy'], book, order.side, order.quantity)
        bid, ask = book.sides['bids'][0][0], book.sides['asks'][0][0]
        if order.kind == 'LIMIT' and ((order.side == 'buy' and order.price >= ask)
                                     or (order.side == 'sell' and order.price <= bid)):
            raise Reject('post-only limit crosses book')
        return
    depth = book.walk(order.side, order.quantity, time.time(), 3)
    bid, ask = book.sides['bids'][0][0], book.sides['asks'][0][0]
    midpoint = (bid + ask) / 2
    from .stepwise import DIRECTIONAL, OWN_VENUE_OFFSET, validate_policy
    grant = stepwise_spec.stepwise if stepwise_spec is not None else None
    directional_maker = (grant is not None and grant['role'] == 'primary'
                         and grant['policy'].get('pricing_rule') == DIRECTIONAL
                         and order.kind == 'LIMIT')
    own_offset_maker = (grant is not None and grant['role'] == 'primary'
                        and grant['policy'].get('pricing_rule') == OWN_VENUE_OFFSET
                        and order.kind == 'LIMIT')
    if own_offset_maker:
        validate_policy(grant['policy'])
        # The worker and signer read different fresh snapshots. Keep the existing
        # reference deviation ceiling; exact equality would reject every small tick.
        # The independent paired guard still enforces the current own-offset price.
        if abs(order.reference_price / depth['vwap'] - 1) * 10000 > bridge.authority.max_slippage_bps:
            raise Reject('own maker reference differs from fresh executable own VWAP')
    elif directional_maker:
        validate_policy(grant['policy'])
        if order.reference_price != order.price:
            raise Reject('directional maker reference must equal passive limit')
    elif abs(order.reference_price / midpoint - 1) * 10000 > bridge.authority.max_slippage_bps:
        raise Reject('reference price differs from fresh book')
    if order.kind == 'LIMIT':
        if (order.side == 'buy' and order.price >= ask) or (order.side == 'sell' and order.price <= bid):
            raise Reject('post-only limit crosses book')
    elif ((order.side == 'buy' and order.price < depth['worst_price'])
          or (order.side == 'sell' and order.price > depth['worst_price'])):
        raise Reject('protection price cannot cover visible target depth')
    if order.quantity * max(order.price, depth['worst_price']) > bridge.authority.max_notional:
        raise Reject('fresh depth exceeds notional scope')


class SignerSession:
    def __init__(self, vault, spec, *, factory=None):
        self.vault,self.spec=vault,spec
        self.identity=spec.identity;self.authority=spec.authority()
        self.factory=factory;self._process=None;self._conn=None;self._timer=None
        self._rpc_lock=threading.Lock()
        self.wake_event=None
    def __repr__(self):return '<SignerSession credentials=REDACTED>'
    def __enter__(self):return self
    def __exit__(self,*args):self.close();self.vault.lock()
    @property
    def pid(self):return self._process.pid if self._process else None
    @property
    def alive(self):return self._process is not None and self._process.is_alive()
    def unlock(self, password, *, confirmation, lifetime):
        self._unlock(password,confirmation=confirmation,lifetime=lifetime,read_only=False)
    def unlock_readonly(self, password, *, lifetime=60):
        self._unlock(password,confirmation=None,lifetime=lifetime,read_only=True)
    def unlock_operation(self, password, *, confirmation):
        if not self.authority.independent:raise Reject('independent operation spec required')
        self._unlock(password,confirmation=confirmation,lifetime=None,read_only=False)
    def _unlock(self, password, *, confirmation, lifetime, read_only):
        self.close()
        operation=lifetime is None and not read_only and self.authority.independent
        if not operation and (type(lifetime) is not int or not 1<=lifetime<=900):raise Reject('bounded lifetime required')
        if not read_only:
            if operation:self.authority.arm_operation(confirmation)
            else:self.authority.arm(confirmation,lifetime=lifetime)
            self.authority.lock()
        try:
            self.vault.unlock(self.identity,password,lifetime=30 if operation else lifetime)
            del password
            until=None if operation else time.monotonic()+lifetime
            factory=self.factory
            if factory is None:
                from .signer_factory import sdk_factory
                factory=sdk_factory
            context=mp.get_context('spawn')
            parent,child=context.Pipe(duplex=True);self._conn=parent
            self._process=context.Process(target=_child,args=(child,self.spec,factory,until,os.getpid(),read_only,self.wake_event),daemon=True)
            self._process.start();child.close()
            if operation:self.vault.handoff(self.identity,parent,self.close,operation=True)
            else:self.vault.handoff(self.identity,parent,self.close)
            if not operation:
                self._timer=threading.Timer(lifetime,self.close);self._timer.daemon=True;self._timer.start()
            if not parent.poll(30 if operation else min(30,lifetime)):raise Reject('signer startup timeout')
            response=_receive(parent)
            if response.get('ok') is not True:raise Reject('signer startup refused')
            self.market=SimpleNamespace(**response['market']);self.market.size_step=number(self.market.size_step,True)
            if not read_only:
                if operation:self.authority.arm_operation(confirmation)
                else:self.authority.arm(confirmation,lifetime=max(1,int(until-time.monotonic())))
            if not self.alive:raise Reject('signer expired')
        except BaseException:
            self.close();self.vault.lock();raise Reject('local signer unlock refused') from None
    def close(self):
        self.authority.lock()
        if self._timer:self._timer.cancel();self._timer=None
        p=self._process
        if p is not None:
            if p.is_alive():p.kill()
            p.join(timeout=3)
        if self._conn:
            self._conn.close();self._conn=None
    def _rpc(self,method,arg=None):
        with self._rpc_lock:
            try:
                try:
                    if not self.alive or self._conn is None:raise Reject('inactive signer')
                    _send(self._conn,dict(method=method,arg=arg))
                    if not self._conn.poll(20):raise Reject('signer timeout')
                    response=_receive(self._conn)
                except (OSError, EOFError) as error:
                    if method=='submit':raise ExecutionRefusal('rpc_transport') from None
                    raise
                if response.get('ok') is not True:
                    if method in ('submit','order_status','fills') and type(response) is dict and set(response)=={'ok','failure'} and response['ok'] is False:
                        failure=validate_failure(response['failure'])
                        if failure is not None:raise ExecutionRefusal(**failure)
                    raise Reject('signer refused')
                if method=='submit':
                    if type(response) is not dict or set(response)!={'ok','result'} or response['ok'] is not True:
                        raise ExecutionRefusal('rpc_transport','rpc_unavailable')
                    return validate_submit_ack(response['result'])
                if method in ('order_status','fills'):
                    if type(response) is not dict or set(response)!={'ok','result'}:
                        raise ExecutionRefusal('rpc_transport','rpc_unavailable')
                    try:
                        return validate_read_result(method,response['result'])
                    except Exception:
                        raise ExecutionRefusal('rpc_transport','rpc_unavailable') from None
                return response['result']
            except Exception as error:
                self.close()
                failure=exception_failure(error) if method in ('submit','order_status','fills') else None
                if method in ('submit','order_status','fills'):
                    failure=failure or dict(stage='rpc_transport',code='rpc_unavailable')
                    # The whole metadata/logging path is best effort.
                    try:
                        from .execution_log import emit_failure
                        spec=getattr(self,'spec',None)
                        grant=getattr(spec,'stepwise',None)
                        task=grant.get('intent_id') if type(grant) is dict else None
                        emit_failure('signer_submit_refused' if method=='submit' else 'signer_observation_refused',failure,
                                     deployment=getattr(getattr(self,'identity',None),'deployment',None),task=task,method=method)
                    except Exception:pass
                if failure is not None:raise ExecutionRefusal(**failure) from None
                raise Reject('signer operation refused; reconciliation required') from None
    async def submit(self,order):
        if not isinstance(order,Order):raise Reject('typed order required')
        self.authority.check(self.identity,self.spec.symbol,self.spec.asset_id,order)
        return self._rpc('submit',{k:v if type(v) is bool else str(v) for k,v in order.__dict__.items()})
    async def close_quote(self,side,quantity):return self._rpc('close_quote',dict(side=side,quantity=quantity))
    async def positions(self):return self._rpc('positions')
    async def registration(self):return self._rpc('registration')
    async def account_fees(self):
        from .entry_cost_policy import validate_fee_snapshot
        return validate_fee_snapshot(self.spec,self._rpc('account_fees'))
    async def open_orders(self):return self._rpc('open_orders')
    async def order_status(self,client_id):return self._rpc('order_status',client_id)
    async def fills(self,order_id):return self._rpc('fills',order_id)
