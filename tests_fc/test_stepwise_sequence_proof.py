"""Signer RPC sequencing: real offline SDK signatures, controlled authenticated reads."""
import asyncio
import json
import sqlite3
from decimal import Decimal as D
from pathlib import Path

import pytest
from funding_collector.domain import Reject
from funding_collector.live import Order
from funding_collector.signer_session import SignerSession
from funding_collector.keystore import KeyStore
from funding_collector.supervised import load_config
from funding_collector.stepwise_worker import client_id
from tests_fc.stepwise_sdk_probe import configuration, factory, HL
from tests_fc.test_supervised import PASSWORD


def staged_factory(spec, secret):
    """Only test fixture changes authenticated normalized reads; no parent evidence RPC."""
    bridge, snapshot = factory(spec, secret)
    root = Path(spec.journal).parent
    role = spec.stepwise['role']
    def event(kind):
        with (root / 'sdk-events.jsonl').open('a') as f:
            f.write(json.dumps([role, kind]) + '\n')
    if spec.identity.deployment == HL:
        import hyperliquid.utils.signing as signing
        original_sign = signing.sign_l1_action
        def sign(*args, **kwargs):
            event('sign'); return original_sign(*args, **kwargs)
        signing.sign_l1_action = sign
        original_send = bridge.exchange.post
        def send(*args, **kwargs):
            event('send'); return original_send(*args, **kwargs)
        bridge.exchange.post = send
    else:
        original_sign = bridge.signer.sign_create_order
        def sign(**kwargs):
            event('sign'); return original_sign(**kwargs)
        bridge.signer.sign_create_order = sign
        original_send = bridge.signer.tx_api.send_tx
        async def send(**kwargs):
            event('send'); return await original_send(**kwargs)
        bridge.signer.tx_api.send_tx = send
    original_status, original_fills = bridge.order_status, bridge.fills
    def stage():
        p = root / (role + '-stage.json')
        return json.loads(p.read_text()) if p.exists() else {'status': 'open', 'quantity': '0'}
    async def status(cid):
        result = await original_status(cid)
        control = stage()
        result.update(status=control['status'], filled_base=control.get('reported', control['quantity']))
        if control.get('order_id') is not None: result['order_id'] = control['order_id']
        return result
    async def fills(oid):
        rows = await original_fills(oid)
        control = stage()
        if not D(control['quantity']): return []
        rows[0]['quantity'] = control['quantity']
        if control.get('split'):
            first = dict(rows[0], id=rows[0]['id'] + '-a', quantity='.01')
            rows = [first] if D(control['quantity']) == D('.01') else [first, dict(first, id=first['id'] + '-b')]
        if control.get('price'): rows[0]['price'] = control['price']
        if control.get('duplicate'): rows.append(dict(rows[0]))
        return rows
    bridge.order_status, bridge.fills = status, fills
    return bridge, snapshot


class Harness:
    def __init__(self, root):
        raw, keys = configuration(root, HL, 'lighter-core-mainnet')
        p = root / 'config.json'; p.write_text(json.dumps(raw))
        self.config = load_config(p, root / 'private')
        self.root = Path(self.config.specs[0].journal).parent
        self.sessions = []
        for n, (spec, key) in enumerate(zip(self.config.specs, keys)):
            vault = KeyStore(root / f'vault-{n}'); vault.create(spec.identity, key, PASSWORD)
            self.sessions.append(SignerSession(vault, spec, factory=staged_factory))
        for session in self.sessions: self.unlock(session)
    def unlock(self, session):
        session.unlock(PASSWORD, confirmation='ARM EXACT SCOPED ORDERS', lifetime=90)
    def stage(self, leg, status='filled', quantity='.02', **extra):
        role = 'primary' if leg == 0 else 'hedge'
        (self.root / (role + '-stage.json')).write_text(json.dumps(dict(status=status, quantity=quantity, **extra)))
    def order(self, leg, step=0):
        spec = self.config.specs[leg]; role = spec.stepwise['role']
        return Order(client_id(spec.stepwise['scope'], 'sdk-v2', step, role),
                     'buy' if leg == 0 else 'sell', D('.02'),
                     D('3000.9' if leg == 0 else '3010'), D('3000' if leg == 0 else '3011'),
                     'LIMIT' if leg == 0 else 'MARKET')
    def submit(self, leg, step=0):
        return asyncio.run(self.sessions[leg].submit(self.order(leg, step)))
    def reconcile(self, leg, step=0):
        s = self.sessions[leg]
        status = asyncio.run(s.order_status(self.order(leg, step).client_id))
        return asyncio.run(s.fills(status['order_id']))
    def snapshot(self):
        counts = []
        for spec in self.config.specs:
            with sqlite3.connect(str(spec.journal) + '/orders.sqlite3') as db:
                counts.append(db.execute('SELECT COUNT(*) FROM orders').fetchone()[0])
        p = self.root / 'sdk-events.jsonl'
        return counts, p.read_text() if p.exists() else ''
    def denied(self, leg, step=0):
        before = self.snapshot()
        with pytest.raises(Reject): self.submit(leg, step)
        assert self.snapshot() == before, 'denied advance must not reserve, sign or send'
    def close(self):
        for s in self.sessions: s.close(); s.vault.lock()


@pytest.fixture
def rpc(tmp_path):
    h = Harness(tmp_path)
    try: yield h
    finally: h.close()


def test_resting_ack_without_reads_cannot_authorize_hedge(rpc):
    assert rpc.submit(0)['status'] == 'ACK_ONLY'
    rpc.denied(1)


@pytest.mark.parametrize('status,quantity,extra', [
    ('open', '0', {}),
    ('open', '.01', {}),
    ('filled', '0', {}),
    ('filled', '.01', {}),
    ('rejected', '0', {}),
    ('open', '.02', {}),
    ('filled', '.02', {'reported': '.01'}),
    ('filled', '.02', {'duplicate': True}),
])
def test_primary_incomplete_or_contradictory_reads_never_authorize_hedge(rpc, status, quantity, extra):
    rpc.submit(0)
    rpc.stage(0, status, quantity, **extra)
    if extra:
        with pytest.raises(Reject): rpc.reconcile(0)
    else:
        rpc.reconcile(0)
    rpc.denied(1)


@pytest.mark.parametrize('mode', ['ack_no_reads', 'partial', 'rejected', 'missing_trades', 'status_only'])
def test_hedge_without_full_proof_cannot_authorize_next_maker(rpc, mode):
    rpc.submit(0); rpc.stage(0); rpc.reconcile(0)
    rpc.submit(1)
    if mode != 'ack_no_reads':
        status, quantity = {'partial': ('open', '.01'), 'rejected': ('rejected', '0'),
                            'missing_trades': ('filled', '0'), 'status_only': ('filled', '.02')}[mode]
        rpc.stage(1, status, quantity)
        if mode == 'status_only':
            asyncio.run(rpc.sessions[1].order_status(rpc.order(1).client_id))
        else: rpc.reconcile(1)
    rpc.denied(0, 1)


@pytest.mark.parametrize('change', ['lost', 'changed', 'order_id', 'status'])
def test_authenticated_history_contradiction_revokes_proof_durably(rpc, change):
    rpc.submit(0); rpc.stage(0); rpc.reconcile(0)
    if change == 'lost': rpc.stage(0, quantity='0', reported='.02')
    elif change == 'changed': rpc.stage(0, price='3000.8')
    elif change == 'order_id': rpc.stage(0, order_id=999)
    else: rpc.stage(0, status='rejected')
    with pytest.raises(Reject): rpc.reconcile(0)
    rpc.unlock(rpc.sessions[0])
    rpc.denied(1)


def test_full_proof_replay_restart_allows_one_hedge_then_next_maker(rpc):
    rpc.submit(0); rpc.stage(0); rpc.reconcile(0)
    rpc.reconcile(0)  # identical reads neither add quantity nor consume budget
    rpc.unlock(rpc.sessions[0])
    rpc.submit(1); rpc.stage(1); rpc.reconcile(1)
    rpc.reconcile(1)
    rpc.unlock(rpc.sessions[1])
    rpc.submit(0, 1)
    counts, events = rpc.snapshot()
    assert counts == [2, 1]
    rows = [json.loads(line) for line in events.splitlines()]
    assert rows.count(['primary', 'sign']) == rows.count(['primary', 'send']) == 2
    assert rows.count(['hedge', 'sign']) == rows.count(['hedge', 'send']) == 1
    rpc.denied(1)  # deterministic ID replay still cannot reserve/sign/send again


def test_fills_without_authenticated_status_cannot_manufacture_proof(rpc):
    rpc.submit(0); rpc.stage(0)
    with pytest.raises(Reject): asyncio.run(rpc.sessions[0].fills(1))
    rpc.denied(1)


def test_growing_immutable_trade_history_can_reconcile_partial_to_full(rpc):
    rpc.submit(0); rpc.stage(0, 'open', '.01', split=True); rpc.reconcile(0)
    rpc.stage(0, split=True); rpc.reconcile(0)
    rpc.submit(1); rpc.stage(1); rpc.reconcile(1)
    rpc.submit(0, 1)
    assert rpc.snapshot()[0] == [2, 1]


def test_full_proof_is_bound_to_exact_request_and_immutable_grant(rpc):
    from dataclasses import replace
    from funding_collector.signer_session import require_stepwise_fill_proof
    rpc.submit(0); rpc.stage(0); rpc.reconcile(0)
    spec = rpc.config.specs[0]; ident = rpc.order(0).client_id
    with sqlite3.connect(Path(spec.journal).as_uri() + '/orders.sqlite3?mode=ro', uri=True) as db:
        request = json.loads(db.execute('SELECT request FROM orders WHERE id=?', (ident,)).fetchone()[0])
        require_stepwise_fill_proof(db, spec, ident, request)
        with pytest.raises(Reject): require_stepwise_fill_proof(db, replace(spec, max_notional='499'), ident, request)
        with pytest.raises(Reject): require_stepwise_fill_proof(db, spec, ident, dict(request, price='3000.8'))
        with pytest.raises(Reject): require_stepwise_fill_proof(db, spec, rpc.order(0, 1).client_id, request)
