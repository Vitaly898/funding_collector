"""Synthetic custody and local-only launch acceptance. No exchange transport."""
import hashlib
import json
import time
import pytest
from funding_collector.domain import Reject
from funding_collector.live_web_service import LiveService
from tests_fc.test_supervised import config, PASSWORD, KEYS
from tests_fc.test_live_web_service import Session, wait_for
from tests_fc.supervised_probe import public_reader

OWNER=hashlib.sha256(b'synthetic-cookie').hexdigest()
OTHER=hashlib.sha256(b'other-cookie').hexdigest()

@pytest.fixture
def service(tmp_path):
    s=LiveService(tmp_path/'private',session_factory=lambda *a: (_ for _ in ()).throw(AssertionError('no SDK')),public_reader=public_reader)
    for n,key in enumerate(KEYS):
        c=config()['legs'][n]['identity']
        s.prepare(n,c['deployment'],c['account'],c['api_key_index'],key,PASSWORD)
    yield s
    s.close()

def unlock(s):
    return s.unlock_runtime([PASSWORD]*2,authority_id=OWNER,epoch=s._epoch)

def test_unlock_before_configuration_is_session_bound_ram_only_and_zeroed(service):
    before={str(p.relative_to(service.root)):p.read_bytes() for p in service.root.rglob('*') if p.is_file()}
    result=unlock(service)
    assert result['runtime_unlock']['ready'] is True
    assert time.time()<result['runtime_unlock']['expires_at']<=time.time()+300
    assert service.status(authority_id=OTHER)['runtime_unlock']=={'ready':False,'expires_at':None}
    assert service.status()['runtime_unlock']['ready'] is False
    assert not result['configured'] and not result['trading_enabled']
    assert before=={str(p.relative_to(service.root)):p.read_bytes() for p in service.root.rglob('*') if p.is_file()}
    buffers=service._runtime_lease['passphrases']
    assert all(type(p) is bytearray for p in buffers)
    service.stop()
    assert all(not any(p) for p in buffers)
    assert service.status(authority_id=OWNER)['runtime_unlock']['ready'] is False


def test_launch_uses_fresh_readonly_flat_check_then_existing_worker_and_consumes(service):
    sessions=[]
    def factory(v,s):
        item=Session(v,s);sessions.append(item);return item
    service._factory=factory
    unlock(service)
    service.configure(config())
    assert service.status(authority_id=OWNER)['runtime_unlock']['ready']
    result=service.launch(config()['intent']['id'],True,authority_id=OWNER,epoch=service._epoch)
    assert len(sessions)==4 and all(s.closed for s in sessions[:2])
    assert not result['runtime_unlock']['ready']
    wait_for(lambda:len(sessions[-2].calls)==1)
    from decimal import Decimal
    p,h=sessions[-2:]
    p.fraction=Decimal(1);p.result='filled'
    wait_for(lambda:len(h.calls)==1)
    h.fraction=Decimal(1);h.result='filled'
    wait_for(lambda:not service.status()['running'])
    assert service.status()['state']['status']=='COMPLETED_CONFIRMED'
    assert len(p.calls)==len(h.calls)==1


def test_delete_empty_strategy_preserves_vaults_tombstones_and_allows_distinct_config(service):
    service.configure(config())
    unlock(service)
    vaults=[(service.root/f'vault-{n}'/'key.json').read_bytes() for n in (0,1)]
    ident=config()['intent']['id']
    result=service.delete_strategy(ident,True,authority_id=OWNER,epoch=service._epoch)
    assert result['strategies']==[] and not result['configured']
    assert not result['runtime_unlock']['ready']
    assert vaults==[(service.root/f'vault-{n}'/'key.json').read_bytes() for n in (0,1)]
    assert list((service.root/'archives').glob('*/config.json'))
    with pytest.raises(Reject):service.configure(config())
    fresh=config();fresh['intent']['id']='fresh-strategy'
    service.configure(fresh)
    service.delete_strategy(ident,True,authority_id=OWNER,epoch=service._epoch)
    assert service.status()['strategies'][0]['id']=='fresh-strategy'


def make_history(s, *, sent=False):
    import os,sqlite3
    from tests_fc.test_live_worker import pair
    from funding_collector.live_worker import Worker
    with Worker(s.root/'worker',*pair()) as worker:
        worker.add(config()['intent'])
        state=worker.state(config()['intent']['id'])
        state['status']='ATTENTION'
        if sent:state['orders']={'primary':{'status':'UNKNOWN','client_id':'old-pending'}}
        worker._save(state)
    s._load_observation()
    return (s.root/'worker'/'orders.sqlite3').read_bytes()


def test_archived_unknown_history_blocks_distinct_strategy_even_after_restart(tmp_path):
    root=tmp_path/'private';s=LiveService(root)
    s.configure(config());old=make_history(s,sent=True)
    s.delete_strategy(config()['intent']['id'],True,authority_id=OWNER,epoch=s._epoch)
    archived=list((root/'archives').glob('*/worker/orders.sqlite3'))
    assert len(archived)==1 and archived[0].read_bytes()==old
    fresh=config();fresh['intent']['id']='not-a-budget-reset'
    s.configure(fresh)
    with pytest.raises(Reject,match='archive_reconciliation_required'):
        s.start([PASSWORD]*2,'ARM EXACT SCOPED ORDERS')
    s.close();s=LiveService(root)
    try:
        assert s.status()['deletion_warning']=='archive_reconciliation_required'
        with pytest.raises(Reject,match='archive_reconciliation_required'):
            s.check([PASSWORD]*2)
        assert not (root/'worker').exists()
    finally:s.close()


def test_never_sent_attention_can_be_archived_and_reconfigured_without_migrating_grant(tmp_path):
    s=LiveService(tmp_path/'private')
    try:
        s.configure(config());old=make_history(s)
        s.delete_strategy(config()['intent']['id'],True,authority_id=OWNER,epoch=s._epoch)
        assert not (s.root/'worker').exists()
        assert list((s.root/'archives').glob('*/worker/orders.sqlite3'))[0].read_bytes()==old
        fresh=config();fresh['intent']['id']='new-policy-intent'
        s.configure(fresh)
        assert s.status()['strategies'][0]['id']=='new-policy-intent'
        assert s.status().get('deletion_warning') is None
    finally:s.close()


@pytest.mark.parametrize('change',['stop','configure','expiry'])
def test_original_launch_authority_survives_no_check_start_gap(service,monkeypatch,change):
    sessions=[]
    def factory(v,s):
        item=Session(v,s);sessions.append(item);return item
    service._factory=factory;service.configure(config());unlock(service)
    original=service.check
    def changed(*args,**kwargs):
        if change=='stop':service.stop()
        elif change=='configure':
            c=config();c['intent']['id']='concurrent-replacement';service.configure(c)
        else:service._runtime_lease['deadline']=0
        return original(*args,**kwargs)
    monkeypatch.setattr(service,'check',changed)
    with pytest.raises(Reject):service.launch(config()['intent']['id'],True,authority_id=OWNER,epoch=service._epoch)
    assert sessions==[]
    assert not service.status()['checked']
    assert not (service.root/'worker').exists()


@pytest.mark.parametrize('bad,expected',[(False,'positions_not_flat'),(1,'positions_not_flat'),('true','positions_not_flat')])
def test_checkbox_is_exact_true_not_truthy(service,bad,expected):
    service.configure(config());unlock(service)
    with pytest.raises(Reject,match=expected):
        service.launch(config()['intent']['id'],bad,authority_id=OWNER,epoch=service._epoch)
    assert service._runtime_lease is None
    assert not (service.root/'worker').exists()


@pytest.mark.parametrize('inventory,orders,expected',[
    ([{'symbol':'ETH','quantity':'1'}],[],'positions_not_flat'),
    ([{'symbol':'OTHER','quantity':'-0.1'}],[],'positions_not_flat'),
    ([],[{'foreign':'open-order'}],'open_orders_present')])
def test_launch_requires_actual_both_account_flatness_and_zero_foreign_orders(service,inventory,orders,expected):
    sessions=[];armed=[]
    class Private(Session):
        async def positions(self):return inventory
        async def open_orders(self):return orders
        def unlock(self,*a,**k):armed.append(True);super().unlock(*a,**k)
    def factory(v,s):
        item=Private(v,s);sessions.append(item);return item
    service._factory=factory;service.configure(config());unlock(service)
    with pytest.raises(Reject,match=expected):
        service.launch(config()['intent']['id'],True,authority_id=OWNER,epoch=service._epoch)
    assert len(sessions)==2 and all(s.closed for s in sessions) and not armed
    assert not (service.root/'worker').exists()
    assert service._runtime_lease is None


@pytest.mark.parametrize('change',['wrong_id','other_owner','expired','stop'])
def test_launch_stale_or_wrong_authority_never_initializes_sdk(service,change):
    service.configure(config());unlock(service)
    ident=config()['intent']['id'];authority=OWNER;epoch=service._epoch
    if change=='wrong_id':ident='another-strategy'
    elif change=='other_owner':authority=OTHER
    elif change=='expired':service._runtime_lease['deadline']=0
    else:service.stop()
    with pytest.raises(Reject):service.launch(ident,True,authority_id=authority,epoch=epoch)
    assert service._runtime_lease is None
    assert not (service.root/'worker').exists()


def test_old_lease_timer_cannot_clear_a_new_lease(service):
    unlock(service);old=service._runtime_lease;old_callback=service._lease_timer.function
    unlock(service);fresh=service._runtime_lease
    assert old is not fresh and all(not any(p) for p in old['passphrases'])
    old_callback()
    assert service._runtime_lease is fresh and service.status(authority_id=OWNER)['runtime_unlock']['ready']
    fresh['deadline']=0
    assert not service.status(authority_id=OWNER)['runtime_unlock']['ready']
    assert all(not any(p) for p in fresh['passphrases'])


def test_lease_expiring_after_preflight_before_start_returns_runtime_locked(service,monkeypatch):
    service._factory=Session;service.configure(config());unlock(service)
    original=service.start
    def expired(*args,**kwargs):
        service._runtime_lease['deadline']=0
        return original(*args,**kwargs)
    monkeypatch.setattr(service,'start',expired)
    with pytest.raises(Reject,match='runtime_locked'):
        service.launch(config()['intent']['id'],True,authority_id=OWNER,epoch=service._epoch)
    assert service._runtime_lease is None and not (service.root/'worker').exists()


def test_rejected_config_identity_change_revokes_identity_lease(service):
    service.configure(config());unlock(service)
    c=config();c['legs'][0]['identity']['signer']='0x'+'33'*20
    with pytest.raises(Reject):service.configure(c)
    assert service.status(authority_id=OWNER)['runtime_unlock']['ready'] is False
