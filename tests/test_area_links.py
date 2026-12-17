from contextlib import redirect_stderr
from dataclasses import replace
import gzip
import hashlib
from io import BytesIO, StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from fastapi.testclient import TestClient

from totally_normal_maps.api import Settings, create_app
from totally_normal_maps.area_links import AreaLinks, LinkCatalogue, pages, valid_website
from totally_normal_maps.cover_batch import COMMONS, request_json
from totally_normal_maps.cover_sweep import main, run
from .api_fixture import make_release
from .test_cover_sweep import binding, municipality, results


def row(n):
    return AreaLinks(area_id=f"ca-csd-{2401001+n}", wikidata=f"Q{n+1}", websites=["https://city.ca"],
                     commons_categories=["Example"], osm_relations=["123"])


class LinkTests(unittest.TestCase):
    def test_discovery_no_photos_skips_ambiguous_historical_and_invalid(self):
        data = results(binding("2401001", "Q1", site={"value": "https://town.ca/fr"},
                               category={"value": "La Ville"}, relation={"value": "200"}),
                       binding("2401001", "Q1", site={"value": "https://town.ca"},
                               category={"value": "La Ville"}, relation={"value": "invalid"}),
                       binding("2401001", "Q1", site={"value": "http://user@town.ca/"}),
                       binding("2401002", "Q2"), binding("2401002", "Q3"),
                       binding("2401003", "Q4", end={}), binding("2401004", "Q5"))
        areas = [municipality(str(2401001+n)) for n in range(4)]
        fetch = Mock(return_value=data)
        with TemporaryDirectory() as tmp, redirect_stderr(StringIO()):
            root = Path(tmp)
            run(root, "release", areas, fetch, discover_only=True)
            links = (root / "area-links.json").read_bytes()
            first, second = json.loads(links)["items"]
            self.assertEqual(first, dict(area_id="ca-csd-2401001", wikidata="Q1",
                             websites=["https://town.ca", "https://town.ca/fr"],
                             commons_categories=["La Ville"], osm_relations=["200"]))
            self.assertEqual(second["wikidata"], "Q5")
            self.assertFalse(second["websites"])
            self.assertEqual(json.loads((root / "links-report.json").read_bytes())["rejected_values"], 2)
            run(root, "release", areas, fetch, resume=True, discover_only=True)
            fetch.assert_called_once()
            self.assertEqual(links, (root / "area-links.json").read_bytes())
            self.assertFalse((root / "candidates.json").exists())

    def test_catalogue_pagination_and_digest(self):
        items = [row(i) for i in range(201)]
        ids = {r.area_id for r in items}
        body = LinkCatalogue(dataset_version="release", items=items).model_dump_json().encode()
        digest = hashlib.sha256(body).hexdigest()
        result = pages(body, digest, "release", ids)
        self.assertEqual(list(result), [0, 200])
        self.assertEqual(json.loads(result[200][0])["items"], [row(200).model_dump()])
        self.assertNotEqual(result[0][1], result[200][1])
        for args in [(digest, "other", ids), ("0"*64, "release", ids), (digest, "release", set())]:
            with self.assertRaises(ValueError):
                pages(body, *args)
        for values in [[row(0), row(0)], [row(1), row(0)]]:
            body = LinkCatalogue(dataset_version="release", items=values).model_dump_json().encode()
            with self.assertRaises(ValueError):
                pages(body, hashlib.sha256(body).hexdigest(), "release", ids)

    def test_operator_discovery_from_locked_release_reuses_the_local_dataset(self):
        with TemporaryDirectory() as tmp, redirect_stderr(StringIO()):
            base = Path(tmp)
            _, release, version = make_release(tmp)
            source = base / "dataset.source.json"
            source.write_text(json.dumps({"manifest_sha256": version, "directory": "unused"}))
            cache = base / "cache"
            def unpack(lock, output):
                self.assertEqual(lock["manifest_sha256"], version)
                output.mkdir()
                release.rename(output / "dataset")
            args = ["cover_sweep", "--from-lock", str(cache), "--source", str(source),
                    "--output", str(base / "out"), "--contact", "https://example.org", "--discover-only"]
            data = results(binding("2401001", "Q1", site={"value": "https://town.ca"}))
            with patch("totally_normal_maps.distribution.read_lock", return_value={"manifest_sha256": version}), \
                 patch("totally_normal_maps.distribution.unpack_dataset", side_effect=unpack) as download, \
                 patch("totally_normal_maps.cover_sweep.request_json", return_value=data) as request:
                with patch("sys.argv", args):
                    main()
                with patch("sys.argv", [*args, "--resume"]):
                    main()
            request.assert_called_once()
            download.assert_called_once()
            self.assertEqual(json.loads((base / "out/links-report.json").read_bytes())["with_websites"], 1)

    def test_links_only(self):
        for value in ("javascript:alert(1)", "https://127.0.0.1/", "https://a.local",
                      "https://[::1]/", "ftp://city.ca", "https://a.ca:1234", "https://city.ca/\n"):
            self.assertFalse(valid_website(value))

    @patch("totally_normal_maps.cover_batch.time.sleep")
    @patch("totally_normal_maps.cover_batch.urlopen")
    def test_slow_api_and_pause(self, open_url, sleep):
        open_url.return_value = BytesIO(gzip.compress(b'{"ok":true}'))
        open_url.return_value.headers = {"Content-Encoding": "gzip"}
        with patch("totally_normal_maps.cover_batch.time.monotonic", side_effect=[2, 4]):
            request_json(COMMONS, "https://example.org")
        self.assertEqual(open_url.call_args.args[0].get_header("Accept-encoding"), "gzip")
        self.assertEqual(sleep.call_args.args, (5,))
        open_url.side_effect = HTTPError("test", 503, "overloaded", {}, None)
        with self.assertRaisesRegex(ValueError, "15 minutes"):
            request_json("query.wikidata.org", "https://example.org")
        self.assertEqual(open_url.call_count, 2)
        open_url.side_effect = HTTPError("test", 429, "slow", {"Retry-After": "3600"}, None)
        with self.assertRaisesRegex(ValueError, "3600"):
            request_json(COMMONS, "https://example.org")
        self.assertEqual(open_url.call_count, 3)

    def test_api_independent_release_auth_preconditions_and_failure_isolation(self):
        with TemporaryDirectory() as tmp:
            _, release, version = make_release(tmp)
            path = Path(tmp) / "links.json"
            body = LinkCatalogue(dataset_version=version, items=[row(0)]).model_dump_json().encode()
            path.write_bytes(body)
            digest = hashlib.sha256(body).hexdigest()
            key = "test-token-" + "a" * 36
            settings = Settings(dataset=release, manifest_sha256=version, mode="production", tokens={"test": key},
                                area_links=path, area_links_sha256=digest)
            route = "/v1/area-links"
            def client(config):
                return TestClient(create_app(config), base_url="http://localhost", client=("127.0.0.1", 12345))
            with client(settings) as c:
                self.assertEqual(c.get(route).status_code, 401)
                c.headers["Authorization"] = "Bearer " + key
                response = c.get(route + "?offset=0")
                self.assertEqual(response.json()["items"], [row(0).model_dump()])
                self.assertEqual(c.head(route).content, b"")
                self.assertEqual(c.get("/v1/cover-candidates").status_code, 404)
                c.headers["If-None-Match"] = response.headers["etag"]
                self.assertEqual(c.get(route).status_code, 304)
                self.assertEqual(c.get(route, headers={"If-Match": '"bad"'}).status_code, 412)
                for suffix in ("?offset=1", "?offset=0&offset=0", "?x=1"):
                    self.assertEqual(c.get(route + suffix).status_code, 422)
            with self.assertLogs("totally_normal_maps.api", level="ERROR"), client(replace(
                    settings, area_links_sha256="0"*64)) as c:
                c.headers["Authorization"] = "Bearer " + key
                self.assertEqual(c.get(route).status_code, 503)
                self.assertEqual(c.get("/v1/countries").status_code, 200)
