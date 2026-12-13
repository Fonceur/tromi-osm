import datetime as dt
import io
import json
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

import osmium

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import build  # noqa: E402

FIXTURE = str(Path(__file__).resolve().parent / "fixture.osm")
QC = {"code": "qc", "extract": "north-america/canada/quebec",
      "floors": {"fuel": 1, "visitor_centres": 1}}
UPDATES = "https://download.geofabrik.de/north-america/canada/quebec/updates"
NOW = dt.datetime(2026, 12, 12, 7, 43, tzinfo=dt.timezone.utc)


def by_id(elements):
    return {(e["type"], e["id"]): e for e in elements}


class ReadElements(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fuel, visitor_centres = build.read_elements(FIXTURE)
        cls.fuel = by_id(fuel)
        cls.visitor_centres = by_id(visitor_centres)

    def test_a_fuel_node_keeps_only_the_tags_the_app_reads(self):
        self.assertEqual(self.fuel[("node", 1)], {
            "type": "node", "id": 1, "lat": 45.5, "lon": -73.6,
            "tags": {"name": "Station Un", "car_wash": "yes", "shop": "convenience", "atm": "no",
                     "food": "yes", "cuisine": "sandwich", "compressed_air": "yes"},
        })

    def test_a_way_gets_its_bounding_box_centre_not_the_mean_of_its_nodes(self):
        way = self.fuel[("way", 1)]
        self.assertEqual((way["lat"], way["lon"]), (45.05, -73.15))

    def test_a_node_and_a_way_can_share_an_id(self):
        self.assertIn(("node", 1), self.fuel)
        self.assertIn(("way", 1), self.fuel)

    def test_a_multipolygon_spans_its_untagged_member_ways(self):
        relation = self.fuel[("relation", 1)]
        self.assertEqual((relation["lat"], relation["lon"]), (46.1, -72.2))
        self.assertEqual(relation["tags"], {"name": "Station Trois"})

    def test_a_relation_of_nodes_still_gets_a_centre(self):
        relation = self.fuel[("relation", 2)]
        self.assertEqual((relation["lat"], relation["lon"]), (47.1, -71.1))

    def test_a_node_sharing_a_member_ways_id_stays_out_of_the_box(self):
        relation = self.fuel[("relation", 3)]
        self.assertEqual((relation["lat"], relation["lon"]), (48.1, -70.1))

    def test_a_relation_with_no_located_member_is_left_out(self):
        self.assertNotIn(("relation", 4), self.fuel)

    def test_untagged_ways_and_member_nodes_are_not_elements(self):
        self.assertEqual(set(self.fuel), {
            ("node", 1), ("way", 1), ("relation", 1), ("relation", 2), ("relation", 3),
        })

    def test_every_visitor_centre_form_is_kept_with_only_its_name(self):
        self.assertEqual(set(self.visitor_centres), {
            ("node", 101), ("node", 102), ("node", 103), ("way", 104),
        })
        self.assertEqual(self.visitor_centres[("node", 101)]["tags"],
                         {"name": "Centre de découverte"})
        self.assertEqual(self.visitor_centres[("node", 103)]["tags"], {})

    def test_a_visitor_centre_way_gets_a_centre(self):
        way = self.visitor_centres[("way", 104)]
        self.assertEqual((way["lat"], way["lon"]), (49.4, -69.4))


class IsVisitorCentre(unittest.TestCase):
    def test_information_visitor_centre_needs_tourism_information(self):
        self.assertTrue(build.is_visitor_centre(
            {"tourism": "information", "information": "visitor_centre"}))
        self.assertFalse(build.is_visitor_centre({"information": "visitor_centre"}))

    def test_other_information_points_are_not_visitor_centres(self):
        self.assertFalse(build.is_visitor_centre(
            {"tourism": "information", "information": "guidepost"}))


class Centre(unittest.TestCase):
    def test_keeps_osm_precision(self):
        self.assertEqual(build.centre([(45.12345671, -73.1), (45.12345673, -73.1)]),
                         (45.1234567, -73.1))

    def test_a_single_point_is_its_own_centre(self):
        self.assertEqual(build.centre([(45.5, -73.6)]), (45.5, -73.6))


class BuildRegion(unittest.TestCase):
    def test_elements_come_out_sorted_and_the_order_is_stable(self):
        first = build.build_region(QC, FIXTURE)
        self.assertEqual([(e["type"], e["id"]) for e in first["fuel"]], [
            ("node", 1), ("way", 1), ("relation", 1), ("relation", 2), ("relation", 3),
        ])
        self.assertEqual(build.render(first), build.render(build.build_region(QC, FIXTURE)))

    def test_the_header_carries_attribution_and_the_region(self):
        payload = build.build_region(QC, FIXTURE)
        self.assertEqual(payload["schema"], 1)
        self.assertEqual(payload["region"], "qc")
        self.assertEqual(payload["license"], "ODbL-1.0")
        self.assertEqual(payload["attribution"], "© OpenStreetMap contributors")

    def test_exactly_at_a_floor_passes(self):
        region = dict(QC, floors={"fuel": 5, "visitor_centres": 4})
        self.assertEqual(len(build.build_region(region, FIXTURE)["fuel"]), 5)

    def test_below_either_floor_is_rejected(self):
        for floors in ({"fuel": 6, "visitor_centres": 1}, {"fuel": 1, "visitor_centres": 5}):
            with self.assertRaises(build.BelowFloor):
                build.build_region(dict(QC, floors=floors), FIXTURE)

    def test_a_payload_the_schema_refuses_is_not_published(self):
        with mock.patch.object(build, "FUEL_TAGS", ("name", "brand")):
            with self.assertRaises(build.jsonschema.ValidationError):
                build.build_region(QC, FIXTURE)


class Render(unittest.TestCase):
    payload = {"schema": 1, "region": "qc", "fuel": [{"id": 1, "tags": {"name": "Été"}}, {"id": 2}],
               "visitor_centres": []}

    def test_parses_back_to_the_same_payload(self):
        self.assertEqual(json.loads(build.render(self.payload)), self.payload)

    def test_one_element_per_line_so_a_commit_shows_what_changed(self):
        lines = build.render(self.payload).splitlines()
        self.assertIn('{"id":1,"tags":{"name":"Été"}},', lines)
        self.assertIn('{"id":2}', lines)


class Main(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        patcher = mock.patch.object(build, "ROOT", self.root)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.pbf_dir = self.root / "pbf"
        self.pbf_dir.mkdir()
        (self.pbf_dir / "quebec.osm").write_bytes(Path(FIXTURE).read_bytes())

    def regions(self, *regions):
        (self.root / "regions.json").write_text(json.dumps(regions), encoding="utf-8")

    def run_main(self):
        """Keeps main's output in self.out: printed in CI, an ::error:: line annotates the run."""
        with mock.patch.object(build, "EXTENSION", "osm"), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            code = build.main(["--pbf-dir", str(self.pbf_dir)])
        self.out = out.getvalue()
        return code

    def test_writes_under_the_region_code(self):
        self.regions(QC)
        self.assertEqual(self.run_main(), 0)
        written = json.loads((self.root / "data" / "qc" / "amenities.json").read_text("utf-8"))
        self.assertEqual(len(written["fuel"]), 5)

    def test_below_a_floor_fails_and_leaves_the_last_good_file(self):
        good = self.root / "data" / "qc" / "amenities.json"
        good.parent.mkdir(parents=True)
        good.write_text("last good", encoding="utf-8")
        self.regions(dict(QC, floors={"fuel": 999, "visitor_centres": 1}))
        self.assertEqual(self.run_main(), 1)
        self.assertIn("::error::Nothing published: qc: only 5 fuel (floor 999)", self.out)
        self.assertEqual(good.read_text(encoding="utf-8"), "last good")

    def test_one_failed_region_publishes_no_region(self):
        self.regions(QC, dict(QC, code="on", floors={"fuel": 999, "visitor_centres": 1}))
        self.assertEqual(self.run_main(), 1)
        self.assertIn("::error::Nothing published: on: only 5 fuel (floor 999)", self.out)
        self.assertFalse((self.root / "data").exists())

    def test_a_cache_dir_keeps_the_extract_and_its_record_for_the_next_run(self):
        self.regions(QC)
        cache = self.root / "cache"

        def fetch(region, target):
            target.write_bytes(Path(FIXTURE).read_bytes())

        with mock.patch.object(build, "EXTENSION", "osm"), \
                mock.patch.object(build, "download", side_effect=fetch), \
                mock.patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(build.main(["--cache-dir", str(cache)]), 0)
        self.assertTrue((cache / "quebec.osm").exists())
        self.assertIsNotNone(build.last_full_download(cache / "quebec.json"))
        written = json.loads((self.root / "data" / "qc" / "amenities.json").read_text("utf-8"))
        self.assertEqual(len(written["fuel"]), 5)

    def test_a_cache_dir_and_a_pbf_dir_are_one_or_the_other(self):
        with mock.patch("sys.stderr", new_callable=io.StringIO), self.assertRaises(SystemExit):
            build.main(["--pbf-dir", str(self.pbf_dir), "--cache-dir", str(self.root / "cache")])


def write_extract(path, url=UPDATES, sequence="4998", node_id=1):
    """A one-node extract whose header names `url` and `sequence`, each left out when empty."""
    header = osmium.io.Header()
    for key, value in (("osmosis_replication_base_url", url),
                       ("osmosis_replication_sequence_number", sequence),
                       ("osmosis_replication_timestamp", "2026-12-10T21:21:06Z")):
        if value:
            header.set(key, value)
    writer = osmium.SimpleWriter(str(path), header=header, overwrite=True)
    writer.add_node(osmium.osm.mutable.Node(id=node_id, version=1, location=(-73.6, 45.5),
                                            tags={"amenity": "fuel"}))
    writer.close()


class Extract(unittest.TestCase):
    """--cache-dir: the cached extract brought up to date, or else downloaded in full."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cache = Path(tmp.name)
        self.pbf = self.cache / "quebec.osm.pbf"
        self.record = self.cache / "quebec.json"
        self.updated = self.cache / "updated-quebec.osm.pbf"
        # A full download is node 2, an update's output node 3 at sequence 4999.
        for name, patcher in (
                ("download", mock.patch.object(
                    build, "download", side_effect=lambda region, target: write_extract(
                        target, sequence="4998", node_id=2))),
                ("run", mock.patch.object(build.subprocess, "run")),
                ("out", mock.patch("sys.stdout", new_callable=io.StringIO))):
            setattr(self, name, patcher.start())
            self.addCleanup(patcher.stop)
        self.exits(0)

    def exits(self, code, writes=False):
        """The update ends with `code`, having written its output first if `writes`."""
        def run(command, timeout):
            if writes:
                write_extract(Path(command[command.index("-o") + 1]), sequence="4999", node_id=3)
            return subprocess.CompletedProcess(command, code)
        self.run.side_effect = run

    def cached(self, days_ago=3, **header):
        write_extract(self.pbf, **header)
        downloaded = NOW - dt.timedelta(days=days_ago)
        self.record.write_text(json.dumps({"downloaded": downloaded.isoformat()}), "utf-8")

    def extract(self):
        self.assertEqual(build.extract(QC, self.cache, NOW), self.pbf)

    def node_ids(self):
        return [obj.id for obj in osmium.FileProcessor(str(self.pbf))]

    def assert_downloaded(self, reason):
        self.download.assert_called_once_with(QC, self.pbf)
        self.assertEqual(self.node_ids(), [2])
        self.assertEqual(build.last_full_download(self.record), NOW)
        self.assertFalse(self.updated.exists())
        self.assertIn(f"full download, {reason}", self.out.getvalue())

    def test_no_cached_extract_is_downloaded_in_full_and_recorded(self):
        self.extract()
        self.run.assert_not_called()
        self.assert_downloaded("no cached extract")

    def test_an_extract_with_no_record_of_its_download_is_downloaded_again(self):
        write_extract(self.pbf)
        self.extract()
        self.run.assert_not_called()
        self.assert_downloaded("no record of its last full download")

    def test_a_record_that_cant_be_read_counts_as_none(self):
        naive = '{"downloaded": "2026-12-10T07:43:00"}'
        for text in ("not json", "{}", "[]", '{"downloaded": "yesterday"}', naive):
            with self.subTest(text=text):
                self.cached()
                self.record.write_text(text, "utf-8")
                self.download.reset_mock()
                self.out.seek(0)
                self.out.truncate()
                self.extract()
                self.assert_downloaded("no record of its last full download")

    def test_27_days_after_the_last_full_download_it_is_updated(self):
        self.cached(days_ago=27)
        self.extract()
        self.run.assert_called_once()
        self.download.assert_not_called()

    def test_28_days_after_the_last_full_download_it_is_downloaded_again(self):
        self.cached(days_ago=28)
        self.extract()
        self.run.assert_not_called()
        self.assert_downloaded("its last full download was 28 days ago")

    def test_a_failed_full_download_leaves_no_record_to_update_from(self):
        self.cached(days_ago=28)
        self.download.side_effect = OSError("Network is unreachable")
        with self.assertRaises(OSError):
            build.extract(QC, self.cache, NOW)
        self.assertFalse(self.record.exists())

    def test_a_clean_update_replaces_the_extract_and_keeps_the_record(self):
        self.cached()
        self.exits(0, writes=True)
        self.extract()
        self.download.assert_not_called()
        self.assertEqual(self.node_ids(), [3])
        self.assertEqual(build.replication_state(self.pbf), (UPDATES, "4999"))
        self.assertFalse(self.updated.exists())
        self.assertEqual(build.last_full_download(self.record), NOW - dt.timedelta(days=3))
        self.assertIn("sequence 4998 to 4999", self.out.getvalue())

    def test_exit_0_with_no_output_means_already_current(self):
        self.cached()
        self.extract()
        self.download.assert_not_called()
        self.assertEqual(self.node_ids(), [1])

    def test_any_other_exit_downloads_in_full_and_drops_a_partial_output(self):
        for code in (1, 2, 3, 254):
            with self.subTest(code=code):
                self.cached()
                self.exits(code, writes=True)
                self.download.reset_mock()
                self.out.seek(0)
                self.out.truncate()
                self.extract()
                self.assertIn(f"update exit {code}", self.out.getvalue())
                self.assert_downloaded("the update failed")

    def test_an_update_past_its_time_limit_downloads_in_full(self):
        self.cached()
        self.run.side_effect = subprocess.TimeoutExpired("update", build.UPDATE_TIMEOUT_SECONDS)
        self.extract()
        self.assertIn("update stopped at the time limit", self.out.getvalue())
        self.assert_downloaded("the update failed")

    def test_a_header_with_no_change_files_is_never_updated(self):
        self.cached(url="")
        self.extract()
        self.run.assert_not_called()
        self.assert_downloaded("its header names no Geofabrik change files (no URL)")

    def test_change_files_from_anywhere_but_geofabrik_are_never_applied(self):
        self.cached(url="https://planet.osm.org/replication/hour/")
        self.extract()
        self.run.assert_not_called()
        self.assert_downloaded("its header names no Geofabrik change files")

    def test_the_trailing_slash_pyosmium_writes_back_is_accepted(self):
        self.cached(url=UPDATES + "/")
        self.extract()
        self.run.assert_called_once()
        self.download.assert_not_called()

    def test_a_header_with_no_sequence_is_never_updated(self):
        self.cached(sequence="")
        self.extract()
        self.run.assert_not_called()
        self.assert_downloaded("its header has no sequence number")

    def test_an_extract_that_cant_be_read_is_downloaded_in_full(self):
        self.cached()
        self.pbf.write_bytes(b"x" * 4096)
        self.extract()
        self.run.assert_not_called()
        self.assert_downloaded("its header can't be read")

    def test_a_stale_output_from_an_earlier_run_is_never_taken_for_the_update(self):
        self.cached()
        write_extract(self.updated, sequence="4999", node_id=9)
        self.extract()
        self.assertEqual(self.node_ids(), [1])
        self.assertFalse(self.updated.exists())

    def test_the_update_runs_this_interpreter_with_a_time_limit(self):
        self.cached()
        self.extract()
        (command,), kwargs = self.run.call_args
        self.assertEqual(command[:3], [sys.executable, "-c", build.UPDATER])
        self.assertEqual(command[command.index("-o") + 1], str(self.updated))
        self.assertEqual(command[-1], str(self.pbf))
        self.assertEqual(kwargs, {"timeout": build.UPDATE_TIMEOUT_SECONDS})



class FakeResponse(io.BytesIO):
    def __init__(self, body, length=True):
        super().__init__(body)
        self.headers = {"Content-Length": str(len(body))} if length else {}


class Download(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.target = Path(tmp.name) / "quebec.osm.pbf"
        for name, value in (("PROGRESS_EVERY", 4 << 20), ("RETRY_WAIT_SECONDS", 7)):
            patcher = mock.patch.object(build, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        sleep = mock.patch.object(build.time, "sleep")
        self.sleep = sleep.start()
        self.addCleanup(sleep.stop)

    def download(self, *answers):
        """Runs download() with urlopen answering each of `answers` in turn; returns stdout."""
        with mock.patch.object(build.urllib.request, "urlopen", side_effect=answers) as urlopen, \
                mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            build.download(QC, self.target)
        self.urlopen = urlopen
        return out.getvalue()

    def test_writes_the_body_and_reports_progress_then_the_total(self):
        body = bytes(10 << 20)
        lines = self.download(FakeResponse(body)).splitlines()
        self.assertEqual(self.target.read_bytes(), body)
        self.assertEqual([line.split(",")[0] for line in lines[:2]],
                         ["  4 of 10 MB (40%)", "  8 of 10 MB (80%)"])
        self.assertIn("quebec-latest.osm.pbf: 10 MB in", lines[2])
        self.assertEqual(len(lines), 3)

    def test_progress_without_a_content_length(self):
        lines = self.download(FakeResponse(bytes(5 << 20), length=False)).splitlines()
        self.assertTrue(lines[0].startswith("  4 MB, "), lines[0])

    def test_a_failed_connection_is_tried_once_more(self):
        unreachable = urllib.error.URLError(OSError(101, "Network is unreachable"))
        out = self.download(unreachable, FakeResponse(b"pbf"))
        self.assertEqual(self.target.read_bytes(), b"pbf")
        self.assertEqual(self.urlopen.call_count, 2)
        self.sleep.assert_called_once_with(7)
        self.assertIn("trying again in 7 s", out)

    def test_a_second_failed_connection_fails_the_run(self):
        unreachable = urllib.error.URLError(OSError(101, "Network is unreachable"))
        with self.assertRaises(urllib.error.URLError):
            self.download(unreachable, unreachable)

    def test_an_http_error_is_not_retried(self):
        refused = urllib.error.HTTPError("url", 429, "Too Many Requests", {}, None)
        with self.assertRaises(urllib.error.HTTPError):
            self.download(refused, FakeResponse(b"pbf"))
        self.sleep.assert_not_called()


if __name__ == "__main__":
    unittest.main()
