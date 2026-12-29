"""Single-owner browser boundary for the existing scoped signer and DN worker.

No SDK imports or exchange reads on construction/status. Never resumes authority.
The application lock is held until all lifecycle work has actually finished.
"""
from contextlib import closing, contextmanager, nullcontext
import fcntl
import json
import os
from pathlib import Path
import stat
import threading
import time

from .domain import Reject, number
from .execution_log import lifecycle, emit_lifecycle
from .stepwise import points_mode, reconciled_exit

WARNING = 'possible_remaining_exposure: lock does not cancel orders or flatten positions'
STOPPED_STATES = {'UNKNOWN', 'ATTENTION', 'COMPLETED_CONFIRMED', 'DONE', 'ENTRY_PAUSED', 'ENTRY_FINISHED'}
OMITTED = object()
EXIT_TERMS = ('exit_target_bps', 'exit_deadline', 'staged_exit', 'exit_ioc_retry', 'entry_basis', 'market_close_slot')


def strategy_analytics(state):
    """Fill-weighted prices/exposure, never estimated live P&L or zero fees."""
    from decimal import Decimal
    from .domain import number
    result={}
    for label in ('primary','hedge'):
        rows=state.get('fills',{}).get(label,[])
        quantity=sum((number(r['quantity'],True) for r in rows),Decimal(0))
        notional=sum((number(r['quantity'],True)*number(r['price'],True) for r in rows),Decimal(0))
        from .fill_fees import totals
        fees=totals(rows) if rows else None
        sign=1 if state['intent']['side']=='buy' else -1
        if label=='hedge':sign=-sign
        result[label]=dict(quantity=str(quantity),signed_base=str(quantity*sign if quantity else Decimal(0)),
            average_price=str(notional/quantity) if quantity else None,
            fees_by_currency=fees,
            realized_pnl=None,unrealized_pnl=None,funding=None,mark=None,
            reason='Нет подтверждённых close fills и свежего mark; funding не включён')
    return result


class LiveService:
    def __init__(self, root, *, session_factory=None, public_reader=None, connection_root=None,
                 book_connector=None, funding_reader=None, settlement_reader=None):
        self._root = Path(os.path.abspath(root))
        self._connection_root = Path(connection_root) if connection_root is not None else self._root
        self._factory = session_factory
        self._reader = public_reader
        self._book_connector = book_connector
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
        self._funding_read_lock = threading.Lock()
        self._funding_cache = None
        self._funding_monitor = None
        self._funding_reader = funding_reader
        self._settlement_reader = settlement_reader
        # Never combine an injected trading/market transport with real funding reads.
        self._external_funding = all(x is None for x in
                                     (session_factory, public_reader, book_connector, funding_reader, settlement_reader))
        from .spread_history import CandleHistory
        self._candle_history = CandleHistory(self._root)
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
            from .connection_catalog import recover_mutation
            from .strategy_archive import recover
            recover_mutation(self._root)
            recover(self._root)
            self._archive_incomplete=False
            if (self._root/'config.json').exists():
                from .supervised import load_config
                self._config=load_config(self._root/'config.json',self._root)
            self._load_observation()
            if self._state is not None:
                self._start_funding_monitor()
        except Exception:
            os.close(self._fd);self._fd=None
            raise Reject('invalid_persisted_state') from None

    def _load_observation(self):
        import sqlite3,json
        command = None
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
                    command = opened.get('exit_command')
                    if command is not None:
                        self._state['exit'] = self._pending_exit(command)
                        if opened.get('exit_adapter_unsupported'):
                            self._error = 'exit_adapter_unsupported'
            finally:db.close()
        exit_path = self._root/'exit-worker'/'orders.sqlite3'
        if self._state and exit_path.is_file():
            with closing(sqlite3.connect(exit_path.as_uri()+'?mode=ro',uri=True)) as db:
                # The worker may have died between opening SQLite and creating tasks.
                if command and not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='tasks'").fetchone():
                    return
                row=db.execute('SELECT data FROM tasks WHERE id=?',(self._state['intent']['id'],)).fetchone()
                if row:
                    exit_state = json.loads(row[0])
                    if exit_state['scope'] != [dict(leg, allow_close=True) for leg in opened['scope']]:
                        raise Reject('exit scope mismatch')
                    unbound = 'min_spread_bps' not in exit_state
                    if unbound and (exit_state['status'] != 'NEW' or exit_state['phase'] != 'BASELINE'
                                    or exit_state['children'] or exit_state.get('orders') or any(exit_state['fills'].values())
                                    or any(number(exit_state[k]) for k in ('primary_filled', 'hedge_filled', 'residual_base'))
                                    or any(k in exit_state for k in EXIT_TERMS)):
                        raise Reject('invalid unbound exit task')
                    if command:
                        if exit_state['intent'] != command['intent'] or exit_state['scope'] != command['scope']:
                            raise Reject('exit scope mismatch')
                        if unbound:
                            return  # super().add committed, ExitWorker.add had not yet bound the terms
                        if any(exit_state.get(k) != command.get(k) for k in ('min_spread_bps', *EXIT_TERMS)):
                            raise Reject('exit command mismatch')
                    projected = self._project(exit_state, loaded=True)
                    if unbound:
                        projected['legacy_exit_unbound'] = True
                    self._state['exit'] = projected

    @staticmethod
    def _pending_exit(command):
        state = dict(intent=command['intent'], status='NEW', phase='INITIALIZING',
                     primary_filled='0', hedge_filled='0', residual_base='0',
                     fills={'primary': [], 'hedge': []}, journal=[],
                     min_spread_bps=command['min_spread_bps'])
        state.update({k: command[k] for k in EXIT_TERMS if k in command})
        return LiveService._project(state, loaded=True)

    def _persist_exit_command(self, config, *, unsupported=None):
        """Bind terms to the completed opening before starting either exit signer."""
        import json
        import sqlite3
        from .stepwise import MODE

        grant = config.specs[0].stepwise
        command = dict(intent=config.intent, scope=grant['scope'], min_spread_bps=grant['exit_spread'])
        command.update({k: grant[k] for k in EXIT_TERMS if k in grant})
        path = self._root/'worker'/'orders.sqlite3'
        ident = config.intent['id']
        with closing(sqlite3.connect(path.as_uri()+'?mode=rw', uri=True)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT data FROM tasks WHERE id=?', (ident,)).fetchone()
            opened = json.loads(row[0]) if row else {}
            if (opened.get('mode') != MODE or opened.get('version') != 2 or opened.get('status') != 'COMPLETED_CONFIRMED'
                    or opened['scope'] != self._config.specs[0].stepwise['scope'] or opened['intent'] != self._config.intent
                    or opened.get('accepted_quantity') != self._state.get('accepted_quantity')):
                raise Reject('strategy_mismatch')
            if 'exit_command' in opened and opened['exit_command'] != command:
                raise Reject('exit command mismatch')
            if opened.get('exit_command') != command or (
                    unsupported is not None and bool(opened.get('exit_adapter_unsupported')) != unsupported):
                opened['exit_command'] = command
                if unsupported:
                    opened['exit_adapter_unsupported'] = True
                elif unsupported is False:
                    opened.pop('exit_adapter_unsupported', None)
                db.execute('UPDATE tasks SET data=? WHERE id=?', (json.dumps(opened, allow_nan=False), ident))
        if 'min_spread_bps' not in self._state.get('exit', {}):
            self._state = dict(self._state, exit=self._pending_exit(command))

    @staticmethod
    def _project(s,*,loaded=False):
        import time
        from .domain import number
        result={k:s[k] for k in ('status','phase','intent','primary_filled','hedge_filled','residual_base')}
        result['fees_by_currency']={k:str(number(v)) for k,v in s.get('fees_by_currency',{}).items() if k in ('USD','USDC','USDT')}
        result['fills']={label:[dict({k:r[k] for k in ('id','quantity','price')}, fee=r.get('fee'),
                                     fee_currency=r.get('fee_currency'), executed_at=r.get('executed_at'))
                                for r in s['fills'][label]] for label in ('primary','hedge')}
        from .execution_failure import validate_failure
        failure=validate_failure(s.get('failure'))
        if failure is not None:result['failure']=failure
        result['analytics']=strategy_analytics(s)
        for field in ('entry_attempt', 'entry_deadline', 'accepted_quantity'):
            if field in s:
                result[field] = s[field]
        if 'entry_started_at' in s:
            from .stepwise import staged_entry_minimum
            at=s['journal'][-1]['at'] if loaded or s['status'] in STOPPED_STATES else time.time()
            result['active_entry_min_bps']=str(staged_entry_minimum(s['entry_started_at'],at))
        if 'last_hedge_measurement' in s:result['last_hedge_measurement']=s['last_hedge_measurement']
        if s.get('children') and 'execution_timing' in s['children'][-1]:
            result['execution_timing'] = dict(s['children'][-1]['execution_timing'])
        if 'min_spread_bps' in s:
            from .spread_exit import spread_bps
            result['min_spread_bps']=s['min_spread_bps']
            result['exit_mode'] = ('points' if points_mode(s['intent'].get('stepwise')) else
                                   'target_spread' if 'exit_target_bps' in s else
                                   'round_trip' if 'entry_basis' in s else 'min_spread')
            if 'market_close_slot' in s:
                result.update(exit_mode='evedex_market', market_close_slot=s['market_close_slot'])
            if 'exit_target_bps' in s:
                from .domain import exact_sum
                result.update(exit_target_bps=s['exit_target_bps'], exit_deadline=s['exit_deadline'])
                for leg in ('primary', 'hedge'):
                    filled = number(s[leg+'_filled'])
                    result['remaining_'+leg] = str(exact_sum((s['intent']['quantity'], filled.copy_negate())))
            if s.get('staged_exit'):
                import time
                from .spread_exit import exit_minimum
                result['staged_exit']=True
                if 'exit_started_at' in s:
                    at=s['journal'][-1]['at'] if s['status'] in ('COMPLETED_CONFIRMED','ATTENTION','UNKNOWN') else time.time()
                    result['active_min_spread_bps']=str(exit_minimum(s,at))
            if s.get('exit_ioc_retry'):
                result['exit_ioc_retry']=True
            if 'entry_basis' in s:result['entry_basis']=s['entry_basis']
            if s['status']=='COMPLETED_CONFIRMED':
                buy,sell=('primary','hedge') if s['intent']['side']=='buy' else ('hedge','primary')
                prices=result['analytics']
                purchase = number(prices[buy]['average_price'], True)
                sale = number(prices[sell]['average_price'], True)
                # The target is chart S: the short is bought back and the long sold.
                spread = spread_bps(purchase, sale) if 'exit_target_bps' in s else spread_bps(sale, purchase)
                result['executed_spread_bps'] = str(spread)
                if 'entry_basis' in s:
                    from .spread_exit import exit_edge
                    result['executed_round_trip_bps']=str(exit_edge(sale, purchase, s['entry_basis']))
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
            optional_sizing = {'sizing_usd'} if isinstance(config, dict) and config.get('version') == 2 else set()
            if not isinstance(config, dict) or set(config) - optional_sizing not in ({'version','legs','intent','lifetime','poll_seconds'}, {'version','legs','intent','lifetime','poll_seconds','farming'}):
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
                from .connection_catalog import locate
                for n,spec in enumerate(parsed.specs):
                    if locate(self._connection_root,spec.identity):
                        continue
                    vault=self._root/f'vault-{n}'
                    if (vault/'key.json').exists() and KeyStore(vault).identity()!=spec.identity:
                        with self._meta:self._clear_runtime()
                        raise Reject('identity_locked')
                from .entry_cost_policy import SIDECAR
                with self._custody_commit(epoch):
                    os.replace(path,self._root/'config.json')
                    (self._root/SIDECAR).unlink(missing_ok=True)
                    self._config=parsed;self._checked=False;self._error=None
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

    def trade_history(self, strategy_id=None):
        """Only fully confirmed round trips; list locally, fetch funding on detail."""
        from sqlite3 import DatabaseError
        from .strategy_archive import manifests
        from .trade_history import add_settlement, archived_trade, hidden_trades, trade_summary

        with self._meta:
            self._ensure_open()
            config,state=self._config,self._state
            hidden=hidden_trades(self._root)
            if strategy_id in hidden:
                raise Reject('closed strategy not found')
            archives=[(path,manifest['strategy_id']) for path,manifest in manifests(self._root)
                      if (path/'complete.json').is_file()
                      and manifest['strategy_id'] not in hidden
                      and (strategy_id is None or manifest['strategy_id']==strategy_id)]

        def detail(record, scoped_config, saved_state):
            if scoped_config:
                record['parameters'] = dict(policy=scoped_config.intent.get('stepwise'), sizing_usd=scoped_config.sizing_usd)
            if not record.get('no_fills'):
                add_settlement(record,self._settled_amount(scoped_config,saved_state) if scoped_config else None)
            return record

        rows=[]
        skipped=0
        if config and state and config.intent['id'] not in hidden and (strategy_id is None or config.intent['id']==strategy_id):
            legs=[dict(identity={'deployment':s.identity.deployment},symbol=s.symbol) for s in config.specs]
            row=trade_summary(legs,state,detail=strategy_id is not None)
            if row:
                if strategy_id is not None:
                    return detail(row,config,state)
                rows.append(row)
        for path,ident in archives:
            try:
                archived=archived_trade(path,ident)
                row=trade_summary(*archived,detail=strategy_id is not None) if archived else None
            except (OSError,DatabaseError,ValueError,TypeError,KeyError):
                skipped+=1
                continue
            if not row:
                continue
            if strategy_id is not None:
                from .supervised import load_config
                try:
                    scoped_config=load_config(path/'config.json',path)
                except (OSError,ValueError,TypeError,KeyError):
                    scoped_config=None
                return detail(row,scoped_config,archived[1])
            rows.append(row)
        if strategy_id is not None:
            raise Reject('closed strategy not found')
        return dict(strategies=sorted(rows,key=lambda row:row['closed_at'] or 0,reverse=True),skipped=skipped)

    def delete_trade_history(self, strategy_id, confirmed):
        import re
        from .trade_history import hidden_trades, hide_trade
        if confirmed is not True or not isinstance(strategy_id,str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}',strategy_id):
            raise Reject('explicit history deletion confirmation required')
        with self._meta:
            self._ensure_open()
            if strategy_id not in hidden_trades(self._root):
                if not any(row['id']==strategy_id for row in self.trade_history()['strategies']):
                    raise Reject('closed strategy not found')
                hide_trade(self._root,strategy_id)
        return dict(id=strategy_id,deleted=True)

    def _history_accounts(self, deployment):
        from .connection_catalog import locations
        from .keystore import KeyStore
        from .live import DEPLOYMENTS
        if deployment is not None and deployment not in DEPLOYMENTS:
            raise ValueError('invalid history deployment')
        with self._meta:
            self._ensure_open()
            identities={}
            for root,slot in locations(self._root):
                identity=KeyStore(root/f'vault-{slot}').identity()
                if deployment is None or deployment==identity.deployment:
                    identities[identity.deployment,identity.account]=identity
        return list(identities.values())

    def history_stats(self, start, end, deployment=None):
        import time
        from .account_history import period_stats
        if not 0 < start < min(end,time.time()) or end > start+31*86400+3600:
            raise ValueError('invalid history period')
        return period_stats(self._root,self._history_accounts(deployment),start,min(end,time.time()))

    def capture_history_balances(self, deployment=None):
        from .account_history import record_balances
        return record_balances(self._root,self._history_accounts(deployment))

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

    def spread_history(self, *, primary_account=None, hedge_account=None, **scope):
        self._ensure_open()
        with_targets = primary_account is not None and hedge_account is not None
        try:
            history = self._candle_history.spread(**scope)
        except Reject as error:
            if not with_targets or error.args != ('public candles unavailable',):
                raise
            history = dict(points=[], source='unavailable')
        if with_targets:
            from .spread_targets import fee_estimate, recommend_targets
            from .spread_analysis import analyze_spread
            legs = [(scope[leg], account, scope[leg+'_symbol'])
                    for leg, account in [('primary', primary_account), ('hedge', hedge_account)]]
            days = int(scope['period_days'])
            proposal = recommend_targets(history['points'], days, fee_estimate(self._root, legs), time.time())
            history['recommendation'] = proposal
            if proposal['status'] == 'ready':
                history.update(analyze_spread(history['points'], days, proposal['entry_pct'], proposal['exit_pct'],
                                              end=int((time.time()-30)//900)*900))
        return history

    def pair_funding_rate(self, primary, hedge, primary_symbol, hedge_symbol, side='buy', *,
                          primary_asset_id=None, hedge_asset_id=None):
        self._ensure_open()
        from .funding_monitor import PublicFundingRates
        reader = self._funding_reader
        if reader is None and self._external_funding:
            reader = PublicFundingRates().pair
        if reader is not None:
            return reader(primary=primary, hedge=hedge, primary_symbol=primary_symbol,
                          hedge_symbol=hedge_symbol, side=side,
                          primary_asset_id=primary_asset_id, hedge_asset_id=hedge_asset_id)
        return dict(legs=[], side=side, at=None, bps_hr=None, usd_per_base_hr=None, reference_price=None)

    def quote(self, primary, hedge, primary_symbol, hedge_symbol, side, offset_pct, protection_bps,
              preview_quantity=None, preview_notional=None, order_notional=None):
        self._ensure_open()
        from .live_markets import MarketDirectory
        quote = MarketDirectory(self._root/'market-directory').quote(primary,hedge,
            primary_symbol=primary_symbol,hedge_symbol=hedge_symbol,
            side=side,offset_pct=offset_pct,protection_bps=protection_bps,preview_quantity=preview_quantity,
            preview_notional=preview_notional,order_notional=order_notional)
        quote.update(funding_net_bps_hr=None, funding_observed_at=None)
        try:
            p, h = quote['legs']
            rate = self.pair_funding_rate(primary, hedge, primary_symbol, hedge_symbol, side,
                                          primary_asset_id=p['asset_id'], hedge_asset_id=h['asset_id'])
            if rate['usd_per_base_hr'] is not None and rate.get('at') is not None:
                reference = max(number(leg['reference'], True) for leg in (p, h))
                quote['funding_net_bps_hr'] = str(number(rate['usd_per_base_hr'])*10000/reference)
                quote['funding_observed_at'] = rate['at']
        except Exception:
            pass  # An optional scenario is not an entry condition.
        return quote

    def _begin(self, *, require_config=True):
        if not self._operation.acquire(blocking=False):raise Reject('operation_busy')
        try:
            self._ensure_open();self._guard_paths()
            from .strategy_archive import blocked
            if self._archive_incomplete or (require_config and blocked(self._root)):raise Reject('archive_reconciliation_required')
            if (require_config and self._config is None) or self._running or (self._thread and self._thread.is_alive()):
                raise Reject('operation_refused')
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
        from .usdt_perps import ORIGINS
        if deployment in ORIGINS:
            if not isinstance(secret, dict) or set(secret) != {'api_key', 'api_secret'}:
                raise Reject('invalid_credentials')
            return json.dumps(secret, separators=(',', ':'))
        if deployment=='evedex-arbitrum-one':
            if not isinstance(secret,dict) or set(secret)!={'api_key','owner','oct_private_key'}:
                raise Reject('invalid_credentials')
            return json.dumps(secret, separators=(',', ':'))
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

    def unlock_connection(self, identity, passphrase, *, epoch, authority_id):
        from .connection_catalog import locate
        from .keystore import KeyStore
        from .live import Identity
        from .managed_custody import ManagedCustody
        if not ManagedCustody.memory_only():
            raise Reject('operation_refused')
        self._fence(epoch)
        self._connection_password(passphrase)
        identity = Identity(**identity)
        with self._operation:
            self._fence(epoch)
            found = locate(self._root, identity)
            if not found:
                raise Reject('connection_not_found')
            root, slot = found
            vault = KeyStore(root / f'vault-{slot}')
            try:
                vault.unlock(identity, passphrase, lifetime=1)
            finally:
                vault.lock()
            with self._custody_commit(epoch):
                ManagedCustody(root).enroll(slot, passphrase)
        return self.status(authority_id=authority_id)

    def connection_positions(self, identity, *, epoch, authority_id):
        from .live import Identity
        self._fence(epoch)
        with self._operation:
            result = self._evedex_account_read(Identity(**identity), epoch=epoch)
        self._fence(epoch)
        return dict(positions=result)

    def _evedex_account_read(self, identity, *, epoch=None):
        import asyncio
        from tempfile import TemporaryDirectory
        from .connection_catalog import locate
        from .evedex import LIVE, REVIEWED
        from .keystore import KeyStore
        from .live_evedex import portfolio_factory
        from .managed_custody import ManagedCustody
        from .signer_session import SessionSpec, SignerSession

        if identity.deployment != LIVE:
            raise Reject('unsupported connection')
        found = locate(self._root, identity)
        if not found:
            raise Reject('connection_not_found')
        directory, slot = found
        vault = KeyStore(directory / f'vault-{slot}')
        with TemporaryDirectory() as folder:
            market_id, _, base = REVIEWED['ETHUSD']
            spec = SessionSpec(identity,base,int.from_bytes(market_id.encode(),'big'),'1','1','1',
                               folder+'/journal',folder+'/public')
            with SignerSession(vault,spec,factory=portfolio_factory if epoch is None else None) as session:
                if epoch is not None:
                    self._fence(epoch)
                session.unlock_readonly(ManagedCustody(directory).password(slot))
                if epoch is None:
                    return asyncio.run(session.portfolio())
                asyncio.run(session.registration())
                self._fence(epoch)
                return asyncio.run(session.positions())

    def prepare(self,leg,deployment,account,api_key_index,secret,passphrase):
        """Encrypt a dedicated execution key BEFORE a strategy exists; never unlock."""
        from .keystore import KeyStore, _binding
        from .web_auth import bounded_secret
        if leg is None:
            from .connection_catalog import save
            with self._meta:
                self._ensure_open()
                epoch=self._epoch
            with self._operation:
                self._fence(epoch)
                self._connection_password(passphrase)
                secret=self._credential_secret(deployment,secret)
                identity=_binding(deployment,account,api_key_index,secret)
                save(self._root,identity,secret,passphrase,lambda:self._custody_commit(epoch))
                return self.status()
        epoch=self._begin(require_config=False)
        try:
            if type(leg) is not int or leg not in (0,1) or (self._root/'worker'/'orders.sqlite3').exists():raise Reject('connections_locked')
            bounded_secret(passphrase,minimum=16)
            secret=self._credential_secret(deployment,secret)
            identity=_binding(deployment,account,api_key_index,secret)
            from .connection_catalog import locate
            if locate(self._root,identity):raise Reject('connection_exists')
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
            from .connection_catalog import locate
            if locate(self._root,spec.identity):raise Reject('connection_exists')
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

    def delete_connection(self, identity, confirmed, *, authority_id, epoch):
        if confirmed is not True:
            raise ValueError('connection deletion requires confirmation')
        return self._change_connection(identity, epoch, authority_id)

    def update_connection(self, identity, deployment, account, api_key_index, secret, passphrase, *, authority_id, epoch):
        from .keystore import _binding
        self._fence(epoch)
        self._connection_password(passphrase)
        secret=self._credential_secret(deployment,secret)
        replacement=(_binding(deployment,account,api_key_index,secret),secret,passphrase)
        return self._change_connection(identity, epoch, authority_id, replacement=replacement)

    @staticmethod
    def _connection_password(value):
        from .web_auth import bounded_secret
        try:
            bounded_secret(value,minimum=16)
            if len(value)<16:raise ValueError()
        except ValueError:
            raise Reject('connection_password_invalid') from None

    def _connection_in_use(self, identity):
        return self._config is not None and any(spec.identity==identity for spec in self._config.specs)

    def _change_connection(self, identity, epoch, authority_id, *, replacement=None):
        from .connection_catalog import change, recover_mutation
        from .live import Identity
        self._fence(epoch)
        if not isinstance(identity,dict) or set(identity)!={'deployment','account','signer','api_key_index'}:
            raise ValueError('invalid connection identity')
        prior=Identity(**identity)
        with self._meta:
            if self._running or (self._thread and self._thread.is_alive()):
                raise Reject('strategy_running')
        self._begin(require_config=False)
        try:
            with self._custody_commit(epoch):
                if self._connection_in_use(prior):
                    raise Reject('connection_in_use')
                recover_mutation(self._root)
                self._clear_runtime()
            change(self._root,prior,lambda:self._custody_commit(epoch),replacement=replacement)
            return self.status(authority_id=authority_id)
        finally:
            self._operation.release()

    def _open(self,passphrases,epoch,readonly,*,runtime=None,backend=False,exit_config=None):
        from .supervised import validate_public,open_sessions
        from .web_auth import bounded_secret
        if not isinstance(passphrases,list) or len(passphrases)!=2:raise Reject('two_passphrases_required')
        for p in passphrases:bounded_secret(p,minimum=16)
        if exit_config is None:validate_public(self._config,reader=self._reader)
        fence=self._backend_fence if backend else self._fence
        fence(epoch)
        self._require_runtime(runtime)
        config=exit_config or self._config
        if readonly and config.auto_cost is not None:
            from dataclasses import replace
            config=replace(config,specs=tuple(replace(s,stepwise=None) for s in config.specs))
        sessions=open_sessions(config,self._root,session_factory=self._factory,vault_paths=[
            self._vault_path(n) for n in (0,1)])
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
                    if self._config.intent.get('stepwise',{}).get('leverage'):
                        try:rows[-1]['leverage']=await s.leverage_state()
                        except Exception:raise Reject('leverage_unavailable') from None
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
        except Exception as error:
            self._checked=False
            if isinstance(error,Reject) and error.args==('leverage_unavailable',):raise
            from .execution_failure import exception_failure
            if exception_failure(error)==dict(stage='registration',code='entropy_agent_name_mismatch'):
                raise Reject('entropy_agent_name_mismatch') from None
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
                    if self._funding_monitor:
                        self._funding_monitor.close()
                        self._funding_monitor = None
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
        if positions_flat_confirmed is not True:
            with self._meta:
                if self._runtime_ready(authority_id):self._clear_runtime()
            raise Reject('positions_not_flat')
        return self._checked_operation(strategy_id,authority_id,epoch,start=True)

    def inspect_leverage(self, strategy_id, *, authority_id, epoch):
        return self._checked_operation(strategy_id,authority_id,epoch,start=False)

    def entry_decision(self, strategy_id, decision, attempt, *, authority_id, epoch):
        import sqlite3
        from .strategy_archive import writers_stopped

        if decision not in ('continue', 'accept', 'finish') or type(attempt) is not int or attempt < 1:
            raise ValueError('invalid entry decision')
        self._fence(epoch)
        with self._meta:
            if not self._config or strategy_id != self._config.intent['id']:
                raise Reject('strategy_mismatch')
            state = self._state or {}
            if state.get('status') != 'ENTRY_PAUSED' or state.get('entry_attempt') != attempt:
                raise Reject('entry_decision_stale')
            previous = self._thread
        # A pause can become visible just before the old worker releases its
        # writer lock and disposes its signers. Never reuse that thread or grant.
        if previous and previous.is_alive():
            previous.join(timeout=4)
            if previous.is_alive():
                raise Reject('strategy_running')
        if decision == 'continue':
            return self._checked_operation(strategy_id, authority_id, epoch, start=True, entry_attempt=attempt)

        self._begin()
        try:
            path = self._root/'worker'/'orders.sqlite3'
            with writers_stopped(self._root), closing(sqlite3.connect(path.as_uri()+'?mode=rw', uri=True)) as db:
                with self._custody_commit(epoch):
                    self._commit_entry_decision(db, strategy_id, decision, attempt)
            return self.status(authority_id=authority_id)
        finally:
            self._operation.release()

    def _commit_entry_decision(self, db, strategy_id, decision, attempt):
        """Caller owns the worker writer lock and the custody/backend fence."""
        import json
        import time
        from .stepwise import MODE, apply_entry_decision

        with db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT data FROM tasks WHERE id=?', (strategy_id,)).fetchone()
            if row is None or self._config.intent['id'] != strategy_id:
                raise Reject('strategy_mismatch')
            state = json.loads(row[0])
            if (state['mode'] != MODE or state['version'] != 2 or state['intent'] != self._config.intent
                    or state['scope'] != self._config.specs[0].stepwise['scope']):
                raise Reject('strategy_mismatch')
            now = time.time()
            apply_entry_decision(state, decision, attempt, now=now)
            journal = state['journal']
            sequence = journal[-1]['sequence'] + 1 if journal else 1
            journal.append(dict(sequence=sequence, event='entry_decision_'+decision, at=now))
            state['journal'] = journal[-256:]
            projected = self._project(state)
            db.execute('UPDATE tasks SET data=? WHERE id=?', (
                json.dumps(state, sort_keys=True, separators=(',', ':')), strategy_id))
        self._state = projected
        self._error = None

    def launch_exit(self, strategy_id, min_spread_bps=OMITTED, confirmed=False, *, authority_id, epoch,
                    round_trip=OMITTED, staged_exit=OMITTED, target_spread_bps=OMITTED, exit_mode=OMITTED,
                    _command_started_at=None):
        started = time.time() if _command_started_at is None else _command_started_at
        target = target_spread_bps is not OMITTED
        spread = target_spread_bps if target else min_spread_bps
        no_spread = exit_mode in ('points', 'evedex_market') and all(v is OMITTED for v in (spread, round_trip, staged_exit))
        if (confirmed is not True or (not no_spread and (exit_mode is not OMITTED or not isinstance(spread, str)))
                or target and any(v is not OMITTED for v in (min_spread_bps, round_trip, staged_exit))
                or any(v is not OMITTED and type(v) is not bool for v in (round_trip, staged_exit))):
            with self._meta:
                if self._runtime_ready(authority_id):self._clear_runtime()
            raise Reject('explicit exit confirmation required')
        return self._checked_operation(strategy_id,authority_id,epoch,start=True,exit_spread=None if no_spread else spread,
                                       native_market=exit_mode == 'evedex_market',
                                       target_deadline=started + 3600 if target else None,
                                       round_trip=round_trip is True,staged_exit=staged_exit is True)

    def _checked_operation(self,strategy_id,authority_id,epoch,*,start,exit_spread=OMITTED,round_trip=False,staged_exit=False,entry_attempt=None,target_deadline=None,native_market=False):
        from .signer_session import ACK
        passwords=[]
        try:
            self._fence(epoch)
            with self._meta:
                if self._running:raise Reject('strategy_running')
                if not isinstance(strategy_id,str) or not self._config or strategy_id!=self._config.intent['id']:raise Reject('strategy_mismatch')
                if exit_spread is not OMITTED and native_market != any(s.identity.deployment=='evedex-arbitrum-one' for s in self._config.specs):
                    raise Reject('exit_adapter_unsupported')
                if start and exit_spread is OMITTED and entry_attempt is None and (self._state or {}).get('status') in ('ENTRY_PAUSED','ENTRY_FINISHED'):
                    raise Reject('task_locked')
            if not self._runtime_ready(authority_id):
                self._automatic_runtime(authority_id,epoch)
            with self._meta:
                self._fence_epoch(epoch)
                if not self._runtime_ready(authority_id):raise Reject('runtime_locked')
                digest=self._config_digest()
                lease=self._runtime_lease
                passwords=[p.decode() for p in lease['passphrases']]
            if exit_spread is OMITTED:
                checked=self.check(passwords,expected_config_digest=digest,expected_epoch=epoch,expected_runtime=(authority_id,lease))
            if not start:
                return dict(legs=[r['leverage'] for r in checked['accounts']])
            # Confirmation accepts responsibility for any existing exposure.
            # Account registration/API integrity above remain mandatory.
            self._fence(epoch)
            options = {} if exit_spread is OMITTED else dict(exit_spread=exit_spread,round_trip=round_trip,staged_exit=staged_exit)
            if target_deadline is not None:
                options['target_deadline'] = target_deadline
            if native_market:
                options['native_market'] = True
            if entry_attempt is not None:
                options['entry_attempt'] = entry_attempt
            self.start(passwords,ACK,expected_config_digest=digest,expected_epoch=epoch,
                       expected_runtime=(authority_id,lease),**options)
            with self._meta:self._clear_runtime(lease)
            return self.status(authority_id=authority_id)
        except Reject:raise
        except Exception:raise Reject('operation_refused') from None
        finally:
            passwords.clear()
            with self._meta:self._clear_runtime()

    @lifecycle(refused='start_refused')
    def start(self,passphrases,confirmation,*,expected_config_digest=None,expected_epoch=None,expected_runtime=None,exit_spread=OMITTED,round_trip=False,staged_exit=False,entry_attempt=None,target_deadline=None,native_market=False):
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
            closing=None
            if exit_spread is not OMITTED:
                from .spread_exit import exit_config
                from .stepwise import independent
                previous=(self._state or {}).get('exit')
                bound = previous is not None and 'min_spread_bps' in previous
                if (not independent(self._config.intent.get('stepwise')) or self._state is None
                        or previous and previous['status'] in ('UNKNOWN','ATTENTION','COMPLETED_CONFIRMED')):
                    raise Reject('task_locked')
                if target_deadline is not None and previous:
                    if 'exit_deadline' not in previous:
                        raise Reject('task_locked')
                    target_deadline = previous['exit_deadline']
                closing=exit_config(self._config,self._root,self._state,exit_spread,round_trip=round_trip,
                                    staged_exit=staged_exit, native_market=native_market,
                                    exit_target_bps=exit_spread if target_deadline is not None else None,
                                    exit_deadline=target_deadline,
                                    exit_ioc_retry=not bound or bool(previous.get('exit_ioc_retry')))
            elif entry_attempt is not None:
                if (expected_runtime is None or not self._state or self._state['status'] != 'ENTRY_PAUSED'
                        or self._state.get('entry_attempt') != entry_attempt):
                    raise Reject('entry_decision_stale')
            elif self._state is not None and self._state['status'] in STOPPED_STATES:raise Reject('task_locked')
            self._fence(epoch)
            import multiprocessing
            self._halt=threading.Event();ready=threading.Event()
            self._wake=multiprocessing.get_context('spawn').Event()
            from .stepwise import independent
            if not independent(self._config.intent.get('stepwise')):
                timer=threading.Timer(self._config.lifetime,lambda:self.stop(_timer=timer))
                timer.daemon=True
            # Linux PDEATHSIG follows the spawning thread, not just its process.
            # Spawn signers in the durable worker, never the short-lived HTTP handler.
            handoff=[passphrases]
            with self._custody_commit(epoch):
                self._require_runtime(expected_runtime)
                if closing:
                    self._persist_exit_command(closing)
                self._timer=timer
                self._running=True;self._enabled=False;self._error=None
                options = {'closing':closing} if closing else {}
                if entry_attempt is not None:
                    options['entry_attempt'] = entry_attempt
                self._thread=threading.Thread(target=self._run,args=(handoff,self._execution_epoch,ready,timer),
                    kwargs=options,daemon=True,name='live-worker')
                self._thread.start()
            with self._meta:
                if timer is not None and self._timer is timer:timer.start()
            # Leveraged starts also read, optionally write, and confirm two
            # independent venue settings before permitting the first order.
            timeout=120 if self._config.intent.get('stepwise',{}).get('leverage') else 45
            if not ready.wait(timeout):self.stop();raise Reject('start_timeout')
            if self._error:raise Reject(self._error)
            return self.status()
        except Exception as error:
            handoff.clear()
            if self._running:self.stop()
            self._dispose(self._sessions)
            if isinstance(error,Reject) and str(error) in ('leverage_limit','leverage_unavailable','lighter_nonce_conflict','exit_adapter_unsupported'):raise
            if expected_runtime is not None and isinstance(error,Reject) and error.args in (
                ('runtime_locked',), ('strategy_mismatch',), ('authority_revoked',)):
                raise Reject(error.args[0]) from None
            raise Reject('start_refused') from None
        finally:self._operation.release()

    def _run(self,handoff,epoch,ready,timer,runtime=None,closing=None,entry_attempt=None):
        import asyncio,time
        sessions=[]
        from .live_worker import Worker
        from .signer_session import ACK
        async def run():
            if closing and reconciled_exit(closing.specs[0].stepwise):
                slot = closing.specs[0].stepwise.get('market_close_slot')
                supported = len(sessions) == 2 and all(
                    getattr(s, 'supports_native_close' if i == slot else 'supports_target_exit', False) is True
                    for i, s in enumerate(sessions))
                with self._meta:
                    self._backend_fence(epoch)
                    self._persist_exit_command(closing, unsupported=not supported)
                if not supported:
                    raise Reject('exit_adapter_unsupported')
            for s in sessions:await s.registration()
            target=None if closing else self._config.intent.get('stepwise',{}).get('leverage')
            if target:
                # Check both markets before changing either account setting.
                try:
                    states=[await s.leverage_state() for s in sessions]
                    if any(target>number(state['maximum'],True) for state in states):
                        raise Reject('leverage_limit')
                    for s in sessions:
                        self._backend_fence(epoch)
                        await s.apply_leverage()
                except Exception as error:
                    if isinstance(error,Reject) and str(error) in ('leverage_limit','lighter_nonce_conflict'):raise
                    raise Reject('leverage_unavailable') from None
            if self._config.auto_cost is not None:
                from .entry_cost_policy import read_fees, require_fee_bound
                for s,spec in zip(sessions,self._config.specs):require_fee_bound(spec,await read_fees(s,spec))
            self._backend_fence(epoch)
            with self._meta:
                self._backend_fence(epoch);self._enabled=True
            worker_type=Worker
            worker_options={}
            books = None
            if self._config.specs[0].stepwise:
                from .stepwise_worker import StepwiseWorker
                from .supervised import public_snapshot
                worker_type=StepwiseWorker
                worker_options['snapshots']=lambda:tuple((self._reader or public_snapshot)(spec) for spec in self._config.specs)
                from .stepwise import timed_maker
                worker_options['hedge_snapshot']=lambda:(self._reader or public_snapshot)(self._config.specs[1])
                if timed_maker(self._config.intent['stepwise']) and not closing and not self._config.farming:
                    from .public_book_stream import PairedBookStream, connect_socket
                    connector = self._book_connector
                    if connector is None and self._reader is None:
                        connector = connect_socket
                    intent = self._config.intent
                    hedge_depth = ('bids' if intent['side'] == 'buy' else 'asks',
                                   number(intent['stepwise']['per_order_step'], True))
                    books = PairedBookStream(self._config.specs, self._reader or public_snapshot,
                                             self._wake, connector=connector, poll_seconds=self._config.poll_seconds,
                                             hedge_depth=hedge_depth)
                    worker_options['snapshots']=books.snapshots
                    worker_options['prefetch_hedge']=True
                    worker_options['primary_snapshot']=lambda:books.snapshot(0)
                    worker_options['hedge_snapshot']=lambda:books.snapshot(1)
            if self._config.farming:
                from .farming import FarmingWorker
                worker_type=FarmingWorker
            config=closing or self._config
            if closing:
                from .spread_exit import ExitWorker
                worker_type=ExitWorker
                worker_options={'reader':self._reader or public_snapshot,
                                'near_taker':self._config.intent['stepwise'].get('maker_placement')=='near_taker'}
            with (books or nullcontext()), worker_type(
                    self._root/('exit-worker' if closing else 'worker'),*sessions,**worker_options) as worker:
                if self._config.farming: worker.add_farming(self._config.intent,self._config.farming)
                else: worker.add(config.intent)
                if self._config.specs[0].authority().independent:worker.arm_operation(ACK)
                else:worker.arm(ACK,lifetime=self._config.lifetime)
                if not closing and entry_attempt is None and self._state is None:
                    self._start_funding_monitor(launched_at=time.time())
                if entry_attempt is not None:
                    with self._meta:
                        self._backend_fence(epoch)
                        self._commit_entry_decision(worker.db, config.intent['id'], 'continue', entry_attempt)
                emit_lifecycle('worker_started')
                try:
                    while not self._halt.is_set():
                        # Clear before reading authoritative state, never after it.
                        self._wake.clear()
                        self._backend_fence(epoch)
                        if not all(s.alive for s in sessions):raise Reject('signer_expired')
                        tick_started = time.time()
                        if self._config.farming:
                            state=await worker.tick_farming(self._config.intent['id'])
                            projected=self._project_farming(worker.state(state['opening_id']),state)
                        else:
                            state=await worker.tick(self._config.intent['id'])
                            projected=self._project(state)
                            if books is not None:projected['market_data']=books.projection()
                            entry_check=getattr(worker,'entry_check',None)
                            if entry_check is not None:projected['entry_check']=entry_check
                        with self._meta:
                            if closing:self._state=dict(self._state,exit=projected)
                            else:self._state=projected
                        ready.set()
                        if state['status'] in STOPPED_STATES:
                            emit_lifecycle('worker_failed' if state['status'] in ('UNKNOWN','ATTENTION') else 'worker_finished')
                            break
                        delay = self._config.poll_seconds
                        if state.get('recheck_at', 0) > tick_started:
                            delay = min(delay, max(0, state['recheck_at'] - time.time()))
                        deadline = state.get('exit_deadline', state.get('entry_deadline'))
                        if deadline is not None and tick_started < deadline:
                            # Wake once at expiry. Outstanding cancels/IOCs still
                            # reconcile on events and normal polls after that.
                            delay = min(delay, max(0, deadline - time.time()))
                        await asyncio.to_thread(self._wake.wait, delay)
                finally:worker.armed=False
        try:
            sessions=self._open(handoff.pop(),epoch,False,backend=True,**({'exit_config':closing} if closing else {}))
            self._backend_fence(epoch)
            asyncio.run(run())
        except Exception as error:
            emit_lifecycle('worker_failed')
            with self._meta:self._error=str(error) if str(error) in ('leverage_limit','leverage_unavailable','lighter_nonce_conflict','exit_adapter_unsupported') else 'execution_refused'
        finally:
            self._dispose(sessions)
            if timer is not None:timer.cancel()
            with self._meta:
                if self._timer is timer:
                    self._timer=None
                    self._running=False;self._enabled=False;self._checked=False
            ready.set()

    def _strategies(self):
        from dataclasses import asdict
        from .live_markets import public_symbol
        # Current engine owns one persisted config / exclusive worker root.
        if self._config is None:return []
        state=self._state
        return [dict(id=self._config.intent['id'],intent=dict(self._config.intent),
            status=state['status'] if state else 'CONFIGURED',
            sizing_usd=self._config.sizing_usd,
            legs=[dict(deployment=s.identity.deployment,identity=asdict(s.identity),symbol=s.symbol,
                       public_symbol=public_symbol(s.identity.deployment,s.symbol),
                       asset_id=str(s.asset_id) if s.asset_id>2**53-1 else s.asset_id) for s in self._config.specs],
            analytics=state['analytics'] if state else strategy_analytics(dict(intent=self._config.intent)),
            observed_at=state.get('observed_at') if state else None)]

    def _clear_runtime(self, expected=None):
        """Called under _meta. Timer identity prevents revoking a newer lease."""
        if expected is not None and self._runtime_lease is not expected:return
        if self._lease_timer:self._lease_timer.cancel();self._lease_timer=None
        if self._runtime_lease:
            for value in self._runtime_lease['passphrases']:value[:]=b'\0'*len(value)
        self._runtime_lease=None

    def _location(self,n):
        from .connection_catalog import locate
        if self._config:
            found=locate(self._connection_root,self._config.specs[n].identity)
            if found:return found
        return self._root,n

    def _vault_path(self,n):
        root,slot=self._location(n)
        return root/f'vault-{slot}'

    def _vault_fingerprints(self):
        from .keystore import KeyStore, _aad
        import hashlib
        return tuple(hashlib.sha256(_aad(KeyStore(self._vault_path(n)).identity())).hexdigest() for n in (0,1))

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
            passwords=[ManagedCustody(root).password(slot) for root,slot in map(self._location,(0,1))]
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
                vault=KeyStore(self._vault_path(n))
                try:
                    vault.unlock(vault.identity(),password,lifetime=1)
                    self._fence(epoch)
                finally:vault.lock()
            with self._custody_commit(epoch):
                if identities!=self._vault_fingerprints():raise Reject('runtime_locked')
                from .managed_custody import ManagedCustody
                for n,password in enumerate(passphrases):
                    root,slot=self._location(n)
                    ManagedCustody(root).enroll(slot,password)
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

    def _start_funding_monitor(self, *, launched_at=None):
        from .funding_monitor import FundingMonitor, POLL_SECONDS, strategy_pair
        from .stepwise import independent
        config = self._config
        if (not config or config.farming or not independent(config.intent.get('stepwise'))
                or points_mode(config.intent['stepwise'])):
            return
        with self._meta:
            if self._closed or self._funding_monitor is not None:
                return
            try:
                monitor = FundingMonitor(self._root/'worker', config.intent['id'], config.intent['quantity'],
                                         launched_at=launched_at)
                scope = strategy_pair(config)
            except (OSError, ValueError, KeyError, TypeError):
                return  # Ancillary observation storage has no trading authority.
            self._funding_monitor = monitor
            state = self._state or {}
            if state.get('status') == 'ENTRY_FINISHED' or (state.get('exit') or {}).get('status') == 'COMPLETED_CONFIRMED':
                return

        def watch():
            startup = launched_at is not None
            # Recovery loads observations locally. It never grants a replacement
            # startup sample, even for an old journal without monitor data.
            if not startup and monitor.stopped.wait(POLL_SECONDS):
                return
            while not monitor.stopped.is_set():
                with self._meta:
                    state = self._state or {}
                    if (self._closed or config is not self._config or state.get('status') == 'ENTRY_FINISHED' or
                            (state.get('exit') or {}).get('status') == 'COMPLETED_CONFIRMED'):
                        return
                try:
                    pair = self.pair_funding_rate(**scope)
                except Exception:
                    pair = {}
                try:
                    monitor.observe(pair, time.time(), startup=startup)
                except (OSError, ValueError):
                    pass
                startup = False
                if monitor.stopped.wait(POLL_SECONDS):
                    return

        try:
            threading.Thread(target=watch, name='position-funding', daemon=True).start()
        except RuntimeError:
            monitor.close()

    def _funding_projection(self, state):
        from .funding_monitor import paid_fees
        monitor = self._funding_monitor
        if monitor is None or not state:
            return None
        closing = state.get('exit') or {}
        p, h = (number(state[key]) - number(closing.get(key, 0))
                for key in ('primary_filled', 'hedge_filled'))
        row = monitor.project(time.time(), held_quantity=p if p == h and p >= 0 else None,
                              exiting=bool(closing) or state['status'] in ('UNKNOWN', 'ATTENTION'))
        return dict(row, **paid_fees(state))

    def position_funding(self, strategy_id=None):
        """One exchange refresh per hour for a given strategy and phase."""
        import time
        with self._meta:
            config,state=self._config,self._state
        if not config:raise Reject('no strategy')
        if strategy_id is not None and config.intent['id'] != strategy_id:
            raise Reject('strategy_mismatch')
        opening_confirmed=bool(state and (state['status']=='COMPLETED_CONFIRMED' or
                               all(number(state.get(k, 0)) > 0 for k in ('primary_filled', 'hedge_filled'))))
        closed=bool(state and (state.get('exit') or {}).get('status')=='COMPLETED_CONFIRMED')
        fill_scope = tuple((phase or {}).get(k) for phase in (state, (state or {}).get('exit'))
                           for k in ('primary_filled', 'hedge_filled'))
        key=(config.intent['id'],opening_confirmed,closed,fill_scope)
        with self._funding_read_lock:
            cached=self._funding_cache
            if cached and cached[0]==key and time.monotonic()<cached[1]:
                result=cached[2]
            else:
                result=self._read_position_funding(config,state,opening_confirmed,closed)
                self._funding_cache=(key,time.monotonic()+3600,result)
        with self._meta:
            if config is not self._config:
                raise Reject('strategy_mismatch')
            projection = self._funding_projection(self._state)
        if projection and projection['current'] and not closed:
            current = projection['current']
            return dict(result, at=current['at'], bps_hr=current['bps_hr'])
        return result

    def _settled_amount(self, config, state, **window):
        from .settled_funding import confirmed_funding_amount
        reader = self._settlement_reader or (confirmed_funding_amount if self._external_funding else None)
        return reader(config, state, **window) if reader else None

    def _read_position_funding(self, config, state, opening_confirmed, closed):
        import json
        import time
        from concurrent.futures import ThreadPoolExecutor
        from urllib.request import Request, urlopen
        result=dict(id=config.intent['id'],funding_usdc=None)
        if closed:
            return dict(id=config.intent['id'],funding_usdc=self._settled_amount(config,state))
        if opening_confirmed:
            result['funding_usdc']=self._settled_amount(config,state,as_of=time.time())
        if self._funding_monitor or not self._external_funding:
            return result
        from .account_history import HYPERCORE, LIGHTER
        from .live import DEPLOYMENTS
        lighters=[spec for spec in config.specs if spec.identity.deployment in LIGHTER]
        hypercore=[spec for spec in config.specs if spec.identity.deployment in HYPERCORE]
        if len(lighters)!=1 or len(hypercore)!=1:return result
        core,hl=lighters[0],hypercore[0]
        now=int(time.time())
        query=dict(type='fundingHistory',coin=hl.symbol,startTime=(now-10800)*1000)
        hl_request=Request(DEPLOYMENTS[hl.identity.deployment][0]+'/info',json.dumps(query).encode(),{'Content-Type':'application/json'})
        core_url=(f'{DEPLOYMENTS[core.identity.deployment][0]}/api/v1/fundings?market_id={core.asset_id}'
                  f'&resolution=1h&start_timestamp={now-10800}&end_timestamp={now}&count_back=3')
        def read(request):
            with urlopen(request,timeout=5) as response:return json.load(response)
        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                hl_rows,lighter=pool.map(read,(hl_request,core_url))
        except (OSError,ValueError):
            return result
        rates={row['time']//3600000:number(row['fundingRate'])*10000 for row in hl_rows if row['coin']==hl.symbol}
        for row in sorted(lighter['fundings'],key=lambda item:item['timestamp'],reverse=True):
            at=row['timestamp']
            if not 0<=now-at<=7200 or at//3600 not in rates or row['direction'] not in ('long','short'):continue
            core_bps=number(row['rate'])*100*(1 if row['direction']=='long' else -1)
            spread=rates[at//3600]-core_bps
            hl_short=(config.specs[0]==hl)==(config.intent['side']=='sell')
            return dict(result,at=at,bps_hr=str(spread if hl_short else -spread))
        return result

    def status(self, *, authority_id=None):
        from .keystore import KeyStore
        from dataclasses import asdict
        from .entry_cost_policy import projection
        from .strategy_archive import blocked
        from .managed_custody import ManagedCustody
        with self._meta:
            from .connection_catalog import locations
            catalog, locked = [], []
            memory_only = ManagedCustody.memory_only()
            for root, slot in locations(self._root):
                identity = asdict(KeyStore(root/f'vault-{slot}').identity())
                catalog.append(identity)
                if memory_only and not ManagedCustody(root).ready(slot):
                    locked.append(identity)
            connections=[asdict(KeyStore(self._vault_path(n)).identity()) if (self._vault_path(n)/'key.json').exists()
                         else asdict(self._config.specs[n].identity) if self._config else None for n in (0,1)]
            runtime_ready=self._runtime_ready(authority_id)
            state = self._state
            monitor = self._funding_projection(state)
            if monitor is not None:
                state = dict(state, funding_monitor=monitor)
            return dict(mode='LIVE', runtime_unlock=dict(ready=runtime_ready,expires_at=self._runtime_lease['expires_at'] if runtime_ready else None), strategies=self._strategies(), configured=self._config is not None,
                        deletion_warning='archive_reconciliation_required' if self._archive_incomplete or blocked(self._root) else None,
                         connections=connections,connection_catalog=catalog,
                         memory_custody=memory_only,locked_connections=locked,
                        fee_rate_caps=[getattr(s,'fee_rate_cap',None) for s in self._config.specs] if self._config else [None,None],
                         vaults=[dict(configured=(root/f'vault-{slot}'/'key.json').is_file(), automatic_ready=ManagedCustody(root).ready(slot)) for root,slot in map(self._location,(0,1))],
                        running=self._running, trading_enabled=self._enabled,
                        entry_cost_policy=projection(self._config),
                         checked=self._checked, state=state, warning=WARNING,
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
        if self._funding_monitor:
            self._funding_monitor.close()
        self._candle_history.close()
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
