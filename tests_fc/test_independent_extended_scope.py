"""Offline real Extended SDK models/factory; public dummy Stark key 1 only."""
import asyncio

import pytest

from funding_collector.domain import Reject
from funding_collector.extended import normalize_market
from funding_collector.signer_factory import sdk_factory
from funding_collector.signer_session import SessionSpec
from tests_fc.test_extended_integration import bundle, identity
from tests_fc.test_extended_private_worker import HTTP, order_row, sdk_market, trade_row

MODE = 'DN_PRIVATE_INDEPENDENT_V1'


def position_row(**changes):
    return dict(dict(id=1, accountId=23, market='ETH-USD', status='OPENED', side='SHORT',
                     leverage='1', size='.02', value='36', openPrice='1800', markPrice='1800',
                     unrealisedPnl='0', realisedPnl='0', createdAt=1, updatedAt=1), **changes)


@pytest.fixture(params=[True])
def bridge(tmp_path, monkeypatch, request):
    monkeypatch.setattr('socket.socket.connect', lambda *a, **k: pytest.fail('network forbidden'))
    http = HTTP()
    spec = SessionSpec(identity(), 'ETH', 2, '1', '5000', '50',
                       str(tmp_path / 'journal'), str(tmp_path / 'metadata'),
                       fee_rate_cap='.0005',
                       stepwise={'policy': {'mode': MODE}} if request.param else None)

    class Public:
        def snapshot(self, symbol):
            assert symbol == 'ETH-USD'
            return normalize_market(sdk_market()), None, None

    adapter, _ = sdk_factory(spec, bundle(), public_factory=lambda *a: Public(),
                             http_session_factory=lambda: http)
    assert adapter.authority.independent is request.param
    asyncio.run(adapter.registration())
    yield adapter, http
    adapter.close()


@pytest.mark.parametrize('method,route,selected,foreign,expected', [
    ('positions', 'user/positions', position_row(), position_row(id=2, market='BTC-USD'),
     [dict(symbol='ETH', quantity='-0.02')]),
    ('open_orders', 'user/orders', order_row(), order_row(id=43, market='BTC-USD'),
     [dict(order_id=42, client_id='0x' + 'a' * 32, symbol='ETH', quantity='0.02',
           status='PARTIALLY_FILLED')]),
])
def test_independent_accountwide_reads_keep_only_selected_market(bridge, method, route,
                                                                selected, foreign, expected):
    adapter, http = bridge
    http.routes['GET', route] = {'status': 'OK', 'data': [foreign, selected]}
    assert asyncio.run(getattr(adapter, method)()) == expected
    assert http.calls[-1][2]['params'] is None  # Real account-wide route, no fake market filter.
    assert not [call for call in http.calls if call[0] != 'GET']
    assert adapter.ledger.db.execute('SELECT COUNT(*) FROM orders').fetchone()[0] == 0


@pytest.mark.parametrize('method,row', [('positions', position_row), ('open_orders', order_row)])
@pytest.mark.parametrize('market', ['ETH-USD', 'BTC-USD'])
def test_independent_wrong_account_rejected_before_market_filter(bridge, method, row, market):
    adapter, http = bridge
    route = 'user/positions' if method == 'positions' else 'user/orders'
    http.routes['GET', route] = {'status': 'OK', 'data': [row(accountId=24, market=market)]}
    with pytest.raises(Reject, match='account/market identity'):
        asyncio.run(getattr(adapter, method)())


@pytest.mark.parametrize('bridge', [False], indirect=True)
@pytest.mark.parametrize('method,row', [('positions', position_row), ('open_orders', order_row)])
def test_legacy_accountwide_other_market_still_rejected(bridge, method, row):
    adapter, http = bridge
    route = 'user/positions' if method == 'positions' else 'user/orders'
    http.routes['GET', route] = {'status': 'OK', 'data': [row(market='BTC-USD')]}
    with pytest.raises(Reject, match='account/market identity'):
        asyncio.run(getattr(adapter, method)())


@pytest.mark.parametrize('operation', ['order_status', 'fills', 'direct_order_validation'])
@pytest.mark.parametrize('changes', [dict(market='BTC-USD'), dict(accountId=24)])
def test_independent_exact_order_and_trade_scope_unchanged(bridge, operation, changes):
    from x10.models.order import OpenOrderModel
    adapter, http = bridge
    with pytest.raises(Reject, match='account/market identity'):
        if operation == 'direct_order_validation':
            adapter._validate_order_row(OpenOrderModel.model_validate(order_row(**changes)))
        elif operation == 'order_status':
            client = '0x' + 'a' * 32
            http.routes['GET', 'user/orders/external/' + client] = {
                'status': 'OK', 'data': [order_row(**changes)]}
            asyncio.run(adapter.order_status(client))
        else:
            http.routes['GET', 'user/trades'] = {'status': 'OK', 'data': [trade_row(**changes)]}
            asyncio.run(adapter.fills(42))


@pytest.mark.parametrize('method,row', [
    ('positions', position_row(status='CLOSED')),
    ('positions', position_row(size='0')),
    ('positions', position_row(side='INVALID')),
    ('open_orders', order_row(status='CANCELLED')),
    ('open_orders', order_row(filledQty='.03')),
    ('open_orders', order_row(type='INVALID')),
])
def test_independent_selected_market_still_validates_status_quantity_and_sdk_types(bridge, method, row):
    adapter, http = bridge
    route = 'user/positions' if method == 'positions' else 'user/orders'
    http.routes['GET', route] = {'status': 'OK', 'data': [row]}
    with pytest.raises(Reject):
        asyncio.run(getattr(adapter, method)())


@pytest.mark.parametrize('method,row', [('positions', position_row), ('open_orders', order_row)])
@pytest.mark.parametrize('failure', ['missing_data', 'api_error', 'transport_error', 'foreign_bad_type',
                                     'foreign_missing_account', 'truncated'])
def test_independent_accountwide_errors_and_truncation_are_not_empty(bridge, method, row, failure):
    adapter, http = bridge
    route = 'user/positions' if method == 'positions' else 'user/orders'
    response = {'status': 'OK', 'data': [row(market='BTC-USD')]}
    if failure == 'missing_data':
        response['data'] = None
    elif failure == 'api_error':
        response['status'] = 'ERROR'
    elif failure == 'transport_error':
        response = TimeoutError()
    elif failure == 'foreign_bad_type':
        response['data'][0]['accountId'] = 'not-an-account'
    elif failure == 'foreign_missing_account':
        del response['data'][0]['accountId']
    else:
        response['pagination'] = {'cursor': 12, 'count': 1}
    http.routes['GET', route] = response
    with pytest.raises(Reject):
        asyncio.run(getattr(adapter, method)())


def multimarket_sdk_factory(spec, secret):
    """Spawn-safe real factory seam, synthetic HTTP only; never submits orders."""
    from unittest.mock import patch
    import tests_fc.stepwise_sdk_probe as probe
    from tests_fc.test_extended_private_worker import Response

    class MultiMarketHTTP(probe.ExtendedHTTP):
        def request(self, method, url, **kwargs):
            assert method == 'GET'
            if url.endswith('/user/positions'):
                return Response({'status': 'OK', 'data': [position_row(market='BTC-USD'),
                                                          position_row(id=2, market='XRP-USD')]})
            if url.endswith('/user/orders'):
                return Response({'status': 'OK', 'data': [order_row(market='BTC-USD'),
                                                          order_row(id=43, market='XRP-USD')]})
            if url.endswith('/user/fees'):
                raise AssertionError('independent preflight must not fetch fees')
            return super().request(method, url, **kwargs)

    with patch.object(probe, 'ExtendedHTTP', MultiMarketHTTP):
        adapter, snapshot = probe.factory(spec, secret)
    assert adapter.authority.independent  # SessionSpec survives the read-only path.
    assert adapter.authority._until == 0  # Read-only construction never arms.
    return adapter, snapshot


def test_live_service_check_real_readonly_factory_accepts_multimarket_extended_account(tmp_path, monkeypatch):
    from funding_collector.live_web_service import LiveService
    from funding_collector.signer_session import SignerSession
    from tests_fc.stepwise_sdk_probe import configuration, reader, HL, EXT
    from tests_fc.test_extended_integration import PASSWORD

    monkeypatch.setattr('socket.socket.connect', lambda *a, **k: pytest.fail('network forbidden'))
    raw, keys = configuration(tmp_path, HL, EXT)
    raw['intent']['stepwise'] = dict(mode=MODE, total_target='.04', per_order_step='.02')
    service = LiveService(tmp_path / 'private', public_reader=reader,
                          session_factory=lambda v, s: SignerSession(v, s, factory=multimarket_sdk_factory))
    try:
        service.configure(raw)
        for n, key in enumerate(keys):
            if not isinstance(key, str):
                key = {name: str(getattr(key, name)) for name in
                       ('api_key', 'stark_private_key', 'stark_public_key', 'vault')}
            service.setup(n, key, PASSWORD)
        checked = service.check([PASSWORD, PASSWORD])
        assert checked['checked']
        assert checked['accounts'][1] == dict(registration_valid=True,
                                             positions=[dict(symbol='XRP', quantity='-0.02')],
                                             open_order_count=1)
        assert not service._sessions and not service.status()['running']
    finally:
        service.close()
