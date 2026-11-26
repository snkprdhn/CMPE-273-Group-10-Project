"""Browser tests for the agent's plans on /live (fixture mode: in-process FakePlanner, fake backend for the grid)."""
import re

import httpx
import pytest
from playwright.sync_api import expect

from tests.dashboard.conftest import BACKEND, UI


@pytest.fixture(autouse=True)
def reset(servers):
    for url in (UI + '/fixture-personas/reset', BACKEND + '/_reset'):
        httpx.post(url, trust_env=False).raise_for_status()
    yield
    for url in (UI + '/fixture-personas/reset', BACKEND + '/_reset'):
        httpx.post(url, trust_env=False).raise_for_status()


def chart_option(locator, path):
    """A value from the live ECharts instance behind one NiceGUI chart (functions are called with `args`)."""
    return locator.evaluate(f'el => {{ const o = getElement(el).chart.getOption(); return {path}; }}')


def propose_heat_wave_plan(page):
    page.goto(UI + '/agent')
    page.get_by_text('Heat wave', exact=True).click()
    page.wait_for_timeout(1500)                    # the switch posts the setting; the proposal is checked on /live


def test_an_approved_plan_shows_a_strip_a_step_limit_and_retargets_the_rush(page):
    page.set_viewport_size({'width': 1440, 'height': 900})
    propose_heat_wave_plan(page)
    page.goto(UI + '/live')
    strip, banner = page.locator('.cr-plan'), page.locator('.pa-banner')
    expect(banner).to_contain_text(re.compile(r'tx-003 .*80\.8 %'), timeout=10000)
    expect(strip).not_to_be_visible()
    # a proposed plan already makes tx-003 the rush target, even with another transformer selected
    page.get_by_role('combobox', name='Transformer', exact=True).click()
    page.get_by_role('option', name='tx-004').click()
    expect(page.get_by_role('button', name='6 PM EV rush (tx-003)')).to_be_visible(timeout=8000)
    page.get_by_role('button', name='Follow incidents').click()

    banner_height = banner.bounding_box()['height']
    expect(banner).to_contain_text(re.compile(r'Agent 76\.8 %'), timeout=10000)          # Approve waits for the agent's decision
    banner.get_by_role('button', name='Approve').click()
    expect(page.get_by_text('Plan approved.')).to_be_visible(timeout=5000)
    expect(strip).to_be_visible(timeout=5000)
    expect(strip).to_contain_text(re.compile(r'Agent limits\s*tx-003 · 76\.8 %'))
    expect(strip.get_by_role('link', name='Manage in Agent →')).to_have_attribute('href', '/agent')
    expect(banner).not_to_be_visible(timeout=8000)
    assert strip.bounding_box()['height'] <= banner_height + 2, (strip.bounding_box(), banner_height)          # one compact row, no taller than the banner

    detail = page.locator('.cr-detail')
    expect(detail).to_have_attribute('aria-label', re.compile('tx-003 +load and actions'), timeout=8000)
    page.wait_for_function('''el => (getElement(el).chart.getOption().series[0].markLine.data || [])
        .some(m => Array.isArray(m) && m[0].label && m[0].label.formatter === 'agent limit 76.8 %')''', arg=detail.element_handle(), timeout=15000)
    expect(page.get_by_role('button', name='6 PM EV rush (tx-003)')).to_be_visible()

    page.get_by_role('tab', name='Transformers (25)').click()
    page.locator('.q-table tbody tr', has_text='tx-003').click()
    expect(page.get_by_text('tx-003 · critical · 97 % of 100 kW · agent limit 76.8 %')).to_be_visible(timeout=8000)
    page.get_by_role('tab', name='Grid operations').click()

    strip.get_by_role('button', name='Release tx-003').click()
    expect(page.get_by_text('Plan released: the default 95 % limit applies again.')).to_be_visible(timeout=5000)
    expect(strip).not_to_be_visible(timeout=5000)
    page.wait_for_function('''el => (getElement(el).chart.getOption().series[0].markLine.data || [])
        .some(m => !Array.isArray(m) && m.label && m.label.formatter === 'critical 95%')''', arg=detail.element_handle(), timeout=15000)


def test_live_reads_pacific_time_and_axes_show_hh_mm_across_utc_midnight(page):
    page.set_viewport_size({'width': 1440, 'height': 900})
    page.goto(UI + '/live')
    expect(page.locator('.cr-clock')).to_have_text(re.compile(r'^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d PT$'), timeout=8000)
    expect(page.locator('.cr-log-row').first).to_be_visible(timeout=8000)
    detail = page.locator('.cr-detail')
    page.wait_for_function('el => getElement(el).chart.getOption().series[0].data.length > 0', arg=detail.element_handle(), timeout=15000)
    midnight = 'Date.UTC(2026, 11, 5, 0, 0, 30)'                    # 00:00:30 UTC is 16:00:30 PST the day before
    assert chart_option(detail, f'o.xAxis[0].axisLabel.formatter({midnight})') == '16:00'
    assert chart_option(detail, f'o.xAxis[0].axisLabel.formatter(Date.UTC(2026, 11, 4, 23, 59))') == '15:59'
    assert chart_option(detail, f'o.xAxis[0].axisPointer.label.formatter({{value: {midnight}}})') == '16:00:30 PT'
    assert chart_option(detail, 'o.xAxis[0].axisLabel.formatter(Date.UTC(2026, 6, 1, 7, 5))') == '00:05'     # PDT, midnight local: no day number
    labels = page.locator('.cr-fleet').evaluate('el => getElement(el).chart.getOption().xAxis[0].axisLabel.formatter(Date.now())')
    assert re.fullmatch(r'\d\d:\d\d', labels)
    page.get_by_role('tab', name='Devices (1,000)').click()
    expect(page.locator('th', has_text='Departure (PT)').first).to_be_visible(timeout=8000)
