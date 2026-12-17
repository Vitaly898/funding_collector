"""Public account observations and persistent point-in-time balance snapshots."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import os
import sqlite3
import time
from urllib.parse import urlencode

from .domain import Reject, exact_sum, number
from .live import DEPLOYMENTS
from .settled_funding import _read, hypercore_funding_rows, lighter_funding_rows


NATIVE = 'hyperliquid-mainnet-native'
ENTROPY = 'entropy-mainnet-io'
HYPERCORE = {NATIVE, ENTROPY}
LIGHTER = {'lighter-core-mainnet','lighter-rh-mainnet'}
OBSERVATION_ERRORS = (OSError,ValueError,TypeError,KeyError)


def account_funding(identity, start, end):
    deployment = identity.deployment
    events = {}
    if deployment in HYPERCORE:
        for row in hypercore_funding_rows(identity,start,end):
            delta = row['delta']
            coin = delta['coin']
            at = number(row['time'], True)/1000
            matches = coin.startswith('io:') if deployment==ENTROPY else ':' not in coin
            if start <= at < end and matches and delta['type']=='funding':
                key = (row['time'],row['hash'],coin)
                amount = number(delta['usdc'])
                if key in events and events[key]!=amount:
                    raise Reject('conflicting funding records')
                events[key]=amount
    elif deployment in LIGHTER:
        for row in lighter_funding_rows(identity,start,end):
            if start <= number(row['timestamp'],True) < end:
                key = (row['market_id'],row['funding_id'])
                amount = number(row['change'])
                if key in events and events[key]!=amount:
                    raise Reject('conflicting funding records')
                events[key]=amount
    else:
        return None
    return str(exact_sum(events.values()))


def _balance(identity):
    deployment = identity.deployment
    url = DEPLOYMENTS[deployment][0]
    account = identity.account
    if deployment in HYPERCORE:
        def hl(kind, **fields):
            return _read(url+'/info',dict(type=kind,user=account,**fields))
        mode = hl('userAbstraction')
        if mode in ('unifiedAccount','portfolioMargin'):
            spot = hl('spotClearinghouseState')['balances']
            return exact_sum(number(row['total']) for row in spot if row['coin']=='USDC'), 'shared_usdc'
        if mode not in ('disabled','default','dexAbstraction'):
            raise Reject('unsupported account balance mode')
        state = hl('clearinghouseState',dex='io' if deployment==ENTROPY else '')
        return number(state['marginSummary']['accountValue']), 'perp_equity'
    if deployment in LIGHTER:
        query = urlencode(dict(by='index',value=account,active_only='false'))
        data = _read(url+'/api/v1/account?'+query)
        if data.get('code')!=200 or len(data['accounts'])!=1 or str(data['accounts'][0]['account_index'])!=account:
            raise Reject('balance account mismatch')
        return number(data['accounts'][0]['collateral']), 'collateral'
    return None


def record_balances(root, identities):
    def observe(identity):
        try:
            value = _balance(identity)
        except OBSERVATION_ERRORS:
            return None
        if value is not None:
            amount,basis=value
            return identity.deployment,identity.account,time.time(),str(amount),basis

    with ThreadPoolExecutor(max_workers=4) as pool:
        snapshots=[row for row in pool.map(observe,identities) if row is not None]
    if snapshots:
        path=root/'account-history.sqlite3'
        fd=os.open(path,os.O_CREAT|os.O_NOFOLLOW|os.O_RDWR,0o600)
        os.close(fd)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute('''CREATE TABLE IF NOT EXISTS balances (
                deployment TEXT, account TEXT, at REAL, amount TEXT, basis TEXT,
                PRIMARY KEY (deployment, account, at))''')
            db.executemany('INSERT INTO balances VALUES (?,?,?,?,?)',snapshots)
    return dict(captured=len(snapshots), requested=len(identities))


def period_stats(root, identities, start, end):
    path=root/'account-history.sqlite3'
    boundaries={}
    if path.is_file() and not path.is_symlink():
        with closing(sqlite3.connect(path.as_uri()+'?mode=ro', uri=True)) as db:
            for identity in identities:
                snapshots=[]
                for cutoff in (start,end):
                    row=db.execute('SELECT at,amount,basis FROM balances WHERE deployment=? AND account=? AND at<=? ORDER BY at DESC LIMIT 1',
                                   (identity.deployment,identity.account,cutoff)).fetchone()
                    snapshots.append(dict(at=row[0],amount=row[1],basis=row[2]) if row else None)
                boundaries[identity.deployment,identity.account]=snapshots

    def stats(identity):
        try:
            funding=account_funding(identity,start,end)
        except OBSERVATION_ERRORS:
            funding=None
        first,last=boundaries.get((identity.deployment,identity.account),(None,None))
        return dict(deployment=identity.deployment,account_tail=identity.account[-8:],
                    funding_usdc=funding,start_balance=first,end_balance=last)

    with ThreadPoolExecutor(max_workers=4) as pool:
        return dict(accounts=list(pool.map(stats,identities)))
