"""Credential-free service entry point -> real SDK -> two guarded steps."""
from decimal import Decimal
import json
import time
import pytest
from funding_collector.live_web_service import LiveService
from funding_collector.domain import Reject
from funding_collector.signer_session import stepwise_budget
from tests_fc.server_cost_sdk_probe import configuration,reader,session_factory
from tests_fc.test_supervised import PASSWORD


def order_counts(root):
    import sqlite3
    counts=[]
    for n in range(2):
        db=sqlite3.connect(str(root/f'signer-{n}'/'orders.sqlite3'))
        try:counts.append(db.execute('SELECT COUNT(*) FROM orders').fetchone()[0])
        finally:db.close()
    return counts


def test_counter_tier_increase_after_first_pair_blocks_next_maker(tmp_path):
    root=tmp_path/'private';c,keys=configuration(root)
    s=LiveService(root,session_factory=session_factory,public_reader=reader)
    try:
        s.configure(c)
        for n,key in enumerate(keys):s.setup(n,key,PASSWORD)
        s.check([PASSWORD]*2)
        approval=(root/'entry-cost-policy.json').read_bytes()
        (root/'synthetic-raise-after-first-hedge').touch()
        s.start([PASSWORD]*2,'ARM EXACT SCOPED ORDERS')
        deadline=time.monotonic()+25
        while s.status()['running'] and time.monotonic()<deadline:time.sleep(.05)
        final=s.status()
        assert final['state']['status']=='ATTENTION',final
        assert order_counts(root)==[1,1]
        assert not final['checked']
        assert Decimal(final['state']['residual_base'])==0
        assert (root/'entry-cost-policy.json').read_bytes()==approval
    finally:s.close()


@pytest.mark.parametrize('mode',['lost','raised'])
def test_child_rechecks_own_fee_before_reserve_without_parent_help(tmp_path,mode):
    import asyncio
    from funding_collector.supervised import open_sessions
    from funding_collector.stepwise import price_step
    from funding_collector.stepwise_worker import client_id
    from funding_collector.live import Order
    root=tmp_path/'private';c,keys=configuration(root)
    s=LiveService(root,session_factory=session_factory,public_reader=reader);sessions=[]
    try:
        s.configure(c)
        for n,key in enumerate(keys):s.setup(n,key,PASSWORD)
        s.check([PASSWORD]*2)
        sessions=open_sessions(s._config,root,session_factory=session_factory)
        for session in sessions:session.unlock(PASSWORD,confirmation='ARM EXACT SCOPED ORDERS',lifetime=60)
        spec=s._config.specs[0];grant=spec.stepwise
        quote=price_step(grant['policy'],'buy','.02',*[reader(spec) for spec in s._config.specs],deployment=spec.identity.deployment)
        order=Order(client_id(grant['scope'],grant['intent_id'],0,'primary'),'buy','.02',quote['primary_price'],quote['primary_reference'],'LIMIT')
        (root/'signer-0'/'synthetic-fee-mode').write_text(mode)
        with pytest.raises(Reject):asyncio.run(sessions[0].submit(order))
        assert order_counts(root)==[0,0]
    finally:s._dispose(sessions);s.close()


@pytest.mark.parametrize('mode',['lost','raised'])
def test_fresh_start_rechecks_sdk_fee_before_creating_worker(tmp_path,mode):
    root=tmp_path/'private';c,keys=configuration(root)
    s=LiveService(root,session_factory=session_factory,public_reader=reader)
    try:
        s.configure(c)
        for n,key in enumerate(keys):s.setup(n,key,PASSWORD)
        s.check([PASSWORD]*2)
        approval=(root/'entry-cost-policy.json').read_bytes()
        (root/'signer-1'/'synthetic-fee-mode').write_text(mode)
        with pytest.raises(Reject):s.start([PASSWORD]*2,'ARM EXACT SCOPED ORDERS')
        assert order_counts(root)==[0,0]
        assert not (root/'worker').exists()
        assert not s.status()['trading_enabled']
        assert not s.status()['checked']
        assert (root/'entry-cost-policy.json').read_bytes()==approval
    finally:s.close()


def test_readonly_fee_rpc_rejects_client_supplied_rates(tmp_path):
    from funding_collector.supervised import open_sessions
    root=tmp_path/'private';c,keys=configuration(root)
    s=LiveService(root,session_factory=session_factory,public_reader=reader);sessions=[]
    try:
        s.configure(c)
        for n,key in enumerate(keys):s.setup(n,key,PASSWORD)
        sessions=open_sessions(s._config,root,session_factory=session_factory)
        sessions[0].unlock_readonly(PASSWORD,lifetime=60)
        with pytest.raises(Reject):sessions[0]._rpc('account_fees',dict(maker_fee_bps='0',taker_fee_bps='0'))
        assert not (root/'entry-cost-policy.json').exists()
    finally:s._dispose(sessions);s.close()


@pytest.mark.parametrize('reverse',[False,True],ids=['core-maker-rh-taker','rh-maker-core-taker'])
def test_core_rh_auto_sdk_service_two_steps_and_restart(tmp_path,reverse):
    root=tmp_path/'private'
    c,keys=configuration(root)
    if reverse:
        c['legs'].reverse();keys.reverse();c['intent']['side']='sell'
    s=LiveService(root,session_factory=session_factory,public_reader=reader)
    try:
        assert not s.configure(c)['checked']
        assert not list(root.glob('signer-*'))
        for n,key in enumerate(keys):s.setup(n,key,PASSWORD)
        result=s.check([PASSWORD]*2)
        assert result['checked'] and not result['trading_enabled']
        assert result['entry_cost_policy']['state']=='VERIFIED'
        assert json.loads((root/'config.json').read_text())==c
        grants=[stepwise_budget(spec) for spec in s._config.specs]
    finally:s.close()
    s=LiveService(root,session_factory=session_factory,public_reader=reader)
    try:
        assert not s.status()['checked']
        assert [stepwise_budget(spec) for spec in s._config.specs]==grants
        with pytest.raises(Reject):s.start([PASSWORD]*2,'ARM EXACT SCOPED ORDERS')
        assert s.check([PASSWORD]*2)['checked']
        s.start([PASSWORD]*2,'ARM EXACT SCOPED ORDERS')
        deadline=time.monotonic()+30
        while s.status()['running'] and time.monotonic()<deadline:time.sleep(.05)
        final=s.status()
        assert final['last_error'] is None,final
        assert final['state']['status']=='COMPLETED_CONFIRMED',final
        assert Decimal(final['state']['primary_filled'])==Decimal('.04')
        assert Decimal(final['state']['residual_base'])==0
        for spec in s._config.specs:
            import sqlite3
            db=sqlite3.connect(str(root/f'signer-{0 if spec is s._config.specs[0] else 1}'/'orders.sqlite3'))
            try:
                assert db.execute('SELECT COUNT(*) FROM orders').fetchone()[0]==2
                assert db.execute('SELECT COUNT(*) FROM stepwise_fills').fetchone()[0]==2
            finally:db.close()
            assert len((__import__('pathlib').Path(spec.journal)/'synthetic-fee-calls.jsonl').read_text().splitlines())>=5
    finally:s.close()
