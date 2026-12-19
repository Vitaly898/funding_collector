"""Exit wall clock and physical legs, with separate fake order and trade history."""
import asyncio
import time
from contextlib import contextmanager
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from funding_collector import spread_exit
from funding_collector.stepwise import UnsentMakerQuoteMoved
from funding_collector.stepwise_worker import client_id
from tests_fc.test_mvp_hedge_completion import Exchange, TIMED
from tests_fc.test_stepwise_entry import sample, venues


@pytest.fixture
def clock(monkeypatch):
    wall = [10_000.]
    monkeypatch.setattr(time, 'time', lambda: wall[0])
    return wall


class Exit:
    def __init__(self, path, side='sell', target='0', quantity='.15'):
        self.path = path
        self.legs = venues()
        self.exchanges = tuple(Exchange(leg) for leg in self.legs)
        self.deadline = time.time() + 3600
        self.intent = dict(id='exit', side=side, quantity=quantity, stepwise=dict(TIMED, total_target=quantity))
        for i, leg in enumerate(self.legs):
            leg.authority.independent = leg.authority.allow_close = True
            leg.spec = SimpleNamespace(symbol='ETH', asset_id=i+1, stepwise=dict(
                exit_target_bps=target, exit_spread=target, exit_deadline=self.deadline, exit_ioc_retry=True))
            carried = D('5') if (side == 'sell') == (i == 0) else D('-5')

            async def inventory(offset=carried, changes=self.exchanges[i].positions):
                row, = await changes()
                return [dict(row, quantity=str(offset+D(row['quantity'])))]
            leg.positions = inventory
        self.books()

    def books(self, first=('100', '100.02'), second=('100', '100.02')):
        for i, prices in enumerate((first, second)):
            self.legs[i].sample = sample(*prices, asset=i+1)

    @contextmanager
    def worker(self):
        with spread_exit.ExitWorker(self.path, *self.legs, near_taker=True,
                                    reader=lambda spec: self.legs[spec.asset_id-1].sample) as w:
            w.add(self.intent)
            w.arm_operation('ARM EXACT SCOPED ORDERS')
            yield w


def tick(w):
    return asyncio.run(w.tick('exit'))


@pytest.mark.parametrize('side', ['sell', 'buy'])
def test_target_helpers_use_long_sale_as_denominator_and_reject_stale(clock, side):
    long = sample('99', '101')
    short = sample('89', '91')
    pair = (long, short) if side == 'sell' else (short, long)
    assert spread_exit.exit_target_met(pair, side, '-1000', clock[0])
    assert not spread_exit.exit_target_met(pair, side, '-1000.01', clock[0])
    assert spread_exit.exit_target_prices_met(D('100'), D('90'), '-1000')
    assert not spread_exit.exit_target_prices_met(D('100'), D('90'), '-1000.01')
    long[1].observed_at = clock[0]-3.01
    assert not spread_exit.exit_target_met(pair, side, '100', clock[0])


@pytest.mark.parametrize('side', ['sell', 'buy'])
@pytest.mark.parametrize('maker', [0, 1])
def test_mid_gate_then_executable_quote_for_either_route(tmp_path, clock, side, maker):
    # Positive target permits a loss on the closing sale and purchase alone.
    exit = Exit(tmp_path, side, target='6')
    long, short = ('99.99', '100.01'), ('100.06', '100.08')
    def pair():
        return (long, short) if side == 'sell' else (short, long)

    with exit.worker() as w:
        exit.books(*pair())
        assert tick(w)['status'] == 'WAITING'
        short = ('100.04', '100.06')
        exit.books(*pair())
        book = exit.legs[maker].sample[1]
        # This physical book can quote post-only, but provides insufficient
        # taker depth for the route where the opposite book would quote.
        buys = (side == 'buy') == (maker == 0)
        levels = book.sides['asks' if buys else 'bids']
        levels[0] = (levels[0][0], D('.01'))
        state = tick(w)
        order, = exit.legs[maker].calls
        child, = state['children']
        assert 'entry_deadline' not in state and state['exit_deadline'] == exit.deadline
        assert child['maker'] == maker and 'market_close' not in child
        assert order.reduce_only and order.kind == 'LIMIT' and order.side == ('buy' if buys else 'sell')
        assert order.price < book.sides['asks'][0][0] if buys else order.price > book.sides['bids'][0][0]
        sale, purchase = (D(long[0]), order.price) if buys else (order.price, D(short[1]))
        assert D('0') < (purchase / sale-1)*10000 <= 6
        exit.exchanges[maker].record(order, 'open')
        # Only the maker's book becomes stale; hedge depth and maker price
        # still satisfy the executable target.
        book.observed_at -= 4
        tick(w)
        assert exit.exchanges[maker].cancels == [order.client_id]


@pytest.mark.parametrize('side', ['buy', 'sell'])
def test_deadline_cancel_final_fills_then_forced_on_physical_zero(tmp_path, clock, side):
    exit = Exit(tmp_path, side)
    with exit.worker() as w:
        clock[0] = exit.deadline-1
        exit.books()
        # Force the resting maker onto leg 1 immediately before the deadline.
        key = 'asks' if side == 'sell' else 'bids'
        book = exit.legs[1].sample[1]
        book.sides[key] = [(book.sides[key][0][0], D('.01'))]
        tick(w)
        maker, = exit.legs[1].calls
        exit.exchanges[1].record(maker, 'open')
        clock[0] = exit.deadline
        def unavailable():
            pytest.fail('must cancel at expiry without reading books')
        w._books = unavailable
        tick(w)
        assert exit.exchanges[1].cancels == [maker.client_id]
        exit.exchanges[1].record(maker, 'canceled', '.02', reported='.05')
        tick(w)
        assert not exit.legs[0].calls
    with exit.worker() as w:
        exit.exchanges[1].record(maker, 'canceled', '.02', '.03')
        exit.books(('100', '101'), ('140', '141'))
        assert tick(w)['phase'] == 'HEDGE_PENDING'
        hedge, = exit.legs[0].calls
        assert hedge.kind == 'MARKET' and hedge.quantity == D('.05') and hedge.reduce_only
        exit.exchanges[0].record(hedge, 'filled', '.05')
        assert tick(w)['phase'] == 'BASELINE'
        child = tick(w)['children'][-1]
        forced = exit.legs[0].calls[1]
        assert child['step'] == 1 and child['maker'] == 0 and child['market_close'] is True
        assert forced.side == side and forced.kind == 'MARKET' and forced.reduce_only
        assert forced.quantity == D('.1') and forced.client_id == client_id(w.scope,'exit',1,'primary')


@pytest.mark.parametrize('side', ['buy', 'sell'])
def test_forced_iocs_zero_partial_unknown_restart_and_residual_attempts(tmp_path, clock, side):
    exit = Exit(tmp_path, side, quantity='.1')
    first, other = exit.legs
    primary, hedge = exit.exchanges
    submit = first.submit
    async def lost_ack(order):
        await submit(order)
        raise TimeoutError
    first.submit = lost_ack
    clock[0] = exit.deadline
    exit.books()
    with exit.worker() as w:
        assert tick(w)['phase'] == 'PRIMARY_PENDING'
        zero, = first.calls
        assert zero.kind == 'MARKET' and zero.side == side and zero.reduce_only
        for _ in range(2):
            assert tick(w)['status'] == 'RUNNING'
        assert not other.calls
        primary.record(zero, 'expired')
        assert tick(w)['phase'] == 'BASELINE'
    with exit.worker() as w:
        tick(w)
        partial = first.calls[1]
        assert [o.client_id for o in first.calls] == [client_id(w.scope,'exit',i,'primary') for i in range(2)]
        primary.record(partial, 'partially_filled', '.03')
        tick(w)
        assert not other.calls and not primary.cancels
        primary.record(partial, 'expired', '.03', '.03')
        assert tick(w)['phase'] == 'HEDGE_PENDING'
        h0, = other.calls
        assert h0.quantity == D('.06')
        hedge.record(h0, 'canceled', '.02')
        exit.books(second=('120', '121'))
        async def double_tick():
            await asyncio.gather(w.tick('exit'), w.tick('exit'))
        asyncio.run(double_tick())
        h1 = other.calls[1]
        assert h1.price != h0.price and h1.quantity == D('.04')
    with exit.worker() as w:
        hedge.record(h1, 'expired')
        exit.books(second=('130','131'))
        tick(w)
        h2 = other.calls[2]
        assert h2.price != h1.price and h2.quantity == D('.04')
        assert [o.client_id for o in other.calls] == [client_id(w.scope,'exit',1,r) for r in ('hedge','hedge:1','hedge:2')]
        hedge.record(h2, 'filled', '.04')
        assert tick(w)['phase'] == 'BASELINE'
        tick(w)
        last = first.calls[2]
        assert last.quantity == D('.04') and last.client_id == client_id(w.scope,'exit',2,'primary')
        primary.record(last, 'filled', '.04')
        tick(w)
        hedge.record(other.calls[3], 'filled', '.04')
        state = tick(w)
        assert state['status'] == 'COMPLETED_CONFIRMED' and D(state['residual_base']) == 0
        assert D(state['primary_filled']) == D(state['hedge_filled']) == D('.1')
        assert tick(w) == state
        assert all(o.kind == 'MARKET' and o.reduce_only for o in first.calls + other.calls)


@pytest.mark.parametrize('quantity', ['0', '.04'])
def test_restart_after_final_first_ioc_trades_before_next_write(tmp_path, clock, quantity):
    exit = Exit(tmp_path)
    clock[0] = exit.deadline
    exit.books()
    with exit.worker() as w:
        tick(w)
        first, = exit.legs[0].calls
        trades = [quantity] if D(quantity) else []
        exit.exchanges[0].record(first, 'expired', *trades)
        def crash(stage):
            if stage == 'PRIMARY_FILLS_SAVED':
                raise SystemExit
        w.checkpoint = crash
        with pytest.raises(SystemExit):
            tick(w)
    with exit.worker() as w:
        exit.exchanges[0].statuses[first.client_id] = dict(status='UNKNOWN')
        state = tick(w)
        if trades:
            assert state['phase'] == 'HEDGE_PENDING'
            order, = exit.legs[1].calls
            assert order.quantity == D(quantity) and order.client_id == client_id(w.scope,'exit',0,'hedge')
        else:
            assert state['phase'] == 'BASELINE' and not exit.legs[1].calls
            tick(w)
            assert exit.legs[0].calls[1].client_id == client_id(w.scope,'exit',1,'primary')


def test_resting_maker_cancels_when_only_executable_gate_is_lost(tmp_path, clock):
    exit = Exit(tmp_path, target='0')
    with exit.worker() as w:
        tick(w)
        maker = w.state('exit')['children'][0]['maker']
        order, = exit.legs[maker].calls
        exit.exchanges[maker].record(order, 'open')
        # Widen the hedge book without changing its midpoint.
        exit.legs[1-maker].sample = sample('99.01', '101.01', asset=2-maker)
        assert spread_exit.exit_target_met(tuple(v.sample for v in exit.legs), 'sell', '0', clock[0])
        tick(w)
        assert exit.exchanges[maker].cancels == [order.client_id]


def test_zero_target_can_quote_at_equality_with_regular_passive_placement(tmp_path, clock):
    exit = Exit(tmp_path)
    with exit.worker() as w:
        w.near_taker = False
        exit.books(second=('100.05','100.07'))
        assert tick(w)['status'] == 'WAITING'
        exit.books()
        state = tick(w)
        assert state['phase'] == 'PRIMARY_PENDING'
        child, = state['children']
        order, = exit.legs[child['maker']].calls
        # Improving the touch by a tick here would violate the executable gate.
        assert order.price == (D('100.02') if order.side == 'sell' else D('100'))


@pytest.mark.parametrize('crossing', ['authority', 'signer'])
def test_deadline_during_send_replans_known_unsent_maker(tmp_path, clock, crossing):
    exit = Exit(tmp_path)
    clock[0] = exit.deadline-1
    exit.books()
    async def refuse(order):
        clock[0] += 1
        raise UnsentMakerQuoteMoved

    with exit.worker() as w:
        for leg in exit.legs:
            if crossing == 'signer':
                leg.submit = refuse
            else:
                check = leg.authority.check
                def slow_check(*args, original=check):
                    original(*args)
                    clock[0] = exit.deadline
                leg.authority.check = slow_check
        state = tick(w)
        assert not state['children'] and state['phase'] == 'BASELINE'
        assert not any(v.calls for v in exit.legs)
    for leg in exit.legs:
        leg.__dict__.pop('submit', None)
    with exit.worker() as w:
        tick(w)
        assert exit.legs[0].calls[0].kind == 'MARKET'


@pytest.mark.parametrize('partial', [False, True])
def test_cancel_wal_crash_retries_only_observed_open_id_and_escalates(tmp_path, clock, partial):
    exit = Exit(tmp_path)
    with exit.worker() as w:
        child, = tick(w)['children']
        leg = child['maker']
        maker, = exit.legs[leg].calls
        venue = exit.exchanges[leg]
        quantities = ['.02'] if partial else []
        venue.record(maker, 'open', *quantities)
        clock[0] = exit.deadline
        save = w._save
        def crash_after_wal(state, event=None):
            save(state, event)
            if event in ('maker_cancel_requested','maker_partial_cancel_requested'):
                raise SystemExit
        w._save = crash_after_wal
        with pytest.raises(SystemExit):
            tick(w)
        assert not venue.cancels

    with exit.worker() as w:
        clock[0] += 3600
        venue.statuses[maker.client_id] = dict(status='UNKNOWN')
        assert tick(w)['phase'] == 'PRIMARY_PENDING' and not venue.cancels
        venue.record(maker, 'open', *quantities)
        tick(w)
        assert venue.cancels == [maker.client_id]
        tick(w)
        assert venue.cancels == [maker.client_id]
    with exit.worker() as w:
        clock[0] += 60
        tick(w)
        assert venue.cancels == [maker.client_id]*2
        clock[0] += 60
        state = tick(w)
        assert state['status'] == 'ATTENTION' and 'cancel' in state['reason'].lower()
        assert len(state['children']) == 1 and not exit.legs[1-leg].calls
        assert D(state['primary_filled']) + D(state['hedge_filled']) == (D('.02') if partial else 0)
        assert tick(w) == state and venue.cancels == [maker.client_id]*2


def test_unconfirmed_partial_cancel_before_hour_can_recover_at_deadline(tmp_path, clock):
    exit = Exit(tmp_path)
    with exit.worker() as w:
        child, = tick(w)['children']
        leg = child['maker']
        maker, = exit.legs[leg].calls
        venue = exit.exchanges[leg]
        venue.record(maker, 'open', '.02')
        tick(w)
        clock[0] += 61
        assert tick(w)['status'] == 'RUNNING' and venue.cancels == [maker.client_id]
        venue.statuses[maker.client_id] = dict(status='UNKNOWN')
        assert tick(w)['status'] == 'RUNNING' and venue.cancels == [maker.client_id]
        venue.record(maker, 'open', '.02')
        clock[0] = exit.deadline
        tick(w)
        assert venue.cancels == [maker.client_id]*2
        venue.record(maker, 'canceled', '.02', '.03')
        exit.books()
        state = tick(w)
        hedge, = exit.legs[1-leg].calls
        assert state['phase'] == 'HEDGE_PENDING' and hedge.quantity == D('.05')
        assert hedge.client_id == client_id(w.scope,'exit',0,'hedge')


def test_signer_refuses_unsafe_repeat_cancel_with_operator_action(tmp_path, clock):
    from funding_collector.domain import Reject
    exit = Exit(tmp_path)
    with exit.worker() as w:
        child, = tick(w)['children']
        leg = child['maker']
        maker, = exit.legs[leg].calls
        venue = exit.exchanges[leg]
        venue.record(maker, 'open', '.02')
        clock[0] = exit.deadline
        tick(w)
        async def unconfirmed(client_id):
            assert client_id == maker.client_id
            raise Reject('exit_cancel_unconfirmed')
        exit.legs[leg].cancel_maker = unconfirmed
        clock[0] += 60
        state = tick(w)
        assert state['status'] == 'ATTENTION' and 'cancel and reconcile' in state['reason']
        assert D(state['children'][0]['primary_filled']) == D('.02')
        assert not exit.legs[1-leg].calls


@pytest.mark.parametrize('local', ['PENDING', 'UNKNOWN'])
def test_signer_proof_of_rejected_absent_maker_survives_lost_ack(tmp_path, clock, local):
    exit = Exit(tmp_path)
    async def rejected(order):
        return dict(status='REJECTED' if local == 'PENDING' else 'UNKNOWN')
    with exit.worker() as w:
        for leg in exit.legs:
            leg.submit = rejected
        if local == 'PENDING':
            def crash(stage):
                if stage == 'PRIMARY_SENT':
                    raise SystemExit
            w.checkpoint = crash
            with pytest.raises(SystemExit):
                tick(w)
        else:
            tick(w)
    with exit.worker() as w:
        child, = w.state('exit')['children']
        order = child['orders']['primary']
        assert order['status'] == local
        exit.exchanges[child['maker']].statuses[order['client_id']] = dict(status='absent_after_rejection', filled_base='0')
        clock[0] = exit.deadline
        state = tick(w)
        assert state['status'] == 'RUNNING' and state['phase'] == 'BASELINE'
        assert state['children'][0]['orders']['primary']['closed_verified']
        for leg in exit.legs:
            del leg.submit
        exit.books()
        tick(w)
        next_order, = exit.legs[0].calls
        assert next_order.kind == 'MARKET' and next_order.client_id == client_id(w.scope,'exit',1,'primary')


@pytest.mark.parametrize('role', ['primary', 'hedge', 'hedge:1'])
def test_proven_unreserved_exit_ioc_reprices_same_id_after_restart(tmp_path, clock, role):
    exit = Exit(tmp_path, quantity='.1')
    clock[0] = exit.deadline
    exit.books()
    refused = []
    async def quote_moved(order):
        refused.append(order)
        # SignerSession maps only its exact {ok: true, unreserved: client_id}
        # reply to this exception for a target-exit MARKET.
        raise UnsentMakerQuoteMoved

    first, other = exit.legs
    primary, hedge = exit.exchanges
    with exit.worker() as w:
        if role == 'primary':
            first.submit = quote_moved
        else:
            tick(w)
            primary.record(first.calls[0], 'filled', '.1')
            if role == 'hedge:1':
                tick(w)
                hedge.record(other.calls[0], 'canceled', '.04')
            other.submit = quote_moved
        state = tick(w)
        expected = 0 if role == 'primary' else D('.1')
        assert state['status'] in ('WAITING','RUNNING') and D(state['primary_filled']) == expected
        assert D(state['hedge_filled']) == (D('.04') if role == 'hedge:1' else 0)
        refused_order, = refused
        assert refused_order.client_id == client_id(w.scope,'exit',0,role)
        if role == 'primary':
            assert not state['children']
        else:
            attempts = state['children'][0]['hedge_attempts']
            assert [a['client_id'] for a in attempts] == [o.client_id for o in other.calls]
            assert all(a['settled'] for a in attempts)

    leg = first if role == 'primary' else other
    del leg.submit
    exit.books(('120', '121'), ('130','131'))
    with exit.worker() as w:
        tick(w)
        sent = leg.calls[-1]
        assert sent.reduce_only and sent.kind == 'MARKET' and sent.price != refused_order.price
        assert sent.client_id == refused_order.client_id and sent.quantity == refused_order.quantity
        if role == 'primary':
            primary.record(sent, 'filled', '.1')
            tick(w)
        hedge.record(other.calls[-1], 'filled', '.06' if role == 'hedge:1' else '.1')
        state = tick(w)
        assert state['status'] == 'COMPLETED_CONFIRMED' and D(state['residual_base']) == 0
