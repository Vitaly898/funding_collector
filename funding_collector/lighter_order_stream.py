"""Child-local private order notifications: hints, never execution evidence.

Official contract: https://docs.lighter.xyz/api/websocket (account_all_orders).
The only outward callback is Event.set(); no frames/auth/errors cross IPC.
"""
import json
import logging
import threading
import time

from .live import DEPLOYMENTS
from .domain import Reject

MAX_FRAME = 128 * 1024


class OrderStream:
    def __init__(self, deployment, account, market, auth, active, wake_event):
        if deployment not in ('lighter-core-mainnet', 'lighter-rh-mainnet'):
            raise Reject('unsupported private order stream')
        self.url = 'wss://' + DEPLOYMENTS[deployment][0].removeprefix('https://') + '/stream'
        self.account, self.market = account, market
        self._auth, self._active, self._wake = auth, active, wake_event
        self._known = set()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._socket = None
        self._thread = None

    def start(self, *, connector=None):
        if self._thread is not None:
            return
        if connector is None:
            from websockets.sync.client import connect
            connector = connect
        self._thread = threading.Thread(target=self._run, args=(connector,), daemon=True,
                                        name='private-order-hints')
        self._thread.start()

    def _enabled(self):
        try:
            return not self._stop.is_set() and self._active()
        except Exception:
            return False

    def _run(self, connector):
        # Never allow WebSocket debug logging to publish subscription auth.
        logger = logging.Logger('private-order-hints', level=logging.CRITICAL)
        logger.addHandler(logging.NullHandler());logger.propagate = False
        while self._enabled():
            try:
                with connector(self.url, proxy=None, max_size=MAX_FRAME, max_queue=4,
                               compression=None, open_timeout=3, close_timeout=1,
                               ping_interval=15, ping_timeout=10, logger=logger) as socket:
                    with self._lock:
                        self._socket = socket
                    # SDK auth lives 60s; proactively reconnect with fresh auth at 45s.
                    deadline = time.monotonic() + 45
                    subscribed = False
                    while self._enabled() and time.monotonic() < deadline:
                        try:
                            raw = socket.recv(timeout=.5)
                        except TimeoutError:
                            continue
                        if not isinstance(raw, (str, bytes)) or len(raw) > MAX_FRAME:
                            break
                        message = json.loads(raw)
                        if not isinstance(message, dict) or message.get('error') is not None:
                            break
                        if message.get('type') == 'connected' and not subscribed:
                            if not self._enabled():break
                            token = self._auth()
                            if not isinstance(token, str) or not token or not self._enabled():break
                            socket.send(json.dumps(dict(type='subscribe',
                                channel=f'account_all_orders/{self.account}', auth=token)))
                            del token
                            subscribed = True
                        elif message.get('type') == 'ping':
                            socket.send(json.dumps(dict(type='pong')))
                        elif subscribed:
                            self.handle(raw)
            except Exception:
                pass  # Notifications are optional hints; ordinary REST polling survives.
            finally:
                with self._lock:
                    self._socket = None
            if self._stop.wait(1):break

    def close(self):
        self._stop.set()
        with self._lock:
            socket = self._socket
        if socket is not None:
            try:socket.close()
            except Exception:pass
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=4)

    def track(self, client_index):
        with self._lock:
            self._known.add(client_index)

    def handle(self, raw):
        if not isinstance(raw, (str, bytes)) or len(raw) > MAX_FRAME or not self._active():
            return
        try:
            message = json.loads(raw)
            if (not isinstance(message, dict) or message.get('error') is not None
                    or message.get('type') not in ('subscribed/account_all_orders', 'update/account_all_orders')
                    or message.get('channel') != f'account_all_orders:{self.account}'
                    or not isinstance(message.get('orders'), dict)):
                return
            rows = message['orders'].get(str(self.market))
            if not isinstance(rows, list):
                return
            with self._lock:
                known = self._known.copy()
            for row in rows:
                if (isinstance(row, dict)
                        and type(row.get('owner_account_index')) is int and row['owner_account_index'] == self.account
                        and type(row.get('market_index')) is int and row['market_index'] == self.market
                        and type(row.get('client_order_index')) is int and row['client_order_index'] in known
                        and type(row.get('order_index')) is int and row['order_index'] > 0
                        and isinstance(row.get('status'), str)):
                    self._wake.set()
                    return
        except (ValueError, TypeError, RecursionError):
            return
