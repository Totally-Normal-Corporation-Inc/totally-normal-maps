"""Offline file, verify API and safe state-skipping regressions."""
from contextlib import closing
import gzip
import json
from pathlib import Path
import secrets
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
import shapely

from tests.test_us_pilot import fixture
from totally_normal_maps.api import Settings
from totally_normal_maps.catalogue import write_json
from us_maps import assignment_changes as changes, pilot
from us_maps.api import create_app
from us_maps.assignment import RULE_REVISION, write_answers


class AssignmentTests(unittest.TestCase):
    def start(self, *, gap=False):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        third = None if gap else shapely.box(-77.8, 37.12, -77.6, 37.19)
        lock = fixture(self.root, third_place=third, adjacent_state=True)
        self.enterContext(patch.object(pilot, "SOURCE_LOCK", lock))
        self.release = self.root / "release"
        self.version = pilot.build(self.root, self.release)
        token = secrets.token_urlsafe(32)
        app = create_app(Settings(dataset=self.release, manifest_sha256=self.version, tokens={"test": token},
                                  allowed_hosts=("testserver",)), root_path="/us")
        self.client = self.enterContext(TestClient(app))
        self.data = app.state.dataset
        self.client.headers.update({"Authorization": "Bearer " + token, "If-Match": f'"{self.version}"'})

    def pins(self):
        samples = [(" α\\一 ", -77, 37.4), ("rural", -77.9, 37.8), ("two places", -76, 37.4),
                   ("border", -75, 37.5), ("outside", -79, 37.5)]
        return [dict(id=uid, longitude=x, latitude=y) for uid, x, y in samples]

    def verify(self, points, **kwargs):
        return self.client.post("/us/v1/lookup/verify", json={"points": points}, **kwargs)

    def test_file_and_verify_agree_with_single_lookup(self):
        self.start()
        pins = self.pins()
        plain, compressed = self.root / "one", self.root / "two.gz"
        plain.write_text("\n".join(json.dumps(row) for row in pins[:3]) + "\n", encoding="utf-8")
        compressed.write_bytes(gzip.compress("\n".join(json.dumps(row) for row in pins[2:]).encode()))
        dest = self.root / "delivery"
        manifest = write_answers(self.data, [plain, compressed], dest)
        self.assertEqual(set(p.name for p in dest.iterdir()), {"answers.jsonl.gz", "manifest.json"})
        self.assertEqual(manifest, {"dataset_version": self.version, "assignment_rule_revision": RULE_REVISION,
                                    "rows": len(pins)})
        self.assertEqual(manifest, json.loads((dest / "manifest.json").read_bytes()))
        expected = [
            {"id": pins[0]["id"], "state": "us-state-51", "place": "us-place-5100001"},
            {"id": "rural", "state": "us-state-51", "place": None},
            {"id": "two places", "state": "us-state-51", "place": None},
            {"id": "border", "unresolved": "ambiguous_state"},
            {"id": "outside", "unresolved": "outside_pilot_coverage"},
        ]
        with gzip.open(dest / "answers.jsonl.gz", "rt", encoding="utf-8") as f:
            self.assertEqual([json.loads(line) for line in f], expected)
        for p, result in zip(pins, expected, strict=True):
            point = self.client.post("/us/v1/lookup", json={k: p[k] for k in ("latitude", "longitude")})
            if result.get("place"):
                self.assertEqual(self.client.get("/us/v1/areas/" + result["place"]).status_code, 200)
            if p["id"] == "outside":
                self.assertEqual((point.status_code, point.json()["reason"]), (409, "outside_pilot_coverage"))
            else:
                matches = point.raise_for_status().json()["matches"]
                if p["id"] == "border":
                    self.assertEqual(len(matches["state"]), 2)
                else:
                    self.assertEqual(matches["state"], [result["state"]])
                    self.assertEqual(result["place"], matches["place"][0] if len(matches["place"]) == 1 else None)
        response = self.verify([{**p, "state": "us-state-41", "place": None} for p in pins])
        self.assertEqual(response.raise_for_status().json(), dict(dataset_version=self.version, checked=5,
                                                                changed=expected, invalid=[]))
        same = [{**p, "state": r.get("state"), "place": r.get("place")} for p, r in zip(pins, expected, strict=True)]
        self.assertEqual(self.verify(same).json()["changed"], [])

    def test_file_failure_leaves_no_answers(self):
        self.start()
        pin = self.pins()[0]
        path = self.root / "pins"
        for bad in ({"latitude": 91}, {"id": 2}, {"longitude": -100, "latitude": 5}):
            path.write_text(json.dumps(pin) + "\n" + json.dumps({**pin, **bad}))
            output = self.root / "out"
            with self.assertRaisesRegex(ValueError, "input 1, line 2"):
                write_answers(self.data, [path], output)
            self.assertFalse(output.exists())

    def test_per_row_errors_limits_pins_and_concurrency(self):
        self.start(gap=True)
        good = dict(self.pins()[0], state="us-state-51", place=None)
        answer = self.verify([{}, None, {**good, "latitude": "xx"}, {**good, "id": "valid"},
                              {**good, "id": "double"}, {**good, "id": "double"}, {**good, "id": "a" * 65}]).json()
        self.assertEqual(answer["checked"], 1)
        self.assertEqual(answer["changed"], [{"id": "valid", "unresolved": "uncertain_place_geometry"}])
        self.assertEqual([i["index"] for i in answer["invalid"]], [0, 1, 2, 4, 5, 6])
        self.assertNotIn("id", answer["invalid"][0])
        self.assertEqual(answer["invalid"][2], dict(id=good["id"], index=2, reason="invalid_point"))
        point = self.client.post("/us/v1/lookup", json={"latitude": good["latitude"], "longitude": good["longitude"]})
        self.assertEqual((point.status_code, point.json()["reason"]), (409, "uncertain_place_geometry"))
        rows = [{**good, "id": str(i)} for i in range(100)]
        self.assertEqual(self.verify(rows).json()["checked"], 100)
        for bad in ([], rows + [good]):
            self.assertEqual(self.verify(bad).status_code, 422)
        self.assertTrue(self.data.verify_slot.acquire(blocking=False))
        try:
            busy = self.verify([good])
            self.assertEqual((busy.status_code, busy.headers["Retry-After"]), (429, "1"))
        finally:
            self.data.verify_slot.release()
        self.assertEqual(self.verify([good], headers={"If-Match": '"stale"'}).status_code, 412)
        del self.client.headers["If-Match"]
        self.assertEqual(self.verify([good]).status_code, 428)
        del self.client.headers["Authorization"]
        self.assertEqual(self.verify([good]).status_code, 401)

    def test_release_comparison_uses_sealed_previous_inputs(self):
        self.start()
        record = changes.baseline(self.release, self.version)
        report = self.root / "baselines.json"
        lock = self.root / "selection.json"
        write_json(lock, {"previous": {"manifest_sha256": self.version}, "current": {"manifest_sha256": "next"}})
        write_json(report, [record])
        self.enterContext(patch.object(changes, "LOCK", lock))
        self.enterContext(patch.object(changes, "BASELINES", report))
        with closing(sqlite3.connect(":memory:")) as db, pilot.open_readonly(self.release / "catalogue.sqlite3") as ro:
            ro.backup(db)
            self.assertEqual(changes.comparison(db, "next"), (self.version, []))
            db.execute("UPDATE areas SET name='New name'")
            self.assertEqual(changes.comparison(db, "next"), (self.version, []))
            db.execute("DELETE FROM areas WHERE id='us-place-5100001'")
            self.assertEqual(changes.comparison(db, "next")[1], ["us-state-51"])
            db.execute("UPDATE areas SET unavailable_reason='missing_geometry',assignment_wkb=NULL WHERE id='us-place-2400001'")
            self.assertEqual(changes.comparison(db, "next")[1], ["us-state-24","us-state-51"])
            self.assertEqual(changes.comparison(db, "other"), (None, None))
            with patch.object(changes, "RULE_REVISION", "new-rule"):
                self.assertEqual(changes.comparison(db, "next"), (self.version, None))
            write_json(report, [{**record, "states": {}}])
            with self.assertLogs(changes.__name__, level="WARNING"):
                self.assertEqual(changes.comparison(db, "next"), (self.version, None))
            report.unlink()
            self.assertEqual(changes.comparison(db, "next"), (self.version, None))
        old = record["states"]
        moved = {**old, "us-state-51": {**old["us-state-51"], "shape_sha256": "moved"}}
        self.assertEqual(changes.changed_states(old, moved), ["us-state-24", "us-state-51"])
        summary = self.client.get("/us/v1/datasets/current/summary").json()
        self.assertIsNone(summary["previous_version"])
        self.assertIsNone(summary["changed_states"])
        self.assertEqual(summary["operations"]["lookup_verify"], 1)
