"""Real loopback HTTP/UI shows a synthetic Worker refusal; no exchange I/O."""
import asyncio
import json
from playwright.sync_api import expect
from tests_fc import connections_list_browser as harness
from tests_fc.test_stepwise_entry import Venue, sample, policy
from funding_collector.live import Identity
from tests_fc.test_execution_refusal import bridge_failure, CANARY
from funding_collector.domain import Reject
from funding_collector.stepwise_worker import StepwiseWorker
from funding_collector.live_web_service import LiveService


def run(page, out, server, root):
    # Playwright's sync facade owns an event loop; keep asyncio and SQLite in
    # one dedicated worker thread instead of nesting asyncio.run in that loop.
    from concurrent.futures import ThreadPoolExecutor
    def build_state():
        primary = Venue(Identity('lighter-core-mainnet','123','synthetic-primary',4),sample())
        hedge = Venue(Identity('lighter-rh-mainnet','124','synthetic-hedge',4),sample('102','103',asset=2))
        primary.submit = bridge_failure('nonce_request', Reject(
            'Core response not successful; no inference of empty data')).submit
        with StepwiseWorker(root/'synthetic-diagnostic-worker', primary, hedge,
                            snapshots=lambda: (primary.sample, hedge.sample)) as worker:
            worker.add(dict(id='synthetic-diagnostic-ui', quantity='.2', side='buy', stepwise=policy()))
            worker.arm('ARM EXACT SCOPED ORDERS', lifetime=30)
            state = asyncio.run(worker.tick('synthetic-diagnostic-ui'))
            assert state['status'] == 'ATTENTION'
            return LiveService._project(worker.state('synthetic-diagnostic-ui'))
    with ThreadPoolExecutor(max_workers=1) as pool:
        server.service._state = pool.submit(build_state).result(timeout=10)
    page.reload()
    expect(page.locator('#workspace')).to_be_visible()
    page.locator('#tab-diagnostics').click()
    page.locator('#execution-diagnostics summary').click()
    expected = dict(stage='nonce_request', code='api_refused')
    expect(page.locator('#raw-state')).to_contain_text('nonce_request')
    raw = json.loads(page.locator('#raw-state').inner_text())
    assert raw['failure'] == expected
    assert raw['status'] == 'ATTENTION' and raw['phase'] == 'PRIMARY_PENDING'
    assert raw['journal'][-1]['event'] == 'failure_requires_attention'
    assert CANARY not in page.content()
    assert not any(page.locator('input[type=password]').evaluate_all('(es)=>es.map(e=>e.value)'))
    # Normal status refresh must preserve the safe diagnostic after reload.
    page.reload()
    expect(page.locator('#workspace')).to_be_visible()
    page.locator('#tab-diagnostics').click()
    page.locator('#execution-diagnostics summary').click()
    expect(page.locator('#raw-state')).to_contain_text('api_refused')
    assert json.loads(page.locator('#raw-state').inner_text())['failure'] == expected
    assert not server.service.status()['running']
    return ['actual synthetic Worker refusal persisted and projected through real status HTTP',
            'technical UI renders bounded stage/code without foreign exception text',
            'diagnostic survives normal UI reload; no trading action or secret input']


harness.run = run
if __name__ == '__main__':
    harness.main()
