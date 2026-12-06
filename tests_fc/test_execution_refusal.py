"""Offline refusal diagnostics; no exchange acceptance or real credentials."""
import asyncio
import json
from decimal import Decimal as D
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock
import pytest
from funding_collector.domain import Reject
from funding_collector.live import Order
from funding_collector.live_lighter import LighterPrivate

CANARY='FAKE_CREDENTIAL_CANARY_DO_NOT_EGRESS'

@pytest.mark.parametrize('task', ['\ud800', CANARY])
def test_logging_metadata_never_escapes(task,monkeypatch):
    from funding_collector.execution_log import emit_failure
    import logging
    with monkeypatch.context() as patch:
        patch.setattr(logging,'getLogger',Mock(side_effect=RuntimeError(CANARY)))
        emit_failure('worker_terminal',dict(stage='nonce_request',code='unclassified'),task=task)

@pytest.mark.parametrize('message,code',[
    ('stale book or clock moved backwards','book_stale'),
    ('Core response not successful; no inference of empty data','api_refused'),
])
def test_known_literals(message,code):
    from funding_collector.execution_failure import refusal_stage
    with pytest.raises(Reject) as caught:
        with refusal_stage('nonce_request'):raise Reject(message)
    assert caught.value.diagnostic==dict(stage='nonce_request',code=code)


def test_lifecycle_real_service_refusal_json_stderr(capsys):
    from funding_collector.execution_log import configure_execution_logging
    from funding_collector.live_web_service import LiveService
    import logging
    logger=logging.getLogger('funding_collector.execution')
    old_level,old_handlers=logger.level,list(logger.handlers)
    try:
        configure_execution_logging()
        service=object.__new__(LiveService)
        service._begin=Mock(side_effect=RuntimeError(CANARY))
        with pytest.raises(RuntimeError):service.check([])
        records=[json.loads(line) for line in capsys.readouterr().err.splitlines()]
        assert [r['event'] for r in records]==['preflight_started','preflight_refused']
        assert records[-1]['stage']=='preflight' and records[-1]['reason_code']=='operation_refused'
        assert CANARY not in json.dumps(records)
    finally:
        logger.setLevel(old_level)
        logger.handlers[:]=old_handlers


def bridge_failure(stage, error):
    b=object.__new__(LighterPrivate)
    b.identity=NS(account='123',api_key_index=4)
    b.market=NS(symbol='ETH',market_id=0,size_step=D('.01'),price_step=D('.01'),validate=Mock())
    b.authority=NS(check=Mock())
    b._mapped=Mock(return_value=1);b._order_stream=None
    b.signer=NS(tx_api=NS(next_nonce=AsyncMock(return_value=NS(code=200,nonce=1))))
    b.ledger=NS(reserve=Mock(return_value=1))
    if stage=='nonce_request':b.signer.tx_api.next_nonce.side_effect=error
    elif stage=='after_nonce_authority':b.authority.check.side_effect=[None,error]
    elif stage=='reservation':b.ledger.reserve.side_effect=error
    elif stage=='client_mapping':b._mapped.side_effect=error
    elif stage=='preflight_authority':b.authority.check.side_effect=error
    elif stage=='stream_tracking':b._order_stream=NS(track=Mock(side_effect=error))
    elif stage=='amount_encoding':b.market.size_step=D('0')
    return b


@pytest.mark.parametrize('stage,message,code',[
    ('preflight_authority','EXECUTION_DISABLED: explicit local runtime arm required','authority_expired'),
    ('stream_tracking',CANARY,'unclassified'),
    ('amount_encoding',CANARY,'unclassified'),
    ('nonce_request','Core response not successful; no inference of empty data','api_refused'),
    ('after_nonce_authority','EXECUTION_DISABLED: explicit local runtime arm required','authority_expired'),
    ('nonce_request',CANARY,'unclassified'),
    ('after_nonce_authority',CANARY,'unclassified'),
    ('client_mapping',CANARY,'unclassified'),
    ('reservation','fresh after-cost entry edge outside grant','pricegate_refused'),
    ('reservation','full step exceeds remaining aggregate grant','budget_refused'),
    ('reservation',CANARY,'unclassified'),
])
def test_submit_failure_has_only_trusted_stage_and_code(stage,message,code):
    b=bridge_failure(stage,Reject(message))
    with pytest.raises(Reject) as caught:
        asyncio.run(b.submit(Order('0x'+'ab'*16,'buy',D('.1'),D('100'),D('100'),'LIMIT')))
    assert getattr(caught.value,'diagnostic',None)==dict(stage=stage,code=code)
    assert CANARY not in str(caught.value)+repr(caught.value)
    assert b._mapped.called is (stage!='preflight_authority')


def test_worker_public_projection_persists_safe_failure(tmp_path,caplog):
    from tests_fc.test_stepwise_entry import venues,policy
    from funding_collector.stepwise_worker import StepwiseWorker
    from funding_collector.live_web_service import LiveService
    p,h=venues()
    b=bridge_failure('nonce_request',RuntimeError(CANARY))
    p.submit=b.submit
    with StepwiseWorker(tmp_path,p,h,snapshots=lambda:(p.sample,h.sample)) as w:
        w.add(dict(id='diagnostic',quantity='.2',side='buy',stepwise=policy()))
        w.arm('ARM EXACT SCOPED ORDERS',lifetime=60)
        state=asyncio.run(w.tick('diagnostic'))
        assert state['status']=='ATTENTION'
        expected=dict(stage='nonce_request',code='unclassified')
        assert state.get('failure')==expected
        assert state['children'][-1].get('failure')==expected
        assert w.state('diagnostic')['failure']==expected
        assert LiveService._project(state)['failure']==expected
        assert CANARY not in json.dumps(state)
        assert state['journal'][-1]['event']=='failure_requires_attention'
        legacy=dict(state);legacy.pop('failure')
        assert 'failure' not in LiveService._project(legacy)
        records=[json.loads(r.message) for r in caplog.records if r.name=='funding_collector.execution']
        assert len(records)==1
        record=records[0]
        assert set(record)=={'timestamp','event','stage','reason_code','method','deployment','task_ref','step'}
        assert record['event']=='worker_terminal'
        assert record['stage']=='nonce_request' and record['reason_code']=='unclassified'
        assert record['step']==0 and len(record['task_ref'])==64
        assert CANARY not in caplog.text


def test_broken_logger_does_not_prevent_durable_attention(tmp_path,monkeypatch):
    from tests_fc.test_stepwise_entry import venues,policy
    from funding_collector.stepwise_worker import StepwiseWorker
    import logging
    p,h=venues()
    p.submit=bridge_failure('nonce_request',RuntimeError(CANARY)).submit
    with StepwiseWorker(tmp_path,p,h,snapshots=lambda:(p.sample,h.sample)) as w:
        w.add(dict(id='broken-handler',quantity='.2',side='buy',stepwise=policy()))
        w.arm('ARM EXACT SCOPED ORDERS',lifetime=60)
        monkeypatch.setattr(logging.getLogger('funding_collector.execution'),'warning',Mock(side_effect=RuntimeError(CANARY)))
        asyncio.run(w.tick('broken-handler'))
        assert w.state('broken-handler')['status']=='ATTENTION'
        assert w.state('broken-handler')['failure']==dict(stage='nonce_request',code='unclassified')


def offline_refusal_factory(spec, secret):
    import socket
    from tests_fc.test_signer_session import dummy_factory
    # Denied in the spawned process too, not only in the pytest parent.
    socket.socket.connect=lambda *a,**k: (_ for _ in ()).throw(AssertionError('NO NETWORK'))
    bridge,snapshot=dummy_factory(spec,secret)
    failing=bridge_failure('nonce_request',RuntimeError(CANARY))
    bridge.submit=failing.submit
    return bridge,snapshot


def test_real_child_rpc_safe_failure_and_shutdown(tmp_path):
    from tests_fc.test_signer_session import SessionTests,PASSWORD
    from funding_collector.signer_session import SignerSession
    helper=SessionTests();vault,identity=helper.vault(tmp_path)
    with SignerSession(vault,helper.spec(tmp_path,identity),factory=offline_refusal_factory) as session:
        session.unlock(PASSWORD,confirmation='ARM EXACT SCOPED ORDERS',lifetime=30)
        with pytest.raises(Reject) as caught:
            asyncio.run(session.submit(Order('0x'+'ab'*16,'buy',D('.02'),D('3000'),D('3000'),'LIMIT')))
        assert caught.value.diagnostic==dict(stage='nonce_request',code='unclassified')
        assert CANARY not in str(caught.value)+repr(caught.value)
        assert not session.alive


@pytest.mark.parametrize('payload',[
    {'ok':False,'failure':{'stage':'nonce_request','code':CANARY}},
    {'ok':False,'failure':{'stage':CANARY,'code':'unclassified'}},
    {'ok':False,'failure':{'stage':'nonce_request','code':'unclassified','secret':CANARY}},
    {'ok':False,'failure':{'stage':'nonce_request','code':'unclassified'},'secret':CANARY},
    {'ok':False},[],
    {'ok':True,'result':{},'failure':{'stage':'nonce_request','code':CANARY}},
])
def test_malformed_rpc_failure_is_generic_and_closed(payload):
    from funding_collector.signer_session import SignerSession
    session=object.__new__(SignerSession)
    import threading
    session._rpc_lock=threading.Lock()
    session._process=NS(is_alive=lambda:True)
    session._conn=NS(send_bytes=lambda raw:None,poll=lambda timeout:True,
                     recv_bytes=lambda limit:json.dumps(payload).encode())
    session.close=Mock()
    with pytest.raises(Reject) as caught:session._rpc('submit',{})
    assert caught.value.diagnostic==dict(stage='rpc_transport',code='rpc_unavailable')
    session.close.assert_called_once()


def test_rpc_transport_has_fixed_stage_without_foreign_message():
    from funding_collector.signer_session import SignerSession
    import threading
    session=object.__new__(SignerSession)
    session._rpc_lock=threading.Lock()
    session._process=NS(is_alive=lambda:True)
    def fail(raw):raise OSError(CANARY)
    session._conn=NS(send_bytes=fail)
    session.close=Mock()
    with pytest.raises(Reject) as caught:session._rpc('submit',{})
    assert getattr(caught.value,'diagnostic',None)==dict(stage='rpc_transport',code='unclassified')
    assert CANARY not in str(caught.value)+repr(caught.value)
    session.close.assert_called_once()


@pytest.mark.parametrize('mode', ['inactive', 'timeout', 'eof'])
def test_rpc_unavailable_paths_are_sanitized_and_closed(mode):
    from funding_collector.signer_session import SignerSession
    import threading
    session=object.__new__(SignerSession)
    session._rpc_lock=threading.Lock()
    session._process=NS(is_alive=lambda:mode!='inactive')
    def receive(limit):raise EOFError(CANARY)
    session._conn=NS(send_bytes=lambda raw:None,poll=lambda timeout:mode!='timeout',recv_bytes=receive)
    session.close=Mock()
    with pytest.raises(Reject) as caught:session._rpc('submit',{})
    assert caught.value.diagnostic['stage']=='rpc_transport'
    assert caught.value.diagnostic['code'] in ('rpc_unavailable','unclassified')
    assert CANARY not in str(caught.value)+repr(caught.value)
    session.close.assert_called_once()


def test_signer_and_worker_events_share_task_reference(caplog):
    from funding_collector.signer_session import SignerSession
    from funding_collector.execution_log import emit_failure
    import hashlib,threading
    failure=dict(stage='nonce_request',code='api_refused')
    session=object.__new__(SignerSession)
    session._rpc_lock=threading.Lock()
    session._process=NS(is_alive=lambda:True)
    session._conn=NS(send_bytes=lambda raw:None,poll=lambda timeout:True,
                     recv_bytes=lambda limit:json.dumps(dict(ok=False,failure=failure)).encode())
    session.spec=NS(stepwise=dict(intent_id='correlation-test'))
    session.identity=NS(deployment='lighter-core-mainnet')
    session.close=Mock()
    with pytest.raises(Reject):session._rpc('submit',{})
    emit_failure('worker_terminal',failure,deployment='lighter-core-mainnet',task='correlation-test',step=0)
    records=[json.loads(r.message) for r in caplog.records if r.name=='funding_collector.execution']
    expected=hashlib.sha256(b'correlation-test').hexdigest()
    assert [r['event'] for r in records]==['signer_submit_refused','worker_terminal']
    assert all(r['task_ref']==expected for r in records)


def snapshot_refusal_factory(spec, secret):
    from tests_fc.test_signer_session import dummy_factory
    bridge,_=dummy_factory(spec,secret)
    def unavailable():raise Reject('stale book or clock moved backwards')
    return bridge,unavailable


def test_real_child_initial_snapshot_refusal(tmp_path):
    from tests_fc.test_signer_session import SessionTests,PASSWORD
    from funding_collector.signer_session import SignerSession
    helper=SessionTests();vault,identity=helper.vault(tmp_path)
    with SignerSession(vault,helper.spec(tmp_path,identity),factory=snapshot_refusal_factory) as session:
        session.unlock(PASSWORD,confirmation='ARM EXACT SCOPED ORDERS',lifetime=30)
        with pytest.raises(Reject) as caught:
            asyncio.run(session.submit(Order('0x'+'ab'*16,'buy',D('.02'),D('3000'),D('3000'),'LIMIT')))
        assert caught.value.diagnostic==dict(stage='initial_snapshot',code='book_stale')
        assert not session.alive


def test_service_success_worker_and_stop_lifecycle(tmp_path,caplog):
    from funding_collector.live_web_service import LiveService
    from tests_fc.test_supervised import config,PASSWORD,KEYS
    from tests_fc.test_live_web_service import Session,wait_for
    from tests_fc.supervised_probe import public_reader
    from tests_fc.test_simple_launch_backend import OWNER
    caplog.set_level('INFO',logger='funding_collector.execution')
    sessions=[]
    def factory(v,s):
        item=Session(v,s);sessions.append(item);return item
    service=LiveService(tmp_path/'service',session_factory=factory,public_reader=public_reader)
    try:
        for n,key in enumerate(KEYS):
            c=config()['legs'][n]['identity']
            service.prepare(n,c['deployment'],c['account'],c['api_key_index'],key,PASSWORD)
        service.configure(config())
        service.launch(config()['intent']['id'],True,authority_id=OWNER,epoch=service._epoch)
        p,h=sessions[-2:]
        wait_for(lambda:len(p.calls)==1);p.fraction=D(1);p.result='filled'
        wait_for(lambda:len(h.calls)==1);h.fraction=D(1);h.result='filled'
        wait_for(lambda:not service.status()['running'])
        service.stop()
        records=[json.loads(r.message) for r in caplog.records if r.name=='funding_collector.execution']
        events=[r['event'] for r in records]
        for event in ('preflight_started','preflight_succeeded','worker_started','launch_accepted','worker_finished','execution_revoked'):
            assert event in events,event
        assert events.index('preflight_started')<events.index('preflight_succeeded')<events.index('worker_started')
        assert events.index('worker_started')<events.index('worker_finished')<events.index('execution_revoked')
        assert PASSWORD not in caplog.text and all(key not in caplog.text for key in KEYS)
    finally:service.close()
