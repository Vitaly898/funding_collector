"""Genuine installed SDK, synthetic HTTP only; no account/exchange acceptance."""
import asyncio
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch
import socket
import pytest


@pytest.mark.parametrize('deployment',['lighter-core-mainnet','lighter-rh-mainnet'])
def test_account_limits_own_sdk_authenticated_units_and_host(tmp_path,deployment):
    from tests_fc.stepwise_sdk_probe import configuration, public
    from funding_collector.supervised import load_config
    from funding_collector.signer_factory import sdk_factory
    from funding_collector.live import DEPLOYMENTS
    import json
    import lighter
    c,keys=configuration(tmp_path,'lighter-core-mainnet','lighter-rh-mainnet')
    path=tmp_path/'config.json';path.write_text(json.dumps(c))
    spec=load_config(path,tmp_path).specs[0 if deployment=='lighter-core-mainnet' else 1]
    async def run():
        with patch.object(socket.socket,'connect',side_effect=AssertionError('NO NETWORK')):
            bridge,_=sdk_factory(spec,keys[0 if deployment=='lighter-core-mainnet' else 1],public_factory=lambda *a:public(spec.artifacts,deployment))
            try:
                raw=lighter.AccountLimits.model_construct(code=200,current_maker_fee_tick=25,current_taker_fee_tick=300,user_tier='premium')
                response=NS(read=AsyncMock())
                client=bridge.signer.api_client
                with patch.object(client,'call_api',new=AsyncMock(return_value=response)) as wire,patch.object(client,'response_deserialize',return_value=NS(data=raw)):
                    before=time.time();fees=await bridge.account_fees()
                assert fees['maker_fee_bps']=='0.25' and fees['taker_fee_bps']=='3'
                assert fees['identity']['deployment']==deployment and fees['identity']['account']=='123'
                assert fees['source']=='lighter.accountLimits' and fees['tier']=='premium'
                assert before<=fees['observed_at']<=time.time()
                args=wire.call_args.args
                assert args[0]=='GET' and args[1]==DEPLOYMENTS[deployment][0]+'/api/v1/accountLimits?account_index=123'
                # SDK's serialized query and Authorization header; never log token.
                assert 'account_index=123' in str(args[1:]) or ('account_index',123) in args[2]
                assert bool(args[2].get('authorization')), 'SDK auth header missing'
                assert wire.await_count==1
            finally:bridge.close();await bridge.signer.close()
    asyncio.run(run())
