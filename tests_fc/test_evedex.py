"""Synthetic schema fixtures; all unit tests are offline."""
import copy
from decimal import Decimal
import tempfile
import unittest
from funding_collector.domain import Reject
from funding_collector.evedex import normalize_market, normalize_book


def market():
    return dict(id='eth-usd', name='ETHUSD', type='perpetual-futures',
        **{'from':dict(id='eth',symbol='ETH'), 'to':dict(id='usd',symbol='USD')},
        lotSize=1,multiplier=1,priceIncrement='0.01',quantityIncrement='0.01',
        minQuantity='0.01',maxQuantity='100',minVolume='5',minPrice='100',maxPrice='10000',
        trading='all',marketState='OPEN',matcherState='active',label={'orderBookIndicative':False})


class EvedexTests(unittest.TestCase):
    def test_live_entry_and_observation(self):
        import asyncio
        import json
        from unittest.mock import Mock
        from funding_collector.evedex import LIVE, live_market
        from funding_collector.keystore import _binding, _decode_secret, _encode_secret
        from funding_collector.live import Authority, Order
        from funding_collector.live_evedex import EvedexPrivate, signed_close, signed_limit
        from funding_collector.live_web_service import LiveService

        owner='0x'+'22'*20
        data=dict(owner=owner,api_key='dummy-api',oct_private_key='11'*32)
        secret=LiveService._credential_secret(LIVE,data)
        identity=_binding(LIVE,'user-1',None,secret)
        self.assertEqual(_decode_secret(identity,_encode_secret(identity,secret)),secret)
        m=live_market(dict(market(),maxLeverage=20))
        m.symbol=m.base_asset
        grant=Authority(identity,m.symbol,m.market_id,1,2000,10)
        order=Order('0x'+'a'*32,'sell','.1','1800','1800','LIMIT')
        with tempfile.TemporaryDirectory() as root:
            adapter=EvedexPrivate(identity,secret,m,grant,root,2)
            self.addCleanup(adapter.close)
            # Generated independently with WalletAccount.signLimitOrderV2 from SDK 1.2.17.
            vector=signed_limit(adapter._wallet,'00518:'+'a'*26,'ETHUSD',order,2)
            self.assertEqual(vector['signature'],'0x56f5aa66500fa31887a6348f113ac2ef3614203e86c694173262b4a07e07603a1f49f049b1440026bb932d090142ba0bbac4afa614441a16d8bc679aba65bab91b')
            # @evedex/exchange-crypto 1.1.6 signPositionCloseOrder, same public dummy wallet.
            close = signed_close(adapter._wallet, '00518:'+'a'*26, 'ETHUSD', Decimal('.07'), 2)
            self.assertEqual(close, dict(id='00518:'+'a'*26, instrument='ETHUSD', quantity='0.07', leverage=2,
                chainId='42161', signature='0x9956d85290b1acfdf865e5e48e547c9e9eddbc6b8ef43811066e4839794335bd70d77d2e467a57a87021d7b1fc7271a54a07cee6bd91935824a412f7eb1668721c'))
            stored={}
            def exchange(method,path,body=None):
                if path=='user/me':return dict(id='user-1',wallet=owner,exchangeId=12345,disabledPFTrading=False)
                if path=='user/oct/delegate':return dict(list=[dict(delegate=identity.signer)])
                if path=='position':
                    return dict(list=[dict(user='12345',instrument='BTCUSD',side='SELL',quantity='.02'),
                                      dict(user='12345',instrument='ETHUSD',side='BUY',quantity='0.00')])
                if path=='v2/order/limit':
                    self.assertNotIn('postOnly',body)
                    self.assertEqual(body['timeInForce'],'GTC' if order.kind=='LIMIT' else 'IOC')
                    self.assertEqual(body['limitPrice'],str(order.price))
                    stored.update(body,user='user-1',type='LIMIT',status='FILLED',unFilledQuantity='0')
                    return stored
                if path=='order/'+stored['id']:return stored
                if path=='order/'+stored['id']+'/fill':
                    return [dict(id='t1',fillQuantity='.1',fillPrice='1800',
                                 fee=[dict(coin='usd',quantity='0.01')],createdAt='2026-12-01T01:00:00Z')]
                self.fail((method,path))
            adapter._request=Mock(side_effect=exchange)
            with self.assertRaises(Reject):asyncio.run(adapter.submit(order))
            adapter._request.assert_not_called()
            self.assertEqual(asyncio.run(adapter.positions()),[dict(symbol='BTC',quantity='-0.02')])
            with self.assertRaises(Reject):
                adapter._account_rows([dict(user='12346')], owners=adapter._position_owners)
            grant.arm('ARM EXACT SCOPED ORDERS',lifetime=60)
            for kind,client in [('LIMIT','a'),('MARKET','b')]:
                order=Order('0x'+client*32,'sell','.1','1800','1800',kind)
                self.assertEqual(asyncio.run(adapter.submit(order)),dict(status='ACK_ONLY',filled_base=None))
                status=asyncio.run(adapter.order_status(order.client_id))
                self.assertEqual(status['status'],'filled')
                self.assertEqual(asyncio.run(adapter.fills(status['order_id']))[0]['quantity'],'0.1')
                with self.assertRaises(Reject):asyncio.run(adapter.submit(order))
            adapter._request=Mock(side_effect=TimeoutError())
            with self.assertRaises(Reject):asyncio.run(adapter.fills('00518:'+'a'*26))
            adapter._request.assert_not_called()
        with self.assertRaises(Reject):
            _binding(LIVE,'user-1',None,json.dumps(dict(data,owner=identity.signer)))

    def test_verified_base_units_and_fail_closed_identity(self):
        m=normalize_market(market())
        self.assertEqual((m.base_asset,m.price_step,m.size_step),('ETH',Decimal('.01'),Decimal('.01')))
        m.validate('.02','1800')
        for key,value in [('multiplier',10),('lotSize',10),('type','rfq'),('name','WETHUSD'),('trading','close'),('marketState','CLOSED')]:
            raw=market();raw[key]=value
            with self.subTest(key=key),self.assertRaises(Reject):normalize_market(raw)
        with self.assertRaises(Reject):m.validate('101','1800')

    def test_live_catalog_accepts_unit_altcoins_and_requires_exact_contract_metadata(self):
        from funding_collector.evedex import EvedexLivePublic, LIVE, LivePublicClient
        from funding_collector.live_markets import MarketDirectory
        from unittest.mock import Mock

        sol = dict(market(), id='sol-usd', name='SOLUSD', **{'from': dict(id='sol',symbol='SOL')})
        bad = [dict(sol, lotSize=1000), dict(sol, multiplier=10), dict(sol, type='stocks'),
               dict(sol, matcherState='paused'), dict(sol, name='1000SOLUSD'), dict(sol, id='eth-usd'),
               dict(sol, label=dict(orderBookIndicative=True)), dict(sol, priceIncrement='.000000001')]
        listing, = MarketDirectory._listings(LIVE, dict(markets=[sol]))
        self.assertTrue(listing['supported'])
        self.assertEqual(listing['base'], 'SOL')
        self.assertEqual(int(listing['asset_id']), int.from_bytes(b'sol-usd', 'big'))
        for row in bad:
            with self.subTest(row=row):
                result, = MarketDirectory._listings(LIVE, dict(markets=[row]))
                self.assertFalse(result['supported'])
        with tempfile.TemporaryDirectory() as d:
            params = dict(maxLevel=100, roundPrice='0.1')
            self.assertTrue(LivePublicClient(d).valid_route('market/SOLUSD/deep', params))
            self.assertFalse(LivePublicClient(d).valid_route('market/../SOLUSD/deep', params))
            public = EvedexLivePublic(d)
            public.client.get = Mock(return_value=([sol, sol], 100))
            with self.assertRaises(Reject):
                public.snapshot('SOLUSD')
            public.client.get.assert_called_once_with('market/instrument')

    def test_registry_cli_and_ui_accept_both_roles_without_private_capabilities(self):
        from funding_collector.lighter import default_registry
        from funding_collector.cli import validate_values
        from pathlib import Path
        with tempfile.TemporaryDirectory() as root:
            registry=default_registry(root)
            self.assertEqual(registry.connection('evedex').deployment.id,'production-161803')
            self.assertFalse(registry.capabilities('evedex').execution)
            for primary,hedge,a,b in [('evedex','core','ETHUSD','ETH'),('core','evedex','ETH','ETHUSD')]:
                for direction in ['long','short']:
                    values=dict(strategy_mode='DN_FULL_LIMIT_MARKET_V3', primary_venue=primary,
                        hedge_venue=hedge,market=a,hedge_market=b,direction=direction,
                        execution='post-only',quantity='.02',max_notional_usd='100',max_roundtrip_cost_usd='10',
                        max_book_age_seconds='30',primary_fee_bps='1.5',hedge_fee_bps='4.5')
                    self.assertTrue(validate_values(values))
            html=(Path(__file__).resolve().parents[1]/'funding_collector/ui/index.html').read_text()
            self.assertEqual(html.count('<option value="evedex">'),2)

    def test_book_exchange_time_not_receipt_and_bounded_depth(self):
        raw={'t':1000000,'asks':[{'price':'1800.01','quantity':'2'}],'bids':[{'price':'1800','quantity':'2'}]}
        b=normalize_book(raw,1001)
        self.assertEqual(b.observed_at,1000)
        self.assertEqual(b.walk('sell','.02',1001,5)['vwap'],Decimal('1800'))
        with self.assertRaises(Reject):b.walk('buy','.02',1006,5)
        raw['t']=1010000
        with self.assertRaises(Reject):normalize_book(raw,1001)

    def test_live_snapshot_after_slow_depth_response(self):
        import json
        from unittest.mock import MagicMock, patch
        from funding_collector.evedex import EvedexLivePublic

        depth = dict(t=1007834, asks=[dict(price='1801', quantity='1')],
                     bids=[dict(price='1800', quantity='1')])
        response = MagicMock(status=200, headers={})
        response.__enter__.return_value = response
        with tempfile.TemporaryDirectory() as root:
            public = EvedexLivePublic(root)
            with patch.object(public, 'catalog', return_value=dict(markets=[market()])), \
                    patch('urllib.request.OpenerDirector.open', return_value=response), \
                    patch('funding_collector.public.time.time',
                          side_effect=[1000, 1012.18, 1013, 1013.1, 1014, 1014.1]):
                response.read.return_value = json.dumps(depth).encode()
                _, stale, _ = public.snapshot('ETHUSD')
                self.assertEqual(stale.observed_at, 1000)
                with self.assertRaisesRegex(Reject, 'stale'):
                    stale.walk('buy', '.02', 1012.18, 3)

                response.read.return_value = json.dumps(dict(depth, t=1013000)).encode()
                _, fresh, _ = public.snapshot('ETHUSD')
                self.assertEqual(fresh.walk('buy', '.02', 1013.1, 3)['vwap'], 1801)

                response.read.return_value = json.dumps(dict(depth, t=1020000)).encode()
                with self.assertRaisesRegex(Reject, 'timestamp invalid/future'):
                    public.snapshot('ETHUSD')
