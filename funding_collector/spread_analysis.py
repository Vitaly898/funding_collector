"""Return times from observed entry crossings in aligned closing spreads."""
from bisect import bisect_right
import math
from statistics import median

INTERVAL_SECONDS = 900
HORIZON_HOURS = 96


def analysis_parameters(period_days, history_entry_pct, history_exit_pct):
    if str(period_days) not in ('1', '7', '28'):
        raise ValueError('invalid history period')
    targets = []
    for raw in (history_entry_pct, history_exit_pct):
        if raw is None or isinstance(raw, bool):
            raise ValueError('missing spread target')
        value = float(raw)
        if not math.isfinite(value) or not -100 < value < 100:
            raise ValueError('invalid spread target')
        targets.append(value)
    return int(period_days), *targets


def analyze_spread(points, period_days, history_entry_pct, history_exit_pct, *, end=None):
    days, entry, exit_target = analysis_parameters(period_days, history_entry_pct, history_exit_pct)
    if end is None:
        end = points[-1][0] if points else 0
    points = [p for p in points if end - days * 86400 < p[0] <= end]
    typical = median(p[1] for p in points) if points else None
    times = [p[0] for p in points]
    to_median, to_exit = [], []
    complete = truncated = gapped = 0
    i = 1
    while i < len(points):
        start, value = points[i]
        previous, before = points[i - 1]
        if start - previous != INTERVAL_SECONDS or not before < entry <= value:
            i += 1
            continue

        deadline = start + HORIZON_HOURS * 3600
        stop = bisect_right(times, deadline, lo=i + 1)
        # Compare cohorts with the same full window, even for early successes.
        has_horizon = deadline <= end
        uninterrupted = stop - i - 1 == HORIZON_HOURS * 3600 // INTERVAL_SECONDS
        if not has_horizon:
            truncated += 1
        elif not uninterrupted:
            gapped += 1
        else:
            complete += 1
        at_median = at_exit = None
        j = i + 1
        while j < stop:
            stamp, spread = points[j]
            if stamp - times[j - 1] != INTERVAL_SECONDS:
                # The first touch in this gap is unknowable. Reserve the rest
                # of the window so a later candle cannot duplicate the episode.
                j = stop
                break
            if at_median is None and spread <= typical:
                at_median = stamp - start
            if at_exit is None and spread <= exit_target:
                at_exit = stamp - start
            j += 1
            if at_median is not None and at_exit is not None:
                break
        if has_horizon and uninterrupted:
            if at_median is not None:
                to_median.append(at_median)
            if at_exit is not None:
                to_exit.append(at_exit)
        i = j

    def returns(durations):
        return dict(returns=len(durations), median_seconds=median(durations) if durations else None)

    return dict(points=points, analysis=dict(
        period_days=days, horizon_hours=HORIZON_HOURS, step_seconds=INTERVAL_SECONDS,
        sample_size=len(points), median_pct=typical, episodes=complete + truncated + gapped,
        complete=complete, truncated=truncated, gapped=gapped,
        to_median=returns(to_median), to_exit=returns(to_exit)))
