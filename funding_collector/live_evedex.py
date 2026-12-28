"""EVEDEX Arbitrum One: account reads, scoped entries and native quantity-based closes."""
from datetime import date, datetime, timezone
from decimal import Decimal
from http.client import IncompleteRead
import json
import re
import socket
import ssl
import time
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

from .domain import Reject, number
from .evedex import LIVE, ORIGIN, REVIEWED, live_market
from .execution_failure import VenueReadError, refusal_stage
from .live import OrderLedger
from .public import NoRedirect


def credentials(encoded):
    from eth_account import Account
    data = json.loads(encoded)
    if (set(data) != {'owner', 'api_key', 'oct_private_key'}
            or not re.fullmatch(r'0x[0-9A-Fa-f]{40}', data['owner'])
            or not re.fullmatch(r'[\x21-\x7e]{1,512}', data['api_key'])):
        raise Reject('invalid_credentials')
    wallet = Account.from_key(data['oct_private_key'])
    if data['owner'].lower() == wallet.address.lower():
        raise Reject('dedicated EVEDEX OCT key required')
    return data, wallet


def _sign(wallet, wire, schema, fields, decimals):
    from eth_account.messages import encode_typed_data
    message = dict(wire)
    for key in decimals:
        scaled = Decimal(wire[key]) * 10**8
        if scaled != int(scaled):
            raise Reject('EVEDEX matcher precision exceeded')
        message[key] = int(scaled)
    domain = dict(name='EVEDEX', version='2', chainId=42161,
                  salt='0x5792f7333c35db190e30acc144f049fd15b24f552c0010b8b3e06f9105c37c5a')
    typed = encode_typed_data(domain, {schema:[dict(name=n,type=t) for n,t in fields]}, message)
    wire['signature'] = '0x' + bytes(wallet.sign_message(typed).signature).hex()
    return wire


def signed_close(wallet, ident, instrument, quantity, leverage):
    """Official signPositionCloseOrder V2: quantity in base, no side or limit price."""
    wire = dict(id=ident, instrument=instrument, leverage=leverage, quantity=format(quantity, 'f'), chainId='42161')
    fields = [('id','string'), ('instrument','string'), ('leverage','uint32'), ('quantity','uint96'), ('chainId','uint256')]
    return _sign(wallet, wire, 'position_close_order', fields, ('quantity',))


def signed_limit(wallet, ident, instrument, order, leverage):
    """Wire contract of @evedex/exchange-crypto 1.1.6 signLimitOrder."""
    fields = [('id','string'), ('instrument','string'), ('side','string'), ('leverage','uint32'),
              ('quantity','uint96'), ('limitPrice','uint80'), ('chainId','uint256')]
    wire = dict(id=ident, instrument=instrument, side=order.side.upper(), leverage=leverage,
                quantity=format(order.quantity, 'f'), limitPrice=format(order.price, 'f'), chainId='42161')
    _sign(wallet, wire, 'new_limit_order', fields, ('quantity','limitPrice'))
    wire['timeInForce'] = 'GTC' if order.kind == 'LIMIT' else 'IOC'
    return wire


class EvedexAccount:
    def _request(self, method, path, body=None):
        # Only called by typed operations below. No redirects, ambient proxies or retries.
        request = Request(ORIGIN + '/api/' + path, method=method,
                          data=json.dumps(body).encode() if body is not None else None,
                          headers={'X-API-Key':self._key, 'Content-Type':'application/json','Cache-Control':'no-cache'})
        try:
            with build_opener(ProxyHandler({}), NoRedirect()).open(request, timeout=8) as response:
                raw = response.read(2_000_001)
                if len(raw) > 2_000_000:
                    raise ValueError()
                return json.loads(raw, parse_float=Decimal) if raw else None
        except HTTPError as error:
            with error:
                if method == 'GET':
                    if error.code == 404:
                        try:
                            body = json.loads(error.read(4097))
                        except (OSError, ValueError, IncompleteRead):
                            body = None
                        if isinstance(body, dict) and body.get('label') == 'order_not_found_error':
                            raise VenueReadError('read_not_found') from None
                        raise VenueReadError('api_refused') from None
                    if error.code == 429:
                        raise VenueReadError('read_rate_limited') from None
                    if error.code == 408:
                        raise VenueReadError('read_timeout') from None
                    if 500 <= error.code < 600:
                        raise VenueReadError('read_server_error') from None
                    raise VenueReadError('api_refused') from None
            raise Reject('EVEDEX private request unavailable') from None
        except (OSError, IncompleteRead) as error:
            if method == 'GET':
                cause = error.reason if isinstance(error, URLError) else error
                if isinstance(cause, TimeoutError):
                    raise VenueReadError('read_timeout') from None
                if (isinstance(cause, (ConnectionError, socket.gaierror, IncompleteRead))
                        or isinstance(error, URLError) and isinstance(cause, OSError) and not isinstance(cause, ssl.SSLError)):
                    raise VenueReadError('read_connection') from None
            raise Reject('EVEDEX private request unavailable') from None
        except ValueError:
            if method == 'GET':
                raise VenueReadError('read_invalid_response') from None
            raise Reject('EVEDEX private request unavailable') from None
        except Exception:
            raise Reject('EVEDEX private request unavailable') from None

    def _user_profile(self):
        user = self._request('GET', 'user/me')
        if user['id'] != self.identity.account or user['wallet'].lower() != self.owner.lower():
            raise Reject('EVEDEX account identity mismatch')
        # Position.user can be the decimal exchangeId rather than the profile UUID.
        exchange_id = user.get('exchangeId')
        self._position_owners = {self.identity.account}
        if type(exchange_id) in (str, int) and re.fullmatch(r'[0-9]+', str(exchange_id)):
            self._position_owners.add(str(exchange_id))
        return user

    def _account_rows(self, raw, *, owners=None):
        if owners is None:
            owners = {self.identity.account}
        rows = raw['list'] if isinstance(raw,dict) else raw
        if (not isinstance(rows,list) or len(rows) >= 1000
                or isinstance(raw,dict) and raw.get('total',len(rows)) != len(rows)
                or any(r['user'] not in owners for r in rows)):
            raise Reject('incomplete EVEDEX account response')
        return rows

    def _open_positions(self):
        if not hasattr(self, '_position_owners'):
            self._user_profile()
        for row in self._account_rows(self._request('GET', 'position'), owners=self._position_owners):
            qty = number(row['quantity'])
            if (qty < 0 or not re.fullmatch(r'[A-Za-z0-9_.-]{1,48}', row['instrument'])
                    or row['side'] not in ('BUY', 'SELL')):
                raise Reject('invalid EVEDEX position')
            # The exchange also returns rows for instruments with no exposure.
            if qty:
                yield row, qty if row['side'] == 'BUY' else -qty

    async def portfolio(self):
        self.authority.require_read(self.identity)
        self._user_profile()
        positions = [dict(symbol=row['instrument'], quantity=str(qty), pnl=str(number(row['unRealizedPnL'])))
                     for row, qty in self._open_positions()]
        equity = None
        try:
            balance = self._request('GET', 'market/available-balance')
            funding = balance['funding']
            if funding['currency'] == 'usdt':
                # Funding is settled trading cash; open PnL is not yet realized.
                equity = str(number(funding['balance']) + sum(number(p['pnl']) for p in positions))
            volumes = {(p['instrument'], p['side']): str(number(p['volume'])) for p in balance['position']}
            for p in positions:
                side = 'BUY' if number(p['quantity']) > 0 else 'SELL'
                p['volume'] = volumes.get((p['symbol'], side))
        except (ValueError, KeyError, TypeError):
            pass
        return dict(positions=positions, equity=equity)


def portfolio_factory(spec, secret):
    """Child-only account reader, independent of any tradable instrument or order ledger."""
    from types import SimpleNamespace
    data, wallet = credentials(secret)
    if spec.identity.deployment != LIVE or spec.identity.signer != wallet.address:
        raise Reject('EVEDEX portfolio scope mismatch')
    reader = EvedexAccount()
    reader.identity, reader.authority = spec.identity, spec.authority()
    reader.owner, reader._key = data['owner'], data['api_key']
    # Metadata handshake required by the existing isolated session protocol.
    reader.market = SimpleNamespace(symbol=spec.symbol, market_id=spec.asset_id, size_step='1')
    return reader, None


class EvedexPrivate(EvedexAccount):
    post_only_limits = False

    def __init__(self, identity, secret, market, authority, journal, leverage, *, native_close=False):
        data, wallet = credentials(secret)
        authority.require_read(identity)
        contract = live_market(market.raw)
        if (identity.deployment != LIVE or wallet.address != identity.signer
                or (contract.base_asset, contract.market_id) != (market.symbol, market.market_id)
                or type(leverage) is not int or not 1 <= leverage <= market.raw['maxLeverage']):
            raise Reject('invalid EVEDEX execution scope')
        self.market, self.identity, self.authority = market, identity, authority
        self.owner, self._key, self._wallet = data['owner'], data['api_key'], wallet
        self.leverage = leverage
        self.supports_native_close = native_close
        self.ledger = OrderLedger(journal, identity)

    async def registration(self):
        self.authority.require_read(self.identity)
        user = self._user_profile()
        delegates = self._request('GET','user/oct/delegate')['list']
        if (user.get('disabledPFTrading') is not False
                or sum(r['delegate'].lower() == self.identity.signer.lower() for r in delegates) != 1):
            raise Reject('EVEDEX user or registered OCT delegate mismatch')

    async def positions(self):
        result = []
        for row, qty in self._open_positions():
            wire = row['instrument']
            if wire == self.market.symbol:
                raise Reject('ambiguous EVEDEX position instrument')
            symbol = REVIEWED[wire][2] if wire in REVIEWED else wire
            if wire == self.market.raw['name']:
                symbol = self.market.symbol
            result.append(dict(symbol=symbol, quantity=str(qty)))
        return result

    async def open_orders(self):
        return self._account_rows(self._request('GET','order/opened'))

    async def leverage_state(self, target):
        # EVEDEX specifies leverage on each signed order, not an account setter.
        from .leverage import observation
        if target != self.leverage:
            raise Reject('leverage scope mismatch')
        return observation(self.leverage, self.market.raw['maxLeverage'], 'venue', target)

    def _wire_id(self, client_id, nonce):
        day = (datetime.fromtimestamp(nonce/1000, timezone.utc).date() - date(2025,7,24)).days
        return f'{day:05d}:{nonce:016x}{client_id[2:12]}'

    def _owned(self, client_id):
        row = self.ledger.db.execute('SELECT nonce, request, status FROM orders WHERE id=?',(client_id,)).fetchone()
        if not row:
            raise Reject('unreserved EVEDEX order')
        return self._wire_id(client_id,row[0]), json.loads(row[1]), row[2]

    def _read_owned_order(self, route, local_status):
        try:
            return self._request('GET', route)
        except VenueReadError as error:
            if error.code == 'read_not_found' and local_status == 'ACK_ONLY':
                # The matched submission ACK proves ownership, not execution.
                # Keep observing the reserved ID until the read endpoint sees it.
                raise VenueReadError('ack_lookup_pending') from None
            raise

    def _match(self, raw, ident, request):
        close = str(request.get('reduce_only')) == 'True'
        if (raw['id'] != ident or raw['instrument'] != self.market.raw['name']
                or str(raw['user']) not in getattr(self, '_position_owners', {self.identity.account})
                or raw['side'] != request['side'].upper() or raw['type'] != ('MARKET' if close else 'LIMIT')
                or number(raw['quantity'], True) != number(request['quantity'], True)
                or (not close and number(raw['limitPrice'], True) != number(request['price'], True))):
            raise Reject('foreign EVEDEX order')

    async def submit(self, order):
        self.authority.check(self.identity,self.market.symbol,self.market.market_id,order)
        if order.reduce_only and (not self.supports_native_close or order.kind != 'MARKET'):
            raise Reject('EVEDEX protected reduce-only exit unavailable')
        self.market.validate(order.quantity,order.price)
        await self.registration()
        if order.reduce_only:
            inventory = [number(row['quantity']) for row in await self.positions() if row['symbol'] == self.market.symbol]
            if len(inventory) != 1 or inventory[0] * (1 if order.side == 'sell' else -1) < order.quantity:
                raise Reject('insufficient EVEDEX position to close')
        self.authority.check(self.identity,self.market.symbol,self.market.market_id,order)
        nonce = self.ledger.reserve(order,int(time.time()*1000),monotonic=True)
        ident = self._wire_id(order.client_id, nonce)
        try:
            instrument = self.market.raw['name']
            if order.reduce_only:
                wire = signed_close(self._wallet, ident, instrument, order.quantity, self.leverage)
                raw = self._request('POST', f'v2/position/{instrument}/close', wire)
            else:
                wire = signed_limit(self._wallet,ident,instrument,order,self.leverage)
                raw = self._request('POST','v2/order/limit',wire)
            self._match(raw,ident,vars(order))
            status = 'ACK_ONLY'
        except Exception:
            status = 'UNKNOWN'
        self.ledger.status(order.client_id,status)
        return dict(status=status,filled_base=None)

    async def order_status(self, client_id):
        ident, request, local_status = self._owned(client_id)
        raw = self._read_owned_order('order/'+ident, local_status)
        with refusal_stage('order_status_validation'):
            self._match(raw,ident,request)
            status = {'INTENTION':'pending','NEW':'open','PARTIALLY_FILLED':'partially_filled','FILLED':'filled',
                      'CANCELLED':'canceled','EXPIRED':'expired','REJECTED':'rejected'}.get(raw['status'])
            remaining = number(raw['unFilledQuantity'])
            qty = number(request['quantity'])
            if not status or not 0 <= remaining <= qty or status=='filled' and remaining != 0:
                raise Reject('unknown EVEDEX order state')
        self.ledger.status(client_id,'ACK_ONLY')
        return dict(order_id=ident,status=status,filled_base=str(qty-remaining))

    async def cancel_maker(self, client_id, order_id):
        ident, request, _ = self._owned(client_id)
        if ident != order_id or request['kind'] != 'LIMIT':
            raise Reject('unowned EVEDEX maker')
        self._request('DELETE','order/'+ident)

    async def fills(self, order_id):
        if not isinstance(order_id,str) or not re.fullmatch(r'[0-9]{5}:[0-9a-f]{26}',order_id):
            raise Reject('invalid EVEDEX order id')
        nonce = int(order_id[6:22],16)
        if nonce >= 2**63:
            raise Reject('unowned EVEDEX fills')
        row = self.ledger.db.execute('SELECT id,status FROM orders WHERE nonce=?',(nonce,)).fetchone()
        if not row or self._wire_id(row[0],nonce) != order_id:
            raise Reject('unowned EVEDEX fills')
        rows = self._read_owned_order('order/'+order_id+'/fill', row[1])
        if not isinstance(rows,list) or len(rows)>=1000 or len({r['id'] for r in rows})!=len(rows):
            raise Reject('incomplete EVEDEX fills')
        result = []
        for r in rows:
            fees = r['fee']
            fee = fees[0] if len(fees)==1 else {}
            coin = {'usd':'USD','usdc':'USDC','usdt':'USDT'}.get(str(fee.get('coin')).lower())
            result.append(dict(id=r['id'],quantity=str(number(r['fillQuantity'],True)),
                               price=str(number(r['fillPrice'],True)),fee=str(number(fee['quantity'])) if coin else None,
                               fee_currency=coin,executed_at=str(datetime.fromisoformat(r['createdAt'].replace('Z','+00:00')).timestamp())))
        return result

    def close(self):
        self.ledger.close()
        self._wallet = self._key = None
