"""Synthetic execution only: refresh the IOC after confirmed maker fill, not at placement."""
import asyncio
from decimal import Decimal as D

import pytest

from funding_collector.stepwise_worker import StepwiseWorker
from tests_fc.test_stepwise_entry import policy, sample, venues


def directional():
    return dict(policy(), pricing_rule='DIRECTIONAL_V1', reserve_bps='0', min_entry_edge_bps='0')


def test_prefetch_overlaps_order_check_and_replaces_stale_book(tmp_path):
    import threading
    p, h = venues()
    started = threading.Event()
    reads = []
    def book():
        quote = sample('104','105',asset=2)
        if not reads:
            quote[1].observed_at -= 10
        reads.append(quote)
        started.set()
        return quote

    original = p.order_status
    async def observe(cid):
        assert await asyncio.to_thread(started.wait, 2)
        assert not h.calls
        return await original(cid)
    p.order_status = observe
    intent = dict(id='parallel-hedge', quantity='.2', side='buy', stepwise=directional())
    async def run():
        with StepwiseWorker(tmp_path,p,h,snapshots=lambda:(p.sample,h.sample),
                            hedge_snapshot=book,prefetch_hedge=True) as worker:
            worker.add(intent)
            worker.arm('ARM EXACT SCOPED ORDERS', lifetime=60)
            await worker.tick(intent['id'])
            p.done.add(p.calls[0].client_id)
            await worker.tick(intent['id'])
            assert len(reads) == 2 and len(h.calls) == 1
            assert h.calls[0].price == D('104')
    asyncio.run(run())


@pytest.mark.parametrize('side,bid,ask,expected', [('buy','98','99','98'), ('sell','104','105','105')])
def test_full_fill_hedges_same_tick_using_fresh_price_without_rechecking_entry_edge(tmp_path, side, bid, ask, expected):
    p, h = venues()
    if side == 'sell':
        h.sample = sample('98', '99', asset=2)
    intent = dict(id='fresh-hedge', quantity='.2', side=side, stepwise=directional())

    async def run():
        with StepwiseWorker(tmp_path, p, h, snapshots=lambda: (p.sample, h.sample)) as worker:
            worker.add(intent)
            worker.arm('ARM EXACT SCOPED ORDERS', lifetime=60)
            await worker.tick(intent['id'])
            assert len(p.calls) == 1 and not h.calls
            p.done.add(p.calls[0].client_id)
            # The entry advantage disappeared while the maker rested. Hedge anyway.
            h.sample = sample(bid, ask, asset=2)
            state = await worker.tick(intent['id'])
            assert state['status'] == 'RUNNING'
            assert len(h.calls) == 1
            hedge = h.calls[0]
            assert hedge.price == D(expected)
            assert hedge.reference_price == (D(bid) + D(ask)) / 2
            assert hedge.side == ('sell' if side == 'buy' else 'buy')
            assert hedge.kind == 'MARKET' and hedge.quantity == D('.1')
            assert len(p.calls) == 1
            saved = worker.state(intent['id'])['children'][0]
            assert D(saved['intent']['hedge_price']) == D(expected)
            await worker.tick(intent['id'])
            assert len(h.calls) == 1 and len(p.calls) == 1
    asyncio.run(run())


@pytest.mark.parametrize('side,bid,ask,expected', [('buy', '98', '99', '98'), ('sell', '104', '105', '105')])
def test_filled_maker_public_outage_does_not_block_fresh_hedge(tmp_path, side, bid, ask, expected):
    p, h = venues()
    reads = []
    filled = False
    def reader(spec):
        reads.append(spec)
        if spec == 'primary':
            if filled:
                raise RuntimeError('maker public unavailable after fill')
            return p.sample
        return h.sample
    def snapshots():
        return tuple(reader(spec) for spec in ('primary', 'hedge'))
    intent = dict(id='maker-public-outage', quantity='.2', side=side, stepwise=directional())
    async def run():
        nonlocal filled
        with StepwiseWorker(tmp_path, p, h, snapshots=snapshots,
                            hedge_snapshot=lambda: reader('hedge')) as worker:
            worker.add(intent); worker.arm('ARM EXACT SCOPED ORDERS', lifetime=60)
            await worker.tick(intent['id'])
            assert len(p.calls) == 1 and not h.calls
            p.done.add(p.calls[0].client_id)
            h.sample = sample(bid, ask, asset=2)
            filled = True
            reads.clear()
            state = await worker.tick(intent['id'])
            assert state['status'] == 'RUNNING'
            assert reads == ['hedge']
            assert len(h.calls) == 1 and len(p.calls) == 1
            assert h.calls[0].price == D(expected)
            assert h.calls[0].side == ('sell' if side == 'buy' else 'buy')
            assert h.calls[0].kind == 'MARKET' and h.calls[0].quantity == D('.1')
    asyncio.run(run())


def test_service_wires_hedge_only_provider_after_maker_fill(tmp_path):
    from funding_collector.live_web_service import LiveService
    from tests_fc.test_live_web_service import Session, wait_for
    from tests_fc.test_supervised import config, PASSWORD, KEYS
    sessions, reads = [], []
    outage = False
    def factory(vault, spec):
        session = Session(vault, spec); sessions.append(session); return session
    raw = config()
    primary_asset = int(raw['legs'][0]['asset_id'])
    def reader(spec):
        reads.append(spec.asset_id)
        if outage and spec.asset_id == primary_asset:
            raise RuntimeError('maker public unavailable')
        return sample('98', '98.5', asset=spec.asset_id) if outage else sample(asset=spec.asset_id)
    raw.update(version=2, poll_seconds=10,
               intent=dict(id='service-outage', quantity='.2', side='buy', stepwise=directional()))
    service = LiveService(tmp_path/'private', session_factory=factory, public_reader=reader)
    try:
        service.configure(raw)
        for n, key in enumerate(KEYS): service.setup(n, key, PASSWORD)
        service.check([PASSWORD]*2)
        service.start([PASSWORD]*2, 'ARM EXACT SCOPED ORDERS')
        p, h = sessions[-2:]
        wait_for(lambda: len(p.calls) == 1)
        outage = True
        reads.clear()
        p.fraction = D(1); p.result = 'filled'; p.wake_event.set()
        wait_for(lambda: len(h.calls) == 1 or not service.status()['running'])
        assert len(h.calls) == 1, service.status()['state']
        assert primary_asset not in reads
        assert h.calls[0].price == D('98') and h.calls[0].kind == 'MARKET'
    finally:
        service.close()


def test_partial_maker_requests_cancel_before_reading_hedge_quote(tmp_path):
    p, h = venues()
    reads = []
    canceled = []
    async def cancel(cid):
        canceled.append(cid)
    p.cancel_maker = cancel
    def snapshots():
        reads.append(True)
        return p.sample, h.sample
    intent = dict(id='partial-maker', quantity='.2', side='buy', stepwise=directional())
    async def run():
        with StepwiseWorker(tmp_path, p, h, snapshots=snapshots) as worker:
            worker.add(intent); worker.arm('ARM EXACT SCOPED ORDERS', lifetime=60)
            await worker.tick(intent['id'])
            previous = len(reads)
            p.partial[p.calls[0].client_id] = D('.5')
            state = await worker.tick(intent['id'])
            assert state['phase'] == 'PRIMARY_PENDING'
            assert D(state['primary_filled']) == D('.05')
            assert canceled == [p.calls[0].client_id]
            assert len(reads) == previous and not h.calls
    asyncio.run(run())


@pytest.mark.parametrize('bad_quote', ['stale', 'shallow', 'wrong_market', 'over_budget'])
def test_invalid_fresh_hedge_stops_without_send_or_retry(tmp_path, bad_quote):
    p, h = venues()
    intent = dict(id='unsafe-hedge', quantity='.2', side='buy', stepwise=directional())
    async def run():
        with StepwiseWorker(tmp_path, p, h, snapshots=lambda: (p.sample, h.sample)) as worker:
            worker.add(intent); worker.arm('ARM EXACT SCOPED ORDERS', lifetime=60)
            await worker.tick(intent['id'])
            p.done.add(p.calls[0].client_id)
            h.sample = sample('98', '99', asset=77 if bad_quote == 'wrong_market' else 2,
                              depth='.01' if bad_quote == 'shallow' else '10')
            if bad_quote == 'stale':
                h.sample[1].observed_at = 0
            if bad_quote == 'over_budget':
                h.authority.max_notional = D('1')
            state = await worker.tick(intent['id'])
            assert state['status'] == 'ATTENTION'
            assert D(state['primary_filled']) == D('.1') and not h.calls
            await worker.tick(intent['id'])
            assert len(p.calls) == 1 and not h.calls
    asyncio.run(run())
