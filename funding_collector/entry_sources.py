"""Read-only public observations, never execution inputs or account fee policy.

Funding r4 is the upstream trimmed historical mean (furthest 5% from median
excluded), not a forecast. Direction follows r4, falling back to d4 only when
r4 is absent. now/d4 are signed in that chosen direction; usual/APR are its
nonnegative r4. Missing usual stays null even when d4 determines direction.
"""
from copy import deepcopy
from decimal import Decimal
from datetime import datetime, timezone
import math
import time
import threading
from urllib.parse import urlencode
from urllib.request import build_opener, HTTPRedirectHandler, ProxyHandler, Request
import json

FUNDING_URL = 'https://fund.thevsedefi.xyz/screener'
SCREENER_API = 'https://fund.thevsedefi.xyz/api/screener'
PULSE_URL = 'https://rwa.perpetualpulse.xyz/xau-perp/100k'
PULSE_API = 'https://rwa.perpetualpulse.xyz/api/'
MAX_BODY_BYTES = 8 * 1024 * 1024
SOURCE_URLS = frozenset([SCREENER_API, PULSE_API+'meta'] + [PULSE_API+'exchange/'+c for c in ('LGT','HL','EXT')])


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError('source_unavailable')


def public_json(url):
    """Fixed public endpoints only. No cookies, credentials, proxy or redirects."""
    if url not in SOURCE_URLS:
        raise ValueError('source_unavailable')
    try:
        opener = build_opener(ProxyHandler({}), NoRedirect())
        request = Request(url, headers={'Accept':'application/json','User-Agent':'FundingCollector/1 read-only'})
        with opener.open(request, timeout=4) as response:
            if response.geturl() != url or response.getcode() != 200: raise ValueError()
            body = response.read(MAX_BODY_BYTES+1)
            if len(body) > MAX_BODY_BYTES: raise ValueError()
        return json.loads(body, parse_constant=lambda _: None)
    except Exception:
        raise ValueError('source_unavailable') from None


DEPLOYMENTS = {
    'lighter': 'lighter-core-mainnet', 'lighter_rh': 'lighter-rh-mainnet',
    'hyperliquid': 'hyperliquid-mainnet-native', 'hl_io': 'entropy-mainnet-io',
    'aster': 'aster-mainnet', 'extended': 'extended-mainnet-starknet',
}


def finite(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return value if math.isfinite(value) else None
    except (ValueError, OverflowError):
        return None


def text(value):
    return isinstance(value, str) and 0 < len(value) <= 160


def timestamp(value, *, millis=False):
    try:
        if millis:
            value = finite(value)
            if value is None: return None
            return datetime.fromtimestamp(value / 1000, timezone.utc).timestamp()
        if not isinstance(value, str): return None
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return parsed.timestamp() if parsed.tzinfo else None
    except (ValueError, OverflowError, OSError):
        return None


def iso(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat().replace('+00:00', 'Z') if value is not None else None


def fresh(value, now, max_age):
    return value is not None and 0 <= now - value <= max_age


def funding_row(raw):
    if (not isinstance(raw, dict) or not all(text(raw.get(k)) for k in ('s','a','b'))
            or type(raw.get('sh')) is not int or raw['sh'] not in (0, 1)):
        raise ValueError('invalid_source_data')
    a, b = raw['a'], raw['b']
    usual, period = finite(raw.get('r4')), finite(raw.get('d4'))
    chosen = usual if usual is not None else period
    direction = -1 if chosen is not None and chosen < 0 else 1
    short_b = bool(raw['sh']) ^ (direction < 0)
    short, long = ((b, a) if short_b else (a, b)) if chosen is not None else (None, None)
    def directed(key):
        n = finite(raw.get(key))
        return n * direction if n is not None and chosen is not None else None
    def fraction(key):
        n = finite(raw.get(key))
        return n if n is not None and 0 <= n <= 1 else None
    apr = finite(float(abs(Decimal(str(usual))) * Decimal('87.6'))) if usual is not None else None
    return dict(asset=raw['s'], venue_a=a, venue_b=b,
                deployment_a=DEPLOYMENTS.get(a), deployment_b=DEPLOYMENTS.get(b),
                short_venue=short, long_venue=long,
                short_deployment=DEPLOYMENTS.get(short), long_deployment=DEPLOYMENTS.get(long),
                now_bps_hr=directed('n'), usual_4d_bps_hr=abs(usual) if usual is not None else None,
                period_4d_bps_hr=directed('d4'), apr_4d_pct=apr,
                coverage_7d=fraction('c7'), held_4d=fraction('k4'),
                execution_supported={a, b} == {'lighter', 'lighter_rh'},
                source_url='https://fund.thevsedefi.xyz/pair?' + urlencode(dict(token=raw['s'], a=a, b=b, w='4d')))


class EntrySourceDirectory:
    def __init__(self, *, clock=time.time, transport=None):
        self._clock = clock
        self._transport = transport or public_json
        self._lock = threading.Lock()
        self._cache = {}

    def _funding(self):
        funding = dict(state='unavailable', url=FUNDING_URL, as_of=None, unit='bps/hr',
                       truncated=False, limited=True, total_rows=0, rows=[], error=None)
        try:
            raw = self._transport(SCREENER_API)
        except Exception:
            funding['error'] = 'source_unavailable'
            return funding
        try:
            if not isinstance(raw, dict) or raw.get('unit') != 'bps/hr' or not isinstance(raw.get('rows'), list):
                raise ValueError()
            rows = [funding_row(r) for r in raw['rows']]
        except (ValueError, TypeError, KeyError, OverflowError):
            funding['error'] = 'invalid_source_data'
            return funding
        def rank(r):
            value = r['usual_4d_bps_hr']
            return abs(value if value is not None else r['period_4d_bps_hr'] or 0)
        core = sorted((r for r in rows if r['execution_supported']), key=rank, reverse=True)
        other = sorted((r for r in rows if not r['execution_supported']), key=rank, reverse=True)
        selected = core[:30] + other[:30]
        at = timestamp(raw.get('generated_at'))
        funding.update(state='ok' if fresh(at, self._clock(), 1800) else 'stale', as_of=iso(at),
                       truncated=raw.get('truncated') is True, limited=len(selected) < len(rows),
                       total_rows=len(rows), rows=selected)
        return funding

    def _pulse(self):
        cost = dict(state='unavailable', url=PULSE_URL, as_of=None, methodology=None,
                    basis='hourly snapshots and 7d median', notionals_usd=[10000,100000,1000000],
                    venue_codes=['LGT','HL','EXT'], limited=False, markets=[], error=None)
        failed = False
        try:
            meta = self._transport(PULSE_API+'meta')
            if not isinstance(meta, dict): raise ValueError()
            cost['methodology'] = meta.get('methodology') if text(meta.get('methodology')) else None
        except Exception:
            failed = True
        dates = []
        for code in cost['venue_codes']:
            try:
                raw = self._transport(PULSE_API+'exchange/'+code)
                if not isinstance(raw, dict) or raw.get('venue') != code or not isinstance(raw.get('groups'), list):
                    raise ValueError()
                rows = []
                for group in raw['groups']:
                    if not isinstance(group, dict) or not isinstance(group.get('markets'), list): raise ValueError()
                    rows.extend(group['markets'])
                if len(rows) > 500:
                    failed = True
                    rows = rows[:500]
                for r in rows:
                    if not isinstance(r, dict) or not text(r.get('canonical')): raise ValueError()
                for r in rows:
                    at = timestamp(r.get('as_of'), millis=True)
                    dates.append(at)
                    # HL includes builder listings; only explicit native identity can map.
                    deployment = {'LGT':DEPLOYMENTS['lighter'],'EXT':DEPLOYMENTS['extended']}.get(code)
                    if code == 'HL' and r.get('builder_id') == 'native': deployment = DEPLOYMENTS['hyperliquid']
                    opened = r.get('mkt_open')
                    cost['markets'].append(dict(asset=r['canonical'], venue=code, deployment=deployment,
                        market_open=bool(opened) if type(opened) is int and opened in (0,1) else None,
                        as_of=iso(at), taker_fee_bps=finite(r.get('taker_fee_bps')),
                        current_bps={str(n):finite(r.get('allin_'+label+'_bps')) for n,label in
                                     ((10000,'10k'),(100000,'100k'),(1000000,'1m'))},
                        reference_bps={str(n):finite(r.get('ref_allin_'+label+'_bps')) for n,label in
                                       ((10000,'10k'),(100000,'100k'),(1000000,'1m'))}))
                    listing = {k:r[k] for k in ('listing_id','venue_symbol','builder_id','builder_name','provenance')
                               if text(r.get(k))}
                    if listing:
                        cost['markets'][-1]['listing'] = listing
            except Exception:
                failed = True
        cost['limited'] = failed
        cost['error'] = ('partial_source_data' if cost['markets'] else 'source_unavailable') if failed else None
        if cost['markets']:
            cost['state'] = 'ok' if all(fresh(at,self._clock(),10800) for at in dates) else 'stale'
            cost['as_of'] = iso(min(dates)) if all(at is not None for at in dates) else None
        return cost

    def snapshot(self):
        # One in-flight refresh per directory; cached results never escape by reference.
        with self._lock:
            sources = {}
            for name, ttl, loader in (('funding',60,self._funding), ('execution_cost',300,self._pulse)):
                now = self._clock()
                cached = self._cache.get(name)
                if cached is None or not 0 <= now-cached[0] < ttl:
                    cached = (now, loader())
                    self._cache[name] = cached
                sources[name] = deepcopy(cached[1])
            now = self._clock()
            funding, cost = sources['funding'], sources['execution_cost']
            if funding['state'] != 'unavailable':
                funding['state'] = 'ok' if fresh(timestamp(funding['as_of']),now,1800) else 'stale'
            if cost['state'] != 'unavailable':
                cost['state'] = 'ok' if all(fresh(timestamp(r['as_of']),now,10800) for r in cost['markets']) else 'stale'
            return dict(version=1, read_only=True, sources=sources)
