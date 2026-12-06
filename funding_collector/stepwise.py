"""Pure directional/legacy pricing for a sequential maker → taker step.

``quantities`` checks the volume plan; ``price_step`` prices just its next step.
No signer, credentials, order submission or execution authority lives here.
Entry advantage is a starting basis estimate, NOT realized P&L. Independent
books can change after the resting maker order has been posted.
"""
import time
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR

from .domain import Reject, number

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


def validate_policy(p):
    policy = p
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
    protected_price = max(price, number(depth_price, True)) if depth_price is not None else price
    if quantity > authority.max_quantity or quantity * protected_price > authority.max_notional:
        raise Reject('full step exceeds per-order quantity/notional grant')
    used_quantity = sum((number(row['quantity'], True) for row in reserved), Decimal(0))
    used_notional = sum((number(row['quantity'], True) * number(row['price'], True) for row in reserved), Decimal(0))
    if used_quantity + quantity > authority.max_quantity or used_notional + quantity * price > authority.max_notional:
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
        hedge_depth = hedge_book.walk(opposite, quantity, now, 3)
        primary_depth = primary_book.walk(side, quantity, now, 3)
        bid = primary_book.sides['bids'][0][0]
        ask = primary_book.sides['asks'][0][0]
        hedge_vwap = hedge_depth['vwap']
        maker_fee = number(policy['maker_fee_bps']) / BPS_PER_UNIT
        taker_fee = number(policy['taker_fee_bps']) / BPS_PER_UNIT
        reserve = hedge_vwap * number(policy['reserve_bps']) / BPS_PER_UNIT
        minimum = hedge_vwap * number(policy['min_entry_edge_bps']) / BPS_PER_UNIT

        directional = policy.get('pricing_rule') == DIRECTIONAL
        own_offset = policy.get('pricing_rule') == OWN_VENUE_OFFSET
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
