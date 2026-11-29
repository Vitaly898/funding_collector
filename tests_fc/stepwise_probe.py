"""Spawn-safe synthetic venue fixture; no production dispatcher seam."""
from tests_fc.test_stepwise_entry import Venue,sample
from funding_collector.live import OrderLedger


def reader(spec):
    return sample(asset=spec.asset_id) if spec.identity.deployment=='hyperliquid-mainnet-native' else sample('102','103',asset=spec.asset_id)


def factory(spec,secret):
    import socket
    from funding_collector import supervised
    def denied(*args,**kwargs):raise AssertionError('exchange network denied')
    socket.socket.connect=denied
    supervised.public_snapshot=reader
    class Bridge(Venue):
        async def registration(self):return True
        async def submit(self,order):
            self.ledger.reserve(order,len(self.calls)+1)
            result=await super().submit(order)
            import json,os,time
            from pathlib import Path
            from dataclasses import asdict
            target=Path(spec.journal).parent/'synthetic-sends.jsonl'
            fd=os.open(target,os.O_CREAT|os.O_WRONLY|os.O_APPEND,0o600)
            try:os.write(fd,(json.dumps(dict(leg=spec.stepwise['role'],at=time.time(),order=asdict(order)),default=str)+'\n').encode())
            finally:os.close(fd)
            self.done.add(order.client_id)
            self.ledger.status(order.client_id,'ACK_ONLY')
            return result
        def close(self):self.ledger.close()
    b=Bridge(spec.identity,reader(spec));b.authority=spec.authority()
    b.ledger=OrderLedger(spec.journal,spec.identity)
    return b,lambda:reader(spec)
