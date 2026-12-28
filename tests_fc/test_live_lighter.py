"""Offline real Lighter SDK signer contracts. Obvious dummy key only."""
import asyncio
import hashlib
import json
import socket
import tempfile
import threading
import unittest
from decimal import Decimal as D
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch
from funding_collector.domain import Reject


class LighterPrivateTests(unittest.TestCase):
    def test_unsent_order_keeps_its_id_and_budget_across_new_operations(self):
        from pathlib import Path
        from contextlib import closing
        from funding_collector.live import Identity, Order, OrderLedger
        identity=Identity('lighter-core-mainnet','123','dummy',4)
        first=Order('0x'+'11'*16,'buy',D('.1'),D('100'),D('100'),'LIMIT')
        second=Order('0x'+'22'*16,'buy',D('.1'),D('100'),D('100'),'LIMIT')
        with tempfile.TemporaryDirectory() as root:
            root=Path(root)
            with closing(OrderLedger(root/'first',identity)) as ledger:
                ledger.bind_nonce_history(root)
                ledger.reserve(first,20,lighter_dispatch=True)
            with closing(OrderLedger(root/'second',identity)) as ledger:
                ledger.bind_nonce_history(root)
                with self.assertRaisesRegex(Reject,'already consumed'):
                    ledger.reserve(first,20,lighter_dispatch=True)
                ledger.reserve(second,20,lighter_dispatch=True)
                history=ledger.nonce_history
                with self.assertRaisesRegex(Reject,'no longer prepared'):
                    history.lighter_sending(first.client_id,'ab'*40,14)
                history.lighter_sending(second.client_id,'cd'*40,14)
                self.assertFalse(history.lighter_ready(20))
            with closing(OrderLedger(root/'first',identity)) as ledger:
                self.assertEqual(ledger.db.execute('SELECT id,nonce,status FROM orders').fetchall(),
                                 [(first.client_id,20,'PENDING')])

    def test_cancel_crash_boundaries_and_same_key_recovery(self):
        from pathlib import Path
        from contextlib import closing
        from funding_collector.live import Identity
        from funding_collector.live_lighter import LighterPrivate
        from funding_collector.operation_history import NonceHistory

        identity=Identity('lighter-rh-mainnet','123','dummy',6)
        tx_hash='ab'*40
        async def run(root):
            bridge=object.__new__(LighterPrivate)
            bridge.identity=identity
            bridge.market=NS(market_id=7)
            bridge._native_lock=threading.RLock()
            bridge.order_status=AsyncMock(return_value=dict(status='filled',order_id=11))
            api=NS(next_nonce=AsyncMock(return_value=NS(code=200,nonce=314)),send_tx=AsyncMock(side_effect=TimeoutError),
                   tx=AsyncMock())
            signer=bridge.signer=NS(tx_api=api,sign_cancel_order=Mock(return_value=(None,None,None,'failed')))
            with closing(NonceHistory(root,identity)) as history:
                bridge.ledger=NS(nonce_history=history)
                await bridge.cancel_maker('already-filled',11)
                api.next_nonce.assert_not_awaited()
                bridge.order_status.return_value['status']='open'
                with self.assertRaisesRegex(Reject,'signing failed'):
                    await bridge.cancel_maker('first',11)
                api.send_tx.assert_not_awaited()
            with closing(NonceHistory(root,identity)) as history:
                bridge.ledger.nonce_history=history
                self.assertEqual(await bridge.ready_nonce(),314)
                with self.assertRaisesRegex(Reject,'already consumed'):
                    await bridge.cancel_maker('first',11)
                signer.sign_cancel_order.return_value=(15,'private-signed-payload',tx_hash,None)
                bridge.order_status.return_value['order_id']=12
                with self.assertRaises(TimeoutError):await bridge.cancel_maker('second',12)
                self.assertEqual(history.db.execute('SELECT id,phase,tx_hash FROM lighter_dispatch ORDER BY rowid').fetchall(),
                    [('cancel:first','unsent',None),('cancel:second','sending',tx_hash)])
            with closing(NonceHistory(root,identity)) as history:
                bridge.ledger.nonce_history=history
                tx=NS(code=200,hash=tx_hash,type=15,account_index=123,api_key_index=5,nonce=314)
                api.tx.return_value=tx
                with self.assertRaisesRegex(Reject,'lighter_nonce_conflict'):await bridge.ready_nonce()
                api.tx.assert_awaited_once_with(by='hash',value=tx_hash)
                tx.api_key_index=6
                api.next_nonce.side_effect=[NS(code=200,nonce=n) for n in (314,314,315)]
                self.assertEqual(await bridge.ready_nonce(),315)
                api.send_tx.assert_awaited_once()
                history.reserve('legacy',315)
                api.next_nonce.side_effect=None
                api.next_nonce.return_value.nonce=315
                with self.assertRaisesRegex(Reject,'lighter_nonce_conflict'):await bridge.ready_nonce()
        with tempfile.TemporaryDirectory() as root:asyncio.run(run(Path(root)))

    def test_status_uses_owned_active_order_before_reading_history(self):
        from funding_collector.live_lighter import LighterPrivate
        async def run():
            bridge=object.__new__(LighterPrivate)
            bridge.identity=NS(account='123')
            bridge.market=NS(market_id=7)
            bridge._order_stream=None
            bridge._mapped=Mock(return_value=4)
            bridge._auth=Mock(return_value='offline')
            order=NS(client_order_index=4,order_index=8,owner_account_index=123,market_index=7,
                     status='open',filled_base_amount='0')
            active=AsyncMock(return_value=NS(code=200,orders=[order]))
            inactive=AsyncMock(return_value=NS(code=200,orders=[order],next_cursor=None))
            bridge.signer=NS(order_api=NS(account_active_orders=active,account_inactive_orders=inactive))
            self.assertEqual(await bridge.order_status('owned'),dict(status='open',order_id=8,filled_base='0'))
            order.owner_account_index=999
            with self.assertRaises(Reject):
                await bridge.order_status('owned')
            inactive.assert_not_awaited()
            order.owner_account_index=123
            order.status='filled'
            order.filled_base_amount='0.5'
            active.return_value.orders=[NS(client_order_index=5)]
            self.assertEqual(await bridge.order_status('owned'),dict(status='filled',order_id=8,filled_base='0.5'))
            inactive.assert_awaited_once()
        asyncio.run(run())

    def test_market_ioc_bounds_round_inside_venue_notional_and_wire_limits(self):
        from funding_collector.lighter import normalize_market, market_ioc_bound
        market=normalize_market(dict(symbol='SNDK',market_id=4110,market_type='perp',status='active',
            supported_size_decimals=4,supported_price_decimals=2,min_base_amount='.08',
            min_quote_amount='10',order_quote_limit='25000000'))
        self.assertEqual(market_ioc_bound(market,D('.5'),'buy'),D('42949672.95'))
        self.assertEqual(market_ioc_bound(market,D('.5'),'sell'),D('20'))
        self.assertEqual(market_ioc_bound(market,D('3'),'buy'),D('8333333.33'))
        self.assertEqual(market_ioc_bound(market,D('3'),'sell'),D('3.34'))
        self.assertEqual(market.market_ioc_price(D('.5'),'buy',D('89.01')),D('89.01'))
        self.assertEqual(market.market_ioc_price(D('.5'),'sell',D('88.90')),D('88.90'))
        with self.assertRaises(Reject):
            market.market_ioc_price(D('.5'),'sell',D('19.99'))

    def test_real_signer_integer_units_postonly_market_protection_and_durable_id_mapping(self):
        import lighter
        from funding_collector.live import Identity,Authority,Order
        from funding_collector.live_lighter import LighterPrivate
        from funding_collector.lighter import normalize_market
        async def run(root):
            key='01'*40  # non-secret obvious local test key, never submit
            s=lighter.SignerClient('https://mainnet.zklighter.elliot.ai',123,{4:key},
                    nonce_management_type=lighter.nonce_manager.NonceManagerType.NONE,chain_id=304)
            i=Identity('lighter-core-mainnet','123',hashlib.sha256(bytes.fromhex(key)).hexdigest(),4)
            a=Authority(i,'ETH',0,D('.1'),D('500'),D('50'));a.arm('ARM EXACT SCOPED ORDERS',lifetime=10)
            m=normalize_market(dict(symbol='ETH',market_id=0,market_type='perp',status='active',
                     supported_size_decimals=4,supported_price_decimals=2,min_base_amount='.001',min_quote_amount='10'))
            acc=NS(account=AsyncMock(return_value=NS(code=200,accounts=[NS(account_index=123,positions=[])])))
            b=LighterPrivate(s,acc,i,m,a,root)
            s.tx_api.next_nonce=AsyncMock(return_value=NS(nonce=1,code=200))
            s.tx_api.send_tx=AsyncMock(return_value=NS(code=200,tx_hash='dummy-response-hash'))
            signed=[]
            original=s.sign_create_order
            def sign(**kw):
                out=original(**kw)
                self.assertIsNone(out[3]);signed.append((kw,json.loads(out[1])))
                return out
            with patch.object(s,'sign_create_order',side_effect=sign):
                ack=await b.submit(Order('0x'+'ab'*16,'buy',D('.02'),D('3000'),D('3000'),'LIMIT'))
                self.assertEqual(ack['status'],'ACK_ONLY');self.assertIsNone(ack['filled_base'])
                with self.assertRaises(Reject):await b.submit(Order('0x'+'ab'*16,'buy',D('.02'),D('3000'),D('3000'),'LIMIT'))
                s.tx_api.next_nonce.return_value=NS(nonce=2,code=200)
                await b.submit(Order('0x'+'cd'*16,'sell',D('.02'),D('2990'),D('3000'),'MARKET'))
                a.allow_close=True
                s.tx_api.next_nonce.return_value=NS(nonce=3,code=200)
                await b.submit(Order('0x'+'ef'*16,'buy',D('.02'),D('3000'),D('3000'),'MARKET',reduce_only=True))
                self.assertTrue(signed[-1][0]['reduce_only'])
                self.assertEqual(signed[-1][0]['integrator_account_index'],0)
                from funding_collector.lighter import market_ioc_bound
                a.independent=True
                s.tx_api.next_nonce.return_value=NS(nonce=4,code=200)
                wide_buy=market_ioc_bound(m,D('.02'),'buy')
                wide_ack=await b.submit(Order('0x'+'aa'*16,'buy',D('.02'),wide_buy,D('3000'),'MARKET'))
                self.assertEqual(wide_ack['status'],'ACK_ONLY')
                self.assertEqual(signed[-1][1]['Price'],2**32-1)
            k,tx=signed[0]
            self.assertEqual((k['base_amount'],k['price'],k['time_in_force'],k['order_type']),(200,300000,2,0))
            self.assertEqual((k['nonce'],k['api_key_index'],k['integrator_account_index']),(1,4,0))
            self.assertEqual(tx['AccountIndex'],123);self.assertEqual(tx['ApiKeyIndex'],4)
            self.assertEqual(tx['BaseAmount'],200);self.assertEqual(tx['ClientOrderIndex'],ack['client_order_index'])
            k,_=signed[1];self.assertEqual((k['order_type'],k['time_in_force'],k['order_expiry'],k['price']),(1,0,0,299000))
            self.assertNotEqual(signed[0][0]['client_order_index'],k['client_order_index'])
            s.order_api.account_active_orders=AsyncMock(return_value=NS(code=200,orders=[]))
            s.order_api.account_inactive_orders=AsyncMock(return_value=NS(code=200,orders=[],next_cursor=None))
            self.assertEqual(await b.positions(),[])
            self.assertEqual(await b.open_orders(),[])
            self.assertEqual((await b.order_status('0x'+'ab'*16))['status'],'UNKNOWN')
            s.order_api.trades=AsyncMock(return_value=NS(code=200,next_cursor=None,trades=[NS(
                trade_id=9,market_id=0,ask_account_id=123,bid_account_id=321,ask_id=7,bid_id=8,
                is_maker_ask=False,size='.02',price='3000',usd_amount='60',taker_fee=200,maker_fee=0,
                integrator_taker_fee=0,integrator_maker_fee=0)]))
            fills=await b.fills(7)
            self.assertEqual(fills[0]['fee'],'0.012')
            trade=s.order_api.trades.return_value.trades[0]
            trade.integrator_taker_fee=None
            trade.ask_client_id=signed[1][0]['client_order_index']  # our sell
            self.assertEqual((await b.fills(7))[0]['fee'],'0.012')
            trade.ask_client_id=ack['client_order_index']  # our buy, not this side
            self.assertIsNone((await b.fills(7))[0]['fee'])
            trade.ask_client_id=signed[1][0]['client_order_index']
            trade.integrator_taker_fee_collector_index=123
            self.assertIsNone((await b.fills(7))[0]['fee'])
            trade.integrator_taker_fee_collector_index=None
            trade.taker_fee=None
            self.assertIsNone((await b.fills(7))[0]['fee'])
            b.close();await s.close()
        with tempfile.TemporaryDirectory() as root,patch.object(socket.socket,'connect',side_effect=AssertionError('NO NETWORK')):
            asyncio.run(run(root))
