"""Offline local observation boundaries; the fixtures do not supply venue fill time."""
import asyncio
import json
import sys
import time
from decimal import Decimal

import pytest

from funding_collector import stepwise_worker
from funding_collector.live_web_service import LiveService
from tests_fc.test_execution_refusal_ack import rpc_session
from tests_fc.test_mvp_hedge_completion import Entry, TIMED


@pytest.mark.parametrize('explicit_receipts', [True, False])
def test_timing_survives_partial_fill_restart_and_ignores_freshness_clock(tmp_path, monkeypatch, explicit_receipts):
    elapsed = 0
    epoch = 1_700_000_000
    monkeypatch.setattr(time, 'time', lambda: epoch + elapsed / 1000)
    monkeypatch.setattr(time, 'monotonic_ns', lambda: elapsed * 1_000_000)
    entry = Entry(tmp_path, TIMED)
    for venue, age in ((entry.p, 60), (entry.h, 20)):
        venue.sample[1].observed_at = epoch - 1
        if explicit_receipts:
            venue.sample[2].update(received_at=epoch - age / 1000, source='ws' if venue is entry.p else 'rest')

    price = stepwise_worker.price_step
    def price_step(*args, **kwargs):
        nonlocal elapsed
        elapsed += 10
        return price(*args, **kwargs)
    monkeypatch.setattr(stepwise_worker, 'price_step', price_step)

    async def verify(worker):
        nonlocal elapsed
        elapsed += 5
    monkeypatch.setattr(stepwise_worker.StepwiseWorker, '_verify_account_fees', verify)
    submit = entry.p.submit
    async def submit_maker(order):
        nonlocal elapsed
        elapsed += 40
        entry.p.last_signer_book_check = (order.client_id, 18)
        return await submit(order)
    entry.p.submit = submit_maker
    hedge_submit = entry.h.submit
    async def submit_hedge(order):
        nonlocal elapsed
        book_ms = 7 if not entry.h.calls else 12
        entry.h.last_signer_book_check = (order.client_id, book_ms)
        elapsed += book_ms
        return await hedge_submit(order)
    entry.h.submit = submit_hedge

    async def run():
        nonlocal elapsed
        with entry.worker() as worker:
            await worker.tick('entry')
            def projected():
                return LiveService._project(worker.state('entry'), loaded=True)['execution_timing']
            timing = projected()
            assert timing['step'] == 0
            assert timing['receipt_basis'] == ('latest_book_receipt' if explicit_receipts else 'worker_snapshot_return')
            assert timing['book_sources'] == (['ws', 'rest'] if explicit_receipts else [None, None])
            assert timing['receipt_to_signal_ms'] == (30 if explicit_receipts else 10)
            assert timing['signal_to_submit_ms'] == 5
            assert timing['submit_to_ack_ms'] == 40
            assert timing['maker_signer_book_checks_ms'] == 18
            assert timing['first_fill_observed_to_hedge_fill_observed_ms'] is None
            elapsed = 100
            maker, = entry.p.calls
            entry.maker.record(maker, 'open', '.03')
            await worker.tick('entry')
        with entry.worker() as worker:
            elapsed = 280
            entry.maker.record(maker, 'canceled', '.03', '.02')
            await worker.tick('entry')
            timing = projected()
            assert timing['first_fill_observed_to_hedge_submit_ms'] == 185
            assert timing['first_fill_observed_to_hedge_fill_observed_ms'] is None
            elapsed = 350
            entry.hedges.record(entry.h.calls[0], 'expired')
            await worker.tick('entry')
            elapsed = 400
            entry.hedges.record(entry.h.calls[1], 'canceled', '.02')
            await worker.tick('entry')
            assert projected()['first_fill_observed_to_full_hedge_observed_ms'] is None
            elapsed = 475
            entry.hedges.record(entry.h.calls[2], 'filled', '.03')
            await worker.tick('entry')
            timing = projected()
            assert timing['first_fill_observed_to_hedge_submit_ms'] == 185
            assert timing['first_fill_observed_to_hedge_fill_observed_ms'] == 300
            assert timing['first_fill_observed_to_full_hedge_observed_ms'] == 375
            assert timing['first_hedge_signer_book_checks_ms'] == 7
            assert worker.state('entry')['last_hedge_measurement']['fill_to_fill_ms'] is None
    asyncio.run(run())


def test_unknown_submission_has_no_ack_sample(tmp_path):
    entry = Entry(tmp_path, TIMED)
    async def unknown(order):
        return dict(status='UNKNOWN')
    entry.p.submit = unknown
    with entry.worker() as worker:
        state = asyncio.run(worker.tick('entry'))
        assert LiveService._project(state)['execution_timing']['submit_to_ack_ms'] is None


def test_signer_duration_belongs_to_single_submit_and_is_separate_from_ack():
    ack = dict(status='ACK_ONLY', filled_base=None)
    session = rpc_session(ack)
    response = dict(ok=True, result=ack, signer_book_checks_ms=18)
    session._conn.recv_bytes = lambda limit: json.dumps(response).encode()
    assert session._rpc('submit', {'client_id': 'first'}) == ack
    assert session.last_signer_book_check == ('first', 18)
    del response['signer_book_checks_ms']
    assert session._rpc('submit', {'client_id': 'second'}) == ack
    assert session.last_signer_book_check is None


@pytest.mark.parametrize('bad_duration', [-1, True, 2**31, '18'])
def test_invalid_signer_duration_is_not_forwarded(bad_duration):
    from funding_collector.domain import Reject
    ack = dict(status='ACK_ONLY', filled_base=None)
    session = rpc_session(ack)
    response = dict(ok=True, result=ack, signer_book_checks_ms=bad_duration)
    session._conn.recv_bytes = lambda limit: json.dumps(response).encode()
    with pytest.raises(Reject):
        session._rpc('submit', {'client_id': 'maker'})
    assert session.last_signer_book_check is None


def timed_factory(spec, secret):
    from tests_fc.test_signer_session import dummy_factory
    venue, snapshot = dummy_factory(spec, secret)
    elapsed_ns = 0
    time.monotonic_ns = lambda: elapsed_ns  # isolated child
    def book_read():
        nonlocal elapsed_ns
        elapsed_ns += 18_000_000
        return snapshot()
    submit = venue.submit
    async def place(order):
        nonlocal elapsed_ns
        elapsed_ns += 41_000_000
        return await submit(order)
    venue.submit = place
    return venue, book_read


@pytest.mark.skipif(sys.platform != 'linux', reason='signer child requires Linux prctl')
def test_spawned_signer_book_check_omits_adapter_submit_time(tmp_path):
    from funding_collector.live import Order
    from funding_collector.signer_session import SignerSession, ACK
    from tests_fc.test_signer_session import SessionTests, PASSWORD
    helper = SessionTests()
    vault, identity = helper.vault(tmp_path)
    with SignerSession(vault, helper.spec(tmp_path, identity), factory=timed_factory) as session:
        session.unlock(PASSWORD, confirmation=ACK, lifetime=30)
        order = Order('0x'+'ab'*16, 'buy', Decimal('.02'), Decimal('3000'), Decimal('3000'), 'LIMIT')
        assert asyncio.run(session.submit(order))['status'] == 'ACK_ONLY'
        assert session.last_signer_book_check == (order.client_id, 18)
