"""Stepwise reduce-only exit. Physical legs stay fixed; maker/taker roles do not."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from decimal import Decimal
from pathlib import Path
import sqlite3
import json
import time

from .domain import Reject, number, exact_sum, quantity_parts
from .stepwise import INDEPENDENT, MAKER_CLOSED, near_taker_price, rounded, remaining_step, timed_maker
from .stepwise import POINTS, points_mode, points_quote, reconciled_exit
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


def exit_target_prices_met(sale, purchase, target):
    """Signed S in bps: the purchase closes the short; the sale closes the long."""
    sale = number(sale, True)
    return (number(purchase, True) - sale) * 10000 <= number(target) * sale


def exit_target_met(samples, first_side, target, now):
    """The graph uses physical-leg midpoints, independently of maker selection."""
    if first_side not in ('buy', 'sell'):
        return False
    books = [sample[1] for sample in samples]
    if not all(0 <= now - book.observed_at <= 3 for book in books):
        return False
    mids = [(book.sides['asks'][0][0] + book.sides['bids'][0][0]) / 2 for book in books]
    long, short = mids if first_side == 'sell' else reversed(mids)
    return exit_target_prices_met(long, short, target)


def _target_candidate(samples, maker, first_side, qty, now, target, near_taker):
    quote = candidate(samples, maker, first_side, qty, now)
    if quote is None:
        return None
    buy = quote['side'] == 'buy'
    hedge = quote['hedge_vwap']
    market, book, _ = samples[maker]
    bid, ask = (book.sides[key][0][0] for key in ('bids', 'asks'))
    price = quote['primary_price']
    sale, purchase = (hedge, price) if buy else (price, hedge)
    if near_taker:
        factor = 1 + number(target) / 10000
        bound = hedge * factor if buy else hedge / factor
        price = near_taker_price(market, quote['side'], bid, ask, bound)
    elif not exit_target_prices_met(sale, purchase, target):
        # The improved passive tick can miss the target even when joining the
        # touch works (in particular, equal books and a zero target).
        price = bid if buy else ask
    sale, purchase = (hedge, price) if buy else (price, hedge)
    if not exit_target_prices_met(sale, purchase, target):
        return None
    try:
        market.validate(qty, price)
    except Reject:
        return None
    quote.update(primary_price=price, primary_reference=price, spread=spread_bps(sale, purchase))
    return quote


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


def exit_config(config, root, opening, minimum, *, round_trip=False, staged_exit=False, exit_ioc_retry=True,
                exit_target_bps=None, exit_deadline=None, native_market=False):
    from contextlib import closing
    from .signer_session import read_stepwise_reservations
    if opening is None or opening['status'] != 'COMPLETED_CONFIRMED' or opening['intent'] != config.intent:
        raise Reject('exit requires a completed opening')
    # Keep the original decimal strings for a full exit: its persisted intent
    # and immutable signer grant must compare identically on resume.
    quantity = config.intent['quantity']
    step = config.intent['stepwise']['per_order_step']
    total = number(quantity, True)
    policy_target = str(total)
    if 'accepted_quantity' in opening:
        quantity_parts((opening['accepted_quantity'],))
        accepted = number(opening['accepted_quantity'], True)
        if (not timed_maker(config.intent['stepwise']) or accepted >= total
                or number(opening.get('primary_filled')) != accepted
                or number(opening.get('hedge_filled')) != accepted
                or number(opening.get('residual_base')) != 0):
            raise Reject('accepted quantity differs from balanced partial opening')
        total = accepted
        # Fills may use scientific notation or carry insignificant fractional
        # zeros; the closing policy takes bounded plain decimal quantities.
        quantity = format(accepted, 'f')
        if '.' in quantity:
            quantity = quantity.rstrip('0').rstrip('.')
        policy_target = quantity
        if accepted < number(step, True):
            step = quantity
    native_slots = [i for i, spec in enumerate(config.specs) if spec.identity.deployment == 'evedex-arbitrum-one']
    if bool(native_slots) != native_market or len(native_slots) > 1:
        raise Reject('exit_adapter_unsupported')
    points = points_mode(config.intent['stepwise']) and not native_market
    if points or native_market:
        if minimum is not None or round_trip or staged_exit or exit_target_bps is not None or exit_deadline is not None:
            raise Reject('points exit does not accept spread terms' if points else 'market exit does not accept spread terms')
    elif not isinstance(minimum, str) or not -10000 < number(minimum) < 10000:
        raise Reject('invalid exit spread')
    if type(staged_exit) is not bool or (staged_exit and (round_trip is not True or number(minimum) not in (0,-5))):
        raise Reject('invalid staged round-trip exit threshold')
    if exit_target_bps is not None or exit_deadline is not None:
        if (exit_target_bps != minimum or round_trip or staged_exit or type(exit_deadline) not in (float, int)
                or number(exit_deadline) <= 0):
            raise Reject('invalid target exit')
    for spec in config.specs:
        settled = read_stepwise_reservations(spec, settled=True)
        if exact_sum(q for _, q in settled) != total:
            raise Reject('opening trade proofs disagree with target')
    policy = dict(mode=INDEPENDENT, total_target=policy_target,
                  per_order_step=step, maker_timeout_seconds=60)
    if points:
        policy['pricing_rule'] = POINTS
    side = 'sell' if config.intent['side'] == 'buy' else 'buy'
    extra = {}
    if native_market:
        extra.update(market_close_slot=native_slots[0], close_leverage=config.intent['stepwise'].get('leverage', 1))
    if exit_target_bps is not None:
        extra.update(exit_target_bps=exit_target_bps, exit_deadline=exit_deadline)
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
    intent = dict(config.intent, side=side, quantity=quantity, stepwise=policy)
    previous = opening.get('exit')
    if previous is not None:
        if previous['intent'] != intent or any(previous.get(k) != extra.get(k) for k in ('exit_target_bps','exit_deadline','market_close_slot')):
            raise Reject('exit target differs from original authorization')
        if 'min_spread_bps' in previous and (previous['min_spread_bps'] != minimum or any(
                previous.get(k) != extra.get(k) for k in ('entry_basis','staged_exit','exit_ioc_retry'))):
            raise Reject('exit grant differs from original authorization')
    legs = [replace(s, stepwise=None, allow_close=True, journal=str(root/f'exit-signer-{i}'))
            for i, s in enumerate(config.specs)]
    scope = [dict(row, allow_close=True) for row in config.specs[0].stepwise['scope']]
    specs = tuple(replace(s, stepwise=dict(intent_id=intent['id'], scope=scope, policy=policy,
                  side=side, role=('primary','hedge')[i], exit_spread=minimum, counter=asdict(legs[1-i]), **extra))
                  for i,s in enumerate(legs))
    # A legacy signer may already have bound its budget when the service died
    # before creating any exit worker task. Do not commit a different grant.
    orphan_task = previous is not None and previous.get('status') == 'NEW' and 'min_spread_bps' not in previous

    def pristine_setup(path, spec):
        """Only the empty initialization stages preceding the first budget bind."""
        if path.is_symlink() or path.parent.is_symlink():
            raise Reject('unsafe exit journal')
        with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True)) as db:
            db.execute('BEGIN')
            tables = {name for name, in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if 'budget' in tables and db.execute('SELECT 1 FROM budget LIMIT 1').fetchone():
                return False  # verify the immutable digest and account with the signer reader
            known = {'scope', 'orders', 'budget', 'client_map', 'sqlite_sequence', 'aster_ids', 'stepwise_fills'}
            if tables - known or db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type != 'table' AND "
                    "(type != 'index' OR sql IS NOT NULL) LIMIT 1").fetchone():
                raise Reject('unknown unbound exit journal')
            scope = db.execute('SELECT id,value,nonce FROM scope LIMIT 2').fetchall() if 'scope' in tables else []
            if scope:
                if scope != [(1, json.dumps(spec.identity.nonce_scope), -1)] or 'orders' not in tables:
                    raise Reject('unbound exit journal scope or nonce mismatch')
            elif tables not in (set(), {'scope'}, {'scope', 'orders'}):
                raise Reject('incomplete exit journal scope')
            if 'orders' in tables:
                db.execute('SELECT id,request,nonce,status FROM orders LIMIT 0')
            # Empty order rows alone are insufficient: fills, mappings or a
            # consumed sequence can also be evidence of an earlier operation.
            if any(db.execute(f'SELECT 1 FROM "{name}" LIMIT 1').fetchone() for name in tables - {'scope'}):
                raise Reject('unbound exit journal contains execution evidence')
            return True

    try:
        for spec in specs:
            path = Path(spec.journal)/'orders.sqlite3'
            if not orphan_task and (not path.exists() or pristine_setup(path, spec)):
                continue
            read_stepwise_reservations(spec)
    except sqlite3.Error:
        raise Reject('invalid exit signer journal') from None
    except Reject as error:
        if (str(error) != 'counter immutable grant mismatch' or points or native_market or exit_target_bps is not None
                or not exit_ioc_retry or (previous is not None and not orphan_task)):
            raise
        # Older signers predate exit_ioc_retry. Without worker metadata, try
        # that historical encoding only if it matches every extant budget.
        return exit_config(config, root, opening, minimum, round_trip=round_trip,
                           staged_exit=staged_exit, exit_ioc_retry=False)
    return replace(config, intent=intent, specs=specs)


def _target_exit_history(spec, ledger, own_slot):
    """Read each bound journal once; IDs may not be shared by the two physical legs."""
    from .signer_session import paired_stepwise_spec, read_stepwise_reservations, _settled_requests
    own = _settled_requests(ledger.db, spec, (
        (ident, json.loads(raw), status) for ident, raw, status in
        ledger.db.execute('SELECT id, request, status FROM orders ORDER BY rowid')))
    other = read_stepwise_reservations(paired_stepwise_spec(spec), settled_requests=True)
    history = {}
    for slot, rows in ((own_slot, own), (1-own_slot, other)):
        for ident, request, filled in rows:
            if ident in history or request['client_id'] != ident:
                raise Reject('duplicate or mismatched exit order identity')
            history[ident] = slot, request, filled
    return history, exact_sum(q for _, _, q in own)


def _target_exit_sequence(spec, ledger, order, state, now):
    """Replay settled steps in order, followed by exactly one prepared request."""
    from .stepwise_worker import hedge_attempt_role
    grant = spec.stepwise
    parent = state['intent']
    if (state['scope'] != grant['scope'] or parent['id'] != grant['intent_id']
            or parent['side'] != grant['side'] or parent['stepwise'] != grant['policy']
            or number(parent['quantity'], True) != number(grant['policy']['total_target'], True)
            or state['min_spread_bps'] != grant['exit_spread']
            or any(state.get(k) != grant.get(k) for k in ('exit_target_bps', 'exit_deadline', 'market_close_slot'))):
        raise Reject('exit state differs from immutable grant')
    own_slot = 0 if grant['role'] == 'primary' else 1
    history, settled = _target_exit_history(spec, ledger, own_slot)
    if order.client_id in history:
        raise Reject('exit order already reserved')
    # None marks the proposed order. Every earlier IOC, including a zero, must
    # have a numerical fill proof; an ACK or unknown cannot reach replay.
    history[order.client_id] = own_slot, vars(order), None
    sides = (grant['side'], 'buy' if grant['side']=='sell' else 'sell')

    def consume(index, role, slot, kind, quantity):
        ident = client_id(grant['scope'], grant['intent_id'], index, role)
        if ident not in history:
            raise Reject('missing preceding exit order')
        physical_leg, request, filled = history.pop(ident)
        if (physical_leg != slot or request['side'] != sides[slot] or request['kind'] != kind
                or str(request['reduce_only']) != 'True' or number(request['quantity'], True) != quantity):
            raise Reject('order differs from strategy-owned exit')
        return filled

    closed = number('0')
    for index, child in enumerate(state['children']):
        maker = child['maker']
        market = child.get('market_close', False)
        if (type(maker) is not int or maker not in (0,1) or type(market) is not bool
                or (points_mode(grant['policy']) and (maker != 0 or market))
                or ('market_close_slot' in grant and not market)
                or (market and maker != grant.get('market_close_slot', 0)) or child['step'] != index):
            raise Reject('invalid exit route')
        primary_qty = remaining_step(grant['policy'], closed)
        filled = consume(index, 'primary', maker, 'MARKET' if market else 'LIMIT', primary_qty)
        if filled is None:
            role = 'primary'
            break
        due = filled
        attempt = 0
        while due:
            coverage = consume(index, hedge_attempt_role(attempt), 1-maker, 'MARKET', due)
            if coverage is None:
                break
            due = exact_sum((due, coverage.copy_negate()))
            attempt += 1
        if due:
            role = 'hedge'
            break
        closed = exact_sum((closed, filled))
    else:
        raise Reject('no pending exit order')

    phase = role.upper()+'_PENDING'
    intent = child['intent']
    if (history or index != len(state['children']) - 1 or child['scope'] != grant['scope']
            or intent['id'] != grant['intent_id'] or intent['side'] != sides[maker]
            or number(intent['quantity'], True) != primary_qty
            or any(row['status'] != 'RUNNING' or row['phase'] != phase for row in (state,child))
            or order.price != number(intent[role+'_price'], True)
            or order.reference_price != number(intent[role+'_reference'], True)):
        raise Reject('exit order not prepared on this leg')
    pending = child['orders'][role]
    expected = dict(status='PENDING', client_id=order.client_id)
    if role == 'hedge':
        expected.update(quantity=str(order.quantity), price=str(order.price),
                        reference_price=str(order.reference_price), fills=[])
        if len(child['hedge_attempts']) != attempt+1 or child['hedge_attempts'][-1] != pending:
            raise Reject('exit hedge differs from prepared attempt')
    if pending != expected:
        raise Reject('exit order differs from prepared request')
    if role == 'primary' and 'exit_deadline' in grant and (number(now()) >= number(grant['exit_deadline'], True)) != market:
        if market:
            raise Reject('market close before deadline')
        raise Reject('exit spread no longer available')
    return settled, number(grant['exit_target_bps']) if 'exit_target_bps' in grant else None


def verify_exit_order(spec, ledger, order, *, now=None):
    """Reconstruct role choices from the two signers' confirmed orders, never account deltas."""
    from .signer_session import paired_stepwise_spec, read_stepwise_reservations, require_stepwise_fill_proof
    grant = spec.stepwise
    # Signers have separate SQLite locks. Bind both to the same committed
    # route so concurrent RPCs cannot each claim to be the maker of one step.
    path = Path(spec.journal).parent/'exit-worker'/'orders.sqlite3'
    db = sqlite3.connect(path.as_uri()+'?mode=ro', uri=True)
    try:
        row = db.execute('SELECT data FROM tasks WHERE id=?',(grant['intent_id'],)).fetchone()
        if not row:
            raise Reject('exit order has no committed worker state')
        state = json.loads(row[0])
        if reconciled_exit(grant):
            return _target_exit_sequence(spec, ledger, order, state, time.time if now is None else now)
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

    def _check_book_scope(self, samples):
        for venue, (market, _, _) in zip(self.legs, samples):
            if (market.symbol, market.market_id) != (venue.spec.symbol, venue.spec.asset_id):
                raise Reject('exit book scope changed')

    def add(self,intent):
        grant=self.legs[0].spec.stepwise
        fields = ('exit_target_bps', 'exit_deadline')
        target_policy = {key: grant[key] for key in fields if key in grant}
        if target_policy:
            if (len(target_policy) != len(fields) or not isinstance(grant['exit_target_bps'], str)
                    or number(grant['exit_target_bps']) <= -10000
                    or type(grant['exit_deadline']) not in (int, float)
                    or number(grant['exit_deadline']) <= 0):
                raise Reject('invalid exit target or deadline')
        if 'market_close_slot' in grant:
            target_policy['market_close_slot'] = grant['market_close_slot']
            fields += ('market_close_slot',)
        if any(self.legs[1].spec.stepwise.get(k) != grant.get(k) for k in fields):
            raise Reject('exit target differs between legs')
        super().add(intent)
        state=self.state(intent['id'])
        minimum=grant['exit_spread']
        if 'min_spread_bps' in state and (state['min_spread_bps']!=minimum
                or state.get('staged_exit')!=grant.get('staged_exit')
                or state.get('exit_ioc_retry')!=grant.get('exit_ioc_retry')
                or any(state.get(k) != grant.get(k) for k in fields)):
            raise Reject('exit spread differs from original authorization')
        state.update(target_policy)
        state['min_spread_bps']=minimum
        if grant.get('staged_exit') and 'staged_exit' not in state:
            state.update(staged_exit=True,exit_started_at=state['journal'][0]['at'])
        if grant.get('exit_ioc_retry'):
            state['exit_ioc_retry']=True
        if 'entry_basis' in grant:
            state['entry_basis']=grant['entry_basis']
        self._save(state)

    async def _tick_locked(self, ident):
        state = self.state(ident)
        if state['children']:
            self._roles(state['children'][-1]['maker'])
        return await super()._tick_locked(ident)

    def _forced_quote(self, state, samples, qty, now):
        from .stepwise import executable_depth
        if not all(0 <= now - book.observed_at <= 3 for _, book, _ in samples):
            return None
        side = state['intent']['side']
        slot = state.get('market_close_slot', 0)
        if slot == 1:
            side = 'sell' if side == 'buy' else 'buy'
        opposite = 'buy' if side == 'sell' else 'sell'
        policy = state['intent']['stepwise']
        market, book, _ = samples[slot]
        first = executable_depth(policy, book, side, qty)
        hedge = executable_depth(policy, samples[1-slot][1], opposite, qty)
        samples[1-slot][0].validate(qty, hedge['worst_price'])
        price = self._protected_price(market, qty, side, first['worst_price'])
        return dict(maker=slot, side=side, primary_price=price, primary_reference=first['vwap'],
                    hedge_price=hedge['worst_price'], hedge_reference=hedge['vwap'], hedge_vwap=hedge['vwap'])

    async def _start_next_step(self, state):
        qty = remaining_step(state['intent']['stepwise'], state['primary_filled'])
        try:
            samples = self._books()
        except (OSError, Reject):
            state.update(status='WAITING')
            self._save(state,'waiting_exit_books')
            return
        self._check_book_scope(samples)
        now = time.time()
        side = state['intent']['side']
        target = state.get('exit_target_bps')
        native_market = 'market_close_slot' in state
        forced = native_market or target is not None and now >= state['exit_deadline']
        points = points_mode(state['intent']['stepwise'])
        if points:
            best = points_quote(side, qty, *samples, now)
            if best:
                best.update(maker=0, side=side)
        elif forced:
            best = self._forced_quote(state, samples, qty, now)
        elif target is not None:
            options = (_target_candidate(samples, i, side, qty, now, target, self.near_taker) for i in range(2))
            best = (max((q for q in options if q), key=lambda q: q['spread'], default=None)
                    if exit_target_met(samples, side, target, now) else None)
        else:
            minimum = exit_minimum(state, now)
            options = [candidate(samples, i, side, qty, now,
                                 near_taker=self.near_taker, minimum=minimum,
                                 entry_basis=self.legs[0].spec.stepwise.get('entry_basis')) for i in range(2)]
            best = max((q for q in options if q and q['spread'] >= minimum),
                       key=lambda q:q['spread'], default=None)
        if best is None:
            if state['status'] != 'WAITING':
                state.update(status='WAITING')
                self._save(state,'waiting_exit_books' if points else 'waiting_exit_spread')
            return
        maker = best['maker']
        self._roles(maker)
        required = number(state['intent']['quantity']) - number(state['primary_filled']) if native_market else qty
        await self._check_inventory(self.hedge, 'sell' if best['side']=='buy' else 'buy', required)
        if native_market:
            await self._check_inventory(self.primary, best['side'], required)
        child = self._new_child(state,len(state['children']),qty,best)
        child.update(maker=maker, entry_hedge_vwap=str(best['hedge_vwap']))
        if forced:
            child['market_close'] = True
        else:
            child['maker_timeout_seconds'] = 60
        if target is not None or points or native_market:
            child['hedge_attempts'] = []
        else:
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
        from .stepwise import UnsentMakerQuoteMoved
        if label == 'primary' or 'hedge_attempts' in child:
            order = self._order(child,label)
            venue = self.primary if label == 'primary' else self.hedge
            await self._check_inventory(venue,order.side,order.quantity)
        try:
            await super()._submit(child,label)
        except UnsentMakerQuoteMoved:
            state = self._parent
            if 'hedge_attempts' not in child or order.kind != 'MARKET':
                raise
            active = child['orders'][label]
            if (active['client_id'] != order.client_id or active['status'] != 'PENDING'
                    or active.get('order_id') is not None or active.get('fills')):
                raise Reject('unreserved exit IOC conflicts with local order evidence')
            if label == 'primary':
                if child['hedge_attempts'] or any(child['fills'].values()):
                    raise Reject('unreserved first exit IOC conflicts with local trades')
                state['children'].pop()
                state.update(status='WAITING', phase='BASELINE')
                self._save(state, 'exit_first_ioc_requote_before_send')
                return

            # Only the unreserved tail may be removed. Restore the last settled
            # evidence; the normal phase handler will price the same due amount
            # under the same ID, even if the worker restarts before the next tick.
            attempts = child['hedge_attempts']
            if attempts[-1] is not active or any(not a.get('settled') for a in attempts[:-1]):
                raise Reject('unreserved exit IOC conflicts with hedge history')
            attempts.pop()
            if attempts:
                child['orders']['hedge'] = attempts[-1]
                child['phase'] = 'HEDGE_PENDING'
            else:
                del child['orders']['hedge']
                child['phase'] = 'PRIMARY_PENDING'
            self._save(child, 'exit_hedge_ioc_requote_before_send')

    @staticmethod
    async def _check_inventory(venue, side, quantity):
        positions = await venue.positions()
        owned = [number(row['quantity']) for row in positions if row['symbol']==venue.spec.symbol]
        if len(owned) > 1:
            raise Reject('ambiguous position to reduce')
        inventory = exact_sum(owned)
        if (inventory if side=='sell' else -inventory) < quantity:
            raise Reject('insufficient position to reduce')

    def _order(self, child, label):
        order=super()._order(child,label)
        if label == 'primary' and child.get('market_close'):
            return replace(order, kind='MARKET', reduce_only=True)
        if label=='hedge' and 'first_hedge_attempt' in child:
            order=replace(order,client_id=client_id(child['scope'],child['intent']['id'],child['step'],'hedge-retry'))
        return replace(order, reduce_only=True)

    @staticmethod
    def _protected_price(market, quantity, side, executable):
        limit = executable * (1 + EXIT_HEDGE_ALLOWANCE if side == 'buy' else 1 - EXIT_HEDGE_ALLOWANCE)
        return market.protected_ioc_price(quantity, side, executable, limit)

    def _hedge_price(self, child, market, quantity, side, executable):
        if 'hedge_attempts' not in child and not child.get('exit_ioc_retry'):
            return super()._hedge_price(child,market,quantity,side,executable)
        if 'first_hedge_attempt' in child:
            limit=number(child['intent']['hedge_price'],True)
            return market.protected_ioc_price(quantity,side,executable,limit)
        return self._protected_price(market, quantity, side, executable)

    async def _observe_primary(self, state):
        child = state['children'][-1]
        if not child.get('market_close'):
            return await super()._observe_primary(state)
        if not child['orders']['primary'].get('settled') and not await self._observe(child, 'primary'):
            return
        if not number(child['primary_filled']):
            if 'market_close_slot' in state:
                child.update(status='ATTENTION', reason='EVEDEX close ended without a fill; check position and minimum order size')
                self._save(child, 'native_close_zero_confirmed')
                return
            child.update(status='CANCELED', phase='BASELINE')
            state.update(status='RUNNING', phase='BASELINE')
            self._save(state, 'first_ioc_zero_confirmed')
        elif self._refresh_hedge(state, child, self.hedge_snapshot):
            await self._submit(child, 'hedge')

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
            target = self._parent.get('exit_target_bps')
            if target is not None:
                samples = self._books()
                self._check_book_scope(samples)
                now = time.time()
                if (now >= self._parent['exit_deadline']
                        or not exit_target_met(samples, self._parent['intent']['side'], target, now)):
                    return False
                book = samples[1-child['maker']][1]
            else:
                minimum = exit_minimum(self._parent, time.time())
                if self._parent.get('staged_exit') and child.get('exit_min_spread_bps') != str(minimum):
                    return False  # reconcile the resting order before repricing at the new threshold
                market, book, _ = read_book()
                if (market.symbol, market.market_id) != (self.hedge.spec.symbol,self.hedge.spec.asset_id):
                    return False
            buy = child['intent']['side']=='buy'
            h = book.walk('sell' if buy else 'buy',number(child['intent']['quantity']),time.time(),3)['vwap']
            p = number(child['intent']['primary_price'])
            sale,purchase = (h,p) if buy else (p,h)
            if target is not None:
                return exit_target_prices_met(sale, purchase, target)
            grant=self.hedge.spec.stepwise
            return exit_edge(sale,purchase,grant.get('entry_basis')) >= minimum
        except Exception:
            return False
