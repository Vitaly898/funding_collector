"""Attribute settled account funding to the confirmed fills of one strategy."""
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
import json
from math import ceil, floor
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .domain import Reject, exact_sum, number
from .live import DEPLOYMENTS


def _read(url, payload=None):
    request = Request(url, data=json.dumps(payload).encode() if payload is not None else None,
                      headers={'Content-Type': 'application/json'})
    with urlopen(request, timeout=5) as response:
        body = response.read(2_000_001)
        if len(body) > 2_000_000:
            raise Reject('funding history too large')
        return json.loads(body)


def hypercore_funding_rows(identity, start, end):
    url = DEPLOYMENTS[identity.deployment][0] + '/info'
    rows = _read(url, dict(type='userFunding', user=identity.account,
                          startTime=floor(start*1000), endTime=ceil(end*1000)))
    if not isinstance(rows,list) or len(rows) >= 500:
        raise Reject('incomplete funding history')
    return rows


def _hypercore(spec, start, end):
    return [(number(row['time'],True)/1000, (row['time'],row['hash']), number(row['delta']['szi']),
             number(row['delta']['usdc']), Decimal('.001'))
            for row in hypercore_funding_rows(spec.identity,start,end)
            if row['delta']['coin']==spec.symbol and row['delta']['type']=='funding']


def lighter_funding_rows(identity, start, end, *, market_id=None):
    url = DEPLOYMENTS[identity.deployment][0] + '/api/v1/positionFunding?'
    params = dict(account_index=identity.account, limit=100,
                  start_timestamp=floor(start), end_timestamp=ceil(end))
    if market_id is not None:
        params['market_ids']=market_id
    result = []
    cursors = set()
    for _ in range(10):
        body = _read(url+urlencode(params))
        if body.get('code')!=200:
            raise Reject('funding history unavailable')
        result.extend(body['position_fundings'])
        cursor = body.get('next_cursor')
        if not cursor:
            return result
        if cursor in cursors:
            break
        cursors.add(cursor)
        params['cursor']=cursor
    raise Reject('incomplete funding history')


def _lighter(spec, start, end):
    result = []
    for row in lighter_funding_rows(spec.identity,start,end,market_id=spec.asset_id):
        side = row['position_side']
        if row['market_id']!=spec.asset_id or side not in ('long','short'):
            raise Reject('funding record outside leg scope')
        position = abs(number(row['position_size']))
        result.append((number(row['timestamp'],True), row['funding_id'], position if side=='long' else -position,
                       number(row['change']), Decimal(1)))
    return result


ACCOUNT_FUNDING_READERS = {
    'entropy-mainnet-io': _hypercore,
    'hyperliquid-mainnet-native': _hypercore,
    'lighter-core-mainnet': _lighter,
    'lighter-rh-mainnet': _lighter,
}


def _for_leg(spec, opening, closing, direction, as_of):
    if not opening or (as_of is None and not closing):
        raise Reject('no confirmed funding window')
    events = sorted((number(fill['executed_at'],True), change*number(fill['quantity'],True))
                    for fills,change in ((opening,direction),(closing,-direction)) for fill in fills)
    if as_of is None and exact_sum(delta for _,delta in events)!=0:
        raise Reject('funding window does not end flat')
    start,end=events[0][0],events[-1][0] if as_of is None else number(as_of,True)
    if end<events[-1][0]:
        raise Reject('funding window precedes a confirmed fill')
    reader=ACCOUNT_FUNDING_READERS[spec.identity.deployment]
    amounts = []
    seen = set()
    for at,ident,account_position,amount,resolution in reader(spec,start,end):
        if at>end or at+resolution<=start:
            continue
        if ident in seen or any(at<=executed_at<at+resolution for executed_at,_ in events):
            raise Reject('ambiguous funding record or fill timestamp')
        seen.add(ident)
        position=exact_sum(delta for executed_at,delta in events if executed_at<at)
        if position!=account_position:
            raise Reject('funding position differs from strategy fills')
        amounts.append(amount)
    return exact_sum(amounts)


def settled_funding(config, state, *, as_of=None):
    direction = 1 if state['intent']['side']=='buy' else -1
    opening,closing=state['fills'],(state.get('exit') or {}).get('fills',{})
    if any(spec.identity.deployment not in ACCOUNT_FUNDING_READERS for spec in config.specs):
        raise Reject('pair account funding history unavailable')
    with ThreadPoolExecutor(max_workers=2) as pool:
        calls=[pool.submit(_for_leg,spec,opening[label],closing.get(label,[]),side,as_of)
               for spec,label,side in zip(config.specs,('primary','hedge'),(direction,-direction))]
        return exact_sum(call.result() for call in calls)


def confirmed_funding_amount(config, state, *, as_of=None):
    try:
        return str(settled_funding(config,state,as_of=as_of))
    except (OSError,ValueError,TypeError,KeyError):
        return None
