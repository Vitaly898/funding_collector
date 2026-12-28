from urllib.parse import urlencode

import pytest

from funding_collector import spread_history
from funding_collector.spread_analysis import analyze_spread
from tests_fc.test_live_web_http import login, request, server


STEP = 900
DAY = 96


def points(values):
    return [[(n + 1) * STEP, value] for n, value in enumerate(values)]


def test_first_returns_and_equal_horizon_denominators():
    values = [0.1] * (10 * DAY)
    values[1:6] = [0.2, 0.3, 0.1, 0.25, 0]
    values[6:9] = [0.1, 0.25, 0.1]  # Median returns; exit never reached.
    values[-3:] = [0.2, 0.1, 0]  # Both hits, but too close to end for the 96h cohort.
    result = analyze_spread(points(values), 28, 0.2, 0)
    stats = result['analysis']
    assert stats['median_pct'] == 0.1
    assert (stats['period_days'], stats['horizon_hours'], stats['step_seconds']) == (28, 96, STEP)
    assert stats['sample_size'] == len(values)
    assert stats['episodes'] == 3
    assert (stats['complete'], stats['truncated'], stats['gapped']) == (2, 1, 0)
    assert stats['to_median'] == {'returns': 2, 'median_seconds': 1.5 * STEP}
    assert stats['to_exit'] == {'returns': 1, 'median_seconds': 4 * STEP}


def test_gaps_do_not_invent_entries_or_returns():
    series = points([0.1, 0.2, 0.3, 0.1, 0, *([0.1] * 400)])
    del series[2]
    stats = analyze_spread(series, 7, 0.2, 0)['analysis']
    assert (stats['episodes'], stats['complete'], stats['gapped']) == (1, 0, 1)
    assert stats['to_exit'] == {'returns': 0, 'median_seconds': None}
    del series[0]  # Starts at the threshold; no observed crossing from below.
    assert analyze_spread(series, 7, 0.2, 0)['analysis']['episodes'] == 0


def test_period_changes_plotted_sample_and_median():
    series = points([-1] * DAY + [2] * DAY)
    assert analyze_spread(series, 1, 2, 0)['points'] == series[-DAY:]
    assert analyze_spread(series, 1, 2, 0)['analysis']['median_pct'] == 2
    assert analyze_spread(series, 7, 2, 0)['analysis']['median_pct'] == 0.5
    assert analyze_spread([], 1, 2, 0)['analysis']['median_pct'] is None


@pytest.mark.parametrize('period,entry,exit_', [
    (2, 1, 0), (7, 'nan', 0), (28, 0, -100), (7, 100, 0), (7, '', 0)])
def test_invalid_query(period, entry, exit_):
    with pytest.raises(ValueError):
        analyze_spread([], period, entry, exit_)


def test_optional_history_http_params_use_exact_crossing_and_cached_candles(server, monkeypatch, tmp_path):
    calls = []

    def candles(directory, venue, symbol, start, end):
        calls.append((symbol,(end-start)//86400))
        closes = ['100', '100', '100'] if symbol == 'LONG' else ['100', '100.30', '100']
        return [((end - i * STEP) * 1000, value) for i, value in zip([3, 2, 1], closes)]

    monkeypatch.setattr(spread_history, '_candles', candles)
    history = spread_history.CandleHistory(tmp_path)
    server.service.spread_history = history.spread
    server.sessions.ttl = 30
    scope = dict(primary=spread_history.HL, hedge='lighter-core-mainnet',
                 primary_symbol='LONG', hedge_symbol='SHORT', side='buy')
    url = '/api/live/spread-history?'
    cookie, _ = login(server)
    options = dict(scope, period_days='7', history_entry_pct='0.3', history_exit_pct='0')
    try:
        status, _, data = request(server, url + urlencode(options), cookie=cookie)
        assert status == 200 and data['analysis']['truncated'] == 1
        assert data['points'][1][1] == 0.3
        assert sorted(calls) == [('LONG',7), ('SHORT',7)]
        assert request(server, url + urlencode(dict(options, side='sell')), cookie=cookie)[0] == 200
        assert len(calls) == 2
        assert request(server, url + urlencode(dict(options, period_days='1')), cookie=cookie)[0] == 200
        status, _, data = request(server, url + urlencode(scope), cookie=cookie)
        assert status == 200 and set(data) == {'source', 'points'}
        assert sorted(calls) == [(symbol,days) for symbol in ('LONG','SHORT') for days in (1,7,28)]
        assert request(server, url + urlencode(dict(scope, period_days=7)), cookie=cookie)[0] == 400
    finally:
        history.close()
