"""Journaled, fail-closed archival of the fixed strategy state group.

A durable manifest is the commit point. Recovery MUST run before loading config.
No vault/owner/lock or account/key nonce-history paths are movable. The operator
accepts responsibility for forgotten exposure; this module never contacts venues.
"""
from contextlib import contextmanager
import fcntl
import json
import os
import re
import sqlite3
import stat
import uuid
from .domain import Reject, number

PATHS=('config.json','entry-cost-policy.json','worker','signer-0','signer-1','exit-worker','exit-signer-0','exit-signer-1')
FUNDING_OBSERVATIONS = 'funding-monitor.json'


def sync(path):
    fd=os.open(path,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    try:os.fsync(fd)
    finally:os.close(fd)


def write_private(path, value):
    fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
    with os.fdopen(fd,'w') as stream:
        json.dump(value,stream,sort_keys=True,allow_nan=False)
        stream.flush();os.fsync(stream.fileno())
    sync(path.parent)


def read_private(path):
    fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW)
    with os.fdopen(fd) as stream:
        info=os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_mode&0o077 or info.st_uid!=os.getuid() or info.st_size>1048576:raise Reject('archive_reconciliation_required')
        return json.load(stream)


def manifests(root):
    directory=root/'archives'
    if not directory.exists():return []
    if directory.is_symlink() or directory.stat().st_mode&0o077:raise Reject('archive_reconciliation_required')
    result=[]
    for path in sorted(directory.iterdir()):
        if not re.fullmatch('[0-9a-f]{32}',path.name) or path.is_symlink() or not path.is_dir() or path.stat().st_mode&0o077:raise Reject('archive_reconciliation_required')
        if not (path/'manifest.json').exists():
            # No durable commit point means no state was ever moved.
            if any(path.iterdir()):raise Reject('archive_reconciliation_required')
            continue
        value=read_private(path/'manifest.json')
        if (set(value)!={'version','strategy_id','paths','blocked'} or value['version']!=1
                or not isinstance(value['strategy_id'],str) or type(value['blocked']) is not bool
                or not isinstance(value['paths'],list) or len(value['paths'])!=len(set(value['paths']))
                or any(p not in PATHS for p in value['paths']) or 'config.json' not in value['paths']):raise Reject('archive_reconciliation_required')
        result.append((path,value))
    return result


def finish(root, directory, manifest, checkpoint=lambda stage:None):
    if (directory/'complete.json').exists():return
    for name in manifest['paths']:
        source=root/name;target=directory/name
        if source.exists() and target.exists():raise Reject('archive_reconciliation_required')
        if source.exists():
            os.rename(source,target)
            sync(root);sync(directory)
        elif not target.exists():raise Reject('archive_reconciliation_required')
        checkpoint(name)
    write_private(directory/'complete.json',{'complete':True})
    sync(root)


def recover(root):
    for directory,manifest in manifests(root):finish(root,directory,manifest)


def tombstoned(root, strategy_id):
    return any(m['strategy_id']==strategy_id for _,m in manifests(root))


def blocked(root):
    # Historical execution evidence is archival, not authority over a new intent.
    # Incomplete/corrupt filesystem transactions still fail closed.
    return any(not (p/'complete.json').exists() for p,m in manifests(root))


def _task_evidence(row):
    if not isinstance(row,dict):return True
    if row.get('status') in ('UNKNOWN','COMPLETED_CONFIRMED','DONE') or row.get('orders'):return True
    if row.get('phase') not in ('BASELINE','PRIMARY_READY'):return True
    if any('write_ahead' in event.get('event','') for event in row.get('journal',[])):return True
    if any(row.get('fills',{}).values()):return True
    for name in ('primary_filled','hedge_filled','residual_base','turnover_reserved'):
        if number(row.get(name,'0'))!=0:return True
    return any(_task_evidence(child) for child in row.get('children',[]))


def has_execution_evidence(root):
    """Only a demonstrably never-sent ledger may admit a distinct future grant."""
    try:
        for name in PATHS[2:]:
            folder=root/name
            if not folder.exists():continue
            known = {'orders.sqlite3','orders.sqlite3-wal','orders.sqlite3-shm','orders.sqlite3-journal','writer.lock'}
            if name == 'worker':
                known.add(FUNDING_OBSERVATIONS)
            if any(p.name not in known for p in folder.iterdir()):return True
            path=folder/'orders.sqlite3'
            if not path.exists():
                if any(folder.iterdir()):return True
                continue
            db=sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)
            try:
                if db.execute('PRAGMA quick_check').fetchone()!=('ok',):return True
                tables=[r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
                for table in tables:
                    quoted='"'+table.replace('"','""')+'"'
                    if table=='scope':
                        rows=db.execute('SELECT nonce FROM scope').fetchall()
                        if not rows or any(type(r[0]) is not int or r[0]!=-1 for r in rows):return True
                        continue
                    if table=='budget':continue
                    if table=='sqlite_sequence':
                        if db.execute('SELECT 1 FROM sqlite_sequence WHERE seq>0').fetchone():return True
                        continue
                    if table=='tasks':
                        if any(_task_evidence(json.loads(r[0])) for r in db.execute('SELECT data FROM tasks')):return True
                    elif db.execute('SELECT 1 FROM '+quoted+' LIMIT 1').fetchone():return True
            finally:db.close()
        return False
    except Exception:return True


@contextmanager
def writers_stopped(root):
    fds=[]
    try:
        for name in PATHS[2:]:
            path=root/name/'writer.lock'
            if path.exists():
                fd=os.open(path,os.O_RDWR|os.O_NOFOLLOW);fds.append(fd)
                try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
                except BlockingIOError:raise Reject('strategy_running') from None
        yield
    finally:
        for fd in fds:os.close(fd)


def archive(root, strategy_id, *, checkpoint=lambda stage:None):
    parent=root/'archives';parent.mkdir(mode=0o700,exist_ok=True);sync(root)
    directory=parent/uuid.uuid4().hex;directory.mkdir(mode=0o700);sync(parent)
    manifest=dict(version=1,strategy_id=strategy_id,paths=[p for p in PATHS if (root/p).exists()],blocked=has_execution_evidence(root))
    write_private(directory/'manifest.json',manifest)
    checkpoint('manifest')
    finish(root,directory,manifest,checkpoint)
    return manifest
