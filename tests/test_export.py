"""The result export (export.py): one row per physical plate, as CSV and GPX."""

import csv
import io
import xml.etree.ElementTree as ET

from gps_plate_reader import export, extract

from test_sightings import GELNHAUSEN_A, ROSTOCK, _db, _sighting

GPX = "{http://www.topografix.com/GPX/1/1}"


def _conn():
    conn = _db()                                            # Rostock listed, with its waypoint
    _sighting(conn, ROSTOCK, "a"), _sighting(conn, ROSTOCK, "b")
    _sighting(conn, GELNHAUSEN_A, "c")
    extract.reparse(conn)
    return conn


def test_results_per_physical_plate():
    rows = {r["name"]: r for r in export.results(_conn())}
    rostock = rows["Rostock"]
    assert rostock["origin"] == "listing" and rostock["est_status"] == "confirmed"
    assert rostock["photos"] == 2 and rostock["sightings"] == 2 and len(rostock["image_ids"]) == 2
    assert rostock["waypoint"] == "17X" and rostock["waypoint_m"] < 5
    discovered = [r for r in rows.values() if r["origin"] == "discovered"]
    assert len(discovered) == 1 and discovered[0]["waypoint"] is None and discovered[0]["lat"] is not None


def test_status_filter():
    conn = _conn()
    assert {r["est_status"] for r in export.results(conn, ["single"])} <= {"single"}
    assert [r["name"] for r in export.results(conn, ["confirmed"])].count("Rostock") == 1


def test_csv_and_gpx():
    rows = export.results(_conn())
    table = list(csv.DictReader(io.StringIO(export.to_csv(rows))))
    assert len(table) == len(rows) and list(table[0]) == list(export.CSV_COLUMNS)
    r = next(t for t in table if t["name"] == "Rostock")
    assert abs(float(r["lat"]) - 54.0883373) < 1e-5 and len(r["image_ids"].split()) == 2
    gpx = ET.fromstring(export.to_gpx(rows))
    wpts = gpx.findall(f"{GPX}wpt")
    assert len(wpts) == sum(r["lat"] is not None for r in rows)
    w = next(w for w in wpts if w.find(f"{GPX}name").text == "Rostock")
    assert abs(float(w.get("lat")) - 54.0883373) < 1e-5
    assert "estimate confirmed" in w.find(f"{GPX}desc").text


def test_readings_of_a_plate():
    conn = _conn()
    rp = next(r for r in export.results(conn) if r["name"] == "Rostock")
    rs = export.readings(conn, rp["reference_point_id"])
    assert len(rs) >= 2 and all(r["lat"] is not None for r in rs)


def test_readings_carry_the_ground_truth_of_their_photo():
    # image 13 (Berlin-Mitte): a misread UTM value 102 m off; the reviewed position agrees
    from gps_plate_reader.truth import add_truth
    conn = _conn()
    rp = next(r for r in export.results(conn) if r["name"] == "Rostock")
    rs = export.readings(conn, rp["reference_point_id"])
    assert all(r["truth_lat"] is None and r["truth_m"] is None for r in rs)
    image_id = rs[0]["image_id"]
    text = conn.execute("SELECT plate_text FROM plate WHERE plate_id = ?", (rs[0]["plate_id"],)).fetchone()[0]
    add_truth(conn, image_id, "R", has_plate=True, coordinates_printed=True, legible="yes", text=text)
    rs = export.readings(conn, rp["reference_point_id"])
    mine = [r for r in rs if r["image_id"] == image_id]
    assert mine and all(r["truth_lat"] is not None and r["truth_m"] < 5 for r in mine)
    assert all(r["truth_lat"] is None for r in rs if r["image_id"] != image_id)
