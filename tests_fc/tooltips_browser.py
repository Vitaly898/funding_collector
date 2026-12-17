"""Accessible help on the actual local authenticated UI, no exchange transport."""
import sys
from playwright.sync_api import expect
from tests_fc import modal_columns_browser as harness


def check_help_trigger(button, control):
    icon, field = button.bounding_box(), control.bounding_box()
    assert icon and field and icon['y']+icon['height']+2 <= field['y'], ('question mark overlaps input',icon,field)
    assert icon['width'] <= 20 and icon['height'] <= 20, icon
    assert button.evaluate('(el)=>getComputedStyle(el).borderTopWidth==="0px" && getComputedStyle(el).backgroundColor==="rgba(0, 0, 0, 0)"')


def tooltips(page, out):
    requests = []
    page.on('request', lambda r: requests.append((r.method, r.url.split('?')[0])))
    page.evaluate("document.addEventListener('submit',()=>window.helpSubmits=(window.helpSubmits||0)+1,true)")
    page.locator('#new-strategy').click()
    expect(page.locator('#pair-select-0')).to_be_enabled()
    for n,side in ((0,'первой'),(1,'второй')):
        search=page.locator(f'#market-search-button-{n}')
        expect(search).to_have_accessible_name(f'Найти пару на {side} бирже')
        assert not search.inner_text().strip(), 'search button still has visible text'
        expect(search.locator('svg')).to_have_attribute('aria-hidden','true')
        box=search.bounding_box()
        assert box and 32<=box['width']<=44 and 32<=box['height']<=48, box
        search.click()
     control = page.locator('#config [name=notional_usd]')
     help_button = page.locator('#config .field-help').filter(has=page.locator('[name=notional_usd]')).locator('.help-button')
    expect(help_button).to_have_count(1)
    tip_id = help_button.get_attribute('aria-describedby')
    tip = page.locator('#' + tip_id)
    expect(tip).to_be_hidden()
    assert tip_id in control.get_attribute('aria-describedby').split()
    assert control.evaluate('(e)=>e.labels.length===1 && e.labels[0].control===e && !e.labels[0].querySelector("button")')
     expect(control).to_have_accessible_name('Общий объём, $')
    expect(help_button).to_have_attribute('type', 'button')
    help_button.focus(); expect(tip).to_be_visible()
    help_button.press('Escape'); expect(tip).to_be_hidden()
    expect(page.locator('#strategy-modal')).to_be_visible()
    help_button.press('Enter'); expect(tip).to_be_visible()
    help_button.press('Escape'); expect(tip).to_be_hidden()
    help_button.press('Space'); expect(tip).to_be_visible()
    page.locator('#strategy-title').click(); expect(tip).to_be_hidden()
    help_button.hover(); expect(tip).to_be_visible()
    tip.hover(); expect(tip).to_be_visible()
    page.locator('#strategy-title').hover(); expect(tip).to_be_hidden()
    # The same text path must render markup literally, never as HTML.
    original = help_button.get_attribute('data-help')
    help_button.evaluate('(e)=>e.dataset.help="<img src=x onerror=alert(1)> & literal"')
    help_button.click(); expect(tip).to_have_text('<img src=x onerror=alert(1)> & literal')
    assert tip.locator('img').count() == 0
    help_button.press('Escape')
    help_button.evaluate('(e,text)=>e.dataset.help=text', original)
    for width, height in ((1440,1100),(1100,700),(390,844)):
        page.set_viewport_size({'width':width,'height':height})
        help_button.scroll_into_view_if_needed()
        check_help_trigger(help_button,control)
        page.evaluate('new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)))')
        if width == 390:
            point=help_button.bounding_box(); session=page.context.new_cdp_session(page)
            session.send('Input.dispatchTouchEvent',{'type':'touchStart','touchPoints':[{'x':point['x']+13,'y':point['y']+13}]})
            session.send('Input.dispatchTouchEvent',{'type':'touchEnd','touchPoints':[]});session.detach()
        else:
            help_button.click()
        expect(tip).to_be_visible()
        box = tip.bounding_box()
        assert box and box['x'] >= 0 and box['y'] >= 0 and box['x']+box['width'] <= width and box['y']+box['height'] <= height, box
        page.screenshot(path=str(out/f'modal-help-{width}.png'))

        # Internal dialog scroll must not leave a detached tooltip floating.
        page.locator('#strategy-modal').evaluate('(e)=>e.scrollTop=e.scrollHeight')
        expect(tip).to_be_hidden()
        page.locator('#strategy-modal').evaluate('(e)=>e.scrollTop=0')
    expect(page.locator('#advanced-execution')).to_have_count(0)
    page.locator('#volume-farming summary').click()
    expect(page.locator('#farming-enabled')).to_be_disabled()
    farming=page.locator('#volume-farming .field-help').filter(has=page.locator('[name=hold_seconds]')).locator('.help-button')
    # Native disabled fieldset also disables its help buttons. Do not force a
    # click or enable unavailable farming merely to exercise a tooltip.
    expect(farming).to_be_disabled()
    farming_tip=page.locator('#'+farming.get_attribute('aria-describedby'))
    expect(farming_tip).to_be_hidden()
    assert not farming_tip.evaluate('(el)=>el.matches(":popover-open")')
    assert page.locator('#volume-farming :popover-open').count()==0
    page.locator('#close-strategy').click()
    page.locator('#tab-connections').click()
    page.locator('#create-connection').click()
    for n in (0,1):
        page.locator('#connection-slot').select_option(str(n))
        page.locator(f'#connection-deployment-{n}').select_option('lighter-core-mainnet')
        account = page.locator(f'#leg-{n} [name=account]')
        expect(account).to_have_accessible_name('Account Index · числовой индекс аккаунта Lighter')
        help_slot = page.locator(f'#leg-{n} .help-button')
        help_slot.click()
        expect(page.locator('#'+help_slot.get_attribute('aria-describedby'))).to_contain_text('зарегистрированный слот')
        page.keyboard.press('Escape')
        page.locator(f'#connection-deployment-{n}').select_option('extended-mainnet-starknet')
        expect(account).to_have_accessible_name('Номер аккаунта Extended')
        page.locator(f'#connection-deployment-{n}').select_option('lighter-core-mainnet')
    page.locator('#connection-slot').select_option('0')
    for width,height in ((1440,1100),(390,844)):
        page.set_viewport_size({'width':width,'height':height})
        slot=page.locator('#leg-0 .help-button'); slot.scroll_into_view_if_needed()
        check_help_trigger(slot,page.locator('#leg-0 [name=api_key_index]'))
        page.evaluate('new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)))')
        slot.click()
        tooltip=page.locator('#'+slot.get_attribute('aria-describedby'))
        expect(tooltip).to_be_visible()
        b=tooltip.bounding_box()
        assert b['x']>=0 and b['x']+b['width']<=width and b['y']>=0 and b['y']+b['height']<=height, b
        assert not any(page.locator('input[type=password]').evaluate_all('(els)=>els.map(e=>e.value)'))
        page.screenshot(path=str(out/f'connections-help-{width}.png'))

        page.keyboard.press('Escape')
    page.locator('#cancel-connection').click()
    page.locator('#tab-diagnostics').click()
    page.get_by_text('Технические ограничения', exact=True).click()
    diagnostic=page.locator('#diagnostics .help-button');diagnostic.focus()
    expect(page.locator('#'+diagnostic.get_attribute('aria-describedby'))).to_contain_text('проверяет ограничения')
    page.keyboard.press('Escape')
    assert page.locator('[aria-describedby]').evaluate_all('(els)=>els.every(e=>e.getAttribute("aria-describedby").split(/\\s+/).every(id=>document.getElementById(id)))')
    assert page.locator('.field-help input').evaluate_all('(els)=>els.every(e=>e.labels.length===1 && e.labels[0].control===e)')
    assert page.evaluate('window.helpSubmits||0') == 0
    forbidden = ('/quote','/configure','/prepare','/check','/start')
    assert not [r for r in requests if any(r[1].endswith(p) for p in forbidden)], requests
    assert page.locator('label button').count() == 0
    assert page.locator('.help-button:not([type=button])').count() == 0
    # Revoke through the real UI without a pointerdown outside the popover:
    # auth cleanup must close top-layer help even when it was opened by hover.
    page.locator('#tab-connections').click()
    page.locator('#create-connection').click()
    slot=page.locator('#leg-0 .help-button')
    slot.hover()
    active=page.locator('#'+slot.get_attribute('aria-describedby'))
    expect(active).to_be_visible()
    page.locator('#logout').evaluate('(el)=>el.click()')
    expect(page.locator('#login-panel')).to_be_visible()
    assert not active.evaluate('(el)=>el.matches(":popover-open")'), 'help survived auth gate'
    print('PASS: hover/focus/click/Enter/Space/Escape/outside, literal text, labels, viewport, scroll, no operational requests, auth cleanup')


if __name__ == '__main__':
    sys.argv[1:] = ['tooltips']
    harness.geometry = tooltips
    harness.main()
