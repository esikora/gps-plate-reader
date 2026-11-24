"""Digit repair hints (repair.py), with plate texts from the full run."""

import json

from gps_plate_reader import extract
from gps_plate_reader.parse_coords import parse_plate_text

from test_sightings import GELNHAUSEN_A, _db, _plate, _sighting

KASSEL = """GPS Referenzpunkt
Lage: Koordinaten im Bezugssystem ETRS89 / WGS84
Geographisch N (nördl. Breite) 51° 18,7364'
E (östl. Länge) 5° 29,5402'
UTM E (East) 32U 534314,52 m
N (North) 5684666,82 m"""

WANDLITZ = """Geographische Koordinaten:
Länge: 13° 27' 18,684"
Breite: 52° 45' 05,981"
UTM-Koordinaten:
Ostwert: Zone 33U 395738,72 m
Nordwert: 5845784,48 m"""

FRANKFURT_ODER = """Länge: 14° 33' 26,139"
Breite: 52° 20' 42,971"
Ostwert: Zone 33U 468540,17 m
Nordwert: 5799533,48 m"""


def _repair(text, check="mismatch"):
    r = parse_plate_text(text)
    assert r.cross_check == check
    return r


def test_one_misread_digit_explains_the_cross_check():
    r = _repair(KASSEL, "repaired")                         # image 465: 9° read as 5°
    fmt, rep = r.repair
    assert fmt == "DMM" and rep.changes == [("longitude.deg", "5", "9")]
    assert any(w.startswith("repair: DMM longitude.deg 5 → 9 (5→9)") for w in r.warnings)
    # stage 2: the UTM value is the plate's value, the DMM carries its repair
    right, misread = r.coordinates[:2]
    assert r.best is right and right.format == "UTM" and right.repair is None
    assert misread.repair == "longitude.deg 5 → 9 (5→9)"
    assert abs(misread.repaired_lon - right.lon) < 1e-5 and abs(misread.repaired_lat - right.lat) < 1e-5


def test_one_digit_in_each_of_two_numbers():
    r = _repair(WANDLITZ)                                   # two changes: a hint only
    fmt, rep = r.repair                                     # image 444: both 6 read as 8
    assert not any(c.repair for c in r.coordinates)
    assert fmt == "UTM"
    assert rep.changes == [("easting", "395738.72", "395736.72"), ("northing", "5845784.48", "5845764.48")]


def test_two_digits_in_one_number_are_not_repaired():
    assert _repair(FRANKFURT_ODER).repair is None          # 469840 read as 468540


def test_reading_explained_by_the_estimate():
    conn = _db()
    _sighting(conn, GELNHAUSEN_A, "a"), _sighting(conn, GELNHAUSEN_A, "b")
    misread = _sighting(conn, GELNHAUSEN_A.replace("513 582,51", "513 532,51"), "c")    # 8 read as 3
    extract.reparse(conn)
    warnings = json.loads(_plate(conn, misread)["warnings"])
    assert "vs estimate: UTM easting 513532.51 → 513582.51 (3→8) (0.00 m)" in warnings
    extract.reparse(conn)                                   # recomputed, not piled up
    assert json.loads(_plate(conn, misread)["warnings"]).count(
        "vs estimate: UTM easting 513532.51 → 513582.51 (3→8) (0.00 m)") == 1


def test_repaired_plate_counts_as_verified():
    # Kassel without a ground-truth row: one photo, no place on the plate - the repair
    # confirms the UTM value, the misread DMM takes no part
    conn = _db()
    p = _sighting(conn, KASSEL, "a")
    extract.reparse(conn)
    plate = _plate(conn, p)
    assert plate["cross_check"] == "repaired" and plate["reading_status"] == "single"
    rp = conn.execute("SELECT * FROM reference_point WHERE reference_point_id = ?",
                      (plate["reference_point_id"],)).fetchone()
    assert rp["origin"] == "discovered" and rp["est_status"] == "confirmed"
    assert abs(rp["est_lon"] - 9.4923) < 1e-3
    dmm = conn.execute("SELECT * FROM coordinate WHERE plate_id = ? AND format = 'DMM'", (p,)).fetchone()
    assert dmm["repair"] == "longitude.deg 5 → 9 (5→9)" and abs(dmm["repaired_lon"] - 9.4923) < 1e-3
    assert dmm["estimate_m"] > 100_000                      # shown, but no candidate


def test_repaired_reading_ranks_below_a_passed_cross_check():
    from gps_plate_reader.sightings import _Coord, _Sighting, _estimate

    def sighting(pid, lat, res, **kw):
        s = _Sighting(pid, f"photo{pid}", None, None, "", kw.pop("ok", False), **kw)
        s.coords = [_Coord(pid, pid, lat, 9.0, res)]
        return s

    checked = sighting(1, 50.0, 30.0, ok=True)
    repaired = sighting(2, 50.01, 0.01, repaired=True)
    repaired.repair_confirmed = {2}
    plain = sighting(3, 50.02, 0.001)
    best, status, _ = _estimate([checked, repaired, plain])
    assert best.coordinate_id == 1 and status == "confirmed"
    best, status, _ = _estimate([repaired, plain])          # repaired beats the finer unchecked value
    assert best.coordinate_id == 2 and status == "confirmed"


def test_repair_report_against_ground_truth():
    from gps_plate_reader.truth import add_truth, check_repairs
    conn = _db()
    p = _sighting(conn, KASSEL, "a")
    q = _sighting(conn, WANDLITZ, "b")
    extract.reparse(conn)
    image = lambda pid: _plate(conn, pid)["image_id"]
    add_truth(conn, image(p), "R", has_plate=True, text=KASSEL.replace("5° 29", "9° 29"))
    # Wandlitz: the UTM was read right, the geographic value wrong -> the 2-digit repair is wrong
    add_truth(conn, image(q), "R", has_plate=True, text=WANDLITZ.split("UTM-Koordinaten:\n")[1])
    (a, b) = check_repairs(conn)
    assert (a.plate_id, a.digits, a.right) == (p, 1, True)
    assert (b.plate_id, b.digits, b.right) == (q, 2, False)
