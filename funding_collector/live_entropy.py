"""Entropy's bounded private io bridge via official HL SDK, never native fallback.

Dedicated agent name is an application registration fence, NOT a protocol-level
permission. HL agents are account-wide and nonces are shared across dexes; do not
reuse this key with native HL or any other app. No registration/approval API.
"""
import time
from .domain import Reject
from .entropy import EntropyInstrument, USDC_TOKEN_ID, contract_identity
from .live_hyperliquid import HyperliquidPrivate

AGENT_NAMES=('funding-collector:entropy:io', 'arb:entropy:io')


class EntropyPrivate(HyperliquidPrivate):
    deployment='entropy-mainnet-io'
    dex='io'
    instrument_type=EntropyInstrument

    def __init__(self, exchange, info, identity, market, authority, journal):
        raw=market.raw
        if (market.base_asset!=market.symbol.removeprefix('io:')
                or raw.get('dex')!='io' or raw.get('coin')!=market.symbol
                or raw.get('underlying_id')!=contract_identity(market.symbol)
                or raw.get('collateral_asset')!='USDC'
                or raw.get('collateral_token_id')!=USDC_TOKEN_ID
                or not raw.get('units_verified') or raw.get('is_delisted')
                or type(raw.get('dex_index')) is not int or raw['dex_index']<1
                or type(raw.get('index_in_meta')) is not int or not 0<=raw['index_in_meta']<10000
                or market.market_id!=100000+raw['dex_index']*10000+raw['index_in_meta']):
            raise Reject('Entropy exact io contract metadata/collateral scope required')
        super().__init__(exchange,info,identity,market,authority,journal)
        self._fill_stream = None

    def start_order_stream(self, wake_event):
        from .entropy_fill_stream import EntropyFillStream
        if self._fill_stream is None:
            self._fill_stream = EntropyFillStream(self.identity.account, self.market.symbol,
                lambda: self.authority._until is None or time.monotonic() < self.authority._until,
                wake_event)
            self._fill_stream.start()

    def close(self):
        if self._fill_stream is not None:
            self._fill_stream.close()
        super().close()

    async def registration(self):
        self.authority.require_read(self.identity)
        # Official extraAgents is owner-scoped, not dex-scoped. Never claim otherwise.
        rows=self.info.extra_agents(self.identity.account)
        if not isinstance(rows,list):raise Reject('Entropy agent registration unavailable')
        matches=[r for r in rows if isinstance(r,dict)
                 and str(r.get('address','')).lower()==self.identity.signer.lower()]
        if (len(matches)!=1
                or type(matches[0].get('validUntil')) is not int
                or matches[0]['validUntil']<=int(time.time()*1000)+30000):
            raise Reject('dedicated Entropy namespace agent missing or expiring; no signing')
        if matches[0].get('name') not in AGENT_NAMES:
            from .execution_failure import ExecutionRefusal
            raise ExecutionRefusal('registration','entropy_agent_name_mismatch')

    async def submit(self, order):
        self.authority.check(self.identity,self.market.symbol,self.market.market_id,order)
        await self.registration()
        fast_maker = self._fill_stream and order.kind == 'LIMIT' and self.authority.independent
        if self._fill_stream:
            self._fill_stream.begin(order if fast_maker else None)
        ack = await super().submit(order)
        if self._fill_stream is not None and ack.get('order_id') is not None:
            self._fill_stream.track(ack['order_id'])
        return ack

    def _stream_status(self, client_id):
        evidence = self._fill_stream.complete(client_id=client_id) if self._fill_stream else None
        if evidence is not None:
            oid, _, received = evidence
            return dict(status='filled', order_id=oid, filled_base=None,
                        stream_received_at=str(received))

    async def order_status(self, client_id):
        self.authority.require_read(self.identity)
        status = self._stream_status(client_id)
        if status is not None:
            return status
        status = await super().order_status(client_id)
        # A fill may have arrived while REST was in flight. Never mask a
        # contradictory terminal state or a changed exchange order identity.
        if status['status'] in ('open','filled') and self._fill_stream:
            streamed = self._stream_status(client_id)
            if streamed and streamed['order_id'] == status['order_id']:
                return streamed
        return status

    async def fills(self, order_id):
        self.authority.require_read(self.identity)
        evidence = self._fill_stream.complete(order_id=order_id) if self._fill_stream else None
        if evidence is not None:
            return self._normalize_fills(order_id, evidence[1])
        return await super().fills(order_id)

    async def positions(self):
        rows=await super().positions()  # clearinghouseState explicitly dex='io'
        if any(not r['symbol'].startswith('io:') for r in rows):
            raise Reject('Entropy positions wrong dex namespace')
        return rows

    async def open_orders(self):
        rows=await super().open_orders()  # openOrders explicitly dex='io'
        if any(not isinstance(r,dict) or not str(r.get('coin','')).startswith('io:') for r in rows):
            raise Reject('Entropy open orders wrong dex namespace')
        return rows

    # Official orderStatus and userFills have no dex selector. The inherited
    # implementations require the exact scoped symbol for every matched cloid/order ID,
    # require USDC fees, reject incomplete history and never fall back to native.
