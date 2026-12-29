"""Own a set of isolated strategy runtimes in one live web service."""
import json
import re
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time

from .domain import Reject
from .live_web_service import LiveService, OMITTED
from .operation_history import STRATEGY_DIRECTORY, CONVERGENCE_DIRECTORY
from .stepwise import points_mode


class StrategyService(LiveService):
    def __init__(self, root, **kwargs):
        self._strategies_lock = threading.RLock()
        self._additional = {}
        self._strategy_writes = threading.RLock()
        self._run_links = {}
        self._points_cost_lock = threading.Lock()
        self._closed_cycle_costs = {}
        self._convergence_draft = None
        self._convergence_runs = {}
        super().__init__(root, **kwargs)
        try:
            from .convergence import validate_settings
            from .convergence_worker import ConvergenceRun
            for path in (self.root/CONVERGENCE_DIRECTORY).glob('*/run.json'):
                state = json.loads(path.read_bytes())
                if not self._convergence_id(path.parent.name) or state['id']!=path.parent.name:
                    raise Reject('invalid_persisted_state')
                validate_settings(state['config'])
                self._convergence_runs[state['id']] = ConvergenceRun(self, state)
            draft_path = self.root / 'convergence-draft.json'
            if draft_path.exists():
                draft = json.loads(draft_path.read_bytes())
                validate_settings(draft['config'], allow_old_draft=True)
                if type(draft['revision']) is not int or draft['revision'] < 1:
                    raise Reject('invalid_persisted_state')
                self._convergence_draft = draft
            from .points_series import PointsSeries
            self.points_series = PointsSeries(self.root)
            directory = self.root / STRATEGY_DIRECTORY
            if directory.exists():
                for path in directory.iterdir():
                    if not path.is_dir() or not self._valid_id(path.name):
                        raise Reject('invalid_persisted_state')
                    self._additional[path.name] = self._new_runtime(path)
                    config = self._additional[path.name]._config
                    if config is not None and config.intent['id'] != path.name:
                        raise Reject('invalid_persisted_state')
            self._links_path = self.root / 'strategy-run-links.json'
            if self._links_path.exists():
                links = json.loads(self._links_path.read_bytes())
                # The link is journaled before creating the successor. A crash
                # before its config/series commit must leave the old card usable.
                self._run_links = {key: link for key, link in links.items() if self._known_run(key)}
        except BaseException:
            self.close()
            raise

    @staticmethod
    def _valid_id(ident):
        return isinstance(ident, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,80}', ident)

    def _new_runtime(self, path):
        return LiveService(path, session_factory=self._factory, public_reader=self._reader,
                           book_connector=self._book_connector, funding_reader=self._funding_reader,
                           settlement_reader=self._settlement_reader, connection_root=self.root)

    def _runtimes(self):
        with self._strategies_lock:
            return (self, *self._additional.values())

    def _runtime(self, ident):
        if not self._valid_id(ident):
            raise Reject('strategy_mismatch')
        if self._config and self._config.intent['id'] == ident:
            return self
        with self._strategies_lock:
            runtime = self._additional.get(ident)
        if runtime is None:
            raise Reject('strategy_mismatch')
        return runtime

    def _known_run(self, ident):
        from .strategy_archive import tombstoned
        if self.points_series.contains_series(ident):
            return True
        return any((r._config and r._config.intent['id'] == ident) or tombstoned(r.root, ident)
                   for r in self._runtimes())

    def _cycle_configured(self, ident):
        with self._strategies_lock:
            runtime = self._additional.get(ident)
            if runtime is None:
                return False
            if runtime._config:
                return True
        from .strategy_archive import tombstoned
        return tombstoned(runtime.root, ident)

    def _visible_run_limits(self, series, links):
        # A series announces the next cycle before the child's config exists.
        # Keep the previous card through that transition or a failed first setup.
        superseded = {link['previous'] for link in links.values()
                      if 'first_cycle' not in link or self._cycle_configured(link['first_cycle'])}
        pending = series['id'] if series and not self._cycle_configured(series['strategy_id']) else None
        return superseded, pending

    def _current_run(self, ident):
        if not self._valid_id(ident):
            raise Reject('strategy_mismatch')
        cycle = self.points_series.card_progress(ident)
        run = cycle['series_id'] if cycle else ident
        series = self.points_series.snapshot()
        superseded, pending = self._visible_run_limits(series, self._run_links)
        if pending and series['running'] and (run == pending or self._run_links.get(pending, {}).get('previous') == run):
            raise Reject('strategy_running')
        if run in superseded or (cycle and cycle['cycle'] != cycle['latest_cycle'] - (pending == run)):
            raise Reject('strategy_mismatch')
        return run

    @contextmanager
    def _link_restart(self, previous, ident, epoch, *, series_run=False):
        """Under the strategy write lock; never recycle an execution ID or its journal."""
        from .paper import atomic_json
        if previous is None:
            yield
            return
        source = self._runtime(previous)
        run = self._current_run(previous)
        series = self.points_series.snapshot()
        with source._meta:
            if not source._config or source._config.intent['id'] != previous:
                raise Reject('strategy_mismatch')
            state = source._state
            if (source._running or (series and series['running'] and series['id'] == run)
                    or (state and state['status'] != 'ENTRY_FINISHED'
                        and (state.get('exit') or {}).get('status') != 'COMPLETED_CONFIRMED')):
                raise Reject('strategy_running')
        if ident in self._run_links or self._known_run(ident):
            raise Reject('strategy_mismatch')
        old = self._run_links
        parent = old.get(run, {})
        link = dict(previous=run, card_id=parent.get('card_id', run), number=parent.get('number', 1)+1)
        if series_run:
            from .points_series import cycle_id
            link['first_cycle'] = cycle_id(ident, 1)
        linked = {**old, ident: link}
        with self._custody_commit(epoch):
            atomic_json(self._links_path, linked)
        try:
            yield
        finally:
            if self._known_run(ident):
                self._run_links = linked
            else:
                atomic_json(self._links_path, old)

    def launch_points(self, strategy_id, configs, schedule, positions_flat_confirmed, *, epoch, authority_id,
                      restart_of=None):
        from .points_series import validate_series
        if not self._valid_id(strategy_id) or positions_flat_confirmed is not True:
            raise Reject('invalid_points_schedule')
        self._fence(epoch)
        validate_series(configs, schedule)
        with self._strategy_writes, self._link_restart(restart_of, strategy_id, epoch, series_run=True):
            with self._custody_commit(epoch):
                self.points_series.start(strategy_id, configs, schedule, self._execute_points_leg_pair)
        return self.status(authority_id=authority_id)

    def save_convergence(self, config, revision, *, epoch, authority_id):
        from .connection_catalog import locate
        from .convergence import validate_settings
        from .keystore import KeyStore
        from .paper import atomic_json

        self._fence(epoch)
        identity = validate_settings(config)
        catalog = self.venue_markets(identity.deployment)
        supported = {(r['symbol'], r['asset_id']) for r in catalog['markets'] if r['supported']}
        if any((leg['symbol'], leg['asset_id']) not in supported for leg in config['legs']):
            raise Reject('strategy_mismatch')
        with self._strategy_writes:
            location = locate(self.root, identity)
            if location is None or KeyStore(location[0] / f'vault-{location[1]}').identity() != identity:
                raise Reject('connection_not_found')
            with self._custody_commit(epoch):
                current = self._convergence_draft
                if type(revision) is not int or revision != (current['revision'] if current else 0):
                    raise Reject('strategy_mismatch')
                draft = dict(config=config, revision=revision+1)
                atomic_json(self.root / 'convergence-draft.json', draft)
                self._convergence_draft = draft
        return self.status(authority_id=authority_id)

    @staticmethod
    def _convergence_id(ident):
        return isinstance(ident, str) and re.fullmatch(r'div-[0-9a-f]{32}', ident)

    def _check_convergence_account(self, run):
        account = run.identity.deployment, run.identity.account.lower()
        for other in self._convergence_runs.values():
            if other is not run and other.occupied and (other.identity.deployment, other.identity.account.lower())==account:
                raise Reject('strategy_account_in_use')
        for runtime in self._runtimes():
            with runtime._meta:
                config, state = runtime._config, runtime._state
                if config and any((s.identity.deployment, s.identity.account.lower())==account for s in config.specs):
                    if runtime._running or (state and state['status']!='ENTRY_FINISHED'
                                            and (state.get('exit') or {}).get('status')!='COMPLETED_CONFIRMED'):
                        raise Reject('strategy_account_in_use')

    def launch_convergence(self, strategy_id, revision, positions_flat_confirmed, *, epoch, authority_id):
        from .convergence import validate_settings
        from .convergence_worker import ConvergenceRun, new_state
        if not self._convergence_id(strategy_id) or positions_flat_confirmed is not True:
            raise Reject('strategy_mismatch')
        with self._strategy_writes, self._custody_commit(epoch):
            draft = self._convergence_draft
            if not draft or type(revision) is not int or draft['revision']!=revision:
                raise Reject('strategy_mismatch')
            validate_settings(draft['config'])
            existing = self._convergence_runs.get(strategy_id)
            if existing is None:
                if self._known_run(strategy_id):
                    raise Reject('strategy_mismatch')
                run = ConvergenceRun(self, new_state(strategy_id, draft['config'], time.time()))
                self._check_convergence_account(run)
                run.path.parent.mkdir(mode=0o700, exist_ok=True)
                run.path.mkdir(mode=0o700, exist_ok=True)
                if run.path.is_symlink() or any(run.path.glob('signer-*')) or (run.path/'run.json').exists():
                    raise Reject('strategy_mismatch')
                run.update()
                self._convergence_runs = {**self._convergence_runs, strategy_id:run}
                run.start()
            elif existing.config!=draft['config']:
                raise Reject('strategy_mismatch')
        return self.status(authority_id=authority_id)

    def resume_convergence(self, strategy_id, confirmed, *, epoch, authority_id):
        from .convergence import HOUR
        with self._strategy_writes, self._custody_commit(epoch):
            run = self._convergence_runs.get(strategy_id)
            if confirmed is not True or not run or run.state['phase']=='DONE':
                raise Reject('strategy_mismatch')
            if run.running:
                raise Reject('strategy_running')
            self._check_convergence_account(run)
            if run.state['phase']=='WAITING':
                run.update(checked_hour=int(time.time())//HOUR*HOUR, last_error=None)
            else:
                run.update(last_error=None)
            run.start()
        return self.status(authority_id=authority_id)

    def save_restart(self, strategy_id, configs, schedule, *, epoch, authority_id):
        """Store parameters for a future run, independently of the executed config and journals."""
        from .live_markets import public_symbol
        from .paper import atomic_json
        from .points_series import validate_series
        from .supervised import load_config
        self._fence(epoch)
        if schedule is not None:
            validate_series(configs, schedule)
        elif not isinstance(configs, list) or len(configs) != 1:
            raise Reject('invalid_config')
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'config.json'
            path.write_text(json.dumps(configs[0], allow_nan=False))
            parsed = load_config(path, Path(folder))
        if not parsed.sizing_usd:
            raise Reject('invalid_config')
        legs = [dict(identity=asdict(s.identity), public_symbol=public_symbol(s.identity.deployment, s.symbol),
                     asset_id=str(s.asset_id)) for s in parsed.specs]
        pairs = [[dict(symbol=public_symbol(leg['identity']['deployment'], leg['symbol']),
                       asset_id=str(leg['asset_id'])) for leg in c['legs']] for c in configs]
        draft = dict(id=strategy_id, intent=parsed.intent, legs=legs, sizing_usd=parsed.sizing_usd,
                     schedule=schedule, pairs=pairs)
        with self._strategy_writes, self._custody_commit(epoch):
            runtime = self._runtime(strategy_id)
            self._current_run(strategy_id)
            series = self.points_series.snapshot()
            cycle = self.points_series.card_progress(strategy_id)
            if runtime._running or (cycle and series and series['running'] and series['id'] == cycle['series_id']):
                raise Reject('strategy_running')
            if not runtime._config or runtime._config.intent['id'] != strategy_id:
                raise Reject('strategy_mismatch')
            atomic_json(runtime._root / 'restart-settings.json', draft)
        return self.status(authority_id=authority_id)

    def _execute_points_leg_pair(self, config, closing, cancel):
        import secrets
        ident = config['intent']['id']
        with self._strategy_writes:
            if cancel.is_set() or self._closed:
                raise Reject('authority_revoked')
            if not closing:
                with self._strategies_lock:
                    if self._config and self._config.intent['id'] == ident:
                        raise Reject('strategy_mismatch')
                    parent = self.root / STRATEGY_DIRECTORY
                    parent.mkdir(mode=0o700, exist_ok=True)
                    directory = parent / ident
                    directory.mkdir(mode=0o700, exist_ok=False)
                    runtime = self._new_runtime(directory)
                    self._additional[ident] = runtime
            else:
                runtime = self._runtime(ident)
            runtime._authorization = lambda: not cancel.is_set() and not self._closed
            epoch = runtime._epoch
            if not closing:
                runtime.configure(config, epoch=epoch)
            self._check_market_ownership(runtime)
            args = dict(authority_id=secrets.token_hex(32), epoch=epoch)
            if closing:
                runtime.launch_exit(ident, confirmed=True, exit_mode='points', **args)
            else:
                runtime.launch(ident, positions_flat_confirmed=True, **args)
        thread = runtime._thread
        if thread:
            thread.join()
        with runtime._meta:
            state = runtime._state or {}
            if closing:
                state = state.get('exit') or {}
            if state.get('status') != 'COMPLETED_CONFIRMED' or cancel.is_set():
                raise Reject('points_cycle_incomplete')

    def _series_owns(self, ident):
        state = self.points_series.snapshot()
        return state and state['running'] and state['strategy_id'] == ident

    def _authority_for(self, runtime, epoch):
        if runtime is not self and hasattr(self, '_authorization'):
            authorized = self._authorization
            runtime._authorization = lambda: self._epoch == epoch and authorized()
            runtime._authorization_lock = self._authorization_lock
        return epoch if runtime is self else runtime._epoch

    def configure(self, config, *, epoch=None, restart_of=None):
        from .strategy_archive import tombstoned
        epoch = self._epoch if epoch is None else epoch
        ident = config.get('intent', {}).get('id') if isinstance(config, dict) and isinstance(config.get('intent'), dict) else None
        if not self._valid_id(ident):
            raise Reject('invalid_config')
        with self._strategy_writes, self._link_restart(restart_of, ident, epoch):
            if ident in self._convergence_runs:
                raise Reject('strategy_mismatch')
            self._fence(epoch)
            self._current_run(ident)
            if self._series_owns(ident):
                raise Reject('strategy_running')
            if tombstoned(self.root, ident):
                raise Reject('strategy_mismatch')
            with self._strategies_lock:
                runtime = self._additional.get(ident)
                primary = not runtime and (self._config is None or self._config.intent['id'] == ident)
                if not primary:
                    if config.get('version') != 2:
                        raise Reject('invalid_config')
                    if runtime is None:
                        directory = self.root / STRATEGY_DIRECTORY
                        directory.mkdir(mode=0o700, exist_ok=True)
                        runtime = self._additional[ident] = self._new_runtime(directory / ident)
            if primary:
                super().configure(config, epoch=epoch)
            else:
                runtime.configure(config, epoch=self._authority_for(runtime, epoch))
        return self.status()

    @staticmethod
    def _market_keys(config):
        # Ownership is account + market, never the API key used to sign orders.
        return {(spec.identity.deployment, spec.identity.account.lower(), spec.asset_id)
                for spec in config.specs}

    def _check_market_ownership(self, runtime):
        from .stepwise import independent
        if runtime._config is None:
            raise Reject('strategy_mismatch')
        keys = self._market_keys(runtime._config)
        accounts = {(deployment, account) for deployment, account, _ in keys}
        if any(run.occupied and (run.identity.deployment, run.identity.account.lower()) in accounts
               for run in self._convergence_runs.values()):
            raise Reject('strategy_account_in_use')
        owns_per_market = independent(runtime._config.intent.get('stepwise'))
        for other in self._runtimes():
            if other is runtime:
                continue
            with other._meta:
                config, state, running = other._config, other._state, other._running
                if config is None:
                    continue
                other_keys = self._market_keys(config)
                occupied = running or (state and state['status'] != 'ENTRY_FINISHED'
                                       and (state.get('exit') or {}).get('status') != 'COMPLETED_CONFIRMED')
                if occupied and keys.intersection(other_keys):
                    raise Reject('strategy_market_in_use')
                other_accounts = {(deployment, account) for deployment, account, _ in other_keys}
                if occupied and accounts.intersection(other_accounts) and (
                        not owns_per_market or not independent(config.intent.get('stepwise'))):
                    raise Reject('strategy_account_in_use')

    def _run_scoped(self, operation, strategy_id, *, epoch, authority_id, **kwargs):
        with self._strategy_writes:
            self._fence(epoch)
            self._current_run(strategy_id)
            if self._series_owns(strategy_id):
                raise Reject('strategy_running')
            runtime = self._runtime(strategy_id)
            if operation in ('launch', 'launch_exit') or (operation == 'entry_decision' and kwargs['decision'] == 'continue'):
                self._check_market_ownership(runtime)
            method = getattr(LiveService, operation)
            result = method(runtime, strategy_id, epoch=self._authority_for(runtime, epoch),
                            authority_id=authority_id, **kwargs)
            return result if operation == 'inspect_leverage' else self.status(authority_id=authority_id)

    def launch(self, strategy_id, positions_flat_confirmed, *, authority_id, epoch):
        return self._run_scoped('launch', strategy_id, authority_id=authority_id, epoch=epoch,
                                positions_flat_confirmed=positions_flat_confirmed)

    def entry_decision(self, strategy_id, decision, attempt, *, authority_id, epoch):
        return self._run_scoped('entry_decision', strategy_id, authority_id=authority_id, epoch=epoch,
                                decision=decision, attempt=attempt)

    def start(self, *args, **kwargs):
        with self._strategy_writes:
            if self._config:
                self._current_run(self._config.intent['id'])
            self._check_market_ownership(self)
            return super().start(*args, **kwargs)

    def launch_exit(self, strategy_id, min_spread_bps=OMITTED, confirmed=False, *, authority_id, epoch,
                    target_spread_bps=OMITTED, round_trip=OMITTED, staged_exit=OMITTED, exit_mode=OMITTED):
        return self._run_scoped('launch_exit', strategy_id, authority_id=authority_id, epoch=epoch,
                                min_spread_bps=min_spread_bps, confirmed=confirmed,
                                target_spread_bps=target_spread_bps, _command_started_at=time.time(),
                                round_trip=round_trip, staged_exit=staged_exit, exit_mode=exit_mode)

    def inspect_leverage(self, strategy_id, *, authority_id, epoch):
        return self._run_scoped('inspect_leverage', strategy_id, authority_id=authority_id, epoch=epoch)

    def delete_strategy(self, strategy_id, confirmed, *, authority_id, epoch):
        return self._run_scoped('delete_strategy', strategy_id, authority_id=authority_id, epoch=epoch,
                                confirmed=confirmed)

    def stop_strategy(self, strategy_id):
        if not self._valid_id(strategy_id):
            raise Reject('strategy_mismatch')
        if strategy_id in self._convergence_runs:
            self._convergence_runs[strategy_id].stop()
            return self.status()
        series = self.points_series.snapshot()
        if series and strategy_id in (series['id'], series['strategy_id']) and series['running']:
            active = self.points_series.stop(strategy_id)
            with self._strategies_lock:
                runtime = self._additional.get(active)
            if runtime:
                runtime.stop()
            return self.status()
        self._current_run(strategy_id)
        runtime = self._runtime(strategy_id)
        if runtime is not self:
            with self._meta:
                self._epoch += 1
        LiveService.stop(runtime)
        return self.status()

    def stop(self, *, _timer=None):
        if _timer is None:
            for run in self._convergence_runs.values():
                run.stop()
        if _timer is None and hasattr(self, 'points_series'):
            active = self.points_series.stop()
            with self._strategies_lock:
                runtime = self._additional.get(active)
            if runtime and not runtime._closed:
                runtime.stop()
        return super().stop(_timer=_timer)

    def trade_history(self, strategy_id=None):
        from .trade_history import hidden_trades
        hidden = hidden_trades(self.root)
        if strategy_id in self._convergence_runs:
            row = self._convergence_runs[strategy_id].history(detail=True)
            if not row or strategy_id in hidden:
                raise Reject('strategy_mismatch')
            return row
        def named(row):
            cycle = self.points_series.card_progress(row['id'], [s['deployment'] for s in row['legs']])
            run = cycle['series_id'] if cycle else row['id']
            link = self._run_links.get(run, {})
            row.update(name_id=run, card_id=link.get('card_id', run), run_number=link.get('number', 1))
            if cycle:
                row.update(cycle=cycle['cycle'], cycles=cycle['total'])
                if strategy_id is not None:
                    row.update(schedule=cycle['schedule'], pairs=cycle['pairs'])
            return row

        if strategy_id is not None:
            with self._strategies_lock:
                runtime = self._additional.get(strategy_id, self)
            return named(LiveService.trade_history(runtime, strategy_id))
        rows = [row for ident, run in self._convergence_runs.items()
                if ident not in hidden and (row:=run.history()) is not None]
        skipped = 0
        for runtime in self._runtimes():
            history = LiveService.trade_history(runtime)
            rows.extend(named(row) for row in history['strategies'])
            skipped += history['skipped']
        return dict(strategies=sorted(rows, key=lambda row: row['closed_at'] or 0, reverse=True),
                    skipped=skipped)

    def position_funding(self, strategy_id=None):
        runtime = self if strategy_id is None else self._runtime(strategy_id)
        return LiveService.position_funding(runtime, strategy_id)

    def _cost_observation(self, ident):
        """Read an active or archived run even when hidden from the history list."""
        from .points_cost import cycle_cost
        from .strategy_archive import manifests
        from .supervised import load_config
        from .trade_history import archived_trade
        with self._strategies_lock:
            runtime = self._additional.get(ident, self)
        with runtime._meta:
            config, state = runtime._config, runtime._state
        if config is None or config.intent['id'] != ident:
            archives = [p for p, m in manifests(runtime.root) if m['strategy_id'] == ident and (p/'complete.json').is_file()]
            if len(archives) != 1:
                raise Reject('missing points run')
            directory, = archives
            config = load_config(directory/'config.json', directory)
            if not points_mode(config.intent.get('stepwise')):
                return None
            archived = archived_trade(directory, ident)
            if archived is None:
                raise Reject('incomplete archived points run')
            _, state = archived
        if not points_mode(config.intent.get('stepwise')):
            return None
        legs = [dict(identity={'deployment':s.identity.deployment}, symbol=s.symbol) for s in config.specs]
        return cycle_cost(legs, state), config, state

    def points_cost(self, strategy_id):
        """Include every started points cycle on this card, independent of history filters."""
        import sqlite3
        from concurrent.futures import ThreadPoolExecutor
        from .points_cost import summarize
        if not self._valid_id(strategy_id):
            raise Reject('strategy_mismatch')
        progress = self.points_series.card_progress(strategy_id)
        selected = progress['series_id'] if progress else strategy_id
        links = self._run_links
        card = links.get(selected, {}).get('card_id', selected)
        runs = [card, *(run for run, link in links.items() if link['card_id'] == card and run != card)]
        all_rows, selected_rows = [], []
        with self._points_cost_lock:
            todo = []
            now = time.monotonic()
            for run in runs:
                cycles = self.points_series.started_cycles(run)
                for ident in [run] if cycles is None else cycles:
                    after, cached = self._closed_cycle_costs.get(ident, (0, None))
                    try:
                        observation = (cached, None, None) if after > now else self._cost_observation(ident)
                    except (ValueError, KeyError, TypeError, OSError, sqlite3.DatabaseError):
                        if cycles is None and run == selected and len(runs) == 1:
                            raise Reject('points run unavailable') from None
                        row = None
                    else:
                        if observation is None:
                            continue
                        row, config, state = observation
                        if row['closed'] and after <= now:
                            if row['funding'] is None:
                                if cached:
                                    row['funding'] = cached['funding']
                                todo.append((after, ident, row, config, state))
                            else:
                                self._closed_cycle_costs[ident] = (float('inf'), row)
                    all_rows.append(row)
                    if run == selected:
                        selected_rows.append(row)
            # Bound remote account reads per refresh; prioritize never-read cycles.
            def settle(item):
                _, ident, row, config, state = item
                return ident, row, self._settled_amount(config, state)
            if todo:
                with ThreadPoolExecutor(max_workers=2) as pool:
                    for ident, row, funding in pool.map(settle, sorted(todo, key=lambda x:x[0])[:2]):
                        row['funding'] = funding
                        self._closed_cycle_costs[ident] = (time.monotonic() + (3600 if funding is not None else 300), row)
            return dict(series=summarize(selected_rows), all_runs=summarize(all_rows),
                        has_other_runs=len(all_rows) != len(selected_rows))

    def delete_trade_history(self, strategy_id, confirmed):
        if strategy_id in self._convergence_runs:
            from .trade_history import hide_trade
            if confirmed is not True or not self._convergence_runs[strategy_id].history():
                raise Reject('strategy_mismatch')
            hide_trade(self.root, strategy_id)
            return dict(id=strategy_id, deleted=True)
        with self._strategies_lock:
            runtime = self._additional.get(strategy_id, self)
        return LiveService.delete_trade_history(runtime, strategy_id, confirmed)

    def _change_connection(self, identity, epoch, authority_id, *, replacement=None):
        with self._strategy_writes:
            return super()._change_connection(identity, epoch, authority_id, replacement=replacement)

    def _connection_in_use(self, identity):
        from .strategy_archive import has_execution_evidence
        if any(run.occupied and run.identity == identity for run in self._convergence_runs.values()):
            return True
        for runtime in self._runtimes():
            with runtime._meta:
                if not LiveService._connection_in_use(runtime, identity):
                    continue
                ident = runtime._config.intent['id']
                if runtime._running or (runtime._thread and runtime._thread.is_alive()) or self._series_owns(ident):
                    return True
                try:
                    self._current_run(ident)
                except Reject as error:
                    if error.args != ('strategy_mismatch',):
                        raise
                else:
                    return True
                # Superseded runs cannot restart. Keep their key if execution
                # is unresolved, including a signer journal with no worker state.
                state = runtime._state
                if state is None:
                    if has_execution_evidence(runtime.root):
                        return True
                elif state['status'] != 'ENTRY_FINISHED' and (state.get('exit') or {}).get('status') != 'COMPLETED_CONFIRMED':
                    return True
        return False

    def status(self, *, authority_id=None):
        result = super().status(authority_id=authority_id)
        runs = {}
        visible = {}
        links = self._run_links
        series = self.points_series.snapshot() if hasattr(self, 'points_series') else None
        superseded, pending = self._visible_run_limits(series, links)
        for runtime in self._runtimes():
            config = runtime._config
            if not config:
                continue
            ident = run_id = config.intent['id']
            progress = None
            if points_mode(config.intent.get('stepwise')):
                progress = self.points_series.card_progress(ident, [s.identity.deployment for s in config.specs])
                if progress:
                    run_id = progress['series_id']
                    if progress['cycle'] < progress['latest_cycle'] - (pending == run_id):
                        continue
            if run_id in superseded:
                continue
            scope = result if runtime is self else runtime.status(authority_id=authority_id)
            for strategy in scope['strategies']:
                if strategy['id'] != ident:
                    continue
                if progress:
                    strategy['points_cycle'] = progress
                link = links.get(run_id, {})
                strategy.update(card_id=link.get('card_id', run_id), run_number=link.get('number', 1), name_id=run_id)
                if pending and series['running'] and (run_id == pending or links.get(pending, {}).get('previous') == run_id):
                    strategy['transitioning'] = True
                settings = runtime._root / 'restart-settings.json'
                if settings.is_file():
                    draft = json.loads(settings.read_bytes())
                    if draft['id'] == strategy['id']:
                        strategy['restart_settings'] = draft
                runs[strategy['id']] = {field: scope[field] for field in
                                        ('state', 'running', 'vaults', 'last_error', 'connections', 'fee_rate_caps')}
                key = strategy['card_id']
                rank = (strategy['run_number'], strategy.get('points_cycle', {}).get('cycle', 0))
                if key not in visible or rank > visible[key][0]:
                    visible[key] = rank, strategy
        result['strategies'] = [strategy for _, strategy in visible.values()]
        result['strategy_runs'] = {s['id']: runs[s['id']] for s in result['strategies']}
        result['points_series'] = series
        result['convergence_draft'] = self._convergence_draft
        result['convergence_runs'] = [run.summary() for run in self._convergence_runs.values()]
        return result

    def revoke_browser(self):
        series = self.points_series.snapshot()
        # A series creates its own child and only backend-scoped leases. Browser
        # operations on that child are excluded until the series releases it.
        with self._strategies_lock:
            owned = self._additional.get(series['strategy_id']) if series and series['running'] else None
            runtimes = self._runtimes()
        for runtime in runtimes:
            if runtime is not owned:
                LiveService.revoke_browser(runtime)

    def close(self):
        with self._meta:
            self._closed = True
        for run in self._convergence_runs.values():
            run.stop()
        for run in self._convergence_runs.values():
            if run.running:
                run.thread.join()
        if hasattr(self, 'points_series'):
            self.points_series.stop()
        for runtime in self._runtimes()[1:]:
            runtime.close()
        if getattr(getattr(self, 'points_series', None), 'thread', None):
            self.points_series.thread.join()
        super().close()
