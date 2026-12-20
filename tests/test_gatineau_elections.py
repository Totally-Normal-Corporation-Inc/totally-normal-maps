import unittest

from shapely import box

from totally_normal_maps.catalogue import CatalogueError
from tools.check_gatineau_elections import check_neighbours


class DistrictEdges(unittest.TestCase):
    def test_shared_edge_and_point_contact(self):
        wards = {'a': box(-76, 45, -75, 46), 'b': box(-75, 45, -74, 46),
                 'c': box(-75, 46, -74, 47)}
        self.assertEqual(check_neighbours(wards), (2, 0.0))

    def test_overlaps_and_empty_sources_fail(self):
        for other in (box(-75.1, 45, -74, 46), None, box(-74, 45, -73, 46)):
            with self.assertRaises(CatalogueError):
                check_neighbours({'a': box(-76, 45, -75, 46), 'b': other})
