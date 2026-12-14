# gps-plate-reader: developer guide

How the pipeline works, where the design is documented, and the rules for changes. User
documentation (setup, usage, review page): [README.md](README.md). Open tasks:
[BACKLOG.md](BACKLOG.md).

## How it works

From a geocacher's photo to a checked coordinate of a survey plate:

```mermaid
flowchart TD
  gpx[GSAK GPX export] -- import-gpx --> db[(SQLite: cache, logs,<br>image URLs, station waypoints)]
  db -- download-images --> img["data/images/&lt;GC code&gt;/*.jpg"]
  img -- extract-plates --> t1[task 1: detect plates] --> t2[task 2: read each plate] --> parse[parse]
  parse --> store[(store per image)]
  store -- "reparse-plates: parse stored texts again" --> parse
  store --> groups[sighting groups: link plates to physical plates,<br>estimate one coordinate per physical plate]
  groups -- export-plates --> out[data/export/plates.csv, plates.gpx]
  groups -. gps-plate-reader .-> map[review page with map]
```

| Topic | Document |
|---|---|
| Detecting and reading a plate with the VLM (tasks 1 and 2, crop, model settings, pixel quality) | [plate-reading.md](docs/plate-reading.md) |
| Parsing the text, formats, cross-check, digit repair, per-plate assessment, sample ground truth | [parsing.md](docs/parsing.md) |
| Physical plates: linking photos to stations and unlisted plates, cross-validating readings across photos, visual matching | [physical-plates.md](docs/physical-plates.md) |
| Database schema, views, queries, migrations | [database.md](docs/database.md) |
| Ground truth: recording conventions, scoring of model readings | [ground-truth.md](docs/ground-truth.md) |
| Model choice, fallback models, measured results | [model-evaluation.md](docs/model-evaluation.md) |
| PaddleOCR as second reader: test plan and results (not adopted) | [ocr-second-reader.md](docs/ocr-second-reader.md) |
| Local model runtime, versions, hardware | [ollama-setup.md](docs/ollama-setup.md) |

### Principles

- **The model only reads; Python decides.** The vision language model (VLM) transcribes
  text. Format detection, conversion to decimal degrees and all checks are deterministic
  Python (regular expressions + `pyproj`), so results are reproducible and testable. An LLM
  may interpret unparseable text later, but only by pointing to verbatim pieces.
- **Everything runs locally** (Ollama on the CPU), no image leaves the PC.
- **Keep the raw material.** Prompts, model answers, settings, model digest and timings are
  stored with every run, so results can be re-parsed or compared without re-running the model.
- **Use redundancy for checking.** Most plates print the same point twice (geographic and
  UTM); most plates appear in several photos. Both are used to find misread digits.

### Sources

- `import-gpx` reads the GSAK export of cache GCBJ5Y4: listing, logs, image URLs and the
  child waypoints. Each waypoint with a comment ("Sachsen Freiberg") is a station of the
  listing and becomes a `reference_point` (origin `listing`). Re-running is safe;
  download and extraction state is preserved.
- `download-images` fetches the full-size images (`_l` thumbnail suffix stripped; 482
  downloaded, 474 distinct files by SHA-256). Failures are stored in `download_error` and
  retried on the next run.
- **No GPS positions in the photos:** 51 images carry an EXIF GPS block, but it is empty
  (version tag only); the photo platform strips positions on upload. Own photos registered
  with `import-photos` usually do carry one: `exif.py` stores it as a check (plausibility,
  tie-break, linking; never in the estimate):
  [physical-plates.md](docs/physical-plates.md#photo-positions-exif-gps).
- **QR codes** (`qr.py`): OpenCV's ArUco-based QR detector at full and half size, no
  model. `import-photos`, `download-images` and `reparse-plates` scan photos not scanned
  with the current `QR_VERSION` (all 519 photos: about 80 s once). 38 photos carry codes,
  22 different texts: mostly the provider's page (state survey offices, districts,
  cities), the Bavarian plate its own page (`ldbv.bayern.de/service/qrcode/005.html`);
  Saxon plates often carry two or three (state, district, city). A code belongs to the
  plate whose outline holds its centre; the codes are shown, exported (CSV column
  `qr_codes`, GPX `<link>`) and not used by any check.
- `import-photos <folder>` registers own photos (image `source` `local`, no cache, no log,
  URL `local:<folder>/<file>`); they are read in place. The review page lists every image
  under the name of the folder its file lies in (`photos.folder_of`), so the folder filter
  follows the folders. HEIC/HEIF opens through `pillow-heif` (registered in `vlm.py`); the
  server sends it to the browser as an upright JPEG.
- **Place names** for the plausibility check: German state outlines (BKG, via geoBoundaries,
  [dl-de/by-2-0](https://www.govdata.de/dl-de/by-2-0)) and places with 1000+ inhabitants
  ([GeoNames](https://www.geonames.org) cities1000, CC BY 4.0), fetched with `fetch-geodata`
  into `data/geo/`.

## Commands in more detail

**Parse again** (`reparse-plates`): parses the stored transcriptions and the ground-truth
texts again after parser changes (no model needed), measures the pixel quality of plates not
measured yet, regroups the sightings into physical plates and prints one line per plate.

**Pixel quality:**

    uv run pixel-quality              # measure plates not measured yet, report
    uv run pixel-quality --remeasure  # measure all again (~1.5 min)
    uv run pixel-quality --ids 27 465

How much detail each plate has in its photo: text sizes, character height, edge width (no
model). Stored per plate (`plate.pixel_quality`, `pixel_class`: unreadable / impaired /
readable / unknown, provisional thresholds). `extract-plates` measures new plates,
`reparse-plates` the ones not measured yet and recomputes every class from the stored
metrics. The command also writes `data/pixel_quality.csv` and prints the medians per
outcome group for calibrating the thresholds:
[plate-reading.md](docs/plate-reading.md#pixel-quality-stored-and-shown-not-yet-used-by-any-rule).

**Ground truth on the command line:**

    uv run ground-truth add --image 102 --plate-no 3 --reviewer "Name" --basis crop --has-plate yes --printed yes --legible no --place Hannover
    uv run ground-truth add --image 411 --reviewer "Name" --basis photo --has-plate yes --printed yes --legible yes --text "50° 12' 10\" N 09° 11' 25\" E" --names "Barbarossastadt Gelnhausen; Amt für Bodenmanagement Büdingen" --place Gelnhausen
    uv run ground-truth list
    uv run ground-truth evaluate --details
    uv run ground-truth places
    uv run ground-truth repairs

Records what a reviewer sees on a plate of a photo (table `ground_truth`, one row per
reviewer; [database.md](docs/database.md#ground-truth)); `--text` is the printed text as
read, a coordinate in it is stored as lat/lon. `evaluate` scores the model readings of the
reviewed photos: correct, misread, invented, missed, …, and whether the printed names were
read. `places` tests the place check on the true positions and names; `repairs` checks the
digit repairs against the reviewed positions. Conventions:
[ground-truth.md](docs/ground-truth.md).

**Visual matching:**

    uv run match-plates template add --plate Rostock --image 15 --box 300 350 1400 1300 --name socket
    uv run match-plates run [--plate Rostock]       # all photos, ~3 min on the CPU
    uv run match-plates list [--all]                # --all: also candidates and rejected

A template (a cut-out of one photo with the plate and its surroundings) is searched in every
photo (SIFT, ratio test, RANSAC). From 40 matched points a photo counts as a photo of the
plate, 15–39 waits for review; verdicts survive new runs:
[physical-plates.md](docs/physical-plates.md#visual-matching-photos-without-readable-text).

## Review page internals

- `truth_app.py` is a stdlib HTTP server bound to 127.0.0.1; `truth_ui/` is plain JS and CSS
  without a build step (Leaflet 1.9.4 from unpkg with SRI hashes, for the map only).
- The photo viewer is one SVG: photo and overlay sit in a group `#turn` carrying
  `image.rotation`, so overlays use photo pixels whatever the turn. The view box and the
  pointer are in the turned frame: `toImage()` maps a pointer to photo pixels, `toView()`
  a photo point to the view (zooming to it); labels are turned back to stay upright.
- "Regroup" runs `sightings.update_groups` with the code the server was started with. If
  the Python files changed since, the top bar says so: restart the server, then
  `uv run reparse-plates`. A regroup takes under a second once the server has filled its
  caches in the background (a few seconds after start).
- Visual matching runs as a background job in the server (`MatchJob`), polled by the page.
- A name set in the plate dialog is kept by every regroup; plates made by hand are
  `discovered` with "(created by …)" in their notes, so a regroup keeps them.

## Development

    uv sync
    uv run pytest

If `uv sync` fails with "access denied", a running `gps-plate-reader` server holds the
executable: stop it, sync, start it again.

Code layout (`src/gps_plate_reader/`):

| Module | Role |
|---|---|
| `gpx_import.py`, `download.py`, `images.py` | GPX import, image download, image handling |
| `photos.py` | `import-photos`: own photos from a local folder; the folder of an image |
| `exif.py` | photo positions (EXIF GPS): read and store; used by `sightings.py` and the review page |
| `qr.py` | QR codes in the photos (OpenCV): scan, store, which plate a code lies on |
| `tags.py` | free tags on images; `export-photos` |
| `vlm.py` | Ollama calls, prompts (`PROMPT_VERSION`), detection and reading |
| `extract.py` | `extract-plates` / `reparse-plates`: runs, storage, per-plate assessment |
| `parse_coords.py` | deterministic parsing, conversion and cross-check |
| `repair.py` | digit repair: which misread digit explains a cross-check mismatch |
| `sightings.py` | linking photos to physical plates, estimates |
| `places.py` | place consistency check, `fetch-geodata` |
| `pixel_quality.py` | `pixel-quality`: pixel quality of the stored plates (OpenCV, numpy) |
| `truth.py` | `ground-truth`: ground truth per plate in a photo, scoring of readings |
| `truth_app.py`, `truth_ui/` | `gps-plate-reader`: local review page with map |
| `export.py` | `export-plates`: the result per physical plate as CSV and GPX |
| `visual_match.py` | `match-plates`: recognise a physical plate in photos by its look (OpenCV SIFT) |
| `db.py`, `schema.sql` | schema, migrations |

Project context and working rules for coding agents: [AGENTS.md](AGENTS.md) (`CLAUDE.md`
imports it for Claude Code).

Experiments live on their own branches and are not merged; their findings go into `docs/`
on `main` (e.g. `paddleocr-test`: [ocr-second-reader.md](docs/ocr-second-reader.md)).

### Rules

- **Parser change:** add a test case (ideally from a real transcription), run `uv run pytest`,
  then `uv run reparse-plates` to apply it to the stored readings. No model run needed.
- **Prompt change:** bump `PROMPT_VERSION` in `vlm.py`. It is part of `ALGO_VERSION`
  (`<package version>-<prompt version>`), so images are read again with the new prompt.
  Changing the package version in `pyproject.toml` has the same effect: don't change it
  during a long run unless every image should be read again.
- **Schema change:** update `schema.sql` (new databases), add a migration to `MIGRATIONS` in
  `db.py`, bump `SCHEMA_VERSION`, add a migration test in `tests/test_extract.py` and the
  history in [docs/database.md](docs/database.md#schema-versions-and-migrations). Back up
  `data/plates.sqlite` before running the new code on it (`data/plates.sqlite.bak-*`).
- **Docs:** user-facing changes (commands, review page) go into [README.md](README.md);
  open tasks into [BACKLOG.md](BACKLOG.md) (one line each); design and findings into the
  matching topic document in `docs/` (new topic: new file, linked in the table above).
- **Data:** the database, photos, the GPX export and other personal data stay in `data/`
  and out of git.
- `num_gpu` is machine-specific: a PC whose AMD card crashes Ollama needs `0` (default), an
  NVIDIA machine `-1`.
