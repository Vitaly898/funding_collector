from funding_collector.points_cost import cycle_cost, summarize


def test_unsettled_funding_does_not_hide_trading_cost_or_imply_zero_funding():
    closed = dict(closed=True, fees='1', pnl='-2', funding=None)
    opened = cycle_cost([], dict(status='RUNNING', fills={'primary':[dict(fee='.25', fee_currency='USDC')]}))
    result = summarize([closed, opened, None])
    assert result['cost'] is None and result['before_funding'] == '3'
    assert result['unfinished_fees'] == '0.25' and result['missing'] == 1


def test_rebates_and_income_can_make_farming_profitable():
    result = summarize([dict(closed=True, fees='-.10', pnl='1', funding='.5')])
    assert result['cost'] == '-1.60'
    unknown = summarize([dict(closed=True, fees=None, pnl='1', funding='0')])
    assert unknown['cost'] is None and unknown['before_funding'] is None
