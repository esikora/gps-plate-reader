"""Own photos (import-photos), the folder of an image, and the v14 -> v15 migration."""

import sqlite3

import pytest
from PIL import Image

from gps_plate_reader.db import SCHEMA_VERSION, connect
from gps_plate_reader.photos import folder_of, import_folder
from gps_plate_reader.vlm import load_image

V14_IMAGE = """CREATE TABLE image_v14 (
    image_id INTEGER PRIMARY KEY, guid TEXT,
    cache_code TEXT NOT NULL REFERENCES cache(gc_code) ON DELETE CASCADE,
    log_id INTEGER REFERENCES log_entry(log_id) ON DELETE CASCADE,
    source TEXT NOT NULL CHECK (source IN ('listing', 'log')),
    name TEXT, description TEXT, url TEXT NOT NULL UNIQUE, file_name TEXT NOT NULL,
    downloaded INTEGER NOT NULL DEFAULT 0 CHECK (downloaded IN (0, 1)), downloaded_at TEXT,
    local_path TEXT, sha256 TEXT, width INTEGER, height INTEGER, download_error TEXT,
    contains_plate INTEGER CHECK (contains_plate IN (0, 1)),
    extraction_done INTEGER NOT NULL DEFAULT 0 CHECK (extraction_done IN (0, 1)),
    CHECK ((source = 'listing') = (log_id IS NULL)))"""


@pytest.fixture
def photo_dir(tmp_path):
    d = tmp_path / "images" / "Team_X"
    d.mkdir(parents=True)
    Image.new("RGB", (40, 30), "white").save(d / "a.jpg")
    Image.new("RGB", (20, 50), "gray").save(d / "b.png")
    Image.new("RGB", (64, 48), "red").save(d / "c.heic")       # pillow-heif writes HEIC too
    (d / "notes.txt").write_text("not a photo")
    (d / "broken.jpg").write_bytes(b"no image")
    (d / "sub").mkdir()
    Image.new("RGB", (10, 10)).save(d / "sub" / "skipped.jpg")
    return d


def test_folder_of():
    assert folder_of("data/images/GCBJ5Y4/x.jpg", "GCBJ5Y4") == "GCBJ5Y4"
    assert folder_of("data/images/Team_X/IMG_1.HEIC") == "Team_X"
    assert folder_of(None, "GCBJ5Y4") == "GCBJ5Y4"          # not downloaded yet


def test_heic_opens_like_any_image(photo_dir):
    assert load_image(photo_dir / "c.heic").size == (64, 48)


def test_import_folder(tmp_path, photo_dir):
    conn = connect(tmp_path / "t.sqlite")
    r = import_folder(conn, photo_dir)
    assert (r["new"], r["changed"], r["unchanged"]) == (3, 0, 0)
    assert len(r["errors"]) == 1 and r["errors"][0].startswith("broken.jpg")
    rows = {x["file_name"]: x for x in conn.execute("SELECT * FROM image")}
    assert set(rows) == {"a.jpg", "b.png", "c.heic"}             # not the subfolder, not the text
    a = rows["a.jpg"]
    assert (a["source"], a["cache_code"], a["log_id"], a["url"]) == ("local", None, None, "local:Team_X/a.jpg")
    assert (a["downloaded"], a["extraction_done"], a["width"], a["height"]) == (1, 0, 40, 30)
    assert folder_of(a["local_path"]) == "Team_X"
    # again: nothing new; a changed file updates its row and keeps its image_id
    Image.new("RGB", (41, 30), "white").save(photo_dir / "a.jpg")
    r = import_folder(conn, photo_dir)
    assert (r["new"], r["changed"], r["unchanged"]) == (0, 1, 2)
    b = conn.execute("SELECT image_id, width FROM image WHERE file_name = 'a.jpg'").fetchone()
    assert tuple(b) == (a["image_id"], 41)


def test_local_and_log_rules(tmp_path):
    conn = connect(tmp_path / "t.sqlite")
    with pytest.raises(sqlite3.IntegrityError):         # a local photo has no cache
        conn.execute("""INSERT INTO cache (gc_code, name, imported_at) VALUES ('GCX', 'x', 'now')""")
        conn.execute("""INSERT INTO image (cache_code, source, url, file_name)
                        VALUES ('GCX', 'local', 'local:f/a.jpg', 'a.jpg')""")
    with pytest.raises(sqlite3.IntegrityError):         # a log photo needs its log
        conn.execute("""INSERT INTO image (cache_code, source, url, file_name)
                        VALUES ('GCX', 'log', 'https://x/b.jpg', 'b.jpg')""")


def test_migration_from_v14(tmp_path):
    db = tmp_path / "v14.sqlite"
    conn = connect(db)
    conn.executescript("""
        INSERT INTO cache (gc_code, name, imported_at) VALUES ('GCX', 'x', 'now');
        INSERT INTO log_entry (log_id, cache_code, author) VALUES (7, 'GCX', 'finder_1');
        INSERT INTO image (image_id, cache_code, log_id, source, url, file_name, downloaded, local_path)
            VALUES (5, 'GCX', 7, 'log', 'https://x/a.jpg', 'a.jpg', 1, 'data/images/GCX/a.jpg'),
                   (6, 'GCX', NULL, 'listing', 'https://x/b.jpg', 'b.jpg', 0, NULL);
        INSERT INTO extraction (extraction_id, image_id, algo, algo_version, extracted_at, status)
            VALUES (1, 5, 'ollama-vlm', 't', 'now', 'ok');
        INSERT INTO plate (plate_id, extraction_id, image_id) VALUES (1, 1, 5);""")
    conn.commit()
    # back to the v14 form of the image table
    conn.execute("PRAGMA foreign_keys = OFF")
    for (view,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'view'").fetchall():
        conn.execute(f"DROP VIEW {view}")
    conn.execute(V14_IMAGE)
    cols = ", ".join(r[1] for r in conn.execute("PRAGMA table_info(image_v14)"))
    conn.execute(f"INSERT INTO image_v14 SELECT {cols} FROM image")
    conn.execute("DROP TABLE image")
    conn.execute("ALTER TABLE image_v14 RENAME TO image")
    conn.execute("PRAGMA user_version = 14")
    conn.commit()
    conn.close()

    conn = connect(db)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert [tuple(r) for r in conn.execute("SELECT image_id, source, log_id FROM image ORDER BY 1")] == \
        [(5, "log", 7), (6, "listing", None)]
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert not conn.execute("PRAGMA foreign_key_check").fetchall()
    assert conn.execute("SELECT image_id FROM plate").fetchone()[0] == 5
    conn.execute("""INSERT INTO image (cache_code, source, url, file_name)
                    VALUES (NULL, 'local', 'local:f/c.jpg', 'c.jpg')""")
    assert conn.execute("SELECT count(*) FROM v_image_latest").fetchone()[0] >= 1   # views back
    with pytest.raises(sqlite3.IntegrityError):         # cascades still work through the new table
        conn.execute("INSERT INTO plate (extraction_id, image_id) VALUES (1, 99)")
