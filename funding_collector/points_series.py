"""One finite, explicitly launched series. Each round trip owns its ordinary strategy journals."""
from contextlib import closing
from copy import deepcopy
import hashlib
import json
import random
import sqlite3
import tempfile
import threading
import time
from pathlib import Path

from .domain import Reject
from .stepwise import points_mode
from .supervised import load_config


def _cycle_prefix(series_id):
    return 'points-' + hashlib.sha256(series_id.encode()).hexdigest()[:32]

def cycle_id(series_id, cycle):
    return f'{_cycle_prefix(series_id)}-{cycle}'


def validate_series(configs, schedule):
    fields = {'cycles', 'hold_min', 'hold_max', 'pause_min', 'pause_max'}
    if (not isinstance(schedule, dict) or set(schedule) != fields
            or any(type(v) is not int for v in schedule.values())
            or not 1 <= schedule['cycles'] <= 1000
            or not 1 <= schedule['hold_min'] <= schedule['hold_max'] <= 1440
            or not 0 <= schedule['pause_min'] <= schedule['pause_max'] <= 1440):
        raise Reject('invalid_points_schedule')
    if not isinstance(configs, list) or not 1 <= len(configs) <= 5:
        raise Reject('invalid_points_schedule')
    routes = set()
    accounts = None
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder)/'config.json'
        for raw in configs:
            path.write_text(json.dumps(raw, allow_nan=False))
            parsed = load_config(path, Path(folder))
            if not points_mode(parsed.intent.get('stepwise')):
                raise Reject('invalid_points_schedule')
            pair = tuple(s.identity for s in parsed.specs)
            if any(identity.deployment == 'evedex-arbitrum-one' for identity in pair):
                raise Reject('exit_adapter_unsupported')
            route = tuple(s.asset_id for s in parsed.specs)
            if (accounts is not None and pair != accounts) or route in routes:
                raise Reject('invalid_points_schedule')
            routes.add(route)
            accounts = pair


class PointsSeries:
    def __init__(self, root):
        self.lock = threading.RLock()
        self.path = root/'points-series.sqlite3'
        self.state = None
        self._by_prefix = {}
        self.cancel = threading.Event()
        self.thread = None
        if self.path.exists():
            with closing(sqlite3.connect(self.path)) as db:
                for (raw,) in db.execute('SELECT state FROM series ORDER BY rowid'):
                    self.state = json.loads(raw)
                    self._by_prefix[_cycle_prefix(self.state['id'])] = self.state
            if self.state and self.state['running']:
                self._update(running=False, phase='STOPPED', deadline=None)

    def snapshot(self):
        with self.lock:
            if self.state is not None:
                return deepcopy({key: value for key, value in self.state.items() if key != 'holds'})

    def contains_series(self, ident):
        with self.lock:
            return _cycle_prefix(ident) in self._by_prefix or (self.state or {}).get('id') == ident

    def started_cycles(self, ident):
        """None distinguishes a manual run from an automatic series with no cycles yet."""
        with self.lock:
            series = self._by_prefix.get(_cycle_prefix(ident))
            if series is None and (self.state or {}).get('id') == ident:
                series = self.state
            if series is not None:
                return [cycle_id(ident, n) for n in range(1, series['cycle'] + 1)]

    def card_progress(self, strategy_id, deployments=()):
        prefix, _, suffix = strategy_id.rpartition('-')
        with self.lock:
            series = self._by_prefix.get(prefix)
            if not series or not suffix.isascii() or not suffix.isdecimal():
                return None
            cycle = int(suffix)
            if not 1 <= cycle <= series['cycle'] or str(cycle) != suffix:
                return None
            schedule = series['schedule']
            started, seconds = series.get('holds', {}).get(suffix, (None, None))
            from .live_markets import public_symbol
            pairs = [[dict(symbol=public_symbol(venue, symbols[n]),
                           asset_id=series['assets'][i][n] if 'assets' in series else None)
                      for n, venue in enumerate(deployments)] for i, symbols in enumerate(series['pairs'])]
            return dict(cycle=cycle, total=schedule['cycles'], hold_min=schedule['hold_min'],
                        hold_max=schedule['hold_max'], hold_started_at=started, hold_seconds=seconds,
                        series_id=series['id'], latest_cycle=series['cycle'], schedule=dict(schedule), pairs=pairs)

    def _update(self, **changes):
        with self.lock:
            state = dict(self.state, **changes)
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute('UPDATE series SET state=? WHERE id=?', (json.dumps(state), state['id']))
            self.state = state
            self._by_prefix[_cycle_prefix(state['id'])] = state

    def start(self, ident, configs, schedule, execute):
        with self.lock:
            if self.thread and self.thread.is_alive():
                raise Reject('strategy_running')
            state = dict(id=ident, running=True, phase='STARTING', cycle=0, strategy_id=None,
                         deadline=None, schedule=schedule, pairs=[[s['symbol'] for s in c['legs']] for c in configs])
            state['assets'] = [[str(s['asset_id']) for s in c['legs']] for c in configs]
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute('CREATE TABLE IF NOT EXISTS series(id TEXT PRIMARY KEY, state TEXT NOT NULL)')
                try:
                    db.execute('INSERT INTO series VALUES(?,?)', (ident, json.dumps(state)))
                except sqlite3.IntegrityError:
                    raise Reject('strategy_mismatch') from None
            self.state = state
            self.cancel = threading.Event()
            self.thread = threading.Thread(target=self._run, args=(configs, execute), daemon=True, name='points-series')
            try:
                self.thread.start()
            except RuntimeError:
                self._update(running=False, phase='ATTENTION')
                raise

    def _wait(self, phase, lo, hi):
        seconds = random.randint(lo * 60, hi * 60)
        start = time.time()
        deadline = start + seconds
        changes = dict(phase=phase, deadline=deadline)
        if phase == 'HOLDING':
            holds = dict(self.state.get('holds', {}))
            holds[str(self.state['cycle'])] = (start, seconds)
            changes['holds'] = holds
        self._update(**changes)
        if self.cancel.wait(max(0, deadline - time.time())):
            raise Reject('series_stopped')

    def _run(self, configs, execute):
        schedule = self.state['schedule']
        phase = 'DONE'
        failure = {}
        try:
            for n in range(schedule['cycles']):
                if self.cancel.is_set():
                    break
                index = n % len(configs)
                config = deepcopy(configs[index])
                ident = config['intent']['id'] = cycle_id(self.state['id'], n+1)
                self._update(cycle=n+1, pair=index, strategy_id=ident, phase='OPENING', deadline=None)
                execute(config, False, self.cancel)
                self._wait('HOLDING', schedule['hold_min'], schedule['hold_max'])
                self._update(phase='CLOSING', deadline=None)
                execute(config, True, self.cancel)
                if n+1 < schedule['cycles']:
                    self._wait('PAUSE', schedule['pause_min'], schedule['pause_max'])
        except Exception as error:
            phase = 'ATTENTION'
            if isinstance(error, Reject) and error.args == ('lighter_nonce_conflict',):
                failure['reason'] = 'lighter_nonce_conflict'
        finally:
            self._update(running=False, deadline=None, phase='STOPPED' if self.cancel.is_set() else phase, **failure)

    def stop(self, ident=None):
        with self.lock:
            if not self.state or not self.state['running'] or (
                    ident is not None and ident not in (self.state['id'], self.state['strategy_id'])):
                return None
            self.cancel.set()
            return self.state['strategy_id']
