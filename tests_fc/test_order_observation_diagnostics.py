"""Offline post-ACK diagnostics. Never evidence of exchange acceptance."""
import asyncio
import json
from unittest.mock import Mock
import pytest
from funding_collector.domain import Reject

CANARY = 'OBSERVATION_SECRET_CANARY'

class ForeignError(Exception):
    def __str__(self):
        raise AssertionError('foreign str invoked')
    def __repr__(self):
        raise AssertionError('foreign repr invoked')

@pytest.mark.parametrize('method,stage', [('order_status','order_status_request'), ('fills','fills_request')])
@pytest.mark.parametrize('label', ['primary','hedge'])
def test_post_ack_worker_durable_projection_and_json_stderr(tmp_path, capsys, method, stage, label):
    from tests_fc.test_stepwise_entry import venues, policy
    from funding_collector.stepwise_worker import StepwiseWorker
    from funding_collector.live_web_service import LiveService
    from funding_collector.execution_log import configure_execution_logging
    import logging
    logger = logging.getLogger('funding_collector.execution')
    handlers, level = list(logger.handlers), logger.level
    p, h = venues()
    async def fail(*args):
        raise ForeignError(CANARY)
    try:
        configure_execution_logging()
        with StepwiseWorker(tmp_path, p, h, snapshots=lambda: (p.sample,h.sample)) as w:
            w.add(dict(id='observe',quantity='.2',side='buy',stepwise=policy()))
            w.arm('ARM EXACT SCOPED ORDERS',lifetime=60)
            first = asyncio.run(w.tick('observe'))
            assert first['phase']=='PRIMARY_PENDING' and first['primary_filled']=='0'
            if label=='hedge':
                p.done.add(p.calls[0].client_id)
                first=asyncio.run(w.tick('observe'))
                assert first['phase']=='HEDGE_PENDING'
            setattr(p if label=='primary' else h, method, fail)
            state=asyncio.run(w.tick('observe'))
            expected=dict(stage=stage,code='unclassified')
            assert state['status']=='ATTENTION'
            assert state.get('failure')==expected
            assert state['children'][-1]['failure']==expected
            assert w.state('observe')['failure']==expected
            assert LiveService._project(w.state('observe'))['failure']==expected
            before=(len(p.calls),len(h.calls))
            asyncio.run(w.tick('observe'))
            assert (len(p.calls),len(h.calls))==before
            assert CANARY not in json.dumps(state)
        records=[json.loads(line) for line in capsys.readouterr().err.splitlines()]
        record=next(r for r in records if r['event']=='worker_terminal')
        assert record['stage']==stage and record['reason_code']=='unclassified'
        assert record['method']==method
        assert CANARY not in json.dumps(records)
    finally:
        logger.handlers[:]=handlers
        logger.setLevel(level)


def observation_factory(spec, secret):
    import socket
    from tests_fc.test_signer_session import dummy_factory
    socket.socket.connect=lambda *a,**k: (_ for _ in ()).throw(AssertionError('NO NETWORK'))
    bridge, snapshot=dummy_factory(spec,secret)
    async def fail(*args): raise ForeignError(CANARY)
    bridge.order_status=fail
    bridge.fills=fail
    return bridge,snapshot


def fills_observation_factory(spec, secret):
    bridge,snapshot=observation_factory(spec,secret)
    async def status(client_id):
        return dict(status='open',order_id=1,filled_base='0')
    bridge.order_status=status
    return bridge,snapshot


@pytest.mark.parametrize('method,stage',[('order_status','order_status_request'),('fills','fills_request')])
def test_worker_through_spawned_read_rpc(tmp_path, method, stage):
    from tests_fc.test_signer_session import SessionTests, PASSWORD, dummy_factory, DUMMY
    from tests_fc.test_stepwise_entry import venues, policy, sample
    from funding_collector.signer_session import SignerSession
    from funding_collector.stepwise_worker import StepwiseWorker
    from funding_collector.live_web_service import LiveService
    helper=SessionTests();vault,identity=helper.vault(tmp_path)
    from dataclasses import replace
    scope=replace(helper.spec(tmp_path,identity),max_quantity='1',max_notional='10000')
    factory=observation_factory if method=='order_status' else fills_observation_factory
    with SignerSession(vault,scope,factory=factory) as session:
        session.unlock(PASSWORD,confirmation='ARM EXACT SCOPED ORDERS',lifetime=30)
        _,snapshot=dummy_factory(scope,DUMMY)
        hedge,_=venues()
        hedge.sample=sample('3010','3012')
        with StepwiseWorker(tmp_path/'worker',session,hedge,snapshots=lambda:(snapshot(),hedge.sample)) as w:
            w.add(dict(id='actual-rpc',quantity='.2',side='buy',stepwise=policy()))
            w.arm('ARM EXACT SCOPED ORDERS',lifetime=30)
            ack=asyncio.run(w.tick('actual-rpc'))
            assert ack['phase']=='PRIMARY_PENDING' and ack['status']=='RUNNING'
            assert ack['primary_filled']=='0' and ack['children'][-1]['orders']['primary']['status']=='ACK_ONLY'
            state=asyncio.run(w.tick('actual-rpc'))
            expected=dict(stage=stage,code='unclassified')
            assert state['status']=='ATTENTION' and state['failure']==expected
            assert w.state('actual-rpc')['children'][-1]['failure']==expected
            assert LiveService._project(w.state('actual-rpc'))['failure']==expected
            assert not session.alive and not hedge.calls
            assert CANARY not in json.dumps(state)


@pytest.mark.parametrize('method,stage',[('order_status','order_status_request'),('fills','fills_request')])
def test_spawned_read_rpc_preserves_stage_and_closes(tmp_path, method, stage):
    from tests_fc.test_signer_session import SessionTests, PASSWORD
    from funding_collector.signer_session import SignerSession
    helper=SessionTests();vault,identity=helper.vault(tmp_path)
    with SignerSession(vault,helper.spec(tmp_path,identity),factory=observation_factory) as session:
        session.unlock(PASSWORD,confirmation='ARM EXACT SCOPED ORDERS',lifetime=30)
        with pytest.raises(Reject) as caught:
            asyncio.run(getattr(session,method)('1'))
        assert getattr(caught.value,'diagnostic',None)==dict(stage=stage,code='unclassified')
        assert not session.alive
        assert CANARY not in str(caught.value)+repr(caught.value)

@pytest.mark.parametrize('method',['order_status','fills'])
@pytest.mark.parametrize('payload',[
    {'ok':False,'failure':{'stage':'fills_request','code':CANARY}},
    {'ok':False,'failure':{'stage':'fills_request','code':'unclassified','extra':CANARY}},
    {'ok':False,'failure':{'stage':'fills_request','code':'unclassified'},'extra':CANARY},
    {'ok':False}, [],
    {'ok':True,'result':{},'extra':CANARY},
    {'ok':True,'result':{'status':CANARY}},
])
def test_read_rpc_malformed_payload_closed_sanitized(method,payload):
    from funding_collector.signer_session import SignerSession
    from types import SimpleNamespace as NS
    import threading
    session=object.__new__(SignerSession)
    session._rpc_lock=threading.Lock()
    session._process=NS(is_alive=lambda:True)
    session._conn=NS(send_bytes=lambda raw:None,poll=lambda timeout:True,
                     recv_bytes=lambda limit:json.dumps(payload).encode())
    session.close=Mock()
    with pytest.raises(Reject) as caught: session._rpc(method,'1')
    assert getattr(caught.value,'diagnostic',None)==dict(stage='rpc_transport',code='rpc_unavailable')
    session.close.assert_called_once()
    assert CANARY not in str(caught.value)+repr(caught.value)


@pytest.mark.parametrize('endpoint,stage',[
    ('accountActiveOrders','lighter_active_orders'),
    ('accountInactiveOrders','lighter_inactive_orders'),
    ('trades','lighter_trade_history'),
])
@pytest.mark.parametrize('fault,code',[('transport','unclassified'),('api','api_refused'),('parse','unclassified')])
def test_real_lighter_sdk_read_boundary(tmp_path, endpoint, stage, fault, code):
    from tests_fc.test_signer_factory import spec, book
    from funding_collector.signer_factory import sdk_factory
    from funding_collector.lighter import normalize_market
    from types import SimpleNamespace as NS
    from unittest.mock import patch, AsyncMock
    import socket
    scope,key=spec(str(tmp_path),'lighter-core-mainnet')
    from dataclasses import replace
    scope=replace(scope,symbol='NATGAS',asset_id=7)
    market=normalize_market(dict(symbol='NATGAS',market_id=7,market_type='perp',status='active',
        supported_size_decimals=4,supported_price_decimals=2,min_base_amount='.001',min_quote_amount='10'))
    public=Mock();public.snapshot.side_effect=lambda symbol:(market,book(),{})
    async def run():
        with patch.object(socket.socket,'connect',side_effect=AssertionError('NO NETWORK')):
            bridge,_=sdk_factory(scope,key,public_factory=lambda *a:public)
            try:
                bridge.authority.arm('ARM EXACT SCOPED ORDERS',lifetime=30)
                bridge._mapped('offline-client',create=True)
                client=bridge.signer.api_client
                seen=[]
                async def wire(*args,**kwargs):
                    seen.append(args[1])
                    if endpoint in args[1] and fault=='transport': raise ForeignError(CANARY)
                    return NS(read=AsyncMock(),endpoint=args[1])
                def deserialize(response_data,**kwargs):
                    if endpoint in response_data.endpoint and fault=='parse': raise ForeignError(CANARY)
                    return NS(data=NS(code=403 if endpoint in response_data.endpoint and fault=='api' else 200,
                        orders=[],trades=[],next_cursor=None,message=CANARY))
                with patch.object(client,'call_api',new=wire),patch.object(client,'response_deserialize',new=deserialize):
                    with pytest.raises(Reject) as caught:
                        if endpoint=='trades': await bridge.fills(1)
                        else: await bridge.order_status('offline-client')
                assert getattr(caught.value,'diagnostic',None)==dict(stage=stage,code=code)
                assert any(endpoint in url for url in seen)
                assert not any('sendTx' in url or 'nextNonce' in url for url in seen)
                assert CANARY not in str(caught.value)+repr(caught.value)
            finally:
                bridge.close();await bridge.signer.close()
    asyncio.run(run())


@pytest.mark.parametrize('kind',['legacy','stepwise'])
def test_generic_runtime_failure_durable_even_when_metadata_throws(tmp_path,monkeypatch,kind):
    from tests_fc.test_stepwise_entry import venues, policy
    from funding_collector.live_worker import Worker
    from funding_collector.stepwise_worker import StepwiseWorker
    p,h=venues()
    worker=Worker(tmp_path,p,h) if kind=='legacy' else StepwiseWorker(tmp_path,p,h,snapshots=lambda:(p.sample,h.sample))
    async def fail(*args): raise ForeignError(CANARY)
    with worker as w:
        intent=dict(id='runtime',quantity='.2',side='buy')
        if kind=='legacy':
            intent.update(primary_price='100',primary_reference='100',hedge_price='102',hedge_reference='102')
            w._baseline=fail
        else:
            intent['stepwise']=policy()
            w._owned_baseline=fail
        w.add(intent);w.arm('ARM EXACT SCOPED ORDERS',lifetime=60)
        import funding_collector.execution_log as logs
        monkeypatch.setattr(logs,'emit_failure',Mock(side_effect=ForeignError(CANARY)))
        asyncio.run(w.tick('runtime'))
        state=w.state('runtime')
        assert state['status']=='ATTENTION'
        assert state.get('failure')==dict(stage='worker_runtime',code='unclassified')
        assert CANARY not in json.dumps(state)


@pytest.mark.parametrize('which,stage', [('status','status_proof_validation'),('fills','fill_proof_validation')])
def test_actual_child_proof_refusal_is_safe_and_precise(tmp_path,which,stage):
    from tests_fc.test_stepwise_hedge_only_signer import CoreRHHarness
    rpc=CoreRHHarness(tmp_path)
    try:
        assert rpc.submit(0)['status']=='ACK_ONLY'
        rpc.stage(0)
        status=asyncio.run(rpc.sessions[0].order_status(rpc.order(0).client_id))
        if which=='status':
            rpc.stage(0,order_id=status['order_id']+1)
            operation=rpc.sessions[0].order_status(rpc.order(0).client_id)
        else:
            rpc.stage(0,duplicate=True)
            operation=rpc.sessions[0].fills(status['order_id'])
        with pytest.raises(Reject) as caught: asyncio.run(operation)
        assert caught.value.diagnostic==dict(stage=stage,code='observation_proof_refused')
        assert not rpc.sessions[0].alive
        rpc.denied(1)
    finally: rpc.close()


@pytest.mark.parametrize('status',['UNTRIGGERED','in-progress','canceled-child','canceled-liquidation','canceled-invalid-balance'])
def test_normalized_read_preserves_installed_lighter_status_tokens(status):
    from funding_collector.signer_session import validate_read_result
    row=dict(status=status,order_id=7,filled_base='0')
    assert validate_read_result('order_status',row)==row


@pytest.mark.parametrize('which,stage', [('status','order_status_validation'),('fills','fills_validation')])
def test_worker_validation_failures_are_durable(tmp_path,which,stage):
    from tests_fc.test_stepwise_entry import venues,policy
    from funding_collector.stepwise_worker import StepwiseWorker
    p,h=venues()
    async def missing_id(client_id): return dict(status='open')
    async def duplicate_fills(order_id):
        fill=dict(id='1',quantity='.01',price='100',fee='0',fee_currency='USDC')
        return [fill,dict(fill)]
    with StepwiseWorker(tmp_path,p,h,snapshots=lambda:(p.sample,h.sample)) as w:
        w.add(dict(id='validation',quantity='.2',side='buy',stepwise=policy()))
        w.arm('ARM EXACT SCOPED ORDERS',lifetime=30)
        asyncio.run(w.tick('validation'))
        if which=='status':p.order_status=missing_id
        else:p.fills=duplicate_fills
        state=asyncio.run(w.tick('validation'))
        assert state['status']=='ATTENTION'
        assert w.state('validation')['failure']==dict(stage=stage,code='observation_identity_refused')
        assert len(p.calls)==1 and not h.calls


def test_post_ack_metadata_failure_cannot_prevent_durable_save(tmp_path):
    from tests_fc.test_stepwise_entry import venues,policy
    from funding_collector.stepwise_worker import StepwiseWorker
    p,h=venues()
    class BrokenIdentity:
        @property
        def deployment(self):raise ForeignError(CANARY)
    async def fail(client_id):raise ForeignError(CANARY)
    with StepwiseWorker(tmp_path,p,h,snapshots=lambda:(p.sample,h.sample)) as w:
        w.add(dict(id='metadata',quantity='.2',side='buy',stepwise=policy()))
        w.arm('ARM EXACT SCOPED ORDERS',lifetime=30)
        asyncio.run(w.tick('metadata'))
        p.order_status=fail
        p.identity=BrokenIdentity()
        asyncio.run(w.tick('metadata'))
        state=w.state('metadata')
        assert state['status']=='ATTENTION'
        assert state['failure']==dict(stage='order_status_request',code='unclassified')
        assert CANARY not in json.dumps(state)


def test_corrupt_failure_metadata_does_not_prevent_attention(tmp_path):
    from tests_fc.test_stepwise_entry import venues,policy
    from funding_collector.stepwise_worker import StepwiseWorker
    from funding_collector.execution_failure import ExecutionRefusal
    p,h=venues()
    error=ExecutionRefusal('order_status_request')
    del error.diagnostic
    async def fail(*args):raise error
    with StepwiseWorker(tmp_path,p,h,snapshots=lambda:(p.sample,h.sample)) as w:
        w.add(dict(id='corrupt',quantity='.2',side='buy',stepwise=policy()))
        w.arm('ARM EXACT SCOPED ORDERS',lifetime=30)
        asyncio.run(w.tick('corrupt'))
        p.order_status=fail
        state=asyncio.run(w.tick('corrupt'))
        assert state['status']=='ATTENTION'
        assert w.state('corrupt')['failure']==dict(stage='order_status_request',code='unclassified')


def invalidation_failure_factory(spec,secret):
    from tests_fc.test_stepwise_sequence_proof import staged_factory
    from funding_collector.signer_session import StepwiseFillProof
    bridge,snapshot=staged_factory(spec,secret)
    def fail(*args,**kwargs):raise ForeignError(CANARY)
    StepwiseFillProof.invalidate=fail
    return bridge,snapshot


def temporary_history_outage_factory(spec, secret):
    from tests_fc.test_stepwise_hedge_only_signer import hedge_only_factory
    from funding_collector.execution_failure import ExecutionRefusal
    bridge, snapshot = hedge_only_factory(spec, secret)
    original = bridge.fills
    outage = True
    async def fills(oid):
        nonlocal outage
        if outage:
            outage = False
            raise ExecutionRefusal('lighter_trade_history','read_rate_limited')
        return await original(oid)
    bridge.fills = fills
    return bridge, snapshot


def test_retry_real_signer_proof_after_temporary_read_outage(tmp_path):
    from tests_fc.test_stepwise_hedge_only_signer import CoreRHHarness
    rpc = CoreRHHarness(tmp_path)
    try:
        primary = rpc.sessions[0]
        primary.close()
        primary.factory = temporary_history_outage_factory
        rpc.unlock(primary)
        rpc.submit(0)
        rpc.stage(0)
        with pytest.raises(Reject) as caught:
            rpc.reconcile(0)
        assert caught.value.diagnostic['code'] == 'read_rate_limited' and primary.alive
        assert rpc.snapshot()[0] == [1, 0]
        rpc.reconcile(0)
        rpc.submit(1)
        assert rpc.snapshot()[0] == [1, 1]
    finally:
        rpc.close()


@pytest.mark.parametrize('status,code',[(429,'read_rate_limited'),(503,'read_server_error'),(401,'api_refused')])
def test_lighter_read_logs_only_bounded_http_category(status, code):
    from lighter.exceptions import ApiException
    from funding_collector.execution_failure import refusal_stage
    with pytest.raises(Reject) as caught:
        with refusal_stage('lighter_trade_history'):
            raise ApiException(status=status, reason=CANARY)
    assert caught.value.diagnostic == dict(stage='lighter_trade_history', code=code)
    assert CANARY not in repr(caught.value)


@pytest.mark.parametrize('method,stage',[('order_status','status_proof_validation'),('fills','fill_proof_validation')])
def test_child_invalidation_failure_remains_at_proof_boundary(tmp_path,method,stage):
    from tests_fc.test_stepwise_hedge_only_signer import CoreRHHarness
    rpc=CoreRHHarness(tmp_path)
    try:
        session=rpc.sessions[0]
        session.close()
        session.factory=invalidation_failure_factory
        rpc.unlock(session)
        with pytest.raises(Reject) as caught:
            asyncio.run(getattr(session,method)('unmapped' if method=='order_status' else 1))
        assert caught.value.diagnostic==dict(stage=stage,code='unclassified')
        assert not session.alive
        assert CANARY not in str(caught.value)+repr(caught.value)
    finally:rpc.close()
