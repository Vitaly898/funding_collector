"""HTTP accepts only automatic v2 requests, not client-authored fee approvals."""
from tests_fc.test_live_web_http import server,login,request
from tests_fc.test_stepwise_entry import policy


def test_http_v2_cannot_bypass_automatic_fees_with_legacy_full_policy(server):
    server.sessions.ttl=30
    cookie,csrf=login(server)
    c=dict(version=2,intent=dict(stepwise=policy()))
    status,_,_=request(server,'/api/live/configure','POST',dict(config=c),cookie,csrf)
    assert status==400
    assert server.service.calls==[]
    c['intent']['stepwise']={k:c['intent']['stepwise'][k] for k in ('mode','total_target','per_order_step','max_steps')}
    assert request(server,'/api/live/configure','POST',dict(config=c),cookie,csrf)[0]==200
    assert server.service.calls==[c]
