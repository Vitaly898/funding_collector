"""Real process-death recovery of sequential children, synthetic durable venues."""
import json
from pathlib import Path
import signal
import subprocess
import sys
import pytest

@pytest.mark.parametrize('stage',['CHILD_PRICED','PRIMARY_PENDING','PRIMARY_SENT','PRIMARY_FILLS_SAVED','HEDGE_PENDING','HEDGE_SENT','HEDGE_FILLS_SAVED'])
def test_stepwise_sigkill_recovery_no_duplicate_children_or_orders(tmp_path,stage):
    args=[sys.executable,'-m','tests_fc.stepwise_crash_probe',str(tmp_path)]
    cwd=Path(__file__).parents[1]
    killed=subprocess.run(args+['kill',stage],cwd=cwd,capture_output=True,text=True,timeout=20)
    assert killed.returncode==-signal.SIGKILL,killed.stderr
    recovered=subprocess.run(args+['resume',stage],cwd=cwd,capture_output=True,text=True,timeout=20)
    assert recovered.returncode==0,recovered.stderr
    row=json.loads(recovered.stdout)
    if stage in ('PRIMARY_PENDING','HEDGE_PENDING'):
        if stage == 'HEDGE_PENDING':
            assert row['state']['status']=='RUNNING' and row['state']['phase']=='HEDGE_PENDING'
        else:
            assert row['state']['status']=='UNKNOWN'
        assert row['hedge_calls']==0
    else:
        assert row['state']['status']=='COMPLETED_CONFIRMED',row
        assert row['primary_calls']==row['hedge_calls']==2
        assert len(row['state']['children'])==2
    again=subprocess.run(args+['resume',stage],cwd=cwd,capture_output=True,text=True,timeout=20)
    assert again.returncode==0,again.stderr
    assert json.loads(again.stdout)==row
