import math
from contextlib import closing
from threading import Thread

import pytest

from funding_collector.convergence import HOUR, HORIZON, WINDOW, latest_signal, target_reached
from funding_collector.live_strategies import StrategyService
from funding_collector.live_web import make_server
from funding_collector.web_auth import initialize_owner
from tests_fc.test_live_web_http import login, request


def test_hourly_pair_reads_selected_venue_and_only_aligned_closed_bars(monkeypatch):
    from funding_collector import convergence
    reads = []
    def candles(directory, venue, symbol, start, end, *, seconds, asset_id):
        assert venue=='lighter-rh-mainnet' and seconds==HOUR
        reads.append((symbol, asset_id))
        return [(t*1000, str(asset_id)) for t in range(start, end, seconds)] + [(end*1000, '9999')]
    monkeypatch.setattr(convergence, '_candles', candles)
    config=dict(identity=dict(deployment='lighter-rh-mainnet'),
                legs=[dict(symbol='AAA',asset_id=2),dict(symbol='BBB',asset_id=4)])
    assert convergence.hourly_spreads(config, 200*HOUR, count=3)==pytest.approx([math.log(.5)]*3)
    assert sorted(reads)==[('AAA', 2), ('BBB', 4)]


@pytest.mark.parametrize('ratio,side', [(1.02, 1), (.98, -1)])
def test_closed_hour_signal_and_frozen_target(ratio, side):
    baseline = [0.] * (WINDOW + 1)
    end = 200 * HOUR
    prices = baseline + [math.log(ratio)]
    signal = latest_signal(prices, end)
    assert signal == dict(side=side, target=1., center=0., at=end, deadline=end+HORIZON)
    assert latest_signal(prices + [math.log(ratio)], end+HOUR) is None
    assert latest_signal(baseline + [math.log(1.005)], end) is None
    assert not target_reached(signal, prices, end)
    assert target_reached(signal, prices + [0.], end+HOUR)


def test_single_account_form_api_and_restore(tmp_path, monkeypatch):
    venue = 'aster-mainnet'
    symbols = [dict(symbol=s, asset_id=str(2**90+i)) for i, s in enumerate(('ETHUSDT', 'BTCUSDT'))]
    initialize_owner(tmp_path, 'synthetic-owner-password')
    server = make_server(tmp_path, port=0)
    service = server.service
    thread = Thread(target=server.serve_forever)
    thread.start()
    try:
        catalog = service.prepare(None, venue, '0x'+'11'*20, None, '02'*32,
                                  'synthetic-test-password')['connection_catalog']
        identity, = catalog
        read = []

        def markets(deployment):
            read.append(deployment)
            return dict(deployment=venue, markets=[dict(leg, supported=True) for leg in symbols])

        monkeypatch.setattr(service, 'venue_markets', markets)
        config = dict(identity=identity, legs=symbols, notional_usd='1000', leverage=3)
        route = '/api/live/save-convergence'
        body = dict(config=config, revision=0)
        assert request(server, route, 'POST', body)[0] == 401
        cookie, csrf = login(server)
        assert request(server, route, 'POST', body, cookie)[0] == 403
        code, _, status = request(server, route, 'POST', body, cookie, csrf)
        assert code == 200 and status['convergence_draft'] == dict(config=config, revision=1)
        assert not status['strategies'] and not status['trading_enabled']
        assert read == [venue]
        assert request(server, route, 'POST', body, cookie, csrf)[0] == 409
        for legs in ([symbols[0], symbols[0]], [symbols[0], dict(symbols[1], asset_id='999')]):
            invalid = dict(config=dict(config, legs=legs), revision=1)
            assert request(server, route, 'POST', invalid, cookie, csrf)[0] == 409
        for change in (dict(leverage=0), dict(leverage=1.5), dict(notional_usd=None), dict(side='buy')):
            invalid = dict(config=dict(config, **change), revision=1)
            assert request(server, route, 'POST', invalid, cookie, csrf)[0] == 409
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
    with closing(StrategyService(tmp_path)) as restored:
        assert restored.status()['convergence_draft'] == status['convergence_draft']
