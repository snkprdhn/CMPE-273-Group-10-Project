"""Browser smoke tests for /agent, /fleet, /driver, /impact and the /live extras, against fixture mode (in-process fakes)."""
import os
import re
import subprocess
import sys
import time

import httpx
import pytest
from playwright.sync_api import expect

from tests.dashboard.conftest import API, BACKEND, UI

DOWN_UI = 'http://127.0.0.1:18196'


@pytest.fixture(autouse=True)
def reset_personas(servers):
    httpx.post(UI + '/fixture-personas/reset', trust_env=False).raise_for_status()
    yield
    httpx.post(UI + '/fixture-personas/reset', trust_env=False).raise_for_status()


def test_agent_shows_weather_charts_watch_list_map_and_qr(page):
    page.set_viewport_size({'width': 1440, 'height': 900})
    page.goto(UI + '/agent')
    expect(page.get_by_text('Weather data by Open-Meteo.com (CC BY 4.0)')).to_be_visible(timeout=10000)
    expect(page.locator('.ag-in', has_text='Weather')).to_contain_text('Climatology fallback')
    expect(page.locator('.ag-charts .nicegui-echart')).to_have_count(5)
    expect(page.get_by_text('Load vs. safe limit', exact=False).first).to_be_visible()
    expect(page.locator('.ag-steps li')).to_have_count(5)
    expect(page.locator('.ag-in')).to_have_count(3)
    expect(page.locator('.ag-in', has_text='NWS alerts')).to_contain_text('None active')
    expect(page.locator('.ag-pill')).to_have_text('Idle')
    page.get_by_text('Watch list', exact=True).click()
    rows = page.locator('.pa-watch tr[data-tx]')
    expect(rows.first).to_be_visible()
    assert 5 <= rows.count() <= 8
    expect(page.locator('.pa-all tr[data-tx]')).to_have_count(25)
    expect(page.locator('.pa-all')).not_to_be_visible()                 # the full table stays collapsed
    expect(page.locator('.ag-decisions')).to_contain_text('No decisions pending')
    expect(page.get_by_text('Auto-approve', exact=True)).to_be_visible()
    expect(page.locator('.leaflet-interactive')).to_have_count(0)                  # the map moved to /live
    expect(page.locator('.pa-tabs a.pa-tab.on')).to_have_text('Agent')
    expect(page.get_by_test_id('live-status')).to_contain_text('updated', timeout=8000)
    page.get_by_role('button', name='Driver QR').click()
    expect(page.locator('img[src="/dashboard-static/driver-qr.svg"]')).to_be_visible()
    page.keyboard.press('Escape')
    assert httpx.get(UI + '/dashboard-static/driver-qr.svg', trust_env=False).status_code == 200
    page.get_by_text('Plan history').click()
    expect(page.get_by_text('tx-001 · Repeated overloads')).to_be_visible()
    expect(page.get_by_text('Observed peak 84.2 %', exact=False)).to_be_visible()


def test_heat_wave_proposal_is_pinned_on_agent_and_reaches_the_live_banner(page):
    page.set_viewport_size({'width': 1440, 'height': 900})
    page.goto(UI + '/agent')
    page.get_by_text('Heat wave', exact=True).click()
    card = page.locator('.ag-decisions')
    expect(card).to_contain_text('Decisions · 1', timeout=10000)
    expect(card.locator('.ag-item')).to_contain_text('Heat')
    expect(page.locator('.ag-pill')).to_contain_text('Deciding')
    expect(card.locator('.pa-badge', has_text=re.compile('^AI$'))).to_be_visible(timeout=15000)            # the fake agent thinks for 6 s first
    expect(card.locator('.ag-item')).to_contain_text('80.8 → 76.8 %')
    expect(card.locator('[aria-label="Guardrails passed"]')).to_have_attribute('title', re.compile('Check 69.8 % ✗ below EV floor'))
    expect(card.locator('.ag-item')).to_contain_text('EVs ')
    expect(page.locator('.ag-steps li.on')).to_have_attribute('data-step', 'plan')
    expect(page.locator('.ag-feed').first).to_contain_text('Guardrail blocked 69.8 %: below EV floor')
    page.locator('.ag-pill').hover()
    expect(page.get_by_role('tooltip', name=re.compile('^Last run'))).to_contain_text('1 decision · 3 simulations · 1 rejected')
    approve = card.get_by_role('button', name='Approve')
    expect(approve).to_be_visible()
    assert approve.bounding_box()['y'] + approve.bounding_box()['height'] <= 900        # above the fold at 1440x900
    expect(page.locator('.ag-in', has_text='Weather')).to_contain_text('Heat-wave scenario')
    page.set_viewport_size({'width': 1700, 'height': 1000})
    page.goto(UI + '/live')
    banner = page.locator('.pa-banner')
    expect(banner).to_contain_text('tx-003 Rules 80.8 % → Agent 76.8 % guardrails ✓ · 1 revised', timeout=10000)
    for name in ('Agent', 'Fleet', 'Driver', 'Impact', 'Grafana'):
        expect(page.get_by_role('link', name=name, exact=True)).to_be_visible()
    banner.get_by_role('button', name='Approve').click()
    expect(page.get_by_text('Plan approved.')).to_be_visible(timeout=5000)
    expect(banner).not_to_be_visible(timeout=8000)
    page.goto(UI + '/agent')
    active = page.locator('.ag-active')
    expect(active).to_contain_text('tx-003', timeout=10000)
    expect(active.locator('[title*="approved by operator"]')).to_have_count(1)
    expect(active.locator('a.pa-chip.tx[href="/live?tx=tx-003"]')).to_be_visible()
    expect(page.locator('.ag-decisions')).to_contain_text('No decisions pending')
    active.get_by_role('button', name='Release').click()
    expect(page.get_by_text('Plan released.')).to_be_visible(timeout=5000)


def test_ask_answer_and_shift_report_are_plain_text(page):
    page.goto(UI + '/agent')
    box = page.get_by_label('Question for GridBalance')
    box.fill('<b>why</b> is tx-003 watched?')
    page.get_by_role('button', name='Ask').click()
    answer = page.locator('.pa-answer').first
    expect(answer).to_contain_text('Template answer', timeout=5000)
    expect(page.get_by_text('Template text', exact=True).last).to_be_visible()
    assert answer.locator('b').count() == 0
    page.get_by_role('button', name='Generate shift report').click()
    report = page.get_by_test_id('shift-report')
    expect(report).to_contain_text('Template report', timeout=8000)
    assert report.locator('b, p, li').count() == 0


def test_live_qr_dialog_shows_the_driver_url_and_uses_the_shared_tabs(page):
    page.set_viewport_size({'width': 1280, 'height': 720})
    page.goto(UI + '/live')
    for name in ('Home', 'Agent', 'Fleet', 'Driver', 'Impact'):
        expect(page.locator('.pa-tabs').get_by_role('link', name=name, exact=True)).to_be_visible()
    expect(page.locator('.pa-tabs a.on')).to_have_text('Live')
    page.get_by_role('button', name='Driver QR').click()
    dialog = page.get_by_role('dialog', name='Driver page QR code')
    expect(dialog.locator('img[src="/dashboard-static/driver-qr.svg"]')).to_be_visible()
    expect(dialog.get_by_role('link', name=UI + '/driver')).to_be_visible()


def test_fleet_lists_fourteen_vans_with_scoped_numbers_and_a_seeded_chart(page):
    page.goto(UI + '/fleet')
    expect(page.get_by_role('heading', name='SJ Logistics depot')).to_be_visible()
    expect(page.locator('tr[data-device]')).to_have_count(14, timeout=10000)
    expect(page.locator('tr[data-device] a.pa-chip.car').first).to_have_attribute('href', re.compile(r'/driver\?device=ev-004-\d\d$'))
    expect(page.locator('.pa-pagehead a[href="/live?tx=tx-004"]')).to_be_visible()
    page.get_by_role('button', name=re.compile(r'^Ready \d+$')).click()
    expect(page.locator('tr[data-device]', has_text='PROTECTED')).to_have_count(0)
    page.get_by_role('button', name=re.compile(r'^All \d+$')).click()
    expect(page.locator('tr[data-device]')).to_have_count(14)
    expect(page.locator('#fleet-kw')).to_contain_text('kW')
    expect(page.locator('#fleet-ontime')).to_contain_text('depot vans only')
    expect(page.locator('#fleet-ontime')).to_contain_text('%')
    expect(page.locator('tr[data-device]', has_text='PROTECTED').first).to_contain_text('leaving soon')
    expect(page.locator('tr[data-device]', has_text='Ready ').first).to_be_visible()
    assert 'may miss departure' not in page.content()
    expect(page.locator('.nicegui-echart')).to_have_count(1)
    expect(page.get_by_text('Depot power vs. tx-004 limit (kW)')).to_be_visible()


def test_driver_redirects_to_a_car_uses_a_desktop_layout_and_handles_full_boost_slots(page):
    page.set_viewport_size({'width': 1440, 'height': 900})
    page.goto(UI + '/driver')
    expect(page.locator('.dv-group')).to_have_count(5, timeout=10000)
    expect(page.locator('.dv-group').first).to_contain_text('SJ Logistics depot')
    page.get_by_placeholder('Search name, car number, model or tx').fill('EV 003-07')
    expect(page.locator('a.dv-pick')).to_have_count(1)
    page.locator('a.dv-pick').click()
    expect(page).to_have_url(re.compile(r'/driver\?device=ev-003-07$'))
    expect(page.locator('.dv-big', has_text='Ready by')).to_be_visible(timeout=10000)
    assert page.evaluate('document.documentElement.scrollWidth') <= 1440
    status = page.locator('.dv-grid > .cr-card').bounding_box()
    side = page.locator('.dv-side').bounding_box()
    assert side['x'] >= status['x'] + status['width'] - 1   # Boost and ready-by sit beside the car, not below it
    assert status['width'] >= 600
    box = page.get_by_role('button', name='30 min').bounding_box()
    assert box['height'] >= 48
    for device in ('ev-002-01', 'ev-002-02'):
        page.goto(UI + f'/driver?device={device}')
        expect(page.locator('.dv-big', has_text='Ready by')).to_be_visible(timeout=10000)
        page.get_by_role('button', name='15 min').click()
        expect(page.get_by_text('Boost on for 15 min.')).to_be_visible(timeout=5000)
        expect(page.locator('.dv-msg')).to_contain_text('Boost is on until', timeout=5000)
        expect(page.locator('.dv-grid .pa-badge').first).to_have_text('BOOSTING')
    page.goto(UI + '/driver?device=ev-002-03')
    expect(page.locator('.dv-big', has_text='Ready by')).to_be_visible(timeout=10000)
    page.get_by_role('button', name='60 min').click()
    expect(page.get_by_text('Boost slots are full right now', exact=False)).to_be_visible(timeout=5000)


def test_driver_change_ready_by_and_clean_empty_states(page):
    from datetime import datetime, timedelta, timezone
    from dashboard.persona_ui import clock_text, pacific
    later = datetime.now(timezone.utc) + timedelta(hours=2)
    hhmm = pacific(later).strftime('%H:%M')
    page.set_viewport_size({'width': 1440, 'height': 900})
    page.goto(UI + '/driver?device=ev-005-04')
    expect(page.locator('.dv-big', has_text='Ready by')).to_be_visible(timeout=10000)
    page.get_by_label('Ready by (San Jose time)').fill(hhmm)
    expect(page.locator('.dv-hint')).to_contain_text(re.compile(r'(Today|Tomorrow), in [12] h'), timeout=5000)
    page.get_by_role('button', name='Save').click()
    label = clock_text(later.replace(second=0, microsecond=0))
    expect(page.get_by_text(re.compile(rf'Saved: \d+ % by {re.escape(label)}\.'))).to_be_visible(timeout=5000)
    expect(page.locator('.dv-big', has_text=f'Ready by {label}')).to_be_visible(timeout=5000)
    page.goto(UI + '/driver?device=<script>')
    expect(page.get_by_text('That is not a car on this demo grid')).to_be_visible()
    page.goto(UI + '/driver?device=ev-009-01')
    expect(page.get_by_text('This car has left the charger')).to_be_visible(timeout=8000)
    expect(page.get_by_role('button', name='All drivers')).to_be_visible()
    expect(page.locator('.dv-grid')).not_to_be_visible()


def test_impact_fits_one_screen_and_explains_every_number(page):
    page.set_viewport_size({'width': 1440, 'height': 900})
    page.goto(UI + '/impact')
    for key, title in (('peak', 'Peak avoided'), ('energy', 'Energy shifted'), ('dollars', 'Illustrative savings'),
                       ('aging', 'Transformer aging saved'), ('ontime', 'Ready on time'), ('plans', 'Plans executed')):
        expect(page.locator(f'#impact-{key}')).to_contain_text(title, timeout=10000)
    expect(page.locator('#impact-aging')).to_contain_text('IEEE C57.91', timeout=15000)
    expect(page.locator('#impact-aging')).to_contain_text('since')
    expect(page.locator('#impact-ontime')).to_contain_text('Home drivers')
    expect(page.locator('#impact-ontime')).to_contain_text('Depot vans')
    expect(page.locator('#impact-plans')).to_contain_text('1 of 1 verified held')
    assert page.evaluate('document.scrollingElement.scrollHeight') <= 900


@pytest.fixture(scope='module')
def unavailable_ui(servers):
    """A mock-auth UI whose planner and fleet control port do not answer."""
    log = open('.tools/dashboard-evidence/ui-unavailable.log', 'w+')
    env = {k: v for k, v in os.environ.items() if k != 'PYTEST_CURRENT_TEST'}
    env.update(AUTH_MODE='mock', DASHBOARD_API_TOKEN='test-api-token', PLANNER_URL='http://127.0.0.1:9', PLANNER_TOKEN='planner-secret-token',
               FLEET_CONTROL_URL='http://127.0.0.1:9', FLEET_CONTROL_TOKEN='fleet-secret-token', PROMETHEUS_URL=BACKEND,
               FLEET_API_URL=BACKEND + '/api/v1', DRIVER_PUBLIC_URL='https://example.test/driver')
    proc = subprocess.Popen([sys.executable, '-m', 'dashboard', '--port', '18196', '--api-url', API + '/api/v1'],
                            stdout=log, stderr=subprocess.STDOUT, env=env)
    try:
        for _ in range(100):
            if proc.poll() is not None:
                log.seek(0)
                pytest.fail(log.read())
            try:
                if httpx.get(DOWN_UI + '/agent', timeout=.3, trust_env=False).status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            time.sleep(.1)
        else:
            pytest.fail('unavailable UI did not start')
        yield
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        log.close()


def test_pages_render_when_planner_and_fleet_are_down(page, unavailable_ui):
    page.goto(DOWN_UI + '/agent')
    expect(page.get_by_text('Waiting for the agent…', exact=False).first).to_be_visible(timeout=10000)
    expect(page.get_by_text('Weather data by Open-Meteo.com (CC BY 4.0)')).to_be_visible()
    page.get_by_role('button', name='Driver QR').click()
    expect(page.get_by_role('link', name='https://example.test/driver')).to_be_visible()
    page.keyboard.press('Escape')
    html = page.content()
    assert 'planner-secret-token' not in html and 'fleet-secret-token' not in html and '127.0.0.1:9' not in html
    page.goto(DOWN_UI + '/live')
    expect(page.get_by_text('GridBalance', exact=True)).to_be_visible()
    expect(page.locator('.pa-banner')).not_to_be_visible()
    page.goto(DOWN_UI + '/fleet')
    expect(page.get_by_text('Waiting for the fleet…', exact=False).first).to_be_visible(timeout=10000)
    page.goto(DOWN_UI + '/driver')
    expect(page.get_by_text('The fleet is not answering right now', exact=False)).to_be_visible(timeout=10000)
    page.goto(DOWN_UI + '/driver?device=ev-001-01')
    expect(page.get_by_text('Waiting for the fleet…', exact=False).first).to_be_visible(timeout=10000)
    expect(page.get_by_role('button', name='15 min')).not_to_be_visible()
    page.goto(DOWN_UI + '/impact')
    expect(page.locator('#impact-ontime')).to_contain_text('retrying', timeout=10000)
    expect(page.get_by_text('not answering, retrying', exact=False)).to_be_visible()
    assert '0 of the 0' not in page.content()
