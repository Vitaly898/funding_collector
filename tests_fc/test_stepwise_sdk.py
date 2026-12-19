"""Actual default six SDK adapters, synthetic keys/matching, denied exchange I/O."""
import json,time,sqlite3
from decimal import Decimal as D
import pytest
from funding_collector.live_web_service import LiveService
from funding_collector.signer_session import SignerSession
from tests_fc.stepwise_sdk_probe import configuration,factory,reader,HL,ENT,ASTER,EXT
from tests_fc.test_supervised import PASSWORD


def lost_ack_factory(spec,secret):
    bridge,snapshot=factory(spec,secret)
    if spec.stepwise['role']=='primary':
        submit=bridge.submit
        async def submit_without_ack(order):
            await submit(order)
            bridge.ledger.status(order.client_id,'UNKNOWN')
            return dict(status='UNKNOWN',filled_base=None)
        bridge.submit=submit_without_ack
    return bridge,snapshot


def moving_maker_factory(spec,secret):
    bridge,snapshot=factory(spec,secret)
    if spec.stepwise['role']!='primary':
        return bridge,snapshot
    # First submitted maker loses the post-only race after signer validation.
    # The placement error has no oid; only the separate exact order lookup
    # and empty userFills can release this reserved attempt.
    exchange, info = bridge.exchange.post, bridge.info.post
    rejected = {}
    def submit(route, payload):
        if not rejected:
            wire = payload['action']['orders'][0]
            rejected.update(coin=spec.symbol,cloid=wire['c'],oid=999,origSz=wire['s'],sz=wire['s'])
            return dict(status='ok',response=dict(data=dict(statuses=[dict(error='post only')])))
        ack = exchange(route,payload)
        wire = payload['action']['orders'][0]
        oid = ack['response']['data']['statuses'][0]['resting']['oid']
        # A real fill (not the ACK) is delivered before the submit call
        # returns. REST will still be unaware of these successful attempts.
        bridge._fill_stream.handle(dict(channel='userFills',data=dict(user=spec.identity.account,
            fills=[dict(oid=oid,tid=oid,coin=spec.symbol,side='B',time=int(time.time()*1000),
                        sz=wire['s'],px=wire['p'],fee='.01',feeToken='USDC')])))
        return ack
    def lookup(route, payload):
        if payload['type']=='orderStatus' and payload['oid']==rejected.get('cloid'):
            return dict(status='unknownOid')
        if payload['type']=='orderStatus':
            return dict(status='unknownOid')
        if payload['type']=='userFills':
            return []
        return info(route,payload)
    bridge.exchange.post, bridge.info.post = submit, lookup
    reads=0
    def book():
        nonlocal reads
        market,book,meta=snapshot()
        reads+=1
        if reads==1:
            # The worker's buy price is now marketable at the signer's check.
            book.sides['asks']=[(D('2999'),D('1'))]
            book.sides['bids']=[(D('2998'),D('1'))]
        return market,book,meta
    return bridge,book


def partial_ioc_factory(spec, secret):
    bridge, snapshot = factory(spec, secret)
    if spec.stepwise['role'] != 'hedge':
        return bridge, snapshot
    api = bridge.signer.order_api
    inactive, trades = api.account_inactive_orders, api.trades
    submit, status = bridge.submit, bridge.order_status
    first_client = None
    missing_once = True

    async def lost_first_ack(order):
        nonlocal first_client
        ack = await submit(order)
        if first_client is None:
            first_client = order.client_id
            bridge.ledger.status(first_client, 'UNKNOWN')
            return dict(status='UNKNOWN', filled_base=None)
        return ack

    async def delayed_lookup(ident):
        nonlocal missing_once
        if missing_once and ident == first_client:
            missing_once = False
            return dict(status='UNKNOWN', filled_base=None)
        return await status(ident)

    async def inactive_orders(**kwargs):
        response = await inactive(**kwargs)
        first = response.orders[0]
        first.status = 'canceled-too-much-slippage'
        first.filled_base_amount = '.01'
        return response

    async def order_trades(**kwargs):
        response = await trades(**kwargs)
        if kwargs['order_index'] == 1:
            trade = response.trades[0]
            trade.size = '.01'
            trade.usd_amount = str(D(trade.price) * D(trade.size))
        return response

    api.account_inactive_orders, api.trades = inactive_orders, order_trades
    bridge.submit, bridge.order_status = lost_first_ack, delayed_lookup
    return bridge, snapshot


@pytest.mark.parametrize('entry_terms', [{}, dict(entry_target_bps='20', wait_until_stopped=True)])
def test_service_completes_partial_ioc_through_signer_and_adapter(tmp_path, entry_terms):
    config, keys = configuration(tmp_path, HL, 'lighter-core-mainnet')
    config['intent']['stepwise'] = dict(mode='DN_PRIVATE_INDEPENDENT_V1',
                                       total_target='.04', per_order_step='.02', maker_timeout_seconds=60, **entry_terms)
    service = LiveService(tmp_path/'private', public_reader=reader,
                          session_factory=lambda v, s: SignerSession(v, s, factory=partial_ioc_factory))
    try:
        service.configure(config)
        for leg, key in enumerate(keys):
            service.setup(leg, key, PASSWORD)
        service.check([PASSWORD]*2)
        service.start([PASSWORD]*2, 'ARM EXACT SCOPED ORDERS')
        deadline = time.monotonic() + 30
        while service.status()['running'] and time.monotonic() < deadline:
            time.sleep(.05)
        state = service.status()['state']
        assert state['status'] == 'COMPLETED_CONFIRMED', state
        assert [D(f['quantity']) for f in state['fills']['hedge']] == [D('.01'), D('.01'), D('.02')]
        assert D(state['residual_base']) == 0
        with sqlite3.connect(service.root/'signer-1'/'orders.sqlite3') as db:
            sent = [json.loads(row[0]) for row in db.execute('SELECT request FROM orders ORDER BY rowid')]
        assert [D(r['quantity']) for r in sent] == [D('.02'), D('.01'), D('.02')]
        assert len({r['client_id'] for r in sent}) == 3
    finally:
        service.close()


@pytest.mark.parametrize('exit_request', [
    dict(min_spread_bps='-100'), dict(target_spread_bps='100')
])
def test_accept_after_deadline_then_close_only_confirmed_inventory(tmp_path, monkeypatch, exit_request):
    from funding_collector.signer_session import ACK
    from funding_collector.stepwise_worker import StepwiseWorker
    from tests_fc.test_spread_exit import exit_factory

    raw, keys = configuration(tmp_path, ENT, 'lighter-rh-mainnet')
    raw['intent'].update(quantity='.08', stepwise=dict(mode='DN_PRIVATE_INDEPENDENT_V1',
                         total_target='.08', per_order_step='.04', maker_timeout_seconds=60))
    for leg in raw['legs']:
        leg['max_quantity'] = '.08'

    submit = StepwiseWorker._submit
    async def cross_deadline(worker, child, label):
        await submit(worker, child, label)
        if label == 'primary' and 'min_spread_bps' not in worker._parent:
            worker._parent['entry_deadline'] = time.time() - 1
            worker._save(worker._parent)
    monkeypatch.setattr(StepwiseWorker, '_submit', cross_deadline)

    def service():
        return LiveService(tmp_path/'private', public_reader=reader,
                           session_factory=lambda v, s: SignerSession(v, s, factory=exit_factory))

    def stopped(runtime):
        deadline = time.monotonic() + 30
        while runtime.status()['running'] and time.monotonic() < deadline:
            time.sleep(.05)
        assert not runtime.status()['running']
        return runtime.status()['state']

    runtime = service()
    try:
        runtime.configure(raw)
        for n, key in enumerate(keys):
            runtime.setup(n, key, PASSWORD)
        runtime.start([PASSWORD]*2, ACK)
        pause = stopped(runtime)
        assert pause['status'] == 'ENTRY_PAUSED'
        assert D(pause['primary_filled']) == D(pause['hedge_filled']) == D('.04')
    finally:
        runtime.close()

    runtime = service()
    try:
        ident = raw['intent']['id']
        session = dict(authority_id='a'*64, epoch=runtime._epoch)
        runtime.entry_decision(ident, 'accept', pause['entry_attempt'], **session)
        runtime.launch_exit(ident, confirmed=True, **exit_request, **session)
        state = stopped(runtime)
        assert D(state['intent']['quantity']) == D('.08')
        assert D(state['accepted_quantity']) == D('.04')
        assert state['exit']['status'] == 'COMPLETED_CONFIRMED', state['exit']
        for leg in range(2):
            with sqlite3.connect(runtime.root/f'exit-signer-{leg}'/'orders.sqlite3') as db:
                orders = [json.loads(row[0]) for row in db.execute('SELECT request FROM orders')]
            assert [(D(o['quantity']), o['reduce_only']) for o in orders] == [(D('.04'), 'True')]
    finally:
        runtime.close()


@pytest.mark.parametrize('pair,independent',[
    ((HL,'lighter-core-mainnet'),False), ((HL,'lighter-rh-mainnet'),False),
    ((ENT,ASTER),False), ((HL,EXT),False),
    (('lighter-rh-mainnet',ENT),True), ((ENT,'lighter-rh-mainnet'),True),
    ((HL,EXT),True), ((EXT,HL),True), ((ENT,ASTER),True), ((ASTER,EXT),True),
])
def test_six_default_actual_sdk_adapters_two_step_worker(tmp_path,pair,independent):
    c,keys=configuration(tmp_path,*pair)
    if independent:
        c['intent']['stepwise']=dict(mode='DN_PRIVATE_INDEPENDENT_V1',total_target='.04',per_order_step='.02')
        c['intent']['side']='sell' if pair[0] in ('lighter-rh-mainnet',EXT,ASTER) else 'buy'
        if set(pair)=={ENT,'lighter-rh-mainnet'}:
            c['intent']['stepwise'].update(pricing_rule='HEDGE_BOUND_V1',buffer_bps='5',maker_timeout_seconds=60)
    move_before_send=pair==(ENT,'lighter-rh-mainnet') and independent
    lost_ack=pair==(ASTER,ENT) and independent
    adapter=moving_maker_factory if move_before_send else lost_ack_factory if lost_ack else factory
    if lost_ack:
        c['intent']['stepwise']['maker_timeout_seconds']=60
    service=LiveService(tmp_path/'private',session_factory=lambda v,s:SignerSession(v,s,factory=adapter),public_reader=reader)
    try:
        service.configure(c)
        for n,key in enumerate(keys):
            if not isinstance(key,str):key={name:str(getattr(key,name)) for name in ('api_key','stark_private_key','stark_public_key','vault')}
            service.setup(n,key,PASSWORD)
        assert service.check([PASSWORD]*2)['checked']
        service.start([PASSWORD]*2,'ARM EXACT SCOPED ORDERS')
        deadline=time.monotonic()+30
        while service.status()['running'] and time.monotonic()<deadline:time.sleep(.05)
        state=service.status()['state']
        assert state and state['status']=='COMPLETED_CONFIRMED',state
        if lost_ack:
            assert [e['event'] for e in state['journal']].count('maker_submit_outcome_pending_verification')==2
        if move_before_send:
            assert [e['event'] for e in state['journal']].count('maker_absent_after_rejection')==1
            assert [e['event'] for e in state['journal']].count('maker_requote_before_send')==1
            assert [e['event'] for e in state['journal']].count('maker_zero_confirmed_requote')==1
        assert D(state['primary_filled'])==D('.04') and D(state['residual_base'])==0
        for n in (0,1):
            with sqlite3.connect(service.root/f'signer-{n}'/'orders.sqlite3') as db:
                expected=3 if move_before_send and n==0 else 2
                assert db.execute('SELECT COUNT(*) FROM orders').fetchone()[0]==expected
                assert len({r[0] for r in db.execute('SELECT id FROM orders')})==expected
                assert json.loads(db.execute('SELECT value FROM budget').fetchone()[0])['total_quantity']=='.04'
                if independent:
                    for (raw,) in db.execute('SELECT request FROM orders'):
                        order=json.loads(raw)
                        assert order['kind']==('LIMIT' if n==0 else 'MARKET')
                        if n==1:
                            assert order['side']!=c['intent']['side']
                            # The venue defines the wire protection; Lighter uses the
                            # executable level itself rather than a wider synthetic limit.
                            market, book, _ = reader(service._config.specs[n])
                            quantity = D(order['quantity'])
                            depth = book.walk(order['side'], quantity, time.time(), 3)
                            assert D(order['price']) == market.market_ioc_price(
                                quantity, order['side'], depth['worst_price'])
        assert state['analytics']['primary']['average_price'] is not None
        assert state['analytics']['hedge']['realized_pnl'] is None
    finally:service.close()
