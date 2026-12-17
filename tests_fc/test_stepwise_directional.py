"""Directional pricing offline contracts: no exchange or order transport."""
from decimal import Decimal as D
import pytest
from funding_collector.stepwise import price_step
from tests_fc.test_stepwise_entry import policy, sample


def approved_fixture(tmp_path):
    import json
    import time
    from dataclasses import asdict
    from funding_collector.keystore import _binding
    from funding_collector.supervised import load_config
    from tests_fc.test_server_entry_policy import auto_config
    raw = auto_config()
    raw['legs'][0]['identity'] = asdict(_binding('lighter-rh-mainnet', '124', 4, '04' * 40))
    path = tmp_path / 'public.json'
    path.write_text(json.dumps(raw))
    config = load_config(path, tmp_path)
    sources = [dict(source='lighter.accountLimits', identity=asdict(s.identity), symbol=s.symbol,
                    asset_id=s.asset_id, product='linear_perpetual', unit='bps', maker_fee_bps='0.25',
                    taker_fee_bps='3', tier='premium', observed_at=time.time()) for s in config.specs]
    return raw, config, sources


def test_legacy_sidecar_restores_identical_policy_grant_and_budget(tmp_path):
    import json
    from dataclasses import replace
    from funding_collector.entry_cost_policy import materialize, persist_approval, load_approval
    from funding_collector.signer_session import stepwise_budget
    from funding_collector.live import OrderLedger
    raw, config, sources = approved_fixture(tmp_path)
    # Handcrafted pre-directional approval, not a migrated new policy.
    legacy_policy = dict(raw['intent']['stepwise'], maker_fee_bps='0.25', taker_fee_bps='3',
                         reserve_bps='10', min_entry_edge_bps='5')
    base = materialize(config, raw, sources)
    approval = dict(base.auto_cost, policy=legacy_policy)
    legacy = replace(base, auto_cost=approval, intent=dict(base.intent, stepwise=legacy_policy),
                     specs=tuple(replace(s, stepwise=dict(s.stepwise, policy=legacy_policy, server_auto=approval))
                                 for s in base.specs))
    persist_approval(tmp_path, approval)
    grants = [stepwise_budget(s) for s in legacy.specs]
    with __import__('contextlib').closing(OrderLedger(tmp_path/'ledger', legacy.specs[0].identity)) as ledger:
        ledger.bind_budget(grants[0], guard=lambda order: None)
        before = ledger.db.execute('SELECT value FROM budget').fetchone()[0]
        restored = load_approval(config, raw, tmp_path)
        assert restored.auto_cost == approval
        assert [stepwise_budget(s) for s in restored.specs] == grants
        ledger.bind_budget(stepwise_budget(restored.specs[0]), guard=lambda order: None)
        assert ledger.db.execute('SELECT value FROM budget').fetchone()[0] == before
    assert json.loads((tmp_path/'entry-cost-policy.json').read_text()) == approval


def directional():
    return dict(policy(), pricing_rule='DIRECTIONAL_V1')


@pytest.mark.parametrize('side,bid,ask', [('buy', '90', '91'), ('sell', '110', '111')])
def test_far_directional_quote_passes_authority_without_relaxing_hedge(tmp_path, side, bid, ask):
    from dataclasses import replace
    from types import SimpleNamespace as NS
    from funding_collector.entry_cost_policy import materialize
    from funding_collector.signer_session import validate_stepwise_order, validate_snapshot
    from funding_collector.stepwise_worker import client_id
    from funding_collector.live import Order
    raw, config, sources = approved_fixture(tmp_path)
    raw['intent']['side'] = side
    config = replace(config, intent=dict(config.intent, side=side))
    spec = materialize(config, raw, sources, pricing_rule='DIRECTIONAL_V1').specs[0]
    own = sample(asset=spec.asset_id)
    counter = sample(bid, ask, asset=spec.stepwise['counter']['asset_id'])
    q = price_step(spec.stepwise['policy'], side, D('.1'), own, counter)
    order = Order(client_id(spec.stepwise['scope'], spec.stepwise['intent_id'], 0, 'primary'),
                  side, D('.1'), q['primary_price'], q['primary_reference'], 'LIMIT')
    authority = spec.authority()
    authority.arm('ARM EXACT SCOPED ORDERS', lifetime=10)
    bridge = NS(market=own[0], authority=authority)
    assert validate_stepwise_order(spec, bridge, own, counter, order) == 0
    authority.check(spec.identity, spec.symbol, spec.asset_id, order)
    validate_snapshot(bridge, own, order, stepwise_spec=spec)
    # The same reference is NOT accepted without trusted directional scope.
    from funding_collector.domain import Reject
    with pytest.raises(Reject):
        validate_snapshot(bridge, own, order)



@pytest.mark.parametrize('side,bid,ask,expected', [
    ('buy', '99', '100', '98.99'),
    ('sell', '102', '103', '103.01'),
    ('buy', '100', '101', '99.99'),
    ('sell', '100', '101', '101.01'),
])
def test_directional_far_resting_and_fee_losing_edge(side, bid, ask, expected):
    own = sample()
    other = sample(bid, ask, asset=2)
    q = price_step(directional(), side, D('.1'), own, other)
    assert q is not None
    assert q['primary_price'] == D(expected)
    assert q['primary_price'] < q['hedge_vwap'] if side == 'buy' else q['primary_price'] > q['hedge_vwap']
    assert q['entry_advantage'] < q['minimum_edge']
    # The unversioned full policy must retain its original after-cost waiting gate.
    assert price_step(policy(), side, D('.1'), own, other) is None


@pytest.mark.parametrize('side', ['buy', 'sell'])
def test_directional_uses_full_step_vwap_and_post_only_bound(side):
    import time
    from funding_collector.domain import Book
    own = sample()
    market, _, meta = sample(asset=2)
    levels = [('102', '.01'), ('90', '10')] if side == 'buy' else [('99', '.01'), ('111', '10')]
    hedge_side = 'bids' if side == 'buy' else 'asks'
    raw = {'bids': [dict(price='98', remaining_base_amount='10')],
           'asks': [dict(price='103', remaining_base_amount='10')]}
    raw[hedge_side] = [dict(price=p, remaining_base_amount=q) for p,q in levels]
    other = (market, Book(raw, time.time()), meta)
    q = price_step(directional(), side, D('.1'), own, other)
    assert q is not None
    assert q['hedge_vwap'] == (D('91.2') if side == 'buy' else D('109.8'))
    assert q['primary_price'] == (D('91.19') if side == 'buy' else D('109.81'))
    assert q['primary_price'] < D('101') if side == 'buy' else q['primary_price'] > D('100')


@pytest.mark.parametrize('side,hedge_bid,hedge_ask,expected', [
    ('buy', '99.995', '100.005', '99.99'),
    ('sell', '100.995', '101.005', '101.01'),
    ('buy', '110', '111', '100.99'),
    ('sell', '90', '91', '100.01'),
])
def test_directional_tick_and_own_book_strict_bounds(side, hedge_bid, hedge_ask, expected):
    other = sample(hedge_bid, hedge_ask, asset=2)
    other[0].price_step = D('.001')  # Countervenue may have a finer tick than maker.
    q = price_step(directional(), side, D('.1'), sample(), other)
    assert q['primary_price'] == D(expected)


@pytest.mark.parametrize('side,price,expected', [
    ('buy', '1234.5', '1234.4'), ('sell', '1234.5', '1234.6'),
    ('buy', '100000', '99999'), ('sell', '99999.9', '100000'),
    ('buy', '0.12345', '0.1234'), ('sell', '0.12345', '0.1235'),
])
def test_directional_hl_significant_digits(side, price, expected):
    import time
    from funding_collector.domain import Instrument, Book
    def snapshot(bid, ask, asset):
        from funding_collector.entropy import HyperCoreInstrument
        market = HyperCoreInstrument('ETH', asset, 'ETH', 'USD', 'linear_perpetual', 'base', 1,
                            True, '.01', '.000001', '.01', 0)
        market.sz_decimals = 2
        book = Book({k: [dict(price=str(v), remaining_base_amount='10')]
                     for k,v in [('bids', bid), ('asks', ask)]}, time.time())
        return market, book, {}
    value = D(price)
    own = snapshot(value / 2, value * 2, 1)
    other = snapshot(value, value * 2, 2) if side == 'buy' else snapshot(value / 2, value, 2)
    q = price_step(directional(), side, D('.1'), own, other, deployment='hyperliquid-mainnet-native')
    assert q['primary_price'] == D(expected)
    assert q['primary_price'] < value if side == 'buy' else q['primary_price'] > value


@pytest.mark.parametrize('fault', ['own_stale', 'hedge_stale', 'own_depth', 'hedge_depth', 'zero_bound'])
def test_directional_invalid_depth_never_quotes(fault):
    import time
    own, other = sample(), sample('99', '100', asset=2)
    if fault == 'own_stale': own[1].observed_at = time.time() - 4
    if fault == 'hedge_stale': other[1].observed_at = time.time() - 4
    if fault == 'own_depth': own = sample(depth='.01')
    if fault == 'hedge_depth': other = sample('99', '100', depth='.01', asset=2)
    if fault == 'zero_bound': other = sample('.001', '.002', asset=2)
    assert price_step(directional(), 'buy', D('.1'), own, other) is None


@pytest.mark.parametrize('rule', [None, '', 'DIRECTIONAL_V2', False])
def test_unknown_explicit_pricing_rule_fails_closed(rule):
    from funding_collector.domain import Reject
    with pytest.raises(Reject, match='pricing rule'):
        price_step(dict(directional(), pricing_rule=rule), 'buy', D('.1'), sample(), sample(asset=2))


@pytest.mark.parametrize('fault', ['equal_hedge', 'cross_own', 'reference', 'quantity', 'side',
                                   'id', 'stale_own', 'stale_hedge', 'depth', 'metadata',
                                   'actual_notional', 'expired'])
def test_directional_signer_tampering_rejected_before_reservation(tmp_path, fault):
    import time
    from dataclasses import replace
    from types import SimpleNamespace as NS
    from funding_collector.entry_cost_policy import materialize
    from funding_collector.signer_session import validate_stepwise_order, validate_snapshot, stepwise_budget
    from funding_collector.stepwise_worker import client_id
    from funding_collector.live import Order, OrderLedger
    from funding_collector.domain import Reject
    raw, config, sources = approved_fixture(tmp_path)
    side = 'sell' if fault == 'actual_notional' else 'buy'
    config = replace(config, intent=dict(config.intent, side=side))
    spec = materialize(config, raw, sources, pricing_rule='DIRECTIONAL_V1').specs[0]
    own = sample(asset=spec.asset_id)
    counter = sample('110','111',asset=spec.stepwise['counter']['asset_id']) if side == 'sell' or fault == 'cross_own' else sample('90','91',asset=spec.stepwise['counter']['asset_id'])
    q = price_step(spec.stepwise['policy'], side, D('.1'), own, counter)
    order = Order(client_id(spec.stepwise['scope'], spec.stepwise['intent_id'], 0, 'primary'),
                  side, D('.1'), q['primary_price'], q['primary_reference'], 'LIMIT')
    if fault == 'equal_hedge': order = replace(order, price=q['hedge_vwap'], reference_price=q['hedge_vwap'])
    if fault == 'cross_own': order = replace(order, price=D('101'), reference_price=D('101'))
    if fault == 'reference': order = replace(order, reference_price=order.price + D('.01'))
    if fault == 'quantity': order = replace(order, quantity=D('.2'))
    if fault == 'side': order = replace(order, side='sell')
    if fault == 'id': order = replace(order, client_id='0x'+'77'*16)
    if fault == 'stale_own': own[1].observed_at = time.time() - 4
    if fault == 'stale_hedge': counter[1].observed_at = time.time() - 4
    if fault == 'depth': counter[1].sides['bids'] = [(D('90'),D('.01'))]
    if fault == 'metadata': counter[0].market_id = 999
    authority = spec.authority()
    authority.arm('ARM EXACT SCOPED ORDERS', lifetime=10)
    if fault == 'actual_notional': authority.max_notional = D('10.5')
    if fault == 'expired': authority.lock()
    bridge = NS(market=own[0], authority=authority)
    def guard(o):
        validate_stepwise_order(spec, bridge, own, counter, o)
        validate_snapshot(bridge, own, o, stepwise_spec=spec)
        authority.check(spec.identity, spec.symbol, spec.asset_id, o)
    with __import__('contextlib').closing(OrderLedger(tmp_path/'ledger',spec.identity)) as ledger:
        ledger.bind_budget(stepwise_budget(spec), guard=guard)
        with pytest.raises(Reject): ledger.reserve(order, 1)
        assert ledger.db.execute('SELECT COUNT(*) FROM orders').fetchone()[0] == 0


@pytest.mark.parametrize('role,kind', [('hedge','MARKET'), ('primary','MARKET')])
def test_directional_never_relaxes_ioc_reference(tmp_path, role, kind):
    from dataclasses import replace
    from types import SimpleNamespace as NS
    from funding_collector.entry_cost_policy import materialize
    from funding_collector.signer_session import validate_snapshot
    from funding_collector.live import Order
    from funding_collector.domain import Reject
    raw, config, sources = approved_fixture(tmp_path)
    spec = materialize(config, raw, sources, pricing_rule='DIRECTIONAL_V1').specs[0]
    spec = replace(spec, stepwise=dict(spec.stepwise, role=role))
    own = sample(asset=spec.asset_id)
    bridge = NS(market=own[0], authority=spec.authority())
    order = Order('0x'+'88'*16, 'buy', D('.1'), D('110'), D('110'), kind)
    with pytest.raises(Reject, match='reference price differs'):
        validate_snapshot(bridge, own, order, stepwise_spec=spec)


@pytest.mark.parametrize('rule', [None, 'DIRECTIONAL_V1'])
def test_pricing_rule_is_immutable_in_budget_and_fee_bound_survives_reload(tmp_path, rule):
    import copy
    from dataclasses import replace
    from funding_collector.entry_cost_policy import materialize, persist_approval, load_approval, require_fee_bound
    from funding_collector.signer_session import stepwise_budget
    from funding_collector.live import OrderLedger
    from funding_collector.domain import Reject
    raw, config, sources = approved_fixture(tmp_path)
    approved = materialize(config, raw, sources, pricing_rule=rule)
    persist_approval(tmp_path, approved.auto_cost)
    restored = load_approval(config, raw, tmp_path)
    assert restored.auto_cost == approved.auto_cost
    assert [stepwise_budget(s) for s in restored.specs] == [stepwise_budget(s) for s in approved.specs]
    for spec, fee in zip(restored.specs, sources):
        assert require_fee_bound(spec, fee) == fee
        name = 'maker_fee_bps' if spec.stepwise['role'] == 'primary' else 'taker_fee_bps'
        with pytest.raises(Reject, match='exceeds immutable approval'):
            require_fee_bound(spec, dict(fee, **{name:'4'}))
    spec = restored.specs[0]
    changed = copy.deepcopy(spec.stepwise)
    if rule is None: changed['policy']['pricing_rule'] = 'DIRECTIONAL_V1'
    else: del changed['policy']['pricing_rule']
    original_budget = stepwise_budget(spec)
    changed_budget = stepwise_budget(replace(spec, stepwise=changed))
    assert changed_budget['grant_id'] != original_budget['grant_id']
    with __import__('contextlib').closing(OrderLedger(tmp_path/'ledger',spec.identity)) as ledger:
        ledger.bind_budget(original_budget, guard=lambda o: None)
        with pytest.raises(Reject): ledger.bind_budget(changed_budget, guard=lambda o: None)


def test_directional_zero_costs_are_explicit_and_do_not_change_price():
    p = directional()
    zero = dict(p, maker_fee_bps='0', taker_fee_bps='0', reserve_bps='0', min_entry_edge_bps='0')
    assert price_step(zero, 'buy', D('.1'), sample(), sample('99','100',asset=2))['primary_price'] == D('98.99')
    expensive = dict(p, maker_fee_bps='100', taker_fee_bps='100', reserve_bps='100', min_entry_edge_bps='100')
    assert price_step(expensive, 'buy', D('.1'), sample(), sample('99','100',asset=2))['primary_price'] == D('98.99')
