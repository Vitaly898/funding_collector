"""Linux local signer isolation. No HTTP registration or generic signing RPC.

Trusted parent/child use bounded JSON frames, credentials travel once through an
anonymous pipe, never argv/environment/disk. This is process isolation, NOT an OS
sandbox: same-user/root/dependency compromise remains out of scope. Python/SDK
immutable copies cannot be reliably erased; kill fences active authority.
"""
import asyncio
from contextlib import nullcontext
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
from .execution_failure import retryable_order_read
from .live import Authority, FEE_CURRENCY, Order, check_reservation_budget
from .stepwise import timed_maker, remaining_step, independent, maker_terminal, POST_ONLY_REJECTIONS, MAKER_OPEN
from .stepwise import UnsentMakerQuoteMoved, requotable_maker, ioc_settled
from .stepwise import points_mode, reconciled_exit
from .keystore import MAX_SECRET_BYTES, _decode_secret

ACK='ARM EXACT SCOPED ORDERS'
LIMIT=1024*1024


class _ExitProtectionMoved(Reject):
    """Fresh depth falls outside the prepared IOC protection."""


class _ExitCancelUnconfirmed(Reject):
    def __init__(self):
        super().__init__('exit_cancel_unconfirmed')


def transaction_writer(bridge):
    history = getattr(getattr(bridge, 'ledger', None), 'nonce_history', None)
    return history.transaction_writer() if history is not None else nullcontext()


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
        grant = self.stepwise
        if grant and 'market_close_slot' in grant:
            slot = grant['market_close_slot']
            if (not self.allow_close or type(slot) is not int or slot not in (0, 1)
                    or grant['scope'][slot]['identity']['deployment'] != 'evedex-arbitrum-one'
                    or grant['exit_spread'] is not None or any(k in grant for k in
                    ('exit_target_bps', 'exit_deadline', 'entry_basis', 'staged_exit'))):
                raise Reject('invalid native market close grant')
        if grant and points_mode(grant.get('policy')) and 'exit_spread' in grant:
            if (not self.allow_close or grant['exit_spread'] is not None
                    or any(k in grant for k in ('exit_target_bps', 'exit_deadline', 'entry_basis', 'staged_exit'))):
                raise Reject('points exit requires close scope without spread terms')
        if grant and ('exit_target_bps' in grant or 'exit_deadline' in grant):
            if (self.allow_close is not True or 'exit_spread' not in grant
                    or not isinstance(grant.get('exit_target_bps'), str)
                    or not -10000 < number(grant['exit_target_bps']) < 10000
                    or type(grant.get('exit_deadline')) not in (int, float)
                    or number(grant['exit_deadline']) <= 0):
                raise Reject('target exit requires explicit close scope, signed spread and deadline')

    def authority(self):
        from .stepwise import independent
        return Authority(self.identity,self.symbol,self.asset_id,self.max_quantity,self.max_notional,self.max_slippage_bps,allow_close=self.allow_close,
                         independent=bool(self.stepwise and independent(self.stepwise['policy'])))


@dataclass(frozen=True)
class ConvergenceSpec(SessionSpec):
    """Short-lived grant for one exact order. No stepwise/equal-base grant."""
    exact_order: Order | None = None
    leverage: int | None = None

    def authority(self):
        return _ExactOrderAuthority(self.identity, self.symbol, self.asset_id, self.max_quantity,
                                    self.max_notional, self.max_slippage_bps, allow_close=self.allow_close,
                                    independent=True, exact_order=self.exact_order)


@dataclass
class _ExactOrderAuthority(Authority):
    exact_order: Order | None = None

    def check(self, identity, symbol, asset_id, order):
        super().check(identity, symbol, asset_id, order)
        if (order != self.exact_order or order.quantity > self.max_quantity
                or order.quantity * order.price > self.max_notional
                or abs(order.price / order.reference_price - 1)*10000 > self.max_slippage_bps):
            raise Reject('outside exact convergence order grant')


async def observe_convergence_order(bridge, order):
    """Reconcile the reservation in the signer before releasing an UNKNOWN outcome."""
    row = bridge.ledger.db.execute('SELECT request,status FROM orders WHERE id=?', (order.client_id,)).fetchone()
    if not row:
        history = bridge.ledger.nonce_history
        if history is not None and not history.db.execute('SELECT 1 FROM reserved WHERE scope=? AND id=?',
                                                           (history.scope, order.client_id)).fetchone():
            return dict(status='unreserved', settled=True, fills=[])
        raise Reject('unresolved shared convergence reservation')
    if json.loads(row[0]) != {k:str(v) for k,v in vars(order).items()}:
        raise Reject('missing exact convergence reservation')
    raw = await bridge.order_status(order.client_id)
    observed = validate_read_result('order_status', {k:raw[k] for k in
                                    ('status','filled_base','order_id','stream_received_at','lookup_result') if k in raw})
    if observed.get('lookup_result') == 'both_unknown' and order.kind == 'LIMIT':
        recovered = await bridge.reconcile_maker(json.loads(row[0]), observed['order_id'])
        if recovered:
            observed = validate_read_result('order_status', recovered)
    status = observed['status'].lower()
    oid = observed.get('order_id')
    if oid is None or status=='unknown':
        if row[1]=='REJECTED' and oid is None and not await bridge.open_orders():
            return dict(status='rejected', settled=True, fills=[])
        return dict(status='unknown', settled=False, fills=[])
    fills = validate_read_result('fills', await bridge.fills(oid), optional_fees=True)
    total = exact_sum(number(f['quantity'], True) for f in fills)
    if len({f['id'] for f in fills}) != len(fills) or total > order.quantity:
        raise Reject('ambiguous convergence trades')
    reported = observed.get('filled_base')
    settled = ioc_settled(status, reported, total, order.quantity)
    if order.kind=='LIMIT' and maker_terminal(status):
        settled = reported is not None and number(reported)==total
    if settled:
        bridge.ledger.status(order.client_id, 'CONFIRMED')
    return dict(status=status, settled=settled, fills=fills)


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


def prepared_entry_state(spec, order):
    """Bind the time window to the worker's committed, in-flight opening maker."""
    from contextlib import closing
    import sqlite3
    from pathlib import Path

    grant = spec.stepwise
    path = Path(spec.journal).parent/'worker'/'orders.sqlite3'
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro', uri=True)) as db:
        row = db.execute('SELECT data FROM tasks WHERE id=?',(grant['intent_id'],)).fetchone()
    if not row:
        raise Reject('timed entry has no committed worker state')
    state = json.loads(row[0])
    intent = state['intent']
    if (intent['id'] != grant['intent_id'] or intent['side'] != grant['side']
            or intent['stepwise'] != grant['policy'] or state['scope'] != grant['scope']
            or state['status'] != 'RUNNING' or state['phase'] != 'PRIMARY_PENDING' or not state['children']
            or state['children'][-1]['orders'].get('primary') != dict(client_id=order.client_id,status='PENDING')):
        raise Reject('timed entry order not prepared on this leg')
    return state


def _order_unreserved(spec, ledger, ident):
    if ledger.db.execute('SELECT 1 FROM orders WHERE id=?', (ident,)).fetchone():
        return False
    if reconciled_exit(spec.stepwise):
        # A maker ID is shared by the two possible physical routes. A missing
        # peer journal (or a route change) cannot release the worker's intent.
        try:
            peer = read_stepwise_reservations(paired_stepwise_spec(spec))
        except Exception:
            return False
        return all(client_id != ident for client_id, _, _ in peer)
    return True


def validate_read_result(method, value, *, optional_fees=False):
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
        if value == dict(status='absent_after_rejection',filled_base='0'):
            return dict(value)
        statuses={'UNKNOWN','open','pending','filled','partially_filled','canceled','cancelled','expired','rejected',
                  'NEW','OPEN','PENDING','FILLED','PARTIALLY_FILLED','CANCELED','CANCELLED','EXPIRED','REJECTED','UNTRIGGERED',
                  'triggered','marginCanceled','vaultWithdrawalCanceled','openInterestCapCanceled',
                  'selfTradeCanceled','reduceOnlyCanceled','siblingFilledCanceled','delistedCanceled',
                  'liquidatedCanceled','scheduledCancel','canceled-post-only','canceled-reduce-only',
                  'canceled-position-not-allowed','canceled-margin-not-allowed','canceled-too-much-slippage',
                  'canceled-not-enough-liquidity','canceled-self-trade','canceled-expired','canceled-oco',
                  'in-progress','canceled-child','canceled-liquidation','canceled-invalid-balance','badAloPxRejected'}
        if (type(value) is not dict or not {'status'} <= set(value) <= {'status','order_id','filled_base','stream_received_at','lookup_result'}
                or type(value['status']) is not str or value['status'] not in statuses
                or ('order_id' in value and not ident(value['order_id']))):
            raise Reject('invalid normalized observation')
        if value.get('filled_base') is not None: numeric(value['filled_base'])
        if 'lookup_result' in value:
            lookup=value['lookup_result']
            if not ((value['status']=='UNKNOWN' and lookup=='unknownOid')
                     or ('order_id' in value and ((value['status']=='UNKNOWN' and lookup=='both_unknown')
                                                  or (value['status']!='UNKNOWN' and lookup=='found_by_oid')
                                                  or (value['status']=='open' and lookup=='found_in_open_orders')))):
                raise Reject('invalid normalized observation')
        if 'stream_received_at' in value:
            if value['status'] != 'filled': raise Reject('invalid stream observation')
            numeric(value['stream_received_at'], True)
        return dict(value)
    if method!='fills' or type(value) is not list:
        raise Reject('invalid normalized observation')
    for row in value:
        required={'id','quantity','price','fee','fee_currency'}
        if (type(row) is not dict or not required <= set(row) <= required|{'executed_at'}
                or not ident(row['id']) or not (row['fee_currency'] in ('USD','USDC','USDT')
                    or optional_fees and row['fee_currency'] is None and row['fee'] is None)):
            raise Reject('invalid normalized observation')
        for field in ('quantity','price','fee','executed_at'):
            if field in row and not (field=='fee' and optional_fees and row[field] is None): numeric(row[field],field!='fee')
    return [dict(row) for row in value]


def _reconcilable_ioc(spec, request):
    if request['kind'] != 'MARKET':
        return False
    if reconciled_exit(spec.stepwise):
        return 'exit_spread' in spec.stepwise and request['reduce_only'] == 'True'
    return ('exit_spread' not in spec.stepwise and not spec.stepwise.get('exit_ioc_retry')
            and spec.stepwise.get('role') == 'hedge' and request['reduce_only'] == 'False')


def _closed_maker(spec, request, status, total):
    if request['kind'] != 'LIMIT' or not maker_terminal(status):
        return False
    if timed_maker(spec.stepwise['policy']):
        return True
    # Fixed plans permit covering a confirmed maker fill, but do not grant
    # zero-fill maker replacement or release its original reservation.
    return (spec.stepwise.get('role') == 'primary' and 'exit_spread' not in spec.stepwise
            and request['reduce_only'] == 'False' and total > 0
            and status not in POST_ONLY_REJECTIONS and status != 'rejected')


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

    def invalidate(self, *, client=None, order_id=None, missing_read=False):
        for ident, raw in self.db.execute('SELECT id, evidence FROM stepwise_fills').fetchall():
            e = json.loads(raw)
            if ident == client or (order_id is not None and e.get('order_id') == str(order_id)):
                if missing_read and e.get('confirmed'):
                    e['terminal_proven'] = True
                if missing_read and client is not None:
                    e['status_read_pending'] = True
                e['confirmed'] = False
                if not missing_read:
                    e['invalid'] = True
                self.save(ident, e)

    async def cancel_target_maker(self, bridge, ident):
        row = self.db.execute('SELECT request, evidence FROM orders JOIN stepwise_fills USING (id) WHERE id=?',
                              (ident,)).fetchone()
        if not row:
            raise Reject('unobserved exit maker')
        request, evidence = json.loads(row[0]), json.loads(row[1])
        if (evidence['request'] != row[0] or evidence['grant'] != self.grant or evidence['invalid']
                or not evidence.get('order_id') or request['client_id'] != ident
                or request['kind'] != 'LIMIT' or request['reduce_only'] != 'True'):
            raise Reject('cancel requires an authenticated scoped exit maker')
        if evidence['confirmed']:
            return False  # Read/reconcile terminal trades; no cancel is needed.
        with transaction_writer(bridge):
            status = await self.reconcile_acknowledged_maker(bridge, ident, await bridge.order_status(ident))
            status = validate_read_result('order_status', {k:status[k] for k in
                ('status','filled_base','order_id','stream_received_at','lookup_result') if k in status})
            self.status(ident, status)  # Reject a changed exchange ID before any new dispatch.
            if status['status'].lower() not in MAKER_OPEN:
                return False
            evidence = json.loads(self.db.execute('SELECT evidence FROM stepwise_fills WHERE id=?',
                                                  (ident,)).fetchone()[0])
            history = getattr(bridge.ledger, 'nonce_history', None)
            nonce_backed = getattr(bridge, 'reserves_cancel_nonce', False) is True
            if nonce_backed and history is None:
                raise _ExitCancelUnconfirmed()
            if history is not None and history.db.execute('SELECT 1 FROM reserved WHERE scope=? AND id=?',
                    (history.scope, 'cancel:'+ident)).fetchone():
                # Reservation precedes signing; even a lost ACK must never cause
                # that nonce (or the same cancel identity) to be signed again.
                raise _ExitCancelUnconfirmed()
            if evidence.get('cancel_requested'):
                if (evidence.get('cancel_retry_requested') or
                        not (nonce_backed or getattr(bridge, 'repeatable_exact_cancel', False) is True)):
                    raise _ExitCancelUnconfirmed()
                evidence['cancel_retry_requested'] = True
            evidence['cancel_requested'] = True
            self.save(ident, evidence)
            try:
                await bridge.cancel_maker(ident, evidence['order_id'])
                return True  # Dispatch only. Terminal status and trades are still required.
            except Exception:
                return False

    async def rejected_and_absent(self, bridge, ident):
        """Only an explicit venue rejection (never UNKNOWN) can use empty open orders."""
        if not timed_maker(self.spec.stepwise['policy']):
            return False
        row = self.db.execute('SELECT request FROM orders WHERE id=? AND status=?',(ident,'REJECTED')).fetchone()
        if not row or json.loads(row[0])['kind']!='LIMIT':
            return False
        evidence = dict(grant=self.grant, request=row[0], trades={}, invalid=False, confirmed=True,
                        order_id=None, status='absent_after_rejection', filled_base='0')
        saved = self.db.execute('SELECT evidence FROM stepwise_fills WHERE id=?',(ident,)).fetchone()
        if saved:
            return reconciled_exit(self.spec.stepwise) and json.loads(saved[0]) == evidence
        if await bridge.open_orders() != []:
            return False
        self.save(ident, evidence)
        return True

    async def reconcile_acknowledged_maker(self, bridge, ident, status):
        if status.get('lookup_result')!='both_unknown' or not timed_maker(self.spec.stepwise['policy']):
            return status
        reconcile = getattr(bridge,'reconcile_maker',None)
        row = self.db.execute('SELECT request FROM orders WHERE id=? AND status=?',(ident,'ACK_ONLY')).fetchone()
        if reconcile is None or row is None:
            return status
        request = json.loads(row[0])
        if request['kind']!='LIMIT':
            return status
        from hyperliquid.utils.error import ClientError, ServerError
        from requests.exceptions import RequestException
        try:
            return await reconcile(request,status['order_id']) or status
        except (OSError, RequestException, ServerError):
            return status
        except ClientError as error:
            if error.status_code != 429:
                raise
            return status

    def status(self, ident, status):
        row = self.db.execute('SELECT request FROM orders WHERE id=?', (ident,)).fetchone()
        if row is None: raise Reject('status outside reserved child scope')
        old = self.db.execute('SELECT evidence FROM stepwise_fills WHERE id=?', (ident,)).fetchone()
        missing_identity = status['status']=='UNKNOWN' and status.get('order_id') is None
        if not old and missing_identity:
            # No exchange identity to bind yet. The durable reservation still
            # blocks replacement until we record terminal status AND trades.
            return
        e: dict = json.loads(old[0]) if old else dict(grant=self.grant, request=row[0], trades={}, invalid=False)
        oid = status.get('order_id')
        oid = str(oid) if oid is not None else None
        if missing_identity:
            # A missing lookup is not a new identity. Preserve any authenticated
            # ID and trades for reconciliation; UNKNOWN never settles an order.
            oid = e.get('order_id')
        # Older journals could persist a first UNKNOWN lookup without an ID.
        unbound = e.get('order_id') is None and e.get('status')=='unknown' and not e['trades'] and not e.get('confirmed')
        filled = status.get('filled_base')
        filled = str(number(filled)) if filled is not None else None
        if (e['grant'] != self.grant or e['request'] != row[0]
                or ('order_id' in e and e['order_id'] != oid and not unbound)
                or (filled is not None and (number(filled) < exact_sum(number(f['quantity']) for f in e['trades'].values())
                                            or number(filled) > number(json.loads(row[0])['quantity'])))):
            e['invalid'] = True
        if e.get('confirmed'):
            e['terminal_proven'] = True
        if e.get('terminal_proven') and (str(status['status']).lower() != e['status'] or filled != e.get('filled_base')): e['invalid'] = True
        e.update(status=str(status['status']).lower(), order_id=oid, filled_base=filled, confirmed=False)
        e.pop('status_read_pending', None)
        self.save(ident, e)
        if e['invalid']: raise Reject('changed authoritative order identity/history')

    def fills(self, order_id, rows):
        matches = [(ident, json.loads(raw)) for ident, raw in
                   self.db.execute('SELECT id, evidence FROM stepwise_fills')
                   if json.loads(raw).get('order_id') == str(order_id)]
        if len(matches) != 1: raise Reject('fills require one authenticated reserved order status')
        ident, e = matches[0]
        try:
            if e['invalid'] or e.get('status_read_pending'): raise Reject('invalidated fill history')
            current = {r['id']: dict(r) for r in rows}
            if len(current) != len(rows) or any(not k for k in current): raise Reject('duplicate/missing trade ID')
            for key, old in e['trades'].items():
                new = current.get(key)
                ignored={'executed_at','fee','fee_currency'} if independent(self.spec.stepwise['policy']) else {'executed_at'}
                economic = lambda f: {k: v for k, v in f.items() if k not in ignored}
                if new is None or economic(old) != economic(new): raise Reject('trade history lost/changed')
                if 'executed_at' in old:
                    if 'executed_at' in new and old['executed_at'] != new['executed_at']: raise Reject('trade time changed')
                    new['executed_at'] = old['executed_at']
            for other, raw in self.db.execute('SELECT id, evidence FROM stepwise_fills'):
                if other != ident and set(current).intersection(json.loads(raw)['trades']): raise Reject('trade reused across children')
            request = json.loads(e['request'])
            target = number(request['quantity'], True)
            total = exact_sum(number(f['quantity'], True) for f in current.values())
            if total > target: raise Reject('trade overfill')
            reported = e['filled_base']
            complete = e['status'] == 'filled' and total == target
            if complete and reported is not None and number(reported) != target:
                raise Reject('status/trade conservation mismatch')
            if _closed_maker(self.spec, request, e['status'], total):
                if e['status'] in POST_ONLY_REJECTIONS and total != 0:
                    raise Reject('post-only rejection conflicts with trades')
                complete = reported is not None and total == number(reported)
            if _reconcilable_ioc(self.spec, request):
                complete = ioc_settled(e['status'], reported, total, target)
            if self.spec.stepwise.get('exit_ioc_retry'):
                from .spread_exit import zero_exit_ioc
                complete=complete or zero_exit_ioc(self.spec.stepwise,request,e['status'],reported,total)
            e.update(trades=current, confirmed=complete)
            if complete:
                # Only authenticated terminal status plus conserved trades settles
                # a reserved submission whose transport returned no outcome.
                self.db.execute("UPDATE orders SET status=? WHERE id=? AND status IN ('PENDING','UNKNOWN')",
                                (e['status'],ident))
            self.save(ident, e)
        except Exception:
            self.invalidate(client=ident)
            raise


def require_stepwise_fill_proof(db, spec, ident, request, *, allow_closed=False):
    """Read-only boundary check; old/absent evidence is never a confirmation."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='stepwise_fills'").fetchone():
        raise Reject('child has no authenticated full-fill proof')
    row = db.execute('SELECT evidence FROM stepwise_fills WHERE id=?', (ident,)).fetchone()
    if row is None: raise Reject('child has no authenticated full-fill proof')
    e = json.loads(row[0])
    if (e['grant'] != stepwise_budget(spec)['grant_id'] or json.loads(e['request']) != request
            or not e['confirmed'] or e['invalid']):
        raise Reject('child lacks exact authenticated full-fill proof')
    if e['order_id'] is None:
        if (allow_closed and timed_maker(spec.stepwise['policy']) and request['kind']=='LIMIT'
                and e['status']=='absent_after_rejection' and not e['trades'] and e['filled_base']=='0'
                and db.execute("SELECT 1 FROM orders WHERE id=? AND status='REJECTED'",(ident,)).fetchone()):
            return number('0')
        raise Reject('child lacks exact authenticated full-fill proof')
    total = exact_sum(number(f['quantity'], True) for f in e['trades'].values())
    if allow_closed and _reconcilable_ioc(spec, request):
        if not ioc_settled(e['status'], e['filled_base'], total, number(request['quantity'], True)):
            raise Reject('child lacks terminal IOC fill proof')
        return total
    if allow_closed and spec.stepwise.get('exit_ioc_retry'):
        from .spread_exit import zero_exit_ioc
        if zero_exit_ioc(spec.stepwise,request,e['status'],e['filled_base'],total):
            return total
    if (allow_closed and _closed_maker(spec, request, e['status'], total)
            and (e['status'] not in POST_ONLY_REJECTIONS or total == 0)
            and e['filled_base'] is not None and total == number(e['filled_base']) and total <= number(request['quantity'],True)):
        return total
    if e['status']!='filled' or total != number(request['quantity'],True):
        raise Reject('child lacks exact authenticated full-fill proof')
    return total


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
            target=spec.stepwise['policy'].get('leverage') if spec.stepwise else None
            if isinstance(spec, ConvergenceSpec):
                target=spec.leverage
            leverage_ready=target is None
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
                    nonlocal moved_exit_ioc, book_checks_ns
                    if spec.stepwise.get('server_auto'):
                        from .entry_cost_policy import require_fee_bound
                        require_fee_bound(spec,fee_observation)
                    paired_maker = order.kind=='LIMIT' and requotable_maker(spec.stepwise)
                    books_started = time.monotonic_ns()
                    if paired_maker:
                        from concurrent.futures import ThreadPoolExecutor
                        from .public import PublicReadUnavailable
                        try:
                            with ThreadPoolExecutor(max_workers=1) as pool:
                                paired_read=pool.submit(public_snapshot,counter_spec)
                                own=snapshot()
                                counter=paired_read.result()
                        except PublicReadUnavailable:
                            raise Reject('maker quote no longer meets fresh hedge bound') from None
                    else:
                        own=snapshot()
                    # A confirmed directional maker already passed the paired gate.
                    # Its immutable fill proof is still required below, but a maker
                    # public outage must not block the risk-reducing opposite IOC.
                    from .stepwise import independent
                    directional_hedge = (spec.stepwise['role']=='hedge'
                                         and (independent(spec.stepwise['policy']) or spec.stepwise['policy'].get('pricing_rule') in ('DIRECTIONAL_V1', 'OWN_VENUE_OFFSET_V1')))
                    if not paired_maker:
                        counter=None if independent(spec.stepwise['policy']) or directional_hedge else public_snapshot(counter_spec)
                    # Measure elapsed time once when the two REST reads overlap.
                    book_checks_ns = (book_checks_ns or 0) + (time.monotonic_ns() - books_started)
                    settled = None
                    verified_exit = reconciled_exit(spec.stepwise)
                    if 'exit_spread' in spec.stepwise:
                        from .spread_exit import verify_exit_order, exit_edge
                        if not verified_exit:
                            settled, minimum = verify_exit_order(spec, bridge.ledger, order)
                        if order.kind == 'LIMIT' and points_mode(spec.stepwise['policy']):
                            validate_entry_maker_quote(spec, own, counter, order)
                        elif order.kind == 'LIMIT':
                            market, book, _ = counter
                            if (market.symbol,market.market_id) != (counter_spec.symbol,counter_spec.asset_id):
                                raise Reject('exit hedge market mismatch')
                            buy = order.side == 'buy'
                            now = time.time()
                            try:
                                h = book.walk('sell' if buy else 'buy',order.quantity,now,3)['vwap']
                            except Reject:
                                raise Reject('exit spread no longer available') from None
                            sale,purchase = (h,order.price) if buy else (order.price,h)
                            if verified_exit:
                                from .spread_exit import exit_target_met, exit_target_prices_met
                                samples = (own,counter) if spec.stepwise['role']=='primary' else (counter,own)
                                target = number(spec.stepwise['exit_target_bps'])
                                available = (exit_target_met(samples, spec.stepwise['side'], target, now)
                                             and exit_target_prices_met(sale, purchase, target))
                            else:
                                available = (0 <= now-own[1].observed_at <= 3
                                             and exit_edge(sale,purchase,spec.stepwise.get('entry_basis')) >= minimum)
                            if not available:
                                raise Reject('exit spread no longer available')
                    elif timed_maker(spec.stepwise['policy']):
                        if spec.stepwise['role'] == 'primary':
                            validate_entry_maker_quote(spec, own, counter, order)
                        settled = validate_timed_reservation(spec,bridge.ledger,order)
                    else:
                        validate_stepwise_reservation(spec, bridge.ledger, own, counter, order)
                    try:
                        validate_snapshot(bridge,own,order,stepwise_spec=spec)
                    except _ExitProtectionMoved:
                        # Only the exact prepared residual/first leg may reprice.
                        # This guard runs before the ledger or shared nonce reserves.
                        verify_exit_order(spec, bridge.ledger, order, now=time.time)
                        moved_exit_ioc = order.client_id
                        raise ExecutionRefusal('reservation', 'maker_quote_moved') from None
                    bridge.authority.check(spec.identity,spec.symbol,spec.asset_id,order)
                    if verified_exit:
                        settled, _ = verify_exit_order(spec, bridge.ledger, order, now=time.time)
                    if paired_maker and 'exit_spread' not in spec.stepwise:
                        state = prepared_entry_state(spec, order)
                        if type(state.get('entry_attempt')) is not int or state['entry_attempt'] < 1:
                            raise Reject('invalid timed entry attempt')
                        from .stepwise import entry_deadline_reached
                        if entry_deadline_reached(spec.stepwise['policy'], state['entry_deadline'], time.time()):
                            # The RPC reports an unsent maker only after independently
                            # checking that this client ID has no durable reservation.
                            raise ExecutionRefusal('reservation', 'maker_quote_moved')
                    return settled
                bridge.ledger.bind_budget(stepwise_budget(spec),guard=grant_guard)
                if (spec.stepwise['role'] == 'primary' and not independent(spec.stepwise['policy'])
                        and getattr(bridge.ledger, 'nonce_history', None) is None):
                    # The adapters reserve cancel nonces through this same account/key
                    # history. Fixed-plan limits and every original order stay bound.
                    from .operation_history import account_history_root
                    bridge.ledger.bind_nonce_history(account_history_root(spec.journal))
                proof = StepwiseFillProof(spec, bridge.ledger)
            stream_start=getattr(bridge,'start_order_stream',None)
            if not read_only and wake_event is not None and stream_start is not None:
                stream_start(wake_event)
            fee_currency = FEE_CURRENCY[spec.identity.deployment]
            supports_target_exit = (getattr(bridge, 'supports_target_exit', False) is True
                                    and all(callable(getattr(bridge, method, None)) for method in
                                            ('submit', 'cancel_maker', 'order_status', 'fills', 'positions')))
            native_exit = (spec.identity.deployment == 'evedex-arbitrum-one' and 'market_close_slot' in (spec.stepwise or {})
                           and getattr(bridge, 'supports_native_close', False) is True)
            _send(conn,dict(ok=True,market=dict(symbol=m.symbol,market_id=m.market_id,size_step=str(m.size_step)),
                            supports_target_exit=supports_target_exit, supports_native_close=native_exit))
            while until is None or time.monotonic()<until:
                request=_receive(conn)
                method, arg = None, None
                moved_exit_ioc = None
                book_checks_ns = None
                try:
                    if not isinstance(request,dict) or set(request)!={'method','arg'}:raise Reject('typed RPC required')
                    method,arg=request['method'],request['arg']
                    if read_only and method not in ('positions','open_orders','registration','account_fees','leverage_state','portfolio'):
                        raise Reject('read-only signer forbids execution')
                    if method=='submit':
                        if reconciled_exit(spec.stepwise) and not (supports_target_exit or native_exit):
                            raise Reject('exit_adapter_unsupported')
                        if not leverage_ready:raise Reject('market leverage not verified')
                        if not isinstance(arg,dict) or set(arg)!=set(Order.__dataclass_fields__):raise Reject('typed order required')
                        order=Order(**arg)
                        with refusal_stage('preflight_authority'):
                            bridge.authority.check(spec.identity,spec.symbol,spec.asset_id,order)
                        # Guard is implemented below; hydration tests never contact network.
                        with refusal_stage('initial_snapshot'):
                            # Timed independent hedges re-read and validate this
                            # market inside the mandatory reservation guard before signing.
                            guarded_maker = order.kind=='LIMIT' and requotable_maker(spec.stepwise)
                            guarded_ioc = order.kind == 'MARKET' and reconciled_exit(spec.stepwise)
                            if not guarded_maker and not guarded_ioc and not (spec.stepwise and timed_maker(spec.stepwise['policy']) and spec.stepwise['role']=='hedge'):
                                books_started = time.monotonic_ns()
                                initial = snapshot()
                                book_checks_ns = time.monotonic_ns() - books_started
                                validate_snapshot(bridge,initial,order,stepwise_spec=spec)
                        if spec.stepwise and spec.stepwise.get('server_auto'):
                            from .entry_cost_policy import read_fees, require_fee_bound
                            with refusal_stage('account_fees'):
                                fee_observation=require_fee_bound(spec,await read_fees(bridge,spec))
                        with refusal_stage('adapter_submit'), transaction_writer(bridge):
                            result=await bridge.submit(order)
                        # Only Lighter's known private tx hash is discarded. Every
                        # other extra field or malformed value fails closed.
                        if (type(result) is dict and spec.identity.deployment in
                                ('lighter-core-mainnet','lighter-rh-mainnet')):
                            result={k:v for k,v in result.items() if k!='tx_hash'}
                        result=validate_submit_ack(result)
                    elif method in ('leverage_state','apply_leverage') and arg is None and target is not None:
                        if method=='leverage_state':
                            result=await bridge.leverage_state(target)
                        else:
                            from .leverage import apply_leverage
                            with transaction_writer(bridge):
                                result=await apply_leverage(bridge,target)
                            leverage_ready=True
                    elif method=='observe_convergence' and isinstance(spec, ConvergenceSpec) and arg is None:
                        result=await observe_convergence_order(bridge,spec.exact_order)
                    elif method=='cancel_maker' and isinstance(spec, ConvergenceSpec):
                        approved = spec.exact_order
                        if approved is None or approved.kind!='LIMIT' or arg!=approved.client_id:
                            raise Reject('not the approved convergence maker')
                        with transaction_writer(bridge):
                            observed = await bridge.order_status(arg)
                            if observed['status'].lower() in MAKER_OPEN:
                                await bridge.cancel_maker(arg, observed['order_id'])
                                result=True
                            else:
                                result=False
                    elif method=='cancel_maker' and proof and reconciled_exit(spec.stepwise):
                        result=await proof.cancel_target_maker(bridge, arg)
                    elif method=='cancel_maker':
                        if not proof or (spec.stepwise['role']!='primary' and 'exit_spread' not in spec.stepwise):
                            raise Reject('maker cancellation outside grant')
                        row=bridge.ledger.db.execute('SELECT evidence FROM stepwise_fills WHERE id=?',(arg,)).fetchone()
                        if not row:raise Reject('unobserved maker')
                        e=json.loads(row[0])
                        if (e['grant']!=proof.grant or e['invalid'] or e['status'] not in MAKER_OPEN
                                or not e['order_id'] or e.get('cancel_requested') or json.loads(e['request'])['kind']!='LIMIT'):
                            raise Reject('cancel requires one known working maker')
                        if not timed_maker(spec.stepwise['policy']) and not e['trades']:
                            raise Reject('fixed-plan cancellation requires confirmed partial trades')
                        e['cancel_requested']=True
                        proof.save(arg,e)
                        try:
                            with transaction_writer(bridge):
                                await bridge.cancel_maker(arg,e['order_id'])
                            result=True
                        except Exception:
                            # The order may have filled during cancellation, or
                            # the response may be lost. Only reconcile from here.
                            result=False
                    elif method=='close_quote':
                        result=make_close_quote(bridge,snapshot(),arg)
                    elif method=='portfolio' and read_only and arg is None and spec.identity.deployment=='evedex-arbitrum-one':
                        result=await bridge.portfolio()
                    elif method=='registration' and arg is None:
                        await bridge.registration()
                        if not read_only and hasattr(bridge,'ready_nonce'):
                            with transaction_writer(bridge):
                                await bridge.ready_nonce()
                        result=True
                    elif method=='account_fees' and arg is None:
                        from .entry_cost_policy import read_fees
                        result=await read_fees(bridge,spec)
                    elif method in ('positions','open_orders') and arg is None:
                        with refusal_stage('positions_request') if method=='positions' else nullcontext():
                            result=await getattr(bridge,method)()
                        if method=='positions':result=[dict(symbol=r['symbol'],quantity=str(number(r['quantity']))) for r in result]
                        else:result=[{} for _ in result]  # worker needs only emptiness
                    elif method=='order_status' and isinstance(arg,str) and len(arg)<=80:
                        try:
                            with refusal_stage('order_status_request'):
                                result=await bridge.order_status(arg)
                                if proof:
                                    result=await proof.reconcile_acknowledged_maker(bridge,arg,result)
                            with refusal_stage('order_status_validation'):
                                result={k:result[k] for k in ('status','order_id','filled_base','stream_received_at','lookup_result') if k in result}
                                result=validate_read_result('order_status',result)
                            with refusal_stage('status_proof_validation'):
                                if (proof and result['status']=='UNKNOWN' and result.get('order_id') is None
                                        and await proof.rejected_and_absent(bridge,arg)):
                                    result=dict(status='absent_after_rejection',filled_base='0')
                                elif proof:
                                    proof.status(arg, result)
                        except Exception as error:
                            with refusal_stage('status_proof_validation'):
                                if proof:
                                    proof.invalidate(client=arg, missing_read=retryable_order_read(method, exception_failure(error)))
                            raise
                    elif method=='fills' and type(arg) in (int,str):
                        with refusal_stage('fills_request'):
                            rows=await bridge.fills(arg)
                        with refusal_stage('fills_validation'):
                            from .fill_fees import fee_fields
                            result=[dict(id=str(r['id']),quantity=str(number(r['quantity'],True)),price=str(number(r['price'],True)),
                                         **fee_fields(r.get('fee'),r.get('fee_currency'),fee_currency,optional=bridge.authority.independent)) for r in rows]
                            for source,fill in zip(rows,result):
                                if source.get('executed_at') is not None:
                                    fill['executed_at']=str(number(source['executed_at'],True))
                            result=validate_read_result('fills',result,optional_fees=bridge.authority.independent)
                        with refusal_stage('fill_proof_validation'):
                            if proof: proof.fills(arg, result)
                    else:raise Reject('operation not allowlisted')
                    reply = dict(ok=True, result=result)
                    if method == 'submit' and book_checks_ns is not None:
                        reply['signer_book_checks_ms'] = round(book_checks_ns / 1_000_000)
                    _send(conn, reply)
                except Exception as error:
                    try:
                        with refusal_stage('fill_proof_validation'):
                            if proof and method == 'fills':
                                proof.invalidate(order_id=arg, missing_read=retryable_order_read(method, exception_failure(error)))
                    except Exception as invalidation_error:
                        error=invalidation_error
                    failure=exception_failure(error) if method in ('submit','order_status','fills','registration','positions') else None
                    if method in ('registration','apply_leverage') and isinstance(error,Reject) and error.args==('lighter_nonce_conflict',):
                        _send(conn,dict(ok=False,code='lighter_nonce_conflict'))
                        continue
                    if method=='cancel_maker' and isinstance(error, _ExitCancelUnconfirmed):
                        _send(conn,dict(ok=False,code='exit_cancel_unconfirmed'))
                        continue
                    if (method=='submit' and requotable_maker(spec.stepwise)
                            and failure and failure['code']=='maker_quote_moved'
                            and (order.kind=='LIMIT' or moved_exit_ioc == order.client_id)
                            and _order_unreserved(spec, bridge.ledger, order.client_id)):
                        # Every adapter reserves durably before sending. Only this
                        # pre-reservation refusal can release the worker's intent.
                        _send(conn,dict(ok=True,unreserved=order.client_id))
                        continue
                    if (method=='submit' and spec.stepwise and timed_maker(spec.stepwise['policy'])
                            and isinstance(arg,dict) and (arg.get('kind')=='LIMIT' or reconciled_exit(spec.stepwise))
                            and set(arg)==set(Order.__dataclass_fields__)
                            and bridge.ledger.db.execute('SELECT 1 FROM orders WHERE id=? AND request=?',
                                (arg['client_id'],json.dumps({k:str(v) for k,v in arg.items()},sort_keys=True))).fetchone()):
                        _send(conn,dict(ok=True,result=dict(status='UNKNOWN',filled_base=None)))
                        continue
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


def _stepwise_plan(spec, own, counter):
    from .stepwise import quantities
    g=spec.stepwise
    if not g:raise Reject('explicit stepwise grant required')
    if counter is None:
        if not independent(g['policy']) and (g['role']!='hedge' or g['policy'].get('pricing_rule') not in ('DIRECTIONAL_V1', 'OWN_VENUE_OFFSET_V1')):
            raise Reject('fresh countervenue required outside directional hedge')
        # Fixed quantities come from the approved policy, validated against the
        # current hedge market only; never invent substitute maker metadata.
        return quantities(g['policy'],(own[0],))
    counter_spec=g['counter'];cm=counter[0]
    if (cm.symbol,cm.market_id)!=(counter_spec['symbol'],counter_spec['asset_id']):raise Reject('countervenue metadata identity changed')
    return quantities(g['policy'],(own[0],cm))


def validate_entry_maker_quote(spec, own, counter, order):
    """Recheck the authorized entry rule under the signer's reservation lock."""
    from .stepwise import HEDGE_BOUND, entry_mid_spread_meets, maker_price_bound, price_step

    grant = spec.stepwise
    policy = grant['policy']
    market, book, _ = counter
    if (market.symbol, market.market_id) != (grant['counter']['symbol'], grant['counter']['asset_id']):
        raise Reject('countervenue metadata identity changed')
    now = time.time()
    if 'entry_target_bps' in policy or points_mode(policy):
        quote = price_step(policy, grant['side'], order.quantity, own, counter, now=now)
        if order.side != grant['side'] or quote is None or order.price != quote['primary_price']:
            raise Reject('maker quote no longer meets fresh hedge bound')
        return
    started_at = (number(prepared_entry_state(spec, order).get('entry_started_at'), True)
                  if policy.get('staged_entry') else None)
    if not entry_mid_spread_meets(policy, order.side, own[1], book, started_at=started_at, now=now):
        raise Reject('maker quote no longer meets fresh hedge bound')
    if policy.get('pricing_rule') == HEDGE_BOUND:
        buy = order.side == 'buy'
        try:
            depth = book.walk('sell' if buy else 'buy', order.quantity, now, 3)
        except Reject:
            raise Reject('maker quote no longer meets fresh hedge bound') from None
        bound = maker_price_bound(policy, order.side, depth['vwap'], started_at=started_at, now=now)
        if (buy and order.price > bound) or (not buy and order.price < bound):
            raise Reject('maker quote no longer meets fresh hedge bound')


def validate_stepwise_order(spec, bridge, own, counter, order):
    """Signer-side fresh pair-cost gate and exact deterministic fixed child scope."""
    from .stepwise import price_step
    from .stepwise_worker import client_id
    g=spec.stepwise
    plan = _stepwise_plan(spec, own, counter)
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
        quote=price_step(g['policy'],g['side'],order.quantity,own,counter)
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


def _settled_requests(db, spec, rows):
    proven = []
    for ident, request, status in rows:
        if status in ('PENDING', 'UNKNOWN') or (status == 'REJECTED' and not timed_maker(spec.stepwise['policy'])):
            raise Reject('unresolved paired reservation')
        total = require_stepwise_fill_proof(db, spec, ident, request, allow_closed=True)
        proven.append((ident, request, total))
    return proven


def read_stepwise_reservations(spec, *, allow_unbound_empty=False, require_confirmed=False, settled=False,
                               settled_requests=False):
    """Read only the exact bound counter journal; absence is NOT an empty grant."""
    import sqlite3
    from pathlib import Path
    root = Path(spec.journal)
    path = root/'orders.sqlite3'
    if root.is_symlink() or path.is_symlink() or not path.is_file():
        raise Reject('counter grant journal unavailable; no maker')
    db = sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True, timeout=1)
    try:
        db.execute('BEGIN')  # Requests, proof and grant must come from the same committed snapshot.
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
                db.execute('SELECT id, request, status FROM orders ORDER BY rowid')]
        if settled or settled_requests:
            proven = _settled_requests(db, spec, rows)
            return proven if settled_requests else [(ident, qty) for ident, _, qty in proven]
        if require_confirmed:
            for ident, request, _ in rows: require_stepwise_fill_proof(db, spec, ident, request)
        return rows
    finally:
        db.close()


def _entry_sequence(spec, ledger, order):
    """Replay each maker and all its IOC attempts inside the local reservation transaction."""
    from .stepwise_worker import client_id, hedge_attempt_role
    grant = spec.stepwise
    own = _settled_requests(ledger.db, spec, (
        (ident, json.loads(raw), status) for ident, raw, status in
        ledger.db.execute('SELECT id,request,status FROM orders ORDER BY rowid')))
    other = read_stepwise_reservations(paired_stepwise_spec(spec), settled_requests=True)
    makers, hedges = (own, other) if grant['role'] == 'primary' else (other, own)
    hedge_side = 'sell' if grant['side'] == 'buy' else 'buy'

    def check(request, ident, step, role, quantity):
        primary = role == 'primary'
        if (ident != client_id(grant['scope'], grant['intent_id'], step, role)
                or request['client_id'] != ident or number(request['quantity'], True) != quantity
                or request['side'] != (grant['side'] if primary else hedge_side)
                or request['kind'] != ('LIMIT' if primary else 'MARKET')
                or str(request['reduce_only']) != 'False'):
            raise Reject('order differs from proven maker/hedge quantity or scope')

    filled = number('0')
    hedge_index = 0
    for step, (ident, request, maker_fill) in enumerate(makers):
        check(request, ident, step, 'primary', remaining_step(grant['policy'], filled))
        filled = exact_sum((filled, maker_fill))
        remainder = maker_fill
        attempt = 0
        while remainder:
            role = hedge_attempt_role(attempt)
            if hedge_index == len(hedges):
                if step != len(makers) - 1 or grant['role'] != 'hedge':
                    raise Reject('previous maker not fully hedged')
                check(vars(order), order.client_id, step, role, remainder)
                return step, own, other
            ident, request, hedge_fill = hedges[hedge_index]
            check(request, ident, step, role, remainder)
            remainder = exact_sum((remainder, hedge_fill.copy_negate()))
            hedge_index += 1
            attempt += 1
    if hedge_index != len(hedges) or grant['role'] != 'primary':
        raise Reject('no unique unhedged maker')
    step = len(makers)
    check(vars(order), order.client_id, step, 'primary', remaining_step(grant['policy'], filled))
    return step, own, other


def validate_timed_reservation(spec, ledger, order):
    _, own, _ = _entry_sequence(spec, ledger, order)
    return exact_sum(q for _, _, q in own)


def validate_stepwise_reservation(spec, ledger, own, counter, order, step=None):
    """Fixed-plan grants still consume every reserved request and its original price."""
    from .stepwise import check_remaining_budget, executable_depth
    primary = spec.stepwise['role'] == 'primary'
    if primary:
        planned_step = validate_stepwise_order(spec, SimpleNamespace(ledger=ledger), own, counter, order)
        if step is not None and step != planned_step:
            raise Reject('nonsequential paired reservation')
        step = planned_step
    else:
        _stepwise_plan(spec, own, counter)
    expected, own_rows, counter_rows = _entry_sequence(spec, ledger, order)
    if step is not None and step != expected:
        raise Reject('nonsequential paired reservation')
    check_remaining_budget(spec.authority(), order.quantity, order.price, [r for _, r, _ in own_rows])
    if primary:
        paired = paired_stepwise_spec(spec)
        requests = [r for _, r, _ in counter_rows]
        price = order.price  # Independent plans without a counter snapshot have no notional cap.
        if counter is not None:
            side = 'sell' if order.side=='buy' else 'buy'
            depth = executable_depth(spec.stepwise['policy'], counter[1], side, order.quantity)
            price = depth['worst_price']
            counter[0].validate(order.quantity, price)
            check_remaining_budget(paired.authority(), order.quantity, price, requests)
        # A retry may already have consumed the peer's last order slot.
        check_reservation_budget(stepwise_budget(paired), order.quantity, price, requests)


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
    post_only = order.kind == 'LIMIT' and getattr(bridge, 'post_only_limits', True)
    from .stepwise import independent, executable_depth
    grant = stepwise_spec.stepwise if stepwise_spec is not None else None
    if grant is not None and independent(grant['policy']):
        depth = executable_depth(grant['policy'], book, order.side, order.quantity)
        bid, ask = book.sides['bids'][0][0], book.sides['asks'][0][0]
        if reconciled_exit(grant) and order.kind == 'MARKET':
            from .spread_exit import EXIT_HEDGE_ALLOWANCE
            if not 0 <= time.time() - book.observed_at <= 3:
                raise Reject('stale exit IOC depth')
            executable = depth['worst_price']
            buy = order.side == 'buy'
            limit = executable * (1+EXIT_HEDGE_ALLOWANCE if buy else 1-EXIT_HEDGE_ALLOWANCE)
            if not (executable <= order.price <= limit if buy else limit <= order.price <= executable):
                raise _ExitProtectionMoved('exit IOC outside fresh protected depth')
        if post_only and ((order.side == 'buy' and order.price >= ask)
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
        if post_only and ((order.side == 'buy' and order.price >= ask) or (order.side == 'sell' and order.price <= bid)):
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
        self.supports_target_exit=False
        self.supports_native_close=False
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
            self.supports_target_exit=response.get('supports_target_exit') is True
            self.supports_native_close=response.get('supports_native_close') is True
            if not read_only:
                if operation:self.authority.arm_operation(confirmation)
                else:self.authority.arm(confirmation,lifetime=max(1,int(until-time.monotonic())))
            if not self.alive:raise Reject('signer expired')
        except BaseException:
            self.close();self.vault.lock();raise Reject('local signer unlock refused') from None
    def close(self):
        self.authority.lock()
        self.supports_target_exit=False
        self.supports_native_close=False
        if self._timer:self._timer.cancel();self._timer=None
        p=self._process
        if p is not None:
            if p.is_alive():p.kill()
            p.join(timeout=3)
        if self._conn:
            self._conn.close();self._conn=None
    def _rpc(self,method,arg=None):
        with self._rpc_lock:
            if method == 'submit':
                self.last_signer_book_check = None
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
                    if method=='cancel_maker' and response==dict(ok=False,code='exit_cancel_unconfirmed'):
                        raise _ExitCancelUnconfirmed()
                    if method in ('registration','apply_leverage') and response==dict(ok=False,code='lighter_nonce_conflict'):
                        raise Reject('lighter_nonce_conflict')
                    if method in ('submit','order_status','fills','registration','positions') and type(response) is dict and set(response)=={'ok','failure'} and response['ok'] is False:
                        failure=validate_failure(response['failure'])
                        if failure is not None:raise ExecutionRefusal(**failure)
                    raise Reject('signer refused')
                if method=='submit':
                    if ('unreserved' in response and requotable_maker(self.spec.stepwise)
                            and (arg['kind']=='LIMIT' or reconciled_exit(self.spec.stepwise))
                            and response==dict(ok=True,unreserved=arg['client_id'])):
                        raise UnsentMakerQuoteMoved()
                    if 'signer_book_checks_ms' in response:
                        duration = response.pop('signer_book_checks_ms')
                        if type(duration) is not int or not 0 <= duration <= 2**31 - 1:
                            raise ExecutionRefusal('rpc_transport', 'rpc_unavailable')
                    else:
                        duration = None
                    if type(response) is not dict or set(response)!={'ok','result'} or response['ok'] is not True:
                        raise ExecutionRefusal('rpc_transport','rpc_unavailable')
                    ack = validate_submit_ack(response['result'])
                    if duration is not None:
                        self.last_signer_book_check = (arg['client_id'], duration)
                    return ack
                if method in ('order_status','fills'):
                    if type(response) is not dict or set(response)!={'ok','result'}:
                        raise ExecutionRefusal('rpc_transport','rpc_unavailable')
                    try:
                        return validate_read_result(method,response['result'],optional_fees=getattr(getattr(self,'authority',None),'independent',False))
                    except Exception:
                        raise ExecutionRefusal('rpc_transport','rpc_unavailable') from None
                return response['result']
            except Exception as error:
                if isinstance(error, (UnsentMakerQuoteMoved, _ExitCancelUnconfirmed)):raise
                if not retryable_order_read(method, exception_failure(error)):
                    self.close()
                if method in ('registration','apply_leverage') and isinstance(error,Reject) and error.args==('lighter_nonce_conflict',):
                    raise
                failure=exception_failure(error) if method in ('submit','order_status','fills','registration','positions') else None
                if method in ('submit','order_status','fills') or (method == 'positions' and failure):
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
    async def portfolio(self):return self._rpc('portfolio')
    async def registration(self):return self._rpc('registration')
    async def account_fees(self):
        from .entry_cost_policy import validate_fee_snapshot
        return validate_fee_snapshot(self.spec,self._rpc('account_fees'))
    async def open_orders(self):return self._rpc('open_orders')
    async def cancel_maker(self,client_id):return self._rpc('cancel_maker',client_id)
    async def observe_convergence(self):return self._rpc('observe_convergence')
    async def leverage_state(self):return self._rpc('leverage_state')
    async def apply_leverage(self):return self._rpc('apply_leverage')
    async def order_status(self,client_id):return self._rpc('order_status',client_id)
    async def fills(self,order_id):return self._rpc('fills',order_id)
