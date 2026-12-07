"""Server-owned entry costs. Only explicit check/start reads authenticated fees."""
from dataclasses import asdict, replace
from decimal import ROUND_CEILING
import hashlib
import json
import os
from pathlib import Path
import stat
import time
from .domain import Reject, number
from .stepwise import MODE, DIRECTIONAL, OWN_VENUE_OFFSET, MAKER_OFFSET_BPS

VERSION='SERVER_ENTRY_COST_V1'
REQUEST_FIELDS={'mode','total_target','per_order_step','max_steps'}
RESERVE_BPS='10'
MIN_ENTRY_EDGE_BPS='5'
FEE_MAX_AGE=30
SIDECAR='entry-cost-policy.json'
SUPPORTED={'lighter-core-mainnet','lighter-rh-mainnet'}
FEE_FIELDS={'source','identity','symbol','asset_id','product','unit','maker_fee_bps','taker_fee_bps','tier','observed_at'}


def quantity_plan(request, markets=()):
    if not isinstance(request,dict) or set(request)!=REQUEST_FIELDS or request['mode']!=MODE:
        raise Reject('exact automatic cost request required')
    if type(request['max_steps']) is not int or not 1<=request['max_steps']<=100:
        raise Reject('bounded step count required')
    if any(not isinstance(request[k],str) for k in ('total_target','per_order_step')):
        raise Reject('decimal quantity strings required')
    total=number(request['total_target'],True);step=number(request['per_order_step'],True)
    if step>total or (total/step).to_integral_value(rounding=ROUND_CEILING)>request['max_steps']:
        raise Reject('invalid step/target/count')
    rows=[]
    while total:
        quantity=min(total,step)
        for market in markets:
            if quantity%market.size_step or quantity<market.min_size:raise Reject('invalid common step')
        rows.append(quantity);total-=quantity
    return rows


def validate_fee_snapshot(spec, row, *, fresh=True):
    if (spec.identity.deployment not in SUPPORTED or not isinstance(row,dict) or set(row)!=FEE_FIELDS
            or row['source']!='lighter.accountLimits' or row['identity']!=asdict(spec.identity)
            or row['symbol']!=spec.symbol or type(row['asset_id']) is not int or row['asset_id']!=spec.asset_id
            or row['product']!='linear_perpetual' or row['unit']!='bps'
            or not isinstance(row['tier'],str) or not 1<=len(row['tier'])<=80):
        raise Reject('fees_unavailable')
    for name in ('maker_fee_bps','taker_fee_bps'):
        if not isinstance(row[name],str) or not 0<=number(row[name])<=100:raise Reject('fees_unavailable')
    if type(row['observed_at']) not in (int,float) or not number(str(row['observed_at']))>0:
        raise Reject('fees_unavailable')
    if fresh and not 0<=time.time()-row['observed_at']<=FEE_MAX_AGE:raise Reject('fees_unavailable')
    return dict(row)


async def read_fees(session, spec):
    method=getattr(session,'account_fees',None)
    if method is None:raise Reject('fees_unavailable')
    return validate_fee_snapshot(spec,await method())


def require_fee_bound(spec, row):
    row=validate_fee_snapshot(spec,row)
    grant=spec.stepwise
    if not grant or not grant.get('server_auto'):raise Reject('verified fee grant required')
    role=grant['role'];name='maker_fee_bps' if role=='primary' else 'taker_fee_bps'
    if number(row[name])>number(grant['policy'][name]):raise Reject('account fee exceeds immutable approval')
    return row


def config_digest(raw):
    return hashlib.sha256(json.dumps(raw,sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()


def materialize(config, raw, sources, *, fresh=True, pricing_rule=OWN_VENUE_OFFSET):
    if len(sources)!=2:raise Reject('two fee sources required')
    sources=[validate_fee_snapshot(s,r,fresh=fresh) for s,r in zip(config.specs,sources)]
    request=raw['intent']['stepwise'];quantity_plan(request)
    policy=dict(request,maker_fee_bps=sources[0]['maker_fee_bps'],taker_fee_bps=sources[1]['taker_fee_bps'],
                reserve_bps=RESERVE_BPS,min_entry_edge_bps=MIN_ENTRY_EDGE_BPS)
    if pricing_rule is not None:
        policy.update(pricing_rule=pricing_rule,reserve_bps='0',min_entry_edge_bps='0')
    if pricing_rule == OWN_VENUE_OFFSET:
        policy['maker_offset_bps'] = MAKER_OFFSET_BPS
    from .stepwise import validate_policy
    validate_policy(policy)
    original=tuple(replace(s,stepwise=None) for s in config.specs)
    scope=[dict(identity=asdict(s.identity),symbol=s.symbol,asset_id=s.asset_id,
                max_quantity=str(s.authority().max_quantity),max_notional=str(s.authority().max_notional),
                max_slippage_bps=str(s.authority().max_slippage_bps)) for s in original]
    approval=dict(version=VERSION,config_digest=config_digest(raw),sources=sources,policy=policy)
    specs=tuple(replace(s,stepwise=dict(policy=policy,intent_id=config.intent['id'],side=config.intent['side'],
                role='primary' if n==0 else 'hedge',scope=scope,counter=asdict(original[1-n]),
                server_auto=approval)) for n,s in enumerate(original))
    return replace(config,specs=specs,intent=dict(config.intent,stepwise=policy),auto_cost=approval)


def load_approval(config, raw, root):
    path=Path(root)/SIDECAR
    try:fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW)
    except FileNotFoundError:return config
    with os.fdopen(fd) as f:
        st=os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_uid!=os.getuid() or st.st_mode&0o077 or st.st_size>32768:
            raise Reject('unsafe fee policy')
        saved=json.load(f)
    if (not isinstance(saved,dict) or set(saved)!={'version','config_digest','sources','policy'}
            or saved['version']!=VERSION or saved['config_digest']!=config_digest(raw)):
        raise Reject('fee policy configuration mismatch')
    from .stepwise import validate_policy
    validate_policy(saved['policy'])
    resolved=materialize(config,raw,saved['sources'],fresh=False,
                         pricing_rule=saved['policy'].get('pricing_rule'))
    if resolved.auto_cost!=saved:raise Reject('fee policy mismatch')
    return resolved


def persist_approval(root, approval):
    path=Path(root)/SIDECAR;pending=path.with_suffix('.pending')
    try:
        fd=os.open(pending,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
        with os.fdopen(fd,'w') as f:
            json.dump(approval,f,sort_keys=True,allow_nan=False);f.flush();os.fsync(f.fileno())
        if path.is_symlink():raise Reject('unsafe fee policy')
        os.replace(pending,path)
        fd=os.open(root,os.O_RDONLY|os.O_DIRECTORY)
        try:os.fsync(fd)
        finally:os.close(fd)
    finally:pending.unlink(missing_ok=True)


def projection(config):
    from .stepwise import independent
    if config and independent(config.intent.get('stepwise')):
        return dict(version='DN_PRIVATE_INDEPENDENT_V1',state='UNAVAILABLE',
                    reason='account_fees_not_requested',pricing_rule=OWN_VENUE_OFFSET,maker_offset_bps=MAKER_OFFSET_BPS)
    if not config or config.auto_cost is None:return None
    if not config.auto_cost:return dict(version=VERSION,state='UNRESOLVED',reason='fees_unavailable')
    return dict(version=VERSION,state='VERIFIED',policy=dict(config.auto_cost['policy']),
                sources=[dict(r) for r in config.auto_cost['sources']])
