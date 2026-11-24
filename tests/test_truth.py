import sqlite3

import pytest

from gps_plate_reader import extract
from gps_plate_reader.db import SCHEMA_VERSION, connect
from gps_plate_reader.truth import add_truth, evaluate

from test_sightings import GELNHAUSEN_A, GELNHAUSEN_B, _db, _sighting

TRUTH = "50° 12' 10\" nördl. Breite\n09° 11' 25\" östl. Länge"


def _image(conn, plate_id):
    return conn.execute("SELECT image_id FROM plate WHERE plate_id = ?", (plate_id,)).fetchone()[0]


def test_truth_row_parses_position_and_human_counts_before_model():
    conn = _db()
    image = _image(conn, _sighting(conn, GELNHAUSEN_A, "a"))
    add_truth(conn, image, "m", reviewer_kind="model", legible="no", reviewed_at="2026-11-18T10:00:00+00:00")
    tid = add_truth(conn, image, "Person", has_plate=True, coordinates_printed=True, legible="yes",
                    text=TRUTH, reviewed_at="2026-11-18T09:00:00+00:00")
    (row,) = conn.execute("SELECT * FROM v_ground_truth").fetchall()
    assert row["truth_id"] == tid and row["lat"] == pytest.approx(50.20278, abs=1e-5)
    extract.reparse(conn)
    assert conn.execute("SELECT count(*) FROM ground_truth").fetchone()[0] == 2


def test_evaluate_scores_correct_misread_and_invented():
    conn = _db()
    good, bad = _sighting(conn, GELNHAUSEN_A, "a"), _sighting(conn, GELNHAUSEN_B, "b")
    invented = _sighting(conn, GELNHAUSEN_A, "c")
    extract.reparse(conn)
    for p in (good, bad):
        add_truth(conn, _image(conn, p), "Person", has_plate=True, coordinates_printed=True,
                  legible="yes", text=TRUTH)
    add_truth(conn, _image(conn, invented), "Person", has_plate=True, coordinates_printed=True, legible="no")
    verdicts = {s.plate_id: s.verdict for s in evaluate(conn)}
    # B: geographic value right, UTM easting misread by 1.7 km
    assert verdicts == {good: "correct", bad: "partly", invented: "invented"}


def test_photo_without_plate_and_undetected_plate():
    conn = _db()
    p = _sighting(conn, GELNHAUSEN_A, "a")
    extract.reparse(conn)
    image = _image(conn, p)
    with pytest.raises(ValueError):
        add_truth(conn, image, "Person", has_plate=False)
    add_truth(conn, image, "Person", plate_no=0, has_plate=False)
    assert [s.verdict for s in evaluate(conn)] == ["invented"]

    # another photo with two plates; the model found only the first
    q = _sighting(conn, GELNHAUSEN_A, "b")
    extract.reparse(conn)
    image = _image(conn, q)
    for no, text in ((1, TRUTH), (2, TRUTH.replace("12' 10", "22' 40"))):
        add_truth(conn, image, "Person", plate_no=no, has_plate=True, coordinates_printed=True,
                  legible="yes", text=text)
    scores = {(s.plate_no, s.verdict) for s in evaluate(conn) if s.image_id == image}
    assert scores == {(1, "correct"), (2, "not_detected")}


def test_plate_no_0_only_without_plate():
    conn = _db()
    image = _image(conn, _sighting(conn, GELNHAUSEN_A, "a"))
    with pytest.raises(ValueError):
        add_truth(conn, image, "Person", plate_no=0, has_plate=True)
    from gps_plate_reader.truth import update_truth
    tid = add_truth(conn, image, "Person", plate_no=1, has_plate=True)
    with pytest.raises(ValueError):
        update_truth(conn, tid, "Person", plate_no=0)


def test_undetected_plate_does_not_shift_the_pairing():
    # image 375: plate 1 (left) not detected, the model's only reading is plate 2 (right)
    conn = _db()
    p = _sighting(conn, GELNHAUSEN_A, "a")
    extract.reparse(conn)
    conn.execute("UPDATE plate SET polygon = '[[340,90],[455,90],[455,198],[340,198]]' WHERE plate_id = ?", (p,))
    image = _image(conn, p)
    add_truth(conn, image, "Person", plate_no=1, has_plate=True, coordinates_printed=True, legible="no",
              region=[[61, 114], [109, 129], [91, 159], [32, 141]])
    add_truth(conn, image, "Person", plate_no=2, has_plate=True, coordinates_printed=True, legible="no",
              region=[[343, 87], [454, 89], [460, 198], [334, 200]])
    scores = {(s.plate_no, s.plate_id, s.verdict) for s in evaluate(conn)}
    assert scores == {(2, p, "invented"), (1, None, "ok_none")}


def test_v8_reviews_become_ground_truth(tmp_path):
    db = tmp_path / "v8.sqlite"
    conn = connect(db)
    conn.execute("INSERT INTO cache (gc_code, name, imported_at) VALUES ('GCX', 'x', 'now')")
    conn.execute("INSERT INTO image (cache_code, source, url, file_name, sha256) "
                 "VALUES ('GCX', 'listing', 'u', 'f', 's')")
    conn.executescript("""
        DROP VIEW v_ground_truth; DROP TABLE ground_truth;
        CREATE TABLE review (review_id INTEGER PRIMARY KEY, image_id INTEGER NOT NULL,
            plate_id INTEGER, reviewed_at TEXT NOT NULL, reviewer TEXT NOT NULL,
            reviewer_kind TEXT NOT NULL, basis TEXT, has_plate INTEGER, readable TEXT, verdict TEXT,
            text TEXT, lat REAL, lon REAL, place TEXT, reference_point_id INTEGER, notes TEXT);
        INSERT INTO review (image_id, plate_id, reviewed_at, reviewer, reviewer_kind, basis,
            has_plate, readable, verdict, place, notes)
        VALUES (1, 7, '2026-11-18T05:42:23+00:00', 'm', 'model', 'photo', 1, 'no', 'invented',
            'Rostock', 'worn disc');
        PRAGMA user_version = 8;""")
    conn.close()
    conn = connect(db)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    row = conn.execute("SELECT * FROM ground_truth").fetchone()
    assert (row["plate_no"], row["legible"], row["place"]) == (1, "no", "Rostock")
    assert row["notes"] == "worn disc [v8 review of plate 7: invented]"
    assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'review'").fetchone()


def test_printed_names_in_the_transcription():
    from gps_plate_reader.truth import names_found
    text = "AMT FÜR BODENMANAGEMENT BÜDINGEN\nBARBAROSSASTADT GELNHAUSEN"
    assert names_found("Barbarossastadt Gelnhausen; Amt für Bodenmanagement Büdingen", text) == "found"
    assert names_found("Gelnhausen; Hessen", text) == "partly"
    assert names_found("Rostock", "BOSTOCK") == "found"                 # one letter off, 6+ letters
    assert names_found("Kiel", "Kief") == "missed"
    assert names_found(None, text) is None


def test_place_check_on_the_truth(monkeypatch):
    from gps_plate_reader import places
    from gps_plate_reader.truth import check_places
    from test_places import _gazetteer
    monkeypatch.setattr(places.Gazetteer, "load", staticmethod(lambda _dir: _gazetteer()))
    conn = _db()
    image = _image(conn, _sighting(conn, GELNHAUSEN_A, "a"))
    add_truth(conn, image, "Person", has_plate=True, legible="yes", text=TRUTH, printed_names="HESSEN")
    add_truth(conn, image, "Person", plate_no=2, has_plate=True, legible="yes",     # Eschwege
              text="51° 11,3499' N\n10° 03,3401' E", printed_names="Freistaat Bayern")
    results = {(no, result) for _, no, _, result, _ in check_places(conn)}
    assert results == {(1, "consistent"), (2, "contradicts")}


def test_reading_order_rows_then_left_to_right():
    from gps_plate_reader.truth import reading_order
    # image 102: two plates in the top row (the right one starts lower), one below
    readings = [{"polygon": p} for p in ("[[395,1216],[779,1216],[779,1559],[395,1559]]",
                                         "[[802,259],[1475,259],[1475,860],[802,860]]",
                                         "[[68,40],[661,40],[661,651],[68,651]]")]
    assert [r["polygon"][2:5] for r in reading_order(readings)] == ["68,", "802", "395"]


def test_partly_legible_truth_scores_against_the_legible_digits():
    from gps_plate_reader.truth import bounds, unknown_chars
    assert unknown_chars("5[8?]° 1?' N") == 1
    lat0, lat1, _, _ = bounds("54° ?5' 18\" N 12° 08' 07\" E")      # tens of minutes: 0..5
    assert (round(lat0, 4), round(lat1, 4)) == (54.0883, 54.9217)
    conn = _db()
    good, bad = _sighting(conn, GELNHAUSEN_A, "a"), _sighting(conn, GELNHAUSEN_B, "b")
    extract.reparse(conn)
    for p in (good, bad):
        add_truth(conn, _image(conn, p), "Person", has_plate=True, coordinates_printed=True, legible="partly",
                  text="50° 12' 1?\" nördl. Breite\nUTM 32 513 5?2,51 East\n5 561 203,56 North")
    assert conn.execute("SELECT count(*) FROM ground_truth WHERE lat IS NULL").fetchone()[0] == 2
    verdicts = {s.plate_id: s.verdict for s in evaluate(conn)}
    assert verdicts == {good: "correct", bad: "partly"}                 # B: easting 515 321 misread


def test_range_keeps_9_where_possible_and_question_marks_drop_the_exact_position():
    from gps_plate_reader.truth import bounds
    box = bounds("Länge: 11° 33' ??.???\"\nBreite: 52° 7' 24,507\"")
    assert abs(box[3] - (11 + 33 / 60 + 59.999 / 3600)) < 1e-9          # 59.999", not 55.555"
    conn = _db()
    image = _image(conn, _sighting(conn, GELNHAUSEN_A, "a"))
    tid = add_truth(conn, image, "P", has_plate=True, coordinates_printed=True, legible="partly",
                    text="50° 12' 10\" N\n09° 11' 2?\" E")
    assert conn.execute("SELECT lat FROM ground_truth WHERE truth_id = ?", (tid,)).fetchone()[0] is None


def test_question_marks_outside_the_coordinate_keep_the_exact_position():
    # image 27: the height and a label are partly illegible, the coordinates are not
    from gps_plate_reader.truth import update_positions
    conn = _db()
    image = _image(conn, _sighting(conn, GELNHAUSEN_A, "a"))
    extract.reparse(conn)
    text = "Geographisch N (n????. Breite) 50° 12' 10\"\nE (östl. Länge) 09° 11' 25\"\nellips. Höhe ??4,5 m"
    tid = add_truth(conn, image, "P", has_plate=True, coordinates_printed=True, legible="yes", text=text)
    lat, lon = conn.execute("SELECT lat, lon FROM ground_truth WHERE truth_id = ?", (tid,)).fetchone()
    assert lat == pytest.approx(50.20278, abs=1e-5) and lon == pytest.approx(9.19028, abs=1e-5)
    assert [s.verdict for s in evaluate(conn)] == ["correct"]
    # image 193: the UTM is legible, the geographic value is not: the UTM gives the position
    from gps_plate_reader.truth import exact_position
    pos = exact_position("Länge: 09° 11,4?'\nBreite: 50° 1?,1'\nUTM 32U\nOst: 513 582,51 m\nNord: 5 561 203,56 m")
    assert pos.format == "UTM" and pos.lat == pytest.approx(50.2028, abs=1e-3)
    assert exact_position("Ost: 32U 513 58?,51 m\nNord: 5 561 203,56 m") is None     # '?' in the only coordinate
    # rows stored before this rule get their position from reparse-plates
    conn.execute("UPDATE ground_truth SET lat = NULL, lon = NULL")
    assert [t for t, _, _ in update_positions(conn)] == [tid]
    assert update_positions(conn) == []


def test_numbering_by_region_keeps_rows_without_region():
    from gps_plate_reader.truth import numbering, renumber
    left, right = [[32, 114], [109, 114], [109, 159], [32, 159]], [[334, 87], [460, 87], [460, 200], [334, 200]]
    below = [[50, 400], [300, 400], [300, 500], [50, 500]]
    rows = [{"truth_id": 9, "plate_no": 0, "has_plate": 1, "region": left},
            {"truth_id": 10, "plate_no": 1, "has_plate": 1, "region": right}]
    n = numbering(rows)
    assert n["changes"] == {9: (0, 1), 10: (1, 2)}
    assert any("0 is only" in i for i in n["issues"])
    # a row without a region keeps its number; the regions take the free ones in reading order
    rows = [{"truth_id": 1, "plate_no": 1, "has_plate": 1, "region": below},
            {"truth_id": 2, "plate_no": 2, "has_plate": 1, "region": None},
            {"truth_id": 3, "plate_no": 3, "has_plate": 1, "region": left}]
    assert numbering(rows)["changes"] == {3: (3, 1), 1: (1, 3)}
    assert numbering([{"truth_id": 1, "plate_no": 1, "has_plate": 1, "region": left}])["issues"] == []

    conn = _db()
    image = _image(conn, _sighting(conn, GELNHAUSEN_A, "a"))
    a = add_truth(conn, image, "Person", plate_no=1, has_plate=True, region=right)
    b = add_truth(conn, image, "Person", plate_no=2, has_plate=True, region=left)
    other = add_truth(conn, image, "Other", plate_no=1, has_plate=True, region=right)
    assert renumber(conn, [image], "Person") == {a: (1, 2), b: (2, 1)}
    nos = dict(conn.execute("SELECT truth_id, plate_no FROM ground_truth").fetchall())
    assert nos == {a: 2, b: 1, other: 1}


def test_ground_truth_row_links_its_reading_to_the_physical_plate():
    from gps_plate_reader.truth import delete_truth
    conn = _db()                                          # station Rostock = reference point 1
    p = _sighting(conn, "GPS-Referenzpunkt\n52°16'38.0\" N\n9°50'18.0\" E\nStadt Kehl", "a")   # invented
    extract.reparse(conn)
    assert conn.execute("SELECT reference_point_id FROM plate WHERE plate_id = ?", (p,)).fetchone()[0] is None
    tid = add_truth(conn, _image(conn, p), "Person", has_plate=True, coordinates_printed=True, legible="no",
                    reference_point_id=1)
    extract.reparse(conn)
    row = conn.execute("SELECT reference_point_id, link_method FROM plate WHERE plate_id = ?", (p,)).fetchone()
    assert tuple(row) == (1, "truth")
    delete_truth(conn, tid, "Person")
    extract.reparse(conn)
    assert conn.execute("SELECT link_method FROM plate WHERE plate_id = ?", (p,)).fetchone()[0] is None


def test_v10_link_method_gets_truth(tmp_path):
    db = tmp_path / "v10.sqlite"
    conn = connect(db)
    conn.execute("INSERT INTO cache (gc_code, name, imported_at) VALUES ('GCX', 'x', 'now')")
    conn.execute("INSERT INTO image (cache_code, source, url, file_name) VALUES ('GCX', 'listing', 'u', 'f')")
    conn.execute("INSERT INTO extraction (image_id, algo, algo_version, extracted_at, status) "
                 "VALUES (1, 't', '0', 'now', 'ok')")
    for view in [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'view'")]:
        conn.execute(f"DROP VIEW {view}")
    conn.executescript("""
        ALTER TABLE plate DROP COLUMN link_method;
        ALTER TABLE plate ADD COLUMN link_method TEXT
            CHECK (link_method IN ('waypoint', 'coordinate', 'text', 'manual'));
        INSERT INTO plate (extraction_id, image_id, link_method) VALUES (1, 1, 'manual');
        PRAGMA user_version = 10;""")
    conn.close()
    conn = connect(db)
    assert conn.execute("SELECT link_method FROM plate").fetchone()[0] == "manual"
    conn.execute("UPDATE plate SET link_method = 'truth'")
    assert conn.execute("SELECT count(*) FROM v_image_latest").fetchone()[0] == 1


def test_partial_cross_check_against_a_partly_legible_utm():
    from gps_plate_reader.truth import partial_cross_check
    geo = "N (nördl. Breite) 53° 04.4945\nE (östl. Länge) 008° 48.2237\n"
    # Bremen, image 256: easting legible, northing partly -> checked against the range
    exact, fmt, d, allowed = partial_cross_check(geo + "UTM E (East) 32U 486851,0m\nN (North) 588??21,5m")
    assert exact.format == "DMM" and fmt == "UTM" and d <= allowed
    # the zone itself partly legible ('?2U'): zone 02 vs 52, no check instead of 330 km
    assert partial_cross_check(geo + "UTM E (E??t) ?2U 486851,0m\nN (North) ???0621,5m") is None
