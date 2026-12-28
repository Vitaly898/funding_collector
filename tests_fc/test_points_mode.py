import asyncio
from decimal import Decimal

import pytest

from funding_collector import stepwise
from funding_collector.domain import Reject
from tests_fc.test_mvp_hedge_completion import Entry, TIMED
from tests_fc.test_mvp_exit_lifecycle import Exit
from tests_fc.test_stepwise_entry import sample


@pytest.mark.parametrize('closing', [False, True])
@pytest.mark.parametrize('side', ['buy', 'sell'])
def test_unfavorable_books_passive_first_leg_then_exact_confirmed_hedge(tmp_path, closing, side):
    policy = dict(TIMED, pricing_rule=stepwise.POINTS)
    if closing:
        run = Exit(tmp_path, side=side)
        run.intent['stepwise']['pricing_rule'] = stepwise.POINTS
        first, second = run.legs
        maker, taker = run.exchanges
        for leg in run.legs:
            leg.spec.stepwise = dict(policy=run.intent['stepwise'], exit_spread=None)
    else:
        run = Entry(tmp_path, policy)
        run.intent['side'] = side
        first, second = run.p, run.h
        maker, taker = run.maker, run.hedges
    prices = ('80', '81') if side == 'buy' else ('120', '121')
    second.sample = sample(*prices, depth='.01', asset=2)
    def tick(worker):
        return asyncio.run(worker.tick(run.intent['id']))

    with run.worker() as worker:
        assert tick(worker)['status'] == 'WAITING'  # insufficient hedge liquidity
        second.sample = sample(*prices, asset=2)
        tick(worker)
        order, = first.calls
        assert order.side == side and order.kind == 'LIMIT' and order.reduce_only == closing
        book = first.sample[1]
        assert order.price == book.sides['bids' if side == 'buy' else 'asks'][0][0]
        maker.record(order, 'open')
        tick(worker)
        assert not maker.cancels and not second.calls
        maker.record(order, 'partially_filled', '.03')
        tick(worker)
        assert maker.cancels == [order.client_id] and not second.calls
    with run.worker() as worker:
        maker.record(order, 'canceled', '.03', '.02')
        assert tick(worker)['phase'] == 'HEDGE_PENDING'
        hedge, = second.calls
        assert hedge.side != side and hedge.kind == 'MARKET' and hedge.reduce_only == closing
        assert hedge.quantity == Decimal('.05')
        taker.record(hedge, 'expired', '.03')
        tick(worker)
        residual = second.calls[1]
        assert residual.quantity == Decimal('.02')
        taker.record(residual, 'filled', '.02')
        assert tick(worker)['phase'] == 'BASELINE'
        assert first.calls == [order]


def test_points_cannot_mix_with_spread_terms():
    with pytest.raises(Reject):
        stepwise.validate_policy(dict(TIMED, pricing_rule=stepwise.POINTS, entry_target_bps='1'))


@pytest.mark.parametrize('stop_at', [None, 'OPENING', 'CLOSING'])
def test_round_robin_only_after_completed_close(tmp_path, monkeypatch, stop_at):
    from funding_collector.points_series import PointsSeries
    series = PointsSeries(tmp_path)
    coins = ['ETH', 'BTC', 'SOL', 'XRP', 'ADA']
    configs = [dict(intent={}, legs=[dict(symbol=s, asset_id=i)]*2) for i, s in enumerate(coins)]
    schedule = dict(cycles=6, hold_min=1, hold_max=2, pause_min=3, pause_max=4)
    events = []
    def execute(config, closing, cancel):
        phase = 'CLOSING' if closing else 'OPENING'
        events.append((phase, config['legs'][0]['symbol']))
        if phase == stop_at:
            raise Reject('lighter_nonce_conflict' if phase == 'OPENING' else 'incomplete')
    monkeypatch.setattr(series, '_wait', lambda phase, lo, hi: events.append((phase, lo, hi)))
    series.start('rotation', configs, schedule, execute)
    series.thread.join(5)
    if stop_at:
        assert series.snapshot()['phase'] == 'ATTENTION'
        assert series.snapshot().get('reason') == ('lighter_nonce_conflict' if stop_at=='OPENING' else None)
        assert len(events) == (1 if stop_at == 'OPENING' else 3)
    else:
        expected = []
        for coin in [*coins, coins[0]]:
            expected.extend([('OPENING', coin), ('HOLDING', 1, 2), ('CLOSING', coin), ('PAUSE', 3, 4)])
        assert events == expected[:-1]
        assert series.snapshot()['phase'] == 'DONE'
    assert PointsSeries(tmp_path).snapshot() == series.snapshot()
    with pytest.raises(Reject):
        series.start('rotation', configs, schedule, execute)


def test_stop_interrupts_random_hold_without_authorizing_close_or_next_entry(tmp_path, monkeypatch):
    from threading import Event
    from funding_collector import points_series

    series = points_series.PointsSeries(tmp_path)
    chosen = Event()
    def choose(lo, hi):
        assert (lo, hi) == (120, 300)
        chosen.set()
        return hi
    monkeypatch.setattr(points_series.random, 'randint', choose)
    executed = []
    series.start('cancel', [dict(intent={}, legs=[dict(symbol='ETH', asset_id=1)]*2)],
                 dict(cycles=2, hold_min=2, hold_max=5, pause_min=1, pause_max=2),
                 lambda config, closing, cancel: executed.append(closing))
    assert chosen.wait(2)
    series.stop('cancel')
    series.thread.join(2)
    assert executed == [False]
    assert series.snapshot()['phase'] == 'STOPPED'
    ident = series.snapshot()['strategy_id']
    card = series.card_progress(ident)
    assert (card['cycle'], card['total'], card['hold_seconds']) == (1, 2, 300)
    assert card['hold_started_at'] > 0
    assert points_series.PointsSeries(tmp_path).card_progress(ident) == card
