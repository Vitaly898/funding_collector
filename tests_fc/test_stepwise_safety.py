"""Focused offline authority and diagnostics regressions."""
import asyncio
from decimal import Decimal as D
import pytest
from tests_fc.test_stepwise_entry import venues,policy
from funding_collector.stepwise_worker import StepwiseWorker

@pytest.mark.parametrize('outcome',['UNKNOWN','partial_without_reported_total'])
def test_unverified_hedge_reason_projects_to_parent_without_retry(tmp_path,outcome):
 p,h=venues();intent=dict(id='reason',quantity='.2',side='buy',stepwise=policy())
 async def run():
  with StepwiseWorker(tmp_path,p,h,snapshots=lambda:(p.sample,h.sample)) as w:
   w.add(intent);w.arm('ARM EXACT SCOPED ORDERS',lifetime=60)
   await w.tick('reason');p.done.add(p.calls[0].client_id);await w.tick('reason')
   if outcome=='UNKNOWN':h.unknown=True
   else:
    h.partial[h.calls[0].client_id]=D('.5')
    async def canceled(c):return dict(status='canceled',order_id=c)
    h.order_status=canceled
   state=await w.tick('reason')
   assert state['status']=='RUNNING' and state['phase']=='HEDGE_PENDING'
   assert state.get('reason')==state['children'][0]['reason']
   assert state.get('reason')
   await w.tick('reason');assert len(p.calls)==len(h.calls)==1
 asyncio.run(run())

def test_grant_digest_binds_fee_policy_and_counter_scope(tmp_path):
 from dataclasses import replace
 from tests_fc.test_supervised import config
 from funding_collector.supervised import load_config
 from funding_collector.signer_session import stepwise_budget
 import json,copy
 c=config();c.update(version=2,intent=dict(id='binding',quantity='.2',side='buy',stepwise=policy()))
 path=tmp_path/'config.json';path.write_text(json.dumps(c));spec=load_config(path,tmp_path/'private').specs[0]
 original=stepwise_budget(spec)
 for field,value in [('maker_fee_bps','3'),('reserve_bps','4'),('min_entry_edge_bps','6')]:
  changed=copy.deepcopy(spec.stepwise);changed['policy'][field]=value
  assert stepwise_budget(replace(spec,stepwise=changed))['grant_id']!=original['grant_id']
 changed=copy.deepcopy(spec.stepwise);changed['counter']['asset_id']=999
 assert stepwise_budget(replace(spec,stepwise=changed))['grant_id']!=original['grant_id']
 assert stepwise_budget(spec)==original
