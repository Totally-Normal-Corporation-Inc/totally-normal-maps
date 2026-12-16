from contextlib import redirect_stderr
from io import BytesIO, StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from totally_normal_maps.cover_batch import COMMONS, WIKIDATA, Snapshot, TooLarge, file_batch, request_json
from totally_normal_maps.cover_sweep import current_areas, direct_changes, inventory, run
from .test_cover_candidates import claim, fetch


def municipality(code):
    return dict(id="ca-csd-" + code, name="Example", province="QC", kind="V", population=None)


def binding(code, item, **extra):
    return dict(code={"value": code}, item={"value": "http://www.wikidata.org/entity/" + item}, **extra)


def results(*rows):
    return {"results": {"bindings": list(rows)}}


class SweepTests(unittest.TestCase):
    def test_current_only(self):
        row = dict(id="ca-csd-2412345", name="Example", level="municipality", province_id="ca-qc", source_type="V")
        data = SimpleNamespace(areas={"a": row, "b": dict(row, lifecycle_status="superseded"),
                                      "c": dict(row, level="region")}, populations={})
        self.assertEqual(list(current_areas(data)), [municipality("2412345")])

    def test_only_documented_one_to_one_code_changes(self):
        current = {"2412345": municipality("2412345")}
        change = {"Gaining CSDuid": "2412345", "Losing CSDuid": "2400001",
                  "Gaining CSD Change Code": "7", "Gaining CSD Change Code Description": "SGC code change",
                  "Gaining CSDname": "Example", "Gaining CSDtype": "V"}
        annex = {**change, "Gaining CSD Change Code": "5"}
        self.assertEqual(direct_changes(current, [annex, change]), {"2412345": "2400001"})
        for bad in ([change, change], [{**change, "Gaining CSDname": "Different"}],
                    [{**change, "Losing CSDuid": "2412345"}]):
            with self.assertRaises(ValueError):
                direct_changes(current, bad)

    def test_match_in_both_directions_and_preserve_gaps(self):
        areas = [municipality(str(n)) for n in range(2400001, 2400010)]
        areas.append(dict(municipality("0"), id="ca-qc-mun-12345"))
        data = results(binding("2400001", "Q1", photo={}), binding("2400001", "Q1", banner={}),
                       binding("2400002", "Q2"), binding("2400002", "Q3"),
                       binding("2400003", "Q4"), binding("2400004", "Q4"),
                       binding("2400005", "Q5", end={}), binding("2400006", "Q6", dissolved={}),
                       binding("2411111", "Q7", photo={}), binding("2400009", "Q9"),
                       binding("2422222", "Q10"))
        evidence = "https://example.org/change"
        records = list(inventory(areas, data, {"2400007": "2411111", "2400009": "2422222"}, evidence))
        self.assertEqual([r["status"] for r in records], [
            "exact", "ambiguous", "ambiguous", "ambiguous", "historical", "historical",
            "renumbered", "unmatched", "exact", "special_id"])
        self.assertEqual(records[0]["media"], ["banner", "photo"])
        self.assertEqual(records[6]["identity"]["former_code"], "2411111")
        self.assertEqual(records[6]["identity"]["evidence"], evidence)
        self.assertEqual(records[8]["identity"]["item"], "Q9")
        self.assertNotIn("former_code", records[8]["identity"])
        with self.assertRaises(ValueError):
            list(inventory(areas, results(), {}, None))

    def test_files_resolve_redirects_not_response_order(self):
        query = dict(pages=[{"title": "File:Other.png"}, {"title": "File:Here.jpg"}],
                     normalized=[{"from": "File:Old_name.jpg", "to": "File:Old name.jpg"}],
                     redirects=[{"from": "File:Old name.jpg", "to": "File:Here.jpg"}])
        response = Mock(return_value={"query": query})
        pages = dict(file_batch(response, ["File:Old_name.jpg", "File:Other.png"]))
        fields = response.call_args.kwargs["iiextmetadatafilter"].split("|")
        self.assertTrue({"License", "LicenseShortName", "LicenseUrl", "UsageTerms", "Restrictions"} <= set(fields))
        self.assertEqual(pages["File:Old_name.jpg"]["query"]["pages"], [{"title": "File:Here.jpg"}])
        with self.assertRaises(ValueError):
            list(file_batch(response, ["File:Absent.jpg"]))

    def test_oversize_batch_is_split(self):
        def ask(host, **params):
            if "|" in params["titles"]:
                raise TooLarge()
            return {"query": {"pages": [{"title": params["titles"], "missing": True}]}}
        with TemporaryDirectory() as tmp, redirect_stderr(StringIO()):
            cache = Snapshot(Path(tmp), Mock(side_effect=ask))
            cache.fill(file_batch, ["File:X.jpg", "File:Y.jpg", "File:X.jpg"])
            self.assertEqual(cache.fetch.call_count, 3)
            self.assertTrue(cache(COMMONS, titles="File:X.jpg")["query"]["pages"][0]["missing"])

    @patch("totally_normal_maps.cover_batch.time.sleep")
    @patch("totally_normal_maps.cover_batch.urlopen")
    def test_backoff(self, open_url, sleep):
        open_url.side_effect = [HTTPError("test", 429, "slow", {"Retry-After": "12"}, None),
                                BytesIO(b'{"error":{"code":"maxlag"}}'), BytesIO(b'{"ok":true}')]
        with redirect_stderr(StringIO()):
            self.assertEqual(request_json(COMMONS, "https://example.org"), {"ok": True})
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [1, 12, 1, 10, 1])

    def test_failed_run_resumes_and_rechecks_identifiers(self):
        areas = [municipality("2412345"), municipality("2412346")]
        def ask(host, **params):
            if host == WIKIDATA:
                return {"entities": {"Q42": {"id": "Q42", "claims": {
                    "P3012": [claim("2412345")], "P18": [claim("Sky,_Town.jpg")]}}}}
            if host == COMMONS:
                raise OSError("offline")
            return results(binding("2412345", "Q42", photo={}), binding("2412346", "Q43"))
        with TemporaryDirectory() as tmp, redirect_stderr(StringIO()):
            root = Path(tmp)
            with self.assertRaises(OSError):
                run(root, "version", areas, ask)
            self.assertFalse((root / "candidates.json").exists())
            with self.assertRaises(ValueError):
                run(root, "other", areas, ask, resume=True)
            def resume(host, **params):
                self.assertEqual(host, COMMONS)
                page = fetch(host, **params)["query"]["pages"][0]
                return {"query": {"pages": [dict(page, title=params["titles"])]}}
            run(root, "version", areas, resume, resume=True)
            stats = json.loads((root / "coverage.json").read_bytes())["coverage"]["CA"]
            self.assertEqual(stats, dict(areas=2, matched=2, covered=1, queried=1, candidates=1, skipped_files=0))
            body = (root / "candidates.json").read_bytes()
            run(root, "version", areas, Mock(side_effect=AssertionError), resume=True)
            self.assertEqual((root / "candidates.json").read_bytes(), body)
            with self.assertRaises(ValueError):
                run(root, "version", areas, ask)
            (root / "discovery.json").write_text("{}")
            with self.assertRaises(ValueError):
                run(root, "version", areas, ask, resume=True)

    def test_ended_or_dissolved_identity_cannot_fetch_a_photo(self):
        row = dict(item="Q42", property="P3012", code="2412345", area_id="ca-csd-2412345")
        for claims in ({"P3012": [dict(claim("2412345"), qualifiers={"P582": [{}]})]},
                       {"P3012": [claim("2412345")], "P576": [claim("old")]}):
            with TemporaryDirectory() as tmp:
                request = Mock(return_value={"entities": {"Q42": {"id": "Q42", "claims": claims}}})
                with self.assertRaises(ValueError), redirect_stderr(StringIO()):
                    Snapshot(Path(tmp), request).prepare([row])
                request.assert_called_once()
