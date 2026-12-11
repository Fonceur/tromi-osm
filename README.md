# tromi-osm

The OpenStreetMap data behind [Tromi](https://fonceur.github.io/tromi/),
a Québec gas-price app: fuel stations and visitor centres, published as a static file so the
app doesn't have to query the public Overpass API from every install.

This is OSM data only. Tromi matches it to stations and parks on the device, and no price or
other data is joined into it. The plan lives in the app's private repo.

## The file

```
https://fonceur.github.io/tromi-osm/data/qc/amenities.json
```

`.github/workflows/build.yml` runs `build.py` on Wednesdays and Saturdays. From the
[Geofabrik extract](https://download.geofabrik.de/north-america/canada/quebec.html) of each
region in `regions.json`, it keeps what the app's two Overpass queries returned, and commits
the result. Pages serves it with an ETag, so a client can revalidate with `If-None-Match`.

```json
{"schema":1,
"region":"qc",
"osm_timestamp":"2026-10-29T21:21:26Z",
"license":"ODbL-1.0",
"attribution":"© OpenStreetMap contributors",
"fuel":[
{"type":"node","id":123,"lat":45.5,"lon":-73.6,"tags":{"name":"Esso","shop":"convenience"}}
],
"visitor_centres":[
{"type":"way","id":456,"lat":46.3,"lon":-74.6,"tags":{"name":"Accueil"}}
]}
```

`schema/amenities.schema.json` pins the format, and a file that doesn't match it isn't
published.

- `osm_timestamp` is how recent the OSM data is, from the extract's header.
- `id` is unique only within a `type`: a node and a way can share one.
- `lat` and `lon` are the object's position for a node, and the centre of its bounding box for
  a way or relation, as Overpass's `out center` gives.
- `fuel` is `amenity=fuel` on nodes, ways and relations. It keeps only `name`, `car_wash`,
  `shop`, `atm`, `food`, `cuisine` and `compressed_air`.
- `visitor_centres` is nodes and ways with `tourism=visitor_centre`, `information=office`, or
  `tourism=information` with `information=visitor_centre`. It keeps only `name`.

**A failed run means the extract looks wrong:** under a region's floors in `regions.json`, or a
file the schema refuses. It publishes nothing, so Pages keeps serving the last good file.

These rules mirror the app's `buildFuelNodes` and `buildVisitorCentres`. If those change, change
them here too.

## Where a run's extract comes from

Québec's extract is about 1.2 GB, and Geofabrik has sent it to GitHub's runners at anywhere from
about 1 to 21 MB/s. So the workflow keeps the last run's extract in the Actions cache
(`build.py --cache-dir extracts`), and each run either:

- **brings it up to date** from Geofabrik's daily change files, a few MB, with
  `pyosmium-up-to-date` from the `osmium` package. On 2026-12-11, nine days of change files took
  the 12-01 extract to exactly the objects of Geofabrik's 12-10 extract; or
- **downloads it in full**, which happens:
  - when there's no cached extract;
  - 28 days after its last full download, recorded beside it in `quebec.json`;
  - when its header names no Geofabrik change files;
  - when the update doesn't end cleanly within 10 minutes.

Each run saves its own cache entry, `extracts-<run id>-<attempt>`, only after a good build, and
restores the newest one; GitHub evicts the old ones. To force a full download before the 28 days
are up, delete the repo's caches. That drops the pip cache too, which only slows the next
install:

```bash
gh cache delete --all -R Fonceur/tromi-osm
```

## Running it

```bash
pip install --require-hashes -r requirements.txt
python -m unittest discover -s tests
python build.py                     # downloads each extract, about 1.2 GB for Québec, with progress every 100 MB
python build.py --pbf-dir <dir>     # reuses extracts already in <dir>, named like quebec.osm.pbf
python build.py --cache-dir <dir>   # keeps each extract in <dir> between runs, updated from the change files
```

`requirements.txt` is generated: it lists the two packages of `requirements.in` and everything
they bring, each with its hashes, and the build installs nothing that doesn't match one. After
a change to `requirements.in`, rebuild it with [pip-tools](https://pip-tools.readthedocs.io/):

```bash
pip-compile --generate-hashes --strip-extras --output-file requirements.txt requirements.in
```

## Adding a region

Add an entry to `regions.json`. It publishes to `data/<code>/amenities.json` on the next run.

Geofabrik's province outlines overlap slightly, so an object near a border can appear in two
regions' files. De-duplicate by `type` and `id` when combining them.

## Licence

The data in `data/` is © OpenStreetMap contributors and is available under the
[Open Database License](https://opendatacommons.org/licenses/odbl/1-0/); the full text is in
[`data/LICENSE`](data/LICENSE). See [openstreetmap.org/copyright](https://www.openstreetmap.org/copyright).
