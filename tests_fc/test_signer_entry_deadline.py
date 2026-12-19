"""Deadline at the last signer guard, using synthetic clocks and offline SDKs."""
import asyncio
import json
import sqlite3
import sys
import time
from pathlib import Path
from unittest.mock import Mock

import pytest

from funding_collector import signer_session
from funding_collector.domain import Reject
from funding_collector.stepwise import INDEPENDENT, UnsentMakerQuoteMoved
from tests_fc import test_stepwise_sequence_proof as sequence

pytestmark = pytest.mark.skipif(sys.platform != 'linux', reason='signer child requires Linux prctl')


def deadline_factory(spec, secret):
    bridge, snapshot = sequence.staged_factory(spec, secret)
    if spec.stepwise['role'] == 'primary':
        # Cross the boundary after fresh books, proof replay and authority check
        # inside BEGIN IMMEDIATE. No sleep or dependency on host clock precision.
        check = bridge.authority.check
        clock = Mock(wraps=time)
        signer_session.time = clock
        marker = Path(spec.journal).parent/'clock-at-deadline'

        def checked(*args):
            check(*args)
            if bridge.ledger.db.in_transaction and marker.exists():
                clock.time.side_effect = lambda: float(marker.read_text())
            elif not bridge.ledger.db.in_transaction:
                clock.time.side_effect = time.time
        bridge.authority.check = checked
        post = bridge.exchange.post

        def exchange(route, payload):
            if payload['action']['type'] == 'cancelByCloid':
                assert payload['signature']
                assert len(payload['action']['cancels']) == 1
                return dict(status='ok')
            return post(route, payload)
        bridge.exchange.post = exchange
    return bridge, snapshot


@pytest.fixture
def rpc(tmp_path, monkeypatch):
    configuration = sequence.configuration

    def timed(*args):
        raw, keys = configuration(*args)
        raw['intent']['stepwise'] = dict(mode=INDEPENDENT, total_target='.04', per_order_step='.02',
                                         maker_timeout_seconds=60)
        return raw, keys

    monkeypatch.setattr(sequence, 'configuration', timed)
    # Harness selects this factory in the parent; spawn imports it by name in the child.
    monkeypatch.setattr(sequence, 'staged_factory', deadline_factory)
    harness = sequence.Harness(tmp_path)
    try:
        yield harness
    finally:
        harness.close()


def prepared(rpc, deadline, **changes):
    root = rpc.root/'worker'
    root.mkdir(exist_ok=True)
    pending = dict(client_id=rpc.order(0).client_id, status='PENDING')
    state = dict(intent=rpc.config.intent, scope=rpc.config.specs[0].stepwise['scope'],
                 status='RUNNING', phase='PRIMARY_PENDING', children=[dict(orders=dict(primary=pending))],
                 entry_deadline=deadline, entry_attempt=1)
    state.update(changes)
    with sqlite3.connect(root/'orders.sqlite3') as db:
        db.execute('CREATE TABLE IF NOT EXISTS tasks (id TEXT PRIMARY KEY, data TEXT NOT NULL)')
        db.execute('INSERT OR REPLACE INTO tasks VALUES (?,?)', (rpc.config.intent['id'], json.dumps(state)))


def test_deadline_crossed_under_reservation_is_proven_unsent_and_hedge_remains_available(rpc):
    deadline = int(time.time()) + 600
    prepared(rpc, deadline)
    (rpc.root/'clock-at-deadline').write_text(str(deadline))
    with pytest.raises(UnsentMakerQuoteMoved):
        rpc.submit(0)
    assert rpc.snapshot() == ([0, 0], '')

    # Only a renewed, committed attempt can admit the maker. Once reserved,
    # crossing its new deadline cannot turn a duplicate back into "unsent".
    (rpc.root/'clock-at-deadline').unlink()
    prepared(rpc, deadline + 3600, entry_attempt=2)
    assert rpc.submit(0)['status'] == 'ACK_ONLY'
    prepared(rpc, 1, entry_attempt=2)
    assert rpc.submit(0)['status'] == 'UNKNOWN'
    rpc.stage(0, 'open', '0')
    rpc.reconcile(0)
    assert asyncio.run(rpc.sessions[0].cancel_maker(rpc.order(0).client_id))
    rpc.stage(0)
    rpc.reconcile(0)
    assert rpc.submit(1)['status'] == 'ACK_ONLY'
    assert rpc.snapshot()[0] == [1, 1]


@pytest.mark.parametrize('bad_state', [None, dict(entry_deadline=None), dict(entry_attempt=True),
                                       dict(children=[]), dict(phase='BASELINE')])
def test_timed_signer_without_valid_prepared_attempt_fails_closed(rpc, bad_state):
    if bad_state is not None:
        prepared(rpc, time.time()+3600, **bad_state)
    with pytest.raises(Reject) as refused:
        rpc.submit(0)
    assert not isinstance(refused.value, UnsentMakerQuoteMoved)
    assert rpc.snapshot() == ([0, 0], '')
