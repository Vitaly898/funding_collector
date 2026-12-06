"""Deterministic public-source contracts. No exchange/account transport."""
import copy
from decimal import Decimal
from datetime import datetime, timezone

import pytest

NOW = 1796483160.0  # 56 seconds after the upstream AT; not a future fixture.
AT = '2026-12-05T15:05:04Z'
FUND = 'https://fund.thevsedefi.xyz/api/screener'
PULSE = 'https://rwa.perpetualpulse.xyz/api/'


def row(**kw):
    return dict(dict(s='ETH', a='lighter', b='lighter_rh', sh=0,
                     n=-0.3, r4=0.123, d4=0.2, c7=1, k4=0.7), **kw)


def directory(rows=None, *, clock=lambda: NOW, transport=None):
    from funding_collector.entry_sources import EntrySourceDirectory
    data = dict(generated_at=AT, unit='bps/hr', truncated=True,
                rows=[row()] if rows is None else rows)
    def fetch(url):
        if url == FUND:
            return copy.deepcopy(data)
        raise OSError('synthetic unavailable')
    return EntrySourceDirectory(clock=clock, transport=transport or fetch)


@pytest.mark.parametrize('sh,usual,short', [(0, 0.123, 'lighter'), (1, 0.123, 'lighter_rh'),
                                          (0, -0.123, 'lighter_rh'), (1, -0.123, 'lighter')])
def test_funding_direction_and_decimal_apr_contract(sh, usual, short):
    result = directory([row(sh=sh, r4=usual)]).snapshot()
    assert result['version'] == 1 and result['read_only'] is True
    source = result['sources']['funding']
    assert source['state'] == 'ok' and source['as_of'] == AT
    assert source['unit'] == 'bps/hr' and source['truncated'] is True
    assert source['limited'] is False and source['total_rows'] == 1
    r = source['rows'][0]
    assert r['short_venue'] == short
    assert r['long_venue'] != short
    assert r['deployment_a'] == 'lighter-core-mainnet'
    assert r['deployment_b'] == 'lighter-rh-mainnet'
    assert r['short_deployment'] == ('lighter-core-mainnet' if short == 'lighter' else 'lighter-rh-mainnet')
    assert r['execution_supported'] is True
    assert Decimal(str(r['apr_4d_pct'])) == abs(Decimal(str(usual))) * Decimal('87.6')
    assert r['usual_4d_bps_hr'] == abs(usual)
    sign = 1 if usual >= 0 else -1
    assert r['now_bps_hr'] == -0.3 * sign
    assert r['period_4d_bps_hr'] == 0.2 * sign
    assert r['coverage_7d'] == 1 and r['held_4d'] == 0.7
    assert r['source_url'] == 'https://fund.thevsedefi.xyz/pair?token=ETH&a=lighter&b=lighter_rh&w=4d'
    assert source['error'] is None


def test_funding_selection_mapping_unknowns_and_missing_values():
    core = [row(s=f'C{i}', r4=i) for i in range(40)]
    others = [row(s=f'O{i}', a='aster', b='hl_io', r4=-i) for i in range(40)]
    source = directory(core + others).snapshot()['sources']['funding']
    assert source['limited'] is True and source['total_rows'] == 80
    assert len(source['rows']) == 60
    assert [r['asset'] for r in source['rows'][:30]] == [f'C{i}' for i in range(39, 9, -1)]
    assert [r['asset'] for r in source['rows'][30:]] == [f'O{i}' for i in range(39, 9, -1)]
    assert source['rows'][30]['deployment_a'] == 'aster-mainnet'
    assert source['rows'][30]['deployment_b'] == 'entropy-mainnet-io'
    assert source['rows'][30]['execution_supported'] is False

    rows = directory([row(s='X&<', a='tradexyz', b='extended', r4=None, d4=-3,
                          n=float('nan'), c7=True, k4=float('inf')),
                      row(a='hyperliquid', b='unknown', r4=None, d4=None)]).snapshot()['sources']['funding']['rows']
    r = rows[0]
    assert r['deployment_a'] is None and r['deployment_b'] == 'extended-mainnet-starknet'
    assert r['usual_4d_bps_hr'] is None and r['apr_4d_pct'] is None
    assert r['short_venue'] == 'extended' and r['period_4d_bps_hr'] == 3
    assert r['now_bps_hr'] is None and r['held_4d'] is None and r['coverage_7d'] is None
    assert 'token=X%26%3C' in r['source_url']
    assert rows[1]['deployment_a'] == 'hyperliquid-mainnet-native'
    assert rows[1]['short_venue'] is None and rows[1]['long_venue'] is None
    assert rows[1]['short_deployment'] is None and rows[1]['long_deployment'] is None


@pytest.mark.parametrize('bad', [dict(unit='percent'), dict(rows={}), dict(rows=[row(sh=2)]),
                                dict(rows=[row(sh=True)]), dict(rows=[row(s=3)]), dict(rows=[None])])
def test_funding_schema_errors_are_fixed_and_independent(bad):
    data = dict(generated_at=AT, unit='bps/hr', rows=[row()]); data.update(bad)
    def fetch(url):
        if url == FUND: return data
        raise OSError('secret upstream body')
    result = directory(transport=fetch).snapshot()
    funding = result['sources']['funding']
    assert funding['state'] == 'unavailable' and funding['error'] == 'invalid_source_data'
    assert funding['rows'] == []
    assert 'secret' not in str(result)
    assert result['sources']['execution_cost']['state'] == 'unavailable'


@pytest.mark.parametrize('at', ['2026-12-05T14:00:00Z', '2026-12-06T15:05:04Z', None, 'bad'])
def test_funding_never_marks_old_future_or_missing_timestamp_fresh(at):
    result = directory(transport=lambda url: dict(generated_at=at, unit='bps/hr', rows=[row()])).snapshot()
    assert result['sources']['funding']['state'] == 'stale'


def pulse_market(**kw):
    return dict(dict(canonical='ETH', as_of=(NOW-60)*1000, mkt_open=0,
                     taker_fee_bps=0, allin_10k_bps=0, allin_100k_bps=None,
                     allin_1m_bps=float('nan'), ref_allin_10k_bps=1.5,
                     ref_allin_100k_bps=2, ref_allin_1m_bps=True), **kw)


def public_transport(url):
    if url == FUND: return dict(generated_at=AT, unit='bps/hr', rows=[row()])
    if url == PULSE+'meta': return dict(methodology='exec-v3-growth-aware', generated_at=NOW*1000)
    code = url.rsplit('/',1)[-1]
    return dict(venue=code, groups=[dict(markets=[pulse_market()])])


def test_execution_cost_full_contract_null_zero_closed_no_rh():
    result = directory(transport=public_transport).snapshot()
    assert set(result['sources']) == {'funding','execution_cost'}
    cost = result['sources']['execution_cost']
    assert cost == dict(state='ok', url='https://rwa.perpetualpulse.xyz/xau-perp/100k',
        as_of='2026-12-05T15:05:00Z', methodology='exec-v3-growth-aware',
        basis='hourly snapshots and 7d median', notionals_usd=[10000,100000,1000000],
        venue_codes=['LGT','HL','EXT'], limited=False, error=None,
        markets=[dict(asset='ETH',venue=code,deployment=deployment,market_open=False,
            as_of='2026-12-05T15:05:00Z',taker_fee_bps=0,
            current_bps={'10000':0,'100000':None,'1000000':None},
            reference_bps={'10000':1.5,'100000':2,'1000000':None})
            for code,deployment in [('LGT','lighter-core-mainnet'),('HL',None),('EXT','extended-mainnet-starknet')]])


def test_pulse_preserves_distinct_hyperliquid_listing_identity():
    def fetch(url):
        if url.endswith('/HL'):
            return dict(venue='HL', groups=[dict(markets=[
                pulse_market(canonical='XAU', listing_id='hyperliquid:xyz:GOLD',
                             venue_symbol='xyz:GOLD', builder_id='xyz', builder_name='trade[XYZ]'),
                pulse_market(canonical='XAU', listing_id='hyperliquid:io:XAU',
                             venue_symbol='io:XAU', builder_id='io', builder_name='Entropy'),
            ])])
        return public_transport(url)
    rows=[r for r in directory(transport=fetch).snapshot()['sources']['execution_cost']['markets'] if r['venue']=='HL']
    assert [r['listing']['venue_symbol'] for r in rows] == ['xyz:GOLD','io:XAU']
    assert rows[0]['listing']['listing_id'] != rows[1]['listing']['listing_id']
    assert rows[1]['listing']['builder_name']=='Entropy'
    assert all(r['deployment'] is None for r in rows)  # No implicit execution mapping.


def test_pulse_venue_failure_and_row_age_survive_independently():
    def fetch(url):
        if url.endswith('/HL'): raise OSError('credentials secret body')
        if url.endswith('/LGT'):
            return dict(venue='LGT',groups=[dict(markets=[pulse_market(as_of=(NOW-11000)*1000)])])
        return public_transport(url)
    cost = directory(transport=fetch).snapshot()['sources']['execution_cost']
    assert len(cost['markets']) == 2 and cost['limited'] is True
    assert cost['state'] == 'stale' and cost['error'] == 'partial_source_data'
    assert cost['as_of'] == '2026-12-05T12:02:40Z'
    assert cost['markets'][0]['as_of'] == cost['as_of']
    assert 'secret' not in str(cost)


def test_cache_ttls_copy_and_age_never_reset():
    calls=[]; now=[NOW]
    def fetch(url): calls.append(url); return public_transport(url)
    d=directory(clock=lambda: now[0], transport=fetch)
    first=d.snapshot(); first['sources']['funding']['rows'].clear()
    assert len(d.snapshot()['sources']['funding']['rows']) == 1
    assert len(calls) == 5
    now[0]+=60
    d.snapshot()
    assert calls.count(FUND) == 2 and calls.count(PULSE+'meta') == 1
    now[0]+=240
    d.snapshot()
    assert calls.count(FUND) == 3 and calls.count(PULSE+'meta') == 2
    now[0]+=1800
    assert d.snapshot()['sources']['funding']['state'] == 'stale'
    assert d.snapshot()['sources']['funding']['as_of'] == AT


def test_cache_singleflight_concurrent_explicit_reads():
    import threading
    from concurrent.futures import ThreadPoolExecutor
    entered=threading.Event(); release=threading.Event(); calls=[]
    def fetch(url):
        calls.append(url)
        if url == FUND:
            entered.set(); assert release.wait(2)
        return public_transport(url)
    d=directory(transport=fetch)
    with ThreadPoolExecutor(max_workers=4) as pool:
        jobs=[pool.submit(d.snapshot) for _ in range(4)]
        assert entered.wait(2); release.set()
        results=[j.result(timeout=3) for j in jobs]
    assert len(calls)==5 and all(r==results[0] for r in results)


def test_pulse_row_bound_retains_all_below_cap_and_flags_overflow():
    def fetch(url):
        if '/exchange/' in url:
            return dict(venue=url.rsplit('/',1)[-1],groups=[dict(markets=[pulse_market(canonical=f'A{i}') for i in range(501)])])
        return public_transport(url)
    cost=directory(transport=fetch).snapshot()['sources']['execution_cost']
    assert len(cost['markets']) == 1500 and cost['limited'] is True
    assert cost['error'] == 'partial_source_data'


def test_fixed_url_transport_timeout_body_status_redirect_and_json(monkeypatch):
    import io
    from funding_collector import entry_sources as m
    calls=[]; response=[b'{"unit":"bps/hr","rows":[]}']; final=[FUND]; status=[200]
    class Response(io.BytesIO):
        def geturl(self): return final[0]
        def getcode(self): return status[0]
    class Opener:
        def open(self, request, timeout):
            calls.append((request.full_url,timeout))
            return Response(response[0])
    monkeypatch.setattr(m, 'build_opener', lambda *args: Opener())
    assert m.public_json(FUND)['unit'] == 'bps/hr'
    assert calls == [(FUND,4)]
    for url in ['http://fund.thevsedefi.xyz/api/screener',FUND+'?url=http://127.0.0.1',
                PULSE+'exchange/RH','https://127.0.0.1/',FUND+'/']:
        with pytest.raises(ValueError): m.public_json(url)
    assert len(calls)==1
    final[0]=PULSE+'meta'
    with pytest.raises(ValueError): m.public_json(FUND)
    final[0]=FUND; status[0]=302
    with pytest.raises(ValueError): m.public_json(FUND)
    status[0]=200; response[0]=b' '*(m.MAX_BODY_BYTES+1)
    with pytest.raises(ValueError): m.public_json(FUND)
    response[0]=b'<private upstream error>'
    with pytest.raises(ValueError): m.public_json(FUND)
    with pytest.raises(ValueError): m.NoRedirect().redirect_request(None,None,302,'',{},PULSE+'meta')


def test_http_transport_failures_are_sanitized(monkeypatch):
    from urllib.error import HTTPError
    from email.message import Message
    from funding_collector import entry_sources as m
    class Opener:
        def open(self,request,timeout):
            raise HTTPError(FUND,503,'private upstream secret',Message(),None)
    monkeypatch.setattr(m,'build_opener',lambda *args:Opener())
    with pytest.raises(ValueError) as caught: m.public_json(FUND)
    assert str(caught.value)=='source_unavailable' and caught.value.__suppress_context__ is True


def test_default_transport_is_used_lazily_and_failures_are_independent(monkeypatch):
    from funding_collector import entry_sources as m
    calls=[]
    def fetch(url):
        calls.append(url)
        if url==FUND: raise TimeoutError('secret full body')
        return public_transport(url)
    monkeypatch.setattr(m,'public_json',fetch)
    d=m.EntrySourceDirectory(clock=lambda:NOW)
    assert calls == []
    result=d.snapshot()
    assert len(calls)==5
    assert result['sources']['funding']['error']=='source_unavailable'
    assert result['sources']['execution_cost']['state']=='ok'
    assert 'secret' not in str(result)


@pytest.fixture
def entry_http(tmp_path, monkeypatch):
    import threading
    from http.client import HTTPConnection
    from funding_collector import entry_sources as m
    from funding_collector.live_web import make_server
    from funding_collector.web_auth import initialize_owner
    initialize_owner(tmp_path, 'synthetic-owner-test-only')
    monkeypatch.setattr(m,'public_json',public_transport)
    server=make_server(tmp_path,port=0)
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    token,csrf=server.sessions.issue()
    def request(method='GET',path='/api/live/entry-sources',*,session=token,csrf_token=csrf):
        import json
        connection=HTTPConnection('127.0.0.1',server.server_port,timeout=4)
        headers={'Cookie':'fc_session='+session,'Origin':server.origin}
        if method=='POST': headers.update({'Content-Type':'application/json','X-CSRF-Token':csrf_token})
        try:
            connection.request(method,path,body='{}' if method=='POST' else None,headers=headers)
            response=connection.getresponse();return response.status,json.loads(response.read())
        finally: connection.close()
    yield server,request
    server.shutdown();server.server_close();thread.join(2)


def test_actual_authenticated_get_route_lazy_read_only(entry_http, monkeypatch):
    server,request=entry_http
    calls=[]
    from funding_collector import entry_sources as m
    def fetch(url): calls.append(url);return public_transport(url)
    monkeypatch.setattr(m,'public_json',fetch)
    assert request(session='')[0]==401 and calls==[]
    assert request(path='/api/live/status')[0]==200 and calls==[]
    assert not hasattr(server.service,'_entry_source_directory')
    status,result=request()
    assert status==200 and set(result['sources'])=={'funding','execution_cost'}
    assert result['read_only'] is True and len(calls)==5
    assert request()[0]==200 and len(calls)==5
    assert request(method='POST')[0]==404
    assert not (server.service.root/'config.json').exists()
    assert not (server.service.root/'worker').exists()
    assert not server.service._sessions and server.service._thread is None


@pytest.mark.parametrize('failed',[False,True])
def test_actual_route_fences_delayed_success_and_errors_after_logout(entry_http,monkeypatch,failed):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    server,request=entry_http
    entered=threading.Event(); release=threading.Event()
    def delayed():
        entered.set(); assert release.wait(2)
        if failed: raise RuntimeError('secret upstream body')
        return {'read_only':True,'sources':{}}
    monkeypatch.setattr(server.service,'entry_sources',delayed,raising=False)
    with ThreadPoolExecutor(max_workers=1) as pool:
        job=pool.submit(request)
        try:
            assert entered.wait(2)
            assert request(method='POST',path='/api/auth/logout')[0]==200
            server.sessions.issue()
        finally: release.set()
        assert job.result(3)==(401,{'error':'authentication_required'})


def test_actual_login_then_explicit_entry_get(entry_http):
    import http.client,json
    server,request=entry_http
    server.sessions.revoke()
    connection=http.client.HTTPConnection('127.0.0.1',server.server_port,timeout=3)
    try:
        connection.request('GET','/api/auth/status')
        response=connection.getresponse();challenge=json.loads(response.read())['csrf_token']
        cookie=response.getheader('Set-Cookie').split(';',1)[0]
        headers={'Origin':server.origin,'Content-Type':'application/json','Cookie':cookie,'X-CSRF-Token':challenge}
        connection.request('POST','/api/auth/login',json.dumps({'password':'synthetic-owner-test-only'}),headers)
        response=connection.getresponse();body=json.loads(response.read())
        assert response.status==200 and body['authenticated'] is True
        cookie=response.getheader('Set-Cookie').split(';',1)[0]
        connection.request('GET','/api/live/entry-sources',headers={'Cookie':cookie})
        response=connection.getresponse();body=json.loads(response.read())
        assert response.status==200 and body['version']==1 and len(body['sources'])==2
    finally: connection.close()


@pytest.mark.parametrize('upstream_failure',[False,True])
def test_actual_directory_delayed_source_fenced_after_logout(entry_http,monkeypatch,upstream_failure):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from funding_collector import entry_sources as m
    server,request=entry_http
    entered=threading.Event();release=threading.Event()
    def fetch(url):
        if url==FUND:
            entered.set(); assert release.wait(2)
            if upstream_failure: raise TimeoutError('secret upstream body')
        return public_transport(url)
    monkeypatch.setattr(m,'public_json',fetch)
    with ThreadPoolExecutor(max_workers=1) as pool:
        job=pool.submit(request)
        try:
            assert entered.wait(2)
            assert request(method='POST',path='/api/auth/logout')[0]==200
        finally: release.set()
        assert job.result(3)==(401,{'error':'authentication_required'})
    assert not server.service._sessions and server.service._thread is None
    assert not (server.service.root/'config.json').exists()


def test_missing_direction_does_not_publish_directed_now():
    r=directory([row(r4=None,d4=None,n=7)]).snapshot()['sources']['funding']['rows'][0]
    assert r['short_venue'] is None and r['now_bps_hr'] is None


def test_finite_bounds_and_json_serialization():
    import json
    r=directory([row(n=True,r4=1e308,d4=float('inf'),c7=-1,k4=2)]).snapshot()['sources']['funding']['rows'][0]
    assert r['now_bps_hr'] is None and r['period_4d_bps_hr'] is None and r['apr_4d_pct'] is None
    assert r['coverage_7d'] is None and r['held_4d'] is None
    json.dumps(directory(transport=public_transport).snapshot(),allow_nan=False)


@pytest.mark.parametrize('bad_at',[None,(NOW+1)*1000,(NOW-10801)*1000,True,'invalid'])
def test_pulse_row_timestamp_not_global_generated_timestamp(bad_at):
    def fetch(url):
        if url.endswith('/LGT'):
            return dict(venue='LGT',as_of=NOW*1000,generated_at=NOW*1000,
                        groups=[dict(markets=[pulse_market(as_of=bad_at)])])
        return public_transport(url)
    cost=directory(transport=fetch).snapshot()['sources']['execution_cost']
    assert len(cost['markets'])==3 and cost['state']=='stale'


def test_cached_pulse_can_age_into_stale_without_refresh_and_recover_failure():
    now=[NOW]; calls=[]; fail=[True]
    def fetch(url):
        calls.append(url)
        if url==FUND and fail[0]: raise OSError('secret')
        if url.endswith('/LGT'):
            return dict(venue='LGT',groups=[dict(markets=[pulse_market(as_of=(NOW-10790)*1000)])])
        return public_transport(url)
    d=directory(clock=lambda:now[0],transport=fetch)
    assert d.snapshot()['sources']['execution_cost']['state']=='ok'
    now[0]+=11
    assert d.snapshot()['sources']['execution_cost']['state']=='stale'
    assert len(calls)==5
    now[0]+=49; fail[0]=False
    result=d.snapshot()
    assert result['sources']['funding']['state']=='ok'
    assert calls.count(FUND)==2 and len(calls)==6


@pytest.mark.parametrize('broken',[{'venue':'HL','groups':{}},{'venue':'HL','groups':[{'markets':[None]}]},
                                   {'venue':'RH','groups':[]}])
def test_pulse_schema_failure_is_isolated(broken):
    def fetch(url): return broken if url.endswith('/HL') else public_transport(url)
    cost=directory(transport=fetch).snapshot()['sources']['execution_cost']
    assert [r['venue'] for r in cost['markets']]==['LGT','EXT']
    assert cost['limited'] is True and cost['error']=='partial_source_data'


@pytest.mark.parametrize('error_kind,expected',[('reject',409),('value',500),('runtime',500)])
def test_actual_route_errors_are_sanitized(entry_http,monkeypatch,error_kind,expected):
    from funding_collector.domain import Reject
    server,request=entry_http
    def fail(): raise {'reject':Reject,'value':ValueError,'runtime':RuntimeError}[error_kind]('private body secret')
    monkeypatch.setattr(server.service,'entry_sources',fail)
    status,result=request()
    assert status==expected and 'secret' not in str(result)


def test_fresh_process_import_and_read_do_not_load_sdk_or_order_paths(tmp_path):
    import subprocess,sys,os
    code='''import sys
from funding_collector.live_web_service import LiveService
from funding_collector.entry_sources import EntrySourceDirectory
s=LiveService(sys.argv[1])
s.status()
s._entry_source_directory=EntrySourceDirectory(transport=lambda url: (_ for _ in ()).throw(OSError()))
r=s.entry_sources()
assert set(r['sources']) == {'funding','execution_cost'}
assert not s._sessions and s._thread is None
assert not any(k.split('.')[0] in {'lighter','hyperliquid','eth_account','funding_collector.signer_factory','funding_collector.live_worker'} for k in sys.modules)
assert 'funding_collector.signer_factory' not in sys.modules
assert 'funding_collector.live_worker' not in sys.modules
s.close()
'''
    result=subprocess.run([sys.executable,'-c',code,str(tmp_path/'service')],env=os.environ.copy(),
                          capture_output=True,text=True,timeout=5)
    assert result.returncode==0,result.stderr