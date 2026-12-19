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
    for n in (0, 1):
        search = page.locator(f'#market-search-button-{n}')
        expect(search).to_have_accessible_name('Найти инструмент')
        expect(search.locator('svg')).to_have_attribute('aria-hidden', 'true')
        box = search.bounding_box()
        assert box and 32 <= box['width'] <= 44 and 32 <= box['height'] <= 48, box
        search.click()
        control = page.locator(f'#market-search-{n}')
        expect(control).to_be_focused()
        expect(control).to_have_accessible_name('Инструмент')
        control.press('Escape')
        expect(control).to_have_attribute('aria-expanded', 'false')
        expect(page.locator('#strategy-modal')).to_be_visible()
    expect(page.locator('#volume-farming')).to_have_count(0)
    page.locator('#close-strategy').click()
    page.locator('#tab-connections').click()
    page.locator('#create-connection').click()
    page.locator('#connection-deployment-0').select_option('lighter-core-mainnet')
    help_button = page.locator('#leg-0 .help-button')
    slot_field = page.locator('#leg-0 [name=api_key_index]')
    tip_id = help_button.get_attribute('aria-describedby')
    tip = page.locator('#' + tip_id)
    assert tip_id in slot_field.get_attribute('aria-describedby').split()
    expect(help_button).to_have_attribute('type', 'button')
    help_button.focus(); expect(tip).to_be_visible()
    help_button.press('Escape'); expect(tip).to_be_hidden()
    help_button.press('Enter'); expect(tip).to_be_visible()
    help_button.press('Escape'); expect(tip).to_be_hidden()
    help_button.press('Space'); expect(tip).to_be_visible()
    page.locator('#connection-title').click(); expect(tip).to_be_hidden()
    original = help_button.get_attribute('data-help')
    help_button.evaluate("(e)=>e.dataset.help='<img src=x> & literal'")
    help_button.click(); expect(tip).to_have_text('<img src=x> & literal')
    assert tip.locator('img').count() == 0
    help_button.press('Escape')
    help_button.evaluate('(e,text)=>e.dataset.help=text', original)
    for width, height in ((1440, 1100), (390, 844)):
        page.set_viewport_size(dict(width=width, height=height))
        help_button.scroll_into_view_if_needed()
        check_help_trigger(help_button, slot_field)
        help_button.click(); expect(tip).to_be_visible()
        box = tip.bounding_box()
        assert box and box['x'] >= 0 and box['x']+box['width'] <= width
        assert box['y'] >= 0 and box['y']+box['height'] <= height
        page.screenshot(path=str(out/f'connections-help-{width}.png'))
        page.keyboard.press('Escape')
    page.locator('#cancel-connection').click()
    assert page.locator('[aria-describedby]').evaluate_all('(els)=>els.every(e=>e.getAttribute("aria-describedby").split(/\\s+/).every(id=>document.getElementById(id)))')
    assert page.evaluate('window.helpSubmits||0') == 0
    forbidden = ('/quote','/configure','/prepare','/check','/start')
    assert not [r for r in requests if any(r[1].endswith(p) for p in forbidden)], requests
    assert page.locator('label button').count() == 0
    assert page.locator('.help-button:not([type=button])').count() == 0
    # Revoke through the real UI without a pointerdown outside the popover:
    # auth cleanup must close top-layer help even when it was opened by hover.
    page.locator('#tab-connections').click()
    page.locator('#create-connection').click()
    page.locator('#connection-deployment-0').select_option('lighter-core-mainnet')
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
