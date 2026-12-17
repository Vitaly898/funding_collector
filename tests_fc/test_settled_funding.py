from decimal import Decimal
from types import SimpleNamespace

import pytest

from funding_collector.domain import Reject
from funding_collector.settled_funding import ACCOUNT_FUNDING_READERS, settled_funding


@pytest.mark.parametrize('core_position', ['0.1', '0.2'])
def test_funding_uses_position_at_payment_and_refuses_unrelated_inventory(monkeypatch, core_position):
    def spec(deployment):
        return SimpleNamespace(identity=SimpleNamespace(deployment=deployment))

    def payment(amount, quantity):
        return lambda *_: [(Decimal(150), 'event', Decimal(quantity), Decimal(amount), Decimal(1))]

    monkeypatch.setitem(ACCOUNT_FUNDING_READERS,'lighter-core-mainnet',payment('-.01',core_position))
    monkeypatch.setitem(ACCOUNT_FUNDING_READERS,'entropy-mainnet-io',payment('.03','-.1'))
    config=SimpleNamespace(specs=[spec('lighter-core-mainnet'),spec('entropy-mainnet-io')])
    entry=[dict(executed_at='100',quantity='.1'),dict(executed_at='160',quantity='.1')]
    exit=[dict(executed_at='200',quantity='.2')]
    state=dict(intent=dict(side='buy'),fills=dict(primary=entry,hedge=entry),
               exit=dict(fills=dict(primary=exit,hedge=exit)))

    if core_position=='0.1':
        assert settled_funding(config,state)==Decimal('.02')
        assert settled_funding(config,{**state,'exit':None},as_of=180)==Decimal('.02')
    else:
        with pytest.raises(Reject,match='differs from strategy fills'):
            settled_funding(config,state)


def test_position_funding_reuses_one_read_per_hour_and_refreshes_when_closed(tmp_path,monkeypatch):
    import time
    from funding_collector.live_web_service import LiveService

    service=LiveService(tmp_path/'private')
    service._config=SimpleNamespace(intent={'id':'one'})
    service._state={'status':'COMPLETED_CONFIRMED'}
    calls=[]
    def observe(config,state,opened,closed):
        calls.append(closed)
        return {'id':'one','funding_usdc':str(len(calls))}
    monkeypatch.setattr(service,'_read_position_funding',observe)
    clock=[100]
    monkeypatch.setattr(time,'monotonic',lambda:clock[0])
    try:
        assert service.position_funding()['funding_usdc']=='1'
        clock[0]=3699
        assert service.position_funding()['funding_usdc']=='1'
        clock[0]=3700
        assert service.position_funding()['funding_usdc']=='2'
        service._state['exit']={'status':'COMPLETED_CONFIRMED'}
        assert service.position_funding()['funding_usdc']=='3'
        assert calls==[False,False,True]
    finally:
        service._config=None
        service._state=None
        service.close()
