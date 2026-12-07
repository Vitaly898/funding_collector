"""Pure directional/legacy pricing for a sequential maker → taker step.

``quantities`` checks the volume plan; ``price_step`` prices just its next step.
No signer, credentials, order submission or execution authority lives here.
Entry advantage is a starting basis estimate, NOT realized P&L. Independent
books can change after the resting maker order has been posted.
"""
import time
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR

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
INDEPENDENT = 'DN_PRIVATE_INDEPENDENT_V1'
INDEPENDENT_FIELDS = {'mode', 'total_target', 'per_order_step'}


def independent(policy):
    return isinstance(policy, dict) and policy.get('mode') == INDEPENDENT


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
        if set(policy) != INDEPENDENT_FIELDS or any(not isinstance(policy[k], str) for k in INDEPENDENT_FIELDS):
            raise Reject('exact independent quantity policy required')
        import re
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


def rounded(price, market, side, deployment=None):
    """Round away from worse entry cost, retaining venue-specific tick constraints."""
    tick = market.price_step
    if deployment in ('hyperliquid-mainnet-native', 'entropy-mainnet-io'):
        # HL perp prices: <=5 significant figures (integer prices excepted),
        # and <=6-sizeDecimals decimals. Metadata tick alone is insufficient.
        size_decimals = max(0, -market.size_step.normalize().as_tuple().exponent)
        tick = max(tick, Decimal(1).scaleb(-max(0, 6 - size_decimals)))
        if price != price.to_integral_value():
            tick = max(tick, Decimal(1).scaleb(price.adjusted() - 4))
    direction = ROUND_FLOOR if side == 'buy' else ROUND_CEILING
    return (price / tick).to_integral_value(rounding=direction) * tick


def executable_depth(policy, book, side, quantity, now=None):
    """Independent operations price available levels, without inventing fills.

    If the snapshot is shallow, VWAP covers ONLY visible quantity and the IOC
    limit is the last available executable price. No promise of a full fill.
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


def price_step(p, side, quantity, primary, hedge, *, now=None, deployment=None):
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
    try:
        opposite = 'sell' if side == 'buy' else 'buy'
        hedge_depth = executable_depth(policy, hedge_book, opposite, quantity, now)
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
            if (side == 'buy' and own_vwap >= hedge_vwap) or (side == 'sell' and own_vwap <= hedge_vwap):
                return None
            factor = 1 - number(MAKER_OFFSET_BPS) / BPS_PER_UNIT if side == 'buy' else 1 + number(MAKER_OFFSET_BPS) / BPS_PER_UNIT
            bound = own_vwap * factor
            candidate = min(bound, ask - primary_market.price_step) if side == 'buy' else max(bound, bid + primary_market.price_step)
            price = rounded(candidate, primary_market, side, deployment)
            advantage = (hedge_vwap * (1 - taker_fee) - price * (1 + maker_fee) - reserve
                         if side == 'buy' else price * (1 - maker_fee) - hedge_vwap * (1 + taker_fee) - reserve)
        elif directional:
            # Nearest venue-valid price strictly beyond the full-step hedge VWAP.
            # Rounding first avoids unnecessarily losing a tick for off-grid VWAPs.
            bound = rounded(hedge_vwap, primary_market, side, deployment)
            if (side == 'buy' and bound >= hedge_vwap) or (side == 'sell' and bound <= hedge_vwap):
                delta = -primary_market.price_step if side == 'buy' else primary_market.price_step
                bound = rounded(bound + delta, primary_market, side, deployment)
            candidate = min(bound, ask - primary_market.price_step) if side == 'buy' else max(bound, bid + primary_market.price_step)
            price = rounded(candidate, primary_market, side, deployment)
            advantage = (hedge_vwap * (1 - taker_fee) - price * (1 + maker_fee) - reserve
                         if side == 'buy' else price * (1 - maker_fee) - hedge_vwap * (1 + taker_fee) - reserve)
        elif side == 'buy':
            bound = (hedge_vwap * (1 - taker_fee) - reserve - minimum) / (1 + maker_fee)
            candidate = min(bound, ask - primary_market.price_step)
            price = rounded(candidate, primary_market, side, deployment)
            if price < bid:
                return None
            advantage = hedge_vwap * (1 - taker_fee) - price * (1 + maker_fee) - reserve
        else:
            bound = (hedge_vwap * (1 + taker_fee) + reserve + minimum) / (1 - maker_fee)
            candidate = max(bound, bid + primary_market.price_step)
            price = rounded(candidate, primary_market, side, deployment)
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
