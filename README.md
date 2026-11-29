# gps-plate-reader

Extract GPS coordinates from photos of survey/reference plates.

## How it works

From a geocacher's photo to a checked coordinate of a survey plate:

```text
GSAK GPX export ──import-gpx──> cache, logs, image URLs, station waypoints   (SQLite)
                 ──download-images──> data/images/<GC code>/*.jpg
                 ──extract-plates──>  per image: task 1 detect ─> task 2 read ─> parse ─> store
                                                                                    │
                 ──reparse-plates──>  parse stored texts again ─────────────────────┤
                                                                                    v
                                      sighting groups: link plates to physical plates,
                                      estimate one coordinate per physical plate
                 ──export-plates──>   data/export/plates.csv, plates.gpx (map: gps-plate-reader)
```

| Topic | Document |
|---|---|
| Detecting and reading a plate with the VLM (tasks 1 and 2, crop, model settings) | [plate-reading.md](docs/plate-reading.md) |
| Parsing the text, formats, cross-check, per-plate assessment, sample ground truth | [parsing.md](docs/parsing.md) |
| Physical plates: linking photos to stations and unlisted plates, cross-validating readings across photos | [physical-plates.md](docs/physical-plates.md) |
| Database schema, views, queries, migrations | [database.md](docs/database.md) |
| Ground truth: recording conventions, scoring of model readings | [ground-truth.md](docs/ground-truth.md) |
| Model choice, fallback models, measured results | [model-evaluation.md](docs/model-evaluation.md) |
| PaddleOCR as second reader: test plan, tool (not adopted) | [ocr-second-reader.md](docs/ocr-second-reader.md) |
| Local model runtime, versions, hardware | [ollama-setup.md](docs/ollama-setup.md) |

Open tasks: [BACKLOG.md](BACKLOG.md).

### Principles

- **The model only reads; Python decides.** The vision language model (VLM) transcribes
  text. Format detection, conversion to decimal degrees and all checks are deterministic
  Python (regular expressions + `pyproj`), so results are reproducible and testable.
- **Everything runs locally** (Ollama on the CPU), no image leaves the PC.
- **Keep the raw material.** Prompts, model answers, settings, model digest and timings are
  stored with every run, so results can be re-parsed or compared without re-running the model.
- **Use redundancy for checking.** Most plates print the same point twice (geographic and
  UTM); most plates appear in several photos. Both are used to find misread digits.

### Sources

- `import-gpx` reads the GSAK export of cache GCBJ5Y4: listing, logs, image URLs and the
  child waypoints. Each waypoint with a comment ("Sachsen Freiberg") is a station of the
  listing and becomes a `reference_point` (origin `listing`).
- `download-images` fetches the full-size images (482 downloaded, 474 distinct files by
  SHA-256).
- **No GPS positions in the photos:** 51 images carry an EXIF GPS block, but it is empty
  (version tag only); the photo platform strips positions on upload.
- **Place names** for the plausibility check: German state outlines (BKG, via geoBoundaries,
  [dl-de/by-2-0](https://www.govdata.de/dl-de/by-2-0)) and places with 1000+ inhabitants
  ([GeoNames](https://www.geonames.org) cities1000, CC BY 4.0), fetched with `fetch-geodata`.

## Setup

    uv sync

Plate reading also needs a local [Ollama](https://ollama.com) with a vision model (main model `qwen3.5:35b-a3b`). It is an
external application, not managed by uv. See [docs/ollama-setup.md](docs/ollama-setup.md) for
installation, model storage location and version tracking.

## Import a GSAK GPX export

    uv run import-gpx data/GCBJ5Y4_GSAK_Export_all_Logs.gpx      # -> data/plates.sqlite

Imports the listing, logs (id, author, date, type, text), all listing/log images
(URL, label, file name) and the child waypoints (seeded as reference points).
Re-running is safe; download/extraction state is preserved. Schema: `src/gps_plate_reader/schema.sql`.

## Download the images

    uv run download-images            # options: --limit N, --workers 4, --skip-failed, --dir

Fetches every image with `downloaded = 0` into `data/images/<GC code>/`, always the
full-size version (`_l` thumbnail suffix stripped). Records local path, SHA-256 and
size; failures are stored in `download_error` and retried on the next run.

## Fetch place data (once)

    uv run fetch-geodata              # -> data/geo/states.geojson, data/geo/places.tsv (~11 MB)

State outlines and place names for the place consistency check of the readings (see
[docs/physical-plates.md](docs/physical-plates.md)). Without them that check is skipped.

## Read the plates

    uv run extract-plates --model qwen3.5:35b-a3b --sample 25      # or --ids 61,69 / --limit N
    uv run extract-plates --model qwen3.5:35b-a3b --file photo.jpg --out result.json

Detects and reads plates with a local VLM and stores every run (prompts, answers, timings,
plates, coordinates) in the database. Images already done with the same model and settings
are skipped (`--redo` to repeat). Run long jobs in your own terminal.

## Parse again

    uv run reparse-plates

Parses the stored transcriptions and the ground-truth texts again after parser changes
(no model needed), measures the pixel quality of plates not measured yet, then regroups the sightings into physical
plates and prints one line per plate.

## Pixel quality

    uv run pixel-quality              # measure plates not measured yet, report
    uv run pixel-quality --remeasure  # measure all again (~1.5 min)
    uv run pixel-quality --ids 27 465

How much detail each plate has in its photo: text sizes, character height, edge width (no
model). Stored per plate (`plate.pixel_quality`, `pixel_class`: unreadable / impaired /
readable / unknown, provisional thresholds) and shown in the review page.
`extract-plates` measures new plates, `reparse-plates` the ones not measured yet and
recomputes every class from the stored metrics. The command also writes
`data/pixel_quality.csv` with the outcomes and prints the medians per outcome group for
calibrating the thresholds: [plate-reading.md](docs/plate-reading.md#pixel-quality).

## Ground truth

    uv run gps-plate-reader            # opens http://127.0.0.1:8765/ in the browser

The review page: on the left all images, by default those needing review sorted by priority
(set aside, contradicting the place on the plate, conflict, unverified single reading, low
detection confidence, no coordinates read, linked only by text). "By physical plate" turns
the list into a tree: one foldable group per physical plate (sorted by name), an image with
several plates under each, images without a linked plate last ("− all" / "+ all" fold or
unfold every group, to scroll through the plates). "edit" next to a physical plate (in the
tree, at each reading, in the map popup) changes its name, official name, city, operator,
status, official coordinates (with their source) and notes; a name set there is kept by
every regroup. The same dialog lists the plate's match templates (delete, search photos
again) and creates a new physical plate ("+ new physical plate" in the map list, "new…" in
the template form): discovered, without position until readings or official coordinates
give one. "Regroup" links the readings
to physical plates again and updates estimates and names (after `fetch-geodata` or a link
set by hand; under a second once the server has filled its caches in the background, a
few seconds after start). It uses the code the server was started with: if the Python files
changed since, the top bar says so (restart the server, then `uv run reparse-plates`).
The filters "one-digit repair (cross-check)" and "any digit repair hint" list the images
with a digit repair hint (chip "repair 1" / "repair 2", the hint as tooltip) to check
against the photo. "low pixel quality" lists images with a plate classed unreadable or
impaired (chip "px …"); each reading shows its pixel-quality line (class, character
height, smallest text, edge width, all text sizes).
Selecting an image shows
the photo with the detected plates (dashed: detection box, solid: corners, numbered in
reading order; wheel to zoom, drag to pan, also inside a plate), every model run with its
readings, coordinates and checks, and the ground-truth rows with the verdict of each
reading. The first row is shown read-only in the form; click another row to show it.
Enter your name at the top: "Edit" unlocks your own row ("Save" stores it, "Cancel" restores
it), "Copy as new row" starts a row of your own from someone else's, "New row" an empty
one; switching away from unsaved changes asks first. While you type, the page shows
what the parser makes of your text and what the place check says about the printed names.
`j` / `k` move to the next / previous image; `g` (or » in its header) folds the
ground-truth column to the right border for a wider photo; the bar below the photo sets its
height (drag, or ↑/↓ when focused, 25–75 % of the column; double-click: reset). If the detected corners are wrong, set the
true ones: "from detection" (then drag the green handles) or "click 4 corners" (top left,
top right, bottom right, bottom left); they are stored as the row's region. Write illegible characters as `?` (one per
character) and probable ones as `[8?]`, and set "legible: partly": readings are then
checked against the legible digits. Identical files
(same hash, e.g. one photo in two logs) appear once in the list (×2); their model runs are
shown together, and a ground-truth row applies to all copies. The server only listens on
127.0.0.1.

On the command line:

    uv run ground-truth add --image 102 --plate-no 3 --reviewer "Name" --basis crop         --has-plate yes --printed yes --legible no --place Hannover
    uv run ground-truth add --image 411 --reviewer "Name" --basis photo --has-plate yes         --printed yes --legible yes --text "50° 12' 10\" N 09° 11' 25\" E"         --names "Barbarossastadt Gelnhausen; Amt für Bodenmanagement Büdingen" --place Gelnhausen
    uv run ground-truth list
    uv run ground-truth evaluate --details
    uv run ground-truth places
    uv run ground-truth repairs

Conventions for recording (`?` for illegible characters, labels, names, plate numbers):
[ground-truth.md](docs/ground-truth.md).

Records what you see on a plate of a photo (table `ground_truth`, one row per reviewer;
[database.md](docs/database.md#ground-truth)); `--text` is the printed text as you read
it, a coordinate in it is stored as lat/lon. `evaluate` scores the model readings of the
reviewed photos against it: correct, misread, invented, missed, …, and whether the printed
names were read. `places` tests the place check on the true positions and names.

## Recognise plates by their look

    uv run match-plates template add --plate Rostock --image 15 --box 300 350 1400 1300 --name socket
    uv run match-plates run [--plate Rostock]       # all photos, ~3 min on the CPU
    uv run match-plates list [--all]                # --all: also candidates and rejected

For plates without readable text (the Rostock socket whose disc is gone): a template, a
cut-out of one photo with the plate and its surroundings, is searched in every photo (SIFT,
ratio test, RANSAC; [physical-plates.md](docs/physical-plates.md#visual-matching-photos-without-readable-text)).
From 40 matched points a photo counts as a photo of the plate, 15–39 waits for review. In the
review page: "+ match template" in the photo bar (drag a rectangle, pick the physical plate,
proposed from the tree group or the ground truth, or create one: the photos are searched in
the background), the matches of a photo below its readings
(outline in the photo, template and photo side by side with the matched points; confirm,
reject, click to zoom), chip "≈ name" and filters "visual match to review" / "any visual
match" in the list; matched photos appear under their plate in the tree and on the map.

## The result

    uv run export-plates                      # -> data/export/plates.csv, data/export/plates.gpx
    uv run export-plates --status confirmed   # only confirmed estimates (repeatable)

One row per physical plate: the estimated position from the photos with its status
(confirmed / single / conflict, [physical-plates.md](docs/physical-plates.md)), the
reading it comes from, photos (agreeing), ground-truth images, the cache waypoint of a
listed plate and its distance, official coordinates and their distance where entered, and
the image ids, and the photos recognised by visual matching (`matched_photos`). The GPX has
one waypoint per plate with a position (green flag: confirmed).

The review page (`gps-plate-reader`) has two views, switched at the top (or `m`):
**Map** shows every physical plate at its estimate (colour: status; black ring: listed in
the cache), with a filterable list on the left and CSV/GPX download of the statuses shown.
Selecting a plate draws its single readings (hollow and joined by a dashed line: more than
30 m off), the cache waypoint and the official position; its popup opens an image in
**Details** (the review page described above) or the plate's edit dialog, and "map" next to a
physical plate in Details shows it on the map. The map loads Leaflet and the OpenStreetMap
tiles from the internet; Details works offline.

## Development

    uv run pytest

Code layout (`src/gps_plate_reader/`):

| Module | Role |
|---|---|
| `gpx_import.py`, `download.py`, `images.py` | GPX import, image download, image handling |
| `vlm.py` | Ollama calls, prompts (`PROMPT_VERSION`), detection and reading |
| `extract.py` | `extract-plates` / `reparse-plates`: runs, storage, per-plate assessment |
| `parse_coords.py` | deterministic parsing, conversion and cross-check |
| `sightings.py` | linking photos to physical plates, estimates |
| `places.py` | place consistency check, `fetch-geodata` |
| `pixel_quality.py` | `pixel-quality`: pixel quality of the stored plates (OpenCV, numpy) |
| `truth.py` | `ground-truth`: ground truth per plate in a photo, scoring of readings |
| `truth_app.py`, `truth_ui/` | `gps-plate-reader`: local review page with map (stdlib HTTP server, plain JS, Leaflet) |
| `export.py` | `export-plates`: the result per physical plate as CSV and GPX |
| `visual_match.py` | `match-plates`: recognise a physical plate in photos by its look (OpenCV SIFT) |
| `db.py`, `schema.sql` | schema, migrations |

Rules:
- **Parser change:** add a test case (ideally from a real transcription), run `uv run pytest`,
  then `uv run reparse-plates` to apply it to the stored readings. No model run needed.
- **Prompt change:** bump `PROMPT_VERSION` in `vlm.py`. It is part of `ALGO_VERSION`
  (`<package version>-<prompt version>`), so images are read again with the new prompt.
  Changing the package version in `pyproject.toml` has the same effect: don't change it
  during a long run unless every image should be read again.
- **Schema change:** update `schema.sql` (new databases), add a migration to `MIGRATIONS` in
  `db.py`, bump `SCHEMA_VERSION`, add a migration test in `tests/test_extract.py` and the
  history in [docs/database.md](docs/database.md#schema-versions-and-migrations). Back up
  `data/plates.sqlite` before running the new code on it.
- **Docs:** open tasks go into [BACKLOG.md](BACKLOG.md) (one line each); design and findings
  into the matching topic document in `docs/`.
- `num_gpu` is machine-specific: this PC needs `0` (default), an NVIDIA machine `-1`.
