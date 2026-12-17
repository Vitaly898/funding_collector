"""Read, apply once, and verify an exact market-scoped leverage setting."""
import asyncio

from .domain import Reject, number


def observation(current, maximum, mode, target, *, effective=None):
    if mode not in ('cross','isolated','venue'):
        raise Reject('unknown margin mode')
    return dict(current=str(number(current,True)),maximum=str(number(maximum,True)),mode=mode,
                target=target,effective=str(number(target if effective is None else effective,True)))


async def apply_leverage(bridge, target):
    before=await bridge.leverage_state(target)
    if target > number(before['maximum']):
        raise Reject('leverage_limit')
    if number(before['current']) == number(before['effective']):
        return before
    await bridge.set_leverage(target,before['mode'])
    for delay in (0,.4,1,2):
        if delay:
            await asyncio.sleep(delay)
        after=await bridge.leverage_state(target)
        if after['mode']!=before['mode']:
            raise Reject('margin mode changed')
        if number(after['current'])==number(before['effective']):
            return after
    raise Reject('leverage_unavailable')
