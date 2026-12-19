"""Offline explorer checks with actual browser assets and synthetic geography."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
import re
from threading import Thread
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

from totally_normal_maps.outdoors import CREDIT, encode, sha, tile
from totally_normal_maps.web_security import MAP_CSP

ROOT = Path(__file__).resolve().parents[1] / 'totally_normal_maps'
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


class Site(BaseHTTPRequestHandler):
    # Redirects must come from a real origin. Playwright does not intercept
    # the second navigation after fulfilling a redirect with page.route.
    def log_message(self, *args):
        pass

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path == '/':
            self.send_response(307)
            suffix = '?background=none' if url.query == 'background=none' else ''
            self.send_header('Location', SITE + suffix)
            self.end_headers()
        elif url.path == SITE:
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Security-Policy', MAP_CSP)
            self.end_headers()
            self.wfile.write((ROOT / 'web/index.html').read_bytes())
        else:
            self.send_error(404)


def outdoor_fixture():
    x, y = tile(-75.67, 45.44)
    lines = []
    for i, layer in enumerate(('cycling', 'trails')):
        lat = 45.44 + i * .002
        props = dict(layer=layer, kind='cycleway' if not i else 'hiking',
                     name='Demo <Path>', surface='fine_gravel')
        lines.append(dict(type='Feature', id=f'way/{i + 1}', properties=props,
                          geometry=dict(type='LineString', coordinates=[[-75.673, lat], [-75.666, lat + .001]])))
    collection = encode(dict(type='FeatureCollection', features=lines))
    index = encode([[x, y, 1, 1, sha(collection)], [0, 0, 1, 0, sha(collection)]])
    manifest = encode(dict(schema='outdoors.ca.v1', zoom=12, tiles=2, index_sha256=sha(index),
                           attribution=CREDIT))
    prefix = '/outdoors/ca/' + sha(manifest)
    return {'/outdoors/ca/current.json': encode(dict(version=sha(manifest))),
            prefix + '/manifest.json': manifest, prefix + '/index.json': index,
            prefix + f'/tiles/12/{x}/{y}.geojson': collection}


def check(browser, origin):
    page = browser.new_page(viewport={'width': 1220, 'height': 900})
    page.set_default_timeout(5000)
    assets, errors = fixture(), []
    outdoors, requests = outdoor_fixture(), []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.on('console', lambda msg: errors.append(msg.text) if msg.type == 'error' else None)

    def route(req):
        url = urlsplit(req.request.url)
        name = url.path.split('/')[-1]
        if not req.request.url.startswith(origin + '/'):
            errors.append('External request to ' + str(url.hostname))
            return req.abort()
        if url.path in ('/', SITE):
            return req.continue_()
        if url.path in outdoors:
            requests.append(url.path)
            return req.fulfill(body=outdoors[url.path], content_type='application/json')
        if name in assets:
            return req.fulfill(json=assets[name])
        if name in ('preview.js', 'preview.css'):
            return req.fulfill(path=ROOT / 'web' / name, headers={'Content-Security-Policy': MAP_CSP})
        if name in ('leaflet.js', 'leaflet.css'):
            return req.fulfill(path=ROOT / 'vendor/leaflet' / name)
        if name == 'favicon.ico':
            return req.fulfill(status=204)
        errors.append('Unexpected file ' + name)
        return req.fulfill(status=404)

    page.route('**/*', route)
    page.goto(origin + SITE + '?background=none')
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
    # Choose a leaf in the same event loop turn as the filter input.
    page.evaluate("""() => {
        document.getElementById('search').value = 'Hull';
        document.getElementById('search').dispatchEvent(new Event('input'));
        document.querySelector('#results [data-area-id="east"]').click();
    }""")
    expect(page.locator('#selection h2')).to_have_text('Hull')
    expect(page.locator('#map path[data-area-id]')).to_have_count(1)
    assert page.evaluate('searchTimer === null && location.hash.includes("selection=east")')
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
    for width, height in ((844, 390), (320, 568)):
        page.set_viewport_size({'width': width, 'height': height})
        field.fill('Aylmer')
        field.press('Enter')
        expect(page.locator('#selection h2')).to_have_text('Aylmer')
        expect(page.locator('#map')).to_be_in_viewport(ratio=0.80)
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        field.fill('Chelsea')
        field.press('Enter')
        expect(page.locator('#selection h2')).to_have_text('Chelsea')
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
    page.go_back()
    expect(page.locator('#selection h2')).to_have_text('Aylmer')
    page.go_forward()
    expect(page.locator('#selection h2')).to_have_text('Hull')
    page.evaluate('map.setView([45.46, -75.67], 11.5, {animate:false})')
    page.evaluate('Object.defineProperty(navigator, "clipboard", {value: undefined})')
    page.locator('#copy-link').click()
    link = page.locator('#manual-link input').input_value()
    assert link.startswith(origin + '/?background=none#') and 'selection=east' in link
    assert 'nonexistent' not in link and '/maps/' not in link
    page.goto(link)
    expect(page.locator('#selection h2')).to_have_text('Hull')
    expect(page.locator('#city-scheme')).to_have_value('sector')
    assert page.evaluate('map.getZoom() === 11.5 && Math.abs(map.getCenter().lat - 45.46) < 0.001')
    page.set_viewport_size({'width': 1220, 'height': 900})
    field.fill('central ward')
    field.press('Enter')
    expect(page.locator('#selection h2')).to_have_text('Central ward')
    page.locator('#edition').select_option('edition')
    page.locator('#comparison-layer').select_option('administrative')
    expect(page).to_have_url(re.compile('compare=administrative'))
    page.reload()
    expect(page.locator('#edition')).to_have_value('edition')
    expect(page.locator('#comparison-layer')).to_have_value('administrative')
    expect(page.locator('#municipal-authority')).to_have_value('city')
    page.evaluate('location.hash = "city=stale&view=90,NaN,99"')
    expect(page.locator('#selection h2')).to_have_text('Explore Canada')
    expect(page.locator('#copy-link')).to_be_enabled()
    assert not requests
    page.locator('#cycling').check()
    expect(page.locator('#outdoor-status')).to_contain_text('Zoom in')
    assert not requests
    page.evaluate('map.setView([45.44, -75.67], 12, {animate:false})')
    expect(page.locator('.cycling-path')).to_have_count(1)
    expect(page.locator('.trail-path')).to_have_count(0)
    expect(page.locator('#outdoor-info')).to_contain_text('© OpenStreetMap contributors')
    original_path = page.locator('.cycling-path').element_handle()
    page.evaluate('map.panBy([5, 2], {animate:false})')
    expect(page.locator('#outdoor-status')).to_contain_text('Select a path')
    assert original_path.evaluate('node => node.isConnected')
    page.evaluate('map.setView([45.45, -75.67], 18, {animate:false})')
    expect(page.locator('#outdoor-status')).to_contain_text('No matching')
    page.evaluate('map.setView([45.44, -75.67], 12, {animate:false})')
    expect(page.locator('#outdoor-status')).to_contain_text('Select a path')
    page.locator('.cycling-path').click()
    expect(page.locator('.leaflet-popup-content')).to_have_text('Demo <Path> · Surface: fine gravel')
    page.locator('#trails').check()
    expect(page.locator('.trail-path')).to_have_count(1)
    assert len([path for path in requests if '/tiles/' in path]) == 1
    page.locator('#cycling').uncheck()
    expect(page.locator('.cycling-path')).to_have_count(0)
    expect(page.locator('.trail-path')).to_have_count(1)
    page.reload()
    expect(page.locator('.trail-path')).to_have_count(1)
    page.locator('#trails').uncheck()
    expect(page.locator('.trail-path')).to_have_count(0)
    expect(page.locator('#outdoor-info')).to_be_hidden()
    # A damaged tile must neither draw nor break the independent boundary layer.
    key = next(path for path in outdoors if '/tiles/' in path)
    original = outdoors[key]
    outdoors[key] = b'{}'
    page.locator('#cycling').check()
    expect(page.locator('#outdoor-retry')).to_be_visible()
    expect(page.locator('.cycling-path')).to_have_count(0)
    expect(page.locator('#map path[data-area-id]')).to_have_count(1)
    outdoors[key] = original
    page.locator('#outdoor-retry').click()
    expect(page.locator('.cycling-path')).to_have_count(1)
    page.evaluate('map.setView([45, -72], 12, {animate:false})')
    expect(page.locator('#outdoor-status')).to_contain_text('No matching')
    expect(page.locator('.cycling-path')).to_have_count(0)
    page.locator('#cycling').uncheck()
    outdoors['/outdoors/ca/current.json'] = encode({'version': 'invalid'})
    page.locator('#trails').check()
    expect(page.locator('#outdoor-status')).to_contain_text('unavailable')
    expect(page.locator('#map path[data-area-id]')).to_have_count(1)
    assert not errors, errors
    page.close()


if __name__ == '__main__':
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=os.environ.get('MAPS_CHROMIUM', '/usr/bin/chromium'))
        with ThreadingHTTPServer(('127.0.0.1', 0), Site) as server:
            Thread(target=server.serve_forever, daemon=True).start()
            try:
                check(browser, f'http://127.0.0.1:{server.server_port}')
            finally:
                server.shutdown()
        browser.close()
    print('Offline explorer checks passed.')
