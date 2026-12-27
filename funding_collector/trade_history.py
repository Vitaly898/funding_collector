"""Read confirmed round trips from the existing active and archived journals."""
from contextlib import closing
import json
import sqlite3

from .domain import Reject, exact_sum, number
from .strategy_archive import read_private, sync, write_private
from .stepwise import points_mode


LEGS = ('primary', 'hedge')
USD_CURRENCIES = {'USD', 'USDC', 'USDT'}


def hidden_trades(root):
    directory = root/'hidden-history'
    if directory.is_symlink():
        raise Reject('invalid history index')
    return {path.name for path in directory.iterdir() if path.is_file()} if directory.exists() else set()


def hide_trade(root, strategy_id):
    directory = root/'hidden-history'
    directory.mkdir(mode=0o700,exist_ok=True)
    if directory.is_symlink():
        raise Reject('invalid history index')
    sync(root)
    write_private(directory/strategy_id,{'hidden':True})


def archived_trade(directory, strategy_id):
    states = []
    for folder in ('worker', 'exit-worker'):
        path = directory/folder/'orders.sqlite3'
        if not path.is_file() or path.is_symlink() or path.parent.is_symlink():
            return None
        with closing(sqlite3.connect(path.as_uri()+'?mode=ro', uri=True, timeout=1)) as db:
            row = db.execute('SELECT data FROM tasks WHERE id=?', (strategy_id,)).fetchone()
        if row is None:
            return None
        state = json.loads(row[0])
        if state['intent']['id'] != strategy_id:
            return None
        states.append(state)
        if folder == 'worker' and state['status'] == 'ENTRY_FINISHED':
            break
        if state['status'] != 'COMPLETED_CONFIRMED':
            return None
    config = read_private(directory/'config.json')
    if config['intent']['id'] != strategy_id:
        raise Reject('history strategy identity mismatch')
    return config['legs'], dict(states[0], exit=states[1] if len(states)>1 else None)


def trade_summary(legs, state, *, detail=False):
    close = state.get('exit')
    if state['status'] == 'ENTRY_FINISHED' and not close and not any(state['fills'].values()):
        journal = state.get('journal') or []
        intent = state['intent']
        return dict(id=intent['id'], side=intent['side'], quantity='0', original_target=intent['quantity'],
                    points=points_mode(intent.get('stepwise')),
                    no_fills=True, opened_at=None, closed_at=journal[-1]['at'] if journal else None,
                    legs=[dict(deployment=leg['identity']['deployment'], symbol=leg['symbol']) for leg in legs])
    if state['status'] != 'COMPLETED_CONFIRMED' or not close or close['status'] != 'COMPLETED_CONFIRMED':
        return None
    intent = state['intent']
    if (len(legs) != 2 or intent['side'] not in ('buy','sell') or close['intent']['id'] != intent['id']
            or close['intent']['side'] != ('sell' if intent['side']=='buy' else 'buy')):
        raise Reject('history exit identity mismatch')
    trade_pnl = []
    fees = {}
    fee_complete = True
    fills = []
    times = {'entry': [], 'exit': []}
    quantities = set()
    for n, label in enumerate(LEGS):
        long = (intent['side']=='buy') == (n==0)
        leg = legs[n]
        for stage, source, direction in (('entry', state, -1 if long else 1),
                                          ('exit', close, 1 if long else -1)):
            trades = source['fills'][label]
            quantities.add(exact_sum(number(f['quantity'], True) for f in trades))
            for f in trades:
                qty, price = number(f['quantity'],True), number(f['price'],True)
                trade_pnl.append(direction * qty * price)
                at = f.get('executed_at')
                if at is not None:
                    times[stage].append(float(number(at,True)))
                fee, currency = f.get('fee'), f.get('fee_currency')
                if fee is None or currency not in USD_CURRENCIES:
                    fee_complete = False
                else:
                    fees.setdefault(currency, []).append(number(fee))
                if detail:
                    fills.append(dict(stage=stage, deployment=leg['identity']['deployment'], symbol=leg['symbol'],
                                      quantity=str(qty), price=str(price), executed_at=at, fee=fee, fee_currency=currency))
    if len(quantities) != 1 or next(iter(quantities)) <= 0:
        return None

    def time_or_journal(stage, source, select):
        count = sum(len(source['fills'][label]) for label in LEGS)
        if len(times[stage]) == count:
            return select(times[stage])
        journal = source.get('journal', [])
        return journal[-1]['at'] if journal else None

    totals = {currency: str(exact_sum(amounts)) for currency, amounts in fees.items()}
    result = dict(id=intent['id'], side=intent['side'], quantity=str(next(iter(quantities))),
                  points=points_mode(intent.get('stepwise')),
                  legs=[dict(deployment=leg['identity']['deployment'], symbol=leg['symbol']) for leg in legs],
                  opened_at=time_or_journal('entry', state, min), closed_at=time_or_journal('exit', close, max),
                  trade_pnl=str(exact_sum(trade_pnl)), fees=totals, fees_complete=fee_complete)
    if 'accepted_quantity' in state:
        if number(state['accepted_quantity'], True) != next(iter(quantities)):
            raise Reject('accepted position differs from round-trip fills')
        result['original_target'] = intent['quantity']
    if detail:
        result['fills'] = sorted(fills,key=lambda row:(row['stage']!='entry', float(row['executed_at'] or 0)))
    return result


def add_settlement(record, amount):
    record['funding_usdc'] = amount
    record['net_usd'] = None
    if amount is not None and record['fees_complete']:
        fees = exact_sum(number(fee) for fee in record['fees'].values())
        record['net_usd'] = str(exact_sum((number(record['trade_pnl']),number(amount),-fees)))
