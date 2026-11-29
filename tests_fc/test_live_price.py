"""Synthetic public-only price reads; no exchange transport."""
import time
from decimal import Decimal
import pytest
from funding_collector.live_markets import MarketDirectory
from funding_collector.domain import Reject
from tests_fc.test_live_markets import adapters, HL, CORE, RH
from tests_fc.test_venue_http import directory_server
from tests_fc.test_live_web_http import login, request


def test_price_reads_only_selected_venue_and_book_time(tmp_path):
    calls=[]
    def factory(root,dep):
        calls.append(dep)
        a=adapters(root,dep)
        original=a.catalog
        a.catalog=lambda:dict(original(),observed_at_unix_s=time.time()-40)
        return a
    row=MarketDirectory(tmp_path,factory=factory).price(HL,'ETH')
    assert set(row)=={'deployment','symbol','asset_id','bid','ask','observed_at','max_age_seconds'}
    assert (row['deployment'],row['symbol'],row['asset_id'],row['bid'],row['ask'])==(HL,'ETH',17,'2999','3001')
    assert time.time()-row['observed_at']<2
    assert calls and set(calls)=={HL}


@pytest.mark.parametrize('deployment,symbol', [
    ('hyperliquid-mainnet-native','XRP'),
    ('entropy-mainnet-io','io:OAI'),
    ('aster-mainnet','DOGEUSDT'),
    ('extended-mainnet-starknet','XRP-USD'),
    ('lighter-core-mainnet','DOGE'),
    ('lighter-rh-mainnet','DOGE'),
])
def test_price_preserves_each_supported_venue_wire_symbol(tmp_path,deployment,symbol):
    from tests_fc.all_venues_probe import public
    calls=[]
    def factory(root,dep):
        calls.append(dep)
        return public(root,dep)
    result=MarketDirectory(tmp_path,factory=factory).price(deployment,symbol)
    assert result['deployment']==deployment and result['symbol']==symbol
    assert Decimal(result['ask'])>Decimal(result['bid'])>0
    assert time.time()-result['observed_at']<2
    assert set(calls)=={deployment}


@pytest.mark.parametrize('fault',['symbol','id','units','inactive','stale','future','crossed','nan','zero','catalog_stale'])
def test_price_rejects_unverified_snapshot(tmp_path,fault):
    def factory(root,dep):
        a=adapters(root,dep)
        old=a.snapshot
        def snapshot(symbol):
            m,b,info=old(symbol)
            if fault=='symbol':m.symbol='OTHER'
            if fault=='id':m.market_id+=1
            if fault=='units':m.raw['quantity_unit']='lots'
            if fault=='inactive':m.raw['status']='inactive'
            if fault=='stale':b.observed_at=time.time()-61
            if fault=='future':b.observed_at=time.time()+100
            if fault=='crossed':b.sides['bids'][0]=(Decimal('9999'),Decimal('1'))
            if fault=='nan':b.sides['bids'][0]=(Decimal('NaN'),Decimal('1'))
            if fault=='zero':b.sides['bids'][0]=(Decimal('0'),Decimal('1'))
            return m,b,info
        a.snapshot=snapshot
        if fault=='catalog_stale':
            oldget=a.client.get
            a.client.get=lambda route:(oldget(route)[0],time.time()-61)
        return a
    with pytest.raises(Reject):MarketDirectory(tmp_path,factory=factory).price(CORE,'ETH')


@pytest.mark.parametrize('symbol',['eth','OTHER','ETH/../../x','https://evil.test','ETH?x=1',''])
def test_price_requires_exact_bounded_symbol(tmp_path,symbol):
    with pytest.raises(Reject):MarketDirectory(tmp_path,factory=adapters).price(HL,symbol)


def test_price_http_auth_shape_independence_and_read_budget(directory_server):
    server,calls=directory_server
    path='/api/live/price?deployment='+HL+'&symbol=ETH'
    assert request(server,path+'&symbol=bad')[0]==401
    assert not calls
    cookie,csrf=login(server)
    for suffix in ('&symbol=ETH','&unknown=x','&deployment='+RH):
        assert request(server,path+suffix,cookie=cookie)[0]==400
    assert request(server,'/api/live/price?deployment='+HL,cookie=cookie)[0]==400
    assert request(server,path,cookie=cookie,headers={'Origin':'https://evil.test'})[0]==403
    for _ in range(14):
        code,headers,row=request(server,path,cookie=cookie)
        assert code==200 and row['bid']=='2999' and headers['Cache-Control']=='no-store'
    assert set(calls)=={HL}
    assert request(server,'/api/live/price?deployment='+CORE+'&symbol=ETH',cookie=cookie)[0]==409
    assert request(server,'/api/live/quote','POST',{},cookie,csrf)[0]==400  # NOT mutation-rate limited
    for _ in range(45):assert request(server,path,cookie=cookie)[0]==200
    assert request(server,path,cookie=cookie)[0]==429


@pytest.mark.parametrize('failure',[False,True])
def test_price_http_revocation_fences_success_and_provider_failure(directory_server,monkeypatch,failure):
    server,_=directory_server
    cookie,_=login(server)
    def read(**kwargs):
        server.sessions.revoke()
        if failure:raise OSError('provider sentinel')
        return {'bid':'1'}
    monkeypatch.setattr(server.service,'price',read)
    assert request(server,'/api/live/price?deployment='+HL+'&symbol=ETH',cookie=cookie)[0]==401
