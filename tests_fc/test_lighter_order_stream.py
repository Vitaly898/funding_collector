"""Synthetic private-order hints only; no exchange transport or credentials."""
import json
import threading


def frame(**changes):
    row=dict(owner_account_index=123,market_index=0,client_order_index=7,
             order_index=99,status='filled')
    row.update(changes)
    return json.dumps(dict(type='update/account_all_orders',channel='account_all_orders:123',orders={'0':[row]}))


def test_exact_scoped_known_order_hint_coalesces_without_any_fill_authority():
    from funding_collector.lighter_order_stream import OrderStream
    wake=threading.Event()
    stream=OrderStream('lighter-core-mainnet',123,0,lambda:'synthetic',lambda:True,wake)
    stream.track(7)
    stream.handle(frame());stream.handle(frame())
    assert wake.is_set()
    wake.clear()
    for raw in [frame(owner_account_index=124),frame(market_index=1),frame(client_order_index=8),
                '{}','not json',json.dumps(dict(type='update/account_all_orders',channel='account_all_orders:124',orders={'0':[]})),
                json.dumps(dict(type='update/account_all_orders',channel='account_all_orders:123',orders={'1':[]}))]:
        stream.handle(raw)
        assert not wake.is_set()
    snapshot=json.loads(frame());snapshot['type']='subscribed/account_all_orders'
    stream.handle(json.dumps(snapshot));assert wake.is_set()
    assert not hasattr(stream,'fills') and not hasattr(stream,'submit')


def test_stream_connects_authenticates_heartbeats_and_wakes_without_rpc(monkeypatch):
    import time
    from funding_collector.lighter_order_stream import OrderStream, MAX_FRAME
    sent = []; options = []; read = threading.Event(); closed = threading.Event()
    class Socket:
        messages = [json.dumps({'type':'connected'}),json.dumps({'type':'ping'}),frame()]
        def __enter__(self): return self
        def __exit__(self, *args): self.close()
        def send(self, value): sent.append(json.loads(value))
        def recv(self, timeout):
            if self.messages: return self.messages.pop(0)
            read.set(); closed.wait(.02)
            raise TimeoutError()
        def close(self): closed.set()
    def connect(url, **kwargs):
        options.append((url, kwargs));return Socket()
    wake=threading.Event()
    stream=OrderStream('lighter-rh-mainnet',123,0,lambda:'synthetic-auth',lambda:True,wake)
    stream.track(7)
    stream.start(connector=connect)
    try:
        assert wake.wait(2) and read.wait(2)
        assert options[0][0]=='wss://api.rh.lighter.xyz/stream'
        assert options[0][1]['max_size']==MAX_FRAME and options[0][1]['proxy'] is None
        assert sent[0]==dict(type='subscribe',channel='account_all_orders/123',auth='synthetic-auth')
        assert dict(type='pong') in sent
    finally: stream.close()
    assert closed.is_set() and not stream._thread.is_alive()


def test_inactive_stream_cannot_connect_or_publish():
    from funding_collector.lighter_order_stream import OrderStream
    wake=threading.Event();calls=[]
    stream=OrderStream('lighter-core-mainnet',123,0,lambda:'synthetic',lambda:False,wake)
    stream.track(7);stream.handle(frame())
    stream.start(connector=lambda *a,**kw:calls.append(a));stream.close()
    assert not calls and not wake.is_set()
