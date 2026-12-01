"""Automatic Core/RH offline transport: real SDK methods and native signatures.

Reusable by browser QA: session_factory + reader + configuration. All secrets
are published dummy fixtures. Network is denied inside each spawned signer.
"""
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
import json
from pathlib import Path
from tests_fc.stepwise_sdk_probe import factory as legacy_factory, reader as legacy_reader, configuration as legacy_configuration


def reader(spec):
    import time
    from funding_collector.domain import Book
    market,_,meta=legacy_reader(spec)
    bid,ask=('2999','3001') if spec.identity.deployment=='lighter-core-mainnet' else ('3010','3012')
    return market,Book(dict(bids=[dict(price=bid,remaining_base_amount='100')],
                           asks=[dict(price=ask,remaining_base_amount='100')]),time.time()),meta


def configuration(root):
    c,keys=legacy_configuration(root,'lighter-core-mainnet','lighter-rh-mainnet')
    Path(root).chmod(0o700)
    c['intent']['stepwise']={k:c['intent']['stepwise'][k] for k in ('mode','total_target','per_order_step','max_steps')}
    return c,keys


def factory(spec,secret):
    import lighter
    bridge,snapshot=legacy_factory(spec,secret)
    from funding_collector import supervised
    supervised.public_snapshot=reader
    snapshot=lambda:reader(spec)
    # Runs AccountApi.account_limits serialization/auth; intercept HTTP only.
    client=bridge.signer.api_client
    async def call(method,url,headers,*args,**kwargs):
        assert method=='GET' and '/api/v1/accountLimits?account_index=123' in url
        assert headers.get('authorization')
        marker=Path(spec.journal)/'synthetic-fee-mode'
        mode=marker.read_text() if marker.exists() else 'valid'
        if mode=='lost':raise RuntimeError('synthetic unavailable')
        tick=1000 if mode=='raised' else 300
        maker=100 if mode=='raised' else 25
        record=Path(spec.journal)/'synthetic-fee-calls.jsonl'
        with record.open('a') as f:f.write(json.dumps(dict(url=url,maker=maker,taker=tick))+'\n')
        return NS(read=AsyncMock(),synthetic_tick=tick,synthetic_maker=maker)
    def deserialize(response_data,*args,**kwargs):
        return NS(data=lighter.AccountLimits.model_construct(code=200,current_maker_fee_tick=response_data.synthetic_maker,
                  current_taker_fee_tick=response_data.synthetic_tick,user_tier='premium'))
    client.call_api=call;client.response_deserialize=deserialize
    original_sign=bridge.signer.sign_create_order
    def sign(**kwargs):
        result=original_sign(**kwargs)
        if spec.identity.deployment=='lighter-rh-mainnet' and (Path(spec.journal).parent/'synthetic-raise-after-first-hedge').exists():
            (Path(spec.journal)/'synthetic-fee-mode').write_text('raised')
        return result
    bridge.signer.sign_create_order=sign
    return bridge,snapshot


def session_factory(vault,spec):
    from funding_collector.signer_session import SignerSession
    return SignerSession(vault,spec,factory=factory)
