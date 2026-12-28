import asyncio
from io import BytesIO
import json
import logging
from unittest.mock import patch
from urllib.error import HTTPError, URLError

import pytest

from funding_collector.domain import Reject
from funding_collector.execution_failure import ExecutionRefusal, refusal_stage, retryable_order_read
from funding_collector.live_evedex import EvedexPrivate
from tests_fc.test_mvp_hedge_completion import Entry, TIMED


def http_error(status, label):
    return HTTPError('https://fixture.invalid', status, 'not logged', {},
                     BytesIO(json.dumps(dict(label=label)).encode()))


@pytest.mark.parametrize('error,local,code,retry', [
    (http_error(404, 'order_not_found_error'), 'ACK_ONLY', 'ack_lookup_pending', True),
    (http_error(404, 'order_not_found_error'), 'UNKNOWN', 'read_not_found', False),
    (http_error(404, 'wrong_route'), 'ACK_ONLY', 'api_refused', False),
    (http_error(401, 'unauthorized'), 'ACK_ONLY', 'api_refused', False),
    (http_error(429, 'rate_limit'), 'ACK_ONLY', 'read_rate_limited', True),
    (http_error(503, 'unavailable'), 'ACK_ONLY', 'read_server_error', True),
    (URLError(TimeoutError()), 'ACK_ONLY', 'read_timeout', True),
    (ConnectionResetError(), 'ACK_ONLY', 'read_connection', True),
])
def test_classify_actual_get_only(error, local, code, retry):
    adapter = object.__new__(EvedexPrivate)
    adapter._key = 'fixture'
    with patch('urllib.request.OpenerDirector.open', side_effect=error) as opened:
        with pytest.raises(ExecutionRefusal) as caught, refusal_stage('order_status_request'):
            adapter._read_owned_order('order/fixture', local)
        assert opened.call_args.args[0].method == 'GET'
    failure = caught.value.diagnostic
    assert failure == dict(stage='order_status_request', code=code)
    assert retryable_order_read('order_status', failure) is retry
    assert not retryable_order_read('submit', failure)


def test_ack_lookup_outage_retries_same_order_then_hedges_once(tmp_path, caplog):
    entry = Entry(tmp_path, TIMED)
    adapter = object.__new__(EvedexPrivate)
    adapter._key = 'fixture'
    reads = []

    async def status(cid):
        reads.append(cid)
        if len(reads) == 1:
            with patch('urllib.request.OpenerDirector.open', side_effect=http_error(404, 'order_not_found_error')):
                adapter._read_owned_order('order/fixture', 'ACK_ONLY')
        return await entry.maker.order_status(cid)

    entry.p.order_status = status
    caplog.set_level(logging.INFO, logger='funding_collector.execution')
    with entry.worker() as worker:
        asyncio.run(worker.tick('entry'))
        maker, = entry.p.calls
        entry.maker.record(maker, 'filled', '.1')
        waiting = asyncio.run(worker.tick('entry'))
        assert waiting['phase'] == 'PRIMARY_PENDING' and waiting['status'] == 'RUNNING'
        asyncio.run(worker.tick('entry'))
        assert reads == [maker.client_id] and not entry.h.calls
    with entry.worker() as worker:
        waiting = worker.state('entry')
        waiting['recheck_at'] = 0
        worker._save(waiting)
        asyncio.run(worker.tick('entry'))
        assert reads == [maker.client_id] * 2 and len(entry.p.calls) == len(entry.h.calls) == 1
        assert entry.h.calls[0].quantity == maker.quantity
    events = [json.loads(r.message) for r in caplog.records if '"event":"read_' in r.message]
    assert [e['event'] for e in events] == ['read_retry_scheduled', 'read_recovered']
    assert events[0]['reason_code'] == 'ack_lookup_pending' and events[0]['retry_in_seconds'] == 5


def test_write_timeout_is_never_retried_by_transport():
    adapter = object.__new__(EvedexPrivate)
    adapter._key = 'fixture'
    with patch('urllib.request.OpenerDirector.open', side_effect=TimeoutError()) as opened:
        with pytest.raises(Reject, match='EVEDEX private request unavailable'):
            adapter._request('POST', 'v2/order/limit', {})
    assert opened.call_count == 1
