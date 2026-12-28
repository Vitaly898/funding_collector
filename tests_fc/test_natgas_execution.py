"""Core/RH NATGAS: real signer subprocesses, synthetic books and SDK transports."""
from decimal import Decimal
import time

import pytest

from funding_collector.live_web_service import LiveService
from funding_collector.signer_session import SignerSession
from tests_fc.stepwise_sdk_probe import configuration, factory
from tests_fc.test_dynamic_native import dynamic_adapters
from tests_fc.test_supervised import PASSWORD


def public(root, deployment):
    if deployment == 'lighter-rh-mainnet':
        return dynamic_adapters(root, deployment, symbol='NATGAS', bid='2.55', ask='2.56')
    return dynamic_adapters(root, deployment, symbol='NATGAS')


def reader(spec):
    return public(spec.artifacts, spec.identity.deployment).snapshot(spec.symbol)


def natgas_factory(spec, secret):
    bridge, snapshot = factory(spec, secret, public_source=public)
    from funding_collector import supervised
    supervised.public_snapshot = reader
    sign = bridge.signer.sign_create_order
    def check_order(**kwargs):
        primary = spec.stepwise['role'] == 'primary'
        assert kwargs['is_ask'] == (not primary)
        assert kwargs['time_in_force'] == (2 if primary else 0)
        assert kwargs['base_amount'] * bridge.market.size_step == 10
        if not primary:
            assert kwargs['price'] * bridge.market.price_step == Decimal('2.55')  # live bid, not the $10 wire floor
        return sign(**kwargs)
    bridge.signer.sign_create_order = check_order
    if spec.stepwise['role'] == 'primary':
        api = bridge.signer.order_api
        inactive, trades = api.account_inactive_orders, api.trades
        reads = 0
        terminal_history_reads = 0

        async def status(**kwargs):
            nonlocal reads
            result = await inactive(**kwargs)
            reads += 1
            if reads == 1:
                result.orders[0].status = 'open'
                result.orders[0].filled_base_amount = '4'
            return result

        async def history(**kwargs):
            from copy import copy
            nonlocal terminal_history_reads
            result = await trades(**kwargs)
            trade = result.trades[0]
            assert not trade.is_maker_ask and Decimal(trade.size) == 10
            trade.size = '4'
            trade.usd_amount = str(4 * Decimal(trade.price))
            # A cancel can also read status. Delay the *trade feed* until
            # after the worker actually observes an incomplete terminal history.
            if reads >= 2:
                terminal_history_reads += 1
            if terminal_history_reads >= 2 and spec.stepwise['intent_id'] != 'history-missing':
                rest = copy(trade)
                rest.trade_id += 1
                rest.size = '6'
                rest.usd_amount = str(6 * Decimal(rest.price))
                result.trades.append(rest)
            return result

        api.account_inactive_orders = status
        api.trades = history
    elif spec.stepwise['intent_id'] == 'hedge-slippage':
        api = bridge.signer.order_api
        inactive, trades = api.account_inactive_orders, api.trades

        async def canceled(**kwargs):
            result = await inactive(**kwargs)
            result.orders[0].status = 'canceled-too-much-slippage'
            result.orders[0].filled_base_amount = '0.0000'
            return result

        async def empty_history(**kwargs):
            assert (kwargs['sort_by'], kwargs['sort_dir']) == ('timestamp', 'desc')
            result = await trades(**kwargs)
            if kwargs['order_index'] == 1:  # second IOC fills at the fresh quote
                result.trades = []
            return result

        api.account_inactive_orders = canceled
        api.trades = empty_history
    return bridge, snapshot


def service(root):
    return LiveService(root, public_reader=reader,
                       session_factory=lambda vault, spec: SignerSession(vault, spec, factory=natgas_factory))


def configure(app, root, ident):
    raw, keys = configuration(root, 'lighter-core-mainnet', 'lighter-rh-mainnet')
    for leg in raw['legs']:
        leg.update(symbol='NATGAS', max_quantity='10')
    raw['intent'] = dict(id=ident, side='buy', quantity='10', stepwise=dict(
        mode='DN_PRIVATE_INDEPENDENT_V1', total_target='10', per_order_step='10'))
    if ident == 'hedge-slippage':
        # Current browser entry grant permits a fresh IOC after a proven zero.
        # An older fixed one-order grant cannot authorize a second submission.
        raw['intent']['stepwise']['maker_timeout_seconds'] = 60
    app.configure(raw)
    for n, key in enumerate(keys):
        app.setup(n, key, PASSWORD)


@pytest.mark.parametrize('ident', ['history-delayed', 'history-missing', 'hedge-slippage'])
def test_core_fill_history_before_rh_hedge(tmp_path, ident):
    app = service(tmp_path/'web')
    try:
        configure(app, tmp_path, ident)
        app.launch(ident, True, authority_id='a'*64, epoch=app._epoch)
        deadline = time.monotonic() + 30
        while app.status()['running'] and time.monotonic() < deadline:
            time.sleep(.05)
        state = app.status()['state']
        events = [entry['event'] for entry in state['journal']]
        assert events.count('write_ahead_primary') == 1
        if ident == 'history-missing':
            assert state['status'] == 'ATTENTION'
            assert events[-1] == 'primary_trade_history_incomplete'
            assert Decimal(state['primary_filled']) == 4
            assert 'write_ahead_hedge' not in events
        elif ident == 'hedge-slippage':
            assert state['status'] == 'COMPLETED_CONFIRMED' and 'failure' not in state
            assert events.count('write_ahead_hedge') == 2
            assert 'hedge_canceled_slippage' in events
            assert Decimal(state['primary_filled']) == Decimal(state['hedge_filled']) == 10
        else:
            assert state['status'] == 'COMPLETED_CONFIRMED', state
            assert events.count('write_ahead_hedge') == 1
            assert events.index('primary_awaiting_trade_history') < events.index('write_ahead_hedge')
            assert Decimal(state['primary_filled']) == Decimal(state['hedge_filled']) == 10
            assert Decimal(state['residual_base']) == 0
    finally:
        app.close()
