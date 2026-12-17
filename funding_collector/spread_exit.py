"""Stepwise reduce-only exit. Physical legs stay fixed; maker/taker roles do not."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from decimal import Decimal
from pathlib import Path
import sqlite3
import json
import time

from .domain import Reject, number, exact_sum
from .stepwise import INDEPENDENT, MAKER_CLOSED, near_taker_price, rounded, remaining_step
from .stepwise_worker import StepwiseWorker, client_id

EXIT_HEDGE_ALLOWANCE = Decimal('0.0002')
IOC_CANCELLED = MAKER_CLOSED | {'canceled-too-much-slippage'}


def zero_fill_ioc_cancellation(status, filled_base, total):
    return status in IOC_CANCELLED and filled_base is not None and number(filled_base)==0 and total==0


def zero_exit_ioc(grant, request, status, filled_base, total):
    return (grant.get('exit_ioc_retry')
            and request['kind']=='MARKET' and request['reduce_only']=='True'
            and zero_fill_ioc_cancellation(status,filled_base,total))


def spread_bps(sale, purchase):
    return (sale - purchase) * 10000 / purchase


def exit_edge(sale, purchase, entry_basis):
    if entry_basis is None:
        return spread_bps(sale, purchase)
    return (number(entry_basis['difference']) + sale - purchase) * 10000 / number(entry_basis['buy'], True)


def exit_minimum(state, now):
    minimum = number(state['min_spread_bps'])
    if not state.get('staged_exit'):
        return minimum
    elapsed = now - state['exit_started_at']
    if minimum == -5:
        return number('-10') if elapsed >= 5 * 60 else minimum
    if elapsed >= 15 * 60:
        return number('-10')
    if elapsed >= 5 * 60:
        return number('-5')
    return minimum


def candidate(samples, maker, first_side, quantity, now, *, near_taker=False, minimum=0, entry_basis=None):
    market, book, _ = samples[maker]
    hedge, other, _ = samples[1-maker]
    buy = (first_side == 'buy') == (maker == 0)
    if not 0 <= now - book.observed_at <= 3:
        return None
    bid, ask = (book.sides[key][0][0] for key in ('bids', 'asks'))
    try:
        depth = other.walk('sell' if buy else 'buy', quantity, now, 3)
        if bid >= ask:
            return None
        if near_taker:
            # Exit spread uses the purchase price as denominator on both routes.
            if entry_basis is None:
                factor = 1 + number(minimum) / 10000
                bound = depth['vwap'] / factor if buy else depth['vwap'] * factor
            else:
                required = number(entry_basis['buy'],True)*number(minimum)/10000 - number(entry_basis['difference'])
                bound = depth['vwap'] - required if buy else depth['vwap'] + required
            price = near_taker_price(market, 'buy' if buy else 'sell', bid, ask, bound)
        elif buy:
            improved = rounded(bid + market.price_step, market, 'sell')
            price = improved if improved < ask else bid
        else:
            improved = rounded(ask - market.price_step, market, 'buy')
            price = improved if improved > bid else ask
        market.validate(quantity, price)
        hedge.validate(quantity, depth['worst_price'])
        h = depth['vwap']
        return dict(maker=maker, side='buy' if buy else 'sell', primary_price=price,
                    primary_reference=price, hedge_price=depth['worst_price'], hedge_reference=h,
                    hedge_vwap=h, spread=exit_edge(h, price, entry_basis) if buy else exit_edge(price, h, entry_basis))
    except Reject:
        return None


def exit_config(config, root, opening, minimum, *, round_trip=False, staged_exit=False, exit_ioc_retry=True):
    from .signer_session import read_stepwise_reservations
    if opening is None or opening['status'] != 'COMPLETED_CONFIRMED' or opening['intent'] != config.intent:
        raise Reject('exit requires a completed opening')
    total = number(config.intent['quantity'], True)
    if not isinstance(minimum, str) or not -10000 < number(minimum) < 10000:
        raise Reject('invalid exit spread')
    if type(staged_exit) is not bool or (staged_exit and (round_trip is not True or number(minimum) not in (0,-5))):
        raise Reject('invalid staged round-trip exit threshold')
    for spec in config.specs:
        settled = read_stepwise_reservations(spec, settled=True)
        if exact_sum(q for _, q in settled) != total:
            raise Reject('opening trade proofs disagree with target')
    policy = dict(mode=INDEPENDENT, total_target=str(total),
                  per_order_step=config.intent['stepwise']['per_order_step'], maker_timeout_seconds=60)
    side = 'sell' if config.intent['side'] == 'buy' else 'buy'
    extra = {}
    if exit_ioc_retry:
        extra['exit_ioc_retry'] = True
    if staged_exit:
        extra['staged_exit'] = True
    if round_trip:
        from .live_web_service import strategy_analytics
        prices = strategy_analytics(opening)
        buy,sell = ('primary','hedge') if config.intent['side']=='buy' else ('hedge','primary')
        if any(number(prices[leg]['quantity'])!=total for leg in (buy,sell)):
            raise Reject('entry basis requires full confirmed fills')
        basis = number(prices[buy]['average_price'],True)
        extra['entry_basis'] = dict(buy=str(basis),difference=str(number(prices[sell]['average_price'],True)-basis))
    intent = dict(config.intent, side=side, stepwise=policy)
    legs = [replace(s, stepwise=None, allow_close=True, journal=str(root/f'exit-signer-{i}'))
            for i, s in enumerate(config.specs)]
    scope = [dict(row, allow_close=True) for row in config.specs[0].stepwise['scope']]
    specs = tuple(replace(s, stepwise=dict(intent_id=intent['id'], scope=scope, policy=policy,
                  side=side, role=('primary','hedge')[i], exit_spread=minimum, counter=asdict(legs[1-i]), **extra))
                  for i,s in enumerate(legs))
    return replace(config, intent=intent, specs=specs)


def verify_exit_order(spec, ledger, order):
    """Reconstruct role choices from the two signers' confirmed orders, never account deltas."""
    from .signer_session import paired_stepwise_spec, read_stepwise_reservations, require_stepwise_fill_proof
    grant = spec.stepwise
    # Signers have separate SQLite locks. Bind both to the same committed
    # route so concurrent RPCs cannot each claim to be the maker of one step.
    path = Path(spec.journal).parent/'exit-worker'/'orders.sqlite3'
    db = sqlite3.connect(path.as_uri()+'?mode=ro', uri=True)
    try:
        row = db.execute('SELECT data FROM tasks WHERE id=?',(grant['intent_id'],)).fetchone()
        state = json.loads(row[0])
        step = state['children'][-1]
        role = 'primary' if order.kind == 'LIMIT' else 'hedge'
        slot = step['maker'] if role == 'primary' else 1-step['maker']
        if (state['scope'] != grant['scope'] or slot != (0 if grant['role']=='primary' else 1)
                or state['min_spread_bps'] != grant['exit_spread']
                or state.get('staged_exit') != grant.get('staged_exit')
                or state.get('exit_ioc_retry') != grant.get('exit_ioc_retry')
                or state.get('entry_basis') != grant.get('entry_basis')
                or step['orders'][role] != dict(client_id=order.client_id,status='PENDING')):
            raise Reject('exit order not prepared on this leg')
    finally:
        db.close()
    peer = paired_stepwise_spec(spec)
    own = [(ident, json.loads(raw), status) for ident, raw, status in
           ledger.db.execute('SELECT id,request,status FROM orders ORDER BY rowid')]
    other = read_stepwise_reservations(peer, require_confirmed=False)
    amounts = {ident: require_stepwise_fill_proof(ledger.db, spec, ident, r, allow_closed=True)
               for ident,r,_ in own}
    amounts.update(read_stepwise_reservations(peer, settled=True))
    pending = {ident: (local, r['kind']) for local, rows in ((True,own),(False,other)) for ident,r,_ in rows}
    prices = {ident: number(r['price'],True) for rows in (own,other) for ident,r,_ in rows}
    def ident(index, role):
        return client_id(grant['scope'], grant['intent_id'], index, role)
    index = 0
    closed = 0
    due = None
    while pending:
        key = ident(index,'primary')
        maker_local, kind = pending.pop(key)
        if kind != 'LIMIT':
            raise Reject('invalid exit maker history')
        filled = amounts[key]
        if filled:
            key = ident(index,'hedge')
            retry_limit = None
            if key in pending and amounts[key] == 0:
                # Only a signer-proven cancellation can settle a zero MARKET order.
                if not grant.get('exit_ioc_retry') or pending.pop(key) != (not maker_local,'MARKET'):
                    raise Reject('invalid exit hedge retry history')
                retry_limit = prices[key]
                key = ident(index,'hedge-retry')
            if key not in pending:
                if pending or maker_local:
                    raise Reject('exit maker has no confirmed hedge')
                if retry_limit is not None and order.price != retry_limit:
                    raise Reject('exit hedge retry must preserve its original protection price')
                due = (key, filled)
                break
            if (pending.pop(key) != (not maker_local,'MARKET') or amounts[key] != filled
                    or (retry_limit is not None and prices[key] != retry_limit)):
                raise Reject('exit hedge differs from maker fill')
            closed = exact_sum((closed,filled))
        index += 1
    side = grant['side'] if grant['role']=='primary' else ('buy' if grant['side']=='sell' else 'sell')
    expected = due or (ident(index,'primary'), remaining_step(grant['policy'],closed))
    if (not order.reduce_only or order.side != side or order.kind != ('MARKET' if due else 'LIMIT')
            or (order.client_id, order.quantity) != expected):
        raise Reject('order differs from strategy-owned exit')
    return exact_sum(amounts[key] for key,_,_ in own), exit_minimum(state, time.time())


class ExitWorker(StepwiseWorker):
    def __init__(self, root, *venues, reader, near_taker=False):
        self.legs = venues
        self.reader = reader
        self.near_taker = near_taker
        super().__init__(root, *venues, snapshots=self._books, hedge_snapshot=lambda:self.reader(self.hedge.spec))

    def _books(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            return tuple(pool.map(self.reader, [v.spec for v in self.legs]))

    def _roles(self, maker):
        self.primary, self.hedge = self.legs[maker], self.legs[1-maker]

    def add(self,intent):
        super().add(intent)
        state=self.state(intent['id'])
        grant=self.legs[0].spec.stepwise
        minimum=grant['exit_spread']
        if 'min_spread_bps' in state and (state['min_spread_bps']!=minimum
                or state.get('staged_exit')!=grant.get('staged_exit')
                or state.get('exit_ioc_retry')!=grant.get('exit_ioc_retry')):
            raise Reject('exit spread differs from original authorization')
        state['min_spread_bps']=minimum
        if grant.get('staged_exit') and 'staged_exit' not in state:
            state.update(staged_exit=True,exit_started_at=state['journal'][0]['at'])
        if grant.get('exit_ioc_retry'):
            state['exit_ioc_retry']=True
        if 'entry_basis' in grant:
            state['entry_basis']=grant['entry_basis']
        self._save(state)

    async def tick(self, ident):
        state = self.state(ident)
        if state['children']:
            self._roles(state['children'][-1]['maker'])
        return await super().tick(ident)

    async def _start_next_step(self, state):
        qty = remaining_step(state['intent']['stepwise'], state['primary_filled'])
        try:
            samples = self._books()
        except (OSError, Reject):
            state.update(status='WAITING')
            self._save(state,'waiting_exit_books')
            return
        for venue, (market, _, _) in zip(self.legs,samples):
            if (market.symbol,market.market_id) != (venue.spec.symbol,venue.spec.asset_id):
                raise Reject('exit book scope changed')
        now = time.time()
        minimum = exit_minimum(state, now)
        options = [candidate(samples, i, state['intent']['side'], qty, now,
                             near_taker=self.near_taker, minimum=minimum,
                             entry_basis=self.legs[0].spec.stepwise.get('entry_basis')) for i in range(2)]
        best = max((q for q in options if q and q['spread'] >= minimum),
                   key=lambda q:q['spread'], default=None)
        if best is None:
            if state['status'] != 'WAITING':
                state.update(status='WAITING')
                self._save(state,'waiting_exit_spread')
            return
        maker = best['maker']
        self._roles(maker)
        await self._check_inventory(self.hedge, 'sell' if best['side']=='buy' else 'buy', qty)
        child = self._new_child(state,len(state['children']),qty,best)
        child.update(maker=maker, maker_timeout_seconds=60, entry_hedge_vwap=str(best['hedge_vwap']))
        if state.get('staged_exit'):
            child['exit_min_spread_bps'] = str(minimum)
        if state.get('exit_ioc_retry'):
            child['exit_ioc_retry'] = True
        child['intent']['side'] = best['side']
        state['children'].append(child)
        state.update(status='RUNNING',phase='PRIMARY_READY')
        self._save(state,'exit_roles_selected')
        await self._submit(child,'primary')

    async def _submit(self, child, label):
        if label == 'primary':
            order = self._order(child,label)
            await self._check_inventory(self.primary,order.side,order.quantity)
        await super()._submit(child,label)

    @staticmethod
    async def _check_inventory(venue, side, quantity):
        positions = await venue.positions()
        inventory = exact_sum(number(row['quantity']) for row in positions if row['symbol']==venue.spec.symbol)
        if (inventory if side=='sell' else -inventory) < quantity:
            raise Reject('insufficient position to reduce')

    def _order(self, child, label):
        order=super()._order(child,label)
        if label=='hedge' and 'first_hedge_attempt' in child:
            order=replace(order,client_id=client_id(child['scope'],child['intent']['id'],child['step'],'hedge-retry'))
        return replace(order, reduce_only=True)

    def _hedge_price(self, child, market, quantity, side, executable):
        if not child.get('exit_ioc_retry'):
            return super()._hedge_price(child,market,quantity,side,executable)
        buy=side=='buy'
        if 'first_hedge_attempt' in child:
            limit=number(child['intent']['hedge_price'],True)
        else:
            limit=executable*(1+EXIT_HEDGE_ALLOWANCE if buy else 1-EXIT_HEDGE_ALLOWANCE)
        return market.protected_ioc_price(quantity,side,executable,limit)

    async def _observe_hedge(self, state):
        await super()._observe_hedge(state)
        child=state['children'][-1]
        hedge=child['orders']['hedge']
        if (state['status']!='ATTENTION' or not child.get('exit_ioc_retry')
                or not hedge.get('canceled_zero_verified') or 'first_hedge_attempt' in child):
            return
        order=self._order(child,'hedge')
        await self._check_inventory(self.hedge,order.side,order.quantity)
        sample=self.hedge_snapshot()
        sample[1].walk(order.side,order.quantity,time.time(),3)
        child['first_hedge_attempt']=child['orders'].pop('hedge')
        if self._refresh_hedge(state,child,lambda:sample):
            child.pop('reason',None)
            self._save(child,'exit_hedge_retry_ready')
            await self._submit(child,'hedge')

    def _maker_edge_remains(self, child, policy, read_book):
        if number(child['primary_filled']) > 0:
            return False  # cancel remainder and hedge the confirmed partial immediately
        try:
            minimum = exit_minimum(self._parent, time.time())
            if self._parent.get('staged_exit') and child.get('exit_min_spread_bps') != str(minimum):
                return False  # reconcile the resting order before repricing at the new threshold
            market, book, _ = read_book()
            if (market.symbol, market.market_id) != (self.hedge.spec.symbol,self.hedge.spec.asset_id):
                return False
            buy = child['intent']['side']=='buy'
            h = book.walk('sell' if buy else 'buy',number(child['intent']['quantity']),time.time(),3)['vwap']
            p = number(child['intent']['primary_price'])
            grant=self.hedge.spec.stepwise
            sale,purchase = (h,p) if buy else (p,h)
            return exit_edge(sale,purchase,grant.get('entry_basis')) >= minimum
        except Exception:
            return False
