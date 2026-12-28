import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from funding_collector.live_worker import Worker
from funding_collector.signer_session import validate_read_result
from funding_collector.live_hyperliquid import HyperliquidPrivate
from funding_collector.stepwise_worker import StepwiseWorker


def test_unknown_cloid_after_ack_keeps_exchange_id_and_logs_timing(caplog):
    status = validate_read_result('order_status', dict(status='UNKNOWN', filled_base=None,
                                                      lookup_result='unknownOid'))
    venue = SimpleNamespace(identity=SimpleNamespace(deployment='entropy-mainnet-io'),
                            order_status=AsyncMock(return_value=status), fills=AsyncMock())
    worker = SimpleNamespace(primary=venue, _save=Mock())
    order = dict(client_id='private-client-id', order_id=630286396343, accepted_at=time.time()-1)
    state = dict(intent=dict(id='private-task'), step=4, orders=dict(primary=order))
    assert not asyncio.run(Worker._observe_order(worker,state,'primary'))
    assert state['status']=='UNKNOWN' and order['order_id']==630286396343
    venue.fills.assert_not_awaited()
    worker._save.assert_called_once_with(state,'unknown_cloid_after_ack')
    record = json.loads(caplog.records[-1].message)
    assert record['has_ack_order_id'] and record['reason_code']=='unknownOid'
    assert record['since_ack_ms']>=990 and record['duration_ms']>=0
    assert 'private-' not in caplog.text and '630286396343' not in caplog.text


def test_missing_cloid_reads_ack_id_and_requires_same_market_and_client():
    from funding_collector.domain import Reject
    import pytest
    cid = '0x'+'ab'*16
    bridge=SimpleNamespace(identity=SimpleNamespace(account='owner'),market=SimpleNamespace(symbol='io:META'),
                           authority=Mock(),info=Mock(),_last_ack=(cid,7))
    bridge.info.query_order_by_cloid.return_value={'status':'unknownOid'}
    result=dict(oid=7,cloid=cid,coin='io:META')
    bridge.info.query_order_by_oid.return_value=dict(status='order',order=dict(status='open',order=result))
    observe=lambda:asyncio.run(HyperliquidPrivate.order_status(bridge,cid))
    assert validate_read_result('order_status',observe())['lookup_result']=='found_by_oid'
    bridge.info.query_order_by_oid.assert_called_with('owner',7)
    result['oid']=8
    with pytest.raises(Reject):observe()
    bridge.info.query_order_by_oid.return_value={'status':'unknownOid'}
    assert validate_read_result('order_status',observe())['lookup_result']=='both_unknown'


def test_unresolved_rejection_times_out_without_replacement(monkeypatch):
    status=dict(status='UNKNOWN',filled_base=None,lookup_result='unknownOid')
    venue=SimpleNamespace(identity=SimpleNamespace(deployment='entropy-mainnet-io'),
                          order_status=AsyncMock(return_value=status),fills=AsyncMock())
    worker=SimpleNamespace(primary=venue,_save=Mock())
    order=dict(client_id='cid',status='REJECTED')
    state=dict(intent=dict(id='test'),status='RUNNING',maker_timeout_seconds=60,orders=dict(primary=order))
    for now in (100,110,120):
        monkeypatch.setattr(time,'time',lambda:now)
        assert not asyncio.run(Worker._observe_order(worker,state,'primary'))
        assert order['lookup_missing_since']==100
        assert state['status']==('RUNNING' if now<120 else 'UNKNOWN')
    venue.fills.assert_not_awaited()


@pytest.mark.parametrize('recover', [True, False])
def test_acknowledged_timed_hedge_rechecks_same_order_without_resubmitting(monkeypatch, recover):
    missing = dict(status='UNKNOWN', filled_base=None, order_id=7, lookup_result='both_unknown')
    filled = dict(status='filled', filled_base=None, order_id=7, lookup_result='found_by_oid')
    fill = dict(id='trade', quantity='0.072', price='343.14', fee='0.01', fee_currency='USDC')
    venue = SimpleNamespace(identity=SimpleNamespace(deployment='entropy-mainnet-io'),
                            order_status=AsyncMock(side_effect=[missing, filled if recover else missing]),
                            fills=AsyncMock(return_value=[fill]), submit=AsyncMock())
    worker = SimpleNamespace(hedge=venue, _save=Mock(), checkpoint=Mock())
    order = dict(client_id='hedge', status='ACK_ONLY', order_id=7, accepted_at=99)
    state = dict(intent=dict(id='test', quantity='0.072', side='buy'), status='RUNNING',
                 maker_timeout_seconds=60, orders=dict(hedge=order), primary_filled='0.072',
                 hedge_filled='0', fills=dict(primary=[], hedge=[]))
    monkeypatch.setattr(time,'time',lambda:100)
    assert not asyncio.run(Worker._observe_order(worker,state,'hedge'))
    assert state['status']=='RUNNING' and order['lookup_missing_since']==100
    venue.fills.assert_not_awaited()
    monkeypatch.setattr(time,'time',lambda:103 if recover else 120)
    assert asyncio.run(Worker._observe_order(worker,state,'hedge')) is recover
    assert state['status']==('RUNNING' if recover else 'UNKNOWN')
    assert state['hedge_filled']==('0.072' if recover else '0')
    assert [call.args for call in venue.order_status.await_args_list]==[('hedge',),('hedge',)]
    if recover:
        assert 'lookup_missing_since' not in order
        venue.fills.assert_awaited_once_with(7)
    else:
        venue.fills.assert_not_awaited()
    venue.submit.assert_not_awaited()


@pytest.mark.parametrize('resolution', ['filled', 'resting', 'canceled', 'still_missing'])
def test_hypercore_maker_fallback_requires_matching_orders_or_full_trades(resolution):
    request = dict(client_id='cid', side='sell', quantity='1667', price='0.014869')
    order = dict(coin='STABLE', oid=7, side='A', limitPx=request['price'], sz='1667', origSz='1667')
    info = Mock()
    info.historical_orders.return_value = ([dict(status='canceled', order=order)] if resolution=='canceled' else [])
    bridge = SimpleNamespace(
        market=SimpleNamespace(symbol='STABLE'), identity=SimpleNamespace(account='owner'), info=info,
        fills=AsyncMock(return_value=[dict(quantity='1667')] if resolution=='filled' else []),
        open_orders=AsyncMock(return_value=[order] if resolution=='resting' else []),
    )
    recovered = asyncio.run(HyperliquidPrivate.reconcile_maker(bridge, request, 7))
    expected = {'filled':'filled', 'resting':'open', 'canceled':'canceled', 'still_missing':None}
    assert (validate_read_result('order_status',recovered)['status'] if recovered else None)==expected[resolution]
    bridge.fills.assert_awaited_once_with(7)
    if resolution=='resting':
        assert recovered['lookup_result']=='found_in_open_orders'
        order['cloid']='another'
        from funding_collector.domain import Reject
        with pytest.raises(Reject,match='identity mismatch'):
            asyncio.run(HyperliquidPrivate.reconcile_maker(bridge, request, 7))
    if resolution=='canceled':
        assert recovered['filled_base']=='0'


@pytest.mark.parametrize('resting', [False, True])
def test_acknowledged_maker_stays_monitored_beyond_lookup_timeout_and_hedges_once(monkeypatch, resting):
    missing = dict(status='UNKNOWN', filled_base=None, order_id=7, lookup_result='both_unknown')
    open_order = dict(status='open', filled_base=None, order_id=7, lookup_result='found_in_open_orders')
    filled = dict(status='filled', filled_base=None, order_id=7)
    trade = dict(id='trade', quantity='1667', price='0.014869', fee='0.01', fee_currency='USDC')
    venue = SimpleNamespace(identity=SimpleNamespace(deployment='hyperliquid-mainnet-native'),
                            order_status=AsyncMock(), fills=AsyncMock(), cancel_maker=AsyncMock())
    worker = SimpleNamespace(primary=venue, _save=Mock(), checkpoint=Mock(),
                             _owned_baseline=AsyncMock(), _entry_positions_match=AsyncMock(return_value=True),
                             _refresh_hedge=Mock(return_value=True), _submit=AsyncMock())
    worker._observe = lambda child,label: Worker._observe_order(worker,child,label)
    order = dict(client_id='cid', status='ACK_ONLY', order_id=7, accepted_at=99)
    child = dict(intent=dict(id='test',quantity='1667',side='sell'),status='RUNNING',
                 maker_timeout_seconds=60,orders=dict(primary=order),primary_filled='0',
                 hedge_filled='0',fills=dict(primary=[],hedge=[]))
    state = dict(status='RUNNING',phase='PRIMARY_PENDING',intent=dict(stepwise=dict(mode='DN_PRIVATE_INDEPENDENT_V1')),children=[child])

    def tick(now,status,trades=()):
        monkeypatch.setattr(time,'time',lambda:now)
        venue.order_status.return_value=status
        venue.fills.return_value=list(trades)
        asyncio.run(StepwiseWorker._reconcile_primary(worker,state,Mock()))

    tick(100,missing)
    tick(124,missing)
    assert child['status']=='RUNNING'
    worker._submit.assert_not_awaited()
    if resting:
        tick(125,open_order)
        tick(190,open_order)
        venue.cancel_maker.assert_awaited_once_with('cid')
        worker._submit.assert_not_awaited()
    tick(200,filled,[trade])
    assert child['primary_filled']=='1667'
    worker._submit.assert_awaited_once_with(child,'hedge')
