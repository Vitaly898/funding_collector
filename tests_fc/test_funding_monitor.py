from decimal import Decimal as D
import time

import pytest

from funding_collector import funding_monitor as fm
from funding_collector.live_markets import ASTER, ENT, EXT, HL


START = 1_800_000_000
CORE = 'lighter-core-mainnet'
RH = 'lighter-rh-mainnet'


def pair(at, rate):
    return {'at': at, 'usd_per_base_hr': rate, 'bps_hr': rate,
            'reference_price': '100', 'legs': []}


def codes(row):
    return {reason['code'] for reason in row['warnings']}


def test_fixed_start_budget_quantity_and_threshold(tmp_path):
    monitor = fm.FundingMonitor(tmp_path, 'one', '10', launched_at=START)
    monitor.observe(pair(START, '1'), START, startup=True)
    monitor.observe(pair(START+60, '.7'), START+60)
    row = monitor.project(START+60, held_quantity='2')
    assert D(row['f4_start_usd']) == 960
    assert D(row['budget_usd']) == 288
    assert D(row['loss_threshold_usd']) == 96
    assert D(row['current_usd_hr']) == 7  # same reference quantity as at launch
    assert D(row['held_usd_hr']) == D('1.4')
    assert codes(row) == {'income_drop_30pct'}
    monitor.observe(pair(START+120, '-6'), START+120)
    row = monitor.project(START+120, held_quantity='2')
    assert codes(row) == {'negative_current'}  # exactly $96 over 8h
    row = monitor.project(START+120, held_quantity='3')
    assert codes(row) == {'negative_current', 'loss_8h'}
    assert D(row['loss_8h_usd']) == 144
    assert row['actions'] == ['start_exit', 'continue_holding', 'details']
    assert monitor.project(START+120, held_quantity='3', exiting=True)['actions'] == []
    assert monitor.project(START+300, held_quantity='3')['current_usd_hr'] is None


def test_hour_uses_bracketed_weighted_observations_and_excludes_gaps(tmp_path):
    monitor = fm.FundingMonitor(tmp_path, 'one', '1', launched_at=START)
    for delta in range(0, 3601, 60):
        monitor.observe(pair(START+delta, '1' if delta < 1200 else '-2'), START+delta,
                        startup=delta == 0)
    row = monitor.project(START+3600, held_quantity='1')
    assert D(row['average_1h_usd_hr']) == -1
    assert row['coverage_seconds'] == 3600 and 'negative_hour' in codes(row)
    monitor.observe(pair(START+3900, '-1'), START+3900)
    row = monitor.project(START+3900, held_quantity='1')
    assert row['coverage_seconds'] == 3300
    assert row['average_1h_usd_hr'] is None and 'negative_hour' not in codes(row)
    monitor.observe(pair(START+3960, None), START+3960)
    assert not codes(monitor.project(START+3960, held_quantity='1'))


def test_restart_or_failed_launch_observation_never_rebases(tmp_path):
    monitor = fm.FundingMonitor(tmp_path, 'one', '1', launched_at=START)
    monitor.observe(pair(START, None), START, startup=True)
    restored = fm.FundingMonitor(tmp_path, 'one', '1')
    restored.observe(pair(START+60, '10'), START+60)
    row = restored.project(START+60, held_quantity='1')
    assert row['start_usd_hr'] is None and row['budget_usd'] is None
    assert row['current_usd_hr'] == '10'
    assert row['launched_at'] == START
    legacy = fm.FundingMonitor(tmp_path/'legacy', 'old', '1')
    legacy.observe(pair(START, '2'), START)
    assert legacy.project(START, held_quantity='1')['start_usd_hr'] is None


def test_venue_scoped_estimates_different_symbols_and_intervals():
    from funding_collector.aster import local_market_id
    def read(url, payload=None):
        if url.endswith('premiumIndex?symbol=AAAUSDT'):
            return dict(symbol='AAAUSDT', markPrice='100', lastFundingRate='.004', time=START*1000), START
        if url.endswith('fundingInfo?symbol=AAAUSDT'):
            return [dict(symbol='AAAUSDT', fundingIntervalHours=4)], START
        assert url.endswith('info/markets?market=BBB-USD')
        from tests_fc.test_extended_private_worker import sdk_market
        row = sdk_market()
        row.update(name='BBB-USD', assetName='BBB')
        row['marketStats'].update(fundingRate='0.002', markPrice='200', nextFundingRate=(START+3600)*1000)
        return {'status': 'OK', 'data': [row]}, START
    reader = fm.PublicFundingRates(read=read, clock=lambda: START)
    row = reader.pair(ASTER, EXT, 'AAAUSDT', 'BBB-USD', primary_asset_id=str(local_market_id('AAAUSDT')))
    assert D(row['bps_hr']) == 10 and D(row['usd_per_base_hr']) == D('.3')
    assert D(row['reference_price']) == 200 and row['at'] == START
    assert [leg['interval_hours'] for leg in row['legs']] == ['4', '1']
    assert D(reader.pair(ASTER, EXT, 'AAAUSDT', 'BBB-USD', 'sell')['usd_per_base_hr']) == D('-.3')
    assert reader.pair(ASTER, EXT, 'AAAUSDT', 'BBB-USD', primary_asset_id='4')['bps_hr'] is None


def test_stale_exchange_estimate_with_fresh_http_receipt_is_not_current():
    from tests_fc.test_extended_private_worker import sdk_market
    raw = sdk_market()
    raw['marketStats'].update(fundingRate='.01', markPrice='100', nextFundingRate=(START-300)*1000)
    def read(url, payload=None):
        if 'extended' in url:
            return dict(status='OK', data=[raw]), START
        return [dict(universe=[dict(name='ETH')]), [dict(funding='.003', oraclePx='12')]], START
    reader = fm.PublicFundingRates(read=read, clock=lambda: START)
    assert reader.pair(HL, EXT, 'ETH', raw['name'])['usd_per_base_hr'] is None


@pytest.mark.parametrize('deployment', [CORE, RH])
@pytest.mark.parametrize('hypercore,symbol,asset_id', [(HL, 'DOG', 0), (ENT, 'io:DOG', 110000)])
def test_current_hypercore_and_lighter_units_and_scope(deployment, hypercore, symbol, asset_id):
    def read(url, payload=None):
        if payload['type'] == 'perpDexs':
            return [None, dict(name='io')], START
        assert payload == dict(type='metaAndAssetCtxs', dex='io' if hypercore == ENT else '')
        return [dict(universe=[dict(name=symbol)]), [dict(funding='.0003', oraclePx='12')]], START
    def stats(dep, market_id):
        assert (dep, market_id) == (deployment, 4)
        return dict(market_id=4, symbol='CAT', index_price='10', current_funding_rate='.02',
                    funding_rate='99'), START
    reader = fm.PublicFundingRates(read=read, lighter_stats=stats, clock=lambda: START)
    row = reader.pair(deployment, hypercore, 'CAT', symbol, primary_asset_id=4, hedge_asset_id=asset_id)
    assert D(row['bps_hr']) == 1
    assert D(row['usd_per_base_hr']) == D('.0016')
    assert reader.pair(deployment, hypercore, 'MOUSE', symbol, primary_asset_id=4)['bps_hr'] is None


def test_quote_has_scoped_rate_with_the_quote_sizing_denominator(tmp_path, monkeypatch):
    from contextlib import closing
    from funding_collector.live_markets import MarketDirectory
    from funding_collector.live_web_service import LiveService

    def rate(**scope):
        assert scope == dict(primary=CORE, hedge=HL, primary_symbol='CAT', hedge_symbol='DOG',
                             side='sell', primary_asset_id=4, hedge_asset_id=0)
        return pair(START, '.1')

    monkeypatch.setattr(MarketDirectory, 'quote', lambda *_a, **_kw: dict(legs=[
        dict(asset_id=4, reference='200'), dict(asset_id=0, reference='100')]))
    with closing(LiveService(tmp_path/'private', public_reader=lambda *_: None, funding_reader=rate)) as service:
        row = service.quote(CORE, HL, 'CAT', 'DOG', 'sell', '0', '50')
        assert D(row['funding_net_bps_hr']) == 5
        assert row['funding_observed_at'] == START
    with closing(LiveService(tmp_path/'private', public_reader=lambda *_: None)) as offline:
        assert offline.quote(CORE, HL, 'CAT', 'DOG', 'sell', '0', '50')['funding_net_bps_hr'] is None


def test_confirmed_fill_fees_visible_during_build_and_optional(tmp_path):
    from funding_collector.live_web_service import strategy_analytics
    from funding_collector.stepwise import INDEPENDENT
    state = dict(status='WAITING', intent=dict(side='sell', stepwise=dict(mode=INDEPENDENT)), fills={
        'primary': [dict(id='1', quantity='1', price='20', fee='.5', fee_currency='USDC')],
        'hedge': [dict(id='2', quantity='1', price='20')]})
    row = strategy_analytics(state)
    assert row['primary']['fees_by_currency'] == {'USDC': '0.5'}
    assert row['hedge']['fees_by_currency'] is None


@pytest.mark.parametrize('startup_rate', ['1', None])
def test_real_launch_then_unattended_holding_and_restart(tmp_path, monkeypatch, startup_rate):
    from contextlib import closing
    from threading import Event
    from funding_collector.live_web_service import LiveService
    from tests_fc.test_live_strategies import FillingSigner, sample, snapshot, strategy
    from tests_fc.test_live_web_service import wait_for
    from tests_fc.test_supervised import KEYS, PASSWORD

    def books(spec):
        market, book, meta = snapshot(spec)
        if spec.stepwise['role'] == 'hedge':
            book = sample('102', '102.02')[1]
        return market, book, meta

    sampled = Event()
    reads = []
    def rate(**scope):
        assert scope['primary_symbol'] == scope['hedge_symbol'] == 'ETH'
        reads.append(time.time())
        if len(reads) == 1 and startup_rate is None:
            raise OSError('synthetic outage')
        if len(reads) > 1:
            sampled.set()
        return pair(time.time(), startup_rate if len(reads) == 1 else '-2')

    monkeypatch.setattr(fm, 'POLL_SECONDS', .3)
    root = tmp_path/'root'
    options = dict(public_reader=books, session_factory=FillingSigner, funding_reader=rate,
                   settlement_reader=lambda *args, **kwargs: '1.23')
    with closing(LiveService(root, **options)) as service:
        service.configure(strategy('pair', 'ETH'))
        for n, key in enumerate(KEYS):
            service.setup(n, key, PASSWORD)
        service.check([PASSWORD]*2)
        assert not reads
        service.start([PASSWORD]*2, 'ARM EXACT SCOPED ORDERS')
        wait_for(lambda: not service.status()['running'])
        assert service.status()['state']['status'] == 'COMPLETED_CONFIRMED'
        # Worker finished and there are no UI reads during the next sample.
        sampled.clear()
        assert sampled.wait(3)
        wait_for(lambda: 'negative_current' in codes(service.status()['state']['funding_monitor']))
        monitor = service.status()['state']['funding_monitor']
        assert monitor['fees_complete'] and D(monitor['paid_fees_usd']) == D('.02')
        assert service.position_funding()['funding_usdc'] == '1.23'
        start = monitor['start_usd_hr']
        if startup_rate is None:
            assert start is None
        else:
            assert D(start) == D('.5')
    with closing(LiveService(root, **options)) as service:
        sampled.clear()
        assert sampled.wait(3)
        monitor = service.status()['state']['funding_monitor']
        assert monitor['start_usd_hr'] == start
        assert D(monitor['current_usd_hr']) == -1
        assert not service.status()['trading_enabled']


def test_all_confirmed_fees_and_rebates_counted_only_once():
    state = dict(fees_by_currency={'USD': '99'}, fills={
        'primary': [dict(fee='-.1', fee_currency='USDC')], 'hedge': [dict(fee='1', fee_currency='USD')]},
        exit=dict(fees_by_currency={'USDT': '99'}, fills={
            'primary': [dict(fee='1', fee_currency='USDT')], 'hedge': [dict(fee=None)]}))
    row = fm.paid_fees(state)
    assert row == dict(paid_fees_known_usd='1.9', fees_complete=False, paid_fees_usd=None)
    state['exit']['fills']['hedge'][0].update(fee='.1', fee_currency='USDC')
    assert D(fm.paid_fees(state)['paid_fees_usd']) == 2


def test_read_only_sample_is_not_evidence_of_an_order(tmp_path):
    import sqlite3
    from funding_collector.strategy_archive import has_execution_evidence
    worker = tmp_path/'worker'
    worker.mkdir()
    with sqlite3.connect(worker/'orders.sqlite3') as db:
        db.execute('CREATE TABLE tasks (id TEXT PRIMARY KEY, data TEXT)')
    monitor = fm.FundingMonitor(worker, 'one', '1', launched_at=START)
    monitor.observe(pair(START, '1'), START, startup=True)
    assert not has_execution_evidence(tmp_path)
