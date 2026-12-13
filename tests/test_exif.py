"""Photo positions (EXIF GPS): reading, storing, and their use in grouping and review."""

import sqlite3

import pytest
from PIL import Image

from gps_plate_reader import extract
from gps_plate_reader.db import connect
from gps_plate_reader.exif import PhotoPosition, photo_positions, read_position, store_position, update_positions
from gps_plate_reader.photos import import_folder
from gps_plate_reader.truth_app import _far_from_photo, image_detail, photo_positions_of_plate

from test_sightings import GELNHAUSEN_B, ROSTOCK, _db, _image_of, _plate, _sighting

GELNHAUSEN = (50.202778, 9.190278)      # the plate's printed geographic value
ROSTOCK_PLATE = (54.088337, 12.135471)


def _photo(path, gps=None, taken=None, fmt="JPEG"):
    ex = Image.Exif()
    if gps is not None:
        ex[0x8825] = gps
    if taken:
        ex[0x8769] = {36867: taken, 36881: "+02:00"}
    Image.new("RGB", (20, 10)).save(path, fmt, exif=ex)
    return path


def _dms(x):
    d = int(x); m = int((x - d) * 60); s = round(((x - d) * 60 - m) * 60, 4)
    return (float(d), float(m), s)


def test_read_position_all_fields(tmp_path):
    p = _photo(tmp_path / "a.jpg", {1: "S", 2: (33.0, 51.0, 54.0), 3: "W", 4: (151.0, 12.0, 36.0),
                                    5: b"\x01", 6: 12.5, 31: 4.7}, "2026:08:19 07:41:55")
    assert read_position(p) == PhotoPosition(-33.865, -151.21, 4.7, -12.5, "2026-08-19T07:41:55+02:00")


def test_read_position_heic(tmp_path):
    p = _photo(tmp_path / "a.heic", {1: "N", 2: _dms(50.2), 3: "E", 4: _dms(9.19)}, fmt="HEIF")
    pos = read_position(p)
    assert pos and abs(pos.lat - 50.2) < 1e-6 and abs(pos.lon - 9.19) < 1e-6 and pos.accuracy_m is None


@pytest.mark.parametrize("gps", [None, {0: b"\x02\x02\x00\x00"}, {1: "N", 2: (0.0, 0.0, 0.0), 3: "E", 4: (0.0, 0.0, 0.0)}])
def test_no_position(tmp_path, gps):
    # none, an empty block (version tag only, as the downloaded photos), or 0/0
    assert read_position(_photo(tmp_path / "a.jpg", gps)) is None
    assert read_position(tmp_path / "missing.jpg") is None


def test_store_update_and_import(tmp_path):
    folder = tmp_path / "Own"
    folder.mkdir()
    _photo(folder / "a.jpg", {1: "N", 2: _dms(GELNHAUSEN[0]), 3: "E", 4: _dms(GELNHAUSEN[1]), 31: 5.0})
    _photo(folder / "b.jpg")
    conn = connect(tmp_path / "t.sqlite")
    import_folder(conn, folder)
    pos = photo_positions(conn)
    assert len(pos) == 1 and abs(next(iter(pos.values())).lat - GELNHAUSEN[0]) < 1e-5
    row = conn.execute("SELECT origin, plate_id, reference_point_id, format, epsg, valid FROM coordinate").fetchone()
    assert tuple(row) == ("exif", None, None, "DD", 4326, 1)
    assert update_positions(conn) == (1, 0)              # only b.jpg has none: looked at, nothing
    ids = [r[0] for r in conn.execute("SELECT image_id FROM image ORDER BY image_id")]
    store_position(conn, ids[0], None)                   # removed ...
    assert update_positions(conn, ids) == (2, 1)         # ... and read again
    assert conn.execute("SELECT count(*) FROM coordinate WHERE origin = 'exif'").fetchone()[0] == 1


def _gps(conn, plate_id, lat, lon, accuracy=None):
    store_position(conn, _image_of(conn, plate_id), PhotoPosition(lat, lon, accuracy))


def test_reading_near_its_photo_position_is_established():
    # Gelnhausen, one photo, cross-check fails, nothing known nearby: normally kept out
    # (tests/test_sightings.py); the photo was taken next to the printed geographic value
    conn = _db()
    p = _sighting(conn, GELNHAUSEN_B, "a")
    _gps(conn, p, GELNHAUSEN[0] + 0.0002, GELNHAUSEN[1], accuracy=5)
    extract.reparse(conn)
    rp = _plate(conn, p)["reference_point_id"]
    assert rp is not None
    est = conn.execute("SELECT est_lat, est_status FROM reference_point WHERE reference_point_id = ?", (rp,)).fetchone()
    assert abs(est["est_lat"] - GELNHAUSEN[0]) < 1e-4 and est["est_status"] == "single"


def test_photo_position_elsewhere_establishes_nothing():
    conn = _db()
    p = _sighting(conn, GELNHAUSEN_B, "a")
    _gps(conn, p, GELNHAUSEN[0] + 0.01, GELNHAUSEN[1])           # 1.1 km away
    extract.reparse(conn)
    assert _plate(conn, p)["reference_point_id"] is None


def test_photo_without_coordinates_is_linked_by_its_position():
    conn = _db()
    a = _sighting(conn, ROSTOCK, "a")
    b = _sighting(conn, "Team card, no coordinates", "b")
    c = _sighting(conn, "another card", "c")
    _gps(conn, b, ROSTOCK_PLATE[0] + 0.0003, ROSTOCK_PLATE[1])     # 33 m
    _gps(conn, c, ROSTOCK_PLATE[0] + 0.003, ROSTOCK_PLATE[1])      # 330 m: too far
    extract.reparse(conn)
    assert _plate(conn, b)["reference_point_id"] == _plate(conn, a)["reference_point_id"] == 1
    assert _plate(conn, b)["link_method"] == "photo"
    assert _plate(conn, c)["reference_point_id"] is None
    # a vague phone position (±200 m) widens the radius to twice the error
    _gps(conn, c, ROSTOCK_PLATE[0] + 0.003, ROSTOCK_PLATE[1], accuracy=200)
    extract.reparse(conn)
    assert _plate(conn, c)["link_method"] == "photo"
    # the photo positions take no part in the estimate
    rp = conn.execute("SELECT est_lat, photos FROM reference_point WHERE reference_point_id = 1").fetchone()
    assert abs(rp["est_lat"] - ROSTOCK_PLATE[0]) < 1e-5 and rp["photos"] == 3


def test_review_page_far_flag_details_and_map():
    conn = _db()
    a = _sighting(conn, ROSTOCK, "a")
    b = _sighting(conn, ROSTOCK, "b")
    _gps(conn, a, ROSTOCK_PLATE[0] + 0.00005, ROSTOCK_PLATE[1], accuracy=3)   # 5.6 m
    _gps(conn, b, 52.52, 13.40)                                               # Berlin
    extract.reparse(conn)
    assert _far_from_photo(conn) == {b}
    d = image_detail(conn, _image_of(conn, a))
    pp = d["image"]["photo_position"]
    assert pp["accuracy_m"] == 3 and pp["plates"][0]["name"] == "Rostock" and 5 < pp["plates"][0]["distance_m"] < 7
    coords = [c for ex in d["extractions"] for p in ex["plates"] for c in p["coordinates"] if c["valid"]]
    assert coords and all(c["photo_m"] < 10 for c in coords)
    photos = photo_positions_of_plate(conn, 1)
    assert sorted(round(p["distance_m"]) for p in photos)[0] == 6 and len(photos) == 2


def test_migration_v16_link_method_photo(tmp_path):
    db = tmp_path / "v15.sqlite"
    conn = connect(db)
    conn.executescript("""
        INSERT INTO cache (gc_code, name, imported_at) VALUES ('GCX', 'x', 'now');
        INSERT INTO image (image_id, cache_code, source, url, file_name) VALUES (1, 'GCX', 'listing', 'u', 'f');
        INSERT INTO extraction (extraction_id, image_id, algo, algo_version, extracted_at, status)
            VALUES (1, 1, 'a', 'v', 'now', 'ok');
        INSERT INTO plate (plate_id, extraction_id, image_id, link_method) VALUES (1, 1, 1, 'text');""")
    for (view,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'view'").fetchall():
        conn.execute(f"DROP VIEW {view}")
    conn.execute("ALTER TABLE plate DROP COLUMN link_method")
    conn.execute("ALTER TABLE plate ADD COLUMN link_method TEXT CHECK (link_method IN "
                 "('waypoint', 'coordinate', 'text', 'truth', 'manual'))")
    conn.execute("UPDATE plate SET link_method = 'text'")
    conn.execute("PRAGMA user_version = 15")
    conn.commit()
    conn.close()
    conn = connect(db)
    assert conn.execute("SELECT link_method FROM plate").fetchone()[0] == "text"
    conn.execute("UPDATE plate SET link_method = 'photo'")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE plate SET link_method = 'nonsense'")
