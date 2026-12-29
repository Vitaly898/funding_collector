"""Private execution foundation. Not registered with HTTP/public/paper dispatch.

Local filters are defense in depth, NOT protocol permissions. Dedicated agents
and separately funded owners remain required. No approvals/transfer API exists.
"""
from dataclasses import dataclass, field
from decimal import Decimal, Inexact, localcontext
from pathlib import Path
import fcntl
import json
import os
import re
import sqlite3
import time
from .domain import DECIMAL_REPRESENTATION_LIMIT, Reject, number, exact_sum
from .usdt_perps import BINANCE, BYBIT, ORIGINS

DEPLOYMENTS = {'hyperliquid-mainnet-native': ('https://api.hyperliquid.xyz', None),
               'evedex-arbitrum-one': ('https://trading-api.evedex.com', 42161),
               'entropy-mainnet-io': ('https://api.hyperliquid.xyz', None),
               'lighter-core-mainnet': ('https://mainnet.zklighter.elliot.ai', 304),
               'lighter-rh-mainnet': ('https://api.rh.lighter.xyz', 466324),
               'extended-mainnet-starknet': ('https://api.starknet.extended.exchange', None),
               'aster-mainnet': ('https://fapi.asterdex.com', 1666),
               **{venue: (url, None) for venue, url in ORIGINS.items()}}


FEE_CURRENCY = {
    BINANCE: 'USDT', BYBIT: 'USDT',
    'evedex-arbitrum-one': 'USD',
    'hyperliquid-mainnet-native': 'USDC', 'entropy-mainnet-io': 'USDC',
    'lighter-core-mainnet': 'USDC', 'lighter-rh-mainnet': 'USDC',
    'extended-mainnet-starknet': 'USD', 'aster-mainnet': 'USDT',
}


@dataclass(frozen=True)
class Identity:
    deployment: str
    account: str
    signer: str
    api_key_index: int | None = None

    def __post_init__(self):
        if self.deployment not in DEPLOYMENTS or not isinstance(self.signer,str) or not 1 <= len(self.signer) <= 128:
            raise Reject('unsupported deployment or signer identity')
        if self.deployment in ('hyperliquid-mainnet-native','entropy-mainnet-io','aster-mainnet'):
            if (not all(re.fullmatch(r'0x[0-9a-fA-F]{40}', x) for x in (self.account,self.signer))
                    or self.account.lower()==self.signer.lower() or self.api_key_index is not None):
                raise Reject('dedicated HL agent and separate account required')
        elif self.deployment in ORIGINS:
            pattern = r'[A-Za-z0-9_-]{1,80}' if self.deployment == BINANCE else r'[1-9][0-9]{0,20}'
            if (not isinstance(self.account, str) or not re.fullmatch(pattern, self.account)
                    or not re.fullmatch(r'[0-9a-f]{64}', self.signer) or self.api_key_index is not None):
                raise Reject('invalid futures account or API key fingerprint')
        elif self.deployment=='evedex-arbitrum-one':
            if (not isinstance(self.account, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', self.account)
                    or not re.fullmatch(r'0x[0-9a-fA-F]{40}', self.signer) or self.api_key_index is not None):
                raise Reject('EVEDEX user ID and OCT delegate required')
        elif self.deployment=='extended-mainnet-starknet':
            # API account id, not accountIndex or the signing vault id.
            if (not isinstance(self.account,str) or not re.fullmatch(r'0|[1-9][0-9]*',self.account)
                    or not re.fullmatch(r'0x[1-9a-f][0-9a-f]{0,63}',self.signer)
                    or self.api_key_index is not None):
                raise Reject('canonical Extended API account id and Stark public key required')
        elif not isinstance(self.account,str) or not re.fullmatch(r'0|[1-9][0-9]*',self.account):
            raise Reject('lighter_account_index_invalid')
        elif type(self.api_key_index) is not int or not 4 <= self.api_key_index <= 254:
            raise Reject('lighter_api_key_index_invalid')

    @property
    def nonce_scope(self):
        # Protocol nonces are agent-wide: dedicated distinct keys are mandatory.
        return (self.deployment,self.account,self.signer,self.api_key_index)


def validate_private_pair(first, second):
    """Exact reviewed units only; identities never imply credential reuse."""
    a,b=first.identity,second.identity
    if a.signer.lower()==b.signer.lower():
        raise Reject('distinct dedicated execution keys required for each venue')
    if a.deployment==b.deployment:
        raise Reject('distinct deployments required')
    # Each exact contract scope is checked against fresh venue metadata separately.
    # Neither equal nor different tickers establish economic equivalence.


@dataclass(frozen=True)
class Order:
    client_id: str
    side: str
    quantity: Decimal
    price: Decimal
    reference_price: Decimal
    kind: str
    reduce_only: bool = False

    def __post_init__(self):
        if type(self.reduce_only) is not bool:
            raise Reject('typed reduce-only flag required')
        if (not isinstance(self.client_id,str) or not re.fullmatch(r'0x[0-9a-f]{32}', self.client_id)
                or self.side not in ('buy','sell') or self.kind not in ('LIMIT','MARKET')):
            raise Reject('typed LIMIT/post-only or protected MARKET/IOC with 128-bit client id required')
        for key in ('quantity','price','reference_price'):
            object.__setattr__(self,key,number(getattr(self,key),True))


@dataclass
class Authority:
    identity: Identity
    symbol: str
    asset_id: int
    max_quantity: Decimal
    max_notional: Decimal
    max_slippage_bps: Decimal
    allow_close: bool = False
    independent: bool = False
    _until: float | None = field(default=0,init=False,repr=False)

    def __post_init__(self):
        pattern=r'io:[A-Z0-9_.-]{1,30}' if self.identity.deployment=='entropy-mainnet-io' else r'[A-Za-z0-9][A-Za-z0-9_.-]{0,39}'
        valid_symbol=isinstance(self.symbol,str) and re.fullmatch(pattern,self.symbol)
        if not valid_symbol or type(self.asset_id) is not int or self.asset_id < 0:
            raise Reject('exact bounded market symbol and metadata asset id required')
        for key in ('max_quantity','max_notional','max_slippage_bps'):
            setattr(self,key,number(getattr(self,key),True))
        if self.max_slippage_bps > 100:
            raise Reject('foundation slippage ceiling is 100 bps')

    def arm(self, confirmation, *, lifetime):
        if confirmation != 'ARM EXACT SCOPED ORDERS' or type(lifetime) is not int or not 1 <= lifetime <= 900:
            raise Reject('explicit local arm and bounded lifetime required')
        self._until=time.monotonic()+lifetime

    def lock(self):
        self._until=0

    def arm_operation(self, confirmation):
        """Explicit unbounded backend capability; not a browser-session lease."""
        if confirmation != 'ARM EXACT SCOPED ORDERS' or not self.independent:
            raise Reject('explicit independent operation authority required')
        self._until=None

    def require_read(self, identity):
        if identity != self.identity:
            raise Reject('account/deployment/agent mismatch')

    def check(self, identity, symbol, asset_id, order):
        self.require_read(identity)
        if self._until is not None and time.monotonic() >= self._until:
            raise Reject('EXECUTION_DISABLED: explicit local runtime arm required')
        if (symbol,asset_id)!=(self.symbol,self.asset_id) or not isinstance(order,Order):
            raise Reject('market or typed intent mismatch')
        if order.reduce_only and (self.allow_close is not True or
                (not self.independent and (order.kind != 'MARKET' or self.identity.deployment not in
                ('hyperliquid-mainnet-native','lighter-core-mainnet','lighter-rh-mainnet')))):
            raise Reject('reduce-only close outside explicit supported scope')
        if not self.independent and (order.quantity > self.max_quantity or order.quantity*order.price > self.max_notional):
            raise Reject('quantity/notional scope exceeded')
        if not self.independent and abs(order.price/order.reference_price-1)*10000 > self.max_slippage_bps:
            raise Reject('explicit reference/protection slippage exceeded')


def check_reservation_budget(budget, quantity, price, requests, *, settled=None):
    """Charge all prior write-ahead requests, or the guard's proven timed settlement."""
    if settled is not None:
        from .stepwise import INDEPENDENT
        used = number(settled)
        if (budget.get('mode') != INDEPENDENT or not re.fullmatch(r'[0-9a-f]{64}', budget['grant_id'])
                or used < 0):
            raise Reject('invalid settled reservation budget')
    else:
        if len(requests) >= budget['max_orders']:
            raise Reject('durable aggregate quantity/notional/order budget exceeded')
        used = exact_sum(number(row['quantity'], True) for row in requests)
    if exact_sum((used, quantity)) > number(budget['total_quantity'], True):
        raise Reject('durable aggregate quantity/notional/order budget exceeded')
    if 'total_notional' in budget:
        with localcontext() as ctx:
            ctx.prec = 2 * DECIMAL_REPRESENTATION_LIMIT
            ctx.traps[Inexact] = True
            spent = [number(row['quantity'], True) * number(row['price'], True) for row in requests]
            if exact_sum([*spent, quantity * price]) > number(budget['total_notional'], True):
                raise Reject('durable aggregate quantity/notional/order budget exceeded')


class OrderLedger:
    """Write-ahead duplicate barrier + nonce audit, one local writer per scope.

    Pending rows are never auto-deleted/retried, including after process death.
    Use one exclusive journal directory per dedicated signer workload; the caller
    must not reuse its signer in other apps. sqlite FULL commits precede sending.
    """
    def __init__(self, root, identity):
        self.identity=identity
        self.nonce_history=None
        root=Path(root); root.mkdir(mode=0o700,parents=True,exist_ok=True)
        if root.is_symlink() or root.stat().st_mode & 0o077:
            raise Reject('private journal directory must be 0700')
        self.lock_fd=os.open(root/'writer.lock',os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
        try: fcntl.flock(self.lock_fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(self.lock_fd);raise Reject('signer journal already owned') from None
        dbpath=root/'orders.sqlite3'
        self.path=dbpath
        if dbpath.is_symlink():
            self.close();raise Reject('symlink journal refused')
        fd=os.open(dbpath,os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600);os.close(fd)
        self.db=sqlite3.connect(dbpath)
        self.db.execute('PRAGMA synchronous=FULL')
        self.db.execute('CREATE TABLE IF NOT EXISTS scope (id INTEGER PRIMARY KEY CHECK(id=1), value TEXT, nonce INTEGER)')
        self.db.execute('CREATE TABLE IF NOT EXISTS orders (id TEXT PRIMARY KEY, request TEXT NOT NULL, nonce INTEGER NOT NULL, status TEXT NOT NULL)')
        scope=json.dumps(identity.nonce_scope)
        row=self.db.execute('SELECT value FROM scope WHERE id=1').fetchone()
        if row and row[0]!=scope:
            self.close();raise Reject('journal account/deployment/signer mismatch')
        self.db.execute('INSERT OR IGNORE INTO scope VALUES (1,?,-1)',(scope,));self.db.commit()
        if self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='budget'").fetchone():
            saved=self.db.execute('SELECT value FROM budget WHERE id=1').fetchone()
            if saved:self.budget=json.loads(saved[0])

    def bind_nonce_history(self, root):
        from .operation_history import NonceHistory
        if self.nonce_history is not None:raise Reject('nonce history already bound')
        history=NonceHistory(root,self.identity)
        try:
            # A pre-existing fixed-plan journal may live inside live-strategies
            # rather than directly under the shared account history root. Adopt
            # its original high-water mark, reserved IDs and wire mappings too.
            with history.db:
                history._import(history._read_evidence(self.path))
        except BaseException:
            history.close()
            raise
        self.nonce_history=history

    def client_index(self, ident):
        if self.nonce_history is None:raise Reject('shared nonce history required')
        return self.nonce_history.client_index(ident)

    def bind_budget(self, budget, *, guard=None):
        """Immutable workload grant. Every reserved outcome consumes budget forever.

        Bind inside the signer process before exposing RPC; rearming cannot reset it.
        Existing unbudgeted signer journals cannot be silently adopted.
        """
        from .stepwise import INDEPENDENT
        independent_grant = isinstance(budget,dict) and budget.get('mode')==INDEPENDENT
        fields={'grant_id','total_quantity','max_orders','mode'} if independent_grant else {'grant_id','total_quantity','total_notional','max_orders'}
        if (not isinstance(budget,dict) or set(budget)!=fields
                or not isinstance(budget['grant_id'],str) or not 1<=len(budget['grant_id'])<=128
                or type(budget['max_orders']) is not int or budget['max_orders']<1
                or (not independent_grant and budget['max_orders']>100)):
            raise Reject('exact bounded aggregate budget required')
        number(budget['total_quantity'],True)
        if not independent_grant:number(budget['total_notional'],True)
        # SessionSpec grants use a canonical SHA-256 digest; old synthetic/helper
        # grants remain compatible, but versioned authority always needs a guard.
        if re.fullmatch(r'[0-9a-f]{64}', budget['grant_id']) and not callable(guard):
            raise Reject('versioned grant requires an installed signer scope guard')
        self.db.execute('CREATE TABLE IF NOT EXISTS budget (id INTEGER PRIMARY KEY CHECK(id=1), value TEXT NOT NULL)')
        value=json.dumps(budget,sort_keys=True)
        old=self.db.execute('SELECT value FROM budget WHERE id=1').fetchone()
        if (old and old[0]!=value) or (not old and self.db.execute('SELECT 1 FROM orders').fetchone()):
            raise Reject('aggregate grant changed or legacy signer journal; no reset/migration')
        self.db.execute('INSERT OR IGNORE INTO budget VALUES (1,?)',(value,));self.db.commit()
        self.budget=budget;self.guard=guard

    def reserve(self, order, nonce, *, monotonic=False, lighter_dispatch=False):
        try:
            self.db.execute('BEGIN IMMEDIATE')
            budget = getattr(self, 'budget', None)
            if budget and re.fullmatch(r'[0-9a-f]{64}', budget['grant_id']) and not callable(getattr(self, 'guard', None)):
                raise Reject('saved versioned grant requires identical guarded rebind')
            if self.db.execute('SELECT 1 FROM orders WHERE id=?',(order.client_id,)).fetchone():
                raise Reject('client id already reserved; reconcile, never blind resubmit')
            if self.db.execute("SELECT 1 FROM orders WHERE status IN ('PENDING','UNKNOWN')").fetchone():
                raise Reject('unresolved signer outcome blocks new IDs; reconcile first')
            settled=self.guard(order) if getattr(self,'guard',None) else None
            if budget:
                requests = [] if settled is not None else [
                    json.loads(raw) for raw, in self.db.execute('SELECT request FROM orders')]
                check_reservation_budget(budget, order.quantity, order.price, requests, settled=settled)
            last=self.db.execute('SELECT nonce FROM scope WHERE id=1').fetchone()[0]
            if not monotonic and nonce<=last:
                raise Reject('nonce reused/regressed; reconcile before signing')
            nonce=max(nonce,last+1) if monotonic else nonce
            if type(nonce) is not int or nonce < 0:
                raise Reject('invalid explicit nonce')
            if self.nonce_history is not None:
                nonce=self.nonce_history.reserve(order.client_id,nonce,monotonic=monotonic,lighter_dispatch=lighter_dispatch)
            request=json.dumps({k:str(v) for k,v in order.__dict__.items()},sort_keys=True)
            self.db.execute('INSERT INTO orders VALUES (?,?,?,?)',(order.client_id,request,nonce,'PENDING'))
            self.db.execute('UPDATE scope SET nonce=? WHERE id=1',(nonce,));self.db.commit()
            return nonce
        except BaseException:
            self.db.rollback();raise

    def status(self, client_id, status):
        self.db.execute('UPDATE orders SET status=? WHERE id=?',(status,client_id));self.db.commit()

    def close(self):
        if getattr(self,'nonce_history',None) is not None:
            self.nonce_history.close();self.nonce_history=None
        if hasattr(self,'db'):self.db.close()
        if getattr(self,'lock_fd',None) is not None:
            os.close(self.lock_fd);self.lock_fd=None
