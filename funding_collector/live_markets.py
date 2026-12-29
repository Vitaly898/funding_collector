"""Independent public instrument directories; no inferred economic equivalence.

Catalogs read metadata only. Quotes fetch current depth/mark for selected rows;
check/start revalidate fresh scopes before constructing either private signer.
"""
from pathlib import Path
import math
import re
import time
from .domain import Reject
from .evedex import LIVE as EVEDEX
from .usdt_perps import BINANCE, BYBIT, ORIGINS, Perpetual, PublicPerps

HL='hyperliquid-mainnet-native'
ENT='entropy-mainnet-io'
ASTER='aster-mainnet'
EXT='extended-mainnet-starknet'
LIGHTER={'lighter-core-mainnet':'core','lighter-rh-mainnet':'rh'}
SUPPORTED=(HL,ENT,ASTER,EXT,EVEDEX,*LIGHTER,*ORIGINS)
MAX_AGE=60
PREVIEW_BOOK_AGE=3


def public_symbol(deployment, private_symbol):
    """Public wire name corresponding to the adapter's validated private scope."""
    return private_symbol + {ASTER:'USDT', BINANCE:'USDT', BYBIT:'USDT', EXT:'-USD', EVEDEX:'USD'}.get(deployment, '')


def _preview_amount(value):
    from .domain import number
    if value is None:
        return None
    if (not isinstance(value,str) or len(value)>48
            or not re.fullmatch(r'(?:[0-9]+(?:\.[0-9]{1,18})?|\.[0-9]{1,18})',value)):
        raise Reject('invalid preview amount')
    return number(value,True)


def _dollar_sizing(total_usd, order_usd, markets, legs):
    from decimal import Decimal, localcontext
    from fractions import Fraction
    from math import gcd, lcm
    from .domain import quantity_parts
    from .stepwise import QuantityPlan

    quantity_parts(tuple(market.size_step for market in markets))
    first,second=(Fraction(market.size_step) for market in markets)
    lot=Fraction(lcm(first.numerator,second.numerator),gcd(first.denominator,second.denominator))
    references=[Decimal(leg['reference']) for leg in legs]
    reference=max(references)
    lot_usd=lot*Fraction(reference)
    result=dict(requested_usd=format(total_usd,'f'),
                requested_order_usd=None if order_usd is None else format(order_usd,'f'))
    total_lots=Fraction(total_usd)//lot_usd

    def base_units(lots):
        quantity=lots*lot
        with localcontext() as context:
            context.prec=100
            return Decimal(quantity.numerator)/Decimal(quantity.denominator)

    def valid_size(qty):
        return all(qty>=market.min_size and Fraction(qty)*Fraction(price)>=Fraction(market.min_quote)
                   for market,price in zip(markets,references))

    total=base_units(total_lots)
    if not valid_size(total):
        return dict(result,status='below_minimum'),None
    if order_usd is None:
        return dict(result,status='missing_order_usd',quantity=format(total,'f')),total
    if order_usd>total_usd:
        return dict(result,status='order_above_total',quantity=format(total,'f')),total
    full,remainder=divmod(Fraction(total_usd),Fraction(order_usd))
    order_lots=Fraction(order_usd)//lot_usd
    order=base_units(order_lots)
    if not valid_size(order):
        return dict(result,status='order_below_minimum',quantity=format(total,'f')),total
    # Round each dollar tranche down. Two $20 orders cannot create a third
    # dust order when the total budget is exactly $40.
    remainder_lots=remainder//lot_usd
    final_total=base_units(full*order_lots+remainder_lots)
    if remainder and not valid_size(base_units(remainder_lots)):
        return dict(result,status='remainder_below_minimum',quantity=format(total,'f')),total
    plan=QuantityPlan(final_total,order,markets)
    result.update(status='ready',quantity=format(plan.total,'f'),order_quantity=format(plan.step,'f'),
                  actual_usd=str(plan.total*reference),actual_order_usd=str(plan.step*reference))
    return result,plan.total


def public_adapter(root, deployment):
    if deployment in ORIGINS:
        return PublicPerps(deployment, root)
    if deployment==EVEDEX:
        from .evedex import EvedexLivePublic
        return EvedexLivePublic(root)
    if deployment==HL:
        from .hyperliquid import HyperliquidPublicAdapter
        return HyperliquidPublicAdapter(root)
    if deployment==ENT:
        from .entropy import EntropyPublicAdapter
        return EntropyPublicAdapter(root)
    if deployment==ASTER:
        from .aster import AsterPublicAdapter
        return AsterPublicAdapter(root)
    if deployment==EXT:
        from .extended import ExtendedPublicAdapter
        return ExtendedPublicAdapter(root)
    if deployment in LIGHTER:
        from .lighter import LighterPublicAdapter
        return LighterPublicAdapter(LIGHTER[deployment],root)
    raise Reject('unsupported directory deployment')


def fresh(at):
    if type(at) not in (int,float) or not math.isfinite(at) or not 0<=time.time()-at<=MAX_AGE:
        raise Reject('stale public metadata')
    return at


class MarketDirectory:
    def __init__(self, root, *, factory=None):
        self.root=Path(root)
        self.factory=factory or public_adapter

    @staticmethod
    def deployments(primary, hedge):
        if primary not in SUPPORTED or hedge not in SUPPORTED or primary==hedge:
            raise Reject('two distinct supported deployments required')

    def _adapter(self, deployment):
        return self.factory(self.root/deployment,deployment)

    @staticmethod
    def _validate(primary, hedge, markets):
        MarketDirectory.deployments(primary,hedge)
        for market in markets:
            if (market.quote_asset!='USD' or market.contract_type!='linear_perpetual'
                    or market.quantity_unit!='base' or market.multiplier!=1 or not market.units_verified):
                raise Reject('unsupported technical contract units')

    @staticmethod
    def _leg(market):
        identity=market.market_id
        # Browser JSON numbers cannot represent wide synthetic IDs / local hashes.
        if type(identity) is not int or identity<0:raise Reject('invalid metadata asset ID')
        return dict(symbol=market.symbol,asset_id=str(identity) if identity>2**53-1 else identity,
                    size_step=str(market.size_step),price_step=str(market.price_step),
                    min_size=str(market.min_size),min_notional=str(market.min_quote))

    @staticmethod
    def _market(deployment,row):
        if deployment in ORIGINS:
            return Perpetual(deployment, row)
        if deployment==EVEDEX:
            from .evedex import live_market
            return live_market(row)
        if deployment==HL:
            from .hyperliquid import HyperliquidInstrument
            return HyperliquidInstrument(row)
        if deployment==ENT:
            from .entropy import EntropyInstrument
            return EntropyInstrument(row)
        if deployment==ASTER:
            from .aster import AsterInstrument
            return AsterInstrument(row)  # no synthetic mark; metadata validation only
        if deployment==EXT:
            from .extended import private_market
            return private_market(row)
        from .public import resolve_market
        return resolve_market(dict(code=200,order_book_details=[row]),row.get('symbol',''))

    @staticmethod
    def _listings(deployment,data):
        if deployment in LIGHTER and data.get('code')!=200:raise Reject('metadata API error')
        source=(data['markets'] if deployment in (HL,ENT,EVEDEX,*ORIGINS) else data['symbols'] if deployment==ASTER
                else data['data'] if deployment==EXT else data['order_book_details'])
        rows=[]
        for row in source:
            symbol=row.get('coin','') if deployment in (HL,ENT) else row.get('name','') if deployment in (EXT,EVEDEX) else row.get('symbol','')
            result=dict(symbol=symbol,label=symbol,base=symbol.removeprefix('io:'),
                        units='непроверенные единицы',supported=False,
                        reason='Снят биржей с торгов' if row.get('is_delisted') else 'Не поддерживается приложением: инструмент не проверен')
            try:
                market=MarketDirectory._market(deployment,row)
                if not market.units_verified or market.multiplier!=1:raise Reject('unsupported units')
                result.update(MarketDirectory._leg(market),symbol=symbol,base=market.base_asset,
                              units='контрактные base-единицы · multiplier 1',supported=True,reason='')
                if deployment==ASTER:result['identity_kind']='local symbol digest; NOT exchange asset index'
            except (Reject,KeyError,TypeError,ValueError):pass
            rows.append(result)
        # Duplicates are never resolved by first-match selection.
        for row in rows:
            if sum(other['symbol']==row['symbol'] for other in rows)!=1:
                row.update(supported=False,reason='Неоднозначный идентификатор в metadata биржи')
        return rows

    def venue(self, deployment):
        if deployment not in SUPPORTED:raise Reject('unsupported directory deployment')
        try:
            adapter=self._adapter(deployment)
            if deployment in (HL,ENT,EVEDEX,*ORIGINS):
                data=adapter.catalog();at=data['observed_at_unix_s']
            else:
                route='fapi/v3/exchangeInfo' if deployment==ASTER else 'info/markets' if deployment==EXT else 'orderBookDetails'
                data,at=adapter.client.get(route)
            return dict(deployment=deployment,markets=self._listings(deployment,data),
                        observed_at=fresh(at),max_age_seconds=MAX_AGE)
        except Exception:
            raise Reject('public metadata unavailable or unverified; no fallback') from None

    def price(self, deployment, symbol):
        """Independent read-only best book prices, never an execution quote."""
        import re
        from .domain import number
        if deployment not in SUPPORTED or not isinstance(symbol,str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}',symbol):
            raise Reject('invalid price scope')
        try:
            catalog=self.venue(deployment)
            rows=[r for r in catalog['markets'] if r['symbol']==symbol and r['supported']]
            if len(rows)!=1:raise Reject('unknown or unsupported instrument')
            selected=rows[0]
            market,book,_=self._adapter(deployment).snapshot(symbol)
            if market.symbol!=symbol:raise Reject('snapshot symbol changed')
            # Extended public rows use an ordinal; execution/catalog scope is the
            # exact wide synthetic ID, as in the explicit quote path below.
            if deployment==EXT:market=self._market(deployment,market.raw)
            # Re-run the venue-owned parser (including active status / units).
            verified=self._market(deployment,market.raw)
            if str(market.market_id)!=str(selected['asset_id']) or str(verified.market_id)!=str(selected['asset_id']):
                raise Reject('snapshot asset ID changed')
            for key in ('size_step','price_step','min_size','min_notional'):
                if self._leg(verified)[key]!=selected[key]:raise Reject('snapshot technical scope changed')
            if not market.units_verified or market.quantity_unit!='base' or market.multiplier!=1:
                raise Reject('snapshot units unverified')
            bid=number(book.sides['bids'][0][0],True);ask=number(book.sides['asks'][0][0],True)
            if bid>=ask:raise Reject('crossed book')
            fresh(catalog['observed_at'])
            return dict(deployment=deployment,symbol=symbol,asset_id=selected['asset_id'],
                        bid=str(bid),ask=str(ask),observed_at=fresh(book.observed_at),max_age_seconds=MAX_AGE)
        except Exception:
            raise Reject('fresh public price unavailable; no fallback') from None

    def catalog(self, primary, hedge):
        self.deployments(primary,hedge)
        catalogs=[self.venue(dep) for dep in (primary,hedge)]
        listings=[c['markets'] for c in catalogs]
        pairs=[]
        for row in listings[0]:
            matches=[r for r in listings[1] if r['base']==row['base'] and r['supported']]
            if row['supported'] and len(matches)==1:
                legs=[{k:r[k] for k in ('symbol','asset_id','size_step','price_step','min_size','min_notional')} for r in (row,matches[0])]
                pairs.append(dict(base=row['base'],label=row['base']+' / USD · perpetual',legs=legs))
        pairs=[p for p in pairs if sum(x['base']==p['base'] for x in pairs)==1]
        return dict(primary=primary,hedge=hedge,pairs=sorted(pairs,key=lambda p:p['base']),markets=listings,
                    observed_at=min(c['observed_at'] for c in catalogs),max_age_seconds=MAX_AGE,
                    warning='Контрактные единицы разных бирж не гарантируют равную spot/share экспозицию; экономическое соответствие выбирает пользователь. Aster, Binance и Bybit: расчёты в USDT, USD только расчётный ориентир.')

    @staticmethod
    def _round_trip(books, side, quantity):
        now=time.time()
        observed=min(book.observed_at for book in books)
        if not all(0<=now-book.observed_at<=PREVIEW_BOOK_AGE for book in books):
            return dict(status='stale_book')
        long,short=books if side=='buy' else books[::-1]
        def prices(book, entry_side, close_side):
            mid=(book.sides['bids'][0][0]+book.sides['asks'][0][0])/2
            return dict(mid=str(mid),
                        entry=str(book.walk(entry_side,quantity,now,PREVIEW_BOOK_AGE)['vwap']),
                        close=str(book.walk(close_side,quantity,now,PREVIEW_BOOK_AGE)['vwap']))
        try:
            return dict(status='ready',quantity=str(quantity),observed_at=observed,
                        long=prices(long,'buy','sell'),short=prices(short,'sell','buy'))
        except Reject:
            return dict(status='insufficient_depth')

    def quote(self, primary, hedge, base=None, *, primary_symbol=None, hedge_symbol=None, side='buy',
              offset_pct='0', protection_bps='50', preview_quantity=None,
              preview_notional=None, order_notional=None):
        from decimal import Decimal, ROUND_FLOOR, ROUND_CEILING
        from .domain import number
        offset=number(offset_pct);protection=number(protection_bps)
        if side not in ('buy','sell') or not 0<=offset<100 or not 0<protection<=1000:
            raise Reject('invalid offset or protection')
        if (preview_quantity is not None and preview_notional is not None
                or order_notional is not None and preview_notional is None):
            raise Reject('conflicting preview amounts')
        preview_quantity=_preview_amount(preview_quantity)
        preview_notional=_preview_amount(preview_notional)
        order_notional=_preview_amount(order_notional)
        catalog=self.catalog(primary,hedge)
        if primary_symbol is None and hedge_symbol is None:
            if not isinstance(base,str) or not 1<=len(base)<=40:raise Reject('invalid base')
            matches=[p for p in catalog['pairs'] if p['base']==base]
            if len(matches)!=1:raise Reject('unknown or unsupported pair')
            selected=matches[0]['legs']
        else:
            selected=[]
            for symbol,rows in zip((primary_symbol,hedge_symbol),catalog['markets']):
                matches=[r for r in rows if r['symbol']==symbol and r['supported']]
                if len(matches)!=1:raise Reject('unknown or unsupported instrument')
                selected.append(matches[0])
            base=selected[0]['base']
        try:
            legs=[];markets=[];books=[];times=[catalog['observed_at']]
            scopes=list(zip((primary,hedge),selected))
            def snapshot(scope):
                dep,leg=scope
                return self._adapter(dep).snapshot(leg['symbol'])
            if preview_quantity is not None or preview_notional is not None:
                from concurrent.futures import ThreadPoolExecutor
                with ThreadPoolExecutor(max_workers=2) as pool:
                    samples=list(pool.map(snapshot,scopes))
            else:
                samples=map(snapshot,scopes)
            for (dep,leg),(market,book,_) in zip(scopes,samples):
                # Verify wire identity BEFORE converting to private base-symbol scope.
                if market.symbol!=leg['symbol']:raise Reject('metadata symbol changed')
                if dep in (ASTER,EVEDEX,*ORIGINS):market.symbol=market.base_asset
                if dep==EXT:
                    from .extended import private_market
                    market=private_market(market.raw)
                if str(market.market_id)!=str(leg['asset_id']):raise Reject('metadata ID changed')
                leg=self._leg(market)
                markets.append(market);books.append(book);times.append(fresh(book.observed_at))
                bid=book.sides['bids'][0][0];ask=book.sides['asks'][0][0]
                reference=(bid+ask)/2
                n=len(legs);buy=(side=='buy') if n==0 else (side!='buy')
                fraction=offset/100 if n==0 else protection/10000
                up=(not buy) if n==0 else buy
                price=reference*(1+fraction if up else 1-fraction)
                step=market.price_step
                if dep in (HL,ENT) and price<100000:
                    step=max(step,Decimal(10)**(price.adjusted()-4))
                price=(price/step).to_integral_value(rounding=ROUND_CEILING if up else ROUND_FLOOR)*step
                if price<=0:raise Reject('nonpositive rounded price')
                legs.append(dict(leg,public_symbol=selected[n]['symbol'],bid=str(bid),ask=str(ask),
                                 reference=str(reference),price=str(price)))
            self._validate(primary,hedge,markets)
            result=dict(base=base,legs=legs,observed_at=min(times),max_age_seconds=MAX_AGE)
            if preview_notional is not None:
                result['sizing'],preview_quantity=_dollar_sizing(preview_notional,order_notional,markets,legs)
            if preview_quantity is not None:
                result['round_trip']=self._round_trip(books,side,preview_quantity)
            return result
        except Exception:
            raise Reject('fresh public quote unavailable; no fallback') from None
