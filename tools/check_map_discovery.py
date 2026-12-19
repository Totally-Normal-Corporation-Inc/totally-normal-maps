"""Offline explorer checks with actual browser assets and synthetic geography."""
import os
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

from totally_normal_maps.web_security import MAP_CSP

ROOT = Path(__file__).resolve().parents[1] / 'totally_normal_maps'
ORIGIN = 'http://127.0.0.1:9010'
SITE = '/maps/test-release/index.html'


def fixture():
    def row(uid, name, bounds, **fields):
        return dict(id=uid, name=name, bbox=bounds, province='24', code='QC', source_id=uid,
                    assignment_status='validated_source', **fields)

    province = row('24', 'Québec', [-80, 44, -57, 62], count=2)
    region = row('region', 'Outaouais', [-78, 45, -75, 47], member_count=2, type='Region')
    city = row('city', 'Gatineau', [-76, 45.3, -75.5, 45.6], region_id='region', type='City')
    town = row('town', 'Chelsea', [-76, 45.6, -75.5, 45.8], region_id='region', type='Town')
    parent = dict(parent_csd_id='city', parent_name='Gatineau', region_id='region', type='Sector')
    west = row('west', 'Aylmer', [-76, 45.3, -75.8, 45.6], scheme='sector', aliases=['Aylmer-Ouest'], **parent)
    east = row('east', 'Hull', [-75.8, 45.3, -75.5, 45.6], scheme='sector', **parent)
    other = row('old', 'Former city', city['bbox'], scheme='former_municipality', **parent)
    ward = row('ward', 'Central ward', city['bbox'], authority_id='city', authority_name='Gatineau',
               layer='municipal', edition='edition', type='Ward', edition_status='current')
    authority = dict(authority_id='city', name=city['name'], province='24',
                     status='included', note='Test coverage', district_count=1)
    edition = dict(id='edition', label='Demo wards', status='current', default=True, layer='municipal',
                   authority_id='city', provinces=['24'], evidence_url='https://example.test')
    report = dict(source=dict(family='Demo', reference_date='2025', authority='Test', licence='https://example.test'),
                  city_areas=dict(sources={}, municipalities=[]),
                  municipal_elections=dict(coverage={'city': authority}, editions=[edition]))
    catalogue = dict(areas=[city, town], provinces=[province], regions=[region],
                     city_areas=[west, east, other], electoral_areas=[ward], report=report)

    def collection(*rows):
        features = []
        for r in rows:
            x, y, right, top = r['bbox']
            ring = [[x, y], [right, y], [right, top], [x, top], [x, y]]
            features.append(dict(type='Feature', properties=dict(id=r['id']),
                                 geometry=dict(type='Polygon', coordinates=[ring])))
        return dict(type='FeatureCollection', features=features)

    return {'catalogue.json': catalogue, 'provinces.geojson': collection(province),
            'regions-24.geojson': collection(region), '24.geojson': collection(city, town),
            'city-areas-24.geojson': collection(west, east, other), 'municipal-24.geojson': collection(ward)}


def check(browser):
    page = browser.new_page(viewport={'width': 1220, 'height': 900})
    page.set_default_timeout(5000)
    assets, errors = fixture(), []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.on('console', lambda msg: errors.append(msg.text) if msg.type == 'error' else None)

    def route(req):
        url = urlsplit(req.request.url)
        name = url.path.split('/')[-1]
        if not req.request.url.startswith(ORIGIN + '/'):
            errors.append('External request to ' + str(url.hostname))
            return req.abort()
        if name in assets:
            return req.fulfill(json=assets[name])
        if name in ('index.html', 'preview.js', 'preview.css'):
            return req.fulfill(path=ROOT / 'web' / name, headers={'Content-Security-Policy': MAP_CSP})
        if name in ('leaflet.js', 'leaflet.css'):
            return req.fulfill(path=ROOT / 'vendor/leaflet' / name)
        if name == 'favicon.ico':
            return req.fulfill(status=204)
        errors.append('Unexpected file ' + name)
        return req.fulfill(status=404)

    page.route('**/*', route)
    page.goto(ORIGIN + SITE + '?background=none')
    field = page.locator('#find-area')
    expect(field).to_be_enabled()
    field.fill('aylmer ouest')
    expect(page.locator('#suggestions button')).to_have_count(1)
    field.press('ArrowDown')
    page.keyboard.press('Enter')
    expect(page.locator('#selection h2')).to_have_text('Aylmer')
    expect(page.locator('#city-scheme')).to_have_value('sector')
    expect(page.locator('#map path[data-area-id="west"]')).to_have_count(1)
    expect(page.locator('#breadcrumbs')).to_contain_text('Outaouais')
    expect(page.locator('#municipal-authority option')).to_have_count(0)
    expect(page.locator('#edition option')).to_have_count(0)
    field.fill('central ward')
    page.locator('#suggestions button').click()
    expect(page.locator('#selection h2')).to_have_text('Central ward')
    expect(page.locator('#municipal-authority')).to_have_value('city')
    option = page.locator('#municipal-authority option[value="city"]').element_handle()
    page.locator('#municipal-authority').select_option('')
    expect(page.locator('#municipal-authority')).to_have_value('')
    assert option.evaluate('node => node.isConnected')
    page.locator('#municipal-authority').select_option('city')
    assert option.evaluate('node => node.isConnected')
    field.fill('Chelsea')
    field.press('Enter')
    expect(page.locator('#selection h2')).to_have_text('Chelsea')
    expect(page.locator('#map-layer')).to_have_value('administrative')
    field.fill('nonexistent')
    expect(page.locator('#suggestions')).to_have_text('No matching areas')
    field.press('Escape')
    expect(page.locator('#suggestions')).to_be_hidden()
    page.set_viewport_size({'width': 390, 'height': 844})
    expect(page.locator('#map')).to_have_css('width', '390px')
    field.fill('Aylmer')
    page.locator('#suggestions button').first.click()
    expect(page.locator('#selection h2')).to_have_text('Aylmer')
    expect(page.locator('#map')).to_be_in_viewport(ratio=0.95)
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    for panel in ('summary', 'appearance', 'browse'):
        toggle = page.locator(f'.mobile-panels [aria-controls="{panel}"]')
        toggle.click()
        expect(page.locator('#' + panel)).to_be_visible()
        expect(toggle).to_have_attribute('aria-expanded', 'true')
        page.keyboard.press('Escape')
        expect(page.locator('#' + panel)).to_be_hidden()
    page.locator('[aria-controls="browse"]').click()
    page.locator('#results [data-area-id="east"]').click()
    expect(page.locator('#selection h2')).to_have_text('Hull')
    expect(page.locator('#browse')).to_be_hidden()
    expect(page.locator('#map')).to_be_in_viewport(ratio=0.95)
    assert not errors, errors
    page.close()


if __name__ == '__main__':
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=os.environ.get('MAPS_CHROMIUM', '/usr/bin/chromium'))
        check(browser)
        browser.close()
    print('Offline explorer checks passed.')
