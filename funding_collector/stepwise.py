"""Pure directional/legacy pricing for a sequential maker → taker step.

``quantities`` checks the volume plan; ``price_step`` prices just its next step.
No signer, credentials, order submission or execution authority lives here.
Entry advantage is a starting basis estimate, NOT realized P&L. Independent
books can change after the resting maker order has been posted.
"""
import re
import time
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from fractions import Fraction
from math import ceil, floor

from .domain import Reject, number, exact_sum, quantity_parts

MODE = 'DN_PRIVATE_STEPWISE_PAIR_COST_V2'
DIRECTIONAL = 'DIRECTIONAL_V1'
OWN_VENUE_OFFSET = 'OWN_VENUE_OFFSET_V1'
MAKER_OFFSET_BPS = '10'
FIELDS = {
    'mode', 'total_target', 'per_order_step', 'maker_fee_bps', 'taker_fee_bps',
    'reserve_bps', 'min_entry_edge_bps', 'max_steps',
}
COST_FIELDS = ('maker_fee_bps', 'taker_fee_bps', 'reserve_bps', 'min_entry_edge_bps')
BPS_PER_UNIT = Decimal(10000)
MAX_STEPS = 100
ENTRY_WINDOW_SECONDS = 3600
INDEPENDENT = 'DN_PRIVATE_INDEPENDENT_V1'
HEDGE_BOUND = 'HEDGE_BOUND_V1'
POINTS = 'POINTS_V1'
INDEPENDENT_FIELDS = {'mode', 'total_target', 'per_order_step'}


class UnsentMakerQuoteMoved(Reject):
    """The signer has verified this client ID has no order reservation."""


def requotable_maker(grant):
    return bool(grant and ('exit_spread' in grant or
                (grant['role']=='primary' and timed_maker(grant['policy']))))


def independent(policy):
    return isinstance(policy, dict) and policy.get('mode') == INDEPENDENT


def timed_maker(policy):
    return independent(policy) and policy.get('maker_timeout_seconds') == 60


def entry_deadline_reached(policy, deadline, now):
    if deadline is None and policy.get('wait_until_stopped') is True:
        return False
    return number(now) >= number(deadline)


def points_mode(policy):
    return independent(policy) and policy.get('pricing_rule') == POINTS


def reconciled_exit(grant):
    """Exit grants with authenticated per-attempt IOC settlement."""
    return bool(grant and ('exit_target_bps' in grant or 'market_close_slot' in grant or
                ('exit_spread' in grant and points_mode(grant.get('policy')))))


def set_entry_fees(state):
    from .fill_fees import totals
    fees = totals(fill for rows in state['fills'].values() for fill in rows)
    state.update(fees_by_currency=fees or {}, fees_usdc=None if fees is None else fees.get('USDC', '0'))


def apply_entry_decision(state, decision, attempt, *, now):
    """Mutate a paused attempt inside the caller's transaction; the caller journals it."""
    if (state['status'] != 'ENTRY_PAUSED' or state['phase'] != 'BASELINE'
            or 'min_spread_bps' in state or not timed_maker(state['intent']['stepwise'])
            or type(attempt) is not int or attempt < 1 or attempt != state.get('entry_attempt')):
        raise Reject('decision requires the current paused entry attempt')
    filled = number(state['primary_filled'])
    if (not 0 <= filled < number(state['intent']['quantity'], True)
            or filled != number(state['hedge_filled']) or number(state['residual_base']) != 0):
        raise Reject('entry decision requires a reconciled position below target')
    if decision == 'continue':
        start = float(number(now, True))
        state.update(entry_attempt=attempt + 1, entry_deadline=start + ENTRY_WINDOW_SECONDS,
                     status='WAITING')
        if state['intent']['stepwise'].get('staged_entry'):
            state['entry_started_at'] = start
    elif decision == 'accept' and filled > 0:
        set_entry_fees(state)
        state.update(accepted_quantity=str(filled), status='COMPLETED_CONFIRMED', phase='COMPLETE')
    elif decision == 'finish' and filled == 0:
        state.update(status='ENTRY_FINISHED', phase='COMPLETE')
    else:
        raise Reject('invalid decision for this entry quantity')


def remaining_step(policy, filled):
    remaining = exact_sum((number(policy['total_target']), number(filled).copy_negate()))
    return min(number(remaining, True), number(policy['per_order_step'], True))


MAKER_CLOSED = {'canceled', 'cancelled', 'expired', 'canceled-expired'}
MAKER_OPEN = {'open', 'new', 'partially_filled'}
POST_ONLY_REJECTIONS = {'badalopxrejected', 'canceled-post-only'}


def maker_terminal(status):
    return (status in POST_ONLY_REJECTIONS or status in MAKER_CLOSED or status=='rejected'
            or status.startswith('canceled-') or status.endswith('canceled'))


# Ordinary cancellation/expiry (Extended, Aster, HyperCore, Lighter) and the
# specific Lighter IOC liquidity/price outcomes. Other cancellation reasons
# include liquidation, permissions and maker-only orders; do not wildcard them.
IOC_CANCELLATIONS = frozenset({
    'canceled', 'cancelled', 'expired', 'canceled-expired',
    'canceled-not-enough-liquidity', 'canceled-too-much-slippage',
})


def ioc_settled(status, reported, total, target):
    """Whether this IOC attempt's authenticated outcome conserves base quantity.

    The caller binds the reserved order, its original target, and the exact sum
    of its unique trades. `reported` is the order endpoint's cumulative base
    quantity. Missing/lagging trades cannot settle a partial or zero IOC on
    status alone. A false result does not authorize submitting the remainder.
    """
    if not isinstance(status, str):
        return False
    status = status.lower()
    try:
        target, total = number(target, True), number(total)
        if not 0 <= total <= target or (reported is not None and number(reported) != total):
            return False
    except Reject:
        return False
    if status == 'filled':
        return total == target
    return status in IOC_CANCELLATIONS and reported is not None


class QuantityPlan:
    """Constant-space exact plan; quantities never imply observed liquidity."""
    def __init__(self, total, step, markets=()):
        markets = tuple(markets)
        # The same representation guard covers policy quantities AND untrusted
        # market metadata before coefficient conversion or scale expansion.
        values = (total, step, *(value for market in markets
                                for value in (market.size_step, market.min_size)))
        _, exponent = quantity_parts(values)
        self.total, self.step = number(total, True), number(step, True)
        metadata = tuple((number(market.size_step, True), number(market.min_size, True))
                         for market in markets)
        if self.step > self.total:
            raise Reject('step exceeds target')
        # Align Decimal coefficients as integers: division, multiplication and
        # remainder must not inherit the caller's Decimal precision (normally 28).

        def units(value):
            parts = value.as_tuple()
            coefficient = int(''.join(map(str, parts.digits)))
            return coefficient * 10 ** (parts.exponent - exponent)

        total_units, step_units = units(self.total), units(self.step)
        full, remainder = divmod(total_units, step_units)
        self.count = full + bool(remainder)
        self.last = Decimal((0, tuple(map(int, str(remainder or step_units))), exponent))
        # Python sequences require a platform-sized length; reject resource abuse,
        # not a discretionary business limit on the number of submitted steps.
        import sys
        if self.count > sys.maxsize:
            raise Reject('step plan exceeds addressable sequence size')
        for quantity in {self.step, self.last}:
            for size_step, min_size in metadata:
                if units(quantity) % units(size_step) or quantity < min_size:
                    raise Reject('invalid common step or final remainder; no rounding')

    def __len__(self):
        return self.count

    def __getitem__(self, index):
        if not isinstance(index, int):
            raise TypeError('integer step index required')
        if index < 0:
            index += self.count
        if not 0 <= index < self.count:
            raise IndexError(index)
        return self.last if index == self.count - 1 else self.step


def validate_policy(p):
    policy = p
    if independent(policy):
        fields = INDEPENDENT_FIELDS | ({'maker_timeout_seconds'} if timed_maker(policy) else set())
        if points_mode(policy):
            if not timed_maker(policy):
                raise Reject('points mode requires timed maker reconciliation')
            fields = fields | {'pricing_rule'}
        elif 'entry_target_bps' in policy:
            if not timed_maker(policy):
                raise Reject('signed target requires timed maker reconciliation')
            if 'wait_until_stopped' in policy:
                if policy['wait_until_stopped'] is not True:
                    raise Reject('wait_until_stopped must be true when present')
                fields.add('wait_until_stopped')
            for key in ('entry_target_bps', 'exit_target_bps'):
                if key not in policy:
                    continue
                value = policy[key]
                if (not isinstance(value, str) or not re.fullmatch(r'[+-]?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)', value)
                        or not -10000 < number(value) < 10000):
                    raise Reject('signed plain decimal spread in (-10000, 10000) bps required')
                quantity_parts((value,))
                fields.add(key)
        elif policy.get('pricing_rule')==HEDGE_BOUND:
            if not timed_maker(policy) or not isinstance(policy.get('buffer_bps'),str) or not 0<=number(policy['buffer_bps'])<10000:
                raise Reject('hedge-bound maker requires a nonnegative entry buffer and cancel policy')
            fields = fields | {'pricing_rule','buffer_bps'}
            if policy.get('wait_for_mid_spread') is True:
                # Read saved policies from the brief opt-in release.
                fields = fields | {'wait_for_mid_spread'}
            if policy.get('maker_placement') == 'near_taker':
                fields = fields | {'maker_placement'}
            if 'staged_entry' in policy:
                if policy['staged_entry'] is not True or number(policy['buffer_bps'])!=0:
                    raise Reject('staged entry requires a zero starting buffer')
                fields = fields | {'staged_entry'}
        if 'leverage' in policy:
            if type(policy['leverage']) is not int or policy['leverage'] < 1:
                raise Reject('positive integer leverage required')
            fields = fields | {'leverage'}
        if set(policy) != fields or any(not isinstance(policy[k], str) for k in INDEPENDENT_FIELDS):
            raise Reject('exact independent quantity policy required')
        for key in ('total_target','per_order_step'):
            if len(policy[key])>48 or not re.fullmatch(r'(?:[0-9]+(?:\.[0-9]{1,18})?|\.[0-9]{1,18})',policy[key]):
                raise Reject('bounded plain decimal quantity required')
        QuantityPlan(policy['total_target'], policy['per_order_step'])
        return policy
    if (not isinstance(policy, dict) or set(policy) not in (FIELDS, FIELDS | {'pricing_rule'}, FIELDS | {'pricing_rule', 'maker_offset_bps'})
            or policy['mode'] != MODE):
        raise Reject('exact versioned stepwise policy required')
    if 'pricing_rule' in policy and policy['pricing_rule'] not in (DIRECTIONAL, OWN_VENUE_OFFSET):
        raise Reject('unknown stepwise pricing rule')
    if policy.get('pricing_rule') == OWN_VENUE_OFFSET:
        if set(policy) != FIELDS | {'pricing_rule', 'maker_offset_bps'} or policy['maker_offset_bps'] != MAKER_OFFSET_BPS:
            raise Reject('exact own venue maker offset required')
    elif 'maker_offset_bps' in policy:
        raise Reject('maker offset requires own venue pricing rule')
    if type(policy['max_steps']) is not int or not 1 <= policy['max_steps'] <= MAX_STEPS:
        raise Reject('bounded step count required')
    total = number(policy['total_target'], True)
    step = number(policy['per_order_step'], True)
    step_count = (total / step).to_integral_value(rounding=ROUND_CEILING)
    if step > total or step_count > policy['max_steps']:
        raise Reject('invalid step/target/count')
    for name in COST_FIELDS:
        if not isinstance(policy[name], str) or not 0 <= number(policy[name]) <= 100:
            raise Reject('explicit bounded cost assumptions required, including zero')
    return policy


def quantities(p, markets):
    """Return exact base quantities, including a valid final remainder; never round."""
    policy = validate_policy(p)
    if independent(policy):
        return QuantityPlan(policy['total_target'], policy['per_order_step'], markets)
    remaining = number(policy['total_target'], True)
    step = number(policy['per_order_step'], True)
    result = []
    while remaining:
        quantity = min(remaining, step)
        for market in markets:
            if quantity % market.size_step or quantity < market.min_size:
                raise Reject('invalid common step or final remainder; no rounding')
        result.append(quantity)
        remaining -= quantity
    return result


def check_remaining_budget(authority, quantity, price, reserved=(), *, depth_price=None):
    """Every write-ahead request consumes its original grant, regardless of outcome."""
    quantity, price = number(quantity, True), number(price, True)
    if authority.independent:
        return
    protected_price = max(price, number(depth_price, True)) if depth_price is not None else price
    if quantity > authority.max_quantity or quantity * protected_price > authority.max_notional:
        raise Reject('full step exceeds per-order quantity/notional grant')
    used_quantity = exact_sum(number(row['quantity'], True) for row in reserved)
    used_notional = sum((number(row['quantity'], True) * number(row['price'], True) for row in reserved), Decimal(0))
    if exact_sum((used_quantity, quantity)) > authority.max_quantity or used_notional + quantity * price > authority.max_notional:
        raise Reject('full step exceeds remaining aggregate grant')


def rounded(price, market, side):
    """Round away from worse entry cost, retaining venue-specific tick constraints."""
    tick = market.price_tick(price)
    direction = ROUND_FLOOR if side == 'buy' else ROUND_CEILING
    return (price / tick).to_integral_value(rounding=direction) * tick


def staged_entry_minimum(started_at, now):
    elapsed = number(now) - number(started_at, True)
    if elapsed >= 7 * 60:
        return number('-10')
    if elapsed >= 2 * 60:
        return number('-5')
    return number('0')


def entry_minimum(policy, started_at, now):
    if 'entry_target_bps' in policy:
        return number(policy['entry_target_bps'])
    if policy.get('staged_entry') and started_at is not None:
        return staged_entry_minimum(started_at, now)
    return number(policy.get('buffer_bps', '0'))


def entry_mid_spread_bps(side, primary_book, hedge_book, *, now, exact=False):
    if not all(0 <= now - book.observed_at <= 3 for book in (primary_book, hedge_book)):
        return None
    long, short = (primary_book, hedge_book) if side == 'buy' else (hedge_book, primary_book)
    def twice_mid(book):
        bid, ask = (book.sides[key][0][0] for key in ('bids', 'asks'))
        return Fraction(bid) + Fraction(ask) if exact else bid + ask
    long_sum, short_sum = twice_mid(long), twice_mid(short)
    return (short_sum - long_sum) * 10000 / long_sum


def entry_mid_spread_meets(policy, side, primary_book, hedge_book, *, started_at=None, now):
    spread = entry_mid_spread_bps(side, primary_book, hedge_book, now=now, exact='entry_target_bps' in policy)
    return spread is not None and spread >= entry_minimum(policy, started_at, now)


def maker_price_bound(policy, side, hedge_vwap, *, started_at=None, now=None):
    """Original hedge-buffer grants use the hedge VWAP as the denominator."""
    reserve = entry_minimum(policy, started_at, now) / BPS_PER_UNIT
    return hedge_vwap * (1 - reserve if side == 'buy' else 1 + reserve)


def near_taker_price(market, side, bid, ask, bound):
    """Closest passive tick on this book within the full-step hedge bound."""
    if side == 'buy':
        return rounded(min(bound, ask - market.price_step), market, 'buy')
    return rounded(max(bound, bid + market.price_step), market, 'sell')


def _target_entry_prices(policy, side, quantity, primary, hedge, now):
    """Full-step hedge and nearest valid passive tick, in graph short/long units."""
    own, book, _ = primary
    counter, other, _ = hedge
    if not 0 <= now - book.observed_at <= 3:
        raise Reject('stale book or clock moved backwards')
    buy = side == 'buy'
    depth = other.walk('sell' if buy else 'buy', quantity, now, 3)
    bid, ask = (book.sides[key][0][0] for key in ('bids', 'asks'))
    target = Fraction(number(policy['entry_target_bps']))
    factor = 1 + target / 10000
    hedge_vwap = Fraction(depth['notional']) / Fraction(quantity)
    bound = hedge_vwap / factor if buy else hedge_vwap * factor
    # Compare exact tick counts before converting back to a venue price. A
    # displayed VWAP or a rounded ratio can otherwise admit one tick too far.
    ticks = bound / Fraction(own.price_step)
    grid_bound = (floor(ticks) if buy else ceil(ticks)) * own.price_step
    price = near_taker_price(own, side, bid, ask, grid_bound)
    own.validate(quantity, price)
    counter.validate(quantity, depth['worst_price'])
    return price, depth


def target_maker_check(policy, side, quantity, resting_price, primary, hedge, now):
    """Compare the live limit and full-step hedge, never a hypothetical new maker."""
    if not all(0 <= now - sample[1].observed_at <= 3 for sample in (primary, hedge)):
        return 'stale_books', None
    try:
        depth = hedge[1].walk('sell' if side == 'buy' else 'buy', quantity, now, 3)
        hedge[0].validate(quantity, depth['worst_price'])
    except Reject:
        return 'no_executable_hedge', None
    maker = Fraction(resting_price)
    hedge_vwap = Fraction(depth['notional']) / Fraction(quantity)
    short, long = (hedge_vwap, maker) if side == 'buy' else (maker, hedge_vwap)
    spread = (short - long) * 10000 / long
    target = Fraction(number(policy['entry_target_bps']))
    reason = 'below_maker_floor' if spread < target else 'maker_resting'
    return reason, Decimal(spread.numerator) / Decimal(spread.denominator)


def executable_depth(policy, book, side, quantity, now=None):
    """Independent operations price available levels, without inventing fills.

    If the snapshot is shallow, VWAP covers ONLY visible quantity and worst_price
    is the last visible executable level. No promise of a full fill.
    Legacy policies retain their original freshness/full-depth semantics.
    """
    if not independent(policy):
        return book.walk(side, quantity, time.time() if now is None else now, 3)
    if side not in ('buy', 'sell'):
        raise Reject('invalid side')
    quantity = number(quantity, True)
    if not all(book.sides.get(k) for k in ('asks', 'bids')):
        raise Reject('missing executable book')
    bid, ask = (number(book.sides[k][0][0], True) for k in ('bids', 'asks'))
    if bid >= ask:
        raise Reject('crossed book')
    left, notional, visible = quantity, Decimal(0), Decimal(0)
    worst = None
    for raw_price, raw_available in book.sides['asks' if side == 'buy' else 'bids']:
        price, available = number(raw_price, True), number(raw_available, True)
        take = min(left, available)
        notional += take * price
        visible += take
        left -= take
        worst = price
        if not left:
            break
    if not visible:
        raise Reject('missing executable book')
    return dict(vwap=notional / visible, worst_price=worst,
                visible_quantity=visible, complete_depth=not bool(left))


def points_quote(side, quantity, primary, hedge, now):
    """Join the maker's touch, with fresh executable counter depth on this step."""
    market, book, _ = primary
    counter, other, _ = hedge
    if not 0 <= now - book.observed_at <= 3:
        return None
    bid, ask = (book.sides[key][0][0] for key in ('bids', 'asks'))
    if bid >= ask:
        return None
    buy = side == 'buy'
    price = bid if buy else ask
    try:
        depth = other.walk('sell' if buy else 'buy', quantity, now, 3)
        market.validate(quantity, price)
        counter.validate(quantity, depth['worst_price'])
    except Reject:
        return None
    return dict(primary_price=price, primary_reference=price, hedge_price=depth['worst_price'],
                hedge_reference=depth['vwap'], hedge_vwap=depth['vwap'])


def price_step(p, side, quantity, primary, hedge, *, now=None, deployment=None, started_at=None):
    """Return an admissible maker/hedge plan, or None to wait without orders.

    OWN_VENUE_OFFSET_V1: gate BUY own ask-walk VWAP < counter bid-walk VWAP;
    SELL own bid-walk VWAP > counter ask-walk VWAP, for the FULL step, fresh 3s.
    Spread is only a gate, never a price anchor. BUY floors own VWAP * .999;
    SELL ceils own VWAP * 1.001, clamped strictly post-only. No after-cost gate.
    Reference is the same executable own VWAP; authority slippage is unchanged.
    DIRECTIONAL_V1: maker BUY is strictly below executable hedge SELL VWAP;
    maker SELL is strictly above executable hedge BUY VWAP, without a cost gate.
    Legacy policies without pricing_rule additionally cover fees/reserve/edge.
    Both require fresh full-step depth, venue precision and passive maker prices.
    """
    policy = validate_policy(p)
    if side not in ('buy', 'sell'):
        raise Reject('invalid primary side')
    now = time.time() if now is None else now
    primary_market, primary_book, _ = primary
    hedge_market, hedge_book, _ = hedge
    quantities(policy, (primary_market, hedge_market))
    quantity = number(quantity, True)
    if points_mode(policy):
        return points_quote(side, quantity, primary, hedge, now)
    try:
        opposite = 'sell' if side == 'buy' else 'buy'
        hedge_bound=policy.get('pricing_rule')==HEDGE_BOUND
        if 'entry_target_bps' in policy:
            price, depth = _target_entry_prices(policy, side, quantity, primary, hedge, now)
            # Do not manufacture an opportunity by placing a distant limit behind the touch.
            if ((side == 'buy' and price < primary_book.sides['bids'][0][0])
                    or (side == 'sell' and price > primary_book.sides['asks'][0][0])):
                return None
            own_depth = executable_depth(policy, primary_book, side, quantity, now)
            advantage = depth['vwap'] - price if side == 'buy' else price - depth['vwap']
            long_price = price if side == 'buy' else depth['vwap']
            return dict(primary_price=price, primary_reference=own_depth['vwap'],
                        hedge_price=depth['worst_price'], hedge_vwap=depth['vwap'],
                        hedge_reference=(hedge_book.sides['bids'][0][0] + hedge_book.sides['asks'][0][0]) / 2,
                        entry_advantage=quantity * advantage,
                        minimum_edge=quantity * long_price * number(policy['entry_target_bps']) / BPS_PER_UNIT)
        if timed_maker(policy) and not entry_mid_spread_meets(
                policy, side, primary_book, hedge_book, started_at=started_at, now=now):
            return None
        hedge_depth = hedge_book.walk(opposite,quantity,now,3) if hedge_bound else executable_depth(policy, hedge_book, opposite, quantity, now)
        if hedge_bound and not 0<=now-primary_book.observed_at<=3:return None
        primary_depth = executable_depth(policy, primary_book, side, quantity, now)
        bid = primary_book.sides['bids'][0][0]
        ask = primary_book.sides['asks'][0][0]
        hedge_vwap = hedge_depth['vwap']
        # Independent mode has no account-fee observations or after-cost claim.
        maker_fee = number(policy.get('maker_fee_bps', '0')) / BPS_PER_UNIT
        taker_fee = number(policy.get('taker_fee_bps', '0')) / BPS_PER_UNIT
        reserve = hedge_vwap * number(policy.get('reserve_bps', '0')) / BPS_PER_UNIT
        minimum = hedge_vwap * number(policy.get('min_entry_edge_bps', '0')) / BPS_PER_UNIT

        directional = policy.get('pricing_rule') == DIRECTIONAL
        own_offset = independent(policy) or policy.get('pricing_rule') == OWN_VENUE_OFFSET
        if own_offset:
            own_vwap = primary_depth['vwap']
            if not hedge_bound and ((side == 'buy' and own_vwap >= hedge_vwap) or (side == 'sell' and own_vwap <= hedge_vwap)):
                return None
            if hedge_bound:
                if bid >= ask:return None
                bound = maker_price_bound(policy, side, hedge_vwap, started_at=started_at, now=now)
                if policy.get('maker_placement') == 'near_taker':
                    price = near_taker_price(primary_market, side, bid, ask, bound)
                elif side=='buy':
                    improved=rounded(bid+primary_market.price_step,primary_market,'sell')
                    price=rounded(min(improved if improved<ask else bid,bound),primary_market,'buy')
                else:
                    improved=rounded(ask-primary_market.price_step,primary_market,'buy')
                    price=rounded(max(improved if improved>bid else ask,bound),primary_market,'sell')
            else:
                factor = 1 - number(MAKER_OFFSET_BPS) / BPS_PER_UNIT if side == 'buy' else 1 + number(MAKER_OFFSET_BPS) / BPS_PER_UNIT
                bound = own_vwap * factor
                candidate = min(bound, ask - primary_market.price_step) if side == 'buy' else max(bound, bid + primary_market.price_step)
                price = rounded(candidate, primary_market, side)
            advantage = (hedge_vwap * (1 - taker_fee) - price * (1 + maker_fee) - reserve
                         if side == 'buy' else price * (1 - maker_fee) - hedge_vwap * (1 + taker_fee) - reserve)
        elif directional:
            # Nearest venue-valid price strictly beyond the full-step hedge VWAP.
            # Rounding first avoids unnecessarily losing a tick for off-grid VWAPs.
            bound = rounded(hedge_vwap, primary_market, side)
            if (side == 'buy' and bound >= hedge_vwap) or (side == 'sell' and bound <= hedge_vwap):
                delta = -primary_market.price_step if side == 'buy' else primary_market.price_step
                bound = rounded(bound + delta, primary_market, side)
            candidate = min(bound, ask - primary_market.price_step) if side == 'buy' else max(bound, bid + primary_market.price_step)
            price = rounded(candidate, primary_market, side)
            advantage = (hedge_vwap * (1 - taker_fee) - price * (1 + maker_fee) - reserve
                         if side == 'buy' else price * (1 - maker_fee) - hedge_vwap * (1 + taker_fee) - reserve)
        elif side == 'buy':
            bound = (hedge_vwap * (1 - taker_fee) - reserve - minimum) / (1 + maker_fee)
            candidate = min(bound, ask - primary_market.price_step)
            price = rounded(candidate, primary_market, side)
            if price < bid:
                return None
            advantage = hedge_vwap * (1 - taker_fee) - price * (1 + maker_fee) - reserve
        else:
            bound = (hedge_vwap * (1 + taker_fee) + reserve + minimum) / (1 - maker_fee)
            candidate = max(bound, bid + primary_market.price_step)
            price = rounded(candidate, primary_market, side)
            if price > ask:
                return None
            advantage = price * (1 - maker_fee) - hedge_vwap * (1 + taker_fee) - reserve

        primary_market.validate(quantity, price)
        hedge_market.validate(quantity, hedge_depth['worst_price'])
        if not (directional or own_offset) and advantage < minimum:
            return None
        return dict(
            primary_price=price,
            hedge_price=hedge_depth['worst_price'],
            # A passive directional LIMIT is bounded by the paired VWAP, not
            # by distance from our midpoint. IOC references remain unchanged.
            primary_reference=primary_depth['vwap'] if own_offset else price if directional else (bid + ask) / 2,
            hedge_reference=(hedge_book.sides['bids'][0][0] + hedge_book.sides['asks'][0][0]) / 2,
            hedge_vwap=hedge_vwap,
            entry_advantage=quantity * advantage,
            minimum_edge=quantity * minimum,
        )
    except Reject:
        return None
