"""Actual Handler over loopback, real service, synthetic custody only."""
import hashlib
import threading
import pytest
from funding_collector.live_web import make_server, Handler
from funding_collector.web_auth import initialize_owner
from tests_fc.test_live_web_http import request, login

@pytest.fixture
def server(tmp_path):
    initialize_owner(tmp_path,'synthetic-owner-password')
    s=make_server(tmp_path,port=0,session_ttl=60)
    thread=threading.Thread(target=s.serve_forever,daemon=True);thread.start()
    yield s
    s.shutdown();s.server_close();thread.join(3)


def test_new_routes_authenticated_csrf_strict_and_safe_errors(server):
    for path in ('unlock-runtime','launch','delete-strategy'):
        assert request(server,'/api/live/'+path,'POST',{})[0]==401
    cookie,csrf=login(server)
    path='/api/live/launch';body={'strategy_id':'missing','positions_flat_confirmed':True}
    assert request(server,path,'POST',body,cookie)[0]==403
    code,_,row=request(server,path,'POST',dict(body,authority_id='forged'),cookie,csrf)
    assert code==400 and row=={'error':'invalid_request'}
    code,_,row=request(server,path,'POST',body,cookie,csrf)
    assert code==409 and row=={'error':'strategy_mismatch'}
    code,_,row=request(server,'/api/live/unlock-runtime','POST',{'passphrases':['not-a-secret-sentinel']*2},cookie,csrf)
    assert code==409 and row=={'error':'runtime_locked'}
    code,_,row=request(server,'/api/live/delete-strategy','POST',{'strategy_id':'missing','confirmed':True},cookie,csrf)
    assert code==409 and row=={'error':'strategy_mismatch'}


def test_http_original_epoch_captured_before_body_validation(server,monkeypatch):
    cookie,csrf=login(server);entered=threading.Event();release=threading.Event();results=[]
    original=Handler.body
    def body(handler,fields):
        if handler.path=='/api/live/unlock-runtime':entered.set();assert release.wait(3)
        return original(handler,fields)
    monkeypatch.setattr(Handler,'body',body)
    epochs=[]
    def unlock_runtime(passphrases,*,authority_id,epoch):
        epochs.append((epoch,authority_id))
        server.service._fence(epoch)
        return {'must_not_publish':True}
    monkeypatch.setattr(server.service,'unlock_runtime',unlock_runtime)
    epoch=server.service._epoch
    thread=threading.Thread(target=lambda:results.append(request(server,'/api/live/unlock-runtime','POST',{'passphrases':['synthetic']*2},cookie,csrf)))
    thread.start();assert entered.wait(2)
    assert request(server,'/api/live/lock','POST',{},cookie,csrf)[0]==200
    release.set();thread.join(3)
    assert results[0][0]==409 and 'must_not_publish' not in results[0][2]
    assert epochs==[(epoch,hashlib.sha256(cookie.split('=',1)[1].encode()).hexdigest())]
