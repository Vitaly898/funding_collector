"""Exercise configured leverage through private signer processes, without exchange I/O."""
import json
import time
from pathlib import Path
from types import SimpleNamespace as NS
from urllib.parse import parse_qs, urlsplit

import pytest

from funding_collector.domain import Reject
from funding_collector.live_web_service import LiveService
from funding_collector.signer_session import SignerSession
from tests_fc.stepwise_sdk_probe import configuration, factory, reader, ENT, HL, EXT, ASTER, Response
from tests_fc.test_supervised import PASSWORD


def leverage_factory(spec,secret):
    bridge,snapshot=factory(spec,secret)
    current=2
    symbol=spec.symbol
    audit=Path(spec.journal)/'leverage-writes'
    def update(value):
        nonlocal current
        assert value==10 and not audit.exists()
        audit.write_text(str(value))
        if spec.stepwise['intent_id']!='not-applied':
            current=value
    dep=spec.identity.deployment
    if dep in (HL,ENT):
        info,exchange=bridge.info.post,bridge.exchange.post
        def read(route,payload):
            if payload['type']=='activeAssetData':
                assert payload['coin']==symbol
                return dict(user=spec.identity.account,coin=symbol,leverage=dict(type='isolated',value=current))
            return info(route,payload)
        def post(route,payload):
            action=payload['action']
            if action['type']=='updateLeverage':
                assert payload['signature'] and action['asset']==spec.asset_id and not action['isCross']
                update(action['leverage'])
                return {'status':'ok'}
            return exchange(route,payload)
        bridge.info.post,bridge.exchange.post=read,post
    elif dep.startswith('lighter'):
        account,nonce,sign=bridge.accounts.account,bridge.signer.tx_api.next_nonce,bridge.signer.sign_update_leverage
        async def accounts(**kwargs):
            if 'active_only' not in kwargs:return await account(**kwargs)
            assert not kwargs['active_only']
            pos=NS(market_id=spec.asset_id,symbol=symbol,initial_margin_fraction=str(100/current),margin_mode=1)
            return NS(code=200,next_cursor=None,accounts=[NS(account_index=int(spec.identity.account),positions=[pos])])
        async def next_nonce(**kwargs):
            result=await nonce(**kwargs)
            if audit.exists():result.nonce+=1
            return result
        def update_wire(**kwargs):
            assert kwargs['margin_mode']==1 and kwargs['market_index']==spec.asset_id and kwargs['fraction']==1000
            result=sign(**kwargs)
            assert not result[3]
            update(10)
            return result
        bridge.market.raw['min_initial_margin_fraction']=1000
        bridge.accounts.account,bridge.signer.tx_api.next_nonce,bridge.signer.sign_update_leverage=accounts,next_nonce,update_wire
    elif dep==EXT:
        request=bridge.session.request
        def extended(method,url,**kwargs):
            if url.endswith('user/leverage'):
                if method=='PATCH':
                    assert kwargs['json']==dict(market=symbol+'-USD',leverage='10')
                    update(10)
                    return Response(dict(status='OK'))
                return Response(dict(status='OK',data=[dict(market=symbol+'-USD',leverage=str(current))]))
            return request(method,url,**kwargs)
        bridge.session.request=extended
    else:
        send=bridge._transport.send
        async def aster(method,url,*,body,headers):
            path=urlsplit(url).path
            if path.endswith('/leverageBrackets'):
                return dict(symbol=symbol+'USDT',brackets=[dict(initialLeverage=20)])
            if path.endswith('/positionRisk'):
                return [dict(symbol=symbol+'USDT',positionSide='BOTH',positionAmt='0',marginType='cross',leverage=str(current))]
            if path.endswith('/leverage'):
                p=parse_qs(body)
                assert p['symbol']==[symbol+'USDT'] and p['signature']
                update(int(p['leverage'][0]))
                return dict(symbol=symbol+'USDT',leverage=current)
            return await send(method,url,body=body,headers=headers)
        bridge._transport.send=aster
    return bridge,snapshot


@pytest.mark.parametrize('pair,ident,target',[
    ((ENT,'lighter-rh-mainnet'),'nonce-conflict',10),
    ((ENT,'lighter-rh-mainnet'),'change',10),((HL,EXT),'change',10),((ENT,ASTER),'change',10),
    ((ENT,'lighter-rh-mainnet'),'above-limit',11),((ENT,'lighter-rh-mainnet'),'not-applied',10),
    ((ENT,'lighter-rh-mainnet'),'unchanged',2)])
def test_leverage_before_orders(tmp_path,pair,ident,target):
    c,keys=configuration(tmp_path,*pair)
    c['intent'].update(id=ident,stepwise=dict(mode='DN_PRIVATE_INDEPENDENT_V1',
        total_target='.04',per_order_step='.02',leverage=target))
    s=LiveService(tmp_path/'private',session_factory=lambda v,spec:SignerSession(v,spec,factory=leverage_factory),public_reader=reader)
    try:
        s.configure(c)
        for n,key in enumerate(keys):
            if not isinstance(key,str):
                key={k:str(getattr(key,k)) for k in ('api_key','stark_private_key','stark_public_key','vault')}
            s.setup(n,key,PASSWORD)
        accounts=s.check([PASSWORD]*2)['accounts']
        assert all(float(a['leverage']['current'])==2 for a in accounts)
        assert not list(s.root.glob('signer-*/leverage-writes'))
        if ident=='nonce-conflict':
            from funding_collector.operation_history import NonceHistory
            history=NonceHistory(s.root,s._config.specs[1].identity)
            try:history.reserve('previous-leverage',1)
            finally:history.close()
            with pytest.raises(Reject,match='lighter_nonce_conflict'):
                s.start([PASSWORD]*2,'ARM EXACT SCOPED ORDERS')
            assert s.status()['last_error']=='lighter_nonce_conflict'
            assert not list(s.root.glob('signer-*/leverage-writes'))
            assert not (s.root/'worker/orders.sqlite3').exists()
            return
        if ident in ('above-limit','not-applied'):
            with pytest.raises(Reject,match='leverage_limit' if ident=='above-limit' else 'leverage_unavailable'):
                s.start([PASSWORD]*2,'ARM EXACT SCOPED ORDERS')
            assert not (s.root/'worker/orders.sqlite3').exists()
            if ident=='above-limit':assert not list(s.root.glob('signer-*/leverage-writes'))
            return
        s.start([PASSWORD]*2,'ARM EXACT SCOPED ORDERS')
        deadline=time.monotonic()+30
        while s.status()['running'] and time.monotonic()<deadline:time.sleep(.05)
        assert s.status()['state']['status']=='COMPLETED_CONFIRMED'
        assert len(list(s.root.glob('signer-*/leverage-writes')))==(0 if ident=='unchanged' else 2)
    finally:s.close()
