"""SQLite connection and schema handling."""

from __future__ import annotations

import re
import sqlite3
from importlib import resources
from pathlib import Path

SCHEMA_VERSION = 19
DEFAULT_DB = Path("data/plates.sqlite")

# Steps run before schema.sql is (re)applied, keyed by the version they upgrade from.
# schema.sql uses IF NOT EXISTS, so dropped objects are recreated in their new form.
MIGRATIONS = {
    # v1 -> v2: coordinate.format 'DDM' renamed to 'DMM' (CHECK constraint). The table was
    # still empty in v1 databases, so it is simply recreated.
    1: """
        DROP VIEW IF EXISTS v_reference_point_sightings;
        DROP TABLE IF EXISTS coordinate;
    """,
    # v2 -> v3: provenance of extraction runs
    2: """
        ALTER TABLE extraction ADD COLUMN model_digest TEXT;
        ALTER TABLE extraction ADD COLUMN runtime_version TEXT;
        ALTER TABLE extraction ADD COLUMN settings TEXT;
    """,
    # v3 -> v4: timing breakdown of extraction runs
    3: """
        ALTER TABLE extraction ADD COLUMN model_calls INTEGER;
        ALTER TABLE extraction ADD COLUMN load_ms INTEGER;
        ALTER TABLE extraction ADD COLUMN prompt_tokens INTEGER;
        ALTER TABLE extraction ADD COLUMN prompt_ms INTEGER;
        ALTER TABLE extraction ADD COLUMN output_tokens INTEGER;
        ALTER TABLE extraction ADD COLUMN output_ms INTEGER;
    """,
    # v4 -> v5: prompt p3 (corners, confidence, preview text, perspective crop)
    4: """
        ALTER TABLE plate ADD COLUMN detect_confidence TEXT
            CHECK (detect_confidence IN ('high', 'medium', 'low'));
        ALTER TABLE plate ADD COLUMN preview_text TEXT;
        ALTER TABLE plate ADD COLUMN crop_method TEXT CHECK (crop_method IN ('perspective', 'box'));
        ALTER TABLE plate ADD COLUMN preview_check_m REAL;
    """,
    # v5 -> v6: sighting groups (plates discovered in images become reference points),
    # per-plate reading status, estimate per reference point
    5: """
        ALTER TABLE reference_point ADD COLUMN origin TEXT NOT NULL DEFAULT 'listing'
            CHECK (origin IN ('listing', 'discovered'));
        ALTER TABLE reference_point ADD COLUMN est_lat REAL;
        ALTER TABLE reference_point ADD COLUMN est_lon REAL;
        ALTER TABLE reference_point ADD COLUMN est_status TEXT
            CHECK (est_status IN ('confirmed', 'single', 'conflict'));
        ALTER TABLE reference_point ADD COLUMN est_coordinate_id INTEGER
            REFERENCES coordinate(coordinate_id) ON DELETE SET NULL;
        ALTER TABLE reference_point ADD COLUMN photos INTEGER;
        ALTER TABLE reference_point ADD COLUMN supporting_photos INTEGER;
        ALTER TABLE plate ADD COLUMN cross_check TEXT CHECK (cross_check IN ('ok', 'warn', 'mismatch'));
        ALTER TABLE plate ADD COLUMN warnings TEXT;
        ALTER TABLE plate ADD COLUMN reading_status TEXT
            CHECK (reading_status IN ('confirmed', 'single', 'conflict', 'none'));
        ALTER TABLE plate ADD COLUMN link_method TEXT
            CHECK (link_method IN ('waypoint', 'coordinate', 'text', 'manual'));
        ALTER TABLE plate ADD COLUMN group_check TEXT CHECK (group_check IN ('agrees', 'differs'));
        ALTER TABLE coordinate ADD COLUMN estimate_m REAL;
        DROP VIEW IF EXISTS v_image_latest;
    """,
    # v6 -> v7: place consistency of plate coordinates (places.py)
    6: """
        ALTER TABLE coordinate ADD COLUMN place_check TEXT
            CHECK (place_check IN ('consistent', 'contradicts'));
        ALTER TABLE coordinate ADD COLUMN place_note TEXT;
    """,
    # v7 -> v8: table review (new table only, created by schema.sql)
    # v8 -> v9: review -> ground_truth (one row per reviewer and plate in the photo; the
    # verdict on a reading is computed now), see _review_to_ground_truth
    8: lambda conn: _review_to_ground_truth(conn),
    # v9 -> v10: v_ground_truth applies a row to all images with the same file (sha256)
    9: "DROP VIEW IF EXISTS v_ground_truth;",
    # v10 -> v11: plate.link_method 'truth' (linked by a ground-truth row), see _link_method_truth
    10: lambda conn: _link_method_truth(conn),
    # v11 -> v12: pixel quality per plate (filled by reparse-plates / pixel-quality)
    11: lambda conn: _add_columns(conn, "plate", {
        "pixel_quality": "TEXT",
        "pixel_class": "TEXT CHECK (pixel_class IN ('unreadable', 'impaired', 'readable', 'unknown'))"}),
    # v12 -> v13: digit repair stage 2: plate.cross_check 'repaired', coordinate.repair
    12: lambda conn: _cross_check_repaired(conn),
    # v13 -> v14: visual matching, tables match_template and visual_match (new tables only,
    # created by schema.sql)
    # v14 -> v15: own photos (image.source 'local' without a cache), see _image_local
    14: lambda conn: _image_local(conn),
    # v15 -> v16: plate.link_method 'photo' (linked by the photo's GPS position)
    15: lambda conn: _link_method_photo(conn),
    # v16 -> v17: image_tag, qr_scan, qr_code (new tables only, created by schema.sql)
    # v17 -> v18: image.rotation (turn for viewing)
    17: lambda conn: _add_columns(conn, "image", {
        "rotation": "INTEGER NOT NULL DEFAULT 0 CHECK (rotation IN (0, 90, 180, 270))"}),
    # v18 -> v19: reference_point.official_text (official coordinates as published, e.g. UTM)
    18: lambda conn: _add_columns(conn, "reference_point", {"official_text": "TEXT"}),
}


def _add_columns(conn: sqlite3.Connection, table: str, columns: dict[str, str]) -> None:
    """Add the columns that are missing (an earlier step may have re-created the table from
    the current schema.sql already; a missing table is created in full by schema.sql)."""
    have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    if not have:
        return
    for name, decl in columns.items():
        if name not in have:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")


def _schema() -> str:
    return resources.files(__package__).joinpath("schema.sql").read_text(encoding="utf-8")


def _review_to_ground_truth(conn: sqlite3.Connection) -> None:
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'review'").fetchone():
        return
    conn.executescript(_schema())
    conn.execute("""
        INSERT INTO ground_truth (image_id, plate_no, reviewed_at, reviewer, reviewer_kind, basis,
            has_plate, legible, text, lat, lon, place, reference_point_id, notes)
        SELECT image_id, 1, reviewed_at, reviewer, reviewer_kind, basis, has_plate, readable,
            text, lat, lon, place, reference_point_id,
            trim(coalesce(notes, '') || CASE WHEN verdict IS NULL THEN '' ELSE
                 ' [v8 review of plate ' || coalesce(plate_id, '?') || ': ' || verdict || ']' END)
        FROM review""")
    conn.execute("DROP TABLE review")


def _link_method_truth(conn: sqlite3.Connection) -> None:
    """A CHECK cannot be altered: re-create the column (views are re-created by the schema)."""
    links = conn.execute("SELECT plate_id, link_method FROM plate WHERE link_method IS NOT NULL").fetchall()
    for (view,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'view'").fetchall():
        conn.execute(f"DROP VIEW {view}")
    conn.execute("ALTER TABLE plate DROP COLUMN link_method")
    conn.execute("ALTER TABLE plate ADD COLUMN link_method TEXT "
                 "CHECK (link_method IN ('waypoint', 'coordinate', 'text', 'truth', 'manual'))")
    conn.executemany("UPDATE plate SET link_method = ? WHERE plate_id = ?", [(m, p) for p, m in links])


def _link_method_photo(conn: sqlite3.Connection) -> None:
    """As _link_method_truth, with the value 'photo'."""
    links = conn.execute("SELECT plate_id, link_method FROM plate WHERE link_method IS NOT NULL").fetchall()
    for (view,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'view'").fetchall():
        conn.execute(f"DROP VIEW {view}")
    conn.execute("ALTER TABLE plate DROP COLUMN link_method")
    conn.execute("ALTER TABLE plate ADD COLUMN link_method TEXT CHECK (link_method IN "
                 "('waypoint', 'coordinate', 'text', 'truth', 'photo', 'manual'))")
    conn.executemany("UPDATE plate SET link_method = ? WHERE plate_id = ?", [(m, p) for p, m in links])


def _cross_check_repaired(conn: sqlite3.Connection) -> None:
    """Re-create plate.cross_check with the new CHECK value; add the repair columns.
    The values are filled by reparse-plates."""
    checks = conn.execute("SELECT plate_id, cross_check FROM plate WHERE cross_check IS NOT NULL").fetchall()
    for (view,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'view'").fetchall():
        conn.execute(f"DROP VIEW {view}")
    conn.execute("ALTER TABLE plate DROP COLUMN cross_check")
    conn.execute("ALTER TABLE plate ADD COLUMN cross_check TEXT "
                 "CHECK (cross_check IN ('ok', 'warn', 'mismatch', 'repaired'))")
    conn.executemany("UPDATE plate SET cross_check = ? WHERE plate_id = ?", [(c, p) for p, c in checks])
    _add_columns(conn, "coordinate", {"repair": "TEXT", "repaired_lat": "REAL", "repaired_lon": "REAL"})


def _image_local(conn: sqlite3.Connection) -> None:
    """Re-create the image table with its v15 CHECKs (source 'local', cache_code may be NULL),
    keeping every row and its image_id. The other tables refer to image by name, so the new
    table is built beside it and renamed with foreign keys off."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'image'").fetchone():
        return
    ddl = re.search(r"CREATE TABLE IF NOT EXISTS image \(.*?\n\);", _schema(), re.S)[0]
    cols = ", ".join(r[1] for r in conn.execute("PRAGMA table_info(image)"))
    for (view,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'view'").fetchall():
        conn.execute(f"DROP VIEW {view}")
    conn.commit()
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        conn.execute(ddl.replace("CREATE TABLE IF NOT EXISTS image (", "CREATE TABLE image_v15 ("))
        conn.execute(f"INSERT INTO image_v15 ({cols}) SELECT {cols} FROM image")
        conn.execute("DROP TABLE image")
        conn.execute("ALTER TABLE image_v15 RENAME TO image")
        if conn.execute("PRAGMA foreign_key_check").fetchone():
            raise RuntimeError("v15 migration: foreign key check failed")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.execute("PRAGMA foreign_keys = ON")


def connect(path: str | Path = DEFAULT_DB) -> sqlite3.Connection:
    """Open (and if needed create) the database with the current schema."""
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version > SCHEMA_VERSION:
        raise RuntimeError(f"database schema v{version} is newer than this code (v{SCHEMA_VERSION})")
    if version < SCHEMA_VERSION:
        if version and conn.execute("SELECT count(*) FROM sqlite_master").fetchone()[0]:
            for v in range(version, SCHEMA_VERSION):
                step = MIGRATIONS.get(v)
                if callable(step):
                    step(conn)
                elif step:
                    conn.executescript(step)
        conn.executescript(_schema())
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        conn.commit()
    return conn
