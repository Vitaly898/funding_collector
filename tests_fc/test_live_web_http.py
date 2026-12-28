"""Real stdlib HTTP acceptance, no external requests or credentials."""
import http.client
import json
import threading
import time
import pytest
from funding_collector.web_auth import initialize_owner

class Service:
    def __init__(self,root):
        self.revocations=0;self.stops=0;self.calls=[];self._meta=threading.RLock();self._epoch=0
    def revoke_browser(self):
        with self._meta:self.revocations+=1;self._epoch+=1
    def stop(self):
        with self._meta:self.stops+=1;self._epoch+=1
        return self.status()
    def status(self):return {'mode':'LIVE','configured':False,'running':False}
    def configure(self,config,*,epoch=None):
        # Match LiveService's request-epoch contract; publication races are tested
        # against the real service in test_configure_epoch_fence.py.
        from funding_collector.domain import Reject
        with self._meta:
            if epoch is not None and epoch!=self._epoch:raise Reject('authority_revoked')
            self.calls.append(config)
        return self.status()
    def close(self):self.stop()

@pytest.fixture
def server(tmp_path):
    from funding_collector.live_web import make_server
    initialize_owner(tmp_path,'synthetic-owner-password')
    s=make_server(tmp_path,host='127.0.0.1',port=0,service_factory=Service,session_ttl=.4)
    t=threading.Thread(target=s.serve_forever,daemon=True);t.start()
    yield s
    s.shutdown();s.server_close();t.join()

def request(s,path,method='GET',body=None,cookie=None,csrf=None,origin=True,headers=None,timeout=3):
    c=http.client.HTTPConnection(*s.server_address,timeout=timeout)
    h={'Host':s.public_host}
    if origin:h['Origin']=s.origin
    if cookie:h['Cookie']=cookie
    if csrf:h['X-CSRF-Token']=csrf
    if body is not None:h['Content-Type']='application/json'
    if headers:h.update(headers)
    c.request(method,path,body=json.dumps(body) if isinstance(body,dict) else body,headers=h)
    r=c.getresponse();data=r.read();out=(r.status,dict(r.getheaders()),json.loads(data) if data.startswith(b'{') else data)
    c.close();return out

def login(s):
    code,h,row=request(s,'/api/auth/status')
    assert code==200 and not row['authenticated']
    challenge=h['Set-Cookie'].split(';')[0]
    code,h,row=request(s,'/api/auth/login','POST',{'password':'synthetic-owner-password'},challenge,row['csrf_token'])
    assert code==200 and row['authenticated']
    return h['Set-Cookie'].split(';')[0],row['csrf_token']

def test_login_private_gate_csrf_logout(server):
    s=server
    assert request(s,'/api/live/status')[0]==401
    assert request(s,'/api/live/setup','POST',body='not json')[0]==401
    cookie,csrf=login(s)
    assert request(s,'/api/live/status',cookie=cookie)[0]==200
    assert request(s,'/api/live/configure','POST',{'config':{}},cookie)[0]==403
    assert request(s,'/api/live/configure','POST',{'config':{}},cookie,csrf)[0]==200
    assert s.service.calls==[{}]
    before=s.service.revocations
    code,headers,row=request(s,'/api/auth/logout','POST',{},cookie,csrf)
    assert code==200
    # Server revocation is authoritative; a late response must not clear a newer login cookie.
    assert 'Set-Cookie' not in headers
    assert s.service.revocations>before
    assert s.service.stops==0
    assert request(s,'/api/live/status',cookie=cookie)[0]==401


def test_prepare_reports_only_safe_connection_errors(tmp_path):
    from funding_collector.live_web import make_server
    from funding_collector.live_web_service import LiveService

    initialize_owner(tmp_path,'synthetic-owner-password')
    s=make_server(tmp_path,port=0,service_factory=LiveService)
    thread=threading.Thread(target=s.serve_forever)
    thread.start()
    try:
        cookie,csrf=login(s)
        fields=dict(leg=None,deployment='lighter-rh-mainnet',account='123',api_key_index=7,
                    secret='07'*40,passphrase='synthetic-password-long-enough')
        def prepare(**overrides):
            code,_,body=request(s,'/api/live/prepare','POST',dict(fields,**overrides),cookie,csrf)
            return code,body
        for field,value,error in [('secret','not-a-key','lighter_private_key_invalid'),
                                  ('account','0x123','lighter_account_index_invalid'),
                                  ('api_key_index',3,'lighter_api_key_index_invalid'),
                                  ('passphrase','короткий','connection_password_invalid')]:
            assert prepare(**{field:value})==(409,{'error':error})
        assert prepare(secret='0x'+'07'*32)[0]==200
        assert prepare(secret='07'*32)==(409,{'error':'connection_exists'})
        assert prepare()[0]==200
        assert prepare()==(409,{'error':'connection_exists'})
    finally:
        s.shutdown()
        thread.join()
        s.server_close()


def test_trade_history_reads_are_private_and_balance_snapshots_require_csrf(server,monkeypatch):
    s=server
    s.sessions.ttl=30
    monkeypatch.setattr(s.service,'trade_history',lambda ident:{'id':ident},raising=False)
    monkeypatch.setattr(s.service,'position_funding',lambda ident:{'id':ident},raising=False)
    monkeypatch.setattr(s.service,'points_cost',lambda ident:{'series':ident},raising=False)
    monkeypatch.setattr(s.service,'history_stats',lambda start,end,dep:{'range':[start,end,dep]},raising=False)
    monkeypatch.setattr(s.service,'capture_history_balances',lambda deployment=None:{'deployment':deployment},raising=False)
    monkeypatch.setattr(s.service,'delete_trade_history',lambda **body:body,raising=False)
    assert request(s,'/api/live/history')[0]==401
    assert request(s,'/api/live/points-cost?strategy_id=night')[0]==401
    cookie,csrf=login(s)
    assert request(s,'/api/live/history?strategy_id=trade-1',cookie=cookie)[2]=={'id':'trade-1'}
    assert request(s,'/api/live/position-funding?strategy_id=pair',cookie=cookie)[2]=={'id':'pair'}
    assert request(s,'/api/live/points-cost?strategy_id=night',cookie=cookie)[2]=={'series':'night'}
    assert request(s,'/api/live/points-cost',cookie=cookie)[0]==400
    assert request(s,'/api/live/history?strategy_id=trade-1&strategy_id=trade-2',cookie=cookie)[0]==400
    assert request(s,'/api/live/history/stats?start=100&end=200',cookie=cookie)[2]=={'range':[100,200,None]}
    body={'deployment':'lighter-core-mainnet'}
    assert request(s,'/api/live/history/snapshot','POST',body,cookie)[0]==403
    assert request(s,'/api/live/history/snapshot','POST',body,cookie,csrf)[2]==body
    deletion={'strategy_id':'trade-1','confirmed':True}
    assert request(s,'/api/live/history/delete','POST',deletion,cookie)[0]==403
    assert request(s,'/api/live/history/delete','POST',deletion,cookie,csrf)[2]==deletion

def test_old_logout_cannot_revoke_new_login(server,monkeypatch):
    from funding_collector.live_web import Handler
    server.sessions.ttl=30
    old_cookie,old_csrf=login(server)
    entered=threading.Event();release=threading.Event();result=[]
    original=Handler.body
    def delayed(handler,fields):
        if handler.path=='/api/auth/logout':
            entered.set();assert release.wait(3)
        return original(handler,fields)
    monkeypatch.setattr(Handler,'body',delayed)
    thread=threading.Thread(target=lambda:result.append(request(server,'/api/auth/logout','POST',{},old_cookie,old_csrf)))
    thread.start();assert entered.wait(2)
    new_cookie,new_csrf=login(server)
    release.set();thread.join(3)
    assert result[0][0]==401
    assert request(server,'/api/live/status',cookie=new_cookie)[0]==200


def test_entry_decision_requires_session_csrf_and_exact_payload(server, monkeypatch):
    server.sessions.ttl = 30
    calls = []

    def decide(strategy_id, decision, attempt, *, authority_id, epoch):
        assert server.service._authorization()
        calls.append((strategy_id, decision, attempt, authority_id, epoch))
        return {'applied': True}

    monkeypatch.setattr(server.service, 'entry_decision', decide, raising=False)
    path = '/api/live/entry-decision'
    body = dict(strategy_id='pair', decision='continue', attempt=1)
    assert request(server, path, 'POST', body)[0] == 401
    cookie, csrf = login(server)
    assert request(server, path, 'POST', body, cookie)[0] == 403
    assert request(server, path, 'POST', dict(body, extra=1), cookie, csrf)[0] == 400
    assert request(server, path, 'POST', body, cookie, csrf)[2] == {'applied': True}
    strategy, decision, attempt, authority, epoch = calls.pop()
    assert (strategy, decision, attempt) == ('pair', 'continue', 1)
    assert len(authority) == 64 and epoch == server.service._epoch


def test_exit_command_accepts_exactly_one_contract(server, monkeypatch):
    server.sessions.ttl = 30
    cookie, csrf = login(server)
    path = '/api/live/launch-exit'
    base = dict(strategy_id='pair', confirmed=True)
    calls = []

    def launch(*, epoch, authority_id, **command):
        assert server.service._authorization() and epoch == server.service._epoch
        calls.append(command)
        return command

    monkeypatch.setattr(server.service, 'launch_exit', launch, raising=False)
    target = dict(base, target_spread_bps='-1.5')
    assert request(server, path, 'POST', target)[0] == 401
    assert request(server, path, 'POST', target, cookie)[0] == 403
    for fields in ({}, {'round_trip': False}, dict(target, min_spread_bps='0'),
                   dict(target, round_trip=False), dict(target, staged_exit=False),
                   dict(target, exit_deadline=123), dict(target, target_spread_bps=0)):
        assert request(server, path, 'POST', dict(base, **fields), cookie, csrf)[0] == 400
    legacy = dict(base, min_spread_bps='0', round_trip=True, staged_exit=True)
    native = dict(base, exit_mode='evedex_market')
    assert request(server, path, 'POST', dict(native, target_spread_bps='0'), cookie, csrf)[0] == 400
    for command in (target, legacy, native):
        assert request(server, path, 'POST', command, cookie, csrf)[2] == command
    assert calls == [target, legacy, native]


def test_success_response_is_sent_after_kdf_slot_is_released(server,monkeypatch):
    from funding_collector.live_web import Handler
    observed=[];original=Handler.reply
    def inspect(handler,code,data,**kwargs):
        if handler.path in ('/api/auth/login','/api/live/configure') and code==200:
            free=handler.server.kdf.acquire(blocking=False)
            if free:handler.server.kdf.release()
            observed.append(free)
        return original(handler,code,data,**kwargs)
    monkeypatch.setattr(Handler,'reply',inspect)
    cookie,csrf=login(server)
    assert request(server,'/api/live/configure','POST',{'config':{}},cookie,csrf)[0]==200
    assert observed==[True,True]


def test_expiry_actively_fences(server):
    cookie,csrf=login(server)
    before=server.service.revocations
    time.sleep(.55)
    assert server.service.revocations>before
    assert server.service.stops==0
    assert request(server,'/api/live/status',cookie=cookie)[0]==401

@pytest.mark.parametrize('headers',[{'Host':'evil.test'},{'Origin':'https://evil.test'},{'Transfer-Encoding':'chunked'},{'Content-Length':'17000'}])
def test_boundary_rejects(server,headers):
    assert request(server,'/api/auth/login','POST','{}',headers=headers)[0] in (400,403,413)

def test_duplicate_json_and_generic_errors(server):
    cookie,csrf=login(server)
    assert request(server,'/api/live/configure','POST','{"config":{},"config":{}}',cookie,csrf)[0]==400
    code,h,data=request(server,'/api/live/configure','POST',{'config':{},'secret':'SENTINEL'},cookie,csrf)
    assert code==400 and 'SENTINEL' not in str(data)
    assert h['Cache-Control']=='no-store'
    assert 'frame-ancestors' in h['Content-Security-Policy']

def test_serve_refuses_public_bind_and_invalid_origin(tmp_path):
    from funding_collector.live_web import make_server
    for options in ({'host':'0.0.0.0'},{'origin':'http://example.com'},{'origin':'https://example.com/path'}):
        with pytest.raises((ValueError,OSError)):make_server(tmp_path,**options)
