"""Own a set of isolated strategy runtimes in one live web service."""
import json
import re
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time

from .domain import Reject
from .live_web_service import LiveService, OMITTED
from .operation_history import STRATEGY_DIRECTORY
from .stepwise import points_mode


class StrategyService(LiveService):
    def __init__(self, root, **kwargs):
        self._strategies_lock = threading.RLock()
        self._additional = {}
        self._strategy_writes = threading.RLock()
        super().__init__(root, **kwargs)
        try:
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

    def launch_points(self, strategy_id, configs, schedule, positions_flat_confirmed, *, epoch, authority_id):
        from .points_series import validate_series
        if not self._valid_id(strategy_id) or positions_flat_confirmed is not True:
            raise Reject('invalid_points_schedule')
        self._fence(epoch)
        validate_series(configs, schedule)
        with self._strategy_writes, self._custody_commit(epoch):
            self.points_series.start(strategy_id, configs, schedule, self._execute_points_leg_pair)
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

    def configure(self, config, *, epoch=None):
        from .strategy_archive import tombstoned
        epoch = self._epoch if epoch is None else epoch
        ident = config.get('intent', {}).get('id') if isinstance(config, dict) and isinstance(config.get('intent'), dict) else None
        if not self._valid_id(ident):
            raise Reject('invalid_config')
        with self._strategy_writes:
            self._fence(epoch)
            if self._series_owns(ident):
                raise Reject('strategy_running')
            if tombstoned(self.root, ident):
                raise Reject('strategy_mismatch')
            if self._config is None or self._config.intent['id'] == ident:
                with self._strategies_lock:
                    exists = ident in self._additional
                if not exists:
                    return super().configure(config, epoch=epoch)
            if config.get('version') != 2:
                raise Reject('invalid_config')
            with self._strategies_lock:
                runtime = self._additional.get(ident)
                if runtime is None:
                    directory = self.root / STRATEGY_DIRECTORY
                    directory.mkdir(mode=0o700, exist_ok=True)
                    runtime = self._additional[ident] = self._new_runtime(directory / ident)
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
        series = self.points_series.snapshot()
        if series and strategy_id in (series['id'], series['strategy_id']) and series['running']:
            active = self.points_series.stop(strategy_id)
            with self._strategies_lock:
                runtime = self._additional.get(active)
            if runtime:
                runtime.stop()
            return self.status()
        runtime = self._runtime(strategy_id)
        if runtime is not self:
            with self._meta:
                self._epoch += 1
        LiveService.stop(runtime)
        return self.status()

    def stop(self, *, _timer=None):
        if _timer is None and hasattr(self, 'points_series'):
            active = self.points_series.stop()
            with self._strategies_lock:
                runtime = self._additional.get(active)
            if runtime and not runtime._closed:
                runtime.stop()
        return super().stop(_timer=_timer)

    def trade_history(self, strategy_id=None):
        if strategy_id is not None:
            with self._strategies_lock:
                runtime = self._additional.get(strategy_id, self)
            return LiveService.trade_history(runtime, strategy_id)
        rows, skipped = [], 0
        for runtime in self._runtimes():
            history = LiveService.trade_history(runtime)
            rows.extend(history['strategies'])
            skipped += history['skipped']
        return dict(strategies=sorted(rows, key=lambda row: row['closed_at'] or 0, reverse=True),
                    skipped=skipped)

    def position_funding(self, strategy_id=None):
        runtime = self if strategy_id is None else self._runtime(strategy_id)
        return LiveService.position_funding(runtime, strategy_id)

    def delete_trade_history(self, strategy_id, confirmed):
        with self._strategies_lock:
            runtime = self._additional.get(strategy_id, self)
        return LiveService.delete_trade_history(runtime, strategy_id, confirmed)

    def _change_connection(self, identity, epoch, authority_id, *, replacement=None):
        from dataclasses import asdict
        with self._strategy_writes:
            for runtime in self._runtimes():
                config = runtime._config
                if config and any(asdict(spec.identity) == identity for spec in config.specs):
                    raise Reject('connection_in_use')
            return super()._change_connection(identity, epoch, authority_id, replacement=replacement)

    def status(self, *, authority_id=None):
        result = super().status(authority_id=authority_id)
        runs = {}
        for runtime in self._runtimes():
            scope = result if runtime is self else runtime.status(authority_id=authority_id)
            for strategy in list(scope['strategies']):
                if points_mode(strategy['intent'].get('stepwise')) and hasattr(self, 'points_series'):
                    progress = self.points_series.card_progress(strategy['id'], [s['deployment'] for s in strategy['legs']])
                    if progress:
                        strategy['points_cycle'] = progress
                settings = runtime._root / 'restart-settings.json'
                if settings.is_file():
                    draft = json.loads(settings.read_bytes())
                    if draft['id'] == strategy['id']:
                        strategy['restart_settings'] = draft
                runs[strategy['id']] = {field: scope[field] for field in
                                        ('state', 'running', 'vaults', 'last_error', 'connections', 'fee_rate_caps')}
                if runtime is not self:
                    result['strategies'].append(strategy)
        result['strategy_runs'] = runs
        result['points_series'] = self.points_series.snapshot() if hasattr(self, 'points_series') else None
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
        if hasattr(self, 'points_series'):
            self.points_series.stop()
        for runtime in self._runtimes()[1:]:
            runtime.close()
        if getattr(getattr(self, 'points_series', None), 'thread', None):
            self.points_series.thread.join()
        super().close()
