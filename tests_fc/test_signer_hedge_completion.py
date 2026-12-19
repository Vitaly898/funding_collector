"""Replay entry fill evidence through two durable signer journals, without a transport."""
from contextlib import ExitStack, closing
from dataclasses import asdict, replace
from decimal import Decimal as D
import json
import sqlite3
import sys
import time

import pytest

from funding_collector.domain import Reject
from funding_collector.live import Order, OrderLedger
from funding_collector.signer_session import (
    SessionSpec, StepwiseFillProof, read_stepwise_reservations, stepwise_budget,
    validate_stepwise_reservation, validate_timed_reservation,
)
from funding_collector.stepwise import INDEPENDENT, timed_maker
from funding_collector.stepwise_worker import client_id
from tests_fc.test_stepwise_entry import policy, venues


class SignerPair:
    def __init__(self, root, entry, max_notional='500'):
        primary, hedge = venues()
        self.samples = primary.sample, hedge.sample
        legs = [SessionSpec(v.identity, 'ETH', v.market.market_id, '.2', max_notional, '50',
                            str(root/f'leg-{n}'), str(root/'public'))
                for n, v in enumerate((primary, hedge))]
        self.specs = [replace(leg, stepwise=dict(intent_id='entry', scope=['fixture'], side='buy',
                              role=('primary', 'hedge')[n], policy=entry, counter=asdict(legs[1-n])))
                      for n, leg in enumerate(legs)]
        self.stack = ExitStack()
        self.ledgers = [self.stack.enter_context(closing(OrderLedger(spec.journal, spec.identity)))
                        for spec in self.specs]
        self.proofs = []
        for n, (spec, ledger) in enumerate(zip(self.specs, self.ledgers)):
            def guard(order, spec=spec, ledger=ledger, n=n):
                if timed_maker(entry):
                    return validate_timed_reservation(spec, ledger, order)
                return validate_stepwise_reservation(spec, ledger, self.samples[n],
                                                     self.samples[1-n], order)
            ledger.bind_budget(stepwise_budget(spec), guard=guard)
            self.proofs.append(StepwiseFillProof(spec, ledger))

    def reserve(self, leg, step=0, attempt=0, quantity='.1', **changes):
        role = 'primary' if leg == 0 else ('hedge' if attempt == 0 else f'hedge:{attempt}')
        ident = client_id(['fixture'], 'entry', step, role)
        order = replace(Order(ident, ('buy','sell')[leg], D(quantity), D('100'), D('100'),
                              ('LIMIT','MARKET')[leg]), **changes)
        self.ledgers[leg].reserve(order, 1, monotonic=True)
        return ident

    def observe(self, leg, ident, status, reported, trades):
        self.proofs[leg].status(ident, dict(order_id=ident, status=status, filled_base=reported))
        rows = [dict(id=ident, quantity=trades, price='100', fee='0', fee_currency='USDC')] if D(trades) else []
        self.proofs[leg].fills(ident, rows)


TIMED = dict(mode=INDEPENDENT, total_target='.2', per_order_step='.1', maker_timeout_seconds=60)


def test_timed_replays_partial_zero_and_restart_before_next_maker(tmp_path):
    pair = SignerPair(tmp_path, TIMED)
    with pair.stack:
        maker = pair.reserve(0)
        pair.observe(0, maker, 'canceled', '.08', '.08')
        first = pair.reserve(1, quantity='.08')
        pair.observe(1, first, 'canceled', '.05', '.05')
        for params in [dict(quantity='.08'), dict(attempt=2, quantity='.03'),
                       dict(attempt=1, quantity='.031'), dict(attempt=1, quantity='.029'),
                       dict(attempt=1, quantity='.03', reduce_only=True)]:
            with pytest.raises(Reject):
                pair.reserve(1, **params)
        with pytest.raises(Reject):
            pair.reserve(0, step=1)
        retry = pair.reserve(1, attempt=1, quantity='.03', price=D('99'))
        pair.ledgers[1].status(retry, 'UNKNOWN')

    pair = SignerPair(tmp_path, TIMED)
    with pair.stack:
        for attempt in (1, 2):
            with pytest.raises(Reject):
                pair.reserve(1, attempt=attempt, quantity='.03')
        with pytest.raises(Reject):
            pair.reserve(0, step=1)
        pair.observe(1, retry, 'expired', '0', '0')
        final = pair.reserve(1, attempt=2, quantity='.03', price=D('98'))
        with pytest.raises(Reject):
            pair.reserve(0, step=1)
        pair.observe(1, final, 'filled', None, '.03')
        with pytest.raises(Reject):
            pair.reserve(1, attempt=3, quantity='.03')
        assert read_stepwise_reservations(pair.specs[1], settled=True) == [
            (first, D('.05')), (retry, D(0)), (final, D('.03'))]
        pair.reserve(0, step=1)


@pytest.mark.parametrize('status,reported,trades', [
    ('UNKNOWN', None, '0'), ('open', '.06', '.06'), ('partially_filled', '.06', '.06'),
    ('canceled', None, '.06'), ('canceled', '.08', '.06'), ('filled', '.06', '.06'),
])
def test_unsettled_ioc_never_releases_reservation(tmp_path, status, reported, trades):
    pair = SignerPair(tmp_path, TIMED)
    with pair.stack:
        pair.observe(0, pair.reserve(0), 'filled', '.1', '.1')
        first = pair.reserve(1)
        pair.observe(1, first, status, reported, trades)
        with pytest.raises(Reject):
            pair.reserve(1, attempt=1, quantity=str(D('.1') - D(trades)))
        with pytest.raises(Reject):
            pair.reserve(0, step=1)


@pytest.mark.parametrize('entry', [policy(), dict(mode=INDEPENDENT, total_target='.2', per_order_step='.1')])
def test_fixed_plan_retry_consumes_original_order_and_quantity_budgets(tmp_path, entry):
    pair = SignerPair(tmp_path, entry)
    with pair.stack:
        pair.observe(0, pair.reserve(0), 'filled', '.1', '.1')
        pair.observe(1, pair.reserve(1), 'canceled', '.06', '.06')
        retry = pair.reserve(1, attempt=1, quantity='.04')
        pair.observe(1, retry, 'filled', '.04', '.04')
        # Two reserved hedge orders exhaust this grant. Do not incur new exposure.
        with pytest.raises(Reject):
            pair.reserve(0, step=1)


def test_fixed_plan_ioc_cannot_reclaim_notional_from_terminal_partial(tmp_path):
    pair = SignerPair(tmp_path, policy(), max_notional='11')
    with pair.stack:
        pair.observe(0, pair.reserve(0), 'filled', '.1', '.1')
        pair.observe(1, pair.reserve(1), 'canceled', '.06', '.06')
        # Original hedge consumed 10. The residual would need another 4.
        with pytest.raises(Reject):
            pair.reserve(1, attempt=1, quantity='.04')
        assert pair.ledgers[1].db.execute('SELECT count(*) FROM orders').fetchone() == (1,)


@pytest.mark.parametrize('entry', [policy(), dict(mode=INDEPENDENT, total_target='.2', per_order_step='.1')])
def test_fixed_plan_allows_only_confirmed_canceled_maker_quantity(tmp_path, entry):
    pair = SignerPair(tmp_path, entry)
    with pair.stack:
        maker = pair.reserve(0)
        pair.observe(0, maker, 'open', '.03', '.03')
        with pytest.raises(Reject):
            pair.reserve(1, quantity='.03')
        # A missing lookup after cancellation leaves the identity and reservation in place.
        pair.proofs[0].status(maker, dict(status='UNKNOWN', filled_base=None))
        with pytest.raises(Reject):
            pair.reserve(1, quantity='.03')
        # A second fill arrives during cancel. The immutable earlier trade stays in the ledger.
        pair.proofs[0].status(maker, dict(order_id=maker, status='canceled', filled_base='.04'))
        pair.proofs[0].fills(maker, [
            dict(id=maker, quantity='.03', price='100', fee='0', fee_currency='USDC'),
            dict(id='during-cancel', quantity='.01', price='100', fee='0', fee_currency='USDC')])
        with pytest.raises(Reject):
            pair.reserve(1, quantity='.03')
        pair.reserve(1, quantity='.04')


def test_unknown_without_exchange_id_can_recover_after_partial_observation(tmp_path):
    pair = SignerPair(tmp_path, TIMED)
    with pair.stack:
        pair.observe(0, pair.reserve(0), 'filled', '.1', '.1')
        hedge = pair.reserve(1)
        pair.observe(1, hedge, 'open', '.06', '.06')
        pair.proofs[1].status(hedge, dict(status='UNKNOWN', filled_base=None))
        with pytest.raises(Reject):
            pair.reserve(1, attempt=1, quantity='.04')
        pair.observe(1, hedge, 'canceled', '.06', '.06')
        pair.reserve(1, attempt=1, quantity='.04')


def test_fixed_grant_decimal_notional_overrun_cannot_round_into_budget(tmp_path):
    primary, _ = venues()
    with closing(OrderLedger(tmp_path/'fixed', primary.identity)) as ledger:
        ledger.bind_budget(dict(grant_id='bounded', total_quantity='2', total_notional='2', max_orders=2))
        order = Order('0x'+'aa'*16, 'buy', D('1'), D('1.00000000000000000000000000001'), D('1'), 'LIMIT')
        ledger.reserve(order, 1)
        ledger.status(order.client_id, 'ACK_ONLY')
        with pytest.raises(Reject, match='budget'):
            ledger.reserve(replace(order, client_id='0x'+'bb'*16, price=D('1')), 2)


def test_fixed_maker_nonce_history_adopts_current_nested_journal_before_cancel(tmp_path):
    from funding_collector.operation_history import account_history_root
    _, hedge = venues()
    path = tmp_path/'live-strategies'/'legacy'/'signer-0'
    order = Order('0x'+'aa'*16, 'buy', D('1'), D('1'), D('1'), 'LIMIT')
    with closing(OrderLedger(path, hedge.identity)) as ledger:
        ledger.reserve(order, 25)
        ledger.db.execute('CREATE TABLE client_map (n INTEGER PRIMARY KEY, id TEXT UNIQUE)')
        ledger.db.execute('INSERT INTO client_map VALUES (?,?)', (7, order.client_id))
        ledger.status(order.client_id, 'ACK_ONLY')
    with closing(OrderLedger(path, hedge.identity)) as ledger:
        ledger.bind_nonce_history(account_history_root(path))
        assert ledger.client_index(order.client_id) == 7
        assert ledger.nonce_history.reserve('cancel:'+order.client_id, 24, monotonic=True) == 26


def directional_partial_factory(spec, secret):
    """Keep the SDK sign/submit/cancel routes; stage trades on the first opening limit."""
    from tests_fc.stepwise_sdk_probe import factory
    bridge, snapshot = factory(spec, secret)
    if spec.stepwise['role'] != 'primary':
        return bridge, snapshot
    exchange, info = bridge.exchange.post, bridge.info.post
    first_client = None
    canceled = False

    def submit(route, payload):
        nonlocal canceled, first_client
        action = payload['action']
        if action['type'] == 'cancelByCloid':
            assert payload['signature'] and not canceled
            assert action['cancels'] == [dict(asset=spec.asset_id, cloid=first_client)]
            canceled = True
            return dict(status='ok')
        result = exchange(route, payload)
        if first_client is None:
            first_client = action['orders'][0]['c']
        return result

    def observe(route, payload):
        result = info(route, payload)
        if first_client is None:
            return result
        if payload['type'] == 'orderStatus' and payload['oid'] == first_client:
            result['order'].update(status='canceled' if canceled else 'open')
            result['order']['order'].update(origSz='.02', sz='.01' if canceled else '.015')
        if payload['type'] == 'userFills':
            result[0]['sz'] = '.005'
            if canceled:
                result.append(dict(result[0], tid=999))
        if payload['type'] == 'clearinghouseState':
            position = result['assetPositions'][0]['position']
            position['szi'] = str(D(position['szi']) - D('.02') + (D('.01') if canceled else D('.005')))
        return result

    bridge.exchange.post, bridge.info.post = submit, observe
    return bridge, snapshot


@pytest.mark.skipif(sys.platform != 'linux', reason='signer child requires Linux prctl')
def test_directional_fixed_grant_worker_cancels_partial_hedges_and_stops_at_original_cap(tmp_path):
    from funding_collector.live_web_service import LiveService
    from funding_collector.signer_session import SignerSession
    from tests_fc.stepwise_sdk_probe import ASTER, HL, configuration, reader
    from tests_fc.test_supervised import PASSWORD
    config, keys = configuration(tmp_path, HL, ASTER)
    config['intent']['stepwise'].update(pricing_rule='DIRECTIONAL_V1', reserve_bps='0', min_entry_edge_bps='0')
    service = LiveService(tmp_path/'private', public_reader=reader,
                          session_factory=lambda v, s: SignerSession(v, s, factory=directional_partial_factory))
    try:
        service.configure(config)
        for leg, key in enumerate(keys):
            service.setup(leg, key, PASSWORD)
        service.check([PASSWORD]*2)
        service.start([PASSWORD]*2, 'ARM EXACT SCOPED ORDERS')
        deadline = time.monotonic() + 30
        while service.status()['running'] and time.monotonic() < deadline:
            time.sleep(.05)
        state = service.status()['state']
        assert state['status'] == 'ATTENTION', state
        assert D(state['primary_filled']) == D(state['hedge_filled']) == D('.03'), state
        assert [row['event'] for row in state['journal']].count('maker_partial_cancel_requested') == 1
        for leg, expected in enumerate((['.02', '.02'], ['.01', '.02'])):
            with closing(sqlite3.connect(service.root/f'signer-{leg}'/'orders.sqlite3')) as db:
                requests = [json.loads(raw) for raw, in db.execute('SELECT request FROM orders ORDER BY rowid')]
            assert [D(req['quantity']) for req in requests] == list(map(D, expected))
    finally:
        service.close()
