"""Durable, sequential maker → taker entry (explicit v2 mode).

Read ``tick`` for the state machine, then its four phase handlers below.
Each child is one LIMIT plus one protected IOC, not the entire target.
Legacy Worker supplies immutable fill reconciliation and write-ahead submission;
its storage/order hooks below bind those operations to the current v2 parent.

V1 journals never migrate. No reprice/cancel/retry/flatten policy is implicit.
Partial maker fills remain exposed until the whole child is confirmed.
"""
import hashlib
import json
import time
from decimal import Decimal

from .domain import Reject, number, exact_sum
from .live import Order
from .live_worker import Worker
from .stepwise import MODE, price_step, quantities, validate_policy, independent, executable_depth

TERMINAL_STATUSES = {'COMPLETED_CONFIRMED', 'ATTENTION', 'UNKNOWN'}
CHILD_MODE = 'STEP_CHILD_V2'


def client_id(scope, intent_id, step, role):
    """Same account, strategy, step and role always produce the same client ID."""
    payload = json.dumps(
        [MODE, scope, intent_id, step, role],
        sort_keys=True,
        separators=(',', ':'),
    )
    return '0x' + hashlib.sha256(payload.encode()).hexdigest()[:32]


class StepwiseWorker(Worker):
    def __init__(self, *args, snapshots, hedge_snapshot=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.snapshots = snapshots
        self.hedge_snapshot = hedge_snapshot or (lambda: self.snapshots()[1])
        self._parent = None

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
            handler = handlers.get(state['phase'])
            if handler is None:
                raise Reject('invalid v2 phase')
            await handler(state)
        except Exception as error:
            from .execution_failure import exception_failure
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

    async def _verify_account_fees(self):
        from .entry_cost_policy import read_fees, require_fee_bound
        for venue in (self.primary,self.hedge):
            spec=getattr(venue,'spec',None)
            if spec and spec.stepwise and spec.stepwise.get('server_auto'):
                require_fee_bound(spec,await read_fees(venue,spec))

    async def _submit(self, child, label):
        # Both account bounds must still hold before the next write-ahead order.
        await self._verify_account_fees()
        return await super()._submit(child,label)

    async def _start_next_step(self, state):
        await self._owned_baseline(state)
        samples = self.snapshots()
        plan = quantities(state['intent']['stepwise'], [sample[0] for sample in samples])
        for sample, venue in zip(samples, (self.primary, self.hedge)):
            if (sample[0].symbol, sample[0].market_id) != (venue.market.symbol, venue.market.market_id):
                raise Reject('fresh scope mismatch')

        index = len(state['children'])
        quote = price_step(
            state['intent']['stepwise'], state['intent']['side'], plan[index],
            *samples, deployment=self.primary.identity.deployment,
        )
        if quote is None:
            if state['status'] != 'WAITING':
                state.update(
                    status='WAITING',
                    waiting_reason='No admissible fresh pair-cost edge/depth; no order',
                )
                self._save(state, 'waiting_pair_cost')
            return

        child = self._new_child(state, index, plan[index], quote)
        self._check_primary_budget(state, child, samples)
        state['children'].append(child)
        state.pop('waiting_reason', None)
        state.update(phase='PRIMARY_READY', status='RUNNING')
        # Persist the exact child plan before any attempt to send it.
        self._save(state, 'child_priced')
        self.checkpoint('CHILD_PRICED')
        await self._submit(child, 'primary')

    async def _resume_priced_step(self, state):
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
            reserved = [dict(quantity=c['intent']['quantity'], price=c['intent'][label + '_price'])
                        for c in state['children'] if label in c['orders']]
            check_remaining_budget(venue.authority, quantity, price, reserved, depth_price=depth['worst_price'])

    async def _observe_primary(self, state):
        child = state['children'][-1]
        complete = await self._observe(child, 'primary')
        if complete and state['status'] not in ('ATTENTION', 'UNKNOWN'):
            await self._owned_baseline(state)
            if independent(state['intent']['stepwise']) or state['intent']['stepwise'].get('pricing_rule') in ('DIRECTIONAL_V1', 'OWN_VENUE_OFFSET_V1'):
                self._refresh_hedge(state, child)
            await self._submit(child, 'hedge')

    def _refresh_hedge(self, state, child):
        """Use current executable depth after fill; never wait for entry edge again.

        Only an unsent IOC can be repriced. Its exact price is saved before the
        existing write-ahead submission and remains inside the original grant.
        """
        from .stepwise import check_remaining_budget
        if 'hedge' in child['orders']:
            raise Reject('cannot reprice an attempted hedge')
        sample = self.hedge_snapshot()
        market, book, _ = sample
        if (market.symbol, market.market_id) != (self.hedge.market.symbol, self.hedge.market.market_id):
            raise Reject('fresh hedge scope mismatch')
        quantity = number(child['primary_filled'], True)
        side = 'sell' if state['intent']['side'] == 'buy' else 'buy'
        depth = executable_depth(state['intent']['stepwise'], book, side, quantity)
        price = depth['worst_price']
        market.validate(quantity, price)
        reserved = [dict(quantity=c['intent']['quantity'], price=c['intent']['hedge_price'])
                    for c in state['children'] if 'hedge' in c['orders']]
        check_remaining_budget(self.hedge.authority, quantity, price, reserved, depth_price=price)
        reference = (book.sides['bids'][0][0] + book.sides['asks'][0][0]) / 2
        child['intent'].update(hedge_price=str(price), hedge_reference=str(reference))
        self._save(state, 'hedge_refreshed_after_fill')

    async def _observe_hedge(self, state):
        child = state['children'][-1]
        complete = await self._observe(child, 'hedge')
        if independent(state['intent']['stepwise']) and not complete and number(child['hedge_filled'])>0:
            child.update(status='ATTENTION',reason='partial IOC; no additional hedge or resubmit')
            self._save(child,'failure_requires_attention')
        if not complete or state['status'] in ('ATTENTION', 'UNKNOWN'):
            return
        await self._owned_baseline(state)
        child.update(status='COMPLETED_CONFIRMED', phase='COMPLETE')
        done = number(state['primary_filled']) == number(state['intent']['quantity'])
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
        side = intent['side'] if primary else ('sell' if intent['side'] == 'buy' else 'buy')
        return Order(
            client_id(parent['scope'], parent['intent']['id'], child['step'], label),
            side, number(intent['quantity'] if primary else child['primary_filled'], True),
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
            rows = [fill for step in parent['children'] for fill in step['fills'][label]]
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
        fees = {}
        for rows in parent['fills'].values():
            for fill in rows:
                currency = fill['fee_currency']
                fees[currency] = fees.get(currency, Decimal(0)) + number(fill['fee'])
        parent['fees_by_currency'] = {currency: str(value) for currency, value in fees.items()}
        parent['fees_usdc'] = str(fees.get('USDC', Decimal(0)))
