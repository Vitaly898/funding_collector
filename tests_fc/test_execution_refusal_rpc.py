"""Offline worker → real spawned RPC → adapter refusal tracer."""
import asyncio
import json
import threading
from dataclasses import replace
from decimal import Decimal as D
from unittest.mock import Mock
from tests_fc.test_execution_refusal import bridge_failure,CANARY,offline_refusal_factory
from tests_fc.test_signer_session import SessionTests,PASSWORD,dummy_factory,DUMMY
from tests_fc.test_stepwise_entry import Venue,sample,policy
from funding_collector.live import Identity,Order
from funding_collector.signer_session import SignerSession
from funding_collector.stepwise_worker import StepwiseWorker


def test_reserved_native_failure_remains_unknown():
    b=bridge_failure('unused',None)
    b._native_lock=threading.RLock()
    b.signer.sign_create_order=Mock(side_effect=RuntimeError(CANARY))
    b.ledger.status=Mock()
    result=asyncio.run(b.submit(Order('0x'+'ab'*16,'buy',D('.1'),D('100'),D('100'),'LIMIT')))
    assert result==dict(status='UNKNOWN',filled_base=None,client_order_index=1)
    b.ledger.status.assert_called_once_with('0x'+'ab'*16,'UNKNOWN')
    assert 'failure' not in result


def test_worker_real_child_rpc_failure_persists_and_logs(tmp_path,caplog):
    helper=SessionTests();vault,identity=helper.vault(tmp_path)
    spec=replace(helper.spec(tmp_path,identity),max_quantity='1',max_notional='10000')
    with SignerSession(vault,spec,factory=offline_refusal_factory) as primary:
        primary.unlock(PASSWORD,confirmation='ARM EXACT SCOPED ORDERS',lifetime=30)
        _,snapshot=dummy_factory(spec,DUMMY)
        hedge=Venue(Identity('lighter-rh-mainnet','124','synthetic',4),sample('3100','3101',asset=2))
        with StepwiseWorker(tmp_path/'worker',primary,hedge,snapshots=lambda:(snapshot(),hedge.sample)) as worker:
            worker.add(dict(id='worker-rpc',quantity='.2',side='buy',stepwise=policy()))
            worker.arm('ARM EXACT SCOPED ORDERS',lifetime=20)
            state=asyncio.run(worker.tick('worker-rpc'))
            assert state['failure']==dict(stage='nonce_request',code='unclassified')
            assert worker.state('worker-rpc')['failure']==state['children'][-1]['failure']
            assert not primary.alive
            assert CANARY not in json.dumps(state)+caplog.text
            events=[json.loads(r.message)['event'] for r in caplog.records if r.name=='funding_collector.execution']
            assert events==['signer_submit_refused','worker_terminal']
