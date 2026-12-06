"""Actual pinned SDK construction/signing, synthetic transport; no exchange I/O."""
import asyncio
import hashlib
import socket
import threading
from decimal import Decimal as D
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

import pytest
from funding_collector.domain import Reject


def stream_factory(spec, secret):
    from tests_fc.test_signer_session import dummy_factory
    bridge, snapshot=dummy_factory(spec,secret)
    bridge.start_order_stream=lambda event:event.set()
    return bridge,snapshot


@pytest.mark.parametrize('readonly',[False,True])
def test_wakeup_crosses_spawn_boundary_only_for_armed_sessions(tmp_path, readonly):
    import multiprocessing
    from tests_fc.test_signer_session import SessionTests, PASSWORD
    from funding_collector.signer_session import SignerSession
    helper=SessionTests();vault,identity=helper.vault(tmp_path)
    event=multiprocessing.get_context('spawn').Event()
    with SignerSession(vault,helper.spec(tmp_path,identity),factory=stream_factory) as session:
        session.wake_event=event
        if readonly:session.unlock_readonly(PASSWORD,lifetime=10)
        else:session.unlock(PASSWORD,confirmation='ARM EXACT SCOPED ORDERS',lifetime=10)
        assert event.wait(.3) is (not readonly)


def make_bridge(root):
    import lighter
    from funding_collector.live import Identity, Authority
    from funding_collector.live_lighter import LighterPrivate
    from funding_collector.lighter import normalize_market
    key='01'*40
    signer=lighter.SignerClient('https://mainnet.zklighter.elliot.ai',123,{4:key},
        nonce_management_type=lighter.nonce_manager.NonceManagerType.NONE,chain_id=304)
    identity=Identity('lighter-core-mainnet','123',hashlib.sha256(bytes.fromhex(key)).hexdigest(),4)
    authority=Authority(identity,'ETH',0,D('.1'),D('500'),D('50'))
    authority.arm('ARM EXACT SCOPED ORDERS',lifetime=10)
    market=normalize_market(dict(symbol='ETH',market_id=0,market_type='perp',status='active',
        supported_size_decimals=4,supported_price_decimals=2,min_base_amount='.001',min_quote_amount='10'))
    return LighterPrivate(signer,NS(),identity,market,authority,root)


def test_scope_bound_stream_tracks_before_send_and_closes_with_bridge(tmp_path):
    from funding_collector.live import Order
    async def run():
        bridge=make_bridge(tmp_path)
        stream=Mock()
        try:
            with patch('funding_collector.lighter_order_stream.OrderStream',return_value=stream) as factory:
                wake=threading.Event();bridge.start_order_stream(wake)
                factory.assert_called_once()
                assert factory.call_args.args[:3]==('lighter-core-mainnet',123,0)
                assert factory.call_args.args[-1] is wake
                stream.start.assert_called_once()
                bridge.signer.tx_api.next_nonce=AsyncMock(return_value=NS(code=200,nonce=1))
                async def send(**kwargs):
                    stream.track.assert_called_once_with(1)
                    return NS(code=200)
                bridge.signer.tx_api.send_tx=send
                await bridge.submit(Order('0x'+'ab'*16,'buy',D('.02'),D('3000'),D('3000'),'LIMIT'))
                bridge.close();stream.close.assert_called_once()
        finally:
            bridge.close();await bridge.signer.close()
    with patch.object(socket.socket,'connect',side_effect=AssertionError('NO NETWORK')):asyncio.run(run())


def test_expiry_during_nonce_read_prevents_reservation_signature_and_send(tmp_path):
    from funding_collector.live import Order
    async def run():
        bridge=make_bridge(tmp_path)
        try:
            async def nonce(**kwargs):
                bridge.authority.lock();return NS(code=200,nonce=1)
            bridge.signer.tx_api.next_nonce=nonce
            bridge.signer.tx_api.send_tx=AsyncMock(return_value=NS(code=200))
            with patch.object(bridge.signer,'sign_create_order',wraps=bridge.signer.sign_create_order) as sign:
                with pytest.raises(Reject):
                    await bridge.submit(Order('0x'+'cd'*16,'buy',D('.02'),D('3000'),D('3000'),'LIMIT'))
                assert bridge.ledger.db.execute('SELECT count(*) FROM orders').fetchone()[0]==0
                sign.assert_not_called();bridge.signer.tx_api.send_tx.assert_not_called()
        finally:bridge.close();await bridge.signer.close()
    with patch.object(socket.socket,'connect',side_effect=AssertionError('NO NETWORK')):asyncio.run(run())
