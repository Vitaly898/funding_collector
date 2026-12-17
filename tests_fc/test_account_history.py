from decimal import Decimal
from types import SimpleNamespace

from funding_collector import account_history as history


def test_funding_is_scoped_to_the_dex_and_period_without_double_counting(monkeypatch):
    native=SimpleNamespace(deployment=history.NATIVE,account='owner')
    entropy=SimpleNamespace(deployment=history.ENTROPY,account='owner')
    def row(coin,at,amount):
        return dict(time=at*1000,hash='same-hash',delta=dict(coin=coin,type='funding',usdc=amount))
    data=[row('AVNT',110,'0.2'),row('io:AVNT',110,'-0.1'),row('AVNT',110,'0.2'),
          row('AVNT',120,'0.3'),row('xyz:AVNT',110,'0.4')]
    monkeypatch.setattr(history,'hypercore_funding_rows',lambda *_:data)
    assert history.account_funding(native,100,120)=='0.2'
    assert history.account_funding(entropy,100,120)=='-0.1'


def test_balance_snapshots_are_persisted_and_never_used_before_observation(tmp_path,monkeypatch):
    identity=SimpleNamespace(deployment='lighter-core-mainnet',account='1234')
    monkeypatch.setattr(history,'account_funding',lambda *_:'0')
    monkeypatch.setattr(history,'_balance',lambda *_:(Decimal('25'),'collateral'))
    monkeypatch.setattr(history.time,'time',lambda:110)
    assert history.record_balances(tmp_path,[identity])==dict(captured=1,requested=1)
    monkeypatch.setattr(history,'_balance',lambda *_:(Decimal('28'),'collateral'))
    monkeypatch.setattr(history.time,'time',lambda:130)
    before=history.period_stats(tmp_path,[identity],100,120)['accounts'][0]
    assert before['funding_usdc']=='0' and before['start_balance'] is None
    assert before['end_balance']==dict(at=110,amount='25',basis='collateral')
    history.record_balances(tmp_path,[identity])
    after=history.period_stats(tmp_path,[identity],120,140)['accounts'][0]
    assert after['start_balance']==before['end_balance']
    assert after['end_balance']==dict(at=130,amount='28',basis='collateral')
