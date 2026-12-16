from contextlib import redirect_stderr
from functools import partial
import hashlib
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from totally_normal_maps.cover_candidates import collect, export, references, review, validate_identities
from totally_normal_maps.cover_catalogue import CoverCatalogue, commons_url, load_catalogue

ROW = dict(item="Q42", area_id="xx-city-001", property="P123", code="001")
SOURCE = "https://commons.wikimedia.org/wiki/File:Sky,_Town.jpg"
IMAGE = "https://upload.wikimedia.org/wikipedia/commons/a/ab/Sky%2C_Town.jpg"
TRACKING = "?utm_source=commons.wikimedia.org&utm_campaign=imageinfo&utm_content=original"


def claim(value):
    return {"mainsnak": {"datavalue": {"value": value}}}


def fetch(host, *, identity=ROW, **params):
    if host == "www.wikidata.org":
        claims = {identity["property"]: [claim(identity["code"])], "P948": [claim("Sky,_Town.jpg")],
                  "P18": [claim("Sky,_Town.jpg"), claim("Town.png"), claim("Town.svg"),
                          dict(claim("Old.jpg"), rank="deprecated")]}
        return {"entities": {"Q42": {"id": "Q42", "claims": claims}}}
    assert host == "commons.wikimedia.org"
    image = dict(descriptionurl=SOURCE + TRACKING, url=IMAGE + TRACKING, width=1280, height=600,
                 extmetadata={"Artist": {"value": "<a>A &amp; B</a>"},
                              "LicenseUrl": {"value": "http://creativecommons.org/licenses/by/4.0/"}})
    if params["titles"] == "File:Town.png":
        image.update(descriptionurl=SOURCE.replace("Sky,_Town.jpg", "Town.png"),
                     url=IMAGE.replace("Sky%2C_Town.jpg", "Town.png"), extmetadata={})
    return {"query": {"pages": [{"imageinfo": [image]}]}}


def catalogue(row=ROW):
    items = list(collect([row], partial(fetch, identity=row)))
    return CoverCatalogue(schema="area-cover-candidates.v1", items=items)


class CoverTests(unittest.TestCase):
    def test_identity_precedes_photography(self):
        for rows in ([], [ROW, ROW], [dict(ROW, code=1)], [dict(ROW, property="xyz")], [dict(ROW, item="Q0")]):
            request = Mock()
            with self.assertRaises(ValueError):
                list(collect(rows, request))
            request.assert_not_called()
        for wrong in ({}, {"P123": [claim("1")]}, {"P123": [dict(claim("001"), rank="deprecated")]}):
            with self.assertRaisesRegex(ValueError, "identity mismatch"):
                list(references(ROW, {"id": "Q42", "claims": wrong}))

    def test_portable_metadata_no_duplicates(self):
        request = Mock(side_effect=fetch)
        items = list(collect([ROW], request))
        self.assertEqual(request.call_count, 3)
        self.assertEqual([i["property"] for i in items], ["P948", "P18"])
        self.assertEqual(items[0]["area_id"], "xx-city-001")
        self.assertEqual(items[0]["credit"], "A & B")
        self.assertEqual(items[0]["source"], SOURCE)
        self.assertEqual(items[0]["image"], IMAGE)
        self.assertEqual(items[0]["license_url"], "https://creativecommons.org/licenses/by/4.0/")
        self.assertEqual(items[1]["license"], "")
        self.assertEqual(items[1]["credit"], "")

    def test_redirects_to_same_file_keep_banner_first(self):
        def redirected(host, **params):
            if host == "www.wikidata.org":
                return fetch(host, **params)
            data = fetch(host, titles="File:Sky,_Town.jpg")
            if params["titles"] == "File:Town.png":
                data["query"]["pages"][0]["imageinfo"][0]["descriptionurl"] = SOURCE
            return data
        self.assertEqual([i["property"] for i in collect([ROW], redirected)], ["P948"])

    def test_only_known_tracking_can_be_removed(self):
        self.assertEqual(commons_url(IMAGE, original=True), IMAGE)
        for bad in (IMAGE + "?token=secret", IMAGE + TRACKING + "&width=32", IMAGE + "#fragment",
                    IMAGE.replace("https:", "http:"), IMAGE.replace(".org", ".org.example.com"),
                    IMAGE.replace(".org", ".org:443"), IMAGE.replace("upload", "other@upload"),
                    IMAGE.replace("Sky", "%2e%2e%2fSky"), IMAGE.replace("Sky", "S\nky"),
                    IMAGE.replace("Sky", "%00Sky"), IMAGE.replace("/commons/", "/en/"), SOURCE):
            with self.subTest(url=bad), self.assertRaises(ValueError):
                commons_url(bad, original=True)

    def test_no_invalid_snapshot_can_be_served(self):
        payload = json.loads(catalogue().encode())
        for field, value in (("source", SOURCE + TRACKING), ("image", IMAGE.replace("Sky", "Different")),
                             ("width", 0), ("height", True), ("license_url", "javascript:alert(1)"),
                             ("private", "extra")):
            with self.subTest(field=field), self.assertRaises(ValueError):
                CoverCatalogue(schema=payload["schema"], items=[dict(payload["items"][0], **{field: value})])
        with self.assertRaises(ValueError):
            CoverCatalogue(schema=payload["schema"], items=payload["items"] * 2)

    def test_atomic_refresh_and_verified_loading(self):
        with tempfile.TemporaryDirectory() as folder, redirect_stderr(StringIO()):
            path = Path(folder) / "covers.json"
            export([ROW], fetch, path)
            body = path.read_bytes()
            digest = hashlib.sha256(body).hexdigest()
            self.assertEqual(load_catalogue(path, digest, {ROW["area_id"]}), (body, f'"{digest}"'))
            with self.assertRaises(ValueError):
                load_catalogue(path, digest, {"other-city"})
            with self.assertRaises(ValueError):
                load_catalogue(path, "0" * 64, {ROW["area_id"]})
            with patch("totally_normal_maps.cover_catalogue.MAX_CATALOGUE_BYTES", 10):
                with self.assertRaises(ValueError):
                    load_catalogue(path, digest, {ROW["area_id"]})
                with self.assertRaises(ValueError):
                    export([ROW], fetch, path)
            with self.assertRaises(ValueError):
                export([ROW, dict(ROW, area_id="another", code="002")], fetch, path)
            with patch.object(Path, "replace", side_effect=OSError("failed rename")), self.assertRaises(OSError):
                export([ROW], fetch, path)
            self.assertEqual(path.read_bytes(), body)
            self.assertEqual(list(path.parent.iterdir()), [path])

    def test_us_uses_only_the_official_optional_separator(self):
        row = dict(ROW, area_id="us-place-0203000", property="P774", code="0203000")
        entity = {"id": row["item"], "claims": {"P774": [claim("02-03000")], "P18": [claim("A.jpg")]}}
        self.assertEqual(list(references(row, entity)), [("A.jpg", "P18")])
        for code in ("2-03000", "02 03000", "02-03001", "020-3000", 203000):
            entity["claims"]["P774"] = [claim(code)]
            with self.assertRaises(ValueError):
                list(references(row, entity))
        with self.assertRaises(ValueError):
            list(collect([dict(row, code="02-03001")], Mock()))
        with self.assertRaises(ValueError):
            list(references(dict(row, property="P123"), {"id": "Q42", "claims": {"P123": [claim("02-03000")]}}))

    def test_primary_identifiers_cannot_cross_country_namespaces(self):
        for area, prop, code in (("ca-csd-2481017", "P774", "2481017"),
                                 ("us-place-0203000", "P3012", "0203000"),
                                 ("ca-csd-123", "P3012", "123")):
            request = Mock()
            with self.subTest(area=area), self.assertRaises(ValueError):
                list(collect([dict(ROW, area_id=area, property=prop, code=code)], request))
            request.assert_not_called()
        # Existing US formatting and other countries' authority codes remain valid.
        validate_identities([dict(ROW, area_id="us-place-0203000", property="P774", code="02-03000"),
                             dict(ROW, area_id="ca-csd-2481017", property="P3012", code="2481017"), ROW])

    def test_review_flags_unrecognized_versions_and_unverified_credits(self):
        photo = catalogue().items[0]
        for version in ("1.5", "3.5", "4.5"):
            with self.subTest(version=version):
                item = photo.model_copy(update={"license": "CC BY " + version,
                                                "license_url": f"https://creativecommons.org/licenses/by/{version}/"})
                self.assertIn("check_license", review(item, 1024, (780, 420))["flags"])
        for credit in ("Anonymous", "Unidentified", "N/A"):
            with self.subTest(credit=credit):
                item = photo.model_copy(update={"credit": credit})
                self.assertIn("check_credit", review(item, 1024, (780, 420))["flags"])
        for version in ("1.0", "2.0", "2.5", "3.0", "4.0"):
            item = photo.model_copy(update={"license": "CC BY-SA " + version,
                                            "license_url": f"https://creativecommons.org/licenses/by-sa/{version}/"})
            self.assertEqual(review(item, 1024, (780, 420))["flags"], [])

    def test_former_code_requires_evidence_and_preserves_current_id(self):
        row = dict(ROW, code="009", former_code="001", area_id="xx-city-009")
        with self.assertRaises(ValueError):
            list(collect([row], Mock()))
        log = []
        photos = list(collect([dict(row, evidence="https://example.org/changes")], fetch, reports=log))
        self.assertEqual(photos[0]["area_id"], "xx-city-009")
        self.assertEqual(log[0]["former_code"], "001")
        with self.assertRaises(ValueError):
            list(collect([dict(row, evidence="https://example.org/changes", former_code="008")], fetch))

    def test_explicit_fallback_only_for_a_verified_area_without_a_photo(self):
        def missing(host, **params):
            if params.get("ids") == "Q99":
                return {"entities": {"Q99": {"id": "Q99", "claims": {"P123": [claim("002")]}}}}
            return fetch(host, **params)
        empty = dict(ROW, item="Q99", code="002")
        fallback = dict(item="Q42", property="P123", code="001", reason="Reviewed alternate")
        self.assertEqual(list(collect([empty], missing)), [])
        log = []
        linked = dict(empty, fallback=fallback)
        items = list(collect([linked], missing, reports=log))
        self.assertEqual((items[0]["area_id"], items[0]["item"]), (ROW["area_id"], "Q42"))
        self.assertEqual(log[0]["fallback"], fallback)
        self.assertIsNone(log[0]["suggested"])
        with self.assertRaises(ValueError):
            list(collect([dict(linked, code="003")], missing))
        with self.assertRaises(ValueError):
            list(collect([dict(linked, fallback=dict(fallback, code="004"))], missing))
        with self.assertRaises(ValueError):
            list(collect([dict(linked, fallback=dict(fallback, reason=""))], missing))

    def test_isolate_unsafe_photo_but_keep_other_photos_and_report(self):
        def broken(host, **params):
            result = fetch(host, **params)
            if params.get("titles") == "File:Town.png":
                image = result["query"]["pages"][0]["imageinfo"][0]
                image["extmetadata"]["LicenseUrl"] = {"value": "http://example.org/terms"}
            return result
        with tempfile.TemporaryDirectory() as directory, redirect_stderr(StringIO()):
            target = Path(directory) / "covers.json"
            report = target.with_name("review.json")
            export([ROW], broken, target, report=report)
            self.assertEqual(len(json.loads(target.read_bytes())["items"]), 1)
            audit = json.loads(report.read_bytes())
            self.assertEqual(audit["catalogue_sha256"], hashlib.sha256(target.read_bytes()).hexdigest())
            self.assertEqual(audit["areas"][0]["skipped"], [{"file": "Town.png", "reason": "invalid_metadata"}])
            previous = target.read_bytes()
            with self.assertRaises(OSError):
                export([ROW], Mock(side_effect=OSError("network unavailable")), target, report=report)
            self.assertEqual(previous, target.read_bytes())
            with self.assertRaises(ValueError):
                export([ROW], fetch, target, report=target)

    def collect_with_terms(self, terms):
        def custom(host, **params):
            data = fetch(host, **params)
            if params.get("titles") == "File:Town.png":
                image = data["query"]["pages"][0]["imageinfo"][0]
                if terms is None:
                    del image["extmetadata"]
                else:
                    image["extmetadata"] = {key: {"value": v} for key, v in terms.items()}
            return data
        reports = []
        items = list(collect([ROW], custom, reports=reports))
        return items, reports[0]

    def test_only_explicit_noncommercial_terms_skip_file(self):
        for field, term in (
            ("LicenseShortName", "CC BY-NC-SA 4.0"),
            ("LicenseShortName", "CC BY NC ND 3.0"),
            ("LicenseShortName", "NC"),
            ("License", "cc-by-nc-2.5-ca"),
            ("LicenseUrl", "https://creativecommons.org/licenses/by%2Dnc-nd/4.0/"),
            ("UsageTerms", "Creative Commons Attribution-NonCommercial-ShareAlike 4.0"),
            ("UsageTerms", "For non–commercial use only."),
            ("Restrictions", "Commercial use is not permitted"),
            ("Restrictions", "Pas d’utilisation commerciale"),
            ("Restrictions", "No commercial use"),
        ):
            with self.subTest(term=term):
                items, report = self.collect_with_terms({field: term})
                self.assertEqual([i["source"] for i in items], [SOURCE])
                self.assertEqual(report["skipped"], [dict(file="Town.png", reason="noncommercial",
                                                           field=field, value=term)])

    def test_keep_unfamiliar_missing_and_regional_licences(self):
        for label in ("Public domain", "CC BY-SA 2.5 ca", "Copyrighted free use", "Unknown", "", "CC BY-ND 4.0"):
            with self.subTest(label=label):
                items, report = self.collect_with_terms({
                    "LicenseShortName": label, "Artist": "Artist in NC",
                    "Restrictions": "insignia", "Credit": "No commercial use"})
                self.assertEqual(items[1]["license"], label)
                self.assertEqual(items[1]["credit"], "Artist in NC")
                self.assertEqual(report["skipped"], [])
                self.assertEqual(report["candidates"][1]["rights"]["Restrictions"], "insignia")
        for terms, expected in ((None, ""), ({"License": "custom"}, "custom"),
                                ({"UsageTerms": "Commercial and non-commercial use permitted"},
                                 "Commercial and non-commercial use permitted")):
            items, report = self.collect_with_terms(terms)
            self.assertEqual(items[1]["license"], expected)
            self.assertEqual(items[1]["license_url"], "")
            self.assertEqual(report["skipped"], [])

    def test_legacy_license_links_stay_separate_from_approval(self):
        for url, secure in [
            ("http://www.gnu.org/copyleft/fdl.html", "https://www.gnu.org/copyleft/fdl.html"),
            ("http://artlibre.org/licence/lal/en", "https://artlibre.org/licence/lal/en/"),
        ]:
            def legacy(host, **params):
                result = fetch(host, **params)
                if host == "commons.wikimedia.org":
                    meta = result["query"]["pages"][0]["imageinfo"][0]["extmetadata"]
                    meta.update(LicenseUrl={"value": url}, LicenseShortName={"value": "GFDL"})
                return result
            reports = []
            items = list(collect([ROW], legacy, reports=reports))
            self.assertEqual(items[0]["license_url"], secure)
            self.assertIn("check_license", reports[0]["candidates"][0]["flags"])

    def test_phone_fit_priority_and_target_pixels(self):
        def landscape(host, **params):
            result = fetch(host, **params)
            if host == "commons.wikimedia.org":
                image = result["query"]["pages"][0]["imageinfo"][0]
                image["extmetadata"].update(Artist={"value": "A"}, LicenseShortName={"value": "CC BY 4.0"},
                                            LicenseUrl={"value": "https://creativecommons.org/licenses/by/4.0/"})
                if params.get("titles") != "File:Town.png":
                    image.update(width=2100, height=300, size=29000000)
            return result
        reports = []
        items = list(collect([ROW], landscape, reports=reports))
        self.assertEqual([i["property"] for i in items], ["P18", "P948"])
        self.assertEqual(reports[0]["suggested"], items[0]["source"])
        banner = reports[0]["candidates"][1]
        self.assertEqual(banner["retained_percent"], 26.5)
        self.assertCountEqual(banner["flags"], ["low_resolution", "heavy_crop", "large_original"])
        reports = []
        list(collect([ROW], landscape, reports=reports, size=(3000, 1500)))
        self.assertIsNone(reports[0]["suggested"])

    def test_mismatched_license_link_is_never_suggested(self):
        def mixed(host, **params):
            result = fetch(host, **params)
            if host == "commons.wikimedia.org":
                meta = result["query"]["pages"][0]["imageinfo"][0]["extmetadata"]
                meta.update(Artist={"value": "A"}, LicenseShortName={"value": "CC BY 4.0"},
                            LicenseUrl={"value": "https://creativecommons.org/licenses/by-sa/4.0/"})
            return result
        reports = []
        list(collect([ROW], mixed, reports=reports))
        self.assertIsNone(reports[0]["suggested"])
        self.assertIn("check_license", reports[0]["candidates"][0]["flags"])

    def test_no_valid_files_preserves_previous_export(self):
        def missing(host, **params):
            if host == "commons.wikimedia.org":
                return {"query": {"pages": [{"missing": True}]}}
            return fetch(host, **params)
        with tempfile.TemporaryDirectory() as directory, redirect_stderr(StringIO()):
            path = Path(directory) / "covers.json"
            path.write_bytes(b"original")
            with self.assertRaisesRegex(ValueError, "No eligible photos"):
                export([ROW], missing, path)
            self.assertEqual(path.read_bytes(), b"original")
