"""SIGKILL probe with a separate fsync'd synthetic exchange, no credentials/network."""
import asyncio
from dataclasses import asdict
import json
import os
from pathlib import Path
import signal
import sys
from funding_collector.live import Order
from funding_collector.stepwise_worker import StepwiseWorker
from tests_fc.test_stepwise_entry import Venue,venues,policy,sample

class DurableVenue(Venue):
    def __init__(self,original,path):
        super().__init__(original.identity,original.sample);self.path=path
        if path.exists():
            row=json.loads(path.read_text());self.calls=[Order(**o) for o in row['calls']];self.done=set(row['done'])
    def save(self):
        rows=[{k:v if isinstance(v,bool) else str(v) for k,v in asdict(o).items()} for o in self.calls]
        with self.path.open('w') as f:
            json.dump(dict(calls=rows,done=sorted(self.done)),f);f.flush();os.fsync(f.fileno())
    async def submit(self,order):
        result=await super().submit(order);self.save();return result
    def fill(self):
        self.done.update(o.client_id for o in self.calls);self.save()

async def main(root,action,stage):
    root=Path(root);root.mkdir(parents=True,exist_ok=True)
    p,h=[DurableVenue(v,root/(name+'.json')) for v,name in zip(venues(),('primary','hedge'))]
    def checkpoint(current):
        if action=='kill' and current==stage:os.kill(os.getpid(),signal.SIGKILL)
    intent=dict(id='sigkill-v2',quantity='.2',side='buy',stepwise=policy())
    with StepwiseWorker(root/'worker',p,h,snapshots=lambda:(sample(),sample('102','103',asset=2)),checkpoint=checkpoint) as w:
        w.add(intent);w.arm('ARM EXACT SCOPED ORDERS',lifetime=60)
        for _ in range(10):
            if action!='kill':p.fill();h.fill()
            state=await w.tick(intent['id'])
            if action=='kill':p.fill();h.fill()
            if state['status'] in ('COMPLETED_CONFIRMED','UNKNOWN','ATTENTION'):break
        print(json.dumps(dict(state=w.state(intent['id']),primary_calls=len(p.calls),hedge_calls=len(h.calls))))

if __name__=='__main__':asyncio.run(main(*sys.argv[1:]))
