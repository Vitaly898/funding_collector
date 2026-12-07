"""Single-owner browser boundary for the existing scoped signer and DN worker.

No SDK imports or exchange reads on construction/status. Never resumes authority.
The application lock is held until all lifecycle work has actually finished.
"""
from contextlib import contextmanager, nullcontext
import fcntl
import os
from pathlib import Path
import stat
import threading

from .domain import Reject
from .execution_log import lifecycle, emit_lifecycle

WARNING = 'possible_remaining_exposure: lock does not cancel orders or flatten positions'


def strategy_analytics(state):
    """Fill-weighted prices/exposure, never estimated live P&L or zero fees."""
    from decimal import Decimal
    from .domain import number
    result={}
    for label in ('primary','hedge'):
        rows=state.get('fills',{}).get(label,[])
        quantity=sum((number(r['quantity'],True) for r in rows),Decimal(0))
        notional=sum((number(r['quantity'],True)*number(r['price'],True) for r in rows),Decimal(0))
        fees={}
        for r in rows:
            currency=r['fee_currency']
            fees[currency]=fees.get(currency,Decimal(0))+number(r['fee'])
        sign=1 if state['intent']['side']=='buy' else -1
        if label=='hedge':sign=-sign
        result[label]=dict(quantity=str(quantity),signed_base=str(quantity*sign if quantity else Decimal(0)),
            average_price=str(notional/quantity) if quantity else None,
            fees_by_currency={k:str(v) for k,v in fees.items()} if rows else None,
            realized_pnl=None,unrealized_pnl=None,funding=None,mark=None,
            reason='Нет подтверждённых close fills и свежего mark; funding не включён')
    return result


class LiveService:
    def __init__(self, root, *, session_factory=None, public_reader=None):
        self._root = Path(os.path.abspath(root))
        self._factory = session_factory
        self._reader = public_reader
        self._meta = threading.RLock()
        self._operation = threading.Lock()
        self._closed = False
        self._checked = False
        self._running = False
        self._enabled = False
        self._config = None
        self._error = None
        self._state = None
        self._sessions = []
        self._epoch = 0
        self._execution_epoch = 0
        self._request_authority = threading.local()
        self._thread = None
        self._timer = None
        self._runtime_lease = None
        self._lease_timer = None
        self._guard_paths()
        self._fd = os.open(self._root / 'service.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            s = os.fstat(self._fd)
            if not stat.S_ISREG(s.st_mode) or s.st_mode & 0o077 or s.st_uid != os.getuid():
                raise Reject('unsafe_root')
            fcntl.flock(self._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except Exception:
            os.close(self._fd)
            self._fd = None
            raise Reject('service_busy') from None
        try:
            from .strategy_archive import recover
            recover(self._root)
            self._archive_incomplete=False
            if (self._root/'config.json').exists():
                from .supervised import load_config
                self._config=load_config(self._root/'config.json',self._root)
            self._load_observation()
        except Exception:
            os.close(self._fd);self._fd=None
            raise Reject('invalid_persisted_state') from None

    def _load_observation(self):
        import sqlite3,json
        path=self._root/'worker'/'orders.sqlite3'
        if path.exists():
            db=sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)
            try:
                row=db.execute('SELECT data FROM tasks ORDER BY rowid DESC LIMIT 1').fetchone()
                if row:
                    opened=json.loads(row[0])
                    if self._config and self._config.farming:
                        farm=db.execute('SELECT data FROM farming ORDER BY rowid DESC LIMIT 1').fetchone()
                        if farm:
                            farming=json.loads(farm[0])
                            opened=json.loads(db.execute('SELECT data FROM tasks WHERE id=?',(farming['opening_id'],)).fetchone()[0])
                            self._state=self._project_farming(opened,farming,loaded=True)
                    else:self._state=self._project(opened,loaded=True)
            finally:db.close()

    @staticmethod
    def _project(s,*,loaded=False):
        import time
        from .domain import number
        result={k:s[k] for k in ('status','phase','intent','primary_filled','hedge_filled','residual_base')}
        result['fees_by_currency']={k:str(number(v)) for k,v in s.get('fees_by_currency',{}).items() if k in ('USD','USDC','USDT')}
        result['fills']={label:[dict({k:r[k] for k in ('id','quantity','price','fee','fee_currency')},executed_at=r.get('executed_at')) for r in s['fills'][label]] for label in ('primary','hedge')}
        from .execution_failure import validate_failure
        failure=validate_failure(s.get('failure'))
        if failure is not None:result['failure']=failure
        result['analytics']=strategy_analytics(s)
        result['journal']=[{k:e[k] for k in ('sequence','event','at')} for e in s['journal']]
        if loaded:
            result['observed_at']=s['journal'][-1]['at'] if s['journal'] else None
            result['loaded_at']=time.time()
        else:result['observed_at']=time.time()
        return result

    @staticmethod
    def _project_farming(opened,farm,*,loaded=False):
        from decimal import Decimal
        from .domain import number
        result=LiveService._project(opened,loaded=loaded)
        result.update(intent=dict(farm['intent']),status=farm['status'],phase=farm['phase'],
                      fees_by_currency=dict(farm['fees_by_currency']),
                      journal=list(farm['journal']),farming={k:farm[k] for k in
                        ('cycle','policy','close_fills','hold_deadline','delay_deadline','chosen_delay','turnover_reserved') if k in farm})
        residual=Decimal(0)
        for label in ('primary','hedge'):
            closed=sum((number(f['quantity'],True) for f in farm['close_fills'][label]),Decimal(0))
            quantity=number(opened[label+'_filled'])-closed
            sign=(1 if opened['intent']['side']=='buy' else -1)*(1 if label=='primary' else -1)
            result['analytics'][label].update(quantity=str(quantity),signed_base=str(sign*quantity))
            residual+=sign*quantity
        result['residual_base']=str(residual)
        return result

    @property
    def root(self):
        return self._root

    def _guard_paths(self):
        for p in (self._root, *self._root.parents):
            if p.is_symlink():
                raise Reject('unsafe_root')
        self._root.mkdir(mode=0o700, parents=True, exist_ok=True)
        s = self._root.stat()
        if s.st_mode & 0o077 or s.st_uid != os.getuid():
            raise Reject('unsafe_root')
        for p in self._root.rglob('*'):
            if p.is_symlink():
                raise Reject('unsafe_root')

    def _ensure_open(self):
        if self._closed:
            raise Reject('service_closed')

    @property
    def _authorization(self):
        # A concurrent HTTP request cannot replace captured KDF authority.
        return self._request_authority.callback

    @_authorization.setter
    def _authorization(self, callback):
        self._request_authority.callback = callback

    def revoke_browser(self):
        """Revoke browser custody/request authority, not committed backend work."""
        with self._meta:
            self._epoch += 1
            self._clear_runtime()
            self._checked = False

    def _backend_fence(self, epoch):
        with self._meta:
            if self._closed or epoch != self._execution_epoch:
                raise Reject('authority_revoked')

    def configure(self, config, *, epoch=None):
        import json
        from .supervised import load_config
        with self._meta:
            if epoch is None:epoch=self._epoch
            self._fence_epoch(epoch)
        with self._operation:
            self._ensure_open()
            from .strategy_archive import tombstoned
            if self._archive_incomplete:raise Reject('archive_reconciliation_required')
            if isinstance(config,dict) and isinstance(config.get('intent'),dict) and tombstoned(self._root,config['intent'].get('id')):raise Reject('strategy_mismatch')
            if self._running or (self._root / 'worker' / 'orders.sqlite3').exists():
                raise Reject('configuration_locked')
            if not isinstance(config, dict) or set(config) not in ({'version','legs','intent','lifetime','poll_seconds'}, {'version','legs','intent','lifetime','poll_seconds','farming'}):
                raise Reject('invalid_config')
            from .supervised import FIELDS, INTENT
            if not isinstance(config['legs'],list) or len(config['legs']) != 2:
                raise Reject('invalid_config')
            for leg in config['legs']:
                if not isinstance(leg,dict) or not isinstance(leg.get('identity'),dict):raise Reject('invalid_config')
                fields=FIELDS | ({'fee_rate_cap'} if leg['identity'].get('deployment')=='extended-mainnet-starknet' else set())
                if set(leg)!=fields or set(leg['identity'])!={'deployment','account','signer','api_key_index'}:raise Reject('invalid_config')
            expected_intent=INTENT if config['version']==1 else {'id','quantity','side','stepwise'}
            if not isinstance(config['intent'],dict) or set(config['intent'])!=expected_intent:raise Reject('invalid_config')
            path=self._root/'config.pending'
            try:
                fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
                with os.fdopen(fd,'w') as f:
                    json.dump(config,f,allow_nan=False);f.flush();os.fsync(f.fileno())
                parsed=load_config(path,self._root)
                from .keystore import KeyStore
                for n,spec in enumerate(parsed.specs):
                    vault=self._root/f'vault-{n}'
                    if (vault/'key.json').exists() and KeyStore(vault).identity()!=spec.identity:
                        with self._meta:self._clear_runtime()
                        raise Reject('identity_locked')
                from .entry_cost_policy import SIDECAR
                with self._custody_commit(epoch):
                    os.replace(path,self._root/'config.json')
                    (self._root/SIDECAR).unlink(missing_ok=True)
                    self._config=parsed;self._checked=False
            except Exception:raise Reject('invalid_config') from None
            finally:path.unlink(missing_ok=True)
            return self.status()

    def entry_sources(self):
        """Explicit read-only public observations; never initializes private sessions."""
        with self._meta:
            self._ensure_open()
            if not hasattr(self, '_entry_source_directory'):
                from .entry_sources import EntrySourceDirectory
                self._entry_source_directory = EntrySourceDirectory()
            directory = self._entry_source_directory
        return directory.snapshot()

    def venue_markets(self, deployment):
        self._ensure_open()
        from .live_markets import MarketDirectory
        return MarketDirectory(self._root/'market-directory').venue(deployment)

    def price(self, deployment, symbol):
        self._ensure_open()
        from .live_markets import MarketDirectory
        return MarketDirectory(self._root/'market-directory').price(deployment,symbol)

    def markets(self, primary, hedge):
        self._ensure_open()
        from .live_markets import MarketDirectory
        return MarketDirectory(self._root/'market-directory').catalog(primary,hedge)

    def quote(self, primary, hedge, primary_symbol, hedge_symbol, side, offset_pct, protection_bps):
        self._ensure_open()
        from .live_markets import MarketDirectory
        return MarketDirectory(self._root/'market-directory').quote(primary,hedge,
            primary_symbol=primary_symbol,hedge_symbol=hedge_symbol,
            side=side,offset_pct=offset_pct,protection_bps=protection_bps)

    def _begin(self, *, require_config=True):
        if not self._operation.acquire(blocking=False):raise Reject('operation_busy')
        try:
            self._ensure_open();self._guard_paths()
            from .strategy_archive import blocked
            if self._archive_incomplete or (require_config and blocked(self._root)):raise Reject('archive_reconciliation_required')
            if (require_config and self._config is None) or self._running:raise Reject('operation_refused')
            return self._epoch
        except BaseException:self._operation.release();raise

    def _fence(self,epoch):
        # Authorization takes Sessions.lock; never call it while holding _meta.
        if hasattr(self,'_authorization') and not self._authorization():raise Reject('authority_revoked')
        with self._meta:self._fence_epoch(epoch)

    def _fence_epoch(self,epoch):
        if self._closed or epoch!=self._epoch:raise Reject('authority_revoked')

    @contextmanager
    def _custody_commit(self, epoch):
        # Match revoke's Sessions.lock -> _meta order; never cover the KDF.
        with getattr(self, '_authorization_lock', nullcontext()):
            if hasattr(self, '_authorization') and not self._authorization():
                raise Reject('authority_revoked')
            with self._meta:
                self._fence_epoch(epoch)
                yield

    @staticmethod
    def _credential_secret(deployment,secret):
        if deployment=='extended-mainnet-starknet':
            from .extended_private import ExtendedCredentials
            if not isinstance(secret,dict) or set(secret)!={'api_key','stark_private_key','stark_public_key','vault'}:raise Reject('invalid_credentials')
            import re
            raw_vault=secret['vault']
            if not isinstance(raw_vault,str) or not re.fullmatch(r'0|[1-9][0-9]{0,19}',raw_vault):raise Reject('invalid_credentials')
            vault_id=int(raw_vault)
            if vault_id>=2**64:raise Reject('invalid_credentials')
            return ExtendedCredentials(**dict(secret,vault=vault_id))
        if not isinstance(secret,str) or len(secret)>1024:raise Reject('invalid_credentials')
        return secret

    def prepare(self,leg,deployment,account,api_key_index,secret,passphrase):
        """Encrypt a dedicated execution key BEFORE a strategy exists; never unlock."""
        from .keystore import KeyStore, _binding
        from .web_auth import bounded_secret
        epoch=self._begin(require_config=False)
        try:
            if type(leg) is not int or leg not in (0,1) or (self._root/'worker'/'orders.sqlite3').exists():raise Reject('connections_locked')
            bounded_secret(passphrase,minimum=16)
            secret=self._credential_secret(deployment,secret)
            identity=_binding(deployment,account,api_key_index,secret)
            if self._config and self._config.specs[leg].identity!=identity:raise Reject('identity_locked')
            self._fence(epoch)
            vault=KeyStore(self._root/f'vault-{leg}')
            try:
                vault.create(identity,secret,passphrase,commit_context=lambda:self._custody_commit(epoch))
                from .managed_custody import ManagedCustody
                with self._custody_commit(epoch):ManagedCustody(self._root).enroll(leg,passphrase)
            finally:vault.lock()
            self._checked=False
            return self.status()
        except Exception:raise Reject('prepare_refused') from None
        finally:self._operation.release()

    def setup(self,leg,secret,passphrase):
        from .keystore import KeyStore
        from .web_auth import bounded_secret
        epoch=self._begin()
        try:
            if type(leg) is not int or leg not in (0,1):raise Reject('invalid_leg')
            bounded_secret(passphrase,minimum=16)
            spec=self._config.specs[leg]
            secret=self._credential_secret(spec.identity.deployment,secret)
            self._fence(epoch)
            vault=KeyStore(self._root/f'vault-{leg}')
            try:
                vault.create(spec.identity,secret,passphrase,commit_context=lambda:self._custody_commit(epoch))
                from .managed_custody import ManagedCustody
                with self._custody_commit(epoch):ManagedCustody(self._root).enroll(leg,passphrase)
            finally:vault.lock()
            self._checked=False
            return self.status()
        except Exception:raise Reject('setup_refused') from None
        finally:self._operation.release()

    def _open(self,passphrases,epoch,readonly,*,runtime=None,backend=False):
        from .supervised import validate_public,open_sessions
        from .web_auth import bounded_secret
        if not isinstance(passphrases,list) or len(passphrases)!=2:raise Reject('two_passphrases_required')
        for p in passphrases:bounded_secret(p,minimum=16)
        validate_public(self._config,reader=self._reader)
        fence=self._backend_fence if backend else self._fence
        fence(epoch)
        self._require_runtime(runtime)
        config=self._config
        if readonly and config.auto_cost is not None:
            from dataclasses import replace
            config=replace(config,specs=tuple(replace(s,stepwise=None) for s in config.specs))
        sessions=open_sessions(config,self._root,session_factory=self._factory)
        try:
            if not readonly:
                for session in sessions:session.wake_event=self._wake
            with self._meta:
                if backend:self._backend_fence(epoch)
                else:self._fence_epoch(epoch)
                self._sessions=sessions
            for s,p in zip(sessions,passphrases):
                fence(epoch)
                self._require_runtime(runtime)
                if readonly:s.unlock_readonly(p,lifetime=min(120,self._config.lifetime))
                elif s.authority.independent:s.unlock_operation(p,confirmation='ARM EXACT SCOPED ORDERS')
                else:s.unlock(p,confirmation='ARM EXACT SCOPED ORDERS',lifetime=self._config.lifetime)
                fence(epoch)
                self._require_runtime(runtime)
        except BaseException:
            self._dispose(sessions)
            with self._meta:
                if self._sessions is sessions:self._sessions=[]
            raise
        return sessions

    @staticmethod
    def _dispose(sessions):
        for s in sessions:
            try:s.close()
            except Exception:pass
            finally:
                try:s.vault.lock()
                except Exception:pass

    def _require_runtime(self, runtime):
        if runtime is not None:
            with self._meta:
                if self._runtime_lease is not runtime[1] or not self._runtime_ready(runtime[0]):raise Reject('runtime_locked')

    @lifecycle('preflight_started', 'preflight_succeeded', 'preflight_refused')
    def check(self,passphrases,*,expected_config_digest=None,expected_epoch=None,expected_runtime=None):
        import asyncio
        from .domain import number
        epoch=self._begin()
        sessions=[]
        try:
            if expected_epoch is not None:self._fence(expected_epoch)
            if expected_config_digest is not None and self._config_digest()!=expected_config_digest:raise Reject('strategy_mismatch')
            self._require_runtime(expected_runtime)
            sessions=self._open(passphrases,epoch,True,**({'runtime':expected_runtime} if expected_runtime is not None else {}))
            async def read():
                rows=[];fees=[]
                for s in sessions:
                    await s.registration()
                    positions=await s.positions();orders=await s.open_orders()
                    rows.append(dict(registration_valid=True,positions=[dict(symbol=str(p['symbol']),quantity=str(number(p['quantity']))) for p in positions],open_order_count=len(orders)))
                    if self._config.auto_cost is not None:
                        from .entry_cost_policy import read_fees
                        fees.append(await read_fees(s,self._config.specs[len(fees)]))
                return rows,fees
            rows,fees=asyncio.run(read())
            resolved=self._config
            if self._config.auto_cost is not None:
                from .entry_cost_policy import materialize, require_fee_bound
                if self._config.auto_cost:
                    for spec,fee in zip(self._config.specs,fees):require_fee_bound(spec,fee)
                else:
                    import json
                    resolved=materialize(self._config,json.loads((self._root/'config.json').read_bytes()),fees)
            with self._custody_commit(epoch):
                if resolved is not self._config:
                    from .entry_cost_policy import persist_approval
                    persist_approval(self._root,resolved.auto_cost)
                self._config=resolved;self._checked=True
            return dict(self.status(),accounts=rows)
        except Exception:
            self._checked=False
            raise Reject('check_refused') from None
        finally:
            self._dispose(sessions or self._sessions);self._sessions=[];self._operation.release()

    def delete_strategy(self, strategy_id, confirmed, *, authority_id, epoch):
        """Remove only the current stopped intent; preserve every audit/budget byte."""
        from .strategy_archive import archive, tombstoned, writers_stopped
        self._fence(epoch)
        if confirmed is not True or not isinstance(strategy_id,str) or not strategy_id:raise Reject('strategy_mismatch')
        with self._meta:
            if self._running or (self._thread and self._thread.is_alive()):raise Reject('strategy_running')
        self._begin(require_config=False)
        try:
            self._fence(epoch)
            if tombstoned(self._root,strategy_id):return self.status(authority_id=authority_id)
            if not self._config or self._config.intent['id']!=strategy_id:raise Reject('strategy_mismatch')
            with writers_stopped(self._root):
                with self._custody_commit(epoch):
                    self._clear_runtime()
                    self._archive_incomplete=True
                    archive(self._root,strategy_id,checkpoint=getattr(self,'_archive_checkpoint',lambda stage:None))
                    self._config=None;self._state=None;self._checked=False;self._error=None
                    self._archive_incomplete=False
            return self.status(authority_id=authority_id)
        finally:
            with self._meta:self._clear_runtime()
            self._operation.release()

    def _config_digest(self):
        import hashlib
        return hashlib.sha256((self._root/'config.json').read_bytes()).hexdigest()

    @lifecycle(succeeded='launch_accepted', refused='start_refused')
    def launch(self, strategy_id, positions_flat_confirmed, *, authority_id, epoch):
        """The checkbox authorizes a fresh preflight; it is never evidence of flatness."""
        from .domain import number
        from .signer_session import ACK
        passwords=[]
        try:
            self._fence(epoch)
            with self._meta:
                if self._running:raise Reject('strategy_running')
                if positions_flat_confirmed is not True:raise Reject('positions_not_flat')
                if not isinstance(strategy_id,str) or not self._config or strategy_id!=self._config.intent['id']:raise Reject('strategy_mismatch')
            if not self._runtime_ready(authority_id):
                self._automatic_runtime(authority_id,epoch)
            with self._meta:
                self._fence_epoch(epoch)
                if not self._runtime_ready(authority_id):raise Reject('runtime_locked')
                digest=self._config_digest()
                lease=self._runtime_lease
                passwords=[p.decode() for p in lease['passphrases']]
            checked=self.check(passwords,expected_config_digest=digest,expected_epoch=epoch,expected_runtime=(authority_id,lease))
            # Confirmation accepts responsibility for any existing exposure.
            # Account registration/API integrity above remain mandatory.
            self._fence(epoch)
            self.start(passwords,ACK,expected_config_digest=digest,expected_epoch=epoch,
                       expected_runtime=(authority_id,lease))
            with self._meta:self._clear_runtime(lease)
            return self.status(authority_id=authority_id)
        except Reject:raise
        except Exception:raise Reject('operation_refused') from None
        finally:
            passwords.clear()
            with self._meta:self._clear_runtime()

    @lifecycle(refused='start_refused')
    def start(self,passphrases,confirmation,*,expected_config_digest=None,expected_epoch=None,expected_runtime=None):
        from .signer_session import ACK
        import time
        epoch=self._begin()
        timer=None
        handoff=[]
        try:
            if expected_epoch is not None:
                self._fence(expected_epoch)
                if epoch!=expected_epoch:raise Reject('authority_revoked')
            if expected_config_digest is not None and self._config_digest()!=expected_config_digest:raise Reject('strategy_mismatch')
            if expected_runtime is not None:
                with self._meta:
                    if self._runtime_lease is not expected_runtime[1] or not self._runtime_ready(expected_runtime[0]):raise Reject('runtime_locked')
            if confirmation!=ACK:raise Reject('fresh_confirmation_required')
            if self._config.auto_cost is not None and (not self._checked or not self._config.auto_cost):raise Reject('fees_unavailable')
            if self._state is not None and self._state['status'] in ('UNKNOWN','ATTENTION','COMPLETED_CONFIRMED','DONE'):raise Reject('task_locked')
            self._fence(epoch)
            import multiprocessing
            self._halt=threading.Event();ready=threading.Event()
            self._wake=multiprocessing.get_context('spawn').Event()
            from .stepwise import independent
            if not independent(self._config.intent.get('stepwise')):
                timer=threading.Timer(self._config.lifetime,lambda:self.stop(_timer=timer))
                timer.daemon=True
            with self._meta:
                self._fence_epoch(epoch)
                self._timer=timer
                self._running=True;self._enabled=False;self._error=None
            # Linux PDEATHSIG follows the spawning thread, not just its process.
            # Spawn signers in the durable worker, never the short-lived HTTP handler.
            handoff=[passphrases]
            with self._custody_commit(epoch):
                self._thread=threading.Thread(target=self._run,args=(handoff,self._execution_epoch,ready,timer),daemon=True,name='live-worker')
                self._thread.start()
            with self._meta:
                if timer is not None and self._timer is timer:timer.start()
            if not ready.wait(45):self.stop();raise Reject('start_timeout')
            if self._error:raise Reject('start_refused')
            return self.status()
        except Exception as error:
            handoff.clear()
            if self._running:self.stop()
            self._dispose(self._sessions)
            if expected_runtime is not None and isinstance(error,Reject) and error.args in (
                ('runtime_locked',), ('strategy_mismatch',), ('authority_revoked',)):
                raise Reject(error.args[0]) from None
            raise Reject('start_refused') from None
        finally:self._operation.release()

    def _run(self,handoff,epoch,ready,timer,runtime=None):
        import asyncio,time
        sessions=[]
        from .live_worker import Worker
        from .signer_session import ACK
        async def run():
            for s in sessions:await s.registration()
            if self._config.auto_cost is not None:
                from .entry_cost_policy import read_fees, require_fee_bound
                for s,spec in zip(sessions,self._config.specs):require_fee_bound(spec,await read_fees(s,spec))
            self._backend_fence(epoch)
            with self._meta:
                self._backend_fence(epoch);self._enabled=True
            worker_type=Worker
            worker_options={}
            if self._config.specs[0].stepwise:
                from .stepwise_worker import StepwiseWorker
                from .supervised import public_snapshot
                worker_type=StepwiseWorker
                worker_options['snapshots']=lambda:tuple((self._reader or public_snapshot)(spec) for spec in self._config.specs)
                worker_options['hedge_snapshot']=lambda:(self._reader or public_snapshot)(self._config.specs[1])
            if self._config.farming:
                from .farming import FarmingWorker
                worker_type=FarmingWorker
            with worker_type(self._root/'worker',*sessions,**worker_options) as worker:
                if self._config.farming: worker.add_farming(self._config.intent,self._config.farming)
                else: worker.add(self._config.intent)
                if self._config.specs[0].authority().independent:worker.arm_operation(ACK)
                else:worker.arm(ACK,lifetime=self._config.lifetime)
                emit_lifecycle('worker_started')
                try:
                    while not self._halt.is_set():
                        # Clear before reading authoritative state, never after it.
                        self._wake.clear()
                        self._backend_fence(epoch)
                        if not all(s.alive for s in sessions):raise Reject('signer_expired')
                        if self._config.farming:
                            state=await worker.tick_farming(self._config.intent['id'])
                            projected=self._project_farming(worker.state(state['opening_id']),state)
                        else:
                            state=await worker.tick(self._config.intent['id'])
                            projected=self._project(state)
                        with self._meta:self._state=projected
                        ready.set()
                        if state['status'] in ('UNKNOWN','ATTENTION','COMPLETED_CONFIRMED','DONE'):
                            emit_lifecycle('worker_failed' if state['status'] in ('UNKNOWN','ATTENTION') else 'worker_finished')
                            break
                        await asyncio.to_thread(self._wake.wait,self._config.poll_seconds)
                finally:worker.armed=False
        try:
            sessions=self._open(handoff.pop(),epoch,False,backend=True)
            self._backend_fence(epoch)
            asyncio.run(run())
        except Exception:
            emit_lifecycle('worker_failed')
            with self._meta:self._error='execution_refused'
        finally:
            self._dispose(sessions)
            if timer is not None:timer.cancel()
            with self._meta:
                if self._timer is timer:
                    self._timer=None
                    self._running=False;self._enabled=False;self._checked=False
            ready.set()

    def _strategies(self):
        # Current engine owns one persisted config / exclusive worker root.
        if self._config is None:return []
        state=self._state
        return [dict(id=self._config.intent['id'],intent=dict(self._config.intent),
            status=state['status'] if state else 'CONFIGURED',
            legs=[dict(deployment=s.identity.deployment,symbol=s.symbol) for s in self._config.specs],
            analytics=state['analytics'] if state else strategy_analytics(dict(intent=self._config.intent)),
            observed_at=state.get('observed_at') if state else None)]

    def _clear_runtime(self, expected=None):
        """Called under _meta. Timer identity prevents revoking a newer lease."""
        if expected is not None and self._runtime_lease is not expected:return
        if self._lease_timer:self._lease_timer.cancel();self._lease_timer=None
        if self._runtime_lease:
            for value in self._runtime_lease['passphrases']:value[:]=b'\0'*len(value)
        self._runtime_lease=None

    def _vault_fingerprints(self):
        from .keystore import KeyStore, _aad
        import hashlib
        return tuple(hashlib.sha256(_aad(KeyStore(self._root/f'vault-{n}').identity())).hexdigest() for n in (0,1))

    def _runtime_ready(self, authority_id):
        import time
        lease=self._runtime_lease
        if lease is None:return False
        try:
            if (time.monotonic()>=lease['deadline'] or lease['epoch']!=self._epoch
                    or lease['identities']!=self._vault_fingerprints()):
                self._clear_runtime();return False
        except Exception:
            self._clear_runtime();return False
        return authority_id is not None and authority_id==lease['authority_id']

    def _automatic_runtime(self, authority_id, epoch):
        import re
        from .managed_custody import ManagedCustody
        self._fence(epoch)
        if not isinstance(authority_id,str) or not re.fullmatch('[0-9a-f]{64}',authority_id):raise Reject('runtime_locked')
        passwords=[]
        try:
            custody=ManagedCustody(self._root)
            passwords=[custody.password(n) for n in (0,1)]
            self._fence(epoch)
            # Keep validation, lease scope and lifecycle exactly as the legacy path.
            self.unlock_runtime(passwords,authority_id=authority_id,epoch=epoch)
        finally:passwords.clear()

    def unlock_runtime(self, passphrases, *, authority_id, epoch):
        """Validate custody only: no SDK construction, public read, or execution ARM."""
        import re,time
        from .keystore import KeyStore
        from .web_auth import bounded_secret
        current=self._begin(require_config=False)
        try:
            with self._meta:self._clear_runtime()
            self._fence(epoch)
            if current!=epoch or not isinstance(authority_id,str) or not re.fullmatch('[0-9a-f]{64}',authority_id):raise Reject('runtime_locked')
            if not isinstance(passphrases,list) or len(passphrases)!=2:raise Reject('runtime_locked')
            for password in passphrases:bounded_secret(password,minimum=16)
            identities=self._vault_fingerprints()
            for n,password in enumerate(passphrases):
                vault=KeyStore(self._root/f'vault-{n}')
                try:
                    vault.unlock(vault.identity(),password,lifetime=1)
                    self._fence(epoch)
                finally:vault.lock()
            with self._custody_commit(epoch):
                if identities!=self._vault_fingerprints():raise Reject('runtime_locked')
                from .managed_custody import ManagedCustody
                custody=ManagedCustody(self._root)
                for n,password in enumerate(passphrases):custody.enroll(n,password)
                lease=dict(passphrases=[bytearray(p.encode()) for p in passphrases],
                           identities=identities,authority_id=authority_id,epoch=epoch,
                           deadline=time.monotonic()+300,expires_at=time.time()+300)
                self._runtime_lease=lease
                def expire():
                    with self._meta:self._clear_runtime(lease)
                self._lease_timer=threading.Timer(300,expire)
                self._lease_timer.daemon=True;self._lease_timer.start()
            return self.status(authority_id=authority_id)
        except Exception:
            with self._meta:self._clear_runtime()
            raise Reject('runtime_locked') from None
        finally:self._operation.release()

    def status(self, *, authority_id=None):
        from .keystore import KeyStore
        from dataclasses import asdict
        from .entry_cost_policy import projection
        from .strategy_archive import blocked
        from .managed_custody import ManagedCustody
        with self._meta:
            connections=[asdict(KeyStore(self._root/f'vault-{n}').identity()) if (self._root/f'vault-{n}'/'key.json').exists()
                         else asdict(self._config.specs[n].identity) if self._config else None for n in (0,1)]
            runtime_ready=self._runtime_ready(authority_id)
            return dict(mode='LIVE', runtime_unlock=dict(ready=runtime_ready,expires_at=self._runtime_lease['expires_at'] if runtime_ready else None), strategies=self._strategies(), configured=self._config is not None,
                        deletion_warning='archive_reconciliation_required' if self._archive_incomplete or blocked(self._root) else None,
                        connections=connections,
                        fee_rate_caps=[getattr(s,'fee_rate_cap',None) for s in self._config.specs] if self._config else [None,None],
                        vaults=[dict(configured=(self._root / f'vault-{n}' / 'key.json').is_file(), automatic_ready=ManagedCustody(self._root).ready(n)) for n in range(2)],
                        running=self._running, trading_enabled=self._enabled,
                        entry_cost_policy=projection(self._config),
                        checked=self._checked, state=self._state, warning=WARNING,
                        last_error=self._error, farming=dict(configured=bool(self._config and self._config.farming),policy=self._config.farming if self._config else None, infinite_supported=False, supported_deployments=['hyperliquid-mainnet-native','lighter-core-mainnet','lighter-rh-mainnet']))

    def stop(self,*,_timer=None):
        with self._meta:
            # Timer ownership and revocation are atomic, including queued callbacks.
            if _timer is not None and self._timer is not _timer:return self.status()
            emit_lifecycle('execution_revoked')
            self._epoch += 1
            self._execution_epoch += 1
            self._clear_runtime()
            self._enabled = False
            self._checked = False
            sessions=list(self._sessions)
            timer=self._timer
            halt=getattr(self,'_halt',None)
            if halt:halt.set()
            wake=getattr(self,'_wake',None)
            if wake is not None:wake.set()
            thread=self._thread
            if thread is not None and thread.ident is None:
                self._running=False
                self._timer=None
                self._thread=None
        if timer:timer.cancel()
        self._dispose(sessions)
        if thread and thread.ident is not None and thread is not threading.current_thread():thread.join(timeout=4)
        return self.status()

    def close(self):
        self._closed=True
        self.stop()
        # Retain application ownership until outstanding KDF/RPC work is fenced.
        def release():
            with self._operation:
                if self._thread and self._thread is not threading.current_thread():self._thread.join()
                with self._meta:
                    if self._fd is not None:os.close(self._fd);self._fd=None
        if self._operation.locked() or (self._thread and self._thread.is_alive()):
            threading.Thread(target=release,daemon=True).start()
        else:release()
