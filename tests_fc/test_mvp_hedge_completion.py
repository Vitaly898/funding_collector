"""Offline execution and restart at the entry worker's durable boundaries."""
import asyncio
from contextlib import contextmanager
from decimal import Decimal as D

import pytest

from funding_collector.stepwise import INDEPENDENT
from funding_collector.stepwise_worker import StepwiseWorker, client_id
from tests_fc.test_stepwise_entry import policy, sample, venues


class Exchange:
    """Keep immutable trades separate from cumulative order status and ACKs."""

    def __init__(self, venue):
        self.venue = venue
        self.statuses = {}
        self.trades = {}
        self.cancels = []
        venue.order_status = self.order_status
        venue.fills = self.fills
        venue.cancel_maker = self.cancel
        venue.positions = self.positions
        venue.open_orders = self.open_orders

    def record(self, order, status, *quantities, reported=None):
        cid = order.client_id
        self.trades[cid] = [
            dict(id=f'{cid}:{index}', quantity=q, price=str(order.price),
                 fee='.01', fee_currency='USDC') for index, q in enumerate(quantities)
        ]
        self.statuses[cid] = dict(status=status, order_id=cid, filled_base=(
            str(sum(map(D, quantities))) if reported is None else reported))

    async def cancel(self, cid):
        self.cancels.append(cid)
        return True

    async def order_status(self, cid):
        return self.statuses.get(cid, dict(status='UNKNOWN'))

    async def fills(self, oid):
        return self.trades[oid]

    async def positions(self):
        filled = sum((D(f['quantity']) * (1 if o.side == 'buy' else -1)
                      for o in self.venue.calls for f in self.trades.get(o.client_id, [])), D(0))
        return [dict(symbol='ETH', quantity=str(filled))]

    async def open_orders(self):
        return [{} for s in self.statuses.values() if s['status'] in ('open', 'partially_filled')]


class Entry:
    def __init__(self, root, entry_policy):
        self.root = root
        self.p, self.h = venues()
        self.maker, self.hedges = Exchange(self.p), Exchange(self.h)
        self.intent = dict(id='entry', quantity=entry_policy['total_target'], side='buy', stepwise=entry_policy)
        for venue in (self.p, self.h):
            venue.authority.independent = entry_policy['mode'] == INDEPENDENT
            venue.authority.max_quantity = D(entry_policy['total_target'])

    @contextmanager
    def worker(self, checkpoint=None):
        with StepwiseWorker(self.root, self.p, self.h, snapshots=lambda: (self.p.sample, self.h.sample),
                            checkpoint=checkpoint) as worker:
            worker.add(self.intent)
            worker.arm('ARM EXACT SCOPED ORDERS', lifetime=60)
            yield worker

    async def first_hedge(self, worker):
        await worker.tick('entry')
        self.maker.record(self.p.calls[0], 'filled', '.1')
        await worker.tick('entry')
        assert len(self.h.calls) == 1


TIMED = dict(mode=INDEPENDENT, total_target='.2', per_order_step='.1', maker_timeout_seconds=60)


def test_open_lighter_limit_is_checked_again_after_30_seconds(tmp_path, monkeypatch):
    import time
    from dataclasses import replace
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from funding_collector import stepwise_worker
    entry = Entry(tmp_path, TIMED)
    entry.p.identity = entry.p.authority.identity = replace(entry.h.identity, deployment='lighter-rh-mainnet',
                                                            signer='independent-test-key')
    entry.p.order_status = AsyncMock(wraps=entry.p.order_status)
    now = time.time()
    monkeypatch.setattr(stepwise_worker, 'time', SimpleNamespace(time=lambda: now, monotonic=time.monotonic))
    async def run():
        nonlocal now
        with entry.worker() as worker:
            await worker.tick('entry')
            maker, = entry.p.calls
            entry.maker.record(maker, 'open')
            state = await worker.tick('entry')
            assert state['recheck_at'] == now + 30
            entry.maker.record(maker, 'filled', '.1')
            now += 29
            await worker.tick('entry')
            assert entry.p.order_status.await_count == 1 and not entry.h.calls
            now += 1
            entry.h.sample[1].observed_at = now
            await worker.tick('entry')
            assert entry.p.order_status.await_count == 2 and len(entry.h.calls) == 1
    asyncio.run(run())


def test_target_loss_interrupts_open_lighter_poll(tmp_path):
    from dataclasses import replace
    from unittest.mock import AsyncMock
    entry = Entry(tmp_path, dict(TIMED, entry_target_bps='20'))
    entry.p.identity = entry.p.authority.identity = replace(entry.h.identity, deployment='lighter-rh-mainnet',
                                                            signer='independent-test-key')
    entry.p.order_status = AsyncMock(wraps=entry.p.order_status)

    async def run():
        with entry.worker() as worker:
            await worker.tick('entry')
            maker, = entry.p.calls
            entry.maker.record(maker, 'open')
            state = await worker.tick('entry')
            assert state['book_watch_until'] == state['recheck_at']
            await worker.tick('entry')
            assert entry.p.order_status.await_count == 1 and not entry.maker.cancels
            entry.h.sample = sample('99', '100', asset=2)
            await worker.tick('entry')
            assert entry.maker.cancels == [maker.client_id] and not entry.h.calls
            entry.maker.record(maker, 'canceled', '.05')
            await worker.tick('entry')
            assert [order.quantity for order in entry.h.calls] == [D('.05')]
    asyncio.run(run())


def test_rate_limit_backs_off_without_resubmitting_or_hedging_unconfirmed_fills(tmp_path, monkeypatch):
    import time
    from types import SimpleNamespace
    from funding_collector import stepwise_worker
    from funding_collector.execution_failure import ExecutionRefusal
    entry = Entry(tmp_path, TIMED)
    now = time.time()
    monkeypatch.setattr(stepwise_worker, 'time', SimpleNamespace(time=lambda: now, monotonic=time.monotonic))
    reads = []
    async def limited(oid):
        reads.append(oid)
        if len(reads) <= 4:
            raise ExecutionRefusal('lighter_trade_history', 'read_rate_limited')
        return await entry.maker.fills(oid)
    entry.p.fills = limited
    async def run():
        nonlocal now
        with entry.worker() as worker:
            await worker.tick('entry')
            maker, = entry.p.calls
            entry.maker.record(maker, 'filled', '.1')
        for attempt, delay in enumerate((15, 30, 60, 60), 1):
            with entry.worker() as worker:
                state = await worker.tick('entry')
                assert state['recheck_at'] == now + delay
                now += delay - 1
                await worker.tick('entry')
                assert reads == [maker.client_id] * attempt and not entry.h.calls
                now += 1
        with entry.worker() as worker:
            entry.h.sample[1].observed_at = now
            await worker.tick('entry')
            assert len(entry.p.calls) == 1 and [o.quantity for o in entry.h.calls] == [D('.1')]
    asyncio.run(run())


@pytest.mark.parametrize('manual', [False, True])
def test_trade_read_retry_survives_restart_and_checks_positions(tmp_path, monkeypatch, manual):
    import time
    from types import SimpleNamespace
    from funding_collector import stepwise_worker
    from funding_collector.execution_failure import ExecutionRefusal
    entry = Entry(tmp_path, TIMED)
    now = time.time()
    monkeypatch.setattr(stepwise_worker, 'time', SimpleNamespace(time=lambda: now, monotonic=time.monotonic))
    reads = []
    async def delayed(oid):
        reads.append(oid)
        if len(reads) == 1:
            raise ExecutionRefusal('lighter_trade_history')
        return await entry.maker.fills(oid)
    entry.p.fills = delayed

    async def run():
        nonlocal now
        with entry.worker() as worker:
            await worker.tick('entry')
            maker, = entry.p.calls
            entry.maker.record(maker, 'filled', '.1')
            state = await worker.tick('entry')
            assert state['recheck_at'] == now + 5 and not entry.h.calls
        async def hedge_inventory():
            return [dict(symbol='ETH', quantity='-.1' if manual else '-.0001')]
        entry.h.positions = hedge_inventory
        with entry.worker() as worker:
            await worker.tick('entry')
            assert reads == [maker.client_id] and not entry.h.calls
            now += 5
            entry.h.sample[1].observed_at = now
            state = await worker.tick('entry')
            assert reads == [maker.client_id] * 2 and len(entry.p.calls) == 1
            if manual:
                for delay in (5, 10, 10):
                    assert not entry.h.calls and state['recheck_at'] == now + delay
                    now += delay
                    state = await worker.tick('entry')
                assert state['status'] == 'ATTENTION' and not entry.h.calls
            else:
                assert [o.quantity for o in entry.h.calls] == [D('.1')]
    asyncio.run(run())


@pytest.mark.parametrize('entry_policy', [TIMED, policy()])
def test_partial_maker_cancel_now_reconcile_racing_fill_before_hedge(tmp_path, entry_policy):
    entry = Entry(tmp_path, entry_policy)

    async def run():
        with entry.worker() as worker:
            await worker.tick('entry')
            maker, = entry.p.calls
            entry.maker.record(maker, 'open', '.03')
            state = await worker.tick('entry')
            assert entry.maker.cancels == [maker.client_id]
            assert not entry.h.calls and D(state['residual_base']) == D('.03')
        with entry.worker() as worker:
            await worker.tick('entry')
            assert entry.maker.cancels == [maker.client_id] and not entry.h.calls
            entry.maker.record(maker, 'canceled', '.03', '.02')
            await worker.tick('entry')
            hedge, = entry.h.calls
            assert hedge.quantity == D('.05')
            entry.hedges.record(hedge, 'filled', '.05')
            await worker.tick('entry')
            await worker.tick('entry')
            assert [o.quantity for o in entry.p.calls] == [D('.1'), D('.1')]
    asyncio.run(run())


def test_repeated_ioc_read_outage_never_sends_replacement(tmp_path, monkeypatch):
    from funding_collector import stepwise_worker
    from funding_collector.execution_failure import ExecutionRefusal
    from unittest.mock import AsyncMock
    entry = Entry(tmp_path, TIMED)
    monkeypatch.setattr(stepwise_worker, 'READ_RETRY_DELAYS', (0, 0, 0))
    async def run():
        with entry.worker() as worker:
            await entry.first_hedge(worker)
            hedge, = entry.h.calls
            entry.hedges.record(hedge, 'filled', '.1')
            entry.h.fills = AsyncMock(side_effect=ExecutionRefusal('lighter_trade_history', 'read_timeout'))
            for _ in range(6):
                state = await worker.tick('entry')
                assert state['phase'] == 'HEDGE_PENDING' and state['status'] != 'ATTENTION'
            assert [call.args for call in entry.h.fills.await_args_list] == [(hedge.client_id,)] * 6
            entry.h.fills = entry.hedges.fills
            state = await worker.tick('entry')
            assert state['phase'] == 'BASELINE' and D(state['residual_base']) == 0
            assert entry.h.calls == [hedge] and len(entry.p.calls) == 1
    asyncio.run(run())


@pytest.mark.parametrize('mode', [dict(entry_target_bps='0', exit_target_bps='0'), dict(pricing_rule='POINTS_V1')])
def test_entry_waits_for_both_positions_before_advancing(tmp_path, monkeypatch, mode):
    from funding_collector import stepwise_worker
    from unittest.mock import AsyncMock
    entry = Entry(tmp_path, dict(TIMED, **mode))
    monkeypatch.setattr(stepwise_worker, 'READ_RETRY_DELAYS', (0, 0, 0))
    async def run():
        with entry.worker() as worker:
            await entry.first_hedge(worker)
            hedge, = entry.h.calls
            entry.hedges.record(hedge, 'filled', '.1')
            entry.h.positions = AsyncMock(side_effect=[
                TimeoutError(), [dict(symbol='ETH', quantity='-.05')], [dict(symbol='ETH', quantity='-.1')]])
            for event in ('position_read_retry', 'hedge_positions_rechecking'):
                state = await worker.tick('entry')
                assert state['journal'][-1]['event'] == event
                assert len(entry.p.calls) == len(entry.h.calls) == 1
            state = await worker.tick('entry')
            assert state['phase'] == 'BASELINE'
            await worker.tick('entry')
            assert len(entry.p.calls) == 2 and len(entry.h.calls) == 1
    asyncio.run(run())


@pytest.mark.parametrize('entry_policy', [TIMED, dict(policy(), total_target='.4')])
def test_terminal_partial_zero_and_full_attempts_conserve_fills_across_restart(tmp_path, entry_policy):
    entry = Entry(tmp_path, entry_policy)

    async def run():
        with entry.worker() as worker:
            await entry.first_hedge(worker)
            entry.hedges.record(entry.h.calls[0], 'canceled', '.06')
            entry.h.sample = sample('97', '98', asset=2)
            state = await worker.tick('entry')
            assert [o.quantity for o in entry.h.calls] == [D('.1'), D('.04')]
            assert entry.h.calls[1].reference_price == D('97.5')
            assert D(state['residual_base']) == D('.04') and len(entry.p.calls) == 1
        with entry.worker() as worker:
            entry.hedges.record(entry.h.calls[1], 'expired')
            entry.h.sample = sample('96', '97', asset=2)
            await worker.tick('entry')
            orders = entry.h.calls
            assert len(orders) == 3 and orders[2].quantity == D('.04')
            assert orders[2].reference_price == D('96.5')
            assert [o.client_id for o in orders] == [
                client_id(worker.scope, 'entry', 0, role) for role in ('hedge', 'hedge:1', 'hedge:2')]
            entry.hedges.record(orders[2], 'filled', '.04')
            state = await worker.tick('entry')
            assert state['phase'] == 'BASELINE' and D(state['residual_base']) == 0
            attempts = worker.state('entry')['children'][0]['hedge_attempts']
            assert [(a['client_id'], D(a['quantity']), D(a['price'])) for a in attempts] == [
                (o.client_id, o.quantity, o.price) for o in orders]
            assert [a['last_status'] for a in attempts] == ['canceled', 'expired', 'filled']
            assert [a['fills'] for a in attempts] == [entry.hedges.trades[o.client_id] for o in orders]
            assert len(state['fills']['hedge']) == 2 and D(state['hedge_filled']) == D('.1')
            entry.h.sample = sample('102', '103', asset=2)
            await worker.tick('entry')
            assert len(entry.p.calls) == 2
    asyncio.run(run())


def test_unknown_ack_and_lookup_reconcile_same_id_on_restart(tmp_path):
    entry = Entry(tmp_path, TIMED)
    original = entry.h.submit

    async def lost_ack(order):
        await original(order)
        return dict(status='UNKNOWN')
    entry.h.submit = lost_ack

    async def run():
        with entry.worker() as worker:
            await entry.first_hedge(worker)
            assert worker.state('entry')['status'] == 'RUNNING'
        with entry.worker() as worker:
            for _ in range(2):
                state = await worker.tick('entry')
                assert state['status'] == 'RUNNING' and state['phase'] == 'HEDGE_PENDING'
                assert len(entry.h.calls) == 1
            hedge = entry.h.calls[0]
            entry.hedges.record(hedge, 'partially_filled', '.06')
            await worker.tick('entry')
            assert len(entry.h.calls) == 1
            entry.hedges.record(hedge, 'canceled', '.06')
            await worker.tick('entry')
            assert [o.quantity for o in entry.h.calls] == [D('.1'), D('.04')]
    asyncio.run(run())


def test_fixed_grant_counts_original_reserved_notional_before_residual_submit(tmp_path):
    entry = Entry(tmp_path, policy())
    entry.h.authority.max_notional = D('14')  # .1 * 102 reserved; .04 * 102 no longer fits

    async def run():
        with entry.worker() as worker:
            await entry.first_hedge(worker)
            entry.hedges.record(entry.h.calls[0], 'canceled', '.06')
            state = await worker.tick('entry')
            assert len(entry.h.calls) == 1
            assert state['status'] == 'ATTENTION' and D(state['residual_base']) == D('.04')
            assert state['failure']['code'] == 'budget_refused'
    asyncio.run(run())


@pytest.mark.parametrize('stage', ['HEDGE_FILLS_SAVED', 'HEDGE_PENDING', 'HEDGE_SENT'])
def test_restart_on_residual_write_boundaries(tmp_path, stage):
    entry = Entry(tmp_path, TIMED)
    armed = False

    def crash(at):
        if armed and at == stage:
            raise SystemExit

    async def run():
        nonlocal armed
        with entry.worker(crash) as worker:
            await entry.first_hedge(worker)
            entry.hedges.record(entry.h.calls[0], 'canceled', '.06')
            armed = True
            with pytest.raises(SystemExit):
                await worker.tick('entry')
        with entry.worker() as worker:
            await worker.tick('entry')
            await worker.tick('entry')
            if stage == 'HEDGE_PENDING':  # reserved locally; delivery unknown
                assert len(entry.h.calls) == 1
                assert D(worker.state('entry')['residual_base']) == D('.04')
            else:
                assert [o.quantity for o in entry.h.calls] == [D('.1'), D('.04')]
                entry.hedges.record(entry.h.calls[1], 'filled', '.04')
                assert D((await worker.tick('entry'))['residual_base']) == 0
            assert len(entry.p.calls) == 1
    asyncio.run(run())


def test_lost_hedge_submit_response_reconciles_without_resending(tmp_path):
    entry = Entry(tmp_path, TIMED)
    original = entry.h.submit

    async def lost_response(order):
        await original(order)
        raise TimeoutError
    entry.h.submit = lost_response

    async def run():
        with entry.worker() as worker:
            await entry.first_hedge(worker)
            entry.hedges.record(entry.h.calls[0], 'filled', '.1')
            state = await worker.tick('entry')
            assert state['phase'] == 'BASELINE' and D(state['residual_base']) == 0
            assert len(entry.h.calls) == 1
    asyncio.run(run())


def test_concurrent_ticks_cannot_allocate_the_same_residual_twice(tmp_path):
    entry = Entry(tmp_path, TIMED)
    original = entry.h.order_status

    async def during_read(cid):
        await asyncio.sleep(0)
        return await original(cid)
    entry.h.order_status = during_read

    async def run():
        with entry.worker() as worker:
            await entry.first_hedge(worker)
            entry.hedges.record(entry.h.calls[0], 'canceled', '.06')
            await asyncio.gather(worker.tick('entry'), worker.tick('entry'))
            assert [o.quantity for o in entry.h.calls] == [D('.1'), D('.04')]
            assert len(entry.p.calls) == 1
    asyncio.run(run())


@pytest.mark.parametrize('bad_evidence', ['mismatch', 'open', 'unrecognized', 'changed_oid'])
def test_unsettled_outcome_cannot_authorize_residual(tmp_path, bad_evidence):
    entry = Entry(tmp_path, TIMED)

    async def run():
        with entry.worker() as worker:
            await entry.first_hedge(worker)
            hedge = entry.h.calls[0]
            entry.hedges.record(hedge, 'open', '.06')
            await worker.tick('entry')
            status = entry.hedges.statuses[hedge.client_id]
            if bad_evidence == 'mismatch':
                status.update(status='canceled', filled_base='.07')
            elif bad_evidence == 'unrecognized':
                status.update(status='canceled-risk')
            elif bad_evidence == 'changed_oid':
                status.update(status='canceled', order_id='other')
            state = await worker.tick('entry')
            assert state['phase'] == 'HEDGE_PENDING'
            if bad_evidence in ('unrecognized', 'changed_oid'):
                assert state['status'] == 'ATTENTION'
            if bad_evidence == 'unrecognized':
                assert state['journal'][-1]['event'] == 'hedge_terminal_unverified'
            if bad_evidence == 'mismatch':
                assert state['status'] == 'RUNNING'
            assert D(state['residual_base']) == D('.04')
            assert len(entry.p.calls) == len(entry.h.calls) == 1
    asyncio.run(run())


@pytest.mark.parametrize('problem', ['dust', 'stale', 'unavailable', 'duplicate_fill', 'duplicate_order_id'])
def test_invalid_residual_preserves_verified_exposure_without_new_order(tmp_path, problem):
    entry = Entry(tmp_path, TIMED)

    async def run():
        with entry.worker() as worker:
            await entry.first_hedge(worker)
            first = entry.h.calls[0]
            filled = '.095' if problem == 'dust' else '.06'
            entry.hedges.record(first, 'expired', filled)
            if problem == 'stale':
                entry.h.sample[1].observed_at -= 4
            if problem == 'unavailable':
                from funding_collector.public import PublicReadUnavailable
                def offline():
                    raise PublicReadUnavailable('no book')
                worker.hedge_snapshot = offline
            state = await worker.tick('entry')
            if problem in ('duplicate_fill', 'duplicate_order_id'):
                second = entry.h.calls[1]
                entry.hedges.record(second, 'filled', '.04')
                if problem == 'duplicate_fill':
                    entry.hedges.trades[second.client_id][0]['id'] = entry.hedges.trades[first.client_id][0]['id']
                else:
                    entry.hedges.record(first, 'expired')  # two IDs resolve to the same zero outcome
                    entry.hedges.statuses[second.client_id] = entry.hedges.statuses[first.client_id]
                state = await worker.tick('entry')
            if problem in ('stale', 'unavailable'):
                assert state['status'] == 'RUNNING'
                assert state['journal'][-1]['event'] == 'hedge_book_retry'
                assert len(entry.h.calls) == 1 and D(state['residual_base']) == D('.04')
                entry.h.sample = sample('99', '100', asset=2)
                worker.hedge_snapshot = lambda: entry.h.sample
                state['recheck_at'] = 0
                worker._save(state)
                await worker.tick('entry')
                assert len(entry.p.calls) == 1
                assert [o.quantity for o in entry.h.calls] == [D('.1'), D('.04')]
                return
            assert state['status'] == 'ATTENTION'
            assert D(state['residual_base']) == D('.1') - D(filled)
            assert len(entry.h.calls) == (2 if problem.startswith('duplicate') else 1)
            assert len(entry.p.calls) == 1
    asyncio.run(run())


def test_trade_reused_across_steps_never_enters_durable_child_or_aggregate(tmp_path):
    entry = Entry(tmp_path, TIMED)

    async def run():
        with entry.worker() as worker:
            await entry.first_hedge(worker)
            first = entry.h.calls[0]
            entry.hedges.record(first, 'filled', '.1')
            await worker.tick('entry')
            await worker.tick('entry')
            entry.maker.record(entry.p.calls[1], 'filled', '.1')
            await worker.tick('entry')
            second = entry.h.calls[1]
            entry.hedges.record(second, 'filled', '.1')
            entry.hedges.trades[second.client_id][0]['id'] = entry.hedges.trades[first.client_id][0]['id']
            state = await worker.tick('entry')
            assert state['status'] == 'ATTENTION'
            assert D(state['hedge_filled']) == D('.1')
            child = worker.state('entry')['children'][-1]
            assert not child['fills']['hedge'] and not child['hedge_attempts'][0]['fills']
    asyncio.run(run())


def test_prior_v2_pending_ioc_is_reconciled_as_first_attempt(tmp_path):
    entry = Entry(tmp_path, TIMED)

    async def run():
        with entry.worker() as worker:
            await entry.first_hedge(worker)
            legacy = worker.state('entry')
            child = legacy['children'][0]
            child.pop('hedge_attempts')
            order = child['orders']['hedge']
            child['orders']['hedge'] = dict(client_id=order['client_id'], status='ACK_ONLY')
            worker._save(legacy)
        with entry.worker() as worker:
            entry.hedges.record(entry.h.calls[0], 'expired', '.06')
            state = await worker.tick('entry')
            attempts = state['children'][0]['hedge_attempts']
            assert [a['client_id'] for a in attempts] == [o.client_id for o in entry.h.calls]
            assert [D(a['quantity']) for a in attempts] == [D('.1'), D('.04')]
    asyncio.run(run())


def test_full_maker_trades_disagreeing_with_authoritative_total_do_not_authorize_hedge(tmp_path):
    entry = Entry(tmp_path, TIMED)

    async def run():
        with entry.worker() as worker:
            await worker.tick('entry')
            entry.maker.record(entry.p.calls[0], 'filled', '.1', reported='.05')
            state = await worker.tick('entry')
            assert state['status'] == 'ATTENTION' and not entry.h.calls
    asyncio.run(run())


@pytest.mark.parametrize('lost_cancel_response', [False, True])
def test_cancel_lookup_gap_then_delayed_final_trade_blocks_hedge_until_conserved(tmp_path, lost_cancel_response):
    entry = Entry(tmp_path, TIMED)
    if lost_cancel_response:
        async def lost_response(cid):
            await entry.maker.cancel(cid)
            raise TimeoutError
        entry.p.cancel_maker = lost_response

    async def run():
        with entry.worker() as worker:
            await worker.tick('entry')
            maker = entry.p.calls[0]
            entry.maker.record(maker, 'open', '.03')
            await worker.tick('entry')
            entry.maker.statuses[maker.client_id] = dict(status='UNKNOWN')
            await worker.tick('entry')
            entry.maker.record(maker, 'canceled', '.03', reported='.05')
            state = await worker.tick('entry')
            assert state['status'] == 'RUNNING' and not entry.h.calls
        with entry.worker() as worker:
            entry.maker.record(maker, 'canceled', '.03', '.02')
            await worker.tick('entry')
            assert [o.quantity for o in entry.h.calls] == [D('.05')]
            assert entry.maker.cancels == [maker.client_id]
    asyncio.run(run())
