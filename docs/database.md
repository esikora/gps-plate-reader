# Database

One SQLite file, `data/plates.sqlite` (ignored by git). The schema is defined in
[`src/gps_plate_reader/schema.sql`](../src/gps_plate_reader/schema.sql) and applied by
`db.connect()`, which also upgrades older files (see [Versions](#schema-versions-and-migrations)).
How the values are produced: see "How it works" in the [README-DEV](../README-DEV.md#how-it-works) and the topic documents linked there.

Conventions: timestamps are ISO-8601 UTC text; booleans are INTEGER 0/1; NULL in a flag means
"not determined yet"; decimal values from plates are kept as text where nothing may be
rounded (`coordinate.parsed`).

## Overview

```mermaid
erDiagram
    cache ||--o{ waypoint : "stations"
    cache ||--o{ log_entry : "logs"
    cache ||--o{ image : "listing + log images"
    log_entry ||--o{ image : ""
    waypoint }o--o| reference_point : "station of"
    reference_point ||--o{ reference_point_alias : ""
    image ||--o{ extraction : "runs"
    extraction ||--o{ plate : "sightings"
    image ||--o{ plate : ""
    plate }o--o| reference_point : "shows"
    plate ||--o{ coordinate : "values read"
    coordinate }o--o| reference_point : ""
    reference_point |o--o| coordinate : "est_coordinate_id"
    image ||--o{ ground_truth : "seen by reviewers"
    reference_point ||--o{ match_template : "looks like"
    image ||--o{ match_template : "cut from"
    image ||--o{ visual_match : "recognised in"
    visual_match }o--|| reference_point : ""
    image ||--o{ image_tag : "tags"
    image ||--o{ qr_code : "QR codes"
    image ||--o| qr_scan : "scanned"
```

Three layers:

| Layer | Tables | Written by |
|---|---|---|
| Sources | `cache`, `waypoint`, `log_entry`, `image` | `import-gpx`, `download-images` |
| Physical plates | `reference_point`, `reference_point_alias` | `import-gpx` (stations), `sightings.update_groups` (discovered plates, estimates), manual edits |
| Results | `extraction`, `plate`, `coordinate` | `extract-plates`, `reparse-plates` |
| Ground truth | `ground_truth` | `ground-truth add`, by a person or a model |
| Visual matching | `match_template`, `visual_match` | `match-plates`, review page |
| Image extras | `image_tag`, `qr_scan`, `qr_code` | review page (tags); `import-photos`, `download-images`, `reparse-plates` (QR) |

## Sources

### `cache`
The geocache listing (one row, GCBJ5Y4): `gc_code` (key), `name`, `owner`, `cache_type`,
`lat`/`lon`, `placed_at`, `url`, `short_description`, `long_description` (HTML),
`source_file`, `imported_at`.

### `waypoint`
Child waypoints of the listing (GSAK). For this cache they are the virtual stations, i.e. the
known plate locations.

| Column | Meaning |
|---|---|
| `code` | key, e.g. `01BJ5Y4` |
| `lat`, `lon` | station position from the listing (used for linking within 300 m) |
| `comment` | e.g. "Sachsen Freiberg"; split into the reference point's name, city, state |
| `reference_point_id` | the station's physical plate |

### `log_entry`
`log_id` (geocaching.com id), `cache_code`, `log_date`, `log_type`, `author`, `author_id`,
`text`.

### `image`
One row per image URL. `source`: `listing` (photo of the cache listing), `log` (`log_id`
set) or `local` (own photo registered with `import-photos`: no cache, no log, URL
`local:<folder>/<file>`, read in place from `local_path`). The review page groups images by
the folder their file lies in (`photos.folder_of`), e.g. `GCBJ5Y4` or the folder of the own
photos.

| Column | Meaning |
|---|---|
| `name`, `description` | label given by the uploader |
| `url` (unique), `file_name`, `guid` | origin |
| `downloaded`, `downloaded_at`, `local_path`, `download_error` | download state |
| `sha256` | identifies byte-identical files (re-uploads): read once per run, counted as one photo |
| `width`, `height` | pixels |
| `contains_plate` | 1/0 from the latest extraction, NULL = unknown |
| `extraction_done` | an extraction has been stored |
| `rotation` | turn for viewing, degrees clockwise (0, 90, 180, 270), set with ⟲ / ⟳ on the review page for all copies of the file. Display only: stored pixel coordinates (plates, ground truth, templates, matches, QR codes) stay in the photo as loaded with its EXIF orientation; `export-photos` writes the photo turned |

### `image_tag`
Free tags typed on the review page (`tags.py`), e.g. who is on a photo; nothing is
predefined. Primary key (`image_id`, `tag`); `added_at`, `added_by`. A new tag takes the
spelling already in use (case-insensitive). Removing a tag removes it from all copies of
the same file. `export-photos --tag A --tag B --to <folder>` copies the photos with A or B.

### `qr_scan`, `qr_code`
QR codes found in a photo (`qr.py`, OpenCV, no model). `qr_scan`: one row per scanned
photo (`version` = `qr.QR_VERSION`, `scanned_at`, `found`); photos are scanned again when
the version changes. `qr_code`: `text` (decoded content, usually a URL; unique per photo)
and `polygon` (corners, pixels of the upright photo, like `plate.polygon`). The plate a
code belongs to is derived when shown: the plate whose outline holds the code's centre
(with one plate and no outline, that plate).

## Physical plates

### `reference_point`
One row per physical plate.

| Column | Meaning |
|---|---|
| `name` (unique) | stations: from the waypoint comment; discovered: the place named on the plate, else the nearest place, else `unlisted <lat> <lon>` (` (2)` if taken); may be renamed by hand (review page: "edit"; then never overwritten, so a name that looks generated, `<city> (n)` or `unlisted …`, is refused there) |
| `official_name`, `city`, `state`, `country`, `operator`, `status`, `notes` | descriptive, filled by import or by hand |
| `official_lat`, `official_lon`, `official_system`, `official_source` | true coordinates, only from an official source |
| `official_text` | the official coordinates as published when not in decimal degrees (UTM, degrees and minutes), e.g. `32U 675740,70 5405454,80`; `official_lat`/`official_lon` are converted from it with the plate parser (`truth_app.official_position`; also a bare zone number: `32 675740,70 5405454,80`), in the datum of `official_system` (default ETRS89) |
| `origin` | `listing` (a station of the cache) or `discovered` (found only in photos) |
| `est_lat`, `est_lon` | best estimate from all sightings |
| `est_status` | `confirmed` / `single` / `conflict` (see [physical-plates.md](physical-plates.md)) |
| `est_coordinate_id` | the coordinate row the estimate was taken from |
| `photos` | distinct photos (by SHA-256) showing the plate |
| `supporting_photos` | photos with a reading that agrees with the estimate |

The `est_*`, `photos` and `supporting_photos` columns are recomputed by
`sightings.update_groups`; do not edit them. Discovered points without sightings are
deleted, unless `status`, `notes` or `official_lat` is set or ground-truth rows, templates
or visual matches refer to them. A plate made by hand on the review page is `discovered`
with "(created by …)" in `notes`.

### `reference_point_alias`
Alternative names used in logs ("Rostock I", "Berlin Hbf") for search: `alias`
(case-insensitive), `reference_point_id`.

## Results

### `extraction`
One row per run of an algorithm on an image. Runs are never overwritten, so models, prompts
and versions can be compared.

| Column | Meaning |
|---|---|
| `algo`, `algo_version` | `ollama-vlm`, `<package version>-<prompt version>`, e.g. `0.1.0-p4` |
| `model`, `model_digest`, `runtime_version` | Ollama tag, exact weights, `ollama 0.40.16` |
| `settings` | JSON: `mode`, `prompt_version`, `temperature`, `num_ctx`, `num_gpu`, `num_predict`, `detect_num_predict`, `think`, `detect_max_side`, `read_max_tokens`, `read_min_side`, `crop_margin` |
| `status` | `ok` (plate found), `no_plate`, `error` |
| `contains_plate` | 1/0 |
| `raw_output` | JSON, see below; on errors the diagnostics (prompt, stats, partial answer) |
| `error` | error message |
| `duration_ms` | wall time for the image |
| `model_calls`, `load_ms`, `prompt_tokens`, `prompt_ms`, `output_tokens`, `output_ms` | Ollama's timings, summed over all calls (prompt = mostly image tokens) |

`raw_output` of a successful run:

```json
{"detect": {"prompt": "...", "answer": {"plates": [{"bbox_2d": [], "corners": [],
            "confidence": "high", "text": "..."}]}, "stats": {}, "sent_size": [1024, 768]},
 "read":   [{"prompt": "...", "answer": "transcription", "stats": {}, "box_px": [],
             "corners_px": [], "crop": "perspective", "sent_size": [1811, 1175]}]}
```

`read` has one entry per read call (two when the box crop was tried after the perspective
crop).

### `plate`
One row per **sighting**: a plate found in an image by one extraction run.

| Column | Meaning |
|---|---|
| `extraction_id`, `image_id` | where it was found |
| `polygon` | JSON `[[x,y],…]` in original image pixels: the corners (perspective crop) or the box |
| `crop_method` | `perspective` or `box`: the crop the kept reading came from |
| `detect_confidence` | task 1: `high` / `medium` / `low` |
| `preview_text` | task 1: text read at low resolution |
| `plate_text` | task 2: the transcription that is parsed |
| `title` | unused since prompt p3 |
| `quality` | 0–1 heuristic ([parsing.md](parsing.md#per-plate-assessment-extractpy)) |
| `preview_check_m` | distance preview coordinate ↔ full reading |
| `cross_check` | `ok` / `warn` / `mismatch` / `repaired` (mismatch explained by a unique one-digit repair; the misread coordinate carries `repair`) / NULL (nothing to compare) |
| `warnings` | JSON list of parser warnings |
| `reading_status` | this reading alone: `confirmed` / `single` (one format, or cross-check `repaired`) / `conflict` / `none` |
| `reference_point_id` | the physical plate this sighting shows |
| `link_method` | `waypoint` / `coordinate` / `text` / `truth` (a ground-truth row names the physical plate) / `photo` (the photo's GPS position) / `manual`; set a link by hand with `manual`, it is kept |
| `group_check` | `agrees` / `differs` with the plate's estimate (NULL without valid coordinate) |
| `pixel_quality` | JSON metrics of the plate in its photo: `v` (measuring version), `plate_w`, `plate_h`, `plate_px`, `char_px`, `small_px`, `chars`, `sizes` (`[[height px, characters, rows], …]`), `edge_px`, `effective`, `contrast`, `glare` ([plate-reading.md](plate-reading.md#pixel-quality)); NULL without polygon or image file |
| `pixel_class` | `unreadable` / `impaired` / `readable` / `unknown` (no text rows found), from `pixel_quality` with the current (provisional) thresholds |

`quality`, `preview_check_m`, `cross_check`, `warnings` and `reading_status` are recomputed
by `reparse-plates`; the link columns by `update_groups`. `pixel_quality` is measured once
(again only for a new `PQ_VERSION` or `pixel-quality --remeasure`); `pixel_class` is
recomputed from it by every `reparse-plates`.

### `coordinate`
One row per coordinate value: a lat/lon pair or a zone/easting/northing triple. All values
found on a plate are stored, valid or not.

| Column | Meaning |
|---|---|
| `origin` | `plate` (a reading of a plate) or `exif` (the GPS position of the photo, `image_id` only: no plate, no reference point; `parsed` holds `accuracy_m`, `altitude_m`, `taken_at`); `log_text`, `listing_text` planned |
| `image_id`, `plate_id`, `log_id` | source |
| `reference_point_id` | copied from the plate |
| `source_text` | the text the value was parsed from |
| `format` | `DD`, `DMM`, `DMS`, `UTM` (`MGRS` reserved) |
| `coord_system`, `epsg` | datum as printed; resolved CRS (4258 ETRS89, 25832/25833 UTM, 4326 WGS84) |
| `parsed` | JSON with the exact components as text, e.g. `{"lat": {"hemi": "N", "deg": "54", "min": "05", "sec": "18.01434"}, "lon": {}}` or `{"zone": 32, "letter": "U", "band": "U", "hemisphere": "N", "easting": "705061.388", "northing": "5997896.517"}` |
| `lat`, `lon` | decimal degrees |
| `valid`, `parse_error` | 1 if converted; otherwise the reason |
| `cross_check_m` | distance between the plate's compared geographic/UTM pair (same on both rows) |
| `estimate_m` | distance to the reference point's estimate: shows which value of a plate is misread |
| `place_check` | `consistent` / `contradicts`: does the reading lie where its plate or log says (state, agency, place)? NULL = nothing named or no geodata ([physical-plates.md](physical-plates.md)) |
| `place_note` | the reason, e.g. `plate names Bayern; reading in outside Germany`, `log names Bremerhaven (1 km)` |
| `repair`, `repaired_lat`, `repaired_lon` | misread value of a plate with `cross_check` `repaired`: the digit change (`longitude.min 03.055 → 08.055 (3→8)`) and the position with it; `lat`/`lon` stay as read |

Coordinate rows are deleted and re-created by `reparse-plates`.

## Ground truth

### `ground_truth`

How to record it: [ground-truth.md](ground-truth.md).

What a person or a model sees on one plate of a photo (`uv run ground-truth add …` /
`list`): the reference for scoring model readings. One row per reviewer and plate;
`reparse-plates` never changes it.

| Column | Meaning |
|---|---|
| `image_id`, `plate_no` | the photo; the plate in it in reading order (row by row from the top, left to right). `plate_no` 0 with `has_plate` 0: a photo without a plate |
| `region` | optional polygon in image pixels |
| `reviewed_at`, `reviewer`, `reviewer_kind` | ISO-8601 UTC; a person's name or a model id; `human` / `model` |
| `basis` | what was looked at: `photo`, `crop` (the plate at full resolution), `text` (transcription only) |
| `has_plate` | 1 / 0; NULL = can't tell |
| `coordinates_printed` | 1 / 0 (e.g. a bronze disc without coordinates); NULL = can't tell |
| `legible` | are the coordinates legible: `yes`, `partly`, `no` |
| `text` | the printed text as the reviewer reads it (coordinates, names). An illegible character is `?` (`52° 21,7?63'`), a probable one `[8?]`; with `?` the row has no lat/lon and is scored by range (below) |
| `lat`, `lon` | parsed from `text` like a transcription, if it holds a coordinate |
| `printed_names` | names as printed on the plate: town, state, agency (`Landeshauptstadt Kiel; LGB`), `;`-separated |
| `place` | where the plate is, from any source (e.g. a note in the photo; say which in `notes`) |
| `reference_point_id` | the physical plate, if known |
| `notes` | free text |

View `v_ground_truth`: the row that counts per plate (human before model, then the most
recent). All rows stay, so disagreements between reviewers remain visible. A row applies to
every image with the same file content (`sha256`; the same photo attached to two logs):
`image_id` is the image it applies to, `source_image_id` the one it was recorded on.
`region` holds the true corners (top left, top right, bottom right, bottom left), drawn in
the review page.

**Scoring** (`uv run ground-truth evaluate [--model] [--algo-version] [--details]`, computed,
not stored): each model reading of a reviewed photo is paired with a truth plate, by
position (a coordinate within 1 km), else by region (the detected polygon and the true
`region` share at least half of the smaller area), else by number (the k-th detected plate
in reading order ↔ `plate_no` k; this assumes the model found every plate before it), and
gets a verdict. Only the coordinates count: an invented text without a parseable coordinate is
`ok_none`. A partly legible truth (`?` in the text) is scored by range: every `?` filled
with 0 and with 9 (5 where 9 is impossible) spans the area the position can lie in; a reading
inside it (plus tolerance) is `correct`, one outside `misread`. A `?` in the degrees makes the
range large, so the verdict then only says "consistent with the legible digits".
Separately, the printed names are looked for in each transcription (`names`:
found / partly / missed; words of 6+ letters may differ in one letter): the place check
depends on them.

`uv run ground-truth places` runs the place check (`places.py`) on the true position and the
printed names, without any model: every row must come out `consistent`. Anything else points
to a gap in the gazetteer or the state table (e.g. a missing agency abbreviation).

| Verdict | Meaning |
|---|---|
| `correct` | every valid coordinate of the reading matches the truth (within the printed precision of both, at least 5 m) |
| `partly` | some match, some don't (e.g. one format misread) |
| `misread` | none match |
| `missed` | coordinates legible, the reading has none |
| `not_detected` | a truth plate with legible coordinates that no reading of the run covers |
| `invented` | coordinates in the reading, but the truth says not legible, none printed, or no plate |
| `ok_none` | nothing legible and nothing read |
| `false_plate` | a reading where there is no plate (without coordinates) |
| `unscored` | no truth row for this plate, or the truth has no coordinate to compare |

## Visual matching

Photos recognised as showing a physical plate by their look (`visual_match.py`,
[physical-plates.md](physical-plates.md#visual-matching-photos-without-readable-text)).
Not touched by `reparse-plates`; a match adds a photo, never a coordinate.

### `match_template`
A cut-out of one photo that shows a physical plate: `reference_point_id`, `image_id`, `box`
(JSON `[x0, y0, x1, y1]`, pixels of the upright photo), `name`, `created_by`, `created_at`.

### `visual_match`
One row per photo and physical plate (primary key `image_id`, `reference_point_id`): the best
template (`template_id`), `inliers` (the score: matched points that fit one perspective
mapping), `matches` (points passing the ratio test), `quad` (the template's outline in the
photo), `pairs` (sample of matched point pairs `[tx, ty, x, y]` for the review page),
`algo_version`, `matched_at`; `verdict` `confirmed` / `rejected` with `reviewer` and
`reviewed_at`. Without a verdict, `inliers >= MATCH_ACCEPT` (40) counts as a photo of the plate,
15–39 is a candidate for review. A run replaces the scores of the plates it searched and keeps
verdicts.

## Views

| View | Content |
|---|---|
| `v_image_latest` | each image with its latest extraction and plate(s), incl. `reading_status`, `group_check` |
| `v_reference_point_sightings` | all coordinates linked to a reference point, with log author and date |
| `v_reference_point_summary` | one row per physical plate: estimate, status, format and text of the estimate, photos, supporting photos, sightings, differing sightings |

## Example queries

```sql
-- physical plates and how well they are established
SELECT name, origin, est_status, est_lat, est_lon, photos, supporting_photos
FROM v_reference_point_summary WHERE sightings > 0 ORDER BY est_status, name;

-- work for a second model: plates whose estimate is not confirmed
SELECT p.image_id, r.name, r.est_status
FROM plate p JOIN reference_point r USING (reference_point_id)
WHERE r.est_status <> 'confirmed';

-- misread values: coordinates far from their plate's estimate
SELECT c.image_id, c.format, c.source_text, round(c.estimate_m) AS off_m
FROM coordinate c WHERE c.estimate_m > 50 ORDER BY off_m DESC;

-- model comparison on the same images
SELECT e.model, count(*) AS plates, sum(p.reading_status = 'confirmed') AS confirmed,
       round(avg(e.duration_ms) / 1000) AS avg_s
FROM plate p JOIN extraction e USING (extraction_id) GROUP BY e.model;

-- link a sighting by hand (kept by all recomputations), then regroup
UPDATE plate SET reference_point_id = 5, link_method = 'manual' WHERE plate_id = 42;
-- uv run reparse-plates
```

## Schema versions and migrations

The version is stored in `PRAGMA user_version`. `db.connect()` runs the steps in
`db.MIGRATIONS` from the file's version up to `SCHEMA_VERSION`, then re-applies
`schema.sql` (everything uses `IF NOT EXISTS`, so dropped views are recreated). A file newer
than the code is refused. Back up the file before upgrading
(`data/plates.sqlite.bak-*`, ignored by git).

| Version | Change |
|---|---|
| 1 | initial schema |
| 2 | `coordinate.format` `DDM` renamed to `DMM` |
| 3 | `extraction`: `model_digest`, `runtime_version`, `settings` |
| 4 | `extraction`: timing breakdown |
| 5 | `plate`: `detect_confidence`, `preview_text`, `crop_method`, `preview_check_m` (prompt p3) |
| 6 | sighting groups: `reference_point.origin` and `est_*`, `photos`, `supporting_photos`; `plate.cross_check`, `warnings`, `reading_status`, `link_method`, `group_check`; `coordinate.estimate_m`; view `v_reference_point_summary` |
| 7 | `coordinate.place_check`, `place_note` (place consistency) |
| 8 | table `review` |
| 9 | `review` replaced by `ground_truth` (one row per reviewer and plate in the photo; verdicts computed by `ground-truth evaluate`), view `v_ground_truth` |
| 10 | `v_ground_truth` applies a row to all images with the same file (`sha256`) |
| 11 | `plate.link_method` `truth` (column re-created for the CHECK; views re-created) |
| 12 | `plate.pixel_quality`, `pixel_class` (filled by `reparse-plates` or `pixel-quality`) |
| 13 | `plate.cross_check` `repaired` (column re-created for the CHECK; views re-created); `coordinate.repair`, `repaired_lat`, `repaired_lon` (filled by `reparse-plates`) |
| 14 | tables `match_template`, `visual_match` (visual matching; new tables only) |
| 15 | `image.source` `local` and `cache_code` NULL for own photos (table re-created for the CHECKs, rows and ids kept; views re-created) |
| 16 | `plate.link_method` `photo` (column re-created for the CHECK; views re-created); photo positions as `coordinate` rows with origin `exif` (filled by `reparse-plates`) |
| 17 | new tables `image_tag`, `qr_scan`, `qr_code` (no migration step; QR codes filled by `reparse-plates`) |
| 18 | `image.rotation` (added column, default 0) |
| 19 | `reference_point.official_text` (added column) |
