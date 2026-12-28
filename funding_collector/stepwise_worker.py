"""Durable, sequential maker → taker entry (explicit v2 mode).

Read ``tick`` for the state machine, then its four phase handlers below.
Each entry child is one LIMIT plus protected IOCs for its confirmed fills.
Legacy Worker supplies immutable fill reconciliation and write-ahead submission;
its storage/order hooks below bind those operations to the current v2 parent.

V1 journals never migrate. An uncertain IOC is observed by its original ID.
"""
import asyncio
import hashlib
import json
import time
from decimal import Decimal

from .domain import Reject, number, exact_sum
from .execution_log import emit_entry_check, emit_read_backoff
from .live import Order
from .live_worker import Worker, elapsed_ms, submission_response_lost
from .public import PublicReadUnavailable
from .stepwise import ENTRY_WINDOW_SECONDS, UnsentMakerQuoteMoved, entry_deadline_reached, entry_mid_spread_bps, entry_minimum, set_entry_fees
from .stepwise import MODE, price_step, quantities, validate_policy, independent, executable_depth, timed_maker, remaining_step, MAKER_OPEN, target_maker_check
from .stepwise import points_mode, points_quote

TERMINAL_STATUSES = {'COMPLETED_CONFIRMED', 'ENTRY_FINISHED', 'ENTRY_PAUSED', 'ATTENTION', 'UNKNOWN'}
CHILD_MODE = 'STEP_CHILD_V2'
EXIT_CANCEL_ATTEMPTS = 3
EXIT_CANCEL_RECHECK_SECONDS = 60
READ_RETRY_DELAYS = (5, 10)
RATE_LIMIT_RETRY_DELAYS = (15, 30, 60)
LIGHTER_OPEN_ORDER_POLL_SECONDS = 30
POSITION_MISMATCH_RECHECKS = 3


def _read_recheck_at(failures, failure=None):
    delays = RATE_LIMIT_RETRY_DELAYS if failure and failure['code'] == 'read_rate_limited' else READ_RETRY_DELAYS
    return time.time() + delays[min(failures - 1, len(delays) - 1)]


def _entry_expired(state):
    return 'entry_deadline' in state and entry_deadline_reached(
        state['intent']['stepwise'], state['entry_deadline'], time.time())


def _maker_window_expired(state):
    return _entry_expired(state) or ('exit_deadline' in state and time.time() >= state['exit_deadline'])


def hedge_attempt_role(attempt):
    """Keep the original first-IOC ID for existing journals and signer grants."""
    return 'hedge' if attempt == 0 else f'hedge:{attempt}'


def client_id(scope, intent_id, step, role):
    """Same account, strategy, step and role always produce the same client ID."""
    payload = json.dumps(
        [MODE, scope, intent_id, step, role],
        sort_keys=True,
        separators=(',', ':'),
    )
    return '0x' + hashlib.sha256(payload.encode()).hexdigest()[:32]


class StepwiseWorker(Worker):
    def __init__(self, *args, snapshots, primary_snapshot=None, hedge_snapshot=None, prefetch_hedge=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.snapshots = snapshots
        self.primary_snapshot = primary_snapshot or (lambda: self.snapshots()[0])
        self.hedge_snapshot = hedge_snapshot or (lambda: self.snapshots()[1])
        self.prefetch_hedge = prefetch_hedge
        self._parent = None
        self._tick_lock = asyncio.Lock()
        self._last_entry_check = (None, 0)
        self.entry_check = None

    def add(self, intent):
        required = {'id', 'quantity', 'side', 'stepwise'}
        if (
            not isinstance(intent, dict)
            or set(intent) != required
            or not isinstance(intent['id'], str)
            or not 1 <= len(intent['id']) <= 80
            or intent['side'] not in ('buy', 'sell')
        ):
            raise Reject('exact v2 stepwise intent required')
        validate_policy(intent['stepwise'])
        total = number(intent['quantity'], True)
        if total != number(intent['stepwise']['total_target'], True):
            raise Reject('total alias mismatch')
        for venue in (self.primary, self.hedge):
            if not independent(intent['stepwise']) and total > venue.authority.max_quantity:
                raise Reject('aggregate target exceeds scope')

        existing = self.db.execute(
            'SELECT data FROM tasks WHERE id=?', (intent['id'],)
        ).fetchone()
        if existing:
            if self.state(intent['id'])['intent'] != intent:
                raise Reject('idempotency conflict')
            return
        if self.db.execute('SELECT 1 FROM tasks').fetchone():
            raise Reject('exclusive stepwise workload required; reconcile old inventory')

        state = dict(
            version=2, mode=MODE, intent=intent, scope=self.scope,
            status='NEW', phase='BASELINE', primary_filled='0',
            hedge_filled='0', residual_base='0', fees_usdc='0',
            fills={'primary': [], 'hedge': []}, journal=[], orders={}, children=[],
        )
        grant = getattr(getattr(self.primary, 'spec', None), 'stepwise', None)
        if timed_maker(intent['stepwise']) and 'exit_spread' not in (grant or {}):
            start = time.time()
            # Keep timed-maker reconciliation even when the approved entry has no expiry.
            deadline = None if intent['stepwise'].get('wait_until_stopped') else start + ENTRY_WINDOW_SECONDS
            state.update(entry_deadline=deadline, entry_attempt=1)
            if intent['stepwise'].get('staged_entry'):
                state['entry_started_at'] = start
        self._save(state, 'created')

    def state(self, ident):
        row = self.db.execute(
            'SELECT data FROM tasks WHERE id=?', (ident,)
        ).fetchone()
        if not row:
            raise Reject('unknown private task')
        state = json.loads(row[0])
        if state['mode'] != MODE or state['version'] != 2 or state['scope'] != self.scope:
            raise Reject('v2 scope/version mismatch; no migration')
        return state

    async def tick(self, ident):
        """Advance once; a newly eligible maker is submitted in this same tick."""
        async with self._tick_lock:
            return await self._tick_locked(ident)

    async def _tick_locked(self, ident):
        state = self.state(ident)
        self._parent = state
        if not self.armed or state['status'] in TERMINAL_STATUSES:
            return state
        if time.time() < state.get('recheck_at', 0):
            # During a regular Lighter order poll delay, book updates can still
            # invalidate the limit. Transport backoff is a separate wait.
            if state.get('book_watch_until') != state['recheck_at']:
                return state
            if self._resting_maker_remains(state, state['children'][-1], self.snapshots, self.hedge_snapshot):
                return state
            state['children'][-1]['orders']['primary']['target_lost'] = True
            state.pop('recheck_at', None)
            self._save(state, 'maker_target_lost_before_poll')
        state.pop('book_watch_until', None)

        handlers = {
            'BASELINE': self._start_next_step,
            'PRIMARY_READY': self._resume_priced_step,
            'PRIMARY_PENDING': self._observe_primary,
            'HEDGE_PENDING': self._observe_hedge,
        }
        tracks_hedge_attempts = ('min_spread_bps' not in state or 'exit_target_bps' in state or 'market_close_slot' in state
                                 or points_mode(state['intent']['stepwise']))
        try:
            if ('entry_deadline' not in state and 'min_spread_bps' not in state
                    and timed_maker(state['intent']['stepwise'])):
                self._recover_entry_deadline(state)
            if state['children'] and tracks_hedge_attempts:
                self._restore_attempts(state['children'][-1])
            handler = handlers.get(state['phase'])
            if handler is None:
                raise Reject('invalid v2 phase')
            await handler(state)
            if state['phase'] == 'BASELINE' and state['status'] not in TERMINAL_STATUSES:
                self._pause_if_expired(state)
        except Exception as error:
            from .execution_failure import exception_failure, retryable_order_read
            if state['phase'] in ('PRIMARY_PENDING', 'HEDGE_PENDING') and tracks_hedge_attempts:
                # Observation may fail validation or projection after constructing
                # candidate fills. Record the failure against the last committed evidence.
                state = self.state(ident)
                self._parent = state
            failure=exception_failure(error) or dict(stage='worker_runtime',code='unclassified')
            if ('min_spread_bps' not in state and independent(state['intent']['stepwise'])
                    and retryable_order_read('positions', failure)):
                state['position_read_failures'] = state.get('position_read_failures', 0) + 1
                state['recheck_at'] = _read_recheck_at(state['position_read_failures'], failure)
                self._save(state, 'position_read_retry')
                return state
            if failure is not None:
                state['failure']=failure
                if state['children']:
                    state['children'][-1].update(failure=dict(failure),status='ATTENTION')
            state.update(
                status='ATTENTION',
                reason='Stepwise reconciliation/authority/transport failure; no resubmit or flatten',
            )
            self._save(state, 'failure_requires_attention')
            if failure is not None:
                try:
                    from .execution_log import emit_failure
                    label='hedge' if state['phase']=='HEDGE_PENDING' else 'primary'
                    venue=self.hedge if label=='hedge' else self.primary
                    emit_failure('worker_terminal',failure,deployment=venue.identity.deployment,
                                 task=state['intent']['id'],step=state['children'][-1]['step'] if state['children'] else None)
                except Exception:
                    pass
        return state

    def _recover_entry_deadline(self, state):
        # The bounded journal can have lost "created". Never grant another
        # hour from a later child, reprice, journal row, or worker restart.
        starts = [row.get('at') for row in state['journal'] if row.get('event') == 'created']
        starts.append(state.get('entry_started_at'))
        now = time.time()
        known = [at for at in starts if type(at) in (int, float) and 0 <= at <= now]
        deadline = min(known) + ENTRY_WINDOW_SECONDS if known else 0
        state.update(entry_deadline=deadline, entry_attempt=1)
        self._save(state, 'entry_deadline_recovered')

    def _pause_if_expired(self, state):
        if not _entry_expired(state):
            return False
        if (state['phase'] != 'BASELINE' or number(state['primary_filled']) != number(state['hedge_filled'])
                or number(state['residual_base']) != 0):
            raise Reject('entry deadline reached with unsettled orders or fills')
        state.pop('waiting_reason', None)
        state.pop('reason', None)
        state['status'] = 'ENTRY_PAUSED'
        self._save(state, 'entry_deadline_paused')
        return True

    @staticmethod
    def _restore_attempts(child):
        """Bind the active order to its history row, including pre-attempt v2 journals."""
        order = child['orders'].get('hedge')
        attempts = child.setdefault('hedge_attempts', [])
        if order is None:
            return
        if not attempts:
            order.update(quantity=child['primary_filled'], price=child['intent']['hedge_price'],
                         reference_price=child['intent']['hedge_reference'], fills=child['fills']['hedge'])
            attempts.append(order)
        else:
            if attempts[-1] != order:
                raise Reject('active hedge differs from durable attempt')
            child['orders']['hedge'] = attempts[-1]

    async def _verify_account_fees(self):
        from .entry_cost_policy import read_fees, require_fee_bound
        for venue in (self.primary,self.hedge):
            spec=getattr(venue,'spec',None)
            if spec and spec.stepwise and spec.stepwise.get('server_auto'):
                require_fee_bound(spec,await read_fees(venue,spec))

    async def _submit(self, child, label):
        # Both account bounds must still hold before the next write-ahead order.
        await self._verify_account_fees()
        try:
            return await super()._submit(child,label)
        except UnsentMakerQuoteMoved:
            if label!='primary' or child.get('market_close'):raise
            state=self._parent
            state['children'].pop()
            state.update(status='WAITING',phase='BASELINE',waiting_reason='Maker price moved before submission')
            if self._pause_if_expired(state):
                return
            self._save(state,'maker_requote_before_send')
        except Exception as error:
            if (label != 'primary' or not ('entry_deadline' in self._parent or 'exit_deadline' in self._parent or child.get('market_close'))
                    or child['phase'] != 'PRIMARY_PENDING' or not submission_response_lost(error)):
                raise
            child['orders'][label]['status'] = 'UNKNOWN'
            self._save(child, 'maker_submit_outcome_pending_verification')

    async def _start_next_step(self, state):
        if self._pause_if_expired(state):
            return
        await self._owned_baseline(state)
        policy = state['intent']['stepwise']
        if not state['children'] and independent(policy) and 'position_baseline' not in state:
            state['position_baseline'] = await self._instrument_positions()
            self._save(state, 'entry_position_baseline')
        try:
            samples = self.snapshots()
            snapshots_returned_at = time.time()
        except PublicReadUnavailable:
            if not timed_maker(policy):raise
            self._log_entry_check(state, 'books_unavailable', None, time.time())
            state.update(status='WAITING',waiting_reason='Public market data temporarily unavailable')
            self._save(state,'waiting_entry_books')
            return
        quantities(policy, [sample[0] for sample in samples])
        for sample, venue in zip(samples, (self.primary, self.hedge)):
            if (sample[0].symbol, sample[0].market_id) != (venue.market.symbol, venue.market.market_id):
                raise Reject('fresh scope mismatch')

        index = len(state['children'])
        if 'max_steps' in policy and index >= policy['max_steps']:
            raise Reject('maker step limit reached')
        quantity = remaining_step(policy, state['primary_filled'])
        now = time.time()
        quote = price_step(
            policy, state['intent']['side'], quantity,
            *samples, started_at=state.get('entry_started_at'), now=now,
        )
        signal_at = time.time()
        if timed_maker(policy) and not points_mode(policy):
            spread = entry_mid_spread_bps(state['intent']['side'], samples[0][1], samples[1][1], now=now)
            minimum = entry_minimum(policy, state.get('entry_started_at'), now)
            if spread is None:
                reason = 'stale_books'
            elif 'entry_target_bps' not in policy and spread < minimum:
                reason = 'below_threshold'
            elif quote is None:
                reason = 'no_admissible_maker_quote'
            else:
                reason = 'maker_quote_ready'
            fresh_until = min(sample[1].observed_at for sample in samples) + 3
            self._log_entry_check(state, reason, spread, now, fresh_until)
        if quote is None:
            if state['status'] != 'WAITING':
                state.update(
                    status='WAITING',
                    waiting_reason=('No fresh passive quote or hedge depth' if points_mode(policy)
                                    else 'No admissible fresh pair-cost edge/depth; no order'),
                )
                self._save(state, 'waiting_pair_cost')
            return

        child = self._new_child(state, index, quantity, quote)
        # observed_at is sometimes a cache/venue freshness bound, not receipt.
        metadata = [meta if isinstance(meta, dict) else {} for _, _, meta in samples]
        receipts = [meta.get('received_at') for meta in metadata]
        known_receipts = all(type(at) in (float, int) and 0 < at <= snapshots_returned_at for at in receipts)
        child['signal_at'] = signal_at
        child['execution_timing'] = dict(
            step=index, receipt_basis='latest_book_receipt' if known_receipts else 'worker_snapshot_return',
            book_sources=[meta.get('source') if meta.get('source') in ('ws', 'rest') else None for meta in metadata],
            receipt_to_signal_ms=elapsed_ms(max(receipts) if known_receipts else snapshots_returned_at, signal_at),
            signal_to_submit_ms=None, submit_to_ack_ms=None, maker_signer_book_checks_ms=None,
            first_fill_observed_to_hedge_submit_ms=None, first_fill_observed_to_hedge_fill_observed_ms=None,
            first_fill_observed_to_full_hedge_observed_ms=None, first_hedge_signer_book_checks_ms=None)
        child['hedge_attempts'] = []
        child['entry_hedge_vwap']=str(quote['hedge_vwap'])
        if timed_maker(policy):
            child['maker_timeout_seconds'] = 60
        self._check_primary_budget(state, child, samples)
        state['children'].append(child)
        state.pop('waiting_reason', None)
        state.update(phase='PRIMARY_READY', status='RUNNING')
        # Persist the exact child plan before any attempt to send it.
        self._save(state, 'child_priced')
        self.checkpoint('CHILD_PRICED')
        await self._submit(child, 'primary')

    def _log_entry_check(self, state, reason, spread, now, fresh_until=None, maker_spread=None):
        if points_mode(state['intent']['stepwise']):
            return
        minimum = entry_minimum(state['intent']['stepwise'], state.get('entry_started_at'), now)
        # Display history only. An unavailable pair still has no current spread.
        last_spread = ((self.entry_check or {}).get('last_spread_bps')
                       if spread is None else str(spread))
        self.entry_check = dict(spread_bps=None if spread is None else str(spread),
                                last_spread_bps=last_spread, minimum_bps=str(minimum), fresh_until=fresh_until)
        if maker_spread is not None:
            self.entry_check['maker_spread_bps'] = str(maker_spread)
        key = (reason, minimum)
        previous, logged_at = self._last_entry_check
        tick = time.monotonic()
        if key != previous or tick - logged_at >= 30:
            emit_entry_check(state['intent']['id'], len(state['children']), reason, spread, minimum, maker_spread)
            self._last_entry_check = (key, tick)

    async def _resume_priced_step(self, state):
        if timed_maker(state['intent']['stepwise']) or 'maker' in state['children'][-1]:
            if state['children'][-1]['orders']:
                raise Reject('cannot reprice an attempted maker')
            state['children'].pop()
            state.update(phase='BASELINE',status='RUNNING')
            self._save(state,'recheck_unsent_maker')
            return await self._start_next_step(state)
        await self._owned_baseline(state)
        self._check_primary_budget(state, state['children'][-1], self.snapshots())
        await self._submit(state['children'][-1], 'primary')

    def _check_primary_budget(self, state, child, samples):
        from .stepwise import check_remaining_budget
        quantity = number(child['intent']['quantity'], True)
        for label, venue, sample in zip(('primary', 'hedge'), (self.primary, self.hedge), samples):
            if (sample[0].symbol, sample[0].market_id) != (venue.market.symbol, venue.market.market_id):
                raise Reject('fresh scope mismatch')
            side = state['intent']['side']
            if label == 'hedge':
                side = 'sell' if side == 'buy' else 'buy'
            depth = executable_depth(state['intent']['stepwise'], sample[1], side, quantity)
            sample[0].validate(quantity, depth['worst_price'])
            price = number(child['intent'][label + '_price'], True)
            if not independent(state['intent']['stepwise']) and label == 'hedge' and ((side == 'buy' and price < depth['worst_price'])
                                     or (side == 'sell' and price > depth['worst_price'])):
                raise Reject('saved hedge protection cannot cover fresh full step')
            sample[0].validate(quantity, price)
            check_remaining_budget(venue.authority, quantity, price, self._reserved_orders(state, label),
                                   depth_price=depth['worst_price'])

    @staticmethod
    def _reserved_orders(state, label):
        """Fixed grants charge submitted size/price, including the unfilled part of each IOC."""
        if independent(state['intent']['stepwise']):
            return []
        requests = []
        for child in state['children']:
            if label not in child['orders']:
                continue
            if label == 'hedge' and child.get('hedge_attempts'):
                requests.extend(child['hedge_attempts'])
            else:
                # Completed children from older journals have one hedge per maker.
                quantity = child['intent']['quantity'] if label == 'primary' else child['primary_filled']
                requests.append(dict(quantity=quantity, price=child['intent'][label + '_price']))
        return requests

    async def _observe(self, child, label):
        from .execution_failure import exception_failure, retryable_order_read
        order = child['orders'][label]
        try:
            result = await super()._observe(child, label)
        except Reject as error:
            failure = exception_failure(error)
            if not any(retryable_order_read(method, failure) for method in ('order_status', 'fills')):
                raise
            order['read_failures'] = order.get('read_failures', 0) + 1
            order['read_failure'] = failure
            child['recheck_positions'] = True
            self._parent['recheck_at'] = _read_recheck_at(order['read_failures'], failure)
            self._save(child, label + '_read_retry')
            emit_read_backoff(self._parent, self.primary if label == 'primary' else self.hedge,
                              failure, order['read_failures'], retry_at=self._parent['recheck_at'])
            return False
        attempts = order.pop('read_failures', None)
        if attempts:
            failure = order.pop('read_failure', None)
            self._parent.pop('recheck_at', None)
            self._save(child, label + '_read_recovered')
            emit_read_backoff(self._parent, self.primary if label == 'primary' else self.hedge,
                              failure, attempts)
        return result

    async def _observe_primary(self, state):
        if _maker_window_expired(state):
            # Entry pricing is irrelevant now. Only read a book if a confirmed
            # fill actually needs a hedge; public reads must not delay cancel.
            return await self._reconcile_primary(state, self.hedge_snapshot)
        if 'entry_target_bps' in state['intent']['stepwise'] or points_mode(state['intent']['stepwise']):
            # Use the same synchronized pair source as initial placement. A fill
            # needs only the independent hedge book, even if the pair is stale.
            return await self._reconcile_primary(state, self.hedge_snapshot, read_pair=self.snapshots)
        paired = timed_maker(state['intent']['stepwise']) and 'min_spread_bps' not in state
        if self.prefetch_hedge or paired:
            # Start the public read alongside private reconciliation. No signing
            # or quantity selection happens until confirmed maker trades exist.
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=2 if paired else 1) as pool:
                pending = pool.submit(self.hedge_snapshot)
                primary = pool.submit(self.primary_snapshot) if paired else None
                def recent_book():
                    from .public import PublicReadUnavailable
                    try:
                        sample = pending.result()
                    except PublicReadUnavailable:
                        return self.hedge_snapshot()
                    if 0 <= time.time() - sample[1].observed_at <= 3:
                        return sample
                    return self.hedge_snapshot()
                # The maker book is needed only for a resting limit. A confirmed
                # fill can use the hedge future without waiting for the maker book.
                def read_pair():
                    return primary.result(), pending.result()
                return await self._reconcile_primary(state, recent_book, read_pair=read_pair if paired else None)
        return await self._reconcile_primary(state, self.hedge_snapshot)

    async def _reconcile_primary(self, state, read_book, *, read_pair=None):
        child = state['children'][-1]
        order = child['orders']['primary']
        if (('entry_deadline' in state or 'exit_deadline' in state)
                and (order.get('closed_verified') or 'fills_verified_at' in order)):
            # A crash can separate durable final trades from the hedge WAL.
            # A later missing lookup cannot turn that proven fill into a zero.
            complete = number(child['primary_filled']) > 0
        else:
            complete = await self._observe(child, 'primary')
            if order.get('read_failures'):
                return
        if state['status'] in TERMINAL_STATUSES:
            return
        cancel_event = None
        now = time.time()
        if (not complete and 'exit_deadline' in state and 'cancel_sent_at' in order
                and not order.get('closed_verified')):
            # The WAL is not a cancel receipt. Only the authenticated open
            # observation in this tick permits asking again for the same ID.
            if (order.get('last_status') not in MAKER_OPEN or now < state['exit_deadline']
                    or now < order['cancel_sent_at'] + EXIT_CANCEL_RECHECK_SECONDS):
                return
            if order.get('cancel_attempts', 1) >= EXIT_CANCEL_ATTEMPTS:
                self._exit_cancel_attention(child)
                return
            cancel_event = 'exit_maker_cancel_retry'
        elif (not complete and 'hedge_attempts' in child and number(child['primary_filled']) > 0
                and order.get('last_status') in MAKER_OPEN):
            if 'cancel_sent_at' not in order:
                cancel_event = 'maker_partial_cancel_requested'
            elif time.time() >= order['cancel_sent_at'] + 60 and not _maker_window_expired(state):
                raise Reject('maker cancellation unconfirmed; no replacement')
        elif not complete and child.get('maker_timeout_seconds'):
            if 'lookup_missing_since' in order:
                return
            if order.get('closed_verified'):
                child.update(status='CANCELED', phase='BASELINE')
                state.update(status='RUNNING', phase='BASELINE')
                self._save(state, 'maker_zero_confirmed_requote')
            elif ('cancel_sent_at' in order and time.time() >= order['cancel_sent_at'] + 60
                  and not order.get('maker_recovered_open') and not _maker_window_expired(state)):
                raise Reject('maker cancellation unconfirmed; no replacement')
            elif order.get('last_status') in MAKER_OPEN:
                now = time.time()
                if 'accepted_at' not in order:
                    order['accepted_at'] = now
                    self._save(child, 'maker_resting')
                if 'cancel_sent_at' not in order:
                    policy = state['intent']['stepwise']
                    expired = (_maker_window_expired(state) or
                               ('entry_target_bps' not in policy and now >= order['accepted_at'] + 60))
                    recheck = timed_maker(policy) or 'maker' in child
                    recovered = order.get('maker_recovered_open')
                    if expired or recovered or order.get('target_lost') or (recheck and not self._resting_maker_remains(
                            state, child, read_pair, read_book)):
                        cancel_event = 'maker_cancel_requested' if expired or recovered else 'maker_hedge_edge_lost'
        if cancel_event:
            if 'exit_deadline' in state:
                # Older target-exit journals recorded the first WAL timestamp only.
                prior = order.get('cancel_attempts', int('cancel_sent_at' in order))
                order['cancel_attempts'] = prior + 1
            order['cancel_sent_at'] = time.time()
            self._save(child, cancel_event)
            try:
                await self.primary.cancel_maker(order['client_id'])
            except Exception as error:
                if ('exit_deadline' in state and isinstance(error, Reject)
                        and error.args == ('exit_cancel_unconfirmed',)):
                    self._exit_cancel_attention(child)
                    return
                # The cancel may have succeeded. Reconcile the original maker.
                if 'hedge_attempts' not in child or not submission_response_lost(error):
                    raise
        if complete and state['status'] not in ('ATTENTION', 'UNKNOWN'):
            await self._owned_baseline(state)
            if not await self._entry_positions_match(state, child):
                return
            if not self._refresh_hedge(state, child, read_book):
                return
            await self._submit(child, 'hedge')

        elif (not cancel_event and state['phase'] == 'PRIMARY_PENDING'
              and self.primary.identity.deployment in ('lighter-core-mainnet', 'lighter-rh-mainnet')
              and order.get('last_status') in ('new', 'open') and not child['fills']['primary']
              and 'cancel_sent_at' not in order):
            next_check = time.time() + LIGHTER_OPEN_ORDER_POLL_SECONDS
            deadline = state.get('exit_deadline', state.get('entry_deadline'))
            if deadline is not None:
                next_check = min(next_check, deadline)
            if 'accepted_at' in order and 'entry_target_bps' not in state['intent']['stepwise']:
                next_check = min(next_check, order['accepted_at'] + 60)
            state['recheck_at'] = next_check
            if 'entry_target_bps' in state['intent']['stepwise']:
                state['book_watch_until'] = next_check
            self._save(state)

    def _exit_cancel_attention(self, child):
        child.update(status='ATTENTION', reason='Exit maker cancellation unconfirmed; '
                     'cancel and reconcile this order before closing any remaining position')
        self._save(child, 'exit_maker_cancel_requires_attention')

    def _resting_maker_remains(self, state, child, read_pair, read_book):
        policy = state['intent']['stepwise']
        if read_pair is None:
            return self._maker_edge_remains(child, policy, read_book)
        try:
            primary, hedge = read_pair()
            for sample, venue in zip((primary, hedge), (self.primary, self.hedge)):
                market = sample[0]
                if (market.symbol, market.market_id) != (venue.market.symbol, venue.market.market_id):
                    self._log_entry_check(state, 'book_scope_changed', None, time.time())
                    return False
        except Exception:
            self._log_entry_check(state, 'books_unavailable', None, time.time())
            return False
        now = time.time()
        intent = state['intent']
        if points_mode(policy):
            quote = points_quote(intent['side'], number(child['intent']['quantity'], True), primary, hedge, now)
            return quote is not None and quote['primary_price'] == number(child['intent']['primary_price'])
        spread = entry_mid_spread_bps(intent['side'], primary[1], hedge[1], now=now)
        if 'entry_target_bps' in policy:
            reason, maker_spread = target_maker_check(
                policy, intent['side'], number(child['intent']['quantity'], True),
                number(child['intent']['primary_price'], True), primary, hedge, now)
            self._log_entry_check(state, reason, spread, now,
                                  min(primary[1].observed_at, hedge[1].observed_at) + 3, maker_spread)
            return reason == 'maker_resting'
        minimum = entry_minimum(policy, state.get('entry_started_at'), now)
        meets = spread is not None and spread >= minimum
        reason = 'stale_books' if spread is None else 'maker_resting' if meets else 'below_threshold'
        self._log_entry_check(state, reason, spread, now,
                              min(primary[1].observed_at, hedge[1].observed_at) + 3)
        return meets and self._maker_edge_remains(child, policy, read_book)

    def _maker_edge_remains(self, child, policy, read_book):
        from .stepwise import maker_price_bound
        try:
            market,book,_=read_book()
            if (market.symbol,market.market_id)!=(self.hedge.market.symbol,self.hedge.market.market_id):
                return False
            buy=child['intent']['side']=='buy'
            now=time.time()
            depth=book.walk('sell' if buy else 'buy',number(child['intent']['quantity'],True),now,3)
            price=number(child['intent']['primary_price'],True)
            bound = maker_price_bound(policy, child['intent']['side'], depth['vwap'],
                                      started_at=self._parent.get('entry_started_at') if policy.get('staged_entry') else None,
                                      now=now)
            return price <= bound if buy else price >= bound
        except Exception:
            # An unreadable market cannot justify keeping a resting maker order.
            return False

    def _refresh_hedge(self, state, child, read_book):
        """Use current executable depth after fill; never wait for entry edge again.

        Only an unsent IOC can be repriced. Its exact price is saved before the
        existing write-ahead submission and remains inside the original grant.
        """
        from .stepwise import check_remaining_budget
        previous = child['orders'].get('hedge')
        if previous is not None and not previous.get('settled'):
            raise Reject('cannot reprice an attempted hedge')
        quantity = self._hedge_due(child)
        side = 'sell' if child['intent']['side'] == 'buy' else 'buy'
        try:
            market, book, _ = read_book()
            if not 0 <= time.time() - book.observed_at <= 3:
                raise PublicReadUnavailable('stale hedge book')
            depth = executable_depth(state['intent']['stepwise'], book, side, quantity)
        except (OSError, PublicReadUnavailable):
            # Only the read failed. Keep the confirmed exposure and re-enter
            # reconciliation before pricing any still-unsent hedge.
            if 'min_spread_bps' in state or not independent(state['intent']['stepwise']):
                raise
            failures = child.get('hedge_book_failures', 0) + 1
            child.update(hedge_book_failures=failures, recheck_positions=True)
            state['recheck_at'] = _read_recheck_at(failures)
            self._save(child, 'hedge_book_retry')
            emit_read_backoff(state, self.hedge, dict(stage='hedge_book_request', code='book_stale'),
                              failures, retry_at=state['recheck_at'])
            return False
        except Reject:
            if previous is None:
                raise
            child.update(status='ATTENTION', reason='fresh hedge depth unavailable for confirmed residual')
            self._save(child, 'hedge_residual_book_stale')
            return False
        if (market.symbol, market.market_id) != (self.hedge.market.symbol, self.hedge.market.market_id):
            raise Reject('fresh hedge scope mismatch')
        attempts = child.pop('hedge_book_failures', None)
        if attempts:
            state.pop('recheck_at', None)
            emit_read_backoff(state, self.hedge, dict(stage='hedge_book_request', code='book_stale'), attempts)
        price = depth['worst_price']
        first = child['orders']['primary']
        if ((first.get('closed_verified') or first.get('settled') or previous)
                and (quantity < market.min_size or quantity % market.size_step or quantity * price < market.min_quote)):
            child.update(status='ATTENTION', reason='confirmed residual outside hedge size or notional minimum'
                         if previous else 'confirmed maker quantity outside hedge size or notional minimum')
            self._save(child, 'hedge_residual_below_minimum' if previous else 'partial_hedge_below_minimum')
            return False
        market.validate(quantity, price)
        if independent(state['intent']['stepwise']):
            price = self._hedge_price(child, market, quantity, side, price)
            market.validate(quantity, price)
        from .execution_failure import refusal_stage
        with refusal_stage('reservation'):
            check_remaining_budget(self.hedge.authority, quantity, price, self._reserved_orders(state, 'hedge'),
                                   depth_price=price)
        reference = (book.sides['bids'][0][0] + book.sides['asks'][0][0]) / 2
        child['intent'].update(hedge_price=str(price), hedge_reference=str(reference))
        child['before_submit_hedge_vwap']=str(depth['vwap'])
        self._save(state, 'hedge_refreshed_after_fill')
        return True

    def _hedge_price(self, child, market, quantity, side, executable):
        return market.market_ioc_price(quantity,side,executable)

    @staticmethod
    def _hedge_due(child):
        if 'hedge_attempts' not in child:  # legacy exits retain their separate retry contract
            return number(child['primary_filled'], True)
        return exact_sum((number(child['primary_filled']), number(child['hedge_filled']).copy_negate()))

    async def _observe_hedge(self, state):
        child = state['children'][-1]
        entry = 'hedge_attempts' in child
        complete = child['orders']['hedge'].get('settled') or await self._observe(child, 'hedge')
        if not entry and independent(state['intent']['stepwise']) and not complete and number(child['hedge_filled'])>0:
            child.update(status='ATTENTION',reason='partial IOC; no additional hedge or resubmit')
            self._save(child,'failure_requires_attention')
        if not complete or state['status'] in ('ATTENTION', 'UNKNOWN'):
            return
        await self._owned_baseline(state)
        if not await self._entry_positions_match(state, child):
            return
        if entry and self._hedge_due(child):
            if self._refresh_hedge(state, child, self.hedge_snapshot):
                await self._submit(child, 'hedge')
            return
        child.update(status='COMPLETED_CONFIRMED', phase='COMPLETE')
        if child.get('entry_hedge_vwap') and child.get('before_submit_hedge_vwap'):
            fills=child['fills']
            latency=None
            if all(f.get('executed_at') for rows in fills.values() for f in rows):
                last={leg:max(number(f['executed_at']) for f in rows) for leg,rows in fills.items()}
                if last['hedge']>=last['primary']:
                    latency=int((last['hedge']-last['primary'])*1000)
            actual=sum(number(f['price'])*number(f['quantity']) for f in fills['hedge'])/number(child['hedge_filled'],True)
            child['hedge_measurement']=dict(fill_to_fill_ms=latency,entry_quote=child['entry_hedge_vwap'],
                before_submit=child['before_submit_hedge_vwap'],execution=str(actual))
            primary = child['orders']['primary']
            if 'fills_verified_at' in primary:
                measurement = child['hedge_measurement']
                measurement['primary_source'] = 'userFills WS' if 'stream_received_at' in primary else 'REST'
                measurement['status_to_verified_ms'] = round((primary['fills_verified_at'] - primary['status_received_at']) * 1000)
                if all(f.get('executed_at') for f in fills['primary']):
                    executed = max(float(f['executed_at']) for f in fills['primary'])
                    measurement['fill_to_verified_ms'] = round((primary['fills_verified_at'] - executed) * 1000)
                    if 'stream_received_at' in primary:
                        measurement['fill_to_stream_ms'] = round((float(primary['stream_received_at']) - executed) * 1000)
            state['last_hedge_measurement']=child['hedge_measurement']
        done = number(state['primary_filled']) == number(state['intent']['quantity'])
        if done and independent(state['intent']['stepwise']):
            set_entry_fees(state)
        state.update(
            status='COMPLETED_CONFIRMED' if done else 'RUNNING',
            phase='COMPLETE' if done else 'BASELINE',
        )
        event = 'completed_confirmed_positions_remain_open' if done else 'child_hedged_next_step'
        self._save(state, event)

    @staticmethod
    def _new_child(parent, index, quantity, quote):
        prices = {
            key: str(quote[key])
            for key in ('primary_price', 'hedge_price', 'primary_reference', 'hedge_reference')
        }
        return dict(
            version=1, mode=CHILD_MODE, step=index, scope=parent['scope'],
            intent=dict(
                id=parent['intent']['id'], quantity=str(quantity),
                side=parent['intent']['side'], **prices,
            ),
            status='RUNNING', phase='BASELINE', primary_filled='0',
            hedge_filled='0', residual_base='0', fees_usdc='0',
            fills={'primary': [], 'hedge': []}, journal=[], orders={},
        )

    async def _instrument_positions(self):
        from .execution_failure import refusal_stage
        positions = {}
        for label, venue in (('primary', self.primary), ('hedge', self.hedge)):
            with refusal_stage('positions_request'):
                snapshot = await venue.positions()
            if not isinstance(snapshot, list):
                raise Reject('invalid instrument positions')
            rows = [r for r in snapshot if r['symbol'] == venue.market.symbol]
            if len(rows) > 1:
                raise Reject('ambiguous instrument position')
            positions[label] = str(number(rows[0]['quantity'])) if rows else '0'
        if self._parent.pop('position_read_failures', None):
            self._parent.pop('recheck_at', None)
        return positions

    async def _entry_positions_match(self, state, child):
        # A manual hedge must not be duplicated after an observation outage.
        # Account balances can veto a write, but never create synthetic trade evidence.
        policy = state['intent']['stepwise']
        baseline = state.get('position_baseline')
        verify_entry = baseline and (points_mode(policy) or 'entry_target_bps' in policy)
        if ('min_spread_bps' in state or not independent(policy)
                or not (verify_entry or child.get('recheck_positions'))):
            return True
        if baseline:
            positions = await self._instrument_positions()
            child['observed_positions'] = positions
            direction = 1 if child['intent']['side'] == 'buy' else -1
            tolerance = min(self.primary.market.size_step, self.hedge.market.size_step)
            for label, sign in (('primary', direction), ('hedge', -direction)):
                filled = number(state[label + '_filled'])
                change = exact_sum((positions[label], number(baseline[label]).copy_negate()))
                difference = exact_sum((change, filled.copy_negate() if sign == 1 else filled))
                if difference.copy_abs() >= tolerance:
                    break
            else:
                child.pop('position_rechecks', None)
                state.pop('recheck_at', None)
                return True
            attempts = child.get('position_rechecks', 0)
            if attempts < POSITION_MISMATCH_RECHECKS:
                child['position_rechecks'] = attempts + 1
                state['recheck_at'] = _read_recheck_at(attempts + 1)
                self._save(child, 'hedge_positions_rechecking')
                return False
        child.update(status='ATTENTION', reason='Position changes do not confirm strategy inventory; no new order')
        self._save(child, 'hedge_positions_require_reconciliation')
        return False

    async def _owned_baseline(self, state):
        """Only between resting orders: inventory must equal our confirmed fills."""
        if independent(state['intent']['stepwise']):
            # Operation execution is established ONLY by reserved order + trades.
            # Preexisting positions and unrelated orders are operator-owned risk,
            # never proof of a fill and never an account-wide flatness barrier.
            return
        direction = 1 if state['intent']['side'] == 'buy' else -1
        for label, venue in (('primary', self.primary), ('hedge', self.hedge)):
            positions = await venue.positions()
            orders = await venue.open_orders()
            expected = number(state[label + '_filled']) * direction * (1 if label == 'primary' else -1)
            actual = Decimal(0)
            for position in positions:
                quantity = number(position['quantity'])
                if quantity and position.get('symbol') != venue.market.symbol:
                    raise Reject('foreign account inventory')
                actual += quantity
            if actual != expected or orders:
                raise Reject('owned cumulative baseline mismatch')

    def _order(self, child, label):
        """Hook used by the legacy write-ahead submit, scoped to this v2 child."""
        parent = self._parent
        intent = child['intent']
        primary = label == 'primary'
        role = label if primary else hedge_attempt_role(len(child.get('hedge_attempts', ())))
        side = intent['side'] if primary else ('sell' if intent['side'] == 'buy' else 'buy')
        return Order(
            client_id(parent['scope'], parent['intent']['id'], child['step'], role),
            side, number(intent['quantity'], True) if primary else self._hedge_due(child),
            number(intent[label + '_price'], True),
            number(intent[label + '_reference'], True),
            'LIMIT' if primary else 'MARKET',
        )

    def _save(self, state, event=None):
        """Persist children and parent together, not as independent legacy tasks."""
        if (event == 'write_ahead_primary' and not self._parent['children'][-1].get('market_close')
                and _maker_window_expired(self._parent)):
            # Nothing has been reserved or sent. This is the last check after
            # pricing, fee reads and authority checks, immediately before WAL.
            raise UnsentMakerQuoteMoved('deadline reached before maker write-ahead')
        if (state['mode'] == CHILD_MODE and state['phase'] == 'PRIMARY_PENDING'
                and state['status'] == 'UNKNOWN' and ('entry_deadline' in self._parent or 'exit_deadline' in self._parent)):
            # Keep polling the original ID. A missing lookup is neither a
            # verified cancellation nor proof that this maker never existed.
            state['status'] = 'RUNNING'
            state['orders']['primary']['last_status'] = 'UNKNOWN'
        if event:
            sequence = state['journal'][-1]['sequence'] + 1 if state['journal'] else 1
            state['journal'].append(dict(sequence=sequence, event=event, at=time.time()))
            state['journal'] = state['journal'][-256:]
        if state.get('mode') != MODE:
            self._project_child(state)
            return self._save(self._parent, event)
        self.db.execute(
            'INSERT INTO tasks VALUES (?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data',
            (state['intent']['id'], json.dumps(state, sort_keys=True, separators=(',', ':'))),
        )
        self.db.commit()

    def _project_child(self, child):
        """Refresh aggregate exposure and fees after every confirmed child change."""
        parent = self._parent
        if parent is None:
            raise Reject('child without owner')
        parent['status'], parent['phase'] = child['status'], child['phase']
        # Reasons originate in fixed local Worker messages, never arbitrary SDK text.
        if 'reason' in child:
            parent['reason'] = child['reason']
        else:
            parent.pop('reason', None)
        for label in ('primary', 'hedge'):
            rows = [fill for step in parent['children'] for fill in step['fills'][
                ('hedge' if label=='primary' else 'primary') if step.get('maker')==1 else label]]
            if len({row['id'] for row in rows}) != len(rows):
                raise Reject('trade identity reused across children')
            parent['fills'][label] = rows
            parent[label + '_filled'] = str(exact_sum(
                number(row['quantity'], True) for row in rows
            ))
        residual = exact_sum((number(parent['primary_filled']),
                              number(parent['hedge_filled']).copy_negate()))
        parent['residual_base'] = str(residual if parent['intent']['side'] == 'buy'
                                      else residual.copy_negate())
        if independent(parent['intent'].get('stepwise')):
            parent.update(fees_by_currency={},fees_usdc=None)
            return
        fees = {}
        for rows in parent['fills'].values():
            for fill in rows:
                currency = fill['fee_currency']
                fees[currency] = fees.get(currency, Decimal(0)) + number(fill['fee'])
        parent['fees_by_currency'] = {currency: str(value) for currency, value in fees.items()}
        parent['fees_usdc'] = str(fees.get('USDC', Decimal(0)))
