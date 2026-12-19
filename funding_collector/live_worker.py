"""Durable DN full-LIMIT -> ONE protected IOC worker foundation.

Not the paper Store; no old-state conversion. Disabled until local scoped arm,
not exposed in browser. No timeout for accumulation, cancellation, reprice,
Stop control, automatic additional hedge or flatten. Incomplete/unknown results
remain visible. Current foundation requires a flat, exclusive account baseline.
Local supervised CLI and isolated signer hydration live in supervised.py.
Independent security review and authorized live acceptance remain required.
"""
import asyncio
from dataclasses import asdict
from decimal import Decimal
import hashlib
import json
import time
from .domain import Reject,number,exact_sum
from .live import FEE_CURRENCY,Order,OrderLedger,validate_private_pair

MODE='DN_PRIVATE_FULL_LIMIT_ONE_IOC_V1'
TERMINAL={'COMPLETED_CONFIRMED','ATTENTION'}
# Additional read-only observations allowed when Lighter's two REST views lag.
PRIMARY_TRADE_HISTORY_RECHECKS = 3
ACK_LOOKUP_GRACE_SECONDS = 20


def elapsed_ms(start, end):
    """Local wall-clock observations can survive a restart, or move backwards."""
    return round((end - start) * 1000) if start is not None and end >= start else None


def submission_response_lost(error):
    from .execution_failure import exception_failure
    diagnostic = exception_failure(error) or {}
    return isinstance(error, (OSError, EOFError)) or diagnostic.get('stage') == 'rpc_transport'


class Worker:
    def __init__(self, root, primary, hedge, *, checkpoint=None):
        from types import SimpleNamespace
        validate_private_pair(*(SimpleNamespace(identity=v.identity,symbol=v.market.symbol) for v in (primary,hedge)))
        self.primary,self.hedge=primary,hedge
        self.ledger=OrderLedger(root,primary.identity)
        self.db=self.ledger.db
        self.db.execute('CREATE TABLE IF NOT EXISTS tasks (id TEXT PRIMARY KEY, data TEXT NOT NULL)');self.db.commit()
        self.checkpoint=checkpoint or (lambda stage: None)
        self.armed=False
        self.scope=[dict(identity=asdict(v.identity),symbol=v.market.symbol,asset_id=v.market.market_id,
                         max_quantity=str(v.authority.max_quantity),max_notional=str(v.authority.max_notional),
                         max_slippage_bps=str(v.authority.max_slippage_bps),
                         **({'allow_close':True} if v.authority.allow_close else {})) for v in (primary,hedge)]

    def __enter__(self):return self
    def __exit__(self,*args):
        self.primary.authority.lock();self.hedge.authority.lock();self.ledger.close()

    def arm(self, confirmation, *, lifetime):
        self.primary.authority.arm(confirmation,lifetime=lifetime)
        self.hedge.authority.arm(confirmation,lifetime=lifetime)
        self.armed=True

    def arm_operation(self, confirmation):
        self.primary.authority.arm_operation(confirmation)
        self.hedge.authority.arm_operation(confirmation)
        self.armed=True

    def add(self, intent):
        required={'id','quantity','side','primary_price','hedge_price','primary_reference','hedge_reference'}
        if (not isinstance(intent,dict) or set(intent)!=required or not isinstance(intent['id'],str)
                or not 1<=len(intent['id'])<=80 or intent['side'] not in ('buy','sell')):
            raise Reject('exact bounded worker intent required')
        quantity=number(intent['quantity'],True)
        for v in (self.primary,self.hedge):
            if quantity%v.market.size_step or quantity>v.authority.max_quantity:
                raise Reject('exact cross-venue base precision/quantity mismatch')
        for side in ('primary','hedge'):
            number(intent[side+'_price'],True);number(intent[side+'_reference'],True)
        old=self.db.execute('SELECT data FROM tasks WHERE id=?',(intent['id'],)).fetchone()
        if old:
            row=json.loads(old[0])
            if row['intent']!=intent or row['scope']!=self.scope:raise Reject('idempotency conflict or account/policy changed')
            return
        if self.db.execute("SELECT 1 FROM tasks WHERE json_extract(data,'$.status') NOT IN ('COMPLETED_CONFIRMED')").fetchone():
            raise Reject('one exclusive unresolved task per worker/account')
        # Closed tasks still leave positions. New tasks will fail the flat baseline.
        state=dict(version=1,mode=MODE,intent=intent,scope=self.scope,status='NEW',
                   phase='BASELINE',primary_filled='0',hedge_filled='0',residual_base='0',
                   fees_usdc='0',fills={'primary':[],'hedge':[]},journal=[],orders={})
        self._save(state,'created')

    def state(self, ident):
        row=self.db.execute('SELECT data FROM tasks WHERE id=?',(ident,)).fetchone()
        if not row:raise Reject('unknown private task')
        state=json.loads(row[0])
        if state['mode']!=MODE or state['version']!=1 or state['scope']!=self.scope:
            raise Reject('private state version/account/policy mismatch; no paper migration')
        return state

    def bytes(self, ident):
        return self.db.execute('SELECT data FROM tasks WHERE id=?',(ident,)).fetchone()[0].encode()

    def _save(self,s,event=None):
        if event:s['journal'].append(dict(sequence=len(s['journal'])+1,event=event,at=time.time()))
        self.db.execute('INSERT INTO tasks VALUES (?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data',
                        (s['intent']['id'],json.dumps(s,sort_keys=True,separators=(',',':'))));self.db.commit()

    async def _baseline(self, s, *, before_hedge=False):
        target=number(s['intent']['quantity'])
        for label,v in (('primary',self.primary),('hedge',self.hedge)):
            positions=await v.positions();orders=await v.open_orders()
            expected=(target if s['intent']['side']=='buy' else -target) if before_hedge and label=='primary' else Decimal(0)
            actual=Decimal(0)
            for p in positions:
                q=number(p['quantity'])
                if q and p.get('symbol')!=v.market.symbol:raise Reject('unrelated account inventory')
                actual+=q
            if actual!=expected or orders:raise Reject('positions/open-order baseline mismatch; no new order')
        self._save(s,'reconciled_before_hedge' if before_hedge else 'reconciled_flat_baseline')

    def _order(self,s,label):
        i=s['intent'];primary=label=='primary'
        # Include exact account scope in ID, never random regeneration on recovery.
        ident='0x'+hashlib.sha256((json.dumps(s['scope'],sort_keys=True)+i['id']+label).encode()).hexdigest()[:32]
        return Order(ident,i['side'] if primary else ('sell' if i['side']=='buy' else 'buy'),
                     number(i['quantity'] if primary else s['primary_filled']),
                     number(i[label+'_price']),number(i[label+'_reference']),'LIMIT' if primary else 'MARKET')

    async def _submit(self,s,label):
        venue=self.primary if label=='primary' else self.hedge
        order=self._order(s,label)
        venue.authority.check(venue.identity,venue.market.symbol,venue.market.market_id,order)
        pending = dict(client_id=order.client_id, status='PENDING')
        entry_ioc = label == 'hedge' and 'hedge_attempts' in s
        if entry_ioc:
            pending.update(quantity=str(order.quantity), price=str(order.price),
                           reference_price=str(order.reference_price), fills=[])
            s['hedge_attempts'].append(pending)
        s['orders'][label] = pending
        s['phase']=label.upper()+'_PENDING';s['status']='RUNNING'
        self._save(s,'write_ahead_'+label)
        self.checkpoint(s['phase'])
        timing = s.get('execution_timing')
        first_submit = timing is not None and (label == 'primary' or len(s['hedge_attempts']) == 1)
        if first_submit:
            if label == 'primary':
                timing['signal_to_submit_ms'] = elapsed_ms(s['signal_at'], time.time())
            else:
                timing['first_fill_observed_to_hedge_submit_ms'] = elapsed_ms(
                    s['orders']['primary'].get('first_fill_observed_at'), time.time())
            started_ns = time.monotonic_ns()
        try:
            ack = await venue.submit(order)
        except Exception as error:
            if not entry_ioc or not submission_response_lost(error):
                raise
            # The exchange may already have the write-ahead order.
            ack = dict(status='UNKNOWN')
        else:
            if first_submit:
                if label == 'primary' and ack['status'] == 'ACK_ONLY':
                    timing['submit_to_ack_ms'] = round((time.monotonic_ns() - started_ns) / 1_000_000)
                check = getattr(venue, 'last_signer_book_check', None)
                if check and check[0] == order.client_id:
                    leg = 'maker' if label == 'primary' else 'first_hedge'
                    timing[leg+'_signer_book_checks_ms'] = check[1]
        # Injected crash probe only: exchange acceptance precedes durable ACK.
        self.checkpoint(label.upper()+'_SENT')
        s['orders'][label].update(ack)
        if s.get('maker_timeout_seconds') and ack['status']=='ACK_ONLY' and ack.get('order_id') is not None:
            s['orders'][label]['accepted_at']=time.time()
        if (ack['status'] in ('REJECTED','UNKNOWN') and label=='primary'
                and s.get('maker_timeout_seconds') and order.kind=='LIMIT'):
            self._save(s,'maker_rejection_pending_verification' if ack['status']=='REJECTED'
                       else 'maker_submit_outcome_pending_verification')
            return
        if (entry_ioc or s.get('market_close')) and ack['status'] in ('UNKNOWN', 'REJECTED'):
            s['reason'] = label+' submission outcome unverified; reconciling same order'
            self._save(s, label+'_reconciliation_pending')
            return
        if ack['status']=='REJECTED':
            s.update(status='ATTENTION',reason=label+' rejected; no automatic flatten')
        elif ack['status']=='UNKNOWN':s.update(status='UNKNOWN',reason=label+' submission outcome unknown; reconciliation only')
        self._save(s,label+'_ack_not_fill')

    async def _observe(self,s,label):
        from .execution_failure import refusal_stage
        with refusal_stage('order_observation'):
            return await self._observe_order(s,label)

    async def _observe_order(self,s,label):
        venue=self.primary if label=='primary' else self.hedge
        o=s['orders'][label]
        entry_ioc = label == 'hedge' and 'hedge_attempts' in s
        first_ioc = label == 'primary' and s.get('market_close')
        from .execution_failure import refusal_stage
        with refusal_stage('order_status_request'):
            started = time.monotonic()
            status=await venue.order_status(o['client_id'])
            status_received = time.time()
        with refusal_stage('order_status_validation'):
            if status['status']=='absent_after_rejection':
                # A crash can lose the submit ACK while the signer retains its
                # exact reservation, rejection and authenticated absence proof.
                target_exit = 'maker' in s and 'hedge_attempts' in s
                rejected = (o['status'] == 'REJECTED' or
                            (target_exit and o['status'] in ('PENDING','UNKNOWN')
                             and status == dict(status='absent_after_rejection', filled_base='0')))
                if (label!='primary' or not s.get('maker_timeout_seconds') or not rejected
                        or o.get('order_id') is not None or s['fills'][label]):
                    raise Reject('changed primary order identity')
                o.pop('lookup_missing_since',None)
                o.update(status='REJECTED', last_status='absent_after_rejection',closed_verified=True)
                self._save(s,'maker_absent_after_rejection')
                return False
            if status.get('lookup_result')=='found_by_oid':
                self._save(s,'order_found_by_ack_id')
            if status['status']=='UNKNOWN':
                if label == 'primary' and 'hedge_attempts' in s and 'cancel_sent_at' in o:
                    o['last_status'] = 'UNKNOWN'
                    s['reason'] = 'maker cancellation outcome unknown; reconciling same order'
                    self._save(s, 'maker_ack_reconciliation_pending')
                    return False
                if entry_ioc or first_ioc:
                    if o.get('last_status') == 'UNKNOWN':
                        return False
                    o['last_status'] = 'UNKNOWN'
                    s.update(status='RUNNING', reason=label+' order unknown; reconciling same order')
                    self._save(s, label+'_reconciliation_pending')
                    return False
                missing_ack = (status.get('lookup_result')=='both_unknown' and o.get('status')=='ACK_ONLY'
                               and o.get('order_id') is not None and o['order_id']==status.get('order_id'))
                placement_error = o.get('status') in ('REJECTED','UNKNOWN')
                if s.get('maker_timeout_seconds') and label=='primary' and missing_ack:
                    o.setdefault('lookup_missing_since',status_received)
                    if not o.get('maker_reconciliation_pending'):
                        o['maker_reconciliation_pending']=True
                        s['reason']='acknowledged maker missing from order status; reconciling'
                        self._save(s,'maker_ack_reconciliation_pending')
                    return False
                if s.get('maker_timeout_seconds') and (missing_ack or (label=='primary' and placement_error)):
                    first = o.setdefault('lookup_missing_since',status_received)
                    if status_received-first < ACK_LOOKUP_GRACE_SECONDS:
                        self._save(s,'maker_error_lookup_read_only' if placement_error else 'order_lookup_retry_read_only')
                        return False
                s.update(status='UNKNOWN',reason=label+' order unknown; no resubmission')
                if status.get('lookup_result') in ('unknownOid','both_unknown'):
                    from .execution_log import emit_unknown_lookup
                    accepted = o.get('accepted_at')
                    both=status['lookup_result']=='both_unknown'
                    o['last_lookup'] = dict(method='orderStatus', key='cloid+oid' if both else 'cloid', result='unknownOid',
                        at=status_received, duration_ms=round((time.monotonic()-started)*1000),
                        since_ack_ms=round((status_received-accepted)*1000) if accepted is not None else None)
                    event = 'unknown_both_ids' if both else 'unknown_cloid_after_ack' if o.get('order_id') is not None else 'unknown_cloid'
                    self._save(s,event)
                    emit_unknown_lookup(s, label, venue.identity.deployment)
                    return False
                self._save(s,'unknown_'+label);return False
            oid=status.get('order_id')
            o.pop('lookup_missing_since',None)
            if o.pop('maker_reconciliation_pending',False):
                s.pop('reason',None)
            if status.get('lookup_result')=='found_in_open_orders':
                o['maker_recovered_open']=True
            if oid is None:raise Reject('order status lacks authoritative order id')
            if ((s.get('maker_timeout_seconds') or 'hedge_attempts' in s)
                    and o.get('order_id') is not None and str(o['order_id']) != str(oid)):
                raise Reject('changed authoritative order identity/history')
            if entry_ioc and any(str(a['order_id']) == str(oid) for a in s['hedge_attempts'][:-1]):
                raise Reject('changed authoritative order identity/history')
            # Keep the exchange's cancellation reason even if the separate trade read fails.
            if status['status']=='canceled-too-much-slippage' and o.get('venue_status')!=status['status']:
                o['venue_status']=status['status']
                self._save(s,label+'_canceled_slippage')
        with refusal_stage('fills_request'):
            fills=await venue.fills(oid)
            fills_received_at = time.time()
        with refusal_stage('fills_validation'):
            seen=set();total=Decimal(0)
            optional_fees=getattr(getattr(venue,'authority',None),'independent',False)
            for f in fills:
                expected_currency=FEE_CURRENCY[venue.identity.deployment]
                if f['id'] in seen or (not optional_fees and f['fee_currency']!=expected_currency):raise Reject('invalid fee/fill identity')
                seen.add(f['id']);total=exact_sum((total,number(f['quantity'],True)))
                number(f['price'],True)
                if not optional_fees:number(f['fee'])
                if 'executed_at' in f:
                    number(f['executed_at'],True)
            previous={f['id']:f for f in (o['fills'] if entry_ioc else s['fills'][label])}
            current={f['id']:f for f in fills}
            for ident,old in previous.items():
                new=current.get(ident)
                # Exchange time is optional metadata, not economic fill identity.
                # Old durable rows predate timestamp support. Enrich them only after
                # every immutable field matches; never erase a previously known time.
                ignored={'executed_at','fee','fee_currency'} if optional_fees else {'executed_at'}
                economic=lambda row:{k:v for k,v in row.items() if k not in ignored}
                if new is None or economic(new)!=economic(old):
                    raise Reject('fill history lost/changed; reconcile manually')
                if 'executed_at' in old:
                    number(old['executed_at'],True)
                    if 'executed_at' in new and number(new['executed_at'],True)!=number(old['executed_at'],True):
                        raise Reject('fill execution time changed; reconcile manually')
                    new['executed_at']=old['executed_at']
            target = number(s['intent']['quantity'] if label=='primary' else s['primary_filled'])
            if entry_ioc:
                target = number(o['quantity'], True)
            if total>target:raise Reject('confirmed order overfill; no automatic flatten')
            first_fill = fills and not s['fills'][label]
            if entry_ioc:
                prior = [row for attempt in s['hedge_attempts'][:-1] for row in attempt['fills']]
                if any(row['id'] in seen for row in prior):
                    raise Reject('trade identity reused across hedge attempts')
                combined = exact_sum(number(row['quantity'], True) for row in prior + fills)
                if combined > number(s['primary_filled']):
                    raise Reject('confirmed hedge exceeds maker fill')
                o.update(order_id=oid, last_status=status['status'].lower(), fills=fills,
                         filled_base=status.get('filled_base'))
                s['fills'][label] = prior + fills
                s[label+'_filled'] = str(combined)
            else:
                s['fills'][label]=fills;s[label+'_filled']=str(total)
            residual=exact_sum((number(s['primary_filled']),number(s['hedge_filled']).copy_negate()))
            if 'execution_timing' in s and len(current) > len(previous):
                if label == 'primary' and first_fill:
                    o['first_fill_observed_at'] = fills_received_at
                elif label == 'hedge':
                    delay = elapsed_ms(s['orders']['primary'].get('first_fill_observed_at'), fills_received_at)
                    if first_fill:
                        s['execution_timing']['first_fill_observed_to_hedge_fill_observed_ms'] = delay
                    if not residual:
                        s['execution_timing']['first_fill_observed_to_full_hedge_observed_ms'] = delay
            s['residual_base']=str(residual if s['intent']['side']=='buy' else residual.copy_negate())
            from .fill_fees import totals
            currencies=None if optional_fees else totals(f for rows in s['fills'].values() for f in rows)
            s['fees_by_currency']=currencies or {}
            s['fees_usdc']=None if currencies is None else currencies.get('USDC','0')
            state=status['status'].lower()
            if entry_ioc or first_ioc:
                from .stepwise import IOC_CANCELLATIONS, ioc_settled, maker_terminal
                if first_ioc:
                    o.update(order_id=oid, last_status=state, filled_base=status.get('filled_base'))
                o['settled'] = ioc_settled(state, status.get('filled_base'), total, target)
                if o['settled']:
                    s.pop('reason', None)
                    event = label+'_attempt_settled'
                elif maker_terminal(state) and state not in IOC_CANCELLATIONS:
                    s.update(status='ATTENTION', reason=label+' terminal outcome does not permit a residual order')
                    event = label+'_terminal_unverified'
                else:
                    s['reason'] = label+' outcome unverified; reconciling same order'
                    event = label+'_reconciliation_pending'
                self._save(s, event)
                self.checkpoint(label.upper()+'_FILLS_SAVED')
                return o['settled']
            if label=='hedge' and s.get('exit_ioc_retry'):
                from .spread_exit import zero_fill_ioc_cancellation
                if zero_fill_ioc_cancellation(state,status.get('filled_base'),total):
                    o['canceled_zero_verified']=True
            if label == 'primary' and (s.get('maker_timeout_seconds') or 'hedge_attempts' in s):
                from .stepwise import maker_terminal, POST_ONLY_REJECTIONS
                o.update(order_id=oid, last_status=state)
                if ('hedge_attempts' in s and state == 'filled' and status.get('filled_base') is not None
                        and number(status['filled_base']) != target):
                    raise Reject('status/trade conservation mismatch')
                pending_close = o.get('pending_close_history')
                if pending_close and (not maker_terminal(state) or status.get('filled_base') is None
                                      or number(status['filled_base']) != number(pending_close['reported'])):
                    raise Reject('changed authoritative order identity/history')
                if maker_terminal(state):
                    if state in POST_ONLY_REJECTIONS and total != 0:
                        raise Reject('post-only rejection conflicts with trades')
                    reported = status.get('filled_base')
                    if ('hedge_attempts' in s and reported is not None and total < number(reported) <= target
                            and (not pending_close or pending_close['reads'] < PRIMARY_TRADE_HISTORY_RECHECKS)):
                        o['pending_close_history'] = dict(reported=reported, reads=(pending_close or {}).get('reads', 0) + 1)
                        s['reason'] = 'maker closed; awaiting matching trade history'
                        self._save(s, 'primary_awaiting_trade_history')
                        return False
                    if status.get('filled_base') is None or total != number(status['filled_base']):
                        raise Reject('closed maker cumulative amount disagrees with trades')
                    o['closed_verified']=True
                    if 'hedge_attempts' in s:
                        o.pop('pending_close_history', None)
                        s.pop('reason', None)
                    if not total and not s.get('maker_timeout_seconds'):
                        s.update(status='ATTENTION', reason='maker closed without fills; no hedge due')
                    self._save(s,'maker_closed_verified')
                    return total > 0
            pending = o.get('pending_trade_history')
            reported_full = (label == 'primary' and state == 'filled' and status.get('filled_base') is not None
                             and number(status['filled_base']) == target)
            if pending and (not reported_full or oid != pending['order_id']):
                raise Reject('changed authoritative order identity/history')
            # A terminal status alone never establishes a fill. Individual trades are required.
            complete=state=='filled' and total==target
            if complete and label=='primary' and s.get('maker_timeout_seconds'):
                o['status_received_at'] = status_received
                o['fills_verified_at'] = time.time()
                if 'stream_received_at' in status:
                    o['stream_received_at'] = status['stream_received_at']
            if reported_full and total < target and (not pending or pending['reads'] < PRIMARY_TRADE_HISTORY_RECHECKS):
                o['pending_trade_history'] = dict(order_id=oid, reads=(pending['reads'] if pending else 0) + 1)
                s.update(reason='primary filled on venue; awaiting matching trade history')
                self._save(s,'primary_awaiting_trade_history')
                return False
            if pending and complete:
                del o['pending_trade_history']
                s.pop('reason', None)
            if state=='filled' and not complete:
                s.update(status='ATTENTION',reason='filled status disagrees with confirmed trade ledger')
                if pending:
                    self._save(s,'primary_trade_history_incomplete')
                    return False
            elif state in ('rejected','badalopxrejected','canceled','cancelled','expired') or 'canceled' in state:
                s.update(status='ATTENTION',reason=label+' terminal incomplete; no extra hedge or flatten')
            elif complete:s['status']='RUNNING'
            self._save(s,label+'_confirmed_trades')
            self.checkpoint(label.upper()+'_FILLS_SAVED')
            return complete

    async def tick(self, ident):
        s=self.state(ident)
        if not self.armed or s['status'] in TERMINAL:return s
        try:
            if s['phase']=='BASELINE':
                await self._baseline(s)
                await self._submit(s,'primary')
                return s
            if s['phase']=='PRIMARY_PENDING':
                if not await self._observe(s,'primary') or s['status'] in TERMINAL:return s
                await self._baseline(s,before_hedge=True)
                await self._submit(s,'hedge')
                return s
            if s['phase']=='HEDGE_PENDING':
                if await self._observe(s,'hedge') and s['status'] not in TERMINAL:
                    s.update(status='COMPLETED_CONFIRMED',phase='COMPLETE')
                    self._save(s,'completed_confirmed_positions_remain_open')
                return s
            raise Reject('invalid private task phase')
        except Exception as error:
            from .execution_failure import exception_failure
            failure=exception_failure(error) or dict(stage='worker_runtime',code='unclassified')
            s['failure']=failure
            # Durable terminal state precedes all best-effort log metadata.
            s.update(status='ATTENTION',reason='private reconciliation/authority/transport failure; no resubmit or flatten')
            self._save(s,'failure_requires_attention')
            try:
                from .execution_log import emit_failure
                venue=self.hedge if s['phase']=='HEDGE_PENDING' else self.primary
                emit_failure('worker_terminal',failure,deployment=venue.identity.deployment,task=s['intent']['id'])
            except Exception:pass
            return s

    async def serve(self, *, poll_seconds=1):
        if not 0.1<=poll_seconds<=60:raise Reject('invalid polling interval')
        while True:
            for (ident,) in self.db.execute('SELECT id FROM tasks').fetchall():
                await self.tick(ident)
            await asyncio.sleep(poll_seconds)
