"""Offline strict submit boundary and durable best-effort logging regressions."""
import asyncio
import json
import threading
from types import SimpleNamespace as NS
from unittest.mock import Mock
import pytest
from funding_collector.domain import Reject
from funding_collector.signer_session import SignerSession
from tests_fc.test_execution_refusal import CANARY


def rpc_session(result):
    session=object.__new__(SignerSession)
    session._rpc_lock=threading.Lock()
    session._process=NS(is_alive=lambda:True)
    session._conn=NS(send_bytes=lambda raw:None,poll=lambda timeout:True,
                     recv_bytes=lambda limit:json.dumps(dict(ok=True,result=result)).encode())
    session.close=Mock()
    return session


@pytest.mark.parametrize('result',[
    dict(status='ACK_ONLY',client_id='other'),
    dict(status='ACK_ONLY',secret=CANARY),
    [],dict(status={'secret':CANARY}),dict(status=CANARY),dict(status='FILLED'),
    dict(status=True),{},dict(status='ACK_ONLY',order_id=CANARY),
    dict(status='ACK_ONLY',order_id=True),dict(status='ACK_ONLY',order_id=-1),
    dict(status='ACK_ONLY',order_id=2**64),dict(status='ACK_ONLY',order_id='9'*21),
    dict(status='ACK_ONLY',client_order_index=True),
    dict(status='ACK_ONLY',client_order_index=0),
    dict(status='ACK_ONLY',client_order_index=2**48),
    dict(status='ACK_ONLY',filled_base='1'),
    dict(status='ACK_ONLY',tx_hash=CANARY),
])
def test_submit_ack_rejects_untrusted_payload(result,caplog):
    session=rpc_session(result)
    with pytest.raises(Reject) as caught:session._rpc('submit',{})
    assert caught.value.diagnostic==dict(stage='rpc_transport',code='rpc_unavailable')
    session.close.assert_called_once()
    assert CANARY not in caplog.text+str(caught.value)


@pytest.mark.parametrize('result',[
    dict(status='ACK_ONLY',filled_base=None,client_order_index=1),
    dict(status='ACK_ONLY',filled_base=None,order_id=123),
    dict(status='ACK_ONLY',filled_base=None,order_id='18446744073709551615'),
    dict(status='UNKNOWN',filled_base=None,client_order_index=2**48-1),
    dict(status='REJECTED',filled_base=None),
])
def test_submit_ack_accepts_typed_adapter_contracts(result):
    session=rpc_session(result)
    assert session._rpc('submit',{})==result
    session.close.assert_not_called()


def malformed_ack_factory(spec,secret):
    from tests_fc.test_signer_session import dummy_factory
    bridge,snapshot=dummy_factory(spec,secret)
    async def submit(order):return dict(status='ACK_ONLY',order_id=CANARY)
    bridge.submit=submit
    return bridge,snapshot


def lighter_ack_factory(spec,secret):
    from tests_fc.test_signer_session import dummy_factory
    bridge,snapshot=dummy_factory(spec,secret)
    async def submit(order):return dict(status='ACK_ONLY',filled_base=None,client_order_index=1,tx_hash=CANARY)
    bridge.submit=submit
    return bridge,snapshot


@pytest.mark.parametrize('factory,valid',[(malformed_ack_factory,False),(lighter_ack_factory,True)])
def test_real_child_validates_before_rpc(tmp_path,caplog,factory,valid):
    from tests_fc.test_signer_session import SessionTests,PASSWORD
    from funding_collector.live import Order
    from decimal import Decimal as D
    helper=SessionTests();vault,identity=helper.vault(tmp_path)
    with SignerSession(vault,helper.spec(tmp_path,identity),factory=factory) as session:
        session.unlock(PASSWORD,confirmation='ARM EXACT SCOPED ORDERS',lifetime=30)
        order=Order('0x'+'ab'*16,'buy',D('.02'),D('3000'),D('3000'),'LIMIT')
        if valid:
            result=asyncio.run(session.submit(order))
            assert result==dict(status='ACK_ONLY',filled_base=None,client_order_index=1)
        else:
            with pytest.raises(Reject) as caught:asyncio.run(session.submit(order))
            assert caught.value.diagnostic==dict(stage='rpc_transport',code='rpc_unavailable')
            assert not session.alive
        assert CANARY not in caplog.text
    assert all(CANARY.encode() not in p.read_bytes() for p in tmp_path.rglob('*.sqlite*') if p.is_file())


@pytest.mark.parametrize('broken',['missing','throwing','step','logger'])
def test_logging_metadata_cannot_prevent_durable_attention(tmp_path,monkeypatch,caplog,broken):
    from tests_fc.test_stepwise_entry import venues,policy
    from funding_collector.stepwise_worker import StepwiseWorker
    from funding_collector.execution_failure import ExecutionRefusal
    p,h=venues()
    class BrokenIdentity:
        @property
        def deployment(self):raise RuntimeError(CANARY)
    with StepwiseWorker(tmp_path,p,h,snapshots=lambda:(p.sample,h.sample)) as worker:
        worker.add(dict(id='metadata',quantity='.2',side='buy',stepwise=policy()))
        worker.arm('ARM EXACT SCOPED ORDERS',lifetime=60)
        async def fail(state):
            state['children'].append(dict(status='RUNNING',**({} if broken=='step' else {'step':0})))
            if broken=='missing':p.identity=NS()
            if broken=='throwing':p.identity=BrokenIdentity()
            raise ExecutionRefusal('nonce_request')
        monkeypatch.setattr(worker,'_start_next_step',fail)
        if broken=='logger':
            monkeypatch.setattr('funding_collector.execution_log.emit_failure',Mock(side_effect=RuntimeError(CANARY)))
        asyncio.run(worker.tick('metadata'))
        state=worker.state('metadata')
        assert state['status']=='ATTENTION' and state['phase']=='BASELINE'
        assert state['failure']==state['children'][-1]['failure']==dict(stage='nonce_request',code='unclassified')
        assert state['children'][-1]['status']=='ATTENTION'
        assert state['journal'][-1]['event']=='failure_requires_attention'
        assert CANARY not in json.dumps(state)+caplog.text
