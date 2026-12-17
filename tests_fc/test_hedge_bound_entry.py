from decimal import Decimal

import pytest

from funding_collector.stepwise import HEDGE_BOUND, price_step, staged_entry_minimum, validate_policy
from tests_fc.test_stepwise_entry import sample


POLICY=dict(mode='DN_PRIVATE_INDEPENDENT_V1',pricing_rule=HEDGE_BOUND,buffer_bps='5',
            total_target='1',per_order_step='.5',maker_timeout_seconds=60)


@pytest.mark.parametrize('side,bid,ask,hedge_bid,hedge_ask,expected',[
    ('buy','100','101','100.6','100.7','100.01'),
    ('sell','99','100','99.3','99.4','99.99'),
    ('buy','100','100.01','103','104','100'),
    ('sell','100','100.01','98','99','100.01'),
    ('buy','100','101','100.02','101.10','99.96'),
    ('sell','99','100','98.80','99.99','100.04'),
])
def test_queue_price_respects_hedge_bound(side,bid,ask,hedge_bid,hedge_ask,expected):
    q=price_step(POLICY,side,'.5',sample(bid,ask),sample(hedge_bid,hedge_ask))
    assert q['primary_price']==Decimal(expected)


@pytest.mark.parametrize('side,bid,ask,hedge_bid,hedge_ask,expected',[
    ('buy','100','101','102','103','100.99'),
    ('sell','99','100','98','98.5','99.01'),
    ('buy','100','101','100.02','101.10','99.96'),
    ('sell','99','100','98.80','99.99','100.04'),
])
def test_near_taker_placement(side,bid,ask,hedge_bid,hedge_ask,expected):
    from funding_collector.stepwise import validate_policy
    policy = validate_policy(dict(POLICY, maker_placement='near_taker'))
    q = price_step(policy,side,'.5',sample(bid,ask),sample(hedge_bid,hedge_ask))
    assert q['primary_price'] == Decimal(expected)


@pytest.mark.parametrize('side,bid,ask', [('buy','100.02','100.03'),('sell','99.97','99.98')])
def test_zero_buffer_can_quote_at_hedge_price_but_not_across_own_book(side,bid,ask):
    policy = dict(POLICY, buffer_bps='0', maker_placement='near_taker')
    hedge = sample('100','100.06') if side=='buy' else sample('99.94','100')
    quote = price_step(policy,side,'.5',sample(bid,ask),hedge)
    assert quote['primary_price']==quote['hedge_vwap']==Decimal('100')
    assert quote['entry_advantage']==0


@pytest.mark.parametrize('side,bid,ask,hedge_bid,hedge_ask,prices',[
    ('buy','100.10','100.20','100','100.30',['100','100.05','100.10']),
    ('sell','99.80','99.90','99.70','100',['100','99.95','99.90']),
])
def test_staged_entry_reprices_at_the_fixed_time_boundaries(side,bid,ask,hedge_bid,hedge_ask,prices):
    policy = dict(POLICY, buffer_bps='0', staged_entry=True, maker_placement='near_taker')
    primary, hedge = sample(bid,ask), sample(hedge_bid,hedge_ask)
    now = max(primary[1].observed_at, hedge[1].observed_at)
    assert [staged_entry_minimum(1000,at) for at in (1000,1119.9,1120,1419.9,1420,3000)] == [0,0,-5,-5,-10,-10]
    for elapsed, expected in zip((0,120,420), prices):
        quote=price_step(policy,side,'.5',primary,hedge,now=now,started_at=now-elapsed)
        assert quote['primary_price']==Decimal(expected)
    with pytest.raises(ValueError,match='zero starting buffer'):
        validate_policy(dict(policy,buffer_bps='0.5'))


@pytest.mark.parametrize('fault',['stale_primary','stale_hedge','shallow_hedge'])
def test_no_maker_without_fresh_hedge_depth(fault):
    primary=sample()
    hedge=sample(depth='.1' if fault=='shallow_hedge' else '1')
    if fault=='stale_primary':primary[1].observed_at-=10
    if fault=='stale_hedge':hedge[1].observed_at-=10
    assert price_step(POLICY,'buy','.5',primary,hedge) is None


@pytest.mark.parametrize('side', ['buy','sell'])
def test_waits_for_selected_mid_spread_before_pricing_maker(side):
    long = sample('99.99','100.01')
    below = sample('100.48','100.50')
    at_threshold = sample('100.49','100.51')
    policy = dict(POLICY,buffer_bps='50')
    legs = lambda short: (long,short) if side=='buy' else (short,long)

    assert price_step(policy,side,'.5',*legs(below)) is None
    assert price_step(dict(policy,wait_for_mid_spread=True),side,'.5',*legs(below)) is None
    assert price_step(policy,side,'.5',*legs(at_threshold)) is not None
    at_threshold[1].observed_at -= 4
    assert price_step(policy,side,'.5',*legs(at_threshold)) is None


def test_staged_mid_gate_only_allows_negative_spread_after_relaxation():
    policy = dict(POLICY,buffer_bps='0',staged_entry=True)
    primary = sample('99.99','100.01')
    hedge = sample('99.95','99.97')
    now = max(primary[1].observed_at,hedge[1].observed_at)
    assert price_step(policy,'buy','.5',primary,hedge,now=now,started_at=now-60) is None
    assert price_step(policy,'buy','.5',primary,hedge,now=now,started_at=now-121) is not None


def test_worker_waits_then_cancels_when_mid_spread_drops_and_hedges_partial(tmp_path, caplog):
    import asyncio
    import json
    from funding_collector.stepwise_worker import StepwiseWorker
    from tests_fc.test_stepwise_entry import venues

    primary, hedge = venues()
    primary.sample = sample('99.99','100.01')
    hedge.sample = sample('100.48','100.50',asset=2)
    policy = dict(POLICY,total_target='.5',buffer_bps='50')
    intent = dict(id='waiting-for-mid',quantity='.5',side='buy',stepwise=policy)
    canceled = set()
    original = primary.order_status

    async def cancel(client):
        canceled.add(client)
        return True

    async def status(client):
        if client in canceled:
            return dict(status='cancelled',order_id=client,filled_base='.1')
        return await original(client)

    primary.cancel_maker = cancel
    primary.order_status = status

    async def run():
        with StepwiseWorker(tmp_path,primary,hedge,snapshots=lambda:(primary.sample,hedge.sample),
                            hedge_snapshot=lambda:hedge.sample) as worker:
            worker.add(intent)
            worker.arm('ARM EXACT SCOPED ORDERS',lifetime=60)
            assert (await worker.tick(intent['id']))['status']=='WAITING'
            assert worker.entry_check['spread_bps']=='49'
            assert worker.entry_check['minimum_bps']=='50'
            assert (await worker.tick(intent['id']))['status']=='WAITING'
            assert not primary.calls and not hedge.calls
            hedge.sample = sample('100.49','100.51',asset=2)
            await worker.tick(intent['id'])
            maker, = primary.calls
            primary.partial[maker.client_id] = Decimal('.2')

            # Lower the mid spread without worsening the executable hedge bid.
            primary.sample = sample('99.99','100.03')
            await worker.tick(intent['id'])
            assert canceled=={maker.client_id} and not hedge.calls
            await worker.tick(intent['id'])
            assert [order.quantity for order in hedge.calls]==[Decimal('.1')]
            assert len(primary.calls)==1
    with caplog.at_level('INFO', logger='funding_collector.execution'):
        asyncio.run(run())
    checks = [json.loads(record.message) for record in caplog.records
              if '"entry_spread_check"' in record.message]
    assert [row['reason_code'] for row in checks] == [
        'below_threshold', 'maker_quote_ready', 'below_threshold',
    ]
    assert [Decimal(row['spread_bps']) for row in checks[:2]] == [Decimal('49'), Decimal('50')]
    assert all(row['minimum_bps']=='50' for row in checks)
def test_confirmed_fill_hedges_without_waiting_for_new_maker_book(tmp_path):
    import asyncio
    import threading
    from funding_collector.public import PublicReadUnavailable
    from funding_collector.stepwise_worker import StepwiseWorker
    from tests_fc.test_stepwise_entry import venues

    primary, hedge = venues()
    hedge_sent = threading.Event()
    original_submit = hedge.submit

    def blocked_maker_book():
        assert hedge_sent.wait(timeout=2)
        raise PublicReadUnavailable('maker public read unavailable')

    async def submit_hedge(order):
        result = await original_submit(order)
        hedge_sent.set()
        return result

    hedge.submit = submit_hedge
    policy = dict(POLICY,total_target='.5',buffer_bps='50')
    intent = dict(id='confirmed-mid-gate-fill',quantity='.5',side='buy',stepwise=policy)

    async def run():
        with StepwiseWorker(tmp_path,primary,hedge,snapshots=lambda:(primary.sample,hedge.sample),
                            primary_snapshot=blocked_maker_book,hedge_snapshot=lambda:hedge.sample) as worker:
            worker.add(intent)
            worker.arm('ARM EXACT SCOPED ORDERS',lifetime=60)
            await worker.tick(intent['id'])
            primary.done.add(primary.calls[0].client_id)
            state = await worker.tick(intent['id'])
            assert state['phase']=='HEDGE_PENDING'
            assert hedge_sent.is_set() and hedge.calls[0].quantity==Decimal('.5')
    asyncio.run(run())
