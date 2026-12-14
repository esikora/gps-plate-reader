-- GPS plate reader database schema (SQLite).
-- Applied by gps_plate_reader.db.connect(); version tracked in PRAGMA user_version.
-- Conventions: timestamps are ISO-8601 UTC text; booleans are INTEGER 0/1;
-- tri-state flags use NULL = "not determined yet".

-- ---------------------------------------------------------------------------
-- Source data (from the GPX export)
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS cache (
    gc_code           TEXT PRIMARY KEY,          -- e.g. GCBJ5Y4
    name              TEXT NOT NULL,
    owner             TEXT,
    cache_type        TEXT,
    lat               REAL,
    lon               REAL,
    placed_at         TEXT,
    url               TEXT,
    short_description TEXT,
    long_description  TEXT,                      -- HTML as in the listing
    source_file       TEXT,                      -- GPX file it was imported from
    imported_at       TEXT NOT NULL
);

-- Additional waypoints of the listing (GSAK child waypoints). For this cache they are
-- the virtual stations, i.e. known reference point locations.
CREATE TABLE IF NOT EXISTS waypoint (
    code               TEXT PRIMARY KEY,         -- e.g. 01BJ5Y4
    cache_code         TEXT NOT NULL REFERENCES cache(gc_code) ON DELETE CASCADE,
    lat                REAL,
    lon                REAL,
    comment            TEXT,                     -- <cmt>, e.g. "Sachsen Freiberg"
    description        TEXT,
    waypoint_type      TEXT,
    reference_point_id INTEGER REFERENCES reference_point(reference_point_id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS log_entry (
    log_id      INTEGER PRIMARY KEY,             -- geocaching.com log id
    cache_code  TEXT NOT NULL REFERENCES cache(gc_code) ON DELETE CASCADE,
    log_date    TEXT,
    log_type    TEXT,                            -- Found it, Write note, ...
    author      TEXT NOT NULL,
    author_id   INTEGER,                         -- geocaching.com finder id (stable across renames)
    text        TEXT
);
CREATE INDEX IF NOT EXISTS ix_log_entry_author ON log_entry(author);

-- One row per image URL: a photo of the cache listing (source 'listing'), of a log ('log',
-- log_id set), or an own photo from a local folder ('local', no cache; import-photos).
CREATE TABLE IF NOT EXISTS image (
    image_id         INTEGER PRIMARY KEY,
    guid             TEXT,                       -- gsak:iguid (for log images != file name)
    cache_code       TEXT REFERENCES cache(gc_code) ON DELETE CASCADE,   -- NULL for 'local'
    log_id           INTEGER REFERENCES log_entry(log_id) ON DELETE CASCADE,
    source           TEXT NOT NULL CHECK (source IN ('listing', 'log', 'local')),
    name             TEXT,                       -- label given by the uploader (if any)
    description      TEXT,
    url              TEXT NOT NULL UNIQUE,       -- 'local:<folder>/<file>' for own photos
    file_name        TEXT NOT NULL,
    -- download state
    downloaded       INTEGER NOT NULL DEFAULT 0 CHECK (downloaded IN (0, 1)),
    downloaded_at    TEXT,
    local_path       TEXT,
    sha256           TEXT,                       -- detects duplicates / re-uploads
    width            INTEGER,
    height           INTEGER,
    download_error   TEXT,
    -- processing summary (details live in extraction / plate)
    contains_plate   INTEGER CHECK (contains_plate IN (0, 1)),   -- NULL = unknown
    extraction_done  INTEGER NOT NULL DEFAULT 0 CHECK (extraction_done IN (0, 1)),
    -- turn for viewing, degrees clockwise, set on the review page (phones held flat over a
    -- plate often store the wrong orientation). Display only: stored pixel coordinates stay
    -- in the upright photo as loaded (EXIF orientation applied); export-photos applies it.
    rotation         INTEGER NOT NULL DEFAULT 0 CHECK (rotation IN (0, 90, 180, 270)),
    CHECK ((source = 'log') = (log_id IS NOT NULL)),
    CHECK ((source = 'local') = (cache_code IS NULL))
);
CREATE INDEX IF NOT EXISTS ix_image_log ON image(log_id);
CREATE INDEX IF NOT EXISTS ix_image_todo ON image(downloaded, extraction_done);

-- Free tags on images, typed by the reviewer (tags.py; e.g. who is on a photo). Nothing
-- predefined; the review page filters by them, export-photos copies tagged photos.
CREATE TABLE IF NOT EXISTS image_tag (
    image_id    INTEGER NOT NULL REFERENCES image(image_id) ON DELETE CASCADE,
    tag         TEXT NOT NULL,
    added_at    TEXT,
    added_by    TEXT,
    PRIMARY KEY (image_id, tag)
);
CREATE INDEX IF NOT EXISTS ix_image_tag_tag ON image_tag(tag COLLATE NOCASE);

-- QR codes found in a photo (qr.py, OpenCV; no model). Usually the provider's web page,
-- sometimes the page of the plate itself. Which plate one belongs to is derived from the
-- plate outlines when shown. qr_scan records which photos were searched.
CREATE TABLE IF NOT EXISTS qr_scan (
    image_id    INTEGER PRIMARY KEY REFERENCES image(image_id) ON DELETE CASCADE,
    version     INTEGER NOT NULL,                -- qr.QR_VERSION: scan again when it changes
    scanned_at  TEXT NOT NULL,
    found       INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS qr_code (
    qr_id       INTEGER PRIMARY KEY,
    image_id    INTEGER NOT NULL REFERENCES image(image_id) ON DELETE CASCADE,
    text        TEXT NOT NULL,                   -- decoded content, e.g. a URL
    polygon     TEXT,                            -- JSON [[x,y],...] corners, pixels of the upright photo
    UNIQUE (image_id, text)
);

-- ---------------------------------------------------------------------------
-- Reference points (the physical plaques)
-- ---------------------------------------------------------------------------

-- One row per physical plate: the listing's stations (origin 'listing', linked from
-- `waypoint`) and plates found only in photos (origin 'discovered', created and kept up to
-- date by sightings.update_groups). The est_* columns combine all sightings (plate rows)
-- of the point; they are recomputed, never typed in (official_* holds known truth).

CREATE TABLE IF NOT EXISTS reference_point (
    reference_point_id  INTEGER PRIMARY KEY,
    name                TEXT NOT NULL UNIQUE,    -- official name, else city (+ qualifier)
    official_name       TEXT,                    -- as published by the agency
    city                TEXT,
    state               TEXT,                    -- Bundesland
    country             TEXT NOT NULL DEFAULT 'DE',
    operator            TEXT,                    -- agency, e.g. GeoSN, LAiV-MV
    status              TEXT CHECK (status IN ('active', 'damaged', 'removed', 'unknown')),
    -- true coordinates, only if known from an official source
    official_lat        REAL,
    official_lon        REAL,
    official_system     TEXT,                    -- e.g. ETRS89
    -- as published when not in decimal degrees, e.g. '32U 675740,70 5405454,80' (UTM);
    -- official_lat/lon are converted from it (truth_app.official_position)
    official_text       TEXT,
    official_source     TEXT,                    -- URL / document reference
    notes               TEXT,
    origin              TEXT NOT NULL DEFAULT 'listing' CHECK (origin IN ('listing', 'discovered')),
    est_lat             REAL,                    -- best estimate from all sightings
    est_lon             REAL,
    -- confirmed: a sighting passed its own cross-check or 2+ photos agree; single: one
    -- reading only; conflict: readings disagree and nothing decides between them
    est_status          TEXT CHECK (est_status IN ('confirmed', 'single', 'conflict')),
    est_coordinate_id   INTEGER REFERENCES coordinate(coordinate_id) ON DELETE SET NULL,
    photos              INTEGER,                 -- distinct photos (sha256) showing the plate
    supporting_photos   INTEGER                  -- photos with a reading that agrees with est_*
);

-- Alternative names used in logs ("Rostock I", "Rostock II", "Berlin Hbf", ...) for search.
CREATE TABLE IF NOT EXISTS reference_point_alias (
    alias               TEXT NOT NULL COLLATE NOCASE,
    reference_point_id  INTEGER NOT NULL REFERENCES reference_point(reference_point_id) ON DELETE CASCADE,
    PRIMARY KEY (alias, reference_point_id)
);

-- ---------------------------------------------------------------------------
-- Extraction results
-- ---------------------------------------------------------------------------

-- One row per run of an algorithm on an image; keeps history so algorithms/versions
-- can be compared and re-run without losing earlier results.
CREATE TABLE IF NOT EXISTS extraction (
    extraction_id   INTEGER PRIMARY KEY,
    image_id        INTEGER NOT NULL REFERENCES image(image_id) ON DELETE CASCADE,
    algo            TEXT NOT NULL,               -- e.g. exif, ollama-vlm
    algo_version    TEXT NOT NULL,               -- version of our code / prompt
    model           TEXT,                        -- e.g. qwen3-vl:8b
    model_digest    TEXT,                        -- exact weights (tags can move)
    runtime_version TEXT,                        -- e.g. ollama 0.40.16
    settings        TEXT,                        -- JSON: mode, prompt version, options
    extracted_at    TEXT NOT NULL,
    status          TEXT NOT NULL CHECK (status IN ('ok', 'no_plate', 'error')),
    contains_plate  INTEGER CHECK (contains_plate IN (0, 1)),
    raw_output      TEXT,                        -- full model response (JSON) for re-parsing
    error           TEXT,
    duration_ms     INTEGER,                     -- wall time for the image (all passes)
    -- timing breakdown reported by the runtime, summed over all model calls of the run
    model_calls     INTEGER,                     -- 2 for detect + read of one plate, ...
    load_ms         INTEGER,                     -- loading the model into RAM
    prompt_tokens   INTEGER,                     -- input tokens (mostly image tokens)
    prompt_ms       INTEGER,                     -- processing the input (prefill)
    output_tokens   INTEGER,
    output_ms       INTEGER                      -- generating the answer
);
CREATE INDEX IF NOT EXISTS ix_extraction_image ON extraction(image_id);

-- A plate found in an image by an extraction run (an image may show several plates).
CREATE TABLE IF NOT EXISTS plate (
    plate_id            INTEGER PRIMARY KEY,
    extraction_id       INTEGER NOT NULL REFERENCES extraction(extraction_id) ON DELETE CASCADE,
    image_id            INTEGER NOT NULL REFERENCES image(image_id) ON DELETE CASCADE,
    polygon             TEXT,                    -- JSON [[x,y],...] in original image pixels
    quality             REAL CHECK (quality BETWEEN 0 AND 1),
    title               TEXT,                    -- e.g. "Kontrollpunkt für mobile Navigation"
    plate_text          TEXT,                    -- full verbatim transcription
    reference_point_id  INTEGER REFERENCES reference_point(reference_point_id) ON DELETE SET NULL,
    detect_confidence   TEXT CHECK (detect_confidence IN ('high', 'medium', 'low')),
    preview_text        TEXT,                    -- text read in the detection pass (low resolution)
    crop_method         TEXT CHECK (crop_method IN ('perspective', 'box')),
    preview_check_m     REAL,                    -- distance preview coordinate <-> full reading
    -- own cross-check geographic vs UTM; repaired = mismatch explained by a unique one-digit
    -- repair (the misread coordinate carries coordinate.repair)
    cross_check         TEXT CHECK (cross_check IN ('ok', 'warn', 'mismatch', 'repaired')),
    warnings            TEXT,                    -- JSON list from the parser
    -- this reading alone: confirmed = own cross-check ok, single = one format only or the
    -- cross-check repaired, conflict = own cross-check failed, none = no valid coordinate
    reading_status      TEXT CHECK (reading_status IN ('confirmed', 'single', 'conflict', 'none')),
    -- how reference_point_id was found; 'manual' links are never changed by the code
    link_method         TEXT CHECK (link_method IN ('waypoint', 'coordinate', 'text', 'truth', 'photo', 'manual')),
    group_check         TEXT CHECK (group_check IN ('agrees', 'differs')),  -- vs. the point's estimate
    -- pixel quality of the plate in its photo (pixel_quality.py): JSON metrics with the
    -- measuring version "v", and the class from them (provisional thresholds)
    pixel_quality       TEXT,
    pixel_class         TEXT CHECK (pixel_class IN ('unreadable', 'impaired', 'readable', 'unknown'))
);
CREATE INDEX IF NOT EXISTS ix_plate_image ON plate(image_id);
CREATE INDEX IF NOT EXISTS ix_plate_refpoint ON plate(reference_point_id);

-- One row per coordinate pair (lat/lon, or zone/E/N, or MGRS string).
-- Usually read from a plate; may also come from log or listing text.
CREATE TABLE IF NOT EXISTS coordinate (
    coordinate_id       INTEGER PRIMARY KEY,
    origin              TEXT NOT NULL CHECK (origin IN ('plate', 'exif', 'log_text', 'listing_text')),
    image_id            INTEGER REFERENCES image(image_id) ON DELETE CASCADE,
    plate_id            INTEGER REFERENCES plate(plate_id) ON DELETE CASCADE,
    log_id              INTEGER REFERENCES log_entry(log_id) ON DELETE CASCADE,
    reference_point_id  INTEGER REFERENCES reference_point(reference_point_id) ON DELETE SET NULL,
    source_text         TEXT NOT NULL,           -- verbatim, e.g. Breite: 54°05'18,01434"
    format              TEXT CHECK (format IN ('DD', 'DMM', 'DMS', 'UTM', 'MGRS')),
    coord_system        TEXT,                    -- as printed: ETRS89, WGS84, ...
    epsg                INTEGER,                 -- resolved CRS, e.g. 4258, 25832
    -- exact parsed components, decimal values kept as TEXT so nothing is rounded:
    -- DMS {"lat":{"hemi":"N","deg":"54","min":"05","sec":"18.01434"},"lon":{...}}
    -- UTM {"zone":32,"band":"U","hemisphere":"N","easting":"705061.388","northing":"5997896.517"}
    parsed              TEXT,
    -- derived (converted) values for search / comparison
    lat                 REAL,                    -- decimal degrees WGS84/ETRS89
    lon                 REAL,
    valid               INTEGER CHECK (valid IN (0, 1)),
    parse_error         TEXT,
    cross_check_m       REAL,                    -- distance to the other system on the same plate
    estimate_m          REAL,                    -- distance to the reference point's estimate
    -- does the reading lie where its plate / log says (places.py)? NULL = nothing named
    place_check         TEXT CHECK (place_check IN ('consistent', 'contradicts')),
    place_note          TEXT,                    -- e.g. 'plate names Bayern; reading in Hessen'
    -- misread value of a plate with cross_check 'repaired': the digit change and the result
    repair              TEXT,                    -- e.g. 'longitude.min 03.055 → 08.055 (3→8)'
    repaired_lat        REAL,
    repaired_lon        REAL,
    CHECK (image_id IS NOT NULL OR log_id IS NOT NULL OR origin = 'listing_text')
);
CREATE INDEX IF NOT EXISTS ix_coordinate_image ON coordinate(image_id);
CREATE INDEX IF NOT EXISTS ix_coordinate_refpoint ON coordinate(reference_point_id);

-- Ground truth: what a person or a model sees on one plate of a photo (truth.py,
-- `ground-truth`). One row per reviewer; v_ground_truth picks the row that counts.
-- Model readings are scored against it by `ground-truth evaluate` (nothing stored).
-- Not touched by reparse-plates.
CREATE TABLE IF NOT EXISTS ground_truth (
    truth_id            INTEGER PRIMARY KEY,
    image_id            INTEGER NOT NULL REFERENCES image(image_id) ON DELETE CASCADE,
    -- plate in the photo in reading order (rows from the top, left to right within a row);
    -- 0 = the photo as a whole, only with has_plate = 0 (no plate in it)
    plate_no            INTEGER NOT NULL DEFAULT 1 CHECK (plate_no >= 0),
    region              TEXT,                    -- optional JSON [[x,y],...] in image pixels
    reviewed_at         TEXT NOT NULL,           -- ISO-8601 UTC
    reviewer            TEXT NOT NULL,           -- person's name or model id (claude-opus-5-5)
    reviewer_kind       TEXT NOT NULL CHECK (reviewer_kind IN ('human', 'model')),
    basis               TEXT CHECK (basis IN ('photo', 'crop', 'text')),   -- what was looked at
    has_plate           INTEGER CHECK (has_plate IN (0, 1)),               -- NULL = can't tell
    coordinates_printed INTEGER CHECK (coordinates_printed IN (0, 1)),     -- NULL = can't tell
    legible             TEXT CHECK (legible IN ('yes', 'partly', 'no')),    -- the coordinates
    text                TEXT,                    -- printed text as read (coordinates, names)
    lat                 REAL,                    -- parsed from text (parse_coords), if any
    lon                 REAL,
    -- names as printed on the plate (town, state, agency), separated by ';'
    printed_names       TEXT,
    place               TEXT,                    -- where the plate is, from any source (see notes)
    reference_point_id  INTEGER REFERENCES reference_point(reference_point_id) ON DELETE SET NULL,
    notes               TEXT
);
CREATE INDEX IF NOT EXISTS ix_ground_truth_image ON ground_truth(image_id, plate_no);

-- The row that counts per plate of a photo: human before model, then the most recent.
-- A row applies to every image with the same file content (sha256): image_id is the image
-- it applies to, source_image_id the one it was recorded on.
CREATE VIEW IF NOT EXISTS v_ground_truth AS
SELECT * FROM (
    SELECT g.truth_id, j.image_id, g.image_id AS source_image_id, g.plate_no, g.region,
           g.reviewed_at, g.reviewer, g.reviewer_kind, g.basis, g.has_plate, g.coordinates_printed,
           g.legible, g.text, g.lat, g.lon, g.printed_names, g.place, g.reference_point_id, g.notes,
           ROW_NUMBER() OVER (
               PARTITION BY j.image_id, g.plate_no
               ORDER BY g.reviewer_kind = 'human' DESC, g.reviewed_at DESC, g.truth_id DESC) AS rank
    FROM ground_truth g
    JOIN image i ON i.image_id = g.image_id
    JOIN image j ON j.image_id = i.image_id OR (i.sha256 IS NOT NULL AND j.sha256 = i.sha256))
WHERE rank = 1;

-- ---------------------------------------------------------------------------
-- Convenience views
-- ---------------------------------------------------------------------------

-- Image with its latest extraction (flat view matching the original requirements).
CREATE VIEW IF NOT EXISTS v_image_latest AS
SELECT i.image_id, i.source, i.log_id, l.author, i.name, i.file_name, i.url,
       i.downloaded, i.contains_plate, i.extraction_done,
       e.extracted_at, e.algo, e.algo_version, e.model,
       p.polygon, p.quality, p.plate_text, p.reference_point_id, p.reading_status, p.group_check
FROM image i
LEFT JOIN log_entry l ON l.log_id = i.log_id
LEFT JOIN extraction e ON e.extraction_id = (
    SELECT max(extraction_id) FROM extraction WHERE image_id = i.image_id)
LEFT JOIN plate p ON p.extraction_id = e.extraction_id;

-- All sightings of a reference point (plates/coordinates linked to it).
CREATE VIEW IF NOT EXISTS v_reference_point_sightings AS
SELECT r.reference_point_id, r.name, c.coordinate_id, c.format, c.lat, c.lon,
       c.image_id, i.log_id, l.author, l.log_date
FROM reference_point r
JOIN coordinate c ON c.reference_point_id = r.reference_point_id
LEFT JOIN image i ON i.image_id = c.image_id
LEFT JOIN log_entry l ON l.log_id = COALESCE(c.log_id, i.log_id);

-- One row per physical plate with its estimate and how well the sightings support it.
CREATE VIEW IF NOT EXISTS v_reference_point_summary AS
SELECT r.reference_point_id, r.name, r.origin, r.est_status, r.est_lat, r.est_lon,
       r.photos, r.supporting_photos, c.format AS est_format, c.source_text AS est_source_text,
       (SELECT count(*) FROM plate p WHERE p.reference_point_id = r.reference_point_id) AS sightings,
       (SELECT count(*) FROM plate p WHERE p.reference_point_id = r.reference_point_id
                                       AND p.group_check = 'differs') AS differing_sightings
FROM reference_point r
LEFT JOIN coordinate c ON c.coordinate_id = r.est_coordinate_id;

-- ---------------------------------------------------------------------------
-- Visual matching (visual_match.py, `match-plates`): a cut-out of a photo (template) that
-- shows one physical plate is searched in all photos (SIFT features, ratio test, RANSAC
-- homography). For plates without readable text, e.g. the Rostock socket whose disc is gone.
-- A match is a photo of the plate; it adds no coordinate. Not touched by reparse-plates.
CREATE TABLE IF NOT EXISTS match_template (
    template_id         INTEGER PRIMARY KEY,
    reference_point_id  INTEGER NOT NULL REFERENCES reference_point(reference_point_id) ON DELETE CASCADE,
    image_id            INTEGER NOT NULL REFERENCES image(image_id) ON DELETE CASCADE,
    box                 TEXT NOT NULL,           -- JSON [x0, y0, x1, y1], pixels of the upright photo
    name                TEXT,
    created_by          TEXT,
    created_at          TEXT
);

CREATE TABLE IF NOT EXISTS visual_match (
    image_id            INTEGER NOT NULL REFERENCES image(image_id) ON DELETE CASCADE,
    reference_point_id  INTEGER NOT NULL REFERENCES reference_point(reference_point_id) ON DELETE CASCADE,
    template_id         INTEGER REFERENCES match_template(template_id) ON DELETE SET NULL,  -- best one
    inliers             INTEGER NOT NULL,        -- matches that fit one perspective mapping: the score
    matches             INTEGER,                 -- matches passing the ratio test
    quad                TEXT,                    -- JSON: the template's outline in the photo [[x, y] x 4]
    pairs               TEXT,                    -- JSON: sample of inlier pairs [[tx, ty, x, y], ...]
    algo_version        TEXT,
    matched_at          TEXT,
    -- NULL: the score decides (accepted from MATCH_ACCEPT inliers); set by a reviewer
    verdict             TEXT CHECK (verdict IN ('confirmed', 'rejected')),
    reviewer            TEXT,
    reviewed_at         TEXT,
    PRIMARY KEY (image_id, reference_point_id)
);
CREATE INDEX IF NOT EXISTS ix_visual_match_rp ON visual_match(reference_point_id);
