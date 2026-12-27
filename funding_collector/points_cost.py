"""Dollar cost of points runs, from the same confirmed fills as trade history."""
from .domain import Reject, exact_sum, number
from .trade_history import USD_CURRENCIES, trade_summary


def cycle_cost(legs, state):
    row = trade_summary(legs, state) if state else None
    if row and row.get('no_fills'):
        return dict(closed=True, pnl='0', fees='0', funding='0')
    if row:
        fees = exact_sum(number(v) for v in row['fees'].values()) if row['fees_complete'] else None
        return dict(closed=True, pnl=row['trade_pnl'], fees=fees, funding=None)
    if ((state or {}).get('exit') or {}).get('status') == 'COMPLETED_CONFIRMED':
        raise Reject('closed cycle does not reconcile')
    fills = [f for phase in (state, (state or {}).get('exit')) if phase
             for leg in phase.get('fills', {}).values() for f in leg]
    fees = None
    if all(f.get('fee') is not None and f.get('fee_currency') in USD_CURRENCIES for f in fills):
        fees = exact_sum(number(f['fee']) for f in fills)
    return dict(closed=False, fees=fees)


def summarize(rows):
    closed = [r for r in rows if r and r['closed']]
    unfinished = [r for r in rows if r and not r['closed']]

    def total(group, key):
        if all(r[key] is not None for r in group):
            return exact_sum(number(r[key]) for r in group)

    fees, pnl, funding = total(closed, 'fees'), total(closed, 'pnl'), total(closed, 'funding')
    before = fees - pnl if fees is not None else None
    cost = before - funding if before is not None and funding is not None else None
    pending_fees = total(unfinished, 'fees')
    return dict(closed=len(closed), unfinished=len(unfinished), missing=rows.count(None),
                fees=None if fees is None else str(fees), pnl=str(pnl),
                funding=None if funding is None else str(funding),
                before_funding=None if before is None else str(before),
                cost=None if cost is None else str(cost),
                unfinished_fees=None if pending_fees is None else str(pending_fees))
