"""Deterministic archive crash/recovery and immutable-ledger acceptance."""
import json
import os
import sqlite3
import pytest
from funding_collector.live_web_service import LiveService
from funding_collector.domain import Reject
from funding_collector.live import OrderLedger
from tests_fc.test_supervised import config, PASSWORD
from tests_fc.test_live_worker import pair
from tests_fc.test_simple_launch_backend import OWNER, make_history


@pytest.mark.parametrize('point',['manifest','config.json','entry-cost-policy.json','worker','signer-0','signer-1'])
def test_crash_recovery_finishes_group_before_loading_any_config(tmp_path,point):
    root=tmp_path/'private';service=LiveService(root)
    service.configure(config());make_history(service,sent=True)
    for n,venue in enumerate(pair()):
        ledger=OrderLedger(root/f'signer-{n}',venue.identity)
        ledger.bind_budget(dict(grant_id='old-immutable-grant',total_quantity='1',total_notional='5000',max_orders=2))
        ledger.db.execute('INSERT INTO orders VALUES (?,?,?,?)',('old-intent','{}',27,'UNKNOWN'));ledger.db.commit();ledger.close()
    sidecar=root/'entry-cost-policy.json';sidecar.write_bytes(b'{"old_approval":true}');sidecar.chmod(0o600)
    snapshots={str(p.relative_to(root)):p.read_bytes() for path in ('config.json','entry-cost-policy.json','worker','signer-0','signer-1') for p in ([root/path] if (root/path).is_file() else (root/path).rglob('*')) if p.is_file()}
    class Crash(BaseException):pass
    def checkpoint(stage):
        if stage==point:raise Crash()
    service._archive_checkpoint=checkpoint
    with pytest.raises(Crash):service.delete_strategy(config()['intent']['id'],True,authority_id=OWNER,epoch=service._epoch)
    with pytest.raises(Reject,match='archive_reconciliation_required'):service.configure(config())
    service.close();service=LiveService(root)
    try:
        assert service.status()['strategies']==[] and not service.status()['configured']
        assert service.status()['deletion_warning'] is None
        directory=list((root/'archives').iterdir())[0]
        assert (directory/'complete.json').exists()
        for path,data in snapshots.items():assert (directory/path).read_bytes()==data
        assert all(not (root/name).exists() for name in ('config.json','worker','signer-0','signer-1','entry-cost-policy.json'))
        fresh=config();fresh['intent']['id']='new-after-crash';service.configure(fresh)
        assert service.status()['configured'] and service.status()['deletion_warning'] is None
        service.delete_strategy(config()['intent']['id'],True,authority_id=OWNER,epoch=service._epoch)
        assert service.status()['strategies'][0]['id']=='new-after-crash'
    finally:service.close()


@pytest.mark.parametrize('confirmed',[False,1,'true',None])
def test_delete_requires_exact_true_and_exact_current_id(tmp_path,confirmed):
    service=LiveService(tmp_path/'private');service.configure(config())
    try:
        original=(service.root/'config.json').read_bytes()
        with pytest.raises(Reject):service.delete_strategy(config()['intent']['id'],confirmed,authority_id=OWNER,epoch=service._epoch)
        assert (service.root/'config.json').read_bytes()==original
        with pytest.raises(Reject):service.delete_strategy('foreign-id',True,authority_id=OWNER,epoch=service._epoch)
        assert (service.root/'config.json').read_bytes()==original
    finally:service.close()


def test_delete_refuses_running_and_live_database_writer(tmp_path):
    service=LiveService(tmp_path/'private');service.configure(config())
    try:
        service._running=True
        with pytest.raises(Reject,match='strategy_running'):service.delete_strategy(config()['intent']['id'],True,authority_id=OWNER,epoch=service._epoch)
        service._running=False
        with OrderLedgerContext(service.root/'signer-0',pair()[0].identity):
            with pytest.raises(Reject,match='strategy_running'):service.delete_strategy(config()['intent']['id'],True,authority_id=OWNER,epoch=service._epoch)
        assert (service.root/'config.json').exists() and not (service.root/'archives').exists()
    finally:service._running=False;service.close()


@pytest.mark.parametrize('accepted_partial', [False, True])
def test_trade_history_projects_active_and_archived_round_trip_without_assuming_funding(tmp_path,monkeypatch,accepted_partial):
    root=tmp_path/'private'
    service=LiveService(root)
    cfg=config()
    service.configure(cfg)
    ident=cfg['intent']['id']
    side=cfg['intent']['side']

    def snapshot(side, tick, prices):
        return dict(
            status='COMPLETED_CONFIRMED',intent=dict(id=ident,side=side),
            fills={label:[dict(quantity='1',price=price,executed_at=str(tick+n),fee='0.1',fee_currency='USDC')]
                   for n,(label,price) in enumerate(zip(('primary','hedge'),prices))},
            journal=[],
        )

    entry=snapshot(side,100,('100','105'))
    if accepted_partial:
        entry['intent']['quantity']='2'
        entry['accepted_quantity']='1'
    exit_=snapshot('sell' if side=='buy' else 'buy',200,('103','104'))
    try:
        service._state=entry
        assert service.trade_history()==dict(strategies=[],skipped=0)
        service._state=dict(entry,exit=exit_)
        active=service.trade_history()['strategies'][0]
        if accepted_partial:
            assert active['quantity']=='1' and active['original_target']=='2'
        else:
            assert 'original_target' not in active
        assert active['opened_at']==100 and active['closed_at']==201
        assert active['trade_pnl']==('4' if side=='buy' else '-4')
        assert active['fees']=={'USDC':'0.4'}
        assert 'fills' not in active
        for folder,state in (('worker',entry),('exit-worker',exit_)):
            (root/folder).mkdir()
            with sqlite3.connect(root/folder/'orders.sqlite3') as db:
                db.execute('CREATE TABLE tasks (id TEXT PRIMARY KEY,data TEXT)')
                db.execute('INSERT INTO tasks VALUES (?,?)',(ident,json.dumps(state)))
        service.delete_strategy(ident,True,authority_id=OWNER,epoch=service._epoch)
        assert service.trade_history()['strategies']==[active]
        monkeypatch.setattr('funding_collector.settled_funding.confirmed_funding_amount',lambda *_:None)
        detail=service.trade_history(ident)
        assert detail['funding_usdc'] is None and detail['net_usd'] is None
        assert [f['stage'] for f in detail['fills']]==['entry','entry','exit','exit']
        monkeypatch.setattr('funding_collector.settled_funding.confirmed_funding_amount',lambda *_:'0.3')
        assert service.trade_history(ident)['net_usd']==('3.9' if side=='buy' else '-4.1')
        with pytest.raises(Reject,match='closed strategy not found'):
            service.trade_history('missing')
        archive,=list((root/'archives').iterdir())
        original=(archive/'exit-worker'/'orders.sqlite3').read_bytes()
        with pytest.raises(Reject,match='explicit history deletion'):
            service.delete_trade_history(ident,False)
        assert service.delete_trade_history(ident,True)==dict(id=ident,deleted=True)
        assert service.delete_trade_history(ident,True)==dict(id=ident,deleted=True)
        assert service.trade_history()['strategies']==[]
        assert (archive/'exit-worker'/'orders.sqlite3').read_bytes()==original
        with pytest.raises(Reject,match='closed strategy not found'):
            service.trade_history(ident)
        service.close()
        service=LiveService(root)
        assert service.trade_history()['strategies']==[]
    finally:
        service.close()


class OrderLedgerContext:
    def __init__(self,*args):self.ledger=OrderLedger(*args)
    def __enter__(self):return self.ledger
    def __exit__(self,*args):self.ledger.close()


@pytest.mark.parametrize('missing',['nonce_without_request','pending_without_orders'])
def test_missing_reservation_or_fill_proof_is_not_an_empty_reset(tmp_path,missing):
    service=LiveService(tmp_path/'private');service.configure(config());make_history(service)
    try:
        if missing=='nonce_without_request':
            with OrderLedgerContext(service.root/'signer-0',pair()[0].identity) as ledger:
                ledger.db.execute('UPDATE scope SET nonce=27 WHERE id=1');ledger.db.commit()
        else:
            db=sqlite3.connect(service.root/'worker'/'orders.sqlite3')
            row=json.loads(db.execute('SELECT data FROM tasks').fetchone()[0]);row['phase']='PRIMARY_PENDING'
            db.execute('UPDATE tasks SET data=?',(json.dumps(row),));db.commit();db.close()
        result=service.delete_strategy(config()['intent']['id'],True,authority_id=OWNER,epoch=service._epoch)
        assert result['deletion_warning'] is None
        fresh=config();fresh['intent']['id']='not-a-proof-reset';service.configure(fresh)
        assert service.status()['deletion_warning'] is None
        assert list((service.root/'archives').glob('*/worker/orders.sqlite3'))
    finally:service.close()
