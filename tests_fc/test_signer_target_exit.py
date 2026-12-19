"""Target exit reservations through real offline signers and both durable journals."""
import asyncio
from contextlib import closing
from dataclasses import asdict, replace
from decimal import Decimal as D
import json
from pathlib import Path
import sqlite3
import sys
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from funding_collector import signer_session
from funding_collector.domain import Reject
from funding_collector.keystore import KeyStore
from funding_collector.live import Order
from funding_collector.signer_session import SignerSession
from funding_collector.stepwise import INDEPENDENT, UnsentMakerQuoteMoved
from funding_collector.stepwise_worker import client_id, hedge_attempt_role
from funding_collector.supervised import load_config
from tests_fc.stepwise_sdk_probe import EXT, HL, configuration, factory as sdk_factory
from tests_fc.test_stepwise_sequence_proof import staged_factory
from tests_fc.test_supervised import PASSWORD

pytestmark = pytest.mark.skipif(sys.platform != 'linux', reason='signer child requires Linux prctl')


def exit_factory(spec, secret):
    bridge, snapshot = staged_factory(spec, secret)
    clock = Mock(wraps=time)
    signer_session.time = clock
    check = bridge.authority.check
    marker = Path(spec.journal).parent/'clock'

    def checked(*args):
        check(*args)
        if marker.exists() and bridge.ledger.db.in_transaction:
            clock.time.return_value = float(marker.read_text())
    bridge.authority.check = checked
    return bridge, snapshot


def incomplete_factory(spec, secret):
    bridge, snapshot = staged_factory(spec, secret)
    if spec.stepwise['role'] == 'primary':
        bridge.supports_target_exit = 1  # truthy is not an explicit boolean capability
    else:
        bridge.cancel_maker = None
    return bridge, snapshot


def cancel_recovery_factory(spec, secret):
    bridge, snapshot = exit_factory(spec, secret)
    root = Path(spec.journal).parent
    expected = (root/'resting-maker').read_text()

    async def status(ident):
        assert ident == expected
        override = root/'maker-oid'
        return dict(status=(root/'maker-status').read_text(), filled_base='0',
                    order_id=int(override.read_text()) if override.exists() else 1)

    def exchange(route, payload):
        assert route == '/exchange' and payload['signature']
        assert payload['action'] == dict(type='cancelByCloid', cancels=[dict(asset=spec.asset_id, cloid=expected)])
        with (root/'cancel-nonces').open('a') as f:
            f.write(str(payload['nonce'])+'\n')
        return dict(status='ok')
    bridge.order_status, bridge.exchange.post = status, exchange
    return bridge, snapshot


def extended_cancel_factory(spec, secret):
    bridge, snapshot = sdk_factory(spec, secret)
    if spec.identity.deployment == EXT:
        root = Path(spec.journal).parent
        original_request = bridge._request
        async def route(method, path, *args, **kwargs):
            if method == 'DELETE':
                assert path == 'user/order' and kwargs == dict(params={'externalId':(root/'resting-maker').read_text()})
                with (root/'deletes').open('a') as f:
                    f.write(kwargs['params']['externalId']+'\n')
                return {}
            return await original_request(method, path, *args, **kwargs)
        async def resting(ident):
            assert ident == (root/'resting-maker').read_text()
            return dict(status='OPEN', order_id=1, filled_base=None)
        bridge._request, bridge.order_status = route, resting
    return bridge, snapshot


class ExitPair:
    def __init__(self, root, deadline, target, deployments, factory):
        raw, keys = configuration(root, *deployments)
        policy = dict(mode=INDEPENDENT, total_target='.4', per_order_step='.2', maker_timeout_seconds=60)
        raw['intent'].update(quantity='.4', stepwise=policy)
        path = root/'config.json'
        path.write_text(json.dumps(raw))
        config = load_config(path, root/'private')
        self.root = Path(config.specs[0].journal).parent
        legs = [replace(s, stepwise=None, allow_close=True, journal=str(self.root/f'exit-signer-{i}'))
                for i, s in enumerate(config.specs)]
        scope = [dict(row, allow_close=True) for row in config.specs[0].stepwise['scope']]
        self.state = dict(intent=dict(config.intent, side='sell'), scope=scope, min_spread_bps=target,
                          exit_target_bps=target, exit_deadline=deadline, children=[])
        self.sessions = []
        for i, leg in enumerate(legs):
            grant = dict(policy=policy, intent_id=config.intent['id'], side='sell', scope=scope,
                         exit_spread=target, exit_target_bps=target, exit_deadline=deadline,
                         role=('primary', 'hedge')[i], counter=asdict(legs[1-i]))
            spec = replace(leg, stepwise=grant)
            vault = KeyStore(root/f'vault-{i}')
            vault.create(leg.identity, keys[i], PASSWORD)
            session = SignerSession(vault, spec, factory=factory)
            self.sessions.append(session)
            session.unlock_operation(PASSWORD, confirmation=signer_session.ACK)
        (self.root/'exit-worker').mkdir()

    def save(self):
        with closing(sqlite3.connect(self.root/'exit-worker'/'orders.sqlite3')) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS tasks (id TEXT PRIMARY KEY, data TEXT NOT NULL)')
            db.execute('INSERT OR REPLACE INTO tasks VALUES (?,?)', ('sdk-v2', json.dumps(self.state)))

    def prepare(self, leg, *, maker=0, step=0, attempt=None, quantity='.2', price=None, market=False):
        primary = attempt is None
        label = 'primary' if primary else 'hedge'
        role = label if primary else hedge_attempt_role(attempt)
        kind = 'LIMIT' if primary and not market else 'MARKET'
        ident = client_id(self.state['scope'], 'sdk-v2', step, role)
        prices = ('3000.9', '3010') if kind == 'LIMIT' else ('2999', '3012')
        order = Order(ident, ('sell','buy')[leg], quantity, price or prices[leg], prices[leg], kind, True)
        phase = label.upper()+'_PENDING'
        if step == len(self.state['children']):
            self.state['children'].append(dict(step=step, scope=self.state['scope'], maker=maker, orders={},
                hedge_attempts=[], intent=dict(id='sdk-v2', quantity=quantity, side=('sell','buy')[maker])))
        child = self.state['children'][-1]
        if market:
            child['market_close'] = True
        self.state.update(status='RUNNING', phase=phase)
        child.update(status='RUNNING', phase=phase)
        child['intent'].update({label+'_price': str(order.price), label+'_reference': str(order.reference_price)})
        pending = dict(client_id=ident, status='PENDING')
        if not primary:
            pending.update(quantity=str(order.quantity), price=str(order.price),
                           reference_price=str(order.reference_price), fills=[])
            child['hedge_attempts'].append(pending)
        child['orders'][label] = pending
        self.save()
        return order

    def submit(self, leg, order):
        return asyncio.run(self.sessions[leg].submit(order))

    def verify(self, leg, order):
        from funding_collector.spread_exit import verify_exit_order
        spec = self.sessions[leg].spec
        with closing(sqlite3.connect(Path(spec.journal)/'orders.sqlite3')) as db:
            return verify_exit_order(spec, SimpleNamespace(db=db), order)

    def settle(self, leg, order, quantity, status):
        role = ('primary','hedge')[leg]
        (self.root/(role+'-stage.json')).write_text(json.dumps(dict(quantity=quantity, status=status)))
        session = self.sessions[leg]
        observation = asyncio.run(session.order_status(order.client_id))
        asyncio.run(session.fills(observation['order_id']))


@pytest.fixture
def pair(tmp_path):
    pairs = []
    def create(*, expired=False, target='60', deployments=(HL,'lighter-core-mainnet'), factory=exit_factory):
        deadline = int(time.time()) + (-600 if expired else 600)
        pair = ExitPair(tmp_path, deadline, target, deployments, factory)
        pairs.append(pair)
        return pair
    yield create
    for pair in pairs:
        for session in pair.sessions:
            session.close()


def test_market_zero_then_partial_first_leg_hedged_by_exact_residuals(pair):
    p = pair(expired=True, target='-999')
    zero = p.prepare(0, market=True)
    assert all(s.supports_target_exit for s in p.sessions)
    assert p.submit(0, zero)['status'] == 'ACK_ONLY'
    assert p.submit(0, zero)['status'] == 'UNKNOWN'
    p.settle(0, zero, '0', 'expired')
    first = p.prepare(0, step=1, market=True)
    p.submit(0, first)
    p.settle(0, first, '.15', 'canceled')
    for n, (quantity, fill, status) in enumerate((
            ('.15', '.05', 'canceled'), ('.10', '0', 'expired'), ('.10', '.10', 'filled'))):
        hedge = p.prepare(1, step=1, attempt=n, quantity=quantity)
        if n:
            with pytest.raises(Reject):
                p.verify(1, replace(hedge, quantity=D('.15')))
            other_id = client_id(p.state['scope'], 'sdk-v2', 1, hedge_attempt_role(n+1))
            with pytest.raises(Reject):
                p.verify(1, replace(hedge, client_id=other_id))
        assert p.submit(1, hedge)['status'] == 'ACK_ONLY'
        if n == 0:
            # Even with a committed next step, the opposite ledger's ACK and
            # nonterminal partial trades cannot authorize another first leg.
            next_order = p.prepare(0, step=2, market=True)
            for observation in (None, 'partially_filled', 'UNKNOWN'):
                if observation:
                    p.settle(1, hedge, '.05', observation)
                with pytest.raises(Reject):
                    p.verify(0, next_order)
            p.state['children'].pop()
        p.settle(1, hedge, fill, status)
    assert p.submit(0, p.prepare(0, step=2, market=True))['status'] == 'ACK_ONLY'


def test_maker_swaps_physical_leg_then_hedge_ignores_target(pair):
    p = pair()
    maker = p.prepare(1, maker=1)
    assert p.submit(1, maker)['status'] == 'ACK_ONLY'
    p.settle(1, maker, '.2', 'filled')
    assert p.submit(0, p.prepare(0, maker=1, attempt=0))['status'] == 'ACK_ONLY'


@pytest.mark.parametrize('target,price', [('0','3015'), ('40','2999.1')])
def test_midpoint_and_executable_order_must_both_meet_target(pair, target, price):
    p = pair(target=target)
    order = p.prepare(0, price=price)
    with pytest.raises(UnsentMakerQuoteMoved):
        p.submit(0, order)


def test_clock_crosses_after_snapshot_and_proof_before_reservation(pair):
    p = pair()
    order = p.prepare(0)
    (p.root/'clock').write_text(str(p.state['exit_deadline']))
    with pytest.raises(UnsentMakerQuoteMoved):
        p.submit(0, order)


def test_moved_quote_cannot_release_an_id_reserved_on_other_physical_leg(pair):
    p = pair()
    reserved = p.prepare(0)
    assert p.submit(0, reserved)['status'] == 'ACK_ONLY'
    # Even a contradictory worker route must not be told to discard this ID.
    p.state['children'].clear()
    crossed = p.prepare(1, maker=1, price='3012')
    assert crossed.client_id == reserved.client_id
    with pytest.raises(Reject) as refusal:
        p.submit(1, crossed)
    assert not isinstance(refusal.value, UnsentMakerQuoteMoved)


@pytest.mark.parametrize('expired,leg,market,change', [
    (False,0,True,{}), (True,1,True,{}), (True,0,True,{'kind':'LIMIT'}),
    (True,0,False,{'kind':'MARKET'}), (False,0,False,{'price': D('3001')}),
    (False,0,False,{'reference_price': D('3001')}), (True,0,True,{'reduce_only': False}),
    (True,0,True,{'client_id':'0x'+'fe'*16}),
])
def test_wrong_phase_route_or_prepared_request_cannot_reserve(pair, expired, leg, market, change):
    p = pair(expired=expired)
    order = p.prepare(leg, maker=leg, market=market)
    with pytest.raises(Reject):
        p.submit(leg, replace(order, **change))
    with closing(sqlite3.connect(Path(p.sessions[leg].spec.journal)/'orders.sqlite3')) as db:
        assert db.execute('SELECT count(*) FROM orders').fetchone() == (0,)


def test_prepared_market_price_still_needs_fresh_protection(pair):
    p = pair(expired=True)
    with pytest.raises(Reject):
        p.submit(0, p.prepare(0, market=True, price='2900'))


def test_target_market_reprices_only_exact_unreserved_primary_and_hedge_remainder(pair):
    p = pair(expired=True)
    first = p.prepare(0, market=True, price='2999.1')
    with pytest.raises(UnsentMakerQuoteMoved):
        p.submit(0, first)
    first = p.prepare(0, market=True)
    assert p.submit(0, first)['status'] == 'ACK_ONLY'
    assert p.submit(0, first)['status'] == 'UNKNOWN'
    p.settle(0, first, '.15', 'canceled')
    hedge = p.prepare(1, attempt=0, quantity='.15')
    assert p.submit(1, hedge)['status'] == 'ACK_ONLY'
    p.settle(1, hedge, '.05', 'expired')
    due = p.prepare(1, attempt=1, quantity='.10', price='3011.99')
    with pytest.raises(UnsentMakerQuoteMoved):
        p.submit(1, due)
    p.state['children'][-1]['hedge_attempts'].pop()
    retry = p.prepare(1, attempt=1, quantity='.10')
    assert retry.client_id == due.client_id and p.submit(1, retry)['status'] == 'ACK_ONLY'
    assert p.submit(1, retry)['status'] == 'UNKNOWN'


def test_unprepared_market_with_moved_protection_cannot_request_reprice(pair):
    p = pair(expired=True)
    order = p.prepare(0, market=True)
    with pytest.raises(Reject) as refused:
        p.submit(0, replace(order, price=D('2999.1')))
    assert not isinstance(refused.value, UnsentMakerQuoteMoved)


def test_prepared_exit_cannot_change_immutable_target_deadline_or_route(pair):
    p = pair()
    order = p.prepare(0)
    for field, value in (('exit_deadline', p.state['exit_deadline']+1), ('exit_target_bps', '-10'),
                         ('min_spread_bps', '-10'), ('scope', []), ('phase', 'HEDGE_PENDING')):
        original = p.state[field]
        p.state[field] = value
        p.save()
        with pytest.raises(Reject):
            p.verify(0, order)
        p.state[field] = original
    p.save()
    assert p.verify(0, order)[0] == 0
    p.state['children'][-1]['orders']['primary']['kind'] = 'MARKET'
    p.save()
    with pytest.raises(Reject):
        p.verify(0, order)


def test_target_grant_requires_typed_target_deadline_and_close_scope(pair):
    spec = pair().sessions[0].spec
    for fields in (dict(exit_target_bps=1), dict(exit_deadline='1'), dict(exit_deadline=False)):
        with pytest.raises(Reject):
            replace(spec, stepwise=dict(spec.stepwise, **fields))
    for missing in ('exit_spread', 'exit_target_bps', 'exit_deadline'):
        with pytest.raises(Reject):
            replace(spec, stepwise={k:v for k,v in spec.stepwise.items() if k != missing})
    with pytest.raises(Reject):
        replace(spec, allow_close=False)


def test_saved_absence_proof_is_replayed_after_lost_observation_reply(pair):
    p = pair()
    order = p.prepare(0)
    p.submit(0, order)
    session = p.sessions[0]
    session.close()
    async def no_orders():
        return []
    bridge = SimpleNamespace(open_orders=no_orders)
    path = Path(session.spec.journal)/'orders.sqlite3'
    with closing(sqlite3.connect(path)) as db:
        db.execute("UPDATE orders SET status='REJECTED' WHERE id=?", (order.client_id,))
        proof = signer_session.StepwiseFillProof(session.spec, SimpleNamespace(db=db))
        assert asyncio.run(proof.rejected_and_absent(bridge, order.client_id))
    # The proof is durable, but the worker still has a PENDING submission.
    with closing(sqlite3.connect(path)) as db:
        proof = signer_session.StepwiseFillProof(session.spec, SimpleNamespace(db=db))
        assert asyncio.run(proof.rejected_and_absent(bridge, order.client_id))
        proof.invalidate(client=order.client_id)
        assert not asyncio.run(proof.rejected_and_absent(bridge, order.client_id))


def test_capability_handshake_requires_boolean_opt_in_and_all_methods(pair):
    p = pair()
    for session in p.sessions:
        session.factory = incomplete_factory
        session.unlock_operation(PASSWORD, confirmation=signer_session.ACK)
        assert session.supports_target_exit is False
    with pytest.raises(Reject):
        p.submit(0, p.prepare(0))


def test_cancel_restart_after_proof_before_nonce_sends_once_and_never_resigns(pair):
    p = pair()
    order = p.prepare(0)
    assert p.submit(0, order)['status'] == 'ACK_ONLY'
    p.settle(0, order, '0', 'open')
    session = p.sessions[0]
    session.close()
    # Crash injection: the signer committed its cancellation intent but has
    # not called the adapter. The shared account has no signed cancel nonce.
    path = Path(session.spec.journal)/'orders.sqlite3'
    with closing(sqlite3.connect(path)) as db, db:
        raw, = db.execute('SELECT evidence FROM stepwise_fills WHERE id=?',(order.client_id,)).fetchone()
        db.execute('UPDATE stepwise_fills SET evidence=? WHERE id=?',
                   (json.dumps(dict(json.loads(raw), cancel_requested=True)), order.client_id))
    (p.root/'resting-maker').write_text(order.client_id)
    (p.root/'maker-status').write_text('open')
    session.factory = cancel_recovery_factory
    session.unlock_operation(PASSWORD, confirmation=signer_session.ACK)
    assert asyncio.run(session.cancel_maker(order.client_id))
    sent = (p.root/'cancel-nonces').read_text().splitlines()
    assert len(sent) == 1
    session.unlock_operation(PASSWORD, confirmation=signer_session.ACK)
    # The exact order still reads OPEN after the worker's bounded wait.
    # A previous signature's fate is ambiguous. Do not send it again.
    with pytest.raises(Reject, match='exit_cancel_unconfirmed'):
        asyncio.run(session.cancel_maker(order.client_id))
    assert session.alive
    assert (p.root/'cancel-nonces').read_text().splitlines() == sent


def test_reserved_cancel_without_local_marker_needs_positive_open_and_never_resigns(pair):
    from funding_collector.operation_history import NonceHistory, account_history_root
    p = pair()
    maker = p.prepare(0)
    p.submit(0, maker)
    p.settle(0, maker, '0', 'open')
    session = p.sessions[0]
    session.close()
    with closing(NonceHistory(account_history_root(session.spec.journal),session.identity)) as history:
        history.reserve('cancel:'+maker.client_id, int(time.time()*1000), monotonic=True)
    (p.root/'resting-maker').write_text(maker.client_id)
    (p.root/'maker-status').write_text('UNKNOWN')
    session.factory = cancel_recovery_factory
    session.unlock_operation(PASSWORD, confirmation=signer_session.ACK)
    assert asyncio.run(session.cancel_maker(maker.client_id)) is False
    (p.root/'maker-status').write_text('open')
    asyncio.run(session.order_status(maker.client_id))
    with pytest.raises(Reject, match='exit_cancel_unconfirmed'):
        asyncio.run(session.cancel_maker(maker.client_id))
    assert not (p.root/'cancel-nonces').exists()


def test_fresh_open_must_match_original_exchange_identity_before_cancel(pair):
    p = pair()
    maker = p.prepare(0)
    p.submit(0, maker)
    p.settle(0, maker, '0', 'open')
    session = p.sessions[0]
    (p.root/'resting-maker').write_text(maker.client_id)
    (p.root/'maker-status').write_text('open')
    (p.root/'maker-oid').write_text('2')
    session.factory = cancel_recovery_factory
    session.unlock_operation(PASSWORD, confirmation=signer_session.ACK)
    with pytest.raises(Reject):
        asyncio.run(session.cancel_maker(maker.client_id))
    assert not (p.root/'cancel-nonces').exists()


def test_extended_unsigned_delete_retries_only_the_same_open_order_once(pair):
    p = pair(deployments=(HL,EXT), factory=extended_cancel_factory)
    maker = p.prepare(1, maker=1)
    (p.root/'resting-maker').write_text(maker.client_id)
    assert p.submit(1, maker)['status'] == 'ACK_ONLY'
    session = p.sessions[1]
    asyncio.run(session.order_status(maker.client_id))
    assert asyncio.run(session.cancel_maker(maker.client_id))
    session.unlock_operation(PASSWORD, confirmation=signer_session.ACK)
    assert asyncio.run(session.cancel_maker(maker.client_id))
    with pytest.raises(Reject, match='exit_cancel_unconfirmed'):
        asyncio.run(session.cancel_maker(maker.client_id))
    assert (p.root/'deletes').read_text().splitlines() == [maker.client_id]*2
