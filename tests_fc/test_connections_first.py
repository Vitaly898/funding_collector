"""Accounts-first encrypted custody; no strategy, SDK construction or network."""
from dataclasses import asdict
import socket
from unittest.mock import patch
import pytest
from funding_collector.live_web_service import LiveService
from funding_collector.keystore import _binding,KeyStore
from funding_collector.domain import Reject
from tests_fc.test_supervised import PASSWORD,config

CORE='lighter-core-mainnet';RH='lighter-rh-mainnet'

def test_prepare_two_accounts_before_strategy_and_recover_public_identities(tmp_path):
 root=tmp_path/'private'
 with patch.object(socket.socket,'connect',side_effect=AssertionError('NO NETWORK')):
  s=LiveService(root)
  try:
   for n,dep in enumerate((CORE,RH)):
    key=('01' if n==0 else '02')*40
    row=s.prepare(n,dep,str(123+n),4,key,PASSWORD)
    assert row['connections'][n]==asdict(_binding(dep,str(123+n),4,key))
    assert not row['configured'] and not row['trading_enabled'] and not row['checked']
    assert KeyStore(root/f'vault-{n}').identity()==_binding(dep,str(123+n),4,key)
   assert not (root/'config.json').exists() and not (root/'worker').exists()
   c=config()
   for n,leg in enumerate(c['legs']):leg['identity']=row['connections'][n]
   assert s.configure(c)['configured']
  finally:s.close()
  s=LiveService(root)
  try:
   assert s.status()['connections']==row['connections']
   assert not s.status()['trading_enabled']
  finally:s.close()

def test_prepare_rejects_invalid_or_changed_identity_and_revoked_auth(tmp_path):
 s=LiveService(tmp_path/'private')
 try:
  with pytest.raises(Reject):s.prepare(True,CORE,'123',4,'01'*40,PASSWORD)
  with pytest.raises(Reject):s.prepare(0,CORE,'123',3,'01'*40,PASSWORD)
  assert not (s.root/'vault-0'/'key.json').exists()
  s._authorization=lambda:False
  with pytest.raises(Reject):s.prepare(0,CORE,'123',4,'01'*40,PASSWORD)
  assert not (s.root/'vault-0'/'key.json').exists()
  s._authorization=lambda:True
  s.prepare(0,CORE,'123',4,'01'*40,PASSWORD)
  with pytest.raises(Reject):s.prepare(0,RH,'124',4,'02'*40,PASSWORD)
  assert KeyStore(s.root/'vault-0').identity().deployment==CORE
 finally:s.close()


@pytest.mark.parametrize('deployment', ['hyperliquid-mainnet-native','entropy-mainnet-io','aster-mainnet','extended-mainnet-starknet'])
def test_prepare_other_supported_credential_kinds_without_strategy_or_network(tmp_path,deployment):
 from tests_fc.test_extended_integration import bundle
 from dataclasses import asdict
 s=LiveService(tmp_path/'private')
 try:
  if deployment=='extended-mainnet-starknet':
   raw=asdict(bundle());raw['vault']=str(raw['vault']);secret=raw;account='23'
  else:secret='01'*32;account='0x'+'11'*20
  with patch.object(socket.socket,'connect',side_effect=AssertionError('NO NETWORK')):
   result=s.prepare(0,deployment,account,None,secret,PASSWORD)
  assert result['connections'][0]['deployment']==deployment
  assert not result['configured'] and not result['checked'] and not result['trading_enabled']
  assert not (s.root/'config.json').exists() and not (s.root/'worker').exists()
  assert 'secret' not in result['connections'][0]
 finally:s.close()


def test_prepare_http_auth_csrf_shape_and_secret_free_public_state(tmp_path):
 import json,threading
 from funding_collector.live_web import make_server
 from funding_collector.web_auth import initialize_owner
 from tests_fc.test_live_web_http import login,request
 root=tmp_path/'private';initialize_owner(root,'synthetic-owner-password')
 server=make_server(root,port=0);thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
 payload=dict(leg=0,deployment=CORE,account='123',api_key_index=4,secret='01'*40,passphrase=PASSWORD)
 try:
  assert request(server,'/api/live/prepare','POST',payload)[0]==401
  assert not (root/'vault-0'/'key.json').exists()
  cookie,csrf=login(server)
  assert request(server,'/api/live/prepare','POST',payload,cookie)[0]==403
  assert request(server,'/api/live/prepare','POST',payload,cookie,csrf,origin=False)[0]==403
  assert request(server,'/api/live/prepare','POST',dict(payload,unexpected='field'),cookie,csrf)[0]==400
  assert not (root/'vault-0'/'key.json').exists()
  code,headers,result=request(server,'/api/live/prepare','POST',payload,cookie,csrf,timeout=10)
  assert code==200 and not result['configured'] and not result['trading_enabled']
  assert set(result['connections'][0])=={'deployment','account','signer','api_key_index'}
  assert result['connections'][0]['signer']==_binding(CORE,'123',4,payload['secret']).signer
  public=json.dumps(result)
  assert payload['secret'] not in public and PASSWORD not in public
  assert not any(k in public for k in ('ciphertext','salt','nonce'))
  assert (root/'vault-0'/'key.json').stat().st_mode & 0o777==0o600
  original=(root/'vault-0'/'key.json').read_bytes()
  # Reject subclasses ValueError; the existing HTTP dispatcher maps it to 400.
  assert request(server,'/api/live/prepare','POST',dict(payload,secret='02'*40),cookie,csrf,timeout=10)[0]==400
  assert (root/'vault-0'/'key.json').read_bytes()==original
  assert request(server,'/api/auth/logout','POST',{},cookie,csrf)[0]==200
  assert request(server,'/api/live/prepare','POST',dict(payload,leg=1),cookie,csrf)[0]==401
  assert not (root/'vault-1'/'key.json').exists() and not (root/'worker').exists()
 finally:server.shutdown();server.server_close();thread.join(3)
