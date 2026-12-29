"""One durable single-venue round trip. Signer sessions exist only for preflight
or an exact order; waiting for a candle needs no unlocked key."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from decimal import Decimal
import math
import threading
import time
from types import SimpleNamespace
import uuid

from .connection_catalog import locate
from .convergence import HOUR, cash_flow, hourly_spreads, inventory, latest_signal, quote, target_reached
from .domain import Reject, number
from .keystore import KeyStore
from .live import Identity, Order
from .live_markets import ASTER, BINANCE, BYBIT, EXT
from .managed_custody import ManagedCustody
from .operation_history import CONVERGENCE_DIRECTORY
from .paper import atomic_json
from .signer_session import ACK, ConvergenceSpec, SignerSession
from .stepwise import MAKER_OPEN
from .supervised import public_snapshot


class Stopped(Exception):
    pass


def new_state(ident, config, now):
    return dict(id=ident, config=config, phase='WAITING', checked_hour=int(now)//HOUR*HOUR,
                signal=None, pending=None, fills=[], reason=None, last_error=None, closed_at=None)


class ConvergenceRun:
    def __init__(self, service, state, *, candles=hourly_spreads, clock=time.time):
        self.root = service.root
        self.path = self.root / CONVERGENCE_DIRECTORY / state['id']
        self.state = state
        self.config = state['config']
        self.identity = Identity(**self.config['identity'])
        self.reader = service._reader or public_snapshot
        self.settled_amount = service._settled_amount
        self.session_factory = service._factory or SignerSession
        self.candles, self.clock = candles, clock
        self.halt = threading.Event()
        self.thread = None
        self.session_lock = threading.Lock()
        self.session = None
        self.specs = tuple(self._spec(i, leg) for i, leg in enumerate(self.config['legs']))

    def _spec(self, index, leg):
        venue = self.identity.deployment
        suffix = {ASTER:'USDT', BINANCE:'USDT', BYBIT:'USDT', EXT:'-USD'}.get(venue)
        symbol = leg['symbol']
        if suffix:
            if not symbol.endswith(suffix):
                raise Reject('invalid convergence wire symbol')
            symbol = symbol[:-len(suffix)]
        return ConvergenceSpec(self.identity, symbol, leg['asset_id'], '1', '1', '50',
                               str(self.path / f'signer-{index}'), str(self.path / f'public-{index}'),
                               fee_rate_cap='0.0005' if venue==EXT else None, leverage=self.config['leverage'])

    @property
    def running(self):
        return self.thread is not None and self.thread.is_alive()

    @property
    def occupied(self):
        return self.running or self.state['phase'] not in ('WAITING', 'DONE')

    def update(self, **changes):
        state = dict(self.state, **changes)
        atomic_json(self.path/'run.json', state)
        self.state = state

    def check_active(self):
        if self.halt.is_set():
            raise Stopped()

    def start(self):
        self.halt.clear()
        self.thread = threading.Thread(target=self._run, daemon=True, name=self.state['id'])
        self.thread.start()

    def stop(self):
        self.halt.set()
        with self.session_lock:
            if self.session is not None:
                self.session.close()

    def _run(self):
        try:
            asyncio.run(self._loop())
        except Stopped:
            pass
        except Exception as error:
            known = {'positions_not_flat', 'open_orders_present', 'leverage_limit', 'connection_not_found',
                     'runtime_locked', 'position_mismatch', 'order_unconfirmed', 'close_incomplete',
                     'quote_unavailable', 'exit_adapter_unsupported', 'managed_custody_unavailable'}
            if not self.halt.is_set():
                self.update(last_error=str(error) if str(error) in known else 'execution_refused')

    async def _loop(self):
        self.check_active()
        if self.state['phase']=='WAITING':
            for index, spec in enumerate(self.specs):
                with self.signer(spec, readonly=True) as session:
                    await session.registration()
                    await self.check_inventory(session, index)
                    leverage = await session.leverage_state()
                    if self.config['leverage'] > number(leverage['maximum']):
                        raise Reject('leverage_limit')
        while not self.halt.is_set() and self.state['phase']!='DONE':
            delay = await self.tick()
            if delay:
                self.halt.wait(delay)

    @contextmanager
    def signer(self, spec, *, readonly=False):
        self.check_active()
        location = locate(self.root, self.identity)
        if not location:
            raise Reject('connection_not_found')
        bundle, slot = location
        vault = KeyStore(bundle/f'vault-{slot}')
        if vault.identity()!=self.identity:
            raise Reject('connection_not_found')
        password = ManagedCustody(bundle).password(slot)
        session = self.session_factory(vault, spec)
        try:
            # A stop during hydration fences the session before its first RPC.
            if readonly:
                session.unlock_readonly(password, lifetime=120)
            else:
                session.unlock(password, confirmation=ACK, lifetime=180)
            del password
            with self.session_lock:
                self.check_active()
                self.session = session
            if not session.supports_target_exit:
                raise Reject('exit_adapter_unsupported')
            yield session
        finally:
            with self.session_lock:
                self.session = None
                session.close()
                vault.lock()

    async def check_inventory(self, session, index):
        # Some adapters return just the selected market even for an account read.
        spec = self.specs[index]
        for attempt in range(3):
            self.check_active()
            positions = await session.positions()
            entries = [number(row['quantity']) for row in positions if row['symbol']==spec.symbol]
            if len(entries)<=1 and sum(entries)==inventory(self.state['fills'], index):
                break
            if attempt==2:
                raise Reject('position_mismatch' if self.state['fills'] else 'positions_not_flat')
            self.halt.wait(1)
        if await session.open_orders():
            raise Reject('open_orders_present')

    async def verify_leg(self, index, *, prepare_leverage=False):
        with self.signer(self.specs[index], readonly=not prepare_leverage) as session:
            await self.check_inventory(session, index)
            if prepare_leverage:
                self.check_active()
                await session.apply_leverage()

    def sample(self, index):
        spec = self.specs[index]
        sample = self.reader(spec)
        if (sample[0].symbol, sample[0].market_id)!=(spec.symbol, spec.asset_id):
            raise Reject('market scope changed')
        return sample

    async def tick(self):
        self.check_active()
        phase = self.state['phase']
        signal = self.state['signal']
        if self.state['pending']:
            await self.execute_pending(send=False)
            return 0
        if phase in ('WAITING', 'HOLDING'):
            now = self.clock()
            end = int(now)//HOUR*HOUR
            if phase=='HOLDING' and now>=signal['deadline']:
                self.update(phase='CLOSING', reason='timeout')
                return 0
            previous = self.state['checked_hour']
            if end<=previous:
                return max(1, min(60, end+HOUR-now))
            try:
                if phase=='HOLDING':
                    spreads = self.candles(self.config, end, count=(end-signal['at'])//HOUR)
                else:
                    spreads = self.candles(self.config, end)
            except (OSError, ValueError, KeyError, TypeError):
                if self.state['last_error']!='candles_unavailable':
                    self.update(last_error='candles_unavailable')
                return 20
            self.check_active()
            change = dict(checked_hour=end, last_error=None)
            if phase=='HOLDING':
                if target_reached(signal, spreads, end):
                    change.update(phase='CLOSING', reason='target')
            elif end==previous+HOUR and self.clock()<end+HOUR:
                fresh = latest_signal(spreads, end)
                if fresh:
                    change.update(phase='ENTRY', signal=fresh)
            self.update(**change)
            return 0
        if phase=='ENTRY':
            if self.clock()>=signal['at']+HOUR:
                self.update(phase='DONE', closed_at=self.clock(), reason='signal_expired')
                return 0
            with ThreadPoolExecutor(max_workers=2) as pool:
                a, b = pool.map(self.sample, (0, 1))
            nominal = number(self.config['notional_usd'], True)
            side = 'sell' if signal['side']==1 else 'buy'
            maker = quote(a, side, notional=nominal, maker=True)
            hedge = quote(b, 'buy' if side=='sell' else 'sell', notional=nominal)
            ratio = number(maker['price'])/number(hedge['price'])
            # Leave room for round-trip execution costs; never post after the
            # live executable ratio has already converged.
            if signal['side']*(math.log(ratio)-signal['center'])<=.0025:
                self.update(phase='DONE', closed_at=self.clock(), reason='edge_gone')
            else:
                await self.verify_leg(1, prepare_leverage=True)
                await self.place(0, maker)
        elif phase=='HEDGE':
            if self.clock()>=signal['deadline']:
                self.update(phase='CLOSING', reason='timeout')
                return 0
            await self.verify_leg(0)
            # Only settled primary trades contribute to the counter-leg budget.
            nominal = abs(cash_flow(self.state['fills']))
            side = 'buy' if signal['side']==1 else 'sell'
            sample = self.sample(1)
            try:
                hedge = quote(sample, side, notional=nominal)
            except Reject:
                self.update(phase='CLOSING', reason='hedge_unavailable')
                return 0
            await self.place(1, hedge)
        elif phase=='VERIFYING':
            await self.verify_leg(0)
            await self.verify_leg(1)
            self.update(phase='HOLDING')
        elif phase=='CLOSING':
            for i in (0, 1):
                qty = inventory(self.state['fills'], i)
                if qty:
                    terms = quote(self.sample(i), 'sell' if qty>0 else 'buy', quantity=abs(qty))
                    await self.place(i, terms, closing=True)
                    return 0
            await self.verify_leg(0)
            await self.verify_leg(1)
            self.update(phase='DONE', closed_at=self.clock(), last_error=None)
        else:
            raise Reject('invalid convergence phase')
        return 0

    async def place(self, index, terms, *, closing=False):
        order = dict(**terms, client_id='0x'+uuid.uuid4().hex, reduce_only=closing)
        await self.execute_pending(send=True, prepared=dict(leg=index, order=order, cancel_requested=False))

    async def execute_pending(self, *, send, prepared=None):
        pending = prepared if send else self.state['pending']
        index = pending['leg']
        order = Order(**pending['order'])
        spec = replace(self.specs[index], exact_order=order, max_quantity=str(order.quantity),
                       max_notional=str(order.quantity*order.price*Decimal('1.01')),
                       allow_close=order.reduce_only, leverage=None if order.reduce_only else self.config['leverage'])
        with self.signer(spec) as session:
            if send:
                await self.check_inventory(session, index)
                self.check_active()
                if not order.reduce_only:
                    await session.apply_leverage()
                self.check_active()
                if self.state['phase']=='ENTRY' and self.clock()>=self.state['signal']['at']+HOUR:
                    self.update(phase='DONE', reason='signal_expired', closed_at=self.clock())
                    return
                self.update(pending=pending)
                self.check_active()
                try:
                    await session.submit(order)
                except Exception:
                    # The next tick opens the same journal and observes the
                    # original client ID. A transport exception is not a rejection.
                    return
            # Never resubmit a prepared order, even after losing its ACK.
            start = time.monotonic()
            while time.monotonic()-start<100:
                self.check_active()
                result = await session.observe_convergence()
                if result['status']=='unreserved':
                    retries = self.state.get('unreserved', 0)+1
                    self.update(pending=None, unreserved=retries)
                    if retries>=3:
                        if self.state['phase']=='HEDGE':
                            self.update(phase='CLOSING', reason='hedge_unavailable')
                        else:
                            raise Reject('quote_unavailable')
                    return
                if result['settled']:
                    self.record_settlement(index, order, result['fills'])
                    return
                cancel = result['fills'] or not send or time.monotonic()-start>=30
                if order.kind=='LIMIT' and cancel and result['status'] in MAKER_OPEN and not pending['cancel_requested']:
                    pending = dict(pending, cancel_requested=True)
                    self.update(pending=pending)
                    self.check_active()
                    await session.cancel_maker(order.client_id)
                self.halt.wait(1)
        raise Reject('order_unconfirmed')

    def record_settlement(self, index, order, trades):
        total = sum((number(f['quantity'], True) for f in trades), Decimal(0))
        if total>order.quantity or len({f['id'] for f in trades})!=len(trades):
            raise Reject('ambiguous order settlement')
        fills = self.state['fills'] + [dict(f, leg=index, side=order.side, client_id=order.client_id,
                                            stage='exit' if order.reduce_only else 'entry') for f in trades]
        change = dict(pending=None, fills=fills, last_error=None, unreserved=0)
        if order.reduce_only:
            if not total:
                self.update(**change)
                raise Reject('close_incomplete')
        elif index==0:
            change['phase'] = 'HEDGE' if total else 'DONE'
            if not total:
                change.update(reason='maker_unfilled', closed_at=self.clock())
        elif total==order.quantity and abs(cash_flow(fills))<=Decimal('.01')*abs(cash_flow(self.state['fills'])):
            change['phase'] = 'VERIFYING'
        else:
            change.update(phase='CLOSING', reason='incomplete_hedge')
        self.update(**change)

    def summary(self):
        state = self.state
        return {k:state[k] for k in ('id', 'config', 'phase', 'signal', 'last_error', 'reason', 'checked_hour')} | {
            'running':self.running, 'pending_leg':(state['pending'] or {}).get('leg'),
            'positions':[str(inventory(state['fills'], n)) for n in (0, 1)]}

    def history(self, *, detail=False):
        state, fills = self.state, self.state['fills']
        if state['phase']!='DONE':
            return None
        opening = [f for f in fills if f['stage']=='entry']
        legs = [dict(symbol=leg['symbol'], deployment=self.identity.deployment,
                     quantity=str(abs(inventory(opening, n)))) for n, leg in enumerate(self.config['legs'])]
        fees = {}
        for f in fills:
            if f['fee'] is not None:
                currency = f['fee_currency']
                fees[currency] = fees.get(currency, Decimal(0))+number(f['fee'])
        opened_at = min((float(f['executed_at']) for f in opening if f.get('executed_at')), default=state['signal']['at'])
        row = dict(id=state['id'], convergence=True, legs=legs, side='sell' if state['signal']['side']==1 else 'buy',
                   quantity=legs[0]['quantity'], no_fills=not fills, reason=state['reason'],
                   opened_at=opened_at, closed_at=state['closed_at'], trade_pnl=str(cash_flow(fills)),
                   fees={k:str(v) for k,v in fees.items()}, fees_complete=all(f['fee'] is not None for f in fills))
        if detail:
            from .trade_history import add_settlement
            def grouped(stage):
                return {label:[f for f in fills if f['leg']==i and f['stage']==stage]
                        for i,label in enumerate(('primary','hedge'))}
            funding = self.settled_amount(SimpleNamespace(specs=self.specs),
                dict(intent=dict(side=row['side']), fills=grouped('entry'), exit=dict(fills=grouped('exit')))) if fills else None
            add_settlement(row, funding)
            row['fills'] = [dict(f, symbol=legs[f['leg']]['symbol'], deployment=self.identity.deployment) for f in fills]
        return row
