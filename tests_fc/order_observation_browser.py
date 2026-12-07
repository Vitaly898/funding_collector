"""Local synthetic post-ACK read failure through spawned RPC, HTTP and real UI."""
import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from playwright.sync_api import expect
from tests_fc import connections_list_browser as harness
from tests_fc.test_order_observation_diagnostics import observation_factory, fills_observation_factory, CANARY
from tests_fc.test_signer_session import SessionTests, PASSWORD, dummy_factory, DUMMY
from tests_fc.test_stepwise_entry import venues, policy, sample
from funding_collector.signer_session import SignerSession
from funding_collector.stepwise_worker import StepwiseWorker
from funding_collector.live_web_service import LiveService


def run(page, out, server, root):
    checks=[]
    for method, stage in [('order_status','order_status_request'),('fills','fills_request')]:
        def build_state():
            directory=root/('post-ack-'+method)
            helper=SessionTests();vault,identity=helper.vault(directory)
            spec=replace(helper.spec(directory,identity),max_quantity='1',max_notional='10000')
            factory=observation_factory if method=='order_status' else fills_observation_factory
            with SignerSession(vault,spec,factory=factory) as session:
                session.unlock(PASSWORD,confirmation='ARM EXACT SCOPED ORDERS',lifetime=30)
                _,snapshot=dummy_factory(spec,DUMMY)
                hedge,_=venues();hedge.sample=sample('3010','3012')
                with StepwiseWorker(directory/'worker',session,hedge,
                                    snapshots=lambda:(snapshot(),hedge.sample)) as worker:
                    ident='synthetic-post-ack-'+method
                    worker.add(dict(id=ident,quantity='.2',side='buy',stepwise=policy()))
                    worker.arm('ARM EXACT SCOPED ORDERS',lifetime=30)
                    initial=asyncio.run(worker.tick(ident))
                    assert initial['status']=='RUNNING'
                    assert initial['children'][-1]['orders']['primary']['status']=='ACK_ONLY'
                    state=asyncio.run(worker.tick(ident))
                    assert state['status']=='ATTENTION'
                    assert any(e['event']=='primary_ack_not_fill' for e in state['journal'])
                    assert not session.alive and not hedge.calls
                    projected=LiveService._project(worker.state(ident))
                    assert CANARY not in json.dumps(projected)
                    return projected
        with ThreadPoolExecutor(max_workers=1) as pool:
            server.service._state=pool.submit(build_state).result(timeout=40)
        expected=dict(stage=stage,code='unclassified')
        for reload in range(2):
            page.reload();expect(page.locator('#workspace')).to_be_visible()
            page.locator('#tab-diagnostics').click()
            page.locator('#execution-diagnostics summary').click()
            expect(page.locator('#raw-state')).to_contain_text(stage)
            raw=json.loads(page.locator('#raw-state').inner_text())
            assert raw['failure']==expected and raw['phase']=='PRIMARY_PENDING'
            assert raw['status']=='ATTENTION' and raw['fills']=={'primary':[],'hedge':[]}
            assert raw['journal'][-1]['event']=='failure_requires_attention'
            assert CANARY not in page.content()
            assert not any(page.locator('input[type=password]').evaluate_all('(es)=>es.map(e=>e.value)'))
        page.evaluate("() => {let e=document.createElement('div');e.textContent='LOCAL QA · SYNTHETIC READ FAILURE · NO REAL ORDERS';e.style='position:fixed;top:0;left:0;z-index:2147483647;background:#f4d284;color:#101010;padding:4px 8px;font:12px monospace';document.body.append(e);}")
        page.screenshot(path=str(out/('post-ack-'+method+'.png')))
        checks.append('ACK → '+method+' failure → spawned RPC → SQLite ATTENTION → authenticated HTTP/technical UI/reload; no hedge/resubmit/secrets')
    return checks


harness.run=run
if __name__=='__main__':harness.main()
