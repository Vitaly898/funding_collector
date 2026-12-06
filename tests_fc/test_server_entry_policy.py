"""Server-owned costs: synthetic transport only, never exchange acceptance."""
import json
import pytest
from funding_collector.domain import Reject
from funding_collector.live_web_service import LiveService
from tests_fc.test_supervised import config


def auto_config():
    c=config()
    c.update(version=2,intent=dict(id='auto-cost',quantity='.2',side='buy',stepwise=dict(
        mode='DN_PRIVATE_STEPWISE_PAIR_COST_V2',total_target='.2',per_order_step='.1',max_steps=100)))
    return c


def test_new_config_persists_unresolved_without_constructing_signer(tmp_path):
    def forbidden(*args):raise AssertionError('no private access during configure')
    s=LiveService(tmp_path/'private',session_factory=forbidden,public_reader=forbidden)
    try:
        state=s.configure(auto_config())
        assert state['configured'] and not state['checked']
        assert state['entry_cost_policy']==dict(version='SERVER_ENTRY_COST_V1',state='UNRESOLVED',reason='fees_unavailable')
        saved=json.loads((s._root/'config.json').read_text())
        assert saved==auto_config()
        assert s._config.specs[0].stepwise is None
        with pytest.raises(Reject):s.start(['never-unlock-this']*2,'ARM EXACT SCOPED ORDERS')
        assert not (s._root/'worker').exists()
    finally:s.close()
    s=LiveService(tmp_path/'private')
    try:assert s.status()['entry_cost_policy']['state']=='UNRESOLVED'
    finally:s.close()


def test_explicit_check_materializes_trusted_policy_and_persists_grant(tmp_path, monkeypatch):
    from dataclasses import asdict
    from types import SimpleNamespace as NS
    import time
    from tests_fc.supervised_probe import public_reader
    s=LiveService(tmp_path/'private',public_reader=public_reader)
    c=auto_config()
    from funding_collector.keystore import _binding
    c['legs'][0]['identity']=asdict(_binding('lighter-rh-mainnet','124',4,'04'*40))
    s.configure(c)
    sessions=[]
    class ReadOnly:
        def __init__(self,spec):self.spec=spec;self.vault=NS(lock=lambda:None);self.closed=False
        async def registration(self):pass
        async def positions(self):return []
        async def open_orders(self):return []
        async def account_fees(self):
            assert self.spec.stepwise is None
            return dict(source='lighter.accountLimits',identity=asdict(self.spec.identity),symbol=self.spec.symbol,
                        asset_id=self.spec.asset_id,product='linear_perpetual',unit='bps',maker_fee_bps='0.25',
                        taker_fee_bps='3',tier='premium',observed_at=time.time())
        def close(self):self.closed=True
    def opened(*args):
        sessions.extend(ReadOnly(spec) for spec in s._config.specs)
        return sessions
    monkeypatch.setattr(s,'_open',opened)
    try:
        state=s.check(['not-real-passphrase']*2)
        assert state['checked'] and state['entry_cost_policy']['state']=='VERIFIED'
        assert all(row.closed for row in sessions)
        policy=s._config.intent['stepwise']
        assert policy==dict(c['intent']['stepwise'],maker_fee_bps='0.25',taker_fee_bps='3',
                            reserve_bps='0',min_entry_edge_bps='0',pricing_rule='OWN_VENUE_OFFSET_V1',maker_offset_bps='10')
        assert state['entry_cost_policy']['policy']==policy
        assert all(row['source']=='lighter.accountLimits' for row in state['entry_cost_policy']['sources'])
        assert s._config.specs[0].stepwise and s._config.specs[1].stepwise
        from funding_collector.signer_session import stepwise_budget
        grants=[stepwise_budget(spec) for spec in s._config.specs]
        assert json.loads((s._root/'config.json').read_text())==c
    finally:s.close()
    restarted=LiveService(tmp_path/'private')
    try:
        assert not restarted.status()['checked']
        assert [stepwise_budget(spec) for spec in restarted._config.specs]==grants
        assert restarted._config.auto_cost is not None
    finally:restarted.close()
