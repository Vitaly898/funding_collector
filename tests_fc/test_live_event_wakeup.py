"""Synthetic browser-service worker: hints wake reconciliation, never establish fills."""
from decimal import Decimal as D
import time

from funding_collector.live_web_service import LiveService
from tests_fc.test_live_web_service import Session
from tests_fc.test_supervised import config, PASSWORD, KEYS
from tests_fc.test_stepwise_entry import policy, sample


def until(predicate, seconds=2):
    end=time.monotonic()+seconds
    while time.monotonic()<end:
        if predicate():return
        time.sleep(.01)
    raise AssertionError('event did not wake the worker before its 10-second fallback poll')


def test_event_wakes_real_stepwise_worker_but_partial_fill_cannot_hedge(tmp_path):
    sessions=[]
    canceled=[]
    async def cancel(cid):
        canceled.append(cid)
    def factory(v,s):
        value=Session(v,s);value.cancel_maker=cancel;sessions.append(value);return value
    def reader(spec):return sample(asset=spec.asset_id)
    raw=config()
    raw.update(version=2,poll_seconds=10,intent=dict(id='event-driven',quantity='.2',side='buy',
        stepwise=dict(policy(),pricing_rule='DIRECTIONAL_V1',reserve_bps='0',min_entry_edge_bps='0')))
    service=LiveService(tmp_path/'private',session_factory=factory,public_reader=reader)
    try:
        service.configure(raw)
        for n,key in enumerate(KEYS):service.setup(n,key,PASSWORD)
        service.check([PASSWORD]*2)
        assert all(getattr(s,'wake_event',None) is None for s in sessions)
        service.start([PASSWORD]*2,'ARM EXACT SCOPED ORDERS')
        p,h=sessions[-2:]
        until(lambda:len(p.calls)==1)
        assert getattr(p,'wake_event',None) is not None
        p.fraction=D('.5');p.wake_event.set()
        until(lambda:D(service.status()['state']['primary_filled'])==D('.05'))
        assert canceled==[p.calls[0].client_id] and not h.calls
        p.fraction=D(1);p.result='filled';start=time.monotonic();p.wake_event.set()
        until(lambda:len(h.calls)==1)
        assert time.monotonic()-start<2
        for _ in range(5):p.wake_event.set()
        time.sleep(.15)
        assert len(p.calls)==len(h.calls)==1
        service.stop()
        assert not service.status()['running'] and not service.status()['trading_enabled']
    finally:service.close()
