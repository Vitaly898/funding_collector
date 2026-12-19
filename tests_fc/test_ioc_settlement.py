"""One reserved protected IOC: settlement evidence and adapter limits.

Extended's filledQty, Aster's executedQty and Lighter Core/RH's
filled_base_amount are base quantities. HL native and Entropy io derive a
cancellation cumulative only from an ordinary orderStatus with original and
remaining size. Special HL cancellation tokens and maker historical-order
fallback are not IOC evidence. An absent order or capped userFills history is
unresolved; an empty trade page is not proof of zero on its own.

Wire tests exercise the adapters' separate order constraints: Extended exact
synthetic/collateral units, Aster LIMIT/IOC decimal quantity, Core/RH integer
base/price ticks and bounds, HL/Entropy Ioc round-trip through SDK float wire.
An exact base remainder still has to pass those checks before submission.
"""
import asyncio
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from funding_collector import stepwise
from funding_collector.domain import Reject, exact_sum
from funding_collector.live_entropy import EntropyPrivate
from funding_collector.live_hyperliquid import HyperliquidPrivate


async def observed_ioc_settlement(adapter, order):
    """Run both private reads for the submitted IOC and expose the observed trade total."""
    status = await adapter.order_status(order.client_id)
    fills = await adapter.fills(status['order_id'])
    total = exact_sum(row['quantity'] for row in fills)
    return total, stepwise.ioc_settled(status['status'], status['filled_base'], total, order.quantity)


@pytest.mark.parametrize('status', [
    'CANCELLED', 'CANCELED', 'expired', 'canceled-expired',
    'canceled-not-enough-liquidity', 'canceled-too-much-slippage',
])
def test_terminal_ioc_waits_for_exact_trade_history(status):
    for total in ('0', '.6', '1'):
        assert stepwise.ioc_settled(status, total, Decimal(total), '1')
        assert not stepwise.ioc_settled(status, None, Decimal(total), '1')
    assert not stepwise.ioc_settled(status, '.6', '.5', '1')
    assert not stepwise.ioc_settled(status, '.5', '.6', '1')


def test_filled_ioc_needs_every_trade_and_any_reported_cumulative_must_agree():
    target = '1.00000000000000000000000000001'
    assert stepwise.ioc_settled('FILLED', None, target, target)
    assert stepwise.ioc_settled('filled', target, target, target)
    assert not stepwise.ioc_settled('filled', target, '1', target)
    assert not stepwise.ioc_settled('filled', '1', target, target)
    assert not stepwise.ioc_settled('filled', '.5', '.5', '1')


@pytest.mark.parametrize('status', [
    'ACK_ONLY', 'UNKNOWN', 'PARTIALLY_FILLED', 'open', 'pending', 'in-progress',
    'REJECTED', 'absent_after_rejection', 'badAloPxRejected', 'canceled-post-only',
    'marginCanceled', 'scheduledCancel', 'canceled-liquidation', 'canceled-unreviewed',
])
def test_other_statuses_cannot_release_an_ioc(status):
    assert not stepwise.ioc_settled(status, '0', '0', '1')
    assert not stepwise.ioc_settled(status, '1', '1', '1')


@pytest.mark.parametrize('reported,total,target', [
    ('-.1', '-.1', '1'), ('1.01', '1.01', '1'), ('0', '0', '0'),
    ('NaN', '0', '1'), ('0', 'Infinity', '1'), ('0', '0', None),
])
def test_invalid_quantities_cannot_settle(reported, total, target):
    assert not stepwise.ioc_settled('canceled', reported, total, target)


@pytest.mark.parametrize('adapter_type,symbol', [(HyperliquidPrivate, 'ETH'), (EntropyPrivate, 'io:NVDA')])
def test_hypercore_terminal_ioc_uses_scoped_order_and_trade_reads(adapter_type, symbol):
    adapter = object.__new__(adapter_type)
    adapter.market = SimpleNamespace(symbol=symbol)
    adapter.identity = SimpleNamespace(account='owner')
    adapter.authority = Mock()
    adapter._fill_stream = None
    adapter.info = Mock()
    cid = '0x' + 'ab' * 16
    order = dict(coin=symbol, cloid=cid, oid=7, origSz='1', sz='.4')
    record = dict(status='canceled', order=order)
    adapter.info.query_order_by_cloid.return_value = dict(status='order', order=record)
    trade = dict(oid=7, coin=symbol, feeToken='USDC', tid=8, sz='.6', px='160', fee='.01')
    adapter.info.user_fills.return_value = []

    def settled():
        status = asyncio.run(adapter.order_status(cid))
        fills = asyncio.run(adapter.fills(status['order_id']))
        return stepwise.ioc_settled(status['status'], status['filled_base'],
                                    exact_sum(row['quantity'] for row in fills), '1')

    assert not settled()  # canceled with 0.6 executed; trade endpoint hasn't caught up
    adapter.info.user_fills.return_value = [trade]
    assert settled()
    record['status'] = 'marginCanceled'
    assert not settled()
    record['status'] = 'canceled'
    del order['sz']
    assert not settled()
    order.update(origSz='.5', sz='-.1')
    with pytest.raises(Reject):
        settled()
    order.update(origSz='1', sz='.4')
    adapter.info.user_fills.return_value = [trade] * 2000
    with pytest.raises(Reject, match='history incomplete'):
        settled()
