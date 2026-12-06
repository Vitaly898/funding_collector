"""Offline managed custody: public synthetic keys, real encrypted KeyStore."""
import hashlib
import pytest
from funding_collector.domain import Reject
from funding_collector.live_web_service import LiveService
from tests_fc.test_supervised import config, PASSWORD, KEYS
from tests_fc.test_live_web_service import Session
from tests_fc.supervised_probe import public_reader

OWNER=hashlib.sha256(b'managed-test-owner').hexdigest()

def prepare(service):
    for n,key in enumerate(KEYS):
        c=config()['legs'][n]['identity']
        service.prepare(n,c['deployment'],c['account'],c['api_key_index'],key,PASSWORD)

def test_prepare_restart_launch_without_explicit_unlock(tmp_path):
    root=tmp_path/'private'
    service=LiveService(root)
    prepare(service)
    assert all(v['automatic_ready'] for v in service.status()['vaults'])
    assert not service.status()['running']
    service.close()
    sessions=[]
    def factory(v,s):
        item=Session(v,s);sessions.append(item);return item
    service=LiveService(root,session_factory=factory,public_reader=public_reader)
    try:
        service.configure(config())
        service.launch(config()['intent']['id'],True,authority_id=OWNER,epoch=service._epoch)
        assert len(sessions)==4
        assert all(s.closed for s in sessions[:2])
    finally:service.close()


def legacy(service):
    from funding_collector.keystore import KeyStore
    for n,key in enumerate(KEYS):
        c=config()['legs'][n]['identity']
        from funding_collector.live import Identity
        KeyStore(service.root/f'vault-{n}').create(Identity(**c),key,PASSWORD)


def test_legacy_migration_validates_both_before_persistence(tmp_path):
    s=LiveService(tmp_path/'private')
    try:
        legacy(s)
        with pytest.raises(Reject):s.unlock_runtime([PASSWORD,'wrong password fixture'],authority_id=OWNER,epoch=s._epoch)
        assert not (s.root/'managed-custody').exists()
        assert not any(v['automatic_ready'] for v in s.status()['vaults'])
        s.unlock_runtime([PASSWORD]*2,authority_id=OWNER,epoch=s._epoch)
        s.stop()
        assert all(v['automatic_ready'] for v in s.status()['vaults'])
    finally:s.close()
    s=LiveService(tmp_path/'private')
    try:assert all(v['automatic_ready'] for v in s.status()['vaults'])
    finally:s.close()


@pytest.mark.parametrize('damage',['permissions','symlink','hardlink','tamper','swap','missing_master','bad_master','vault_replace'])
def test_managed_corruption_refused(tmp_path,damage):
    from funding_collector.managed_custody import ManagedCustody
    s=LiveService(tmp_path/'private')
    try:
        prepare(s)
        folder=s.root/'managed-custody'; path=folder/'slot-0.json'
        if damage=='permissions':path.chmod(0o644)
        elif damage=='symlink':
            old=path.read_bytes();path.unlink();other=folder/'other';other.write_bytes(old);other.chmod(0o600);path.symlink_to(other)
        elif damage=='hardlink':
            import os
            os.link(path,folder/'other')
        elif damage=='tamper':path.write_bytes(b'{}')
        elif damage=='swap':path.write_bytes((folder/'slot-1.json').read_bytes())
        elif damage=='missing_master':(folder/'master').unlink()
        elif damage=='bad_master':(folder/'master').write_bytes(b'x'*32)
        else:
            vault=s.root/'vault-0'/'key.json';vault.write_bytes(vault.read_bytes()+b' ')
        custody=ManagedCustody(s.root)
        assert not custody.ready(0)
        with pytest.raises(Exception):custody.enroll(0,PASSWORD)
        if damage=='missing_master':assert not (folder/'master').exists()
    finally:s.close()


def test_managed_wrapper_contains_no_plaintext_and_prepare_no_sdk(tmp_path):
    s=LiveService(tmp_path/'private',session_factory=lambda *a:pytest.fail('SDK construction forbidden'))
    try:
        prepare(s)
        for p in (s.root/'managed-custody').iterdir():
            data=p.read_bytes()
            assert PASSWORD.encode() not in data
            assert all(key.encode() not in data for key in KEYS)
        assert not s._runtime_lease and not s.status()['running']
    finally:s.close()


def test_logout_during_managed_read_cannot_publish_lease(tmp_path,monkeypatch):
    from funding_collector.managed_custody import ManagedCustody
    s=LiveService(tmp_path/'private')
    try:
        prepare(s);s.configure(config());epoch=s._epoch
        original=ManagedCustody.password
        fired=[False]
        def revoked(self,slot):
            value=original(self,slot)
            if slot==1 and not fired[0]:
                fired[0]=True;s.stop()
            return value
        monkeypatch.setattr(ManagedCustody,'password',revoked)
        with pytest.raises(Reject):s.launch(config()['intent']['id'],True,authority_id=OWNER,epoch=epoch)
        assert s._runtime_lease is None
        assert not (s.root/'worker').exists()
    finally:
        monkeypatch.undo();s.close()


def test_logout_during_legacy_validation_leaves_no_envelopes(tmp_path,monkeypatch):
    from funding_collector.keystore import KeyStore
    s=LiveService(tmp_path/'private')
    try:
        legacy(s);epoch=s._epoch;original=KeyStore.unlock
        def revoked(self,*a,**kw):
            original(self,*a,**kw);s.stop()
        monkeypatch.setattr(KeyStore,'unlock',revoked)
        with pytest.raises(Reject):s.unlock_runtime([PASSWORD]*2,authority_id=OWNER,epoch=epoch)
        assert not (s.root/'managed-custody').exists()
    finally:s.close()
