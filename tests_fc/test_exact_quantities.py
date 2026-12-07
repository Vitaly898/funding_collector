"""Exact accepted-boundary base quantity conservation, no exchange transport."""
import asyncio
import json
from decimal import Decimal as D
from types import SimpleNamespace as NS

import pytest
from funding_collector.domain import Reject
from funding_collector.live import Identity, Order, OrderLedger
from funding_collector.live_worker import Worker
from funding_collector.stepwise_worker import StepwiseWorker
from funding_collector.signer_session import SessionSpec, StepwiseFillProof, require_stepwise_fill_proof
from funding_collector.stepwise import INDEPENDENT

BIG = '12345678901234567890123456789'
TOTAL = BIG + '.000000000000000001'
TINY = '.000000000000000001'


def fill(ident, quantity):
    return dict(id=ident, quantity=quantity, price='1', fee='0', fee_currency='USDC')


def state(side='buy', target=TOTAL):
    return dict(intent=dict(side=side, quantity=target), orders={'primary': {'client_id': 'c'}},
                fills={'primary': [], 'hedge': []}, primary_filled='0', hedge_filled='0', status='RUNNING')


@pytest.mark.parametrize('side', ['buy', 'sell'])
def test_worker_exact_complete_and_signed_residual(side):
    rows = [fill('a', BIG), fill('b', TINY)]
    class Venue:
        identity = NS(deployment='lighter-core-mainnet')
        async def order_status(self, _): return dict(status='filled', order_id='o')
        async def fills(self, _): return rows
    worker = object.__new__(Worker)
    worker.primary = worker.hedge = Venue()
    worker._save = lambda *a: None
    worker.checkpoint = lambda *a: None
    s = state(side)
    assert asyncio.run(worker._observe(s, 'primary')) is True
    assert D(s['primary_filled']) == D(TOTAL)
    assert D(s['residual_base']) == (D(TOTAL) if side == 'buy' else D(TOTAL).copy_negate())


def test_worker_tiny_overfill_cannot_round_equal():
    class Venue:
        identity = NS(deployment='lighter-core-mainnet')
        async def order_status(self, _): return dict(status='filled', order_id='o')
        async def fills(self, _): return [fill('a', '1'), fill('b', '1E-29')]
    worker = object.__new__(Worker)
    worker.primary = worker.hedge = Venue()
    worker._save = lambda *a: None
    worker.checkpoint = lambda *a: None
    s = state(target='1')
    with pytest.raises(Reject) as caught:
        asyncio.run(worker._observe(s, 'primary'))
    assert caught.value.diagnostic == {
        'stage': 'fills_validation', 'code': 'observation_history_refused'}
    assert s['primary_filled'] == '0'
    assert s['fills']['primary'] == []


@pytest.mark.parametrize('side', ['buy', 'sell'])
def test_stepwise_projection_exact_accepted_boundary(side):
    worker = object.__new__(StepwiseWorker)
    children = [dict(fills={'primary': [fill('a', BIG)], 'hedge': [fill('h', BIG)]}),
                dict(fills={'primary': [fill('b', TINY)], 'hedge': []})]
    worker._parent = dict(intent=dict(side=side), children=children, fills={})
    worker._project_child(dict(status='RUNNING', phase='HEDGE_PENDING'))
    assert D(worker._parent['primary_filled']) == D(TOTAL)
    assert D(worker._parent['hedge_filled']) == D(BIG)
    assert D(worker._parent['residual_base']) == (D(TINY) if side == 'buy' else D(TINY).copy_negate())


def proof_setup(tmp_path, target):
    identity = Identity('lighter-core-mainnet', '123', 'offline-signer', 4)
    ledger = OrderLedger(tmp_path / 'ledger', identity)
    order = Order('0x'+'ab'*16, 'buy', D(target), D('1'), D('1'), 'LIMIT')
    ledger.reserve(order, 1)
    spec = SessionSpec(identity, 'ETH', 0, target, '1E60', '50', str(tmp_path/'ledger'), str(tmp_path/'public'),
                       stepwise=dict(policy=dict(mode=INDEPENDENT, total_target=target, per_order_step=target)))
    proof = StepwiseFillProof(spec, ledger)
    proof.status(order.client_id, dict(status='filled', order_id='o', filled_base=target))
    request = json.loads(ledger.db.execute('SELECT request FROM orders').fetchone()[0])
    return ledger, spec, proof, order, request


def test_signer_proof_and_readback_conserve_boundary(tmp_path):
    ledger, spec, proof, order, request = proof_setup(tmp_path, TOTAL)
    try:
        proof.fills('o', [fill('a', BIG), fill('b', TINY)])
        require_stepwise_fill_proof(ledger.db, spec, order.client_id, request)
        proof.status(order.client_id, dict(status='filled', order_id='o', filled_base=TOTAL))
        proof.fills('o', [fill('a', BIG), fill('b', TINY)])
        require_stepwise_fill_proof(ledger.db, spec, order.client_id, request)
    finally: ledger.close()


def test_signer_proof_tiny_overfill_is_poisoned(tmp_path):
    ledger, spec, proof, order, request = proof_setup(tmp_path, '1')
    try:
        with pytest.raises(Reject, match='overfill'):
            proof.fills('o', [fill('a', '1'), fill('b', '1E-29')])
        with pytest.raises(Reject): require_stepwise_fill_proof(ledger.db, spec, order.client_id, request)
    finally: ledger.close()


def test_exact_sum_preserves_signed_operands_without_context_changes():
    from decimal import getcontext, localcontext
    from funding_collector.domain import exact_sum
    original = getcontext().copy()
    with localcontext() as ctx:
        ctx.prec = 3
        assert exact_sum([D(TOTAL), D(BIG).copy_negate()]) == D(TINY)
        assert exact_sum([D(TOTAL).copy_negate(), D(BIG)]) == D(TINY).copy_negate()
        assert exact_sum([]) == 0
        assert exact_sum([D('999'), D('1')]) == D('1000')
        assert ctx.prec == 3
    assert str(getcontext()) == str(original)


@pytest.mark.parametrize('side', ['buy', 'sell'])
def test_worker_full_hedge_keeps_exact_total_and_zero_residual(side):
    class Venue:
        identity = NS(deployment='lighter-core-mainnet')
        async def order_status(self, _): return dict(status='filled', order_id='o')
        async def fills(self, _): return [fill('a', BIG), fill('b', TINY)]
    worker = object.__new__(Worker)
    worker.primary = worker.hedge = Venue()
    worker._save = lambda *a: None
    worker.checkpoint = lambda *a: None
    s = state(side)
    s['orders']['hedge'] = dict(client_id='h')
    s['primary_filled'] = TOTAL
    assert asyncio.run(worker._observe(s, 'hedge'))
    assert D(s['hedge_filled']) == D(TOTAL)
    assert D(s['residual_base']) == 0


@pytest.mark.parametrize('target,first,second,allowed', [
    (TOTAL, BIG, TINY, True),
    ('10000000000', '10000000000', TINY, False),
])
def test_ledger_exact_budget_survives_reopen(tmp_path, target, first, second, allowed):
    identity = Identity('lighter-core-mainnet', '123', 'offline-signer', 4)
    root = tmp_path / 'ledger'
    ledger = OrderLedger(root, identity)
    budget = dict(grant_id='exact-test', total_quantity=target, max_orders=2, mode=INDEPENDENT)
    try:
        ledger.bind_budget(budget)
        ledger.reserve(Order('0x'+'aa'*16, 'buy', D(first), D('1'), D('1'), 'LIMIT'), 10)
        ledger.status('0x'+'aa'*16, 'FILLED')
    finally: ledger.close()
    ledger = OrderLedger(root, identity)
    try:
        ledger.bind_budget(budget)
        order = Order('0x'+'bb'*16, 'buy', D(second), D('1'), D('1'), 'LIMIT')
        if allowed:
            assert ledger.reserve(order, 10, monotonic=True) == 11
            assert ledger.db.execute('SELECT COUNT(*) FROM orders').fetchone()[0] == 2
        else:
            with pytest.raises(Reject, match='budget'): ledger.reserve(order, 10, monotonic=True)
            assert ledger.db.execute('SELECT nonce FROM scope').fetchone()[0] == 10
            assert ledger.db.execute('SELECT COUNT(*) FROM orders').fetchone()[0] == 1
    finally: ledger.close()


def test_legacy_remaining_quantity_budget_exact():
    from funding_collector.stepwise import check_remaining_budget
    authority = NS(independent=False, max_quantity=D('10000000000'), max_notional=D('1E60'))
    with pytest.raises(Reject, match='remaining'):
        check_remaining_budget(authority, TINY, '1', [dict(quantity='10000000000', price='1')])
