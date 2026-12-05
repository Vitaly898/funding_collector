"""Automatic policy adversarial cases; synthetic observations, no SDK/network."""
import copy
from dataclasses import asdict,replace
import json
from pathlib import Path
import time
from types import SimpleNamespace as NS
import pytest
from funding_collector.domain import Reject
from funding_collector.entry_cost_policy import SIDECAR,validate_fee_snapshot,require_fee_bound
from funding_collector.live_web_service import LiveService
from funding_collector.signer_session import stepwise_budget
from tests_fc.server_cost_sdk_probe import configuration,reader


def fees(spec):
    return dict(source='lighter.accountLimits',identity=asdict(spec.identity),symbol=spec.symbol,
                asset_id=spec.asset_id,product='linear_perpetual',unit='bps',maker_fee_bps='0.25',
                taker_fee_bps='3',tier='premium',observed_at=time.time())


def install_readonly(s,monkeypatch,mutator=lambda row,n:row):
    class ReadOnly:
        def __init__(self,spec,n):self.spec=replace(spec,stepwise=None);self.n=n;self.vault=NS(lock=lambda:None)
        async def registration(self):return True
        async def positions(self):return []
        async def open_orders(self):return []
        async def account_fees(self):return mutator(fees(self.spec),self.n)
        def close(self):pass
    monkeypatch.setattr(s,'_open',lambda *a:[ReadOnly(spec,n) for n,spec in enumerate(s._config.specs)])


@pytest.mark.parametrize('failure',['lost','stale','future','identity','symbol','asset','unit','source','negative','nan','unknown','tier'])
def test_invalid_fee_observation_never_publishes(tmp_path,monkeypatch,failure):
    root=tmp_path/'private';c,_=configuration(root)
    s=LiveService(root,public_reader=reader);s.configure(c)
    def mutate(row,n):
        if n==0:return row
        if failure=='lost':raise Reject('synthetic transport loss')
        if failure=='unknown':return None
        if failure=='stale':row['observed_at']-=31
        if failure=='future':row['observed_at']+=60
        if failure=='identity':row['identity']['account']='999'
        if failure=='symbol':row['symbol']='BTC'
        if failure=='asset':row['asset_id']+=1
        if failure=='unit':row['unit']='fraction'
        if failure=='source':row['source']='browser-input'
        if failure=='negative':row['taker_fee_bps']='-1'
        if failure=='nan':row['maker_fee_bps']='NaN'
        if failure=='tier':row['tier']=''
        return row
    install_readonly(s,monkeypatch,mutate)
    try:
        with pytest.raises(Reject):s.check(['synthetic-passphrase']*2)
        assert not s.status()['checked'] and not s._config.auto_cost
        assert not (root/SIDECAR).exists()
        assert not (root/'worker').exists()
    finally:s.close()


@pytest.mark.parametrize('revoke',['epoch','authorization'])
def test_fee_rpc_revocation_is_fenced_at_publication(tmp_path,monkeypatch,revoke):
    root=tmp_path/'private';c,_=configuration(root)
    s=LiveService(root,public_reader=reader);s.configure(c)
    active=[True];s._authorization=lambda:active[0]
    def mutate(row,n):
        if n==1:
            if revoke=='epoch':s.stop()
            else:active[0]=False
        return row
    install_readonly(s,monkeypatch,mutate)
    try:
        with pytest.raises(Reject):s.check(['synthetic-passphrase']*2)
        assert not s.status()['checked'] and not (root/SIDECAR).exists()
    finally:s.close()


def test_recheck_lower_fees_preserves_grants_higher_rejects(tmp_path,monkeypatch):
    root=tmp_path/'private';c,_=configuration(root)
    s=LiveService(root,public_reader=reader);s.configure(c)
    install_readonly(s,monkeypatch)
    try:
        s.check(['synthetic-passphrase']*2)
        raw=(root/SIDECAR).read_bytes();grants=[stepwise_budget(spec) for spec in s._config.specs]
        assert (root/SIDECAR).stat().st_mode&0o777==0o600
        def lower(row,n):row.update(maker_fee_bps='0',taker_fee_bps='1',tier='changed-lower');return row
        install_readonly(s,monkeypatch,lower)
        s.check(['synthetic-passphrase']*2)
        assert [stepwise_budget(spec) for spec in s._config.specs]==grants
        assert (root/SIDECAR).read_bytes()==raw
        def higher(row,n):row.update(maker_fee_bps='1',taker_fee_bps='5',tier='changed-higher');return row
        install_readonly(s,monkeypatch,higher)
        with pytest.raises(Reject):s.check(['synthetic-passphrase']*2)
        assert not s.status()['checked'] and (root/SIDECAR).read_bytes()==raw
    finally:s.close()


def test_reconfigure_clears_old_approval_and_digest_tampering_refused(tmp_path,monkeypatch):
    root=tmp_path/'private';c,_=configuration(root)
    s=LiveService(root,public_reader=reader);s.configure(c)
    install_readonly(s,monkeypatch)
    try:
        s.check(['synthetic-passphrase']*2)
        c['intent']['id']='changed'
        s.configure(c)
        assert not s._config.auto_cost and not (root/SIDECAR).exists()
        s.check(['synthetic-passphrase']*2)
    finally:s.close()
    c['intent']['side']='sell';(root/'config.json').write_text(json.dumps(c))
    with pytest.raises(Reject):LiveService(root)


@pytest.mark.parametrize('spoof',[dict(maker_fee_bps='0'),dict(server_auto=True),dict(source='lighter.accountLimits')])
def test_client_cannot_inject_partial_cost_or_provenance(tmp_path,spoof):
    root=tmp_path/'private';c,_=configuration(root)
    s=LiveService(root)
    try:
        c['intent']['stepwise'].update(spoof)
        with pytest.raises(Reject):s.configure(c)
        assert not (root/'config.json').exists() and not (root/SIDECAR).exists()
    finally:s.close()


@pytest.mark.parametrize('tamper',['policy','source_scope','permissions','symlink'])
def test_persisted_approval_tampering_is_rejected(tmp_path,monkeypatch,tamper):
    root=tmp_path/'private';c,_=configuration(root)
    s=LiveService(root,public_reader=reader);s.configure(c)
    install_readonly(s,monkeypatch)
    try:s.check(['synthetic-passphrase']*2)
    finally:s.close()
    path=root/SIDECAR
    if tamper=='permissions':path.chmod(0o644)
    elif tamper=='symlink':
        target=root/'original-policy.json';path.rename(target);path.symlink_to(target)
    else:
        saved=json.loads(path.read_text())
        if tamper=='policy':
            assert saved['policy']['reserve_bps']!='1'
            saved['policy']['reserve_bps']='1'
        else:saved['sources'][1]['identity']['account']='999'
        path.write_text(json.dumps(saved))
    with pytest.raises(Reject):LiveService(root)


def test_unsupported_deployment_fails_closed(tmp_path,monkeypatch):
    from tests_fc.test_server_entry_policy import auto_config
    root=tmp_path/'private';s=LiveService(root)
    s.configure(auto_config())
    install_readonly(s,monkeypatch)
    try:
        with pytest.raises(Reject):s.check(['synthetic-passphrase']*2)
        assert not (root/SIDECAR).exists()
    finally:s.close()
