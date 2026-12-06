"""Corrected own executable VWAP anchor; offline synthetic contracts only."""
from decimal import Decimal as D
import pytest
from funding_collector.stepwise import price_step, validate_policy
from funding_collector.domain import Reject
from tests_fc.test_stepwise_entry import policy, sample

RULE = 'OWN_VENUE_OFFSET_V1'


def test_own_hedge_without_counter_retains_exact_proof_and_budget_guards(tmp_path, monkeypatch):
    from dataclasses import replace
    from types import SimpleNamespace as NS
    from funding_collector import signer_session as signer
    from funding_collector.entry_cost_policy import materialize
    from funding_collector.stepwise_worker import client_id
    from funding_collector.live import Order, OrderLedger
    from tests_fc.test_stepwise_directional import approved_fixture
    raw, config, sources = approved_fixture(tmp_path)
    spec = materialize(config, raw, sources).specs[1]
    own = sample('101','102',asset=spec.asset_id)
    order = Order(client_id(spec.stepwise['scope'],spec.stepwise['intent_id'],0,'hedge'),
                  'sell',D('.1'),D('101'),D('101.5'),'MARKET')
    assert signer.validate_stepwise_order(spec, NS(), own, None, order) == 0
    for bad in (replace(order,quantity=D('.2')), replace(order,kind='LIMIT')):
        with pytest.raises(Reject): signer.validate_stepwise_order(spec, NS(), own, None, bad)
    primary = replace(spec,stepwise=dict(spec.stepwise,role='primary'))
    with pytest.raises(Reject): signer.validate_stepwise_order(primary, NS(), own, None, order)
    # Absence of the maker's confirmed journal still rejects BEFORE reservation.
    with __import__('contextlib').closing(OrderLedger(tmp_path/'hedge-ledger',spec.identity)) as ledger:
        ledger.bind_budget(signer.stepwise_budget(spec), guard=lambda o: None)
        with pytest.raises(Reject): signer.validate_stepwise_reservation(spec,ledger,own,None,order,0)
        assert ledger.db.execute('SELECT COUNT(*) FROM orders').fetchone()[0] == 0


def test_small_fresh_book_move_is_bounded_without_requiring_identical_snapshots(tmp_path):
    from types import SimpleNamespace as NS
    from funding_collector.entry_cost_policy import materialize
    from funding_collector.signer_session import validate_snapshot,validate_stepwise_order
    from funding_collector.stepwise_worker import client_id
    from funding_collector.live import Order
    from tests_fc.test_stepwise_directional import approved_fixture
    raw,config,sources=approved_fixture(tmp_path)
    spec=materialize(config,raw,sources).specs[0]
    own=sample('99.02','100.02',asset=spec.asset_id)
    counter=sample('101','102',asset=spec.stepwise['counter']['asset_id'])
    bridge=NS(market=own[0],authority=spec.authority())
    bridge.authority.max_slippage_bps=D('20')
    order=Order(client_id(spec.stepwise['scope'],spec.stepwise['intent_id'],0,'primary'),
                'buy',D('.1'),D('99.9'),D('100'),'LIMIT')
    assert validate_stepwise_order(spec,bridge,own,counter,order)==0
    validate_snapshot(bridge,own,order,stepwise_spec=spec)
    from dataclasses import replace
    with pytest.raises(Reject):validate_snapshot(bridge,own,replace(order,reference_price=D('90')),stepwise_spec=spec)
    with pytest.raises(Reject):validate_stepwise_order(spec,bridge,own,counter,replace(order,price=D('99.92')))
    with pytest.raises(Reject):validate_stepwise_order(spec,bridge,own,sample('99','100',asset=counter[0].market_id),order)


def own_policy():
    return dict(policy(), pricing_rule=RULE, maker_offset_bps='10', reserve_bps='0', min_entry_edge_bps='0')

@pytest.mark.parametrize('side,own,other,expected,reference', [
    ('buy', ('99','100'), ('101','102'), '99.9','100'),
    ('sell', ('100','101'), ('98','99'), '100.1','100'),
])
def test_own_executable_price_is_anchor_not_counter(side, own, other, expected, reference):
    q = price_step(own_policy(), side, D('.1'), sample(*own), sample(*other, asset=2))
    assert q is not None
    assert q['primary_price'] == D(expected)
    assert q['primary_reference'] == D(reference)


def test_server_default_materializes_explicit_own_rule(tmp_path):
    from funding_collector.entry_cost_policy import materialize
    from tests_fc.test_stepwise_directional import approved_fixture
    raw, config, sources = approved_fixture(tmp_path)
    resolved = materialize(config, raw, sources)
    assert resolved.intent['stepwise'] == dict(raw['intent']['stepwise'], pricing_rule=RULE,
        maker_offset_bps='10', maker_fee_bps='0.25', taker_fee_bps='3', reserve_bps='0', min_entry_edge_bps='0')


def test_worker_full_fill_hedges_fresh_without_maker_reader_or_new_edge(tmp_path):
    import asyncio
    from funding_collector.stepwise_worker import StepwiseWorker
    from tests_fc.test_stepwise_entry import venues
    p, h = venues()
    p.sample = sample('99','100')
    intent = dict(id='own-offset', quantity='.2', side='buy', stepwise=own_policy())
    filled = False
    def snapshots():
        if filled: raise AssertionError('maker reader forbidden after full fill')
        return p.sample, h.sample
    async def run():
        nonlocal filled
        with StepwiseWorker(tmp_path, p, h, snapshots=snapshots, hedge_snapshot=lambda: h.sample) as w:
            w.add(intent); w.arm('ARM EXACT SCOPED ORDERS', lifetime=60)
            await w.tick(intent['id'])
            assert len(p.calls) == 1 and p.calls[0].price == D('99.9') and not h.calls
            p.done.add(p.calls[0].client_id)
            h.sample = sample('98','99', asset=2)
            filled = True
            await w.tick(intent['id'])
            assert len(h.calls) == 1 and h.calls[0].price == D('98')
            assert h.calls[0].side == 'sell' and h.calls[0].quantity == D('.1')
    asyncio.run(run())


def test_signer_own_reference_validates_actual_own_vwap_not_midpoint(tmp_path):
    from dataclasses import replace
    from types import SimpleNamespace as NS
    from funding_collector.entry_cost_policy import materialize
    from funding_collector.signer_session import validate_snapshot
    from funding_collector.live import Order
    from tests_fc.test_stepwise_directional import approved_fixture
    raw, config, sources = approved_fixture(tmp_path)
    spec = materialize(config, raw, sources, pricing_rule='DIRECTIONAL_V1').specs[0]
    spec = replace(spec, stepwise=dict(spec.stepwise, policy=own_policy()))
    own = sample('99','100', asset=spec.asset_id)
    bridge = NS(market=own[0], authority=spec.authority())
    bridge.authority.max_slippage_bps = D('20')
    order = Order('0x'+'11'*16, 'buy', D('.1'), D('99.9'), D('100'), 'LIMIT')
    validate_snapshot(bridge, own, order, stepwise_spec=spec)
    with pytest.raises(Reject):
        validate_snapshot(bridge, own, replace(order, reference_price=D('90')), stepwise_spec=spec)


@pytest.mark.parametrize('side,other', [('buy',('100','101')),('buy',('99','100')),
                                      ('sell',('99','100')),('sell',('100','101'))])
def test_favorable_spread_is_required_before_offset_even_if_limit_would_be_cheaper(side, other):
    own = sample('99','100') if side == 'buy' else sample('100','101')
    assert price_step(own_policy(),side,D('.1'),own,sample(*other,asset=2)) is None


@pytest.mark.parametrize('value',['0','5','10.0',10,None])
def test_own_offset_is_fixed_versioned_and_cannot_be_forged(value):
    with pytest.raises(Reject): validate_policy(dict(own_policy(),maker_offset_bps=value))


def test_fees_do_not_gate_positive_raw_spread():
    high_cost = dict(own_policy(),maker_fee_bps='100',taker_fee_bps='100')
    q = price_step(high_cost,'buy',D('.1'),sample('99.99','100'),sample('100.01','100.02',asset=2))
    assert q is not None and q['primary_price'] == D('99.9')
    assert q['entry_advantage'] < 0


@pytest.mark.parametrize('side',['buy','sell'])
def test_own_anchor_uses_full_executable_depth_not_best_or_midpoint(side):
    import time
    from funding_collector.domain import Book
    market,_,meta=sample()
    rows={'bids':[dict(price='100',remaining_base_amount='.05'),dict(price='98',remaining_base_amount='1')],
          'asks':[dict(price='101',remaining_base_amount='.05'),dict(price='103',remaining_base_amount='1')]}
    own=(market,Book(rows,time.time()),meta)
    other=sample('110','111',asset=2) if side=='buy' else sample('89','90',asset=2)
    q=price_step(own_policy(),side,D('.1'),own,other)
    assert q['primary_reference'] == (D('102') if side=='buy' else D('99'))
    # The own-side post-only bound can make a deep-book quote more passive.
    assert q['primary_price'] == (D('100.99') if side=='buy' else D('100.01'))


@pytest.mark.parametrize('fault',['own_stale','hedge_stale','own_shallow','hedge_shallow'])
def test_own_rule_requires_fresh_full_depth_on_both_venues(fault):
    own,other=sample('99','100'),sample('101','102',asset=2)
    if fault=='own_stale':own[1].observed_at=0
    if fault=='hedge_stale':other[1].observed_at=0
    if fault=='own_shallow':own=sample('99','100',depth='.01')
    if fault=='hedge_shallow':other=sample('101','102',asset=2,depth='.01')
    assert price_step(own_policy(),'buy',D('.1'),own,other) is None


@pytest.mark.parametrize('rule',[None,'DIRECTIONAL_V1',RULE])
def test_all_saved_pricing_versions_restore_exact_grants(tmp_path, rule):
    from funding_collector.entry_cost_policy import materialize,persist_approval,load_approval
    from funding_collector.signer_session import stepwise_budget
    from tests_fc.test_stepwise_directional import approved_fixture
    raw,config,sources=approved_fixture(tmp_path)
    approved=materialize(config,raw,sources,pricing_rule=rule)
    persist_approval(tmp_path,approved.auto_cost)
    restored=load_approval(config,raw,tmp_path)
    assert restored.auto_cost == approved.auto_cost
    assert [stepwise_budget(s) for s in restored.specs] == [stepwise_budget(s) for s in approved.specs]
    assert ('maker_offset_bps' in restored.intent['stepwise']) is (rule==RULE)


def test_every_new_step_rechecks_spread_and_anchors_to_fresh_own_price(tmp_path):
    import asyncio
    from funding_collector.stepwise_worker import StepwiseWorker
    from tests_fc.test_stepwise_entry import venues
    p,h=venues();p.sample=sample('99','100')
    intent=dict(id='fresh-own-step',quantity='.2',side='buy',stepwise=own_policy())
    async def run():
        with StepwiseWorker(tmp_path,p,h,snapshots=lambda:(p.sample,h.sample),hedge_snapshot=lambda:h.sample) as w:
            w.add(intent);w.arm('ARM EXACT SCOPED ORDERS',lifetime=60)
            await w.tick(intent['id']);assert p.calls[0].price==D('99.9')
            p.done.add(p.calls[0].client_id);await w.tick(intent['id'])
            h.done.add(h.calls[0].client_id);await w.tick(intent['id'])
            p.sample=sample('109.9','110');h.sample=sample('109','110',asset=2)
            assert (await w.tick(intent['id']))['status']=='WAITING'
            assert len(p.calls)==1
            h.sample=sample('112','113',asset=2)
            await w.tick(intent['id'])
            assert len(p.calls)==2 and p.calls[1].price==D('110')*D('.999')
            assert p.calls[1].reference_price==D('110')
    asyncio.run(run())
