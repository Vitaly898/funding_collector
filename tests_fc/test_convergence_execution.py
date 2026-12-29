"""Exercise the real launch route and worker, with offline books, candles and signers."""
import asyncio
from contextlib import closing
from dataclasses import replace
from decimal import Decimal
import math
import sys
from threading import Event, Thread
from types import SimpleNamespace
import time

import pytest

from funding_collector.convergence import HOUR, HORIZON, WINDOW
from funding_collector.convergence_worker import ConvergenceRun
from funding_collector.domain import Reject
from funding_collector.live_strategies import StrategyService
from funding_collector.live_web import make_server
from funding_collector.web_auth import initialize_owner
from tests_fc.test_live_web_http import login, request
from tests_fc.test_stepwise_entry import sample


@pytest.mark.parametrize('exit_reason', ['target', 'timeout', 'incomplete_hedge', 'restart'])
def test_launch_waits_for_new_close_and_trades_two_nominals(tmp_path, monkeypatch, exit_reason):
    venue = 'aster-mainnet'
    ident = 'div-'+'1'*32
    legs = [dict(symbol=s, asset_id=n) for n,s in enumerate(('UNIUSDT','TAOUSDT'))]
    orders, positions, cancel_requests = [], {}, []
    checked, deliver = Event(), Event()
    now = [int(time.time())//HOUR*HOUR]
    signal_at = now[0]+HOUR

    def candles(config, end, *, count=None):
        assert config['identity']['deployment']==venue
        assert config['legs']==legs
        if end==signal_at:
            checked.set()
            assert deliver.wait(10)
            return [0.]*(WINDOW+1)+[math.log(1.02)]
        assert count==1
        return [0.]

    original = ConvergenceRun.__init__
    monkeypatch.setattr(ConvergenceRun, '__init__', lambda self, service, state:
                        original(self, service, state, clock=lambda:now[0], candles=candles))

    def snapshot(spec):
        a = spec.symbol=='UNI'
        market, book, meta = sample('101.99' if a else '99.99', '102' if a else '100', asset=spec.asset_id)
        market.symbol=spec.symbol
        return market, book, meta

    class Signer:
        supports_target_exit = True

        def __init__(self, vault, spec):
            self.spec, self.authority = spec, spec.authority()

        def unlock_readonly(self, password, *, lifetime):
            assert password=='synthetic-test-password'

        def unlock(self, password, *, confirmation, lifetime):
            self.unlock_readonly(password,lifetime=lifetime)
            self.authority.arm(confirmation,lifetime=lifetime)

        def close(self):
            self.authority.lock()

        async def registration(self):
            return True

        async def positions(self):
            # Return only this market (like Extended).
            return [dict(symbol=self.spec.symbol, quantity=positions.get(self.spec.symbol, 0))]

        async def open_orders(self):
            return []

        async def leverage_state(self):
            now[0] = signal_at
            return dict(maximum='10')

        async def apply_leverage(self):
            assert self.spec.leverage==3

        async def submit(self, order):
            self.authority.check(self.spec.identity, self.spec.symbol, self.spec.asset_id, order)
            with pytest.raises(Reject):
                self.authority.check(self.spec.identity,self.spec.symbol,self.spec.asset_id,
                                     replace(order,quantity=order.quantity/2))
            assert all(old.client_id!=order.client_id for old in orders)
            orders.append(order)
            if order.kind=='LIMIT':
                # Lost acknowledgement: observe the write-ahead order; never replay it.
                if exit_reason=='restart':
                    server.service._convergence_runs[ident].halt.set()
                raise OSError('synthetic acknowledgement lost')
            return dict(status='ACK_ONLY')

        async def cancel_maker(self, cid):
            assert self.spec.exact_order.client_id==cid
            cancel_requests.append(cid)

        async def observe_convergence(self):
            o=self.spec.exact_order
            assert o in orders
            qty=o.quantity
            if o.kind=='LIMIT':
                qty=Decimal('2')
                if not cancel_requests:
                    return dict(status='partially_filled',settled=False,fills=[dict(quantity=str(qty))])
            elif not o.reduce_only:
                if exit_reason=='incomplete_hedge':
                    qty/=2
                now[0]=signal_at+(HORIZON if exit_reason=='timeout' else HOUR)
            positions[self.spec.symbol]=positions.get(self.spec.symbol,0)+qty*(1 if o.side=='buy' else -1)
            return dict(status='filled' if qty==o.quantity else 'canceled', settled=True,
                        fills=[dict(id=o.client_id,quantity=str(qty),price=str(o.price),fee='0',fee_currency='USDT')])

    initialize_owner(tmp_path,'synthetic-owner-password')
    server=make_server(tmp_path,port=0,service_factory=lambda path:StrategyService(
        path, public_reader=snapshot, session_factory=Signer))
    thread=Thread(target=server.serve_forever)
    thread.start()
    service=server.service
    try:
        catalog=service.prepare(None,venue,'0x'+'11'*20,None,'02'*32,'synthetic-test-password')['connection_catalog']
        monkeypatch.setattr(service,'venue_markets',lambda dep:dict(
            markets=[dict(leg,supported=True) for leg in legs]))
        cookie,csrf=login(server)
        config=dict(identity=catalog[0],legs=legs,notional_usd='500',leverage=3)
        def post(route,body):
            return request(server,'/api/live/'+route,'POST',body,cookie,csrf)
        assert post('save-convergence',dict(config=config,revision=0))[0]==200
        body=dict(strategy_id=ident,revision=1,positions_flat_confirmed=True)
        assert post('launch-convergence',dict(body,positions_flat_confirmed=False))[0]==409
        code,_,status=post('launch-convergence',body)
        assert code==200 and status['convergence_runs'][0]['phase']=='WAITING'
        assert checked.wait(5) and not orders
        assert post('launch-convergence',dict(body,strategy_id='div-'+'2'*32))[0]==409
        deliver.set()
        run=service._convergence_runs[ident]
        run.thread.join(10)
        if exit_reason=='restart':
            assert not run.running and len(orders)==1 and run.state['pending']['order']['client_id']==orders[0].client_id
            server.shutdown();server.server_close();thread.join()
            server=make_server(tmp_path,port=0,service_factory=lambda path:StrategyService(
                path, public_reader=snapshot, session_factory=Signer))
            service=server.service
            run=service._convergence_runs[ident]
            assert not run.running and run.state['signal']['at']==signal_at
            thread=Thread(target=server.serve_forever)
            thread.start()
            cookie,csrf=login(server)
            assert post('resume-convergence',dict(strategy_id=ident,confirmed=True))[0]==200
            run.thread.join(10)
        assert not run.running and run.state['phase']=='DONE',run.summary()
        assert run.state['reason']==('target' if exit_reason=='restart' else exit_reason)
        assert len(orders)==4 and cancel_requests==[orders[0].client_id]
        maker,hedge,close_a,close_b=orders
        assert (maker.kind,maker.side,maker.quantity)==('LIMIT','sell',Decimal('4.90'))
        assert (hedge.kind,hedge.side,hedge.quantity)==('MARKET','buy',Decimal('2.04'))
        assert close_a.reduce_only and close_a.quantity==2
        assert close_b.reduce_only and close_b.quantity==hedge.quantity/(2 if exit_reason=='incomplete_hedge' else 1)
        assert not any(positions.values())
        assert post('launch-convergence',body)[0]==200 and len(orders)==4
        detail=service.trade_history(ident)
        assert len(detail['fills'])==4 and detail['convergence']
    finally:
        deliver.set()
        server.shutdown();server.server_close();thread.join()
    with closing(StrategyService(tmp_path)) as restored:
        assert restored.trade_history(ident)==detail


def test_unknown_reservation_requires_terminal_trade_proof(tmp_path):
    from funding_collector.live import Identity, Order, OrderLedger
    from funding_collector.signer_session import observe_convergence_order

    identity=Identity('aster-mainnet','0x'+'11'*20,'0x'+'22'*20)
    order=Order('0x'+'ab'*16, 'buy','2','10','10','LIMIT')
    with closing(OrderLedger(tmp_path/'signer',identity)) as ledger:
        ledger.bind_nonce_history(tmp_path)
        trades=[]
        async def status(cid):
            assert cid==order.client_id
            return dict(status='canceled',order_id=7,filled_base='1')
        async def fills(oid):
            assert oid==7
            return trades
        bridge=SimpleNamespace(ledger=ledger,order_status=status,fills=fills)
        def observe():
            return asyncio.run(observe_convergence_order(bridge,order))
        assert observe()['status']=='unreserved'
        ledger.reserve(order,1)
        ledger.status(order.client_id,'UNKNOWN')
        assert not observe()['settled']
        assert ledger.db.execute('SELECT status FROM orders').fetchone()==('UNKNOWN',)
        trades.append(dict(id='trade',quantity='1',price='10',fee='0',fee_currency='USDT'))
        assert observe()==dict(status='canceled',settled=True,fills=trades)
        assert ledger.db.execute('SELECT status FROM orders').fetchone()==('CONFIRMED',)
        trades.append(dict(trades[0]))
        with pytest.raises(Reject):
            observe()


def convergence_signer_factory(spec, secret):
    """Runs inside the production signer subprocess, using only local observations."""
    from funding_collector.live import OrderLedger
    from funding_collector.operation_history import account_history_root
    from tests_fc.test_signer_session import dummy_factory

    bridge, snapshot = dummy_factory(spec, secret)
    bridge.supports_target_exit = True
    bridge.ledger = OrderLedger(spec.journal, spec.identity)
    bridge.ledger.bind_nonce_history(account_history_root(spec.journal))

    async def submit(order):
        bridge.ledger.reserve(order, 1)
        return dict(status='ACK_ONLY', filled_base=None)

    async def observe(client_id):
        assert client_id == spec.exact_order.client_id
        return dict(status='FILLED', order_id=12, filled_base=None, cumulative_base='.02')

    async def fills(oid):
        assert oid == 12
        return [dict(id='fill', quantity='.02', price='3000', fee=None, fee_currency=None)]

    async def leverage(target):
        assert target == 3
        return dict(current='3', maximum='5', mode='cross', effective='3')

    async def cancel(client_id, oid):
        raise AssertionError('terminal maker must not be canceled')

    bridge.submit, bridge.order_status, bridge.fills = submit, observe, fills
    bridge.leverage_state, bridge.cancel_maker = leverage, cancel
    return bridge, snapshot


@pytest.mark.skipif(sys.platform!='linux', reason='signer requires Linux process isolation')
def test_exact_order_rpc_survives_signer_restart(tmp_path):
    from funding_collector.keystore import KeyStore, _binding
    from funding_collector.live import Order
    from funding_collector.signer_session import ACK, ConvergenceSpec, SignerSession
    from tests_fc.test_signer_session import DUMMY, PASSWORD

    identity = _binding('lighter-core-mainnet', '123', 4, DUMMY)
    vault = KeyStore(tmp_path/'vault')
    vault.create(identity, DUMMY, PASSWORD)
    order = Order('0x'+'25'*16, 'buy', '.02', '3000', '3000', 'LIMIT')
    spec = ConvergenceSpec(identity, 'ETH', 0, '.02', '61', '50', str(tmp_path/'signer-0'),
                           str(tmp_path/'public'), leverage=3, exact_order=order)
    with SignerSession(vault, spec, factory=convergence_signer_factory) as session:
        session.unlock(PASSWORD, confirmation=ACK, lifetime=30)
        assert session.supports_target_exit
        asyncio.run(session.apply_leverage())
        assert asyncio.run(session.submit(order))['status']=='ACK_ONLY'
    with SignerSession(vault, spec, factory=convergence_signer_factory) as recovered:
        recovered.unlock(PASSWORD, confirmation=ACK, lifetime=30)
        result = asyncio.run(recovered.observe_convergence())
        assert result['settled'] and result['fills'][0]['quantity']=='.02'
