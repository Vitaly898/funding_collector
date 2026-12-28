"""Estimate round-trip fees from scoped local evidence and count distinct candle cycles."""
from contextlib import closing
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
import json
import sqlite3
import time

from .domain import number
from .entry_cost_policy import SIDECAR, VERSION, config_digest
from .live_markets import EVEDEX, public_symbol
from .operation_history import STRATEGY_DIRECTORY
from .spread_analysis import INTERVAL_SECONDS
from .strategy_archive import read_private
from .trade_history import USD_CURRENCIES

UNKNOWN_FEE_PCT = Decimal('0.04')
SLIPPAGE_PCT = Decimal('0.02')
GRID = Decimal('0.001')


def _directories(root):
    runs = [root]
    parent = root / STRATEGY_DIRECTORY
    if parent.is_dir() and not parent.is_symlink():
        runs.extend(p for p in parent.iterdir() if p.is_dir() and not p.is_symlink())
    for run in runs:
        archives = run/'archives'
        yield run
        if not archives.is_symlink():
            yield from (p.parent for p in archives.glob('*/complete.json')
                        if not p.is_symlink() and not p.parent.is_symlink())


def _approved_rates(directory, config):
    approval = directory / SIDECAR
    if not approval.is_file():
        return
    saved = read_private(approval)
    if saved['version'] != VERSION or saved['config_digest'] != config_digest(config):
        return
    for n, (row, leg) in enumerate(zip(saved['sources'], config['legs'])):
        if (row['identity'] == leg['identity'] and row['symbol'] == leg['symbol']
                and row['asset_id'] == leg['asset_id'] and row['unit'] == 'bps'):
            for role in ('maker', 'taker'):
                yield n, role, number(row[role+'_fee_bps']) / 100, row['observed_at']


def _fill_rates(path, strategy_id, legs):
    if not path.is_file() or path.is_symlink() or path.parent.is_symlink():
        return
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro', uri=True, timeout=1)) as db:
        row = db.execute('SELECT data FROM tasks WHERE id=?', (strategy_id,)).fetchone()
    if row is None:
        return
    state = json.loads(row[0])
    for child in state.get('children', [state]):
        maker = child.get('maker', 0)
        for label, n in [('primary', maker), ('hedge', 1-maker)]:
            role = 'maker' if label == 'primary' and not child.get('market_close') else 'taker'
            # A normal EVEDEX limit can match immediately; the journal alone
            # does not prove a maker rate for these fills.
            if role == 'maker' and legs[n][0] == EVEDEX:
                continue
            for fill in child['fills'][label]:
                if (fill.get('fee') is None or fill.get('fee_currency') not in USD_CURRENCIES
                        or fill.get('executed_at') is None):
                    continue
                volume = number(fill['quantity'], True) * number(fill['price'], True)
                yield n, role, number(fill['fee']) * 100 / volume, float(number(fill['executed_at'], True))


def fee_estimate(root, legs):
    """Match account, deployment, instrument and liquidity role, including archived runs."""
    latest = {}
    now = time.time()
    for directory in _directories(root):
        try:
            config = read_private(directory/'config.json')
            keys = []
            for leg in config['legs']:
                venue = leg['identity']['deployment']
                keys.append((venue, leg['identity']['account'], public_symbol(venue, leg['symbol'])))
            if not any(key in legs for key in keys):
                continue
            strategy_id = config['intent']['id']
        except (OSError, ValueError, KeyError, TypeError):
            continue
        sources = [_approved_rates(directory, config)]
        sources.extend(_fill_rates(directory/folder/'orders.sqlite3', strategy_id, keys)
                       for folder in ('worker', 'exit-worker'))
        for source in sources:
            try:
                for n, role, pct, stamp in source:
                    key = (keys[n], role)
                    if now - 30 * 86400 <= stamp <= now and (key not in latest or stamp >= latest[key][0]):
                        latest[key] = (stamp, pct)
            except (OSError, sqlite3.Error, IndexError, KeyError, ValueError, TypeError):
                continue

    def rate(leg, role):
        return latest.get((legs[leg], role), (None, UNKNOWN_FEE_PCT))[1]

    entry_role = 'taker' if legs[0][0] == EVEDEX else 'maker'
    entry = rate(0, entry_role) + rate(1, 'taker')
    exit_cost = rate(0, 'taker') + rate(1, 'taker')
    if not any(venue == EVEDEX for venue, _, _ in legs):
        # Other pairs can choose either maker or, at the deadline, use two takers.
        exit_cost = max(entry, rate(0, 'taker') + rate(1, 'maker'), exit_cost)
    return dict(fees_pct=str(entry + exit_cost), reserve_pct=str(SLIPPAGE_PCT),
                rates=[{role: str(rate(n, role)) if (legs[n], role) in latest else None
                        for role in ('maker', 'taker')} for n in range(2)])


def _observed_cycles(points, entry, exit_level, window):
    opened = None
    starts = cycles = 0
    completed_days = set()
    for (prev_stamp, before), (stamp, spread) in zip(points, points[1:]):
        if stamp - prev_stamp != INTERVAL_SECONDS:
            opened = None
        elif opened is None and before < entry <= spread:
            opened = stamp
            starts += 1
        elif opened is not None and spread <= exit_level:
            cycles += 1
            completed_days.add(opened // 86400)
            opened = None
    if cycles >= 3 and len(completed_days) >= min(window, 2):
        return dict(cycles=cycles, starts=starts, days=len(completed_days), period_days=window)


def recommend_targets(points, days, estimate, now):
    """Prefer cost-covering cycles; use a recurring observed band when costs are wider."""
    width = max(GRID, (number(estimate['fees_pct']) + number(estimate['reserve_pct'])).quantize(GRID, rounding=ROUND_CEILING))
    if width >= 100:
        return dict(estimate, status='outside_target_range')
    result = dict(estimate, status='insufficient_history')
    end = int((now - 30) // INTERVAL_SECONDS) * INTERVAL_SECONDS
    for window in (28, 7, 1):
        if window > days:
            continue
        recent = [point for point in points if end - window * 86400 < point[0] <= end]
        if (len(recent) >= window * 86400 / INTERVAL_SECONDS / 2
                and now - recent[-1][0] <= 2 * INTERVAL_SECONDS):
            break
    else:
        return result
    points = recent
    values = sorted(Decimal(str(value)) for _, value in points)
    candidates = {Decimal(0)}
    for percentile in range(0, 101, 2):
        observed = values[(len(values)-1)*percentile//100]
        candidates.add(observed.quantize(GRID, rounding=ROUND_CEILING))
        candidates.add(observed.quantize(GRID, rounding=ROUND_FLOOR) - width)
    best = None
    for exit_level in sorted(candidates):
        entry_level = exit_level + width
        if not (-100 < exit_level < entry_level < 100 and values[0] <= exit_level and entry_level <= values[-1]):
            continue
        stats = _observed_cycles(points, float(entry_level), float(exit_level), window)
        if stats is None:
            continue
        rank = (stats['cycles'], stats['days'], stats['cycles']/stats['starts'], -abs(exit_level))
        if best is None or rank > best:
            best = rank
            result.update(status='ready', entry_pct=str(entry_level), exit_pct=str(exit_level), **stats)
    if best is not None:
        return result

    # Avoid isolated spikes: start with the central 60% of closes and narrow
    # the band only if there are too few complete returns. Round inward.
    result['status'] = 'no_cycles'
    for percentile in (20, 30, 40):
        exit_level = values[(len(values)-1)*percentile//100].quantize(GRID, rounding=ROUND_CEILING)
        entry_level = values[(len(values)-1)*(100-percentile)//100].quantize(GRID, rounding=ROUND_FLOOR)
        if not -100 < exit_level < entry_level < 100:
            continue
        stats = _observed_cycles(points, float(entry_level), float(exit_level), window)
        if stats is not None:
            result.update(status='ready', entry_pct=str(entry_level), exit_pct=str(exit_level), **stats)
            break
    return result
