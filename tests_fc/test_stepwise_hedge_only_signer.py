"""Real Core/RH SDK child guards; dummy keys and denied exchange networking only."""
import asyncio
from dataclasses import replace
import json
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from funding_collector.domain import Reject
from funding_collector.keystore import KeyStore
from funding_collector.signer_session import SignerSession, validate_stepwise_order, validate_stepwise_reservation
from funding_collector.supervised import load_config
from tests_fc.server_cost_sdk_probe import reader
from tests_fc.stepwise_sdk_probe import configuration
from tests_fc.test_stepwise_sequence_proof import Harness, staged_factory
from tests_fc.test_supervised import PASSWORD


def hedge_only_factory(spec, secret):
    bridge, _ = staged_factory(spec, secret)
    from funding_collector import supervised
    root = Path(spec.journal).parent
    def public(counter_spec):
        with (root/'public-reads.jsonl').open('a') as f:
            f.write(json.dumps(counter_spec.stepwise['role'] if counter_spec.stepwise else counter_spec.identity.deployment)+'\n')
        if ((root/'maker-public-outage').exists() and counter_spec.identity.deployment == 'lighter-core-mainnet'
                or (root/'hedge-public-outage').exists() and counter_spec.identity.deployment == 'lighter-rh-mainnet'):
            raise RuntimeError('counter public unavailable')
        return reader(counter_spec)
    supervised.public_snapshot = public
    return bridge, lambda: reader(spec)


class CoreRHHarness(Harness):
    def __init__(self, root, directional=True):
        raw, keys = configuration(root, 'lighter-core-mainnet', 'lighter-rh-mainnet')
        if directional:
            raw['intent']['stepwise'].update(pricing_rule='DIRECTIONAL_V1', reserve_bps='0', min_entry_edge_bps='0')
        path = root/'config.json'; path.write_text(json.dumps(raw))
        self.config = load_config(path, root/'private')
        self.root = Path(self.config.specs[0].journal).parent
        self.sessions = []
        for n, (spec, key) in enumerate(zip(self.config.specs, keys)):
            vault = KeyStore(root/f'vault-{n}'); vault.create(spec.identity, key, PASSWORD)
            self.sessions.append(SignerSession(vault, spec, factory=hedge_only_factory))
        for session in self.sessions: self.unlock(session)

    def order(self, leg, step=0):
        order = super().order(leg, step)
        return replace(order, reference_price=order.price) if (leg == 0 and
            self.config.specs[0].stepwise['policy'].get('pricing_rule') == 'DIRECTIONAL_V1') else order

    def outage(self):
        (self.root/'maker-public-outage').touch()
        (self.root/'public-reads.jsonl').write_text('')


@pytest.fixture
def rpc(tmp_path):
    h = CoreRHHarness(tmp_path)
    try: yield h
    finally: h.close()


def test_exact_full_primary_proof_allows_native_hedge_despite_maker_public_outage(rpc):
    rpc.submit(0); rpc.stage(0); rpc.reconcile(0)
    rpc.outage()
    assert rpc.submit(1)['status'] == 'ACK_ONLY'
    assert (rpc.root/'public-reads.jsonl').read_text() == ''
    counts, events = rpc.snapshot()
    assert counts == [1, 1]
    rows = [json.loads(line) for line in events.splitlines()]
    assert rows.count(['hedge', 'sign']) == rows.count(['hedge', 'send']) == 1
    rpc.denied(1)  # deterministic replay remains forbidden


@pytest.mark.parametrize('mode', ['missing', 'ack_only', 'partial', 'rejected', 'changed_quantity'])
def test_no_counter_book_does_not_replace_exact_primary_proof(rpc, mode):
    if mode != 'missing': rpc.submit(0)
    if mode in ('partial', 'rejected'):
        rpc.stage(0, 'open' if mode == 'partial' else 'rejected', '.01' if mode == 'partial' else '0')
        rpc.reconcile(0)
    if mode == 'changed_quantity':
        rpc.stage(0); rpc.reconcile(0)
        rpc.order = (lambda original: lambda leg, step=0:
                     replace(original(leg, step), quantity=original(leg, step).quantity / 2)
                     if leg == 1 else original(leg, step))(rpc.order)
    rpc.outage()
    rpc.denied(1)
    assert (rpc.root/'public-reads.jsonl').read_text() == ''


def test_directional_primary_still_requires_counter_public_book(rpc):
    (rpc.root/'hedge-public-outage').touch()
    rpc.denied(0)
    assert (rpc.root/'public-reads.jsonl').read_text().strip() == '"lighter-rh-mainnet"'


def test_legacy_hedge_still_requires_maker_public_book(tmp_path):
    rpc = CoreRHHarness(tmp_path, directional=False)
    try:
        rpc.submit(0); rpc.stage(0); rpc.reconcile(0)
        rpc.outage()
        rpc.denied(1)
        assert (rpc.root/'public-reads.jsonl').read_text().strip() == '"lighter-core-mainnet"'
    finally: rpc.close()


@pytest.mark.parametrize('tamper', ['request_quantity', 'grant'])
def test_no_counter_book_still_requires_unchanged_immutable_maker_evidence(rpc, tamper):
    import sqlite3
    rpc.submit(0); rpc.stage(0); rpc.reconcile(0)
    path = Path(rpc.config.specs[0].journal)/'orders.sqlite3'
    with sqlite3.connect(path) as db:
        if tamper == 'request_quantity':
            raw = db.execute('SELECT request FROM orders').fetchone()[0]
            request = dict(json.loads(raw), quantity='.01')
            db.execute('UPDATE orders SET request=?', (json.dumps(request),))
        else:
            raw = db.execute('SELECT evidence FROM stepwise_fills').fetchone()[0]
            proof = dict(json.loads(raw), grant='changed')
            db.execute('UPDATE stepwise_fills SET evidence=?', (json.dumps(proof),))
    rpc.outage()
    rpc.denied(1)
    assert (rpc.root/'public-reads.jsonl').read_text() == ''


@pytest.mark.parametrize('role,rule', [('primary', 'DIRECTIONAL_V1'), ('primary', None), ('hedge', None), ('forged', 'DIRECTIONAL_V1')])
def test_counter_none_outside_directional_hedge_fails_closed(rpc, role, rule):
    spec = rpc.config.specs[1]
    policy = dict(spec.stepwise['policy'])
    if rule is None: policy.pop('pricing_rule')
    grant = dict(spec.stepwise, role=role, policy=policy)
    spec = replace(spec, stepwise=grant)
    own = reader(spec)
    with pytest.raises(Reject): validate_stepwise_order(spec, NS(), own, None, rpc.order(1))
    with pytest.raises(Reject): validate_stepwise_reservation(spec, NS(), own, None, rpc.order(1), 0)
