"""Actual default six SDK adapters, synthetic keys/matching, denied exchange I/O."""
import json,time,sqlite3
from decimal import Decimal as D
import pytest
from funding_collector.live_web_service import LiveService
from funding_collector.signer_session import SignerSession
from tests_fc.stepwise_sdk_probe import configuration,factory,reader,HL,ENT,ASTER,EXT
from tests_fc.test_supervised import PASSWORD


@pytest.mark.parametrize('pair',[(HL,'lighter-core-mainnet'),(HL,'lighter-rh-mainnet'),(ENT,ASTER),(HL,EXT)])
def test_six_default_actual_sdk_adapters_two_step_worker(tmp_path,pair):
    c,keys=configuration(tmp_path,*pair)
    service=LiveService(tmp_path/'private',session_factory=lambda v,s:SignerSession(v,s,factory=factory),public_reader=reader)
    try:
        service.configure(c)
        for n,key in enumerate(keys):
            if not isinstance(key,str):key={name:str(getattr(key,name)) for name in ('api_key','stark_private_key','stark_public_key','vault')}
            service.setup(n,key,PASSWORD)
        assert service.check([PASSWORD]*2)['checked']
        service.start([PASSWORD]*2,'ARM EXACT SCOPED ORDERS')
        deadline=time.monotonic()+30
        while service.status()['running'] and time.monotonic()<deadline:time.sleep(.05)
        state=service.status()['state']
        assert state and state['status']=='COMPLETED_CONFIRMED',state
        assert D(state['primary_filled'])==D('.04') and D(state['residual_base'])==0
        for n in (0,1):
            with sqlite3.connect(service.root/f'signer-{n}'/'orders.sqlite3') as db:
                assert db.execute('SELECT COUNT(*) FROM orders').fetchone()[0]==2
                assert len({r[0] for r in db.execute('SELECT id FROM orders')})==2
                assert json.loads(db.execute('SELECT value FROM budget').fetchone()[0])['total_quantity']=='.04'
        assert state['analytics']['primary']['average_price'] is not None
        assert state['analytics']['hedge']['realized_pnl'] is None
    finally:service.close()
