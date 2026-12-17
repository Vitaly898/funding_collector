"""One Lighter public implementation, two independent fixed deployments.

The Lighter public order-book schema specifies base amounts and USD prices for
perpetuals. This adapter accepts only that unit-linear subset, never invents a
contract/lot conversion, and rejects contradictory metadata explicitly.
"""
from decimal import Decimal
import time
import re

from .domain import Instrument, Book, Reject, number


def market_ioc_bound(market, quantity, side):
    """Widest Lighter wire price allowed by uint32 ticks and market notional rules."""
    from fractions import Fraction
    from math import ceil, floor
    quote_per_tick = Fraction(quantity) * Fraction(market.price_step)
    if side == 'buy':
        ticks = min(2**32 - 1, floor(Fraction(market.order_quote_limit) / quote_per_tick))
    elif side == 'sell':
        ticks = max(1, ceil(Fraction(market.min_quote) / quote_per_tick))
    else:
        raise Reject('invalid side')
    if not 1 <= ticks < 2**32:
        raise Reject('no valid Lighter market order price')
    price = ticks * market.price_step
    market.validate(quantity, price)
    return price


class LighterInstrument(Instrument):
    def market_ioc_price(self, quantity, side, executable_price):
        # Lighter requires a price even for MARKET/IOC. Use the last level
        # needed for this quantity; the wire maximum is only a validation bound.
        price = number(executable_price, True)
        bound = market_ioc_bound(self, quantity, side)
        if (price > bound if side == 'buy' else price < bound) or price >= 2**32 * self.price_step:
            raise Reject('Lighter executable price outside market order bounds')
        self.validate(quantity, price)
        return price


def normalize_market(raw):
    symbol=raw.get('symbol')
    if not isinstance(symbol,str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,29}',symbol):
        raise Reject('exact bounded Lighter market symbol required')
    if raw.get('market_type') != 'perp' or raw.get('status') != 'active':
        raise Reject('only active perpetual markets supported')
    if raw.get('is_frozen') or raw.get('market_config', {}).get('force_reduce_only'):
        raise Reject('market frozen or reduce-only')
    if number(raw.get('quote_multiplier', '1')) != 1:
        raise Reject('non-unit quote multiplier unsupported')
    def integer(value):
        if type(value) is int and value>=0:return value
        if isinstance(value,str) and value.isascii() and value.isdigit() and str(int(value))==value:return int(value)
        raise Reject('canonical nonnegative integer metadata required')
    size_decimals, price_decimals = integer(raw['supported_size_decimals']), integer(raw['supported_price_decimals'])
    market_id=integer(raw['market_id'])
    if not 0 <= size_decimals <= 18 or not 0 <= price_decimals <= 18:
        raise Reject('unsupported decimal precision')
    return LighterInstrument(raw['symbol'], market_id, raw.get('base_asset', raw['symbol']),
                      raw.get('quote_asset', 'USD'), raw.get('contract_type', 'linear_perpetual'),
                      raw.get('quantity_unit', 'base'), raw.get('multiplier', '1'), True,
                      Decimal(10) ** -size_decimals, Decimal(10) ** -price_decimals,
                      raw['min_base_amount'], raw['min_quote_amount'],
                      raw.get('order_quote_limit', '1E30'), raw)


class LighterPublicAdapter:
    def __init__(self, deployment, artifacts):
        from .public import PublicClient
        self.client = PublicClient(deployment, artifacts)

    def snapshot(self, symbol):
        from .public import resolve_market
        raw, _ = self.client.get('orderBookDetails')
        market = resolve_market(raw, symbol)
        raw_book, at = self.client.get('orderBookOrders', market_id=market.market_id, limit=100)
        return market, Book(raw_book, at), {
            'base_url': self.client.deployment.base_url,
            'chain_id': self.client.deployment.chain_id,
            'book_observed_at_unix_s': at,
            'book_age_seconds_at_preview': time.time() - at,
            'exchange_event_timestamp': None,
            'freshness_basis': 'local receipt / conservative HTTP Date and Age, NOT exchange event time'}


# Compatibility alias: one public implementation for both fixed deployments.
LighterCoreRH = LighterPublicAdapter


def default_registry(artifacts):
    from .adapters import Capabilities, Connection, Deployment, Registry
    from .public import DEPLOYMENTS
    registry = Registry()
    for name in DEPLOYMENTS:
        registry.register(Connection(name, Deployment(name, 'lighter'),
                                     'paper-' + name, 'paper-' + name),
                          LighterPublicAdapter(name, artifacts),
                          Capabilities(public_market_data=True))
    from .extended import ExtendedPublicAdapter
    registry.register(Connection('extended', Deployment('starknet-mainnet', 'extended'),
                                 'paper-extended', 'paper-extended'),
                      ExtendedPublicAdapter(artifacts), Capabilities(public_market_data=True))
    from .entropy import EntropyPublicAdapter
    registry.register(Connection('entropy', Deployment('hyperliquid-mainnet-io', 'entropy'),
                                 'paper-entropy', 'paper-entropy'),
                      EntropyPublicAdapter(artifacts), Capabilities(public_market_data=True))
    from .evedex import EvedexPublicAdapter
    registry.register(Connection('evedex', Deployment('production-161803', 'evedex'),
                                 'paper-evedex', 'paper-evedex'),
                      EvedexPublicAdapter(artifacts), Capabilities(public_market_data=True))
    from .hyperliquid import HyperliquidPublicAdapter
    registry.register(Connection('hyperliquid', Deployment('hyperliquid-mainnet-native', 'hyperliquid'),
                                 'paper-hyperliquid', 'paper-hyperliquid'),
                      HyperliquidPublicAdapter(artifacts), Capabilities(public_market_data=True))
    from .aster import AsterPublicAdapter
    registry.register(Connection('aster', Deployment('aster-mainnet-v3', 'aster'),
                                 'paper-aster', 'paper-aster'),
                      AsterPublicAdapter(artifacts), Capabilities(public_market_data=True))
    return registry
