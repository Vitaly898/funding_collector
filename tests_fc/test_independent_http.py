"""Real loopback HTTP + actual background Worker, synthetic keys/transport."""
import threading
import time
import pytest
from funding_collector.live_web import make_server, Handler
from funding_collector.live_web_service import LiveService
from funding_collector.web_auth import initialize_owner
from tests_fc.test_live_web_http import request,login
from tests_fc.test_live_web_service import wait_for
from tests_fc.test_supervised import PASSWORD,KEYS
from tests_fc.test_independent_runtime import independent_config
from tests_fc.independent_probe import Private,reader

@pytest.fixture
def server(tmp_path):
    initialize_owner(tmp_path,'synthetic-owner-password')
    sessions=[]
    def factory(v,s):
        item=Private(v,s);sessions.append(item);return item
    server=make_server(tmp_path,port=0,service_factory=lambda root:LiveService(root,session_factory=factory,public_reader=reader))
    server.synthetic_sessions=sessions
    for n,key in enumerate(KEYS):
        identity=independent_config()['legs'][n]['identity']
        server.service.prepare(n,identity['deployment'],identity['account'],identity['api_key_index'],key,PASSWORD)
    t=threading.Thread(target=server.serve_forever,daemon=True);t.start()
    yield server
    server.shutdown();server.server_close();t.join(3)


@pytest.mark.parametrize('revocation',['logout','expiry','renewal'])
def test_http_revocation_only_fences_browser_not_running_backend(server,revocation):
    cookie,csrf=login(server)
    assert server.sessions.ttl==3600
    assert request(server,'/api/live/configure','POST',{'config':independent_config(total='.2')},cookie,csrf)[0]==200
    assert request(server,'/api/live/launch','POST',dict(strategy_id='independent',positions_flat_confirmed=True),cookie,csrf)[0]==200
    p,h=server.synthetic_sessions[-2:]
    wait_for(lambda:p.ticks>0)
    ticks=p.ticks
    if revocation=='logout':assert request(server,'/api/auth/logout','POST',{},cookie,csrf)[0]==200
    elif revocation=='expiry':server.sessions._expire(server.sessions.generation)
    else:server.sessions.issue()
    assert request(server,'/api/live/status',cookie=cookie)[0]==401
    wait_for(lambda:p.ticks>ticks+1)
    assert server.service.status()['running'] and p.alive and h.alive
    assert len(p.calls)==1 and not h.calls
    cookie,csrf=login(server)
    assert request(server,'/api/live/status',cookie=cookie)[2]['running']
    assert request(server,'/api/live/lock','POST',{},cookie,csrf)[0]==200
    wait_for(lambda:not server.service.status()['running'])
    assert not p.alive and not h.alive


def test_stale_configure_after_logout_cannot_commit(server,monkeypatch):
    cookie,csrf=login(server);entered=threading.Event();release=threading.Event();result=[]
    original=Handler.body
    def body(handler,fields,*args):
        if handler.path=='/api/live/configure':entered.set();assert release.wait(5)
        return original(handler,fields,*args)
    monkeypatch.setattr(Handler,'body',body)
    t=threading.Thread(target=lambda:result.append(request(server,'/api/live/configure','POST',{'config':independent_config()},cookie,csrf)))
    t.start();assert entered.wait(3)
    assert request(server,'/api/auth/logout','POST',{},cookie,csrf)[0]==200
    release.set();t.join(5)
    assert result[0][0] in (401,409)
    assert not (server.service.root/'config.json').exists()
    assert not server.service.status()['running']
