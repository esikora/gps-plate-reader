"""Turning a photo for viewing (image.rotation): stored, shared by copies, applied in the export."""

import json
import sqlite3

import pytest
from PIL import Image

from gps_plate_reader import tags
from gps_plate_reader.db import SCHEMA_VERSION, connect
from gps_plate_reader.truth_app import image_detail, set_rotation

from test_tags import photos  # noqa: F401  (fixture)
from test_truth_app import _call, db, server  # noqa: F401  (fixtures)


def test_set_rotation_for_all_copies(photos):  # noqa: F811
    assert image_detail(photos, 1)["image"]["rotation"] == 0
    assert set_rotation(photos, 1, -90) == 270                 # a quarter to the left
    rows = dict(photos.execute("SELECT image_id, rotation FROM image").fetchall())
    assert rows == {1: 270, 2: 0, 3: 0, 4: 270}                 # 4 is the same file as 1
    assert image_detail(photos, 4)["image"]["rotation"] == 270
    with pytest.raises(ValueError):
        set_rotation(photos, 1, 45)
    with pytest.raises(KeyError):
        set_rotation(photos, 99, 90)
    with pytest.raises(sqlite3.IntegrityError):
        photos.execute("UPDATE image SET rotation = 45 WHERE image_id = 1")


def test_export_writes_turned_photos(photos, tmp_path):  # noqa: F811
    # fixture photos are 20 x 10, red
    tags.add(photos, 1, "T")
    tags.add(photos, 3, "T")
    set_rotation(photos, 1, 90)
    out = {p.name: p for p in tags.export(photos, ["T"], tmp_path / "out")}
    assert sorted(out) == ["a.jpg", "c.jpg"]
    assert Image.open(out["a.jpg"]).size == (10, 20)            # turned
    assert Image.open(out["c.jpg"]).size == (20, 10)            # copied as it is


def test_api(server, db):  # noqa: F811
    status, body = _call(f"{server}/api/images/1/rotation", "POST", {"rotation": 180})
    assert status == 200 and json.loads(body) == {"rotation": 180}
    assert json.loads(_call(f"{server}/api/images/1")[1])["image"]["rotation"] == 180
    assert _call(f"{server}/api/images/1/rotation", "POST", {"rotation": 30})[0] == 400
    assert _call(f"{server}/api/images/77/rotation", "POST", {"rotation": 90})[0] == 404


def test_migration_from_v17(tmp_path):
    path = tmp_path / "old.sqlite"
    conn = connect(path)
    conn.execute("INSERT INTO image (source, url, file_name) VALUES ('local', 'local:A/a.jpg', 'a.jpg')")
    conn.commit()
    conn.close()
    raw = sqlite3.connect(path)               # make it a v17 database: no rotation column
    raw.execute("ALTER TABLE image DROP COLUMN rotation")
    raw.execute("PRAGMA user_version = 17")
    raw.commit()
    raw.close()
    conn = connect(path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert conn.execute("SELECT rotation FROM image").fetchone()[0] == 0
