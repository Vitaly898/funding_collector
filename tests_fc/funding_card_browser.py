"""Verify holding decisions and the final dollar result without exchange traffic."""
import os
import re
import time
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright


def main():
    assets = Path(__file__).resolve().parents[1] / 'funding_collector/live_ui'
    venues = ['lighter-core-mainnet', 'lighter-rh-mainnet']
    legs = [dict(deployment=v, symbol=s, asset_id=i) for i, (v, s) in enumerate(zip(venues, ['AAA', 'BBB']))]
    policy = dict(mode='DN_PRIVATE_INDEPENDENT_V1', total_target='1', per_order_step='1',
                  entry_target_bps='20', exit_target_bps='-12.5', maker_timeout_seconds=60)
    intent = dict(id='holding', side='buy', quantity='1', stepwise=policy)
    def analytics(long_price, short_price):
        return {key: dict(average_price=price, quantity='1', fees_by_currency={'USD': '.2'})
                for key, price in zip(('primary', 'hedge'), (long_price, short_price))}
    monitor = dict(warnings=[dict(code='loss_8h', level='suggest_exit')], coverage_seconds=3600,
                   start_usd_hr='1', current_usd_hr='-2', held_usd_hr='-2', average_1h_usd_hr='-1',
                   loss_8h_usd='16', loss_threshold_usd='9.6', budget_usd='28.8', f4_start_usd='96',
                   paid_fees_known_usd='.4', fees_complete=True, actions=['start_exit', 'continue_holding', 'details'])
    state = dict(intent=intent, status='COMPLETED_CONFIRMED', primary_filled='1', hedge_filled='1',
                 residual_base='0', analytics=analytics('100', '104'), funding_monitor=monitor,
                 journal=[dict(at=time.time()-120, sequence=1, event='completed_confirmed_positions_remain_open')])
    strategy = dict(id=intent['id'], legs=legs, intent=intent, status=state['status'], analytics=state['analytics'])
    settled = None
    errors = []
    closes = []

    def offline(route):
        url = urlsplit(route.request.url)
        if (url.hostname == 'card.test' and url.path == '/api/live/launch-exit'
                and route.request.method == 'POST'):
            closes.append(route.request.post_data_json)
            return route.fulfill(json=dict(mode='LIVE', strategies=[strategy], state=state, running=False,
                                           vaults=[dict(automatic_ready=True)] * 2))
        if route.request.method != 'GET' or url.hostname != 'card.test':
            errors.append(route.request.url)
            return route.abort()
        if url.path in ('/', '/style.css', '/app.js', '/ws-prices.js', '/caret.svg'):
            return route.fulfill(path=assets / (url.path.strip('/') or 'index.html'))
        if url.path == '/api/auth/status':
            return route.fulfill(json={'authenticated': True, 'csrf_token': 'fixture'})
        if url.path == '/api/live/status':
            return route.fulfill(json=dict(mode='LIVE', strategies=[strategy], state=state, running=state['status'] in ('WAITING','RUNNING'),
                                           vaults=[dict(automatic_ready=True)] * 2))
        if url.path == '/api/live/position-funding':
            return route.fulfill(json=dict(id='holding', funding_usdc=settled))
        if url.path == '/api/live/points-cost':
            return route.fulfill(json=dict(series=dict(closed=0)))
        if url.path == '/api/live/price':
            return route.fulfill(status=409, json={})
        errors.append(url.path)
        route.abort()

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get('CHROMIUM_PATH'))
        page = browser.new_page(service_workers='block')
        page.route('**/*', offline)
        page.route_web_socket('**/*', lambda ws: ws.close())
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.goto('http://card.test/')
        card = page.locator('#strategy-list .strategy-card')
        clock = card.locator('.strategy-card-meta .strategy-clock')
        expect(clock).to_contain_text('Удержание')
        expect(card).to_contain_text('Шорт · Lighter · RH · BBB')
        expect(card).to_contain_text('За следующие 8 часов возможен расход 16,00')
        card.get_by_role('button', name='Продолжить удержание').click()
        expect(card).to_contain_text('Удержание продолжается')
        card.get_by_role('button', name='Начать выход').click()
        expect(page.locator('#exit-target')).to_have_value('-0.125')
        page.locator('#cancel-exit').click()
        state['exit'] = dict(status='COMPLETED_CONFIRMED', primary_filled='1', hedge_filled='1',
                             analytics=analytics('99.9', '105'))
        monitor.update(warnings=[], paid_fees_known_usd='.8')
        pnl = card.locator('.position-result')
        expect(pnl).to_contain_text('Фактический результат')
        expect(pnl.locator('b')).to_have_text('—')
        expect(pnl).to_contain_text('не хватает данных: фандинг')
        settled = '8'
        page.reload()
        expect(pnl.locator('b')).to_contain_text('6,10')
        expect(card).to_contain_text('Ценовой P/L двух ног')
        del state['exit']
        state.update(journal=[], entry_attempt=1, entry_deadline=time.time()+1800,
                     primary_filled='.2', hedge_filled='.2')
        state['status']=strategy['status']='WAITING'
        state['entry_check']=dict(spread_bps='21.24', minimum_bps='20', fresh_until=time.time()+60)
        page.reload()
        expect(clock).to_contain_text('До паузы')
        expect(card.locator('.position-summary')).not_to_contain_text('До паузы')
        # Previously approved hourly strategies still have a real deadline;
        # a newly configured open-ended entry has no countdown at all.
        policy['wait_until_stopped'] = True
        state['entry_deadline'] = None
        expect(clock).to_have_count(0)
        spread=card.locator('.strategy-entry-spread')
        expect(spread).to_have_text('Спред на графике: +0,2124%')
        maker=card.locator('.strategy-maker-spread')
        expect(maker).to_have_text('Спред лимитки с хеджем: —')
        state['status']=strategy['status']='RUNNING'
        state.update(phase='PRIMARY_PENDING')
        state['entry_check']['maker_spread_bps']='11'
        expect(maker).to_have_text('Спред лимитки с хеджем: +0,11%')
        expect(card.locator('.strategy-entry-target')).to_have_text('Цель входа: ≥ +0,2%')
        expect(card.locator('.strategy-market-sources')).to_be_hidden()
        state['entry_check']['fresh_until']=0
        expect(spread).to_have_class(re.compile(r'\bmuted\b'))
        expect(spread).to_have_text('Спред на графике: +0,2124%')
        expect(maker).to_have_text('Спред лимитки с хеджем: —')
        state['entry_check'].update(spread_bps=None, last_spread_bps='0', fresh_until=None)
        expect(spread).to_have_text('Спред на графике: 0%')
        state['entry_check'].update(spread_bps='-12', last_spread_bps='-12', fresh_until=time.time()+60)
        expect(spread).to_have_text('Спред на графике: -0,12%')
        expect(spread).not_to_have_class(re.compile(r'\bmuted\b'))
        card.locator('details[data-strategy-id] > summary').click()
        expect(card.locator('.strategy-market-sources')).to_be_visible()
        state.update(status='COMPLETED_CONFIRMED', accepted_quantity='.2',
                     journal=[dict(at=time.time()-10, sequence=2, event='entry_decision_accept')])
        strategy['status']=state['status']
        expect(clock).to_contain_text('Удержание')
        expect(clock).not_to_contain_text('До паузы')
        legs[1].update(deployment='evedex-arbitrum-one', symbol='SOL')
        page.reload()
        card.get_by_role('button', name='Закрыть пару по рынку').click()
        expect(page.locator('#exit-options')).to_be_hidden()
        expect(page.locator('#exit-threshold')).to_contain_text('без лимита цены')
        assert not closes
        page.locator('#confirm-exit').click()
        expect(page.locator('#exit-modal')).to_be_hidden()
        assert closes == [dict(strategy_id='holding', confirmed=True, exit_mode='evedex_market')]
        intent['stepwise'] = dict(mode=policy['mode'], pricing_rule='POINTS_V1', maker_timeout_seconds=60,
                                  total_target='1', per_order_step='1')
        strategy['points_cycle'] = dict(cycle=1, total=3, hold_started_at=time.time()-60,
                                        hold_seconds=150, hold_min=2, hold_max=3)
        timing=card.locator('.points-card-timing')
        expect(timing).to_contain_text('Удержание · прошло / план')
        expect(timing.locator('.strategy-clock')).to_contain_text(' / 00:02:30')
        expect(timing.locator('.strategy-clock + .points-card-cycle')).to_have_text('Цикл 1 из 3')
        browser.close()
    assert not errors, errors


if __name__ == '__main__':
    main()
