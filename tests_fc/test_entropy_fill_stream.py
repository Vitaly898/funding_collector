import json
import threading
from decimal import Decimal
from types import SimpleNamespace

import pytest

from funding_collector.entropy_fill_stream import EntropyFillStream


def test_only_this_accounts_exact_market_and_acknowledged_order_wake_reconciliation():
    wake = threading.Event()
    stream = EntropyFillStream('0xABC', 'io:META', lambda: True, wake)
    stream.track(7)
    frames = [('0xdef', 'io:META', 7), ('0xabc', 'META', 7),
              ('0xabc', 'io:META', 8), ('0xAbC', 'io:META', 7)]

    class Socket:
        def send(self, raw):
            assert json.loads(raw)['subscription'] == {'type':'userFills', 'user':'0xabc'}

        def recv(self, timeout):
            assert not wake.is_set()
            who, symbol, oid = frames.pop(0)
            if not frames:
                stream._stop.set()
            return json.dumps({'channel':'userFills', 'data':{
                'user':who, 'fills':[{'coin':symbol, 'oid':oid}]}})

    stream.listen(Socket())
    assert wake.is_set()


@pytest.mark.parametrize('bad', [
    {'side':'B'}, {'coin':'META'}, {'oid':8}, {'sz':'.021'},
    {'px':'99'}, {'tid':None}, {'time':0},
])
def test_full_proof_requires_exact_order_and_conserves_quantity(bad):
    stream = EntropyFillStream('owner','io:META',lambda:True,threading.Event())
    stream.begin(SimpleNamespace(client_id='cid',quantity=Decimal('.024'),price=Decimal('100'),side='sell'))
    row = dict(side='A',coin='io:META',oid=7,sz='.012',px='100',tid=1,time=123)
    def send(*rows):
        stream.handle(dict(channel='userFills',data=dict(user='owner',fills=rows)))
    send(row,row)
    stream.track(7)
    assert stream.complete(client_id='cid') is None
    send(dict(row,tid=2) | bad)
    assert stream.complete(client_id='cid') is None


def test_replay_deduplicated_and_conflicting_trade_cannot_complete_order():
    stream = EntropyFillStream('owner','io:META',lambda:True,threading.Event())
    stream.begin(SimpleNamespace(client_id='cid',quantity=Decimal('.024'),price=Decimal('100'),side='sell'))
    row = dict(side='A',coin='io:META',oid=7,sz='.024',px='101',tid=1,time=123)
    def send(r):
        stream.handle(dict(channel='userFills',data=dict(user='owner',fills=[r])))
    send(row)
    stream.track(7)
    send(row)
    assert stream.complete(order_id=7)[1] == [row]
    assert stream.complete(client_id='other') is None
    send(dict(row,px='100'))
    assert stream.complete(order_id=7) is None
