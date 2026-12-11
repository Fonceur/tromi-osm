#!/usr/bin/env python3
"""Publish what Tromi used to ask Overpass for, as one static file per region.

Each run downloads a region's Geofabrik extract, keeps what the app's two Overpass
queries returned, and writes `data/<region>/amenities.json`. A file under its
region's floors fails the run, which leaves the last good one in place. With
`--cache-dir`, a run instead brings the last run's extract up to date from Geofabrik's
daily change files, and downloads it in full only when it has to (`extract`).

Positions are bounding-box centres, as Overpass's `out center` gives, taken from a
relation's members rather than an assembled area: a mistagged multipolygon can't be
assembled, and Overpass still gave it a centre.

Keep the tag rules in step with the app's `buildFuelNodes` and `buildVisitorCentres`.
"""
import argparse
import datetime as dt
import json
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

import jsonschema
import osmium
from osmium.filter import IdFilter, KeyFilter, TagFilter

ROOT = Path(__file__).resolve().parent
SCHEMA = json.loads((ROOT / "schema" / "amenities.schema.json").read_text(encoding="utf-8"))
GEOFABRIK = "https://download.geofabrik.de"
USER_AGENT = "tromi-osm/1.0 (https://github.com/Fonceur/tromi-osm)"
EXTENSION = "osm.pbf"

# The download is the slow part: Québec's extract is about 1.2 GB, and from GitHub's runners
# it has taken 2 to over 20 minutes. Progress lines show where a slow run's time went.
PROGRESS_EVERY = 100 * 1000 * 1000
# A connection that fails outright (2026-11-17: "Network is unreachable") gets one more try.
# An HTTP error is the server's answer, so it isn't retried.
CONNECT_ATTEMPTS = 2
RETRY_WAIT_SECONDS = 60

# With --cache-dir: Québec's change files come to about 0.4 to 1.3 MB a day, and applying
# nine of them to the 12-01 extract gave Geofabrik's 12-10 extract object for object, in
# 25 s (2026-12-11). A full download every 28 days anyway, so nothing an update might get
# wrong lasts long. pyosmium-up-to-date refuses a file over 90 days old.
FULL_DOWNLOAD_EVERY = dt.timedelta(days=28)
# The update's own limit, so a hung server still leaves time for the full download within
# the job's 45 minutes.
UPDATE_TIMEOUT_SECONDS = 10 * 60
SOCKET_TIMEOUT_SECONDS = 60
# pyosmium-up-to-date's entry point, run by this same interpreter: its module has no
# `__main__`, and this needs no PATH lookup.
UPDATER = "import sys; from osmium.tools.pyosmium_up_to_date import main; sys.exit(main())"

SCHEMA_VERSION = 1
LICENSE = "ODbL-1.0"
ATTRIBUTION = "© OpenStreetMap contributors"

# Only what the app reads. The file stays pure OSM: matching to stations and parks,
# and anything joined with other data, happens on the device.
FUEL_TAGS = ("name", "car_wash", "shop", "atm", "food", "cuisine", "compressed_air")
VISITOR_CENTRE_TAGS = ("name",)

TYPE_ORDER = {"node": 0, "way": 1, "relation": 2}


class BelowFloor(Exception):
    """Too few objects for this region: publish nothing and fail so someone is told."""


def is_visitor_centre(tags):
    """As the app's query: `information=visitor_centre` needs `tourism=information`."""
    tourism, information = tags.get("tourism"), tags.get("information")
    return (tourism == "visitor_centre" or information == "office"
            or (tourism == "information" and information == "visitor_centre"))


def centre(points):
    """Bounding-box centre of [(lat, lon)], at OSM's 7 decimals."""
    lats, lons = zip(*points)
    return round((min(lats) + max(lats)) / 2, 7), round((min(lons) + max(lons)) / 2, 7)


def element(osm_type, osm_id, points, tags, keep):
    lat, lon = centre(points)
    return {"type": osm_type, "id": osm_id, "lat": lat, "lon": lon,
            "tags": {key: tags[key] for key in keep if key in tags}}


def node_points(node):
    return [(node.location.lat, node.location.lon)]


def way_points(way):
    return [(n.lat, n.lon) for n in way.nodes if n.location.valid()]


def nodes_and_ways(pbf):
    return osmium.FileProcessor(pbf, osmium.osm.NODE | osmium.osm.WAY).with_locations()


def read_nodes_and_ways(pbf):
    fuel, visitor_centres = [], []
    for obj in nodes_and_ways(pbf).with_filter(KeyFilter("amenity", "tourism", "information")):
        tags = dict(obj.tags)
        osm_type, points = ("node", node_points(obj)) if obj.is_node() else ("way", way_points(obj))
        if not points:
            continue
        if tags.get("amenity") == "fuel":
            fuel.append(element(osm_type, obj.id, points, tags, FUEL_TAGS))
        if is_visitor_centre(tags):
            visitor_centres.append(element(osm_type, obj.id, points, tags, VISITOR_CENTRE_TAGS))
    return fuel, visitor_centres


def read_fuel_relations(pbf):
    """Fuel relations only: the app's visitor-centre query covered nodes and ways."""
    relations = []
    for relation in (osmium.FileProcessor(pbf, osmium.osm.RELATION)
                     .with_filter(TagFilter(("amenity", "fuel")))):
        members = {(m.type, m.ref) for m in relation.members}
        relations.append((relation.id, dict(relation.tags), members))
    if not relations:
        return []

    # A node and a way can share an id, so match on the type as well as the filter's id.
    wanted = set().union(*(members for _, _, members in relations))
    points = {}
    for obj in nodes_and_ways(pbf).with_filter(IdFilter({ref for _, ref in wanted})):
        if obj.is_node() and ("n", obj.id) in wanted:
            points[("n", obj.id)] = node_points(obj)
        elif obj.is_way() and ("w", obj.id) in wanted:
            points[("w", obj.id)] = way_points(obj)

    located = []
    for osm_id, tags, members in relations:
        member_points = [p for member in members for p in points.get(member, [])]
        if member_points:
            located.append(element("relation", osm_id, member_points, tags, FUEL_TAGS))
    return located


def read_elements(pbf):
    """(fuel, visitor_centres) from an OSM file, each sorted so a run is reproducible."""
    fuel, visitor_centres = read_nodes_and_ways(pbf)
    fuel += read_fuel_relations(pbf)
    key = lambda e: (TYPE_ORDER[e["type"]], e["id"])  # noqa: E731
    return sorted(fuel, key=key), sorted(visitor_centres, key=key)


def build_region(region, pbf):
    fuel, visitor_centres = read_elements(pbf)
    counts = {"fuel": len(fuel), "visitor_centres": len(visitor_centres)}
    for name, floor in region["floors"].items():
        if counts[name] < floor:
            raise BelowFloor(f"{region['code']}: only {counts[name]} {name} (floor {floor})")
    payload = {
        "schema": SCHEMA_VERSION,
        "region": region["code"],
        "osm_timestamp": osmium.FileProcessor(pbf).header.get("osmosis_replication_timestamp", ""),
        "license": LICENSE,
        "attribution": ATTRIBUTION,
        "fuel": fuel,
        "visitor_centres": visitor_centres,
    }
    jsonschema.validate(payload, SCHEMA)
    return payload


def dumps(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def render(payload):
    """One element per line, so a week's commit shows what changed in OSM."""
    fields = [f"{dumps(key)}:{dumps(value)}" for key, value in payload.items()
              if not isinstance(value, list)]
    fields += [dumps(key) + ":[\n" + ",\n".join(dumps(e) for e in value) + "\n]"
               for key, value in payload.items() if isinstance(value, list)]
    return "{" + ",\n".join(fields) + "}\n"


def extract_name(region):
    return f"{Path(region['extract']).name}.{EXTENSION}"


def download(region, target):
    url = f"{GEOFABRIK}/{region['extract']}-latest.osm.pbf"
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    for attempt in range(1, CONNECT_ATTEMPTS + 1):
        try:
            response = urllib.request.urlopen(request, timeout=120)
        except urllib.error.HTTPError:
            raise
        except OSError as e:
            if attempt == CONNECT_ATTEMPTS:
                raise
            print(f"{url}: {e}; trying again in {RETRY_WAIT_SECONDS} s", flush=True)
            time.sleep(RETRY_WAIT_SECONDS)
            continue
        with response, target.open("wb") as out:
            copy_with_progress(response, out, url)
        return


def copy_with_progress(response, out, label):
    """Copies the body, printing a line every PROGRESS_EVERY bytes and one at the end."""
    total = int(response.headers.get("Content-Length") or 0)
    start = time.monotonic()
    done, next_line = 0, PROGRESS_EVERY
    while chunk := response.read(1 << 20):
        out.write(chunk)
        done += len(chunk)
        if done >= next_line:
            print(progress_line(done, total, time.monotonic() - start), flush=True)
            next_line += PROGRESS_EVERY
    elapsed = time.monotonic() - start
    print(f"{label}: {done / 1e6:,.0f} MB in {elapsed / 60:.1f} min, "
          f"{rate(done, elapsed)}", flush=True)


def progress_line(done, total, elapsed):
    of = f" of {total / 1e6:,.0f} MB ({done / total:.0%})" if total else " MB"
    return f"  {done / 1e6:,.0f}{of}, {rate(done, elapsed)}"


def rate(done, elapsed):
    return f"{done / 1e6 / elapsed:.1f} MB/s" if elapsed > 0 else "— MB/s"


def record_name(region):
    """The file beside a cached extract that says when it was last downloaded in full."""
    return f"{Path(region['extract']).name}.json"


def replication_state(pbf):
    """(change-file URL, sequence number) from an extract's header, "" for what it lacks.

    Raises RuntimeError when the file can't be read.
    """
    reader = osmium.io.Reader(str(pbf), osmium.osm.osm_entity_bits.NOTHING)
    try:
        header = reader.header()
        return (header.get("osmosis_replication_base_url", ""),
                header.get("osmosis_replication_sequence_number", ""))
    finally:
        reader.close()


def last_full_download(record):
    """When the record says the extract was last downloaded in full, or None."""
    try:
        text = record.read_text(encoding="utf-8")
        when = dt.datetime.fromisoformat(json.loads(text)["downloaded"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return when if when.tzinfo else None


def why_full_download(pbf, record, now):
    """Why the cached extract can't be brought up to date, or None when it can.

    pyosmium-up-to-date is called only on a Geofabrik header with a sequence number:
    with no URL it would apply the whole planet's changes, and Batch 1 proved only the
    sequence path. pyosmium writes the URL back with a trailing slash, so it's a prefix.
    """
    if not pbf.exists():
        return "no cached extract"
    downloaded = last_full_download(record)
    if downloaded is None:
        return "no record of its last full download"
    if now - downloaded >= FULL_DOWNLOAD_EVERY:
        return f"its last full download was {(now - downloaded).days} days ago"
    try:
        url, sequence = replication_state(pbf)
    except RuntimeError as e:
        return f"its header can't be read ({e})"
    if not url.startswith(GEOFABRIK + "/"):
        return f"its header names no Geofabrik change files ({url or 'no URL'})"
    if not sequence.isdigit():
        return "its header has no sequence number"
    return None


def update(pbf):
    """Brings the extract up to date with pyosmium-up-to-date. True only on a clean exit 0.

    Anything else leaves `pbf` as it was. Exit 1 is either a partial update, which the
    tool still writes to its output, or a file it couldn't read; 3 and 254 are errors.
    Exit 0 with no output means the extract was already current.
    """
    updated = pbf.with_name(f"updated-{pbf.name}")  # the tool reads the format from the name
    updated.unlink(missing_ok=True)
    command = [sys.executable, "-c", UPDATER, "-v",
               "--socket-timeout", str(SOCKET_TIMEOUT_SECONDS), "-o", str(updated), str(pbf)]
    start = time.monotonic()
    try:
        code = subprocess.run(command, timeout=UPDATE_TIMEOUT_SECONDS).returncode
        ended = f"exit {code}"
    except subprocess.TimeoutExpired:
        code, ended = None, "stopped at the time limit"
    print(f"{pbf.name}: update {ended} in {time.monotonic() - start:.0f} s", flush=True)
    if code != 0:
        updated.unlink(missing_ok=True)
        return False
    if updated.exists():
        updated.replace(pbf)
    return True


def extract(region, cache_dir, now):
    """The region's extract in `cache_dir`, brought up to date, or else downloaded in full.

    Anything but a clean update leads to the full download, recorded beside the extract
    so that the next one comes FULL_DOWNLOAD_EVERY later.
    """
    pbf = cache_dir / extract_name(region)
    record = cache_dir / record_name(region)
    reason = why_full_download(pbf, record, now)
    if reason is None:
        before = replication_state(pbf)[1]
        if update(pbf):
            print(f"{pbf.name}: sequence {before} to {replication_state(pbf)[1]}", flush=True)
            return pbf
        reason = "the update failed"
    print(f"{pbf.name}: full download, {reason}", flush=True)
    record.unlink(missing_ok=True)
    download(region, pbf)
    record.write_text(json.dumps({"downloaded": now.isoformat(timespec="seconds")}) + "\n",
                      encoding="utf-8")
    print(f"{pbf.name}: sequence {replication_state(pbf)[1] or 'none'}", flush=True)
    return pbf


def build_all(regions, pbf_dir, mode, now=None):
    """{code: file text}. One failure raises, so a bad run publishes no region.

    `mode` is "read" (the extracts already in `pbf_dir`), "download" (each one downloaded,
    then deleted once built) or "cache" (each kept in `pbf_dir` between runs: `extract`).
    """
    built = {}
    for region in regions:
        pbf = pbf_dir / extract_name(region)
        if mode == "download":
            download(region, pbf)
        elif mode == "cache":
            extract(region, pbf_dir, now)
        built[region["code"]] = render(build_region(region, str(pbf)))
        if mode == "download":
            pbf.unlink()
    return built


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--pbf-dir", type=Path,
                        help="read extracts already in this directory instead of downloading")
    source.add_argument("--cache-dir", type=Path,
                        help="keep each extract here between runs, brought up to date from "
                             "Geofabrik's change files")
    args = parser.parse_args(argv)

    regions = json.loads((ROOT / "regions.json").read_text(encoding="utf-8"))
    try:
        if args.pbf_dir:
            built = build_all(regions, args.pbf_dir, "read")
        elif args.cache_dir:
            args.cache_dir.mkdir(parents=True, exist_ok=True)
            built = build_all(regions, args.cache_dir, "cache", dt.datetime.now(dt.timezone.utc))
        else:
            with tempfile.TemporaryDirectory() as scratch:
                built = build_all(regions, Path(scratch), "download")
    except BelowFloor as e:
        print(f"::error::Nothing published: {e}")
        return 1

    for code, text in built.items():
        path = ROOT / "data" / code / "amenities.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        print(f"{path.relative_to(ROOT)}: {len(text.encode()):,} bytes")
    return 0


if __name__ == "__main__":
    sys.exit(main())
