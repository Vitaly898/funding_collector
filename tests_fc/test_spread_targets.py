import json
import sqlite3
import time
from decimal import Decimal as D

from funding_collector.entry_cost_policy import SIDECAR, VERSION, config_digest
from funding_collector.spread_targets import fee_estimate, recommend_targets
from funding_collector.strategy_archive import write_private


LEGS = [('lighter-core-mainnet', '1', 'STABLE'), ('hyperliquid-mainnet-native', 'trader', 'STABLE')]


def test_archived_fees_match_accounts_instruments_and_execution_roles(tmp_path):
    directory = tmp_path/'archives'/('a'*32)
    directory.mkdir(parents=True)
    write_private(directory/'complete.json', {'complete': True})
    legs = [dict(identity=dict(deployment=venue, account=account), symbol=symbol, asset_id=n)
            for n, (venue, account, symbol) in enumerate(LEGS)]
    config = dict(intent=dict(id='test'), legs=legs)
    write_private(directory/'config.json', config)
    stamp = time.time() - 10
    sources = [dict(legs[0], unit='bps', maker_fee_bps='.4', taker_fee_bps='4.4', observed_at=stamp)]
    write_private(directory/SIDECAR, dict(version=VERSION, config_digest=config_digest(config), sources=sources))
    # On this exit leg 1 was the maker and leg 0 the taker.
    def fill(fee, at):
        return dict(fee=fee, executed_at=at, quantity='1', price='100', fee_currency='USDC')
    child = dict(maker=1, fills=dict(primary=[fill('0', stamp)], hedge=[fill('.06', stamp+1)]))
    stale = dict(maker=0, fills=dict(primary=[], hedge=[fill('.99', stamp-31*86400)]))
    (directory/'exit-worker').mkdir()
    with sqlite3.connect(directory/'exit-worker'/'orders.sqlite3') as db:
        db.execute('create table tasks (id text, data text)')
        db.execute('insert into tasks values (?,?)', ('test', json.dumps(dict(children=[child, stale]))))
    result = fee_estimate(tmp_path, LEGS)
    assert result['rates'] == [dict(maker='0.004', taker='0.06'), dict(maker='0', taker=None)]
    assert D(result['fees_pct']) == D('.144')  # .004 + .04 on entry, .06 + .04 on exit
    other_scope = [(LEGS[0][0], 'another-account', 'STABLE'), (LEGS[1][0], 'trader', 'ETH')]
    unknown = fee_estimate(tmp_path, other_scope)
    assert D(unknown['fees_pct']) == D('.16') and D(unknown['reserve_pct']) == D('.02')


def test_recommendation_counts_complete_nonoverlapping_cycles(tmp_path):
    fees = fee_estimate(tmp_path, LEGS)
    end = 1_800_000_000
    values = [.05, .24, .24, .24] * 24
    points = [[end - (95-i)*900, value] for i, value in enumerate(values)]
    result = recommend_targets(points, 1, fees, end+31)
    assert result['status'] == 'ready'
    assert (D(result['entry_pct']), D(result['exit_pct'])) == (D('.23'), D('.05'))
    assert (result['cycles'], result['starts']) == (23, 24)
    assert recommend_targets(points, 28, fees, end+31) == result
    assert result['period_days'] == 1
    # Remove the last high before each exit. An earlier open cannot cross that gap.
    broken = [point for i, point in enumerate(points) if i % 4 != 3]
    for history, now, status in [(broken, end+31, 'no_cycles'), (points, end+3600, 'insufficient_history'),
                                 ([], end+31, 'insufficient_history')]:
        fallback = recommend_targets(history, 1, fees, now)
        assert fallback['status'] == status
    assert {'entry_pct','exit_pct','cycles'}.isdisjoint(fallback)


def test_evedex_limit_estimate_allows_for_taker_on_entry_and_market_exit(tmp_path):
    legs=[('evedex-arbitrum-one','trader','BTCUSD'), ('lighter-rh-mainnet','1','BTC')]
    rows=[dict(identity=dict(deployment=venue,account=account),symbol='BTC',asset_id=n)
          for n,(venue,account,_) in enumerate(legs)]
    config=dict(intent=dict(id='btc'),legs=rows)
    write_private(tmp_path/'config.json',config)
    write_private(tmp_path/SIDECAR,dict(version=VERSION,config_digest=config_digest(config),
        sources=[dict(row,unit='bps',maker_fee_bps='1',taker_fee_bps='6',observed_at=time.time()) for row in rows]))
    result=fee_estimate(tmp_path,legs)
    assert result['rates'][0]['taker']=='0.06'
    assert D(result['fees_pct'])==D('.24')


def test_narrow_spread_uses_recurring_market_levels_not_assumed_fees(tmp_path):
    fees = fee_estimate(tmp_path, LEGS)
    end = 1_800_000_000
    for offset in [D('0'), D('-.04')]:
        values = [float(D(v)+offset) for v in ['-.0124','.0183','-.003']*32]
        points = [[end-(95-i)*900,v] for i,v in enumerate(values)]
        result = recommend_targets(points, 1, fees, end+31)
        assert result['status'] == 'ready' and result['cycles'] == 31
        assert D(result['entry_pct']) == offset+D('.018')
        assert D(result['exit_pct']) == offset-D('.012')
