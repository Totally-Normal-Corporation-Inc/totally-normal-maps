"""Small offline contracts. No internet, native engine or national fixture required."""
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import gzip
import hashlib
import io
from pathlib import Path
import tarfile
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import unittest

from fastapi.testclient import TestClient

from totally_normal_maps import routing as r, routing_api as api

PIN = "a" * 64
TOKEN = "t" * 48
HEADERS = {"Authorization": "Bearer " + TOKEN}
TRIP = {"origin": {"lat": 45.42, "lon": -75.7}, "destinations": [{"lat": 45.43, "lon": -75.72}]}


class RoutingTests(unittest.TestCase):
    def test_pin_before_decompression_and_no_overwrite(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            graph = b"synthetic graph"
            (root / "graph.tar.gz").write_bytes(gzip.compress(graph))
            (root / "outdoors.tar.gz").write_bytes(b"synthetic display")
            doc = dict(schema=r.SCHEMA, engine=r.ENGINE, display=PIN,
                       source_timestamp="2026-07-04T12:00:00Z", source_sha256=PIN, timezone_sha256=PIN,
                       graph={"bytes": len(graph), "sha256": hashlib.sha256(graph).hexdigest()},
                       attribution=r.CREDIT, probes_km={k: 1 for k in r.PROBES},
                       files={name: r.metadata(root / name) for name in r.ARCHIVES})
            body = r.encode(doc)
            (root / "manifest.json").write_bytes(body)
            target = root / "graph.tar"
            with self.assertRaises(ValueError):
                r.unpack_graph(root, PIN, target)
            self.assertFalse(target.exists())
            r.unpack_graph(root, r.sha(body), target)
            self.assertEqual(target.read_bytes(), graph)
            with self.assertRaises(FileExistsError):
                r.unpack_graph(root, r.sha(body), target)
            (root / "graph.tar.gz").write_bytes(b"broken")
            with self.assertRaises(ValueError):
                r.unpack_graph(root, r.sha(body), root / "bad")
            self.assertFalse((root / "bad").exists())

    def test_refuse_unlisted_files_escaping_the_display_archive(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "graph.tar.gz").write_bytes(b"graph")
            with tarfile.open(root / "outdoors.tar.gz", "w:gz") as tar:
                entry = tarfile.TarInfo("../../escaped")
                entry.size = 1
                tar.addfile(entry, io.BytesIO(b"x"))
            doc = dict(schema=r.SCHEMA, engine=r.ENGINE, display=PIN,
                       source_timestamp="2026-07-04T12:00:00Z", source_sha256=PIN, timezone_sha256=PIN,
                       graph={"bytes": 1, "sha256": PIN}, attribution=r.CREDIT,
                       probes_km={k: 1 for k in r.PROBES},
                       files={name: r.metadata(root / name) for name in r.ARCHIVES})
            body = r.encode(doc)
            (root / "manifest.json").write_bytes(body)
            with self.assertRaisesRegex(ValueError, "Unexpected outdoor archive"):
                r.unpack_display(root, r.sha(body), root / "display")
            self.assertEqual(list((root / "display").iterdir()), [])

    def test_strict_length_and_version(self):
        with TemporaryDirectory() as tmp:
            test = Path(tmp) / "file"
            test.write_bytes(b"data")
            with self.assertRaisesRegex(ValueError, "length"):
                r.check_archive(test, {"sha256": r.sha(b"data"), "bytes": 5})
        with self.assertRaises(ValueError):
            api.create_app(None, "latest", TOKEN)
        with self.assertRaises(ValueError):
            api.create_app(None, PIN, "short")

    def test_no_native_error_or_position_in_failure(self):
        class MissingPath(RuntimeError):
            code = 171

        def fail(_):
            raise MissingPath("Cannot route from -75.7")

        with TestClient(api.create_app(SimpleNamespace(route=fail), PIN, TOKEN)) as client:
            res = client.post("/route", json=TRIP, headers=HEADERS)
            self.assertEqual(res.status_code, 422)
            self.assertEqual(res.json(), {"error": "no_route"})

    def test_probe_requires_all_regions(self):
        with self.assertRaisesRegex(ValueError, "AB"):
            r.probe(SimpleNamespace(route=lambda _: {}))

    def test_english_french_and_limits(self):
        def route(opts):
            if opts.get("directions_type") == "none":
                self.assertEqual(opts["costing"], "pedestrian")
                self.assertEqual(opts["date_time"], {"type": 0})
                return {"trip": {"summary": {"length": 1, "time": 700}}}
            return opts

        engine = SimpleNamespace(route=route)
        with TestClient(api.create_app(engine, PIN, TOKEN)) as client:
            self.assertEqual(client.get("/readyz").json()["version"], PIN)
            self.assertEqual(client.post("/route", json=TRIP).status_code, 401)
            for path, opts, expected in [
                    ("/route", {"language": "fr", "depart_at": "2027-07-10T10:00"}, 200),
                    ("/matrix", {"mode": "pedestrian"}, 200),
                    ("/matrix", {"destinations": TRIP["destinations"] * 6}, 422),
                    ("/route", {"destinations": TRIP["destinations"] * 2}, 422),
                    ("/route", {"destinations": [{"lat": 49.28, "lon": -123.12}]}, 422),
                    ("/route", {"costing": "auto"}, 422),
                    ("/route", {"depart_at": "2027-02-30T00:00"}, 422),
                    ("/matrix", {"depart_at": "2027-02-30T00:00"}, 422),
                    ("/matrix", {"depart_at": "2027-07-10T10:00Z"}, 422),
                    ("/matrix", {"depart_at": "2027-07-10T25:01"}, 422),
                    ("/route", {"name": "x"*5000}, 413)]:
                response = client.post(path, json={**TRIP, **opts}, headers=HEADERS)
                self.assertEqual(response.status_code, expected)
                self.assertIn("no-store", response.headers["Cache-Control"])
                if expected != 200:
                    self.assertNotIn("-75.7", response.text)
                elif path == "/route":
                    self.assertEqual(response.json()["result"]["language"], "fr")
                else:
                    self.assertEqual(response.json()["result"]["sources_to_targets"][0][0]["time"], 700)

    def test_matrix_preserves_planned_departure_for_every_destination(self):
        class Closed(RuntimeError):
            code = 442

        calls = []
        def route(options):
            calls.append(options)
            if options["locations"][1]["lat"] == 45.44:
                raise Closed()
            return {"trip": {"summary": {"time": 320, "length": 1.2}}}

        depart = "2027-07-10T10:00"
        targets = [{"lat": lat, "lon": -75.71} for lat in (45.43, 45.44, 45.45, 45.46, 45.47)]
        with TestClient(api.create_app(SimpleNamespace(route=route), PIN, TOKEN)) as client:
            for mode in ("bicycle", "pedestrian"):
                calls.clear()
                body = {**TRIP, "mode": mode, "depart_at": depart, "destinations": targets}
                response = client.post("/matrix", json=body, headers=HEADERS).raise_for_status()
                cells, = response.json()["result"]["sources_to_targets"]
                self.assertEqual([c["to_index"] for c in cells], list(range(5)))
                self.assertEqual([c["time"] for c in cells], [320, None, 320, 320, 320])
                self.assertIsNone(cells[1]["distance"])
                self.assertEqual([q["locations"][1] for q in calls], targets)
                for query in calls:
                    self.assertEqual(query["costing"], mode)
                    self.assertEqual(query["directions_type"], "none")
                    self.assertEqual(query["date_time"], {"type": 1, "value": depart})

    def test_seasonal_gap_applies_to_nearby_and_only_that_destination(self):
        class Closed(RuntimeError):
            code = 442

        def route(opts):
            self.assertEqual(opts["date_time"], {"type": 0})
            self.assertEqual(opts["costing_options"]["bicycle"]["use_roads"], 0.1)
            if opts["locations"][1]["lat"] == 45.43:
                raise Closed()
            return {"trip": {"summary": {"time": 500, "length": 1.9}}}

        engine = SimpleNamespace(route=route)
        trip = api.Trip(**TRIP)
        trip.destinations.append(api.Point(lat=45.44, lon=-75.71))
        opts = api.build_request(trip, True)
        self.assertEqual(api.estimates(engine, opts, float("inf"))["sources_to_targets"][0],
                         [dict(to_index=0, time=None, distance=None), dict(to_index=1, time=500, distance=1.9)])
        with self.assertRaises(TimeoutError):
            api.estimates(engine, opts, 0)

    def test_street_runs_and_optional_trace(self):
        def edge(i, use):
            return dict(begin_shape_index=i, end_shape_index=i+1, length=.021, use=use)

        def trace(query):
            if query["encoded_polyline"] == "other":
                if query["shape_match"] == "edge_walk":
                    raise RuntimeError()
                return {"shape": "different", "edges": [edge(0, "road")]}
            return {"edges": [edge(0, "cycleway"), edge(1, "road"),
                              edge(2, "turn_channel"), edge(3, "path"), edge(4, "road")]}

        engine = SimpleNamespace(trace_attributes=trace)
        opts = api.build_request(api.Trip(**TRIP), False)
        self.assertEqual(api.street_sections(engine, "shape", opts),
                         [dict(begin=1, end=3, metres=42), dict(begin=4, end=5, metres=21)])
        self.assertIsNone(api.street_sections(engine, "other", opts))

    def test_reject_overload_while_readiness_works(self):
        started, release = Event(), Event()

        def slow(_):
            started.set()
            release.wait(4)
            return {}

        with TestClient(api.create_app(SimpleNamespace(route=slow), PIN, TOKEN)) as client:
            with ThreadPoolExecutor(max_workers=3) as pool:
                send = lambda: client.post("/route", json=TRIP, headers=HEADERS)
                first = pool.submit(send)
                try:
                    self.assertTrue(started.wait(2))
                    second = pool.submit(send)
                    self.assertEqual(client.get("/readyz").status_code, 200)
                    third = pool.submit(send)
                    done, _ = wait([second, third], timeout=2, return_when=FIRST_COMPLETED)
                    self.assertEqual([job.result().status_code for job in done], [503])
                finally:
                    release.set()
                self.assertEqual(first.result().status_code, 200)
