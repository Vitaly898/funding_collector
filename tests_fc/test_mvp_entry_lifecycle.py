"""One wall-clock deadline per entry attempt; every venue action is a fake."""
import asyncio
import time
from copy import deepcopy
from decimal import Decimal

import pytest

from funding_collector import stepwise
from funding_collector.domain import Reject
from tests_fc.test_mvp_hedge_completion import Entry, TIMED
from tests_fc.test_stepwise_entry import policy, sample


@pytest.fixture
def clock(monkeypatch):
    wall = [10_000.]
    monkeypatch.setattr(time, 'time', lambda: wall[0])
    return wall


def tick(worker):
    return asyncio.run(worker.tick('entry'))


def books(entry, *, favorable=True):
    entry.p.sample = sample()
    entry.h.sample = (sample('102', '103', asset=2) if favorable
                      else sample('98', '99', asset=2))


def paused(state):
    assert (state['status'], state['phase']) == ('ENTRY_PAUSED', 'BASELINE')
    assert Decimal(state['primary_filled']) == Decimal(state['hedge_filled'])
    assert Decimal(state['residual_base']) == 0


def test_open_ended_target_enters_after_a_day_without_restarting_the_clock(tmp_path, clock):
    entry = Entry(tmp_path, dict(TIMED, entry_target_bps='20', wait_until_stopped=True))
    with entry.worker() as worker:
        books(entry, favorable=False)
        assert tick(worker)['status'] == 'WAITING'
    clock[0] += 86401
    with entry.worker() as worker:
        books(entry, favorable=False)
        state = tick(worker)
        assert state['status'] == 'WAITING' and state['entry_deadline'] is None
        assert not entry.p.calls
        books(entry)
        assert tick(worker)['phase'] == 'PRIMARY_PENDING'
        assert len(entry.p.calls) == 1


def test_one_attempt_covers_wait_reprice_hedged_step_and_restart(tmp_path, clock):
    entry = Entry(tmp_path, TIMED)
    with entry.worker() as worker:
        deadline = clock[0] + 3600
        initial = worker.state('entry')
        assert (initial['entry_deadline'], initial['entry_attempt']) == (deadline, 1)
        books(entry, favorable=False)
        assert tick(worker)['status'] == 'WAITING'
        clock[0] += 300
        books(entry)
        tick(worker)
        maker, = entry.p.calls
        entry.maker.record(maker, 'open')
        tick(worker)
        clock[0] += 61
        tick(worker)
        assert entry.maker.cancels == [maker.client_id]
        entry.maker.record(maker, 'canceled')
        assert tick(worker)['entry_deadline'] == deadline
        books(entry)
        tick(worker)
        entry.maker.record(entry.p.calls[1], 'filled', '.1')
        tick(worker)
        entry.hedges.record(entry.h.calls[0], 'filled', '.1')
        assert tick(worker)['entry_deadline'] == deadline
    with entry.worker() as worker:
        clock[0] = deadline
        books(entry)
        state = tick(worker)
        paused(state)
        assert (state['entry_deadline'], state['entry_attempt']) == (deadline, 1)
        assert state['intent']['quantity'] == '.2'
        assert len(entry.p.calls) == 2
        assert tick(worker) == state
        with pytest.raises(Reject):
            stepwise.apply_entry_decision(state, 'finish', 1, now=clock[0])
        stepwise.apply_entry_decision(state, 'accept', 1, now=clock[0])
        assert (state['status'], state['phase']) == ('COMPLETED_CONFIRMED', 'COMPLETE')
        assert Decimal(state['accepted_quantity']) == Decimal('.1')
        assert state['intent'] == entry.intent
        assert Decimal(state['fees_usdc']) == Decimal('.02')


def test_continue_once_new_hour_then_finish_empty(tmp_path, clock):
    entry = Entry(tmp_path, TIMED)
    with entry.worker() as worker:
        clock[0] += 3600
        state = tick(worker)
        paused(state)
        before = deepcopy(state)
        for action, attempt in [('accept', 1), ('finish', True), ('continue', 0), ('other', 1)]:
            with pytest.raises(Reject):
                stepwise.apply_entry_decision(state, action, attempt, now=clock[0])
            assert state == before
        clock[0] += 10
        stepwise.apply_entry_decision(state, 'continue', 1, now=clock[0])
        assert state['entry_attempt'] == 2 and state['entry_deadline'] == clock[0] + 3600
        with pytest.raises(Reject):
            stepwise.apply_entry_decision(state, 'continue', 1, now=clock[0]+5)
        worker._save(state)
    with entry.worker() as worker:
        books(entry, favorable=False)
        assert tick(worker)['status'] == 'WAITING'
        clock[0] += 3600
        state = tick(worker)
        paused(state)
        with pytest.raises(Reject):
            stepwise.apply_entry_decision(state, 'continue', 1, now=clock[0])
        stepwise.apply_entry_decision(state, 'finish', 2, now=clock[0])
        assert (state['status'], state['phase']) == ('ENTRY_FINISHED', 'COMPLETE')
        worker._save(state)
        assert tick(worker) == state and not entry.p.calls


@pytest.mark.parametrize('maker_unknown', [False, True])
def test_expiry_reconciles_exact_maker_cancel_race_and_unknown_ioc(tmp_path, clock, maker_unknown):
    entry = Entry(tmp_path, TIMED)
    if maker_unknown:
        submit = entry.p.submit

        async def lost_response(order):
            await submit(order)
            raise TimeoutError

        entry.p.submit = lost_response
    with entry.worker() as worker:
        clock[0] += 3599
        books(entry)
        tick(worker)
        maker, = entry.p.calls
        clock[0] += 1
        if maker_unknown:
            for _ in range(2):
                assert tick(worker)['phase'] == 'PRIMARY_PENDING'
                assert not entry.maker.cancels and not entry.h.calls
        entry.maker.record(maker, 'open')
        assert tick(worker)['phase'] == 'PRIMARY_PENDING'
        assert entry.maker.cancels == [maker.client_id]
        entry.maker.statuses[maker.client_id] = dict(status='UNKNOWN')
        assert tick(worker)['phase'] == 'PRIMARY_PENDING'
        entry.maker.record(maker, 'open')
        clock[0] += 65
        state = tick(worker)
        assert state['status'] == 'RUNNING' and state['phase'] == 'PRIMARY_PENDING'
        assert not entry.h.calls
        entry.maker.record(maker, 'canceled', '.02', reported='.05')
        assert tick(worker)['phase'] == 'PRIMARY_PENDING'
        assert not entry.h.calls
    with entry.worker() as worker:
        entry.maker.record(maker, 'canceled', '.02', '.03')
        books(entry, favorable=False)
        assert tick(worker)['phase'] == 'HEDGE_PENDING'
        first, = entry.h.calls
        assert first.quantity == Decimal('.05')
        for _ in range(2):
            assert tick(worker)['phase'] == 'HEDGE_PENDING'
            assert len(entry.h.calls) == 1
        entry.hedges.record(first, 'expired', '.03')
        tick(worker)
        residual = entry.h.calls[1]
        assert residual.quantity == Decimal('.02')
        entry.hedges.record(residual, 'filled', '.02')
        paused(tick(worker))
        assert len(entry.p.calls) == 1
        assert entry.maker.cancels == [maker.client_id]


@pytest.mark.parametrize('crossing', ['fee_read', 'authority_check', 'signer', 'resume_priced'])
def test_deadline_crossed_after_pricing_discards_only_known_unsent_child(tmp_path, clock, crossing):
    entry = Entry(tmp_path, TIMED)
    def checkpoint(stage):
        if crossing == 'resume_priced' and stage == 'CHILD_PRICED':
            raise SystemExit

    with entry.worker(checkpoint) as worker:
        clock[0] += 3599
        books(entry)
        async def fees():
            if crossing == 'fee_read':
                clock[0] += 1

        async def signer(order):
            clock[0] += 1
            raise stepwise.UnsentMakerQuoteMoved

        worker._verify_account_fees = fees
        if crossing == 'authority_check':
            check = entry.p.authority.check

            def slow_check(*args):
                check(*args)
                clock[0] += 1

            entry.p.authority.check = slow_check
        if crossing == 'signer':
            entry.p.submit = signer
        if crossing == 'resume_priced':
            with pytest.raises(SystemExit):
                tick(worker)
            clock[0] += 1
        else:
            paused(tick(worker))
    with entry.worker() as worker:
        state = tick(worker)
        paused(state)
        assert not state['children'] and not entry.p.calls
        assert ('write_ahead_primary' in [row['event'] for row in state['journal']]) == (crossing == 'signer')


def test_continue_partial_opens_only_remainder_with_new_client_id(tmp_path, clock):
    entry = Entry(tmp_path, dict(TIMED, total_target='.15'))
    with entry.worker() as worker:
        tick(worker)
        first, = entry.p.calls
        entry.maker.record(first, 'filled', '.1')
        tick(worker)
        entry.hedges.record(entry.h.calls[0], 'filled', '.1')
        clock[0] += 3600
        state = tick(worker)
        paused(state)
        stepwise.apply_entry_decision(state, 'continue', 1, now=clock[0])
        worker._save(state)
    with entry.worker() as worker:
        books(entry)
        state = tick(worker)
        second = entry.p.calls[1]
        assert second.quantity == Decimal('.05') and second.client_id != first.client_id
        assert state['entry_attempt'] == 2 and state['intent'] == entry.intent


@pytest.mark.parametrize(('status', 'quantity', 'event'), [
    ('canceled', '.02', 'maker_closed_verified'),
    ('filled', '.1', 'primary_confirmed_trades'),
])
def test_recovery_hedges_durable_final_maker_fills_on_lookup_gap(tmp_path, clock, status, quantity, event):
    entry = Entry(tmp_path, TIMED)
    with entry.worker() as worker:
        tick(worker)
        maker, = entry.p.calls
        entry.maker.record(maker, 'open')
        clock[0] += 3600
        tick(worker)
        entry.maker.record(maker, status, quantity)
        save = worker._save

        def crash_after_reconciliation(state, recorded=None):
            save(state, recorded)
            if recorded == event:
                raise SystemExit

        worker._save = crash_after_reconciliation
        with pytest.raises(SystemExit):
            tick(worker)
    with entry.worker() as worker:
        entry.maker.statuses[maker.client_id] = dict(status='UNKNOWN')
        books(entry)
        assert tick(worker)['phase'] == 'HEDGE_PENDING'
        hedge, = entry.h.calls
        assert hedge.quantity == Decimal(quantity)
        entry.hedges.record(hedge, 'filled', quantity)
        paused(tick(worker))


@pytest.mark.parametrize('source', ['created', 'staged_start', 'truncated', 'future'])
def test_old_active_mvp_never_gets_a_fresh_hour_on_recovery(tmp_path, clock, source):
    entry = Entry(tmp_path, TIMED)
    with entry.worker() as worker:
        state = worker.state('entry')
        state.pop('entry_attempt', None)
        state.pop('entry_deadline', None)
        if source == 'future':
            state['journal'][0]['at'] = clock[0] + 86400
        elif source != 'created':
            state['journal'] = [dict(sequence=101, event='waiting_pair_cost', at=clock[0]+3599)]
        if source == 'staged_start':
            state['entry_started_at'] = clock[0]
        worker._save(state)
    clock[0] += 3600
    with entry.worker() as worker:
        books(entry)
        state = tick(worker)
        paused(state)
        assert state['entry_attempt'] == 1 and state['entry_deadline'] <= clock[0]
        assert not entry.p.calls


def test_full_target_hedged_after_deadline_completes_normally(tmp_path, clock):
    entry = Entry(tmp_path, dict(TIMED, total_target='.1'))
    with entry.worker() as worker:
        tick(worker)
        clock[0] += 3601
        entry.maker.record(entry.p.calls[0], 'filled', '.1')
        books(entry)
        tick(worker)
        entry.hedges.record(entry.h.calls[0], 'filled', '.1')
        state = tick(worker)
        assert state['status'] == 'COMPLETED_CONFIRMED' and 'accepted_quantity' not in state


def test_fixed_grant_not_timed_out(tmp_path, clock):
    entry = Entry(tmp_path, policy())
    with entry.worker() as worker:
        clock[0] += 3601
        books(entry)
        state = tick(worker)
        assert state['phase'] == 'PRIMARY_PENDING' and len(entry.p.calls) == 1
        assert 'entry_deadline' not in state
