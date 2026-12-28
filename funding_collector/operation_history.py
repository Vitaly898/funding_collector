"""Account/key nonce + wire-ID continuity, independent of operation budgets.

Only high-water marks and duplicate identities cross operations. Archived orders,
UNKNOWN outcomes, fill proofs and spent grants remain in their original journals.
A shared reservation commits before the local write-ahead reservation: a crash
may consume a nonce without sending, but can never make it reusable.
"""
import json
import hashlib
import fcntl
import os
from pathlib import Path
import sqlite3
import stat
from contextlib import contextmanager
from .domain import Reject


STRATEGY_DIRECTORY = 'live-strategies'
CONVERGENCE_DIRECTORY = 'convergence-runs'


def account_history_root(journal):
    root = Path(journal).parent
    return root.parent.parent if root.parent.name in (STRATEGY_DIRECTORY, CONVERGENCE_DIRECTORY) else root


class NonceHistory:
    def __init__(self, root, identity):
        root=Path(root)
        folder=root/'nonce-history'
        folder.mkdir(mode=0o700,parents=True,exist_ok=True)
        for p in (folder,*folder.parents):
            if p.is_symlink():raise Reject('unsafe nonce history')
        if folder.stat().st_mode&0o077:raise Reject('unsafe nonce history')
        path=folder/'history.sqlite3'
        fd=os.open(path,os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
        try:
            info=os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_mode&0o077 or info.st_uid!=os.getuid():raise Reject('unsafe nonce history')
        finally:os.close(fd)
        self.db=sqlite3.connect(path)
        self.scope=json.dumps(identity.nonce_scope)
        name=hashlib.sha256(self.scope.encode()).hexdigest()
        self.writer_lock=folder/f'{name}.lock'
        try:
            self.db.execute('PRAGMA synchronous=FULL')
            self.db.execute('CREATE TABLE IF NOT EXISTS nonces (scope TEXT PRIMARY KEY, last INTEGER NOT NULL)')
            self.db.execute('CREATE TABLE IF NOT EXISTS reserved (scope TEXT, id TEXT, PRIMARY KEY(scope,id))')
            self.db.execute('CREATE TABLE IF NOT EXISTS client_map (scope TEXT, n INTEGER, id TEXT, PRIMARY KEY(scope,n), UNIQUE(scope,id))')
            # Read old evidence without rebinding or resetting its immutable grant.
            paths=[root/f'signer-{n}'/'orders.sqlite3' for n in (0,1)]
            paths+=list((root/'archives').glob('*/signer-*/orders.sqlite3'))
            evidence=[]
            for source in paths:
                if source.exists():
                    snapshot=self._read_evidence(source)
                    if snapshot is not None:evidence.append(snapshot)
            self.db.execute('INSERT OR IGNORE INTO nonces VALUES (?,-1)',(self.scope,))
            for snapshot in evidence:self._import(snapshot)
            self.db.commit()
        except BaseException:
            self.db.close();raise

    def _read_evidence(self,path):
        if path.is_symlink():raise Reject('unsafe historical nonce journal')
        source=sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True)
        try:
            source.execute('BEGIN')
            if source.execute('PRAGMA quick_check').fetchone()!=('ok',):raise Reject('corrupt historical nonce journal')
            row=source.execute('SELECT value,nonce FROM scope WHERE id=1').fetchone()
            if row is None:raise Reject('missing historical nonce scope')
            if row[0]!=self.scope:return
            orders=source.execute('SELECT id FROM orders').fetchall()
            has_map=source.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='client_map'").fetchone()
            clients=source.execute('SELECT n,id FROM client_map').fetchall() if has_map else []
            return row[1],orders,clients
        finally:source.close()

    def _import(self,snapshot):
        last,orders,clients=snapshot
        self.db.execute('UPDATE nonces SET last=MAX(last,?) WHERE scope=?',(last,self.scope))
        self.db.executemany('INSERT OR IGNORE INTO reserved VALUES (?,?)',((self.scope,ident) for ident, in orders))
        for n,ident in clients:
            old=self.db.execute('SELECT n FROM client_map WHERE scope=? AND id=?',(self.scope,ident)).fetchone()
            if old is not None and old!=(n,):raise Reject('historical wire identity changed')
            collision=self.db.execute('SELECT id FROM client_map WHERE scope=? AND n=?',(self.scope,n)).fetchone()
            if collision is not None and collision!=(ident,):raise Reject('historical wire identity collision')
            self.db.execute('INSERT OR IGNORE INTO client_map VALUES (?,?,?)',(self.scope,n,ident))

    def reserve(self, ident, nonce, *, monotonic=False):
        try:
            self.db.execute('BEGIN IMMEDIATE')
            last=self.db.execute('SELECT last FROM nonces WHERE scope=?',(self.scope,)).fetchone()[0]
            if not monotonic and nonce<=last:raise Reject('account/key nonce reused or regressed')
            nonce=max(nonce,last+1) if monotonic else nonce
            if self.db.execute('SELECT 1 FROM reserved WHERE scope=? AND id=?',(self.scope,ident)).fetchone():raise Reject('client identity already consumed by operation')
            self.db.execute('INSERT INTO reserved VALUES (?,?)',(self.scope,ident))
            self.db.execute('UPDATE nonces SET last=? WHERE scope=?',(nonce,self.scope))
            self.db.commit()
            return nonce
        except BaseException:self.db.rollback();raise

    def client_index(self,ident):
        try:
            self.db.execute('BEGIN IMMEDIATE')
            row=self.db.execute('SELECT n FROM client_map WHERE scope=? AND id=?',(self.scope,ident)).fetchone()
            if row is None:
                n=self.db.execute('SELECT COALESCE(MAX(n),0)+1 FROM client_map WHERE scope=?',(self.scope,)).fetchone()[0]
                if not 1<=n<2**48:raise Reject('wire client identity exhausted')
                self.db.execute('INSERT INTO client_map VALUES (?,?,?)',(self.scope,n,ident))
            else:n=row[0]
            self.db.commit();return n
        except BaseException:self.db.rollback();raise

    @contextmanager
    def transaction_writer(self):
        """Serialize nonce fetch, reservation and send for a shared signing key."""
        fd=os.open(self.writer_lock,os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
        try:
            info=os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_mode&0o077 or info.st_uid!=os.getuid():
                raise Reject('unsafe nonce writer lock')
            fcntl.flock(fd,fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def close(self):self.db.close()
