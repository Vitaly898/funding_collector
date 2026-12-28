"""Synthetic trigger-window checks; measured local latency is NOT a venue SLA."""
import asyncio
import json
import time
from decimal import Decimal as D

import pytest
from funding_collector.domain import Book, Reject
from funding_collector.stepwise import price_step
from funding_collector.stepwise_worker import StepwiseWorker, client_id
from tests_fc.test_stepwise_entry import policy, sample, venues
from tests_fc.test_mvp_hedge_completion import Entry, TIMED


def test_favorable_window_sends_same_tick_once_and_records_local_latency(tmp_path):
    p,h=venues();current={'favorable':False};trace=[]
    original=p.submit
    async def submit(order):
        trace.append(('submit',time.perf_counter()))
        return await original(order)
    p.submit=submit
    def snapshots():
        trace.append(('book_read',time.perf_counter()))
        return sample(),sample('102','103',asset=2) if current['favorable'] else sample('99','100',asset=2)
    async def run():
        with StepwiseWorker(tmp_path,p,h,snapshots=snapshots) as worker:
            worker.add(dict(id='window',quantity='.2',side='buy',stepwise=policy()))
            worker.arm('ARM EXACT SCOPED ORDERS',lifetime=60)
            await worker.tick('window')
            assert worker.state('window')['status']=='WAITING' and not p.calls and not h.calls
            current['favorable']=True;observed=time.perf_counter()
            await worker.tick('window')
            ack=time.perf_counter()
            assert len(p.calls)==1 and not h.calls
            assert observed<=trace[-1][1]<=ack and trace[-1][0]=='submit'
            current['favorable']=False
            for _ in range(3):await worker.tick('window')
            assert len(p.calls)==1 and not h.calls
            print(json.dumps({'measurement':'synthetic_local_same_tick_not_live_latency',
                'observed_to_submit_ms':(trace[-1][1]-observed)*1000,
                'observed_to_ack_ms':(ack-observed)*1000}))
    asyncio.run(run())


@pytest.mark.parametrize('side',['buy','sell'])
def test_midpoint_gap_is_not_trigger_when_depth_fees_or_age_fail(side):
    p=policy();own=sample();other=sample('102','103',asset=2) if side=='buy' else sample('98','99',asset=2)
    assert price_step(p,side,D('.1'),own,other) is not None
    assert price_step(dict(p,maker_fee_bps='100',taker_fee_bps='100',reserve_bps='100'),side,D('.1'),own,other) is None
    assert price_step(p,side,D('.1'),own,sample('102','103',depth='.01',asset=2)) is None
    other[1].observed_at=time.time()-4
    assert price_step(p,side,D('.1'),own,other) is None


def test_full_step_counter_depth_not_best_bid_alone():
    market,_,provenance=sample('102','103',asset=2)
    book=Book({'bids':[{'price':'102','remaining_base_amount':'.01'},
                       {'price':'90','remaining_base_amount':'10'}],
               'asks':[{'price':'103','remaining_base_amount':'10'}]},time.time())
    assert price_step(policy(),'buy',D('.1'),sample(),(market,book,provenance)) is None


@pytest.mark.parametrize('failure',['edge_vanished','stale','depth','revoked'])
def test_lost_window_rejected_at_durable_reservation_before_send(tmp_path,failure):
    from funding_collector.live import OrderLedger,Order
    from funding_collector.signer_session import validate_stepwise_order
    from funding_collector.supervised import load_config
    from tests_fc.test_supervised import config
    c=config();c.update(version=2,intent=dict(id='recheck',quantity='.2',side='buy',stepwise=policy()))
    path=tmp_path/'config.json';path.write_text(json.dumps(c));spec=load_config(path,tmp_path/'root').specs[0]
    p,_=venues();p.authority.arm('ARM EXACT SCOPED ORDERS',lifetime=60)
    primary=sample();counter=sample('102','103',asset=0)
    quote=price_step(policy(),'buy',D('.1'),primary,counter)
    order=Order(client_id(spec.stepwise['scope'],'recheck',0,'primary'),'buy',D('.1'),quote['primary_price'],quote['primary_reference'],'LIMIT')
    if failure=='edge_vanished':counter=sample('99','100',asset=0)
    if failure=='stale':counter[1].observed_at=time.time()-4
    if failure=='depth':counter=sample('102','103',depth='.01',asset=0)
    if failure=='revoked':p.authority.lock()
    def guard(o):
        validate_stepwise_order(spec,p,primary,counter,o)
        p.authority.check(p.identity,p.market.symbol,p.market.market_id,o)
    ledger=OrderLedger(tmp_path/'ledger',p.identity)
    try:
        ledger.bind_budget(dict(grant_id='synthetic-recheck',total_quantity='.2',total_notional='100',max_orders=2),guard=guard)
        with pytest.raises(Reject):ledger.reserve(order,1)
        assert ledger.db.execute('SELECT COUNT(*) FROM orders').fetchone()[0]==0
    finally:ledger.close()


def test_missing_books_preserve_only_display_history(tmp_path):
    entry = Entry(tmp_path, dict(TIMED, entry_target_bps='50'))
    entry.h.sample = sample('99', '100', asset=2)
    with entry.worker() as worker:
        asyncio.run(worker.tick('entry'))
        previous = worker.entry_check['spread_bps']
        assert previous is not None
        entry.h.sample[1].observed_at -= 4
        for _ in range(2):
            assert asyncio.run(worker.tick('entry'))['status'] == 'WAITING'
            assert worker.entry_check['spread_bps'] is None
            assert worker.entry_check['last_spread_bps'] == previous
        assert not entry.p.calls


def test_hidden_between_poll_opportunity_is_not_claimed_captured(tmp_path):
    """A window absent from the samples read by the worker cannot be traded."""
    p,h=venues();counter={'sample':sample('99','100',asset=2)}
    async def run():
        with StepwiseWorker(tmp_path,p,h,snapshots=lambda:(sample(),counter['sample'])) as w:
            w.add(dict(id='between',quantity='.2',side='buy',stepwise=policy()))
            w.arm('ARM EXACT SCOPED ORDERS',lifetime=60)
            await w.tick('between')
            counter['sample']=sample('102','103',asset=2)
            # A positive window starts AND ends before the next executor sample.
            counter['sample']=sample('99','100',asset=2)
            await w.tick('between')
            assert w.state('between')['status']=='WAITING' and not p.calls
    asyncio.run(run())


@pytest.mark.parametrize('side', ['buy', 'sell'])
@pytest.mark.parametrize('target', ['-20', '0', '20'])
def test_signed_entry_uses_executable_direction_and_inclusive_target(side, target):
    p = dict(TIMED, entry_target_bps=target)
    long = sample('100', '100.01') if side == 'buy' else sample('99.99', '100')
    threshold = D('100') + D(target) / 100
    for delta, allowed in [(D('-.01'), False), (D(0), True)]:
        touch = threshold + delta
        short = sample(touch, touch + D('.01')) if side == 'buy' else sample(touch - D('.01'), touch)
        pair = (long, short) if side == 'buy' else (short, long)
        assert (price_step(p, side, '.1', *pair) is not None) == allowed


@pytest.mark.parametrize(('side', 'hedge_bid', 'hedge_ask', 'expected'), [
    ('buy', '100.12', '100.20', '99.99'),
    ('buy', '100.02', '100.20', '99.92'),
    ('sell', '99.60', '99.86', '99.96'),
])
def test_signed_target_nearest_passive_tick(side, hedge_bid, hedge_ask, expected):
    quote = price_step(dict(TIMED, entry_target_bps='10'), side, '.1',
                       sample('99.90', '100.00'), sample(hedge_bid, hedge_ask))
    assert quote['primary_price'] == D(expected)


def test_signed_target_prices_full_step_and_requires_fresh_complete_counter_book():
    p = dict(TIMED, entry_target_bps='10')
    own = sample('99.90', '100.00')
    hedge = sample('100.12', '100.20', depth='.05')
    assert price_step(p, 'buy', '.1', own, hedge) is None
    hedge[1].sides['bids'].append((D('99.92'), D('.05')))
    quote = price_step(p, 'buy', '.1', own, hedge)
    assert (quote['primary_price'], quote['hedge_vwap']) == (D('99.92'), D('100.02'))
    own[1].observed_at -= 4
    assert price_step(p, 'buy', '.1', own, hedge) is None


def test_target_graph_comparison_does_not_round_a_missed_threshold_into_a_signal():
    # S = 20000/3 bps; Decimal's default displayed value rounds upwards.
    p = dict(TIMED, entry_target_bps='6666.666666666666666666666667')
    assert price_step(p, 'buy', '.1', sample('30', '30.01'), sample('50', '50.01')) is None


def test_new_policy_bound_separately_and_optional_exit_default_is_only_data(tmp_path):
    from funding_collector.signer_session import stepwise_budget
    from funding_collector.stepwise import validate_policy
    from funding_collector.supervised import load_config
    from tests_fc.test_supervised import config

    def spec(p):
        raw = config()
        raw.update(version=2, intent=dict(id='target', quantity='.2', side='buy', stepwise=p))
        path = tmp_path / 'config.json'
        path.write_text(json.dumps(raw))
        return load_config(path, tmp_path / 'root').specs[0]

    target = dict(TIMED, entry_target_bps='-20', exit_target_bps='0')
    opening = spec(target)
    assert opening.stepwise['policy'] == target
    assert not opening.allow_close and 'exit_target_bps' not in opening.stepwise
    assert stepwise_budget(opening)['grant_id'] != stepwise_budget(spec(TIMED))['grant_id']
    for change in (dict(staged_entry=True), dict(buffer_bps='0'), dict(exit_target_bps='NaN'),
                   dict(entry_target_bps='-10000'), dict(entry_target_bps=True), dict(entry_target_bps='1e1')):
        with pytest.raises(Reject):
            validate_policy(dict(target, **change))
    with pytest.raises(Reject):
        validate_policy(dict(TIMED, exit_target_bps='0'))


@pytest.mark.parametrize('target', [D(50), D(-20), D(0)])
def test_resting_maker_keeps_queue_down_to_executable_floor_and_on_improvement(tmp_path, monkeypatch, target):
    clock = [10_000.]
    monkeypatch.setattr(time, 'time', lambda: clock[0])
    entry = Entry(tmp_path, dict(TIMED, entry_target_bps=str(target)))
    def books(spread):
        # Wide hedge ask keeps chart spread favorable even when executable bids fall.
        entry.p.sample = sample('99.99', '100.01')
        entry.h.sample = sample(100 + spread / 100, '104', asset=2)

    books(target)
    with entry.worker() as worker:
        asyncio.run(worker.tick('entry'))
        maker, = entry.p.calls
        assert maker.price == D(100)
        entry.maker.record(maker, 'open')
        asyncio.run(worker.tick('entry'))
        floor = target
        for spread in [floor, target + abs(target)/2 + 100, floor]:
            clock[0] += 61
            books(spread)
            # A nearer passive price now exists; improvement must not lose queue.
            entry.p.sample = sample('100.01', '100.03')
            assert asyncio.run(worker.tick('entry'))['phase'] == 'PRIMARY_PENDING'
            assert D(worker.entry_check['maker_spread_bps']) == spread
            assert not entry.maker.cancels
        entry.p.sample = sample('104', '105')
        asyncio.run(worker.tick('entry'))
        assert D(worker.entry_check['spread_bps']) < floor
        assert D(worker.entry_check['maker_spread_bps']) == floor and not entry.maker.cancels
        assert entry.p.calls == [maker]
        books(floor - 1)
        asyncio.run(worker.tick('entry'))
        assert D(worker.entry_check['spread_bps']) > target
        assert D(worker.entry_check['maker_spread_bps']) == floor - 1
        assert entry.maker.cancels == [maker.client_id]


def test_below_floor_waits_for_confirmed_cancel_then_full_target(tmp_path):
    entry = Entry(tmp_path, dict(TIMED, entry_target_bps='20'))
    entry.p.sample = sample('99.99', '100.01')
    entry.h.sample = sample('100.20', '100.30', asset=2)
    with entry.worker() as worker:
        asyncio.run(worker.tick('entry'))
        maker, = entry.p.calls
        entry.maker.record(maker, 'open')
        entry.h.sample = sample('100.08', '100.10', asset=2)
        asyncio.run(worker.tick('entry'))
        assert entry.maker.cancels == [maker.client_id]
        entry.maker.statuses[maker.client_id] = dict(status='UNKNOWN')
        entry.h.sample = sample('100.21', '100.23', asset=2)
    with entry.worker() as worker:
        asyncio.run(worker.tick('entry'))
        assert entry.p.calls == [maker] and entry.maker.cancels == [maker.client_id]
        entry.maker.record(maker, 'canceled')
        assert asyncio.run(worker.tick('entry'))['phase'] == 'BASELINE'
        entry.h.sample = sample('100.18', '100.20', asset=2)
        assert asyncio.run(worker.tick('entry'))['status'] == 'WAITING'
        assert entry.p.calls == [maker]
        entry.h.sample = sample('100.19', '100.21', asset=2)
        asyncio.run(worker.tick('entry'))
        assert len(entry.p.calls) == 2 and entry.p.calls[1].price == D('99.99')
        assert entry.p.calls[1].client_id != maker.client_id


def test_resting_target_loses_full_depth_and_hedges_fill_during_cancel(tmp_path):
    entry = Entry(tmp_path, dict(TIMED, entry_target_bps='20'))
    with entry.worker() as worker:
        asyncio.run(worker.tick('entry'))
        maker, = entry.p.calls
        entry.maker.record(maker, 'open')
        entry.h.sample = sample('102', '103', asset=2, depth='.01')
        asyncio.run(worker.tick('entry'))
        assert entry.maker.cancels == [maker.client_id]
        entry.maker.record(maker, 'canceled', '.02')
        entry.h.sample = sample('90', '91', asset=2)
        assert asyncio.run(worker.tick('entry'))['phase'] == 'HEDGE_PENDING'
        assert [o.quantity for o in entry.h.calls] == [D('.02')]
        entry.hedges.record(entry.h.calls[0], 'filled', '.02')
        asyncio.run(worker.tick('entry'))
        assert asyncio.run(worker.tick('entry'))['status'] == 'WAITING'
        assert entry.p.calls == [maker]


def test_sell_maker_floor_uses_full_step_hedge_ask_as_denominator(tmp_path):
    entry = Entry(tmp_path, dict(TIMED, entry_target_bps='20'))
    entry.intent['side'] = 'sell'
    entry.p.sample = sample('100.19', '100.50')
    entry.h.sample = sample('99.99', '100', asset=2)
    with entry.worker() as worker:
        asyncio.run(worker.tick('entry'))
        maker, = entry.p.calls
        assert maker.price == D('100.20')
        entry.maker.record(maker, 'open')
        entry.h.sample = sample('99.99', '100', asset=2)
        asyncio.run(worker.tick('entry'))
        assert not entry.maker.cancels
        entry.h.sample = sample('99.99', '100', depth='.05', asset=2)
        entry.h.sample[1].sides['asks'].append((D('100.10'), D('.05')))
        asyncio.run(worker.tick('entry'))
        assert D(worker.entry_check['spread_bps']) > 20
        assert 14 < D(worker.entry_check['maker_spread_bps']) < 15
        assert entry.maker.cancels == [maker.client_id]


@pytest.mark.parametrize(('side', 'hedge_bid', 'hedge_ask', 'price'), [
    ('buy', '100.02', '100.20', '99.92'),
    ('sell', '99.60', '99.86', '99.96'),
])
def test_fresh_signer_recheck_matches_target_quote_and_refuses_moved_book(side, hedge_bid, hedge_ask, price):
    from dataclasses import replace
    from types import SimpleNamespace
    from funding_collector.live import Order
    from funding_collector.signer_session import validate_entry_maker_quote

    p = dict(TIMED, entry_target_bps='10')
    spec = SimpleNamespace(stepwise=dict(policy=p, side=side, counter=dict(symbol='ETH', asset_id=2)))
    primary = sample('99.90', '100.00')
    hedge = sample(hedge_bid, hedge_ask, asset=2)
    quote = price_step(p, side, '.1', primary, hedge)
    order = Order('0x' + '1' * 32, side, D('.1'), D(price), quote['primary_reference'], 'LIMIT')
    validate_entry_maker_quote(spec, primary, hedge, order)
    with pytest.raises(Reject, match='fresh hedge bound'):
        validate_entry_maker_quote(spec, primary, hedge, replace(order, price=D(price) + D('.01')))
    hedge[1].observed_at -= 4
    with pytest.raises(Reject, match='fresh hedge bound'):
        validate_entry_maker_quote(spec, primary, hedge, order)
