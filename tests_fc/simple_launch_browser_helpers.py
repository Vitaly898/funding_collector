"""Shared normal browser actions for the simple launch UI; synthetic credentials only."""
from playwright.sync_api import expect


def unlock_runtime(page, password):
    page.locator('#tab-connections').click()
    form=page.locator('#runtime-unlock')
    for name in ('primary_passphrase','hedge_passphrase'):
        form.locator('[name='+name+']').fill(password)
    with page.expect_response('**/api/live/unlock-runtime',timeout=60000) as response:
        form.locator('button[type=submit]').click()
    assert response.value.status==200,response.value.json()
    assert response.value.json()['runtime_unlock']['ready'] is True
    expect(form.locator('[name=primary_passphrase]')).to_have_value('')
    expect(form.locator('[name=hedge_passphrase]')).to_have_value('')
    page.locator('#tab-trade').click()


def launch_strategy(page, *, expected_status=200):
    page.locator('#strategy-list').get_by_role('button',name='Запустить',exact=True).click()
    modal=page.locator('#launch-modal')
    expect(modal).to_be_visible()
    checkbox=modal.get_by_role('checkbox',name='Беру ответственность за существующие позиции и ордера',exact=True)
    expect(checkbox).not_to_be_checked()
    assert checkbox.evaluate('e=>e.required')
    submit=modal.get_by_role('button',name='Запустить',exact=True)
    expect(submit).to_be_disabled()
    checkbox.check();expect(submit).to_be_enabled()
    with page.expect_response('**/api/live/launch',timeout=60000) as response:submit.click()
    assert response.value.status==expected_status,response.value.json()
    return response.value


def open_diagnostics(page):
    page.locator('#tab-diagnostics').click()
    disclosures=page.locator('#ledger').locator('xpath=ancestor::details')
    for item in disclosures.all():
        if not item.evaluate('e=>e.open'):
            item.locator(':scope > summary').click()
