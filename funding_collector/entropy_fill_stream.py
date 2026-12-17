"""Child-local, venue-reported userFills for the currently submitted maker."""
import json
import time

from .domain import exact_sum, number, Reject
from .lighter_order_stream import PrivateOrderHints


class EntropyFillStream(PrivateOrderHints):
    def __init__(self, account, symbol, active, wake_event):
        super().__init__('wss://api.hyperliquid.xyz/ws', active, wake_event)
        self.account = account.lower()
        self.symbol = symbol
        self.order = None
        self.oid = None
        self.rows = []

    def begin(self, order):
        # A fill can arrive before the HTTPS placement ACK supplies its oid.
        with self._lock:
            self.order = order
            self.oid = None
            self.rows = []
            self._known.clear()

    def track(self, order_id):
        with self._lock:
            self.oid = order_id
            self._known.add(order_id)
            if self.rows is not None:
                self.rows = [(r,t) for r,t in self.rows if r['oid'] == order_id]
                if self.rows:
                    self._wake.set()

    def complete(self, *, client_id=None, order_id=None):
        with self._lock:
            order, oid = self.order, self.oid
            if (not order or not oid or not self.rows or not self._active()
                    or (client_id is not None and client_id != order.client_id)
                    or (order_id is not None and order_id != oid)):
                return None
            rows = list(self.rows)
        trades = {}
        try:
            for row, received in rows:
                if (row['oid'] != oid or row['coin'] != self.symbol
                        or row['side'] != ('B' if order.side == 'buy' else 'A')
                        or type(row['tid']) is not int or row['tid'] < 0
                        or type(row['time']) is not int or row['time'] <= 0):
                    return None
                price = number(row['px'], True)
                if ((order.side == 'buy' and price > order.price)
                        or (order.side == 'sell' and price < order.price)):
                    return None
                identity = (number(row['sz'], True), price, row['time'])
                old = trades.get(row['tid'])
                if old and old[0] != identity:
                    return None
                if not old:
                    trades[row['tid']] = (identity, row, received)
            if exact_sum(v[0][0] for v in trades.values()) != order.quantity:
                return None
        except (KeyError, TypeError, Reject):
            return None
        return oid, [v[1] for v in trades.values()], max(v[2] for v in trades.values())

    def listen(self, socket):
        socket.send(json.dumps({'method': 'subscribe', 'subscription': {
            'type': 'userFills', 'user': self.account}}))
        while self._enabled():
            try:
                raw = socket.recv(timeout=20)
            except TimeoutError:
                socket.send('{"method":"ping"}')
                continue
            self.handle(json.loads(raw))

    def handle(self, message):
        if message.get('channel') != 'userFills':
            return
        data = message['data']
        if data.get('user', '').lower() != self.account:
            return
        with self._lock:
            rows = [r for r in data['fills'] if r.get('coin') == self.symbol
                    and type(r.get('oid')) is int
                    and (self.oid is None or r['oid'] == self.oid)]
            matching = any(r['oid'] in self._known for r in rows)
            if self.order and self.rows is not None:
                if len(self.rows) + len(rows) <= 512:
                    received = time.time()
                    self.rows.extend((r, received) for r in rows)
                else:
                    self.rows = None  # Use ordinary REST reconciliation.
        if matching:
            self._wake.set()
