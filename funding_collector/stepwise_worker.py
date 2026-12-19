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
from .execution_log import emit_entry_check
from .live import Order
from .live_worker import Worker, submission_response_lost
from .stepwise import UnsentMakerQuoteMoved, entry_mid_spread_bps, entry_minimum
from .stepwise import MODE, price_step, quantities, validate_policy, independent, executable_depth, timed_maker, remaining_step, MAKER_OPEN, HEDGE_BOUND

TERMINAL_STATUSES = {'COMPLETED_CONFIRMED', 'ATTENTION', 'UNKNOWN'}
CHILD_MODE = 'STEP_CHILD_V2'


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
        if intent['stepwise'].get('staged_entry'):
            state['entry_started_at'] = time.time()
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

        handlers = {
            'BASELINE': self._start_next_step,
            'PRIMARY_READY': self._resume_priced_step,
            'PRIMARY_PENDING': self._observe_primary,
            'HEDGE_PENDING': self._observe_hedge,
        }
        try:
            if state['children'] and 'min_spread_bps' not in state:
                self._restore_attempts(state['children'][-1])
            handler = handlers.get(state['phase'])
            if handler is None:
                raise Reject('invalid v2 phase')
            await handler(state)
        except Exception as error:
            from .execution_failure import exception_failure
            if state['phase'] in ('PRIMARY_PENDING', 'HEDGE_PENDING') and 'min_spread_bps' not in state:
                # Observation may fail validation or projection after constructing
                # candidate fills. Record the failure against the last committed evidence.
                state = self.state(ident)
                self._parent = state
            failure=exception_failure(error) or dict(stage='worker_runtime',code='unclassified')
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
            if label!='primary':raise
            state=self._parent
            state['children'].pop()
            state.update(status='WAITING',phase='BASELINE',waiting_reason='Maker price moved before submission')
            self._save(state,'maker_requote_before_send')

    async def _start_next_step(self, state):
        await self._owned_baseline(state)
        policy = state['intent']['stepwise']
        from .public import PublicReadUnavailable
        try:
            samples = self.snapshots()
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
        if timed_maker(policy):
            spread = entry_mid_spread_bps(state['intent']['side'], samples[0][1], samples[1][1], now=now)
            minimum = entry_minimum(policy, state.get('entry_started_at'), now)
            if spread is None:
                reason = 'stale_books'
            elif spread < minimum:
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
                    waiting_reason='No admissible fresh pair-cost edge/depth; no order',
                )
                self._save(state, 'waiting_pair_cost')
            return

        child = self._new_child(state, index, quantity, quote)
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

    def _log_entry_check(self, state, reason, spread, now, fresh_until=None):
        minimum = entry_minimum(state['intent']['stepwise'], state.get('entry_started_at'), now)
        self.entry_check = dict(spread_bps=None if spread is None else str(spread),
                                minimum_bps=str(minimum), fresh_until=fresh_until)
        key = (reason, minimum)
        previous, logged_at = self._last_entry_check
        tick = time.monotonic()
        if key != previous or tick - logged_at >= 30:
            emit_entry_check(state['intent']['id'], len(state['children']), reason, spread, minimum)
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

    async def _observe_primary(self, state):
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
        complete = await self._observe(child, 'primary')
        if state['status'] in TERMINAL_STATUSES:
            return
        order = child['orders']['primary']
        if (not complete and 'hedge_attempts' in child and number(child['primary_filled']) > 0
                and order.get('last_status') in MAKER_OPEN):
            if 'cancel_sent_at' not in order:
                order['cancel_sent_at'] = time.time()
                self._save(child, 'maker_partial_cancel_requested')
                try:
                    await self.primary.cancel_maker(order['client_id'])
                except Exception as error:
                    if not submission_response_lost(error):
                        raise
                    # The cancel may have succeeded. Observe this maker again.
            elif time.time() >= order['cancel_sent_at'] + 60:
                raise Reject('maker cancellation unconfirmed; no replacement')
            return
        if not complete and child.get('maker_timeout_seconds'):
            if 'lookup_missing_since' in order:
                return
            if order.get('closed_verified'):
                child.update(status='CANCELED', phase='BASELINE')
                state.update(status='RUNNING', phase='BASELINE')
                self._save(state, 'maker_zero_confirmed_requote')
            elif ('cancel_sent_at' in order and time.time() >= order['cancel_sent_at'] + 60
                  and not order.get('maker_recovered_open')):
                raise Reject('maker cancellation unconfirmed; no replacement')
            elif order.get('last_status') in MAKER_OPEN:
                now = time.time()
                if 'accepted_at' not in order:
                    order['accepted_at'] = now
                    self._save(child, 'maker_resting')
                if 'cancel_sent_at' not in order:
                    expired=now >= order['accepted_at'] + 60
                    recheck=timed_maker(state['intent']['stepwise']) or 'maker' in child
                    recovered=order.get('maker_recovered_open')
                    policy = state['intent']['stepwise']
                    if expired or recovered or (recheck and not (
                            self._entry_signal_remains(state, read_pair)
                            and self._maker_edge_remains(child, policy, read_book))):
                        order['cancel_sent_at'] = time.time()
                        self._save(child,'maker_cancel_requested' if expired or recovered else 'maker_hedge_edge_lost')
                        await self.primary.cancel_maker(order['client_id'])
        if complete and state['status'] not in ('ATTENTION', 'UNKNOWN'):
            await self._owned_baseline(state)
            if not self._refresh_hedge(state, child, read_book):
                return
            await self._submit(child, 'hedge')

    def _entry_signal_remains(self, state, read_pair):
        if read_pair is None:
            return True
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
        spread = entry_mid_spread_bps(intent['side'], primary[1], hedge[1], now=now)
        minimum = entry_minimum(intent['stepwise'], state.get('entry_started_at'), now)
        meets = spread is not None and spread >= minimum
        reason = 'stale_books' if spread is None else 'maker_resting' if meets else 'below_threshold'
        self._log_entry_check(state, reason, spread, now,
                              min(primary[1].observed_at, hedge[1].observed_at) + 3)
        return meets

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
            if previous and not 0 <= time.time() - book.observed_at <= 3:
                raise Reject('stale hedge book')
            depth = executable_depth(state['intent']['stepwise'], book, side, quantity)
        except (OSError, Reject):
            if previous is None:
                raise
            child.update(status='ATTENTION', reason='fresh hedge depth unavailable for confirmed residual')
            self._save(child, 'hedge_residual_book_stale')
            return False
        if (market.symbol, market.market_id) != (self.hedge.market.symbol, self.hedge.market.market_id):
            raise Reject('fresh hedge scope mismatch')
        price = depth['worst_price']
        if ((child['orders']['primary'].get('closed_verified') or previous)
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
        if 'hedge_attempts' not in child:  # exit orders retain their separate retry contract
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
            from .fill_fees import totals
            fees=totals(f for rows in state['fills'].values() for f in rows)
            state['fees_by_currency']=fees or {}
            state['fees_usdc']=None if fees is None else fees.get('USDC','0')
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
