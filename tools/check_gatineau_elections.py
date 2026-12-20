"""Local, read-only check of the three publisher files. Never approves a ward edition."""
import argparse
from itertools import combinations
import json
from pathlib import Path

from pyproj import Transformer
from shapely import Point, get_parts, union_all
from shapely.ops import transform

from totally_normal_maps.catalogue import CatalogueError, ROOT, read_json
from totally_normal_maps.electoral import read_source
from totally_normal_maps.municipal_elections import district_rows, read_source as read_wards


def check_neighbours(wards):
    for code, shape in wards.items():
        if shape is None or shape.is_empty or not shape.is_valid:
            raise CatalogueError(f'Unusable ward geometry: {code}')
    projected = Transformer.from_crs(4326, 3347, always_xy=True).transform
    edges = 0
    max_overlap = 0.0
    for (left, a), (right, b) in combinations(wards.items(), 2):
        # Same 1 m² reporting threshold as the electoral inventory. Keep
        # sub-metre slivers in the report and never modify the source.
        overlap = transform(projected, a.intersection(b)).area
        max_overlap = max(overlap, max_overlap)
        if overlap > 1:
            raise CatalogueError(f'Overlapping wards: {left}, {right}')
        common = a.boundary.intersection(b.boundary)
        if common.length:
            line = max(get_parts(common), key=lambda g: g.length)
            start, end = max(zip(line.coords, list(line.coords)[1:]),
                             key=lambda pair: Point(pair[0]).distance(Point(pair[1])))
            point = Point((start[0] + end[0]) / 2, (start[1] + end[1]) / 2)
            dx, dy = (end[1] - start[1]) / 100, (start[0] - end[0]) / 100
            probes = [Point(point.x + sign * dx, point.y + sign * dy) for sign in (-1, 1)]
            if {(a.contains(p), b.contains(p)) for p in probes} != {(True, False), (False, True)}:
                raise CatalogueError(f'Cannot distinguish both sides of {left}, {right}')
            # Floating-point interpolation may be a fraction off a segment.
            if max(a.distance(point), b.distance(point)) > 1e-10:
                raise CatalogueError('Shared edge cannot be reproduced.')
            edges += 1
    if not edges:
        raise CatalogueError('Expected shared district boundaries.')
    return edges, max_overlap


def check(ward_path, provincial, federal):
    municipal = read_json(ROOT / 'municipal-elections-2026-09.json')
    other = read_json(ROOT / 'electoral-2026-09.json')
    choices = [e for e in municipal['editions'] if e['authority_id'] == 'ca-csd-2481017'
               and e['default'] and e['scheme'] == 'council-wards']
    if len(choices) != 1:
        raise CatalogueError('Expected one default Gatineau ward edition.')
    edition = choices[0]
    source = municipal['sources'][edition['sources'][0]]
    rows = district_rows(read_wards(ward_path, source), source, edition)
    wards = {}
    for raw, code, name, full, issue, _ in rows:
        if issue or code != raw or not name:
            raise CatalogueError(f'Review required for ward {code}')
        wards[code] = full
    if set(wards) != {str(i) for i in range(1, 20)}:
        raise CatalogueError('The 2025 Gatineau ward numbers changed.')
    edges, overlap = check_neighbours(wards)
    city = union_all(list(wards.values()))
    report = {'municipal_edition': edition['id'], 'status': edition['status'],
              'wards': len(wards), 'neighbour_pairs': edges, 'max_overlap_m2': overlap, 'layers': {}}
    for key, path, expected in [('qc', provincial, {'651', '657', '661', '667', '669'}),
                                ('fed', federal, {'24005', '24025', '24028', '24057'})]:
        entries = read_source(path, other['sources'][key])
        # Political water boundaries differ. Do not assign a neighbouring
        # province's seats just because their polygons intersect the shoreline.
        districts = {r.code: r.geometry for r in entries if r.province == '24' and
                     r.geometry is not None and r.geometry.intersection(city).area > 0}
        if set(districts) != expected:
            raise CatalogueError(f'Review the {key} district inventory.')
        interior = 0
        for code, shape in wards.items():
            point = shape.representative_point()
            if not shape.contains(point) or sum(g.covers(point) for g in districts.values()) != 1:
                raise CatalogueError(f'Expected one {key} match inside district {code}')
            interior += 1
        report['layers'][key] = {'district_codes': sorted(districts), 'interior_points': interior}
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ('wards', 'provincial', 'federal'):
        parser.add_argument('--' + arg, required=True, type=Path)
    args = parser.parse_args()
    print(json.dumps(check(args.wards, args.provincial, args.federal), indent=2))
