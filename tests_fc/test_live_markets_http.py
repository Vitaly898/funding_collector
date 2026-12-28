"""Authenticated directory routes use the normal owner/CSRF boundary."""
import json
from urllib.parse import urlencode

from funding_collector import spread_history
from funding_collector.spread_history import CandleHistory, read_spread_history
from tests_fc.test_live_web_http import server,request,login

def test_markets_and_quote_auth_csrf_and_exact_payload(server):
    server.sessions.ttl=30
    server.service.markets=lambda primary,hedge:dict(pairs=[],primary=primary,hedge=hedge)
    server.service.quote=lambda **kw:dict(legs=[],base=kw['primary_symbol'],quantity=kw.get('preview_quantity'))
    for path,body in [('/api/live/markets',dict(primary='a',hedge='b')),
                      ('/api/live/quote',dict(primary='a',hedge='b',primary_symbol='ETH',hedge_symbol='ETH',side='buy',offset_pct='1',protection_bps='50'))]:
        assert request(server,path,'POST',body)[0]==401
        cookie,csrf=login(server)
        assert request(server,path,'POST',body,cookie)[0]==403
        assert request(server,path,'POST',body,cookie,csrf)[0]==200
        assert request(server,path,'POST',dict(body,secret='never'),cookie,csrf)[0]==400
        if path.endswith('/quote'):
            assert request(server,path,'POST',dict(body,preview_quantity='2.5'),cookie,csrf)[2]['quantity']=='2.5'


def test_spread_history_is_read_only_scoped_by_both_markets_and_direction(server,tmp_path):
    server.sessions.ttl=30
    server.service.spread_history=lambda **scope:read_spread_history(tmp_path,**scope)
    scope=dict(primary='hyperliquid-mainnet-native',hedge='lighter-core-mainnet',
               primary_symbol='AVNT',hedge_symbol='AVNT',side='sell')
    url='/api/live/spread-history?'
    assert request(server,url+urlencode(scope))[0]==401
    cookie,_=login(server)
    path=tmp_path/'spread-history'/scope['primary']/'AVNT'/scope['hedge']/'AVNT'/'sell.json'
    path.parent.mkdir(parents=True)
    payload={'points':[[1800,0.12],[3600,-0.05]]}
    path.write_text(json.dumps(payload))
    assert request(server,url+urlencode(scope),cookie=cookie)[2]==payload
    assert request(server,url+urlencode(dict(scope,side='buy')),cookie=cookie)[2]=={'points':[]}
    assert request(server,url+urlencode(dict(scope,primary_symbol='..')),cookie=cookie)[0]==400
    path.write_text(json.dumps({'points':[[1800,0.12],[1800,-0.05]]}))
    assert request(server,url+urlencode(scope),cookie=cookie)[0]==400


def test_spread_download_aligns_closed_bars_and_reuses_them_for_the_other_side(tmp_path,monkeypatch):
    monkeypatch.setattr(spread_history.time,'time',lambda:3650)
    calls=[]

    def candles(directory,venue,symbol,start,end):
        calls.append((venue,symbol,end))
        if venue==spread_history.HL:
            return [(900000,100),(1800000,110),(2700000,100),(3600000,100)]
        return [(900000,110),(2700000,80),(3600000,500)]

    monkeypatch.setattr(spread_history,'_candles',candles)
    service=CandleHistory(tmp_path)
    scope=(spread_history.HL,'lighter-rh-mainnet','XMR','XMR')
    try:
        buy=service.spread(*scope,'buy')
        sell=service.spread(*scope,'sell')
    finally:
        service.close()

    assert buy['source']==sell['source']=='exchanges'
    assert [row[0] for row in buy['points']]==[1800,3600]
    assert [row[0] for row in sell['points']]==[1800,3600]
    assert [round(row[1],6) for row in buy['points']]==[10,-20]
    assert [round(row[1],6) for row in sell['points']]==[-9.090909,25]
    assert len(calls)==2


def test_retry_a_temporary_failure_only_on_the_affected_venue(tmp_path, monkeypatch):
    from collections import Counter
    calls = Counter()
    def candles(directory, venue, symbol, start, end):
        calls[venue] += 1
        if venue == spread_history.HL and calls[venue] == 1:
            raise TimeoutError()
        return [((end-900)*1000, '100')]
    monkeypatch.setattr(spread_history, '_candles', candles)
    history = CandleHistory(tmp_path)
    try:
        result = history.spread(spread_history.HL, 'lighter-core-mainnet', 'ETH', 'ETH', 'sell',
                                period_days=1, history_entry_pct=0, history_exit_pct=0)
        assert result['source'] == 'exchanges' and len(result['points']) == 1
        assert calls == {spread_history.HL: 2, 'lighter-core-mainnet': 1}
    finally:
        history.close()


def test_evedex_and_lighter_chart_uses_trade_closes_across_page_boundaries(monkeypatch):
    from datetime import datetime
    from types import SimpleNamespace

    start = 1800000
    end = start + 1001 * 900
    directory = SimpleNamespace(venue=lambda _: {'markets': [
        {'symbol': 'SOL', 'asset_id': 2, 'supported': True}]})

    def request_page(url, *, params=None, bearer=None):
        if url.endswith('/auth'):
            return {'accessToken': 'guest'}
        if url.endswith('/history/SOLUSD/list'):
            assert bearer == 'guest' and params['group'] == '15m' and params['fillingGaps'] == 'false'
            first = int(datetime.fromisoformat(params['after']).timestamp())
            stop = int(datetime.fromisoformat(params['before']).timestamp()) + 1
            assert (stop-first)//900 == params['limit'] <= 1000
            return [[t*1000, 100, 105, 115, 98, 50, int(t != start)] for t in range(first, stop, 900)]
        assert url.endswith('/candles') and params['market_id'] == 2 and bearer is None
        assert params['count_back'] <= 500
        return {'code': 200, 'r': '15m', 'c': [{'t': t, 'c': 106} for t in range(
            params['start_timestamp'], params['end_timestamp']+1, 900000)]}

    monkeypatch.setattr(spread_history, '_request', request_page)
    for venue, symbol, first, close in [(spread_history.EVEDEX, 'SOLUSD', start+900, 105),
                                        ('lighter-rh-mainnet', 'SOL', start, 106)]:
        rows = spread_history._candles(directory, venue, symbol, start, end)
        assert rows == [(t*1000, close) for t in range(first, end, 900)]
