"""Optional reporting data, separate from exchange fill identity and quantity."""
from .domain import Reject, exact_sum, number


def fee_fields(amount, currency, expected, *, optional):
    try:
        if currency != expected:
            raise Reject('unsupported fee')
        return dict(fee=str(number(amount)), fee_currency=currency)
    except Reject:
        if not optional:
            raise
        return dict(fee=None, fee_currency=None)


def totals(rows):
    amounts = {}
    for row in rows:
        if row.get('fee') is None or row.get('fee_currency') is None:
            return None
        amounts.setdefault(row['fee_currency'], []).append(number(row['fee']))
    return {currency:str(exact_sum(parts)) for currency,parts in amounts.items()}
