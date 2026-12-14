import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from gps_plate_reader import extract
from gps_plate_reader.db import connect
from gps_plate_reader.truth_app import image_detail, list_images, make_handler

from test_sightings import GELNHAUSEN_A, GELNHAUSEN_B


@pytest.fixture()
def db(tmp_path):
    path = tmp_path / "t.sqlite"
    conn = connect(path)
    conn.execute("INSERT INTO cache (gc_code, name, imported_at) VALUES ('GCX', 'x', 'now')")
    for n, text in enumerate((GELNHAUSEN_A, GELNHAUSEN_B), start=1):
        img = tmp_path / f"{n}.jpg"
        img.write_bytes(b"\xff\xd8fake")
        conn.execute("INSERT INTO image (cache_code, source, url, file_name, sha256, downloaded, local_path) "
                     "VALUES ('GCX', 'listing', ?, ?, ?, 1, ?)", (f"u{n}", f"{n}.jpg", f"s{n}", str(img)))
        ex = conn.execute("INSERT INTO extraction (image_id, algo, algo_version, model, extracted_at, status, "
                          "raw_output) VALUES (?, 'test', '0', 'm', 'now', 'ok', ?)",
                          (n, json.dumps({"read": [{"box_px": [10, 10, 50, 40],
                                                    "corners_px": [[10, 10], [50, 10], [50, 40], [10, 40]]}]}))).lastrowid
        conn.execute("INSERT INTO plate (extraction_id, image_id, plate_text, detect_confidence, polygon) "
                     "VALUES (?, ?, ?, ?, '[[10,10],[50,10],[50,40],[10,40]]')",
                     (ex, n, text, "high" if n == 1 else "low"))
    conn.commit()
    extract.reparse(conn)
    conn.close()
    return path


@pytest.fixture()
def server(db):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(db))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


def _call(url, method="GET", body=None):
    req = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def test_list_and_detail(db):
    conn = connect(db)
    images = {r["image_id"]: r for r in list_images(conn, "Person")}
    assert "low_conf" in images[2]["flags"] and images[2]["priority"] > images[1]["priority"]
    from gps_plate_reader.truth_app import physical_plates
    known = physical_plates(conn)
    assert any(r["physical"] for r in images.values())
    assert all(i in known for r in images.values() for i in r["physical"])
    d = image_detail(conn, 1)
    (plate,) = d["extractions"][0]["plates"]
    assert plate["box"] == [10, 10, 50, 40] and plate["order_no"] == 1 and plate["coordinates"]


def test_repair_hints_in_list(db):
    from gps_plate_reader.truth_app import repair_hints
    hints = repair_hints(json.dumps([
        "geographic and UTM differ by 278867 m",
        "repair: DMM longitude.deg 5 → 9 (5→9) would pass the cross-check (0.07 m)",
        "vs estimate: UTM easting 395738.72 → 395736.72 (8→6), northing 5845784.48 → 5845764.48 (8→6) (0.00 m)"]))
    assert [(h["source"], h["digits"]) for h in hints] == [("cross-check", 1), ("estimate", 2)]
    assert repair_hints(None) == []
    conn = connect(db)
    conn.execute("UPDATE plate SET warnings = ? WHERE image_id = 2", (json.dumps([hints[0]["text"]]),))
    images = {r["image_id"]: r for r in list_images(conn)}
    assert images[1]["repairs"] == []
    (h,) = images[2]["repairs"]
    assert h["source"] == "cross-check" and h["digits"] == 1 and h["plate_id"]


def test_page_image_and_truth_round_trip(server):
    assert _call(server + "/")[0] == 200
    assert _call(server + "/ui/app.js")[0] == 200
    assert _call(server + "/ui/../db.py")[0] == 404
    status, body = _call(server + "/api/images/1/file")
    assert status == 200 and body.startswith(b"\xff\xd8")

    new = {"reviewer": "Person", "image_id": 1, "plate_no": 1, "basis": "photo", "has_plate": True,
           "coordinates_printed": True, "legible": "yes", "text": "50° 12' 10\" N\n09° 11' 25\" E",
           "printed_names": "Barbarossastadt Gelnhausen", "region": [[10, 10], [50, 10], [50, 40], [10, 40]]}
    status, body = _call(server + "/api/truth", "POST", new)
    assert status == 200
    tid = json.loads(body)["truth_id"]
    detail = json.loads(_call(server + "/api/images/1")[1])
    (row,) = detail["truth"]
    assert row["counts"] and abs(row["lat"] - 50.20278) < 1e-4 and row["region"][1] == [50, 10]
    assert detail["extractions"][0]["plates"][0]["score"]["verdict"] == "correct"

    # only the same reviewer may change or delete the row
    assert _call(server + "/api/truth", "POST", {"reviewer": "Other", "truth_id": tid, "legible": "no"})[0] == 403
    assert _call(server + "/api/truth", "POST", {"reviewer": "Person", "truth_id": tid, "legible": "partly"})[0] == 200
    assert json.loads(_call(server + "/api/images/1")[1])["truth"][0]["legible"] == "partly"
    assert _call(server + f"/api/truth/{tid}?reviewer=Other", "DELETE")[0] == 403
    assert _call(server + f"/api/truth/{tid}?reviewer=Person", "DELETE")[0] == 200
    assert _call(server + "/api/truth", "POST", {"image_id": 1})[0] == 400       # no reviewer


def test_parse_preview(server):
    status, body = _call(server + "/api/parse", "POST", {"text": "UTM 32U 513582,51 E 5561203,56 N"})
    r = json.loads(body)
    assert status == 200 and r["coordinates"][0]["valid"] and r["coordinates"][0]["format"] == "UTM"
    # Kassel (image 465): 9° read as 5°, the preview shows the repair
    text = "51° 18,7364' N\n5° 29,5402' E\nUTM 32U 534314,52 E\n5684666,82 N"
    r = json.loads(_call(server + "/api/parse", "POST", {"text": text})[1])
    assert r["cross_check"] == "repaired" and r["repair"]["text"] == "DMM longitude.deg 5 → 9 (5→9)"


def test_parse_preview_with_question_marks():
    from gps_plate_reader.truth_app import parse_preview
    # Potsdam (image 434): DMS legible, the northing's decimals not: position from the DMS,
    # the UTM is partly legible (no error) and cross-checked by its legible digits
    r = parse_preview("Länge: 13° 03' 28,963\"\nBreite: 52° 23' 42,053\"\n"
                      "Ostwert: Zone 33U 367866,81 m\nNordwert: 5806748,?? m")
    assert r["position"]["format"] == "DMS" and r["partly"] is None
    assert [(c["format"], c["partly"]) for c in r["coordinates"]] == [("DMS", False), ("UTM", True)]
    assert r["cross_check"] == "ok" and r["cross_check_partly"] == "UTM"
    r = parse_preview("Länge: 13° 03' 28,963\"\nBreite: 52° 23' 42,053\"\n"
                      "Ostwert: Zone 33U 367466,81 m\nNordwert: 5806748,?? m")     # easting 400 m off
    assert r["cross_check"] == "mismatch"
    # image 42: the parser alone drops the '?' and takes the rest as a valid DMS: no position
    r = parse_preview("Länge: 13° ?3' ??,??3''\nBreite: 52° 23' ?2,0??''")
    assert r["position"] is None and r["partly"] and r["coordinates"][0]["partly"]


def test_duplicate_files_are_folded_and_share_ground_truth(db):
    from gps_plate_reader.truth import add_truth, evaluate
    conn = connect(db)
    conn.execute("UPDATE image SET sha256 = 's1' WHERE image_id = 2")      # same file as image 1
    conn.commit()
    (entry,) = list_images(conn, "Person")
    assert entry["image_id"] == 1 and entry["duplicates"] == [2] and "low_conf" in entry["flags"]
    add_truth(conn, 1, "Person", has_plate=True, coordinates_printed=True, legible="yes",
              text="50° 12' 10\" N\n09° 11' 25\" E")
    verdicts = {s.image_id: s.verdict for s in evaluate(conn)}
    assert verdicts == {1: "correct", 2: "partly"}                       # image 2: misread UTM
    d = image_detail(conn, 2)
    assert d["duplicates"] == [1] and len(d["truth"]) == 1 and len(d["extractions"]) == 2


def test_legible_follows_printed():
    from gps_plate_reader.truth_app import _truth_fields
    assert _truth_fields({"has_plate": False, "coordinates_printed": True, "legible": "yes"})["legible"] is None
    assert _truth_fields({"has_plate": True, "coordinates_printed": False, "legible": "yes"})["legible"] is None
    assert _truth_fields({"has_plate": True, "coordinates_printed": None})["legible"] == "no"
    with pytest.raises(ValueError):
        _truth_fields({"has_plate": True, "coordinates_printed": True, "legible": None})


def test_regroup_and_code_status(server, tmp_path):
    status, body = _call(server + "/api/regroup", "POST", {})
    r = json.loads(body)
    assert status == 200 and {"physical", "links_changed", "set_aside"} <= r.keys()
    assert json.loads(_call(server + "/api/status")[1]) == {"code_changed": []}

    from gps_plate_reader.truth_app import code_changes, code_fingerprint
    (tmp_path / "a.py").write_text("x = 1")
    start = code_fingerprint(tmp_path)
    (tmp_path / "a.py").write_text("x = 2")
    (tmp_path / "b.sql").write_text("")
    assert code_changes(start, tmp_path) == ["a.py", "b.sql"]


def test_busy_database_gives_a_clear_message(server, db):
    import sqlite3
    other = sqlite3.connect(db, timeout=0)
    other.execute("BEGIN EXCLUSIVE")
    try:
        status, body = _call(server + "/api/regroup", "POST", {})
    finally:
        other.rollback()
        other.close()
    assert status == 409 and "busy" in json.loads(body)["error"]


def test_pixel_quality_in_list_and_detail(db):
    conn = connect(db)
    metrics = json.dumps({"v": 1, "char_px": 6.0, "small_px": 6.0, "edge_px": 1.5, "effective": 4.0,
                          "sizes": [[6.0, 12, 2]], "plate_px": 200, "chars": 12})
    pid = conn.execute("SELECT plate_id FROM plate WHERE image_id = 2").fetchone()[0]
    conn.execute("UPDATE plate SET pixel_quality = ?, pixel_class = 'unreadable' WHERE plate_id = ?", (metrics, pid))
    images = {r["image_id"]: r for r in list_images(conn)}
    assert images[2]["pixel"] == "unreadable" and images[1]["pixel"] is None
    (plate,) = image_detail(conn, 2)["extractions"][0]["plates"]
    assert plate["pixel_class"] == "unreadable" and plate["pixel_quality"]["sizes"] == [[6.0, 12, 2]]


def test_physical_plate_edited_by_hand(server, db):
    from gps_plate_reader.sightings import update_groups
    conn = connect(db)
    rp_id, old = conn.execute("SELECT reference_point_id, name FROM reference_point "
                              "WHERE origin = 'discovered'").fetchone()
    url = f"{server}/api/reference-points/{rp_id}"
    assert json.loads(_call(url)[1])["name"] == old
    status, body = _call(url, "POST", {"reviewer": "Person", "name": "Gelnhausen (Kaiserpfalz)",
                                       "official_name": "GRP Gelnhausen", "notes": "near the palace"})
    rp = json.loads(body)
    assert status == 200 and rp["name"] == "Gelnhausen (Kaiserpfalz)" and rp["official_name"] == "GRP Gelnhausen"
    assert rp["notes"].startswith("near the palace\n(edited by Person, ")
    update_groups(conn)                                     # a name given by hand stays
    assert conn.execute("SELECT name FROM reference_point WHERE reference_point_id = ?", (rp_id,)).fetchone()[0] \
        == "Gelnhausen (Kaiserpfalz)"
    # a second edit replaces the stamp instead of adding one
    rp = json.loads(_call(url, "POST", {"reviewer": "Other", "notes": rp["notes"]})[1])
    assert rp["notes"].count("(edited by") == 1 and "Other" in rp["notes"]
    # refused: no reviewer, a name that looks generated, coordinates without source or half
    for change, error in (({"name": "x"}, "reviewer"),
                          ({"reviewer": "P", "name": "unlisted 50.2029 9.1903"}, "generated"),
                          ({"reviewer": "P", "official_lat": "50,2", "official_lon": "9,2"}, "source"),
                          ({"reviewer": "P", "official_lat": "50,2", "official_source": "u"}, "both")):
        status, body = _call(url, "POST", change)
        assert status == 400 and error in json.loads(body)["error"], (change, body)
    rp = json.loads(_call(url, "POST", {"reviewer": "P", "official_lat": "50,20286", "official_lon": "9.19032",
                                        "official_system": "ETRS89", "official_source": "https://example.org"})[1])
    assert (rp["official_lat"], rp["official_lon"]) == (50.20286, 9.19032)
    conn.execute("INSERT INTO reference_point (name, origin) VALUES ('Taken', 'listing')")
    conn.commit()
    status, body = _call(url, "POST", {"reviewer": "P", "name": "Taken"})
    assert status == 400 and "already named" in json.loads(body)["error"]


def test_map_and_export(server):
    status, body = _call(f"{server}/api/map")
    plates = json.loads(body)["plates"]
    assert status == 200 and plates and all("est_status" in p for p in plates)
    rp = plates[0]["reference_point_id"]
    status, body = _call(f"{server}/api/map/{rp}/readings")
    assert status == 200 and json.loads(body)
    status, body = _call(f"{server}/api/export.gpx?status=confirmed,single,conflict")
    assert status == 200 and b"<wpt" in body
    status, body = _call(f"{server}/api/export.csv")
    assert status == 200 and body.startswith(b"reference_point_id,name,")
    status, _ = _call(f"{server}/ui/map.js")
    assert status == 200


def test_visual_match_endpoints(server, db):
    conn = connect(db)
    rp = conn.execute("SELECT reference_point_id FROM plate WHERE reference_point_id IS NOT NULL").fetchone()[0]
    conn.execute("INSERT INTO visual_match (image_id, reference_point_id, inliers, matches) VALUES (2, ?, 20, 30)", (rp,))
    conn.commit()
    conn.close()
    status, body = _call(f"{server}/api/images/2")
    (m,) = json.loads(body)["visual_matches"]
    assert m["status"] == "candidate"
    status, _ = _call(f"{server}/api/visual-matches", "POST", {"image_id": 2, "reference_point_id": rp, "verdict": "confirmed"})
    assert status == 400                                    # no reviewer
    status, _ = _call(f"{server}/api/visual-matches", "POST",
                      {"image_id": 2, "reference_point_id": rp, "verdict": "confirmed", "reviewer": "R"})
    assert status == 200
    images = {r["image_id"]: r for r in json.loads(_call(f"{server}/api/images")[1])["images"]}
    assert images[2]["matches"][0]["status"] == "confirmed" and rp in images[2]["physical"]
    status, body = _call(f"{server}/api/match-run")
    assert status == 200 and json.loads(body)["running"] is False
    status, _ = _call(f"{server}/api/match-templates", "POST", {"image_id": 1, "reference_point_id": rp, "box": [0, 0, 50, 50]})
    assert status == 400                                    # no reviewer


def test_create_physical_plate_by_hand(server, db):
    status, _ = _call(f"{server}/api/reference-points", "POST", {"name": "Socket X"})
    assert status == 400                                    # no reviewer
    status, body = _call(f"{server}/api/reference-points", "POST",
                         {"name": "Socket X", "city": "Rostock", "status": "damaged", "reviewer": "R"})
    rp = json.loads(body)
    assert status == 200 and rp["origin"] == "discovered" and rp["est_lat"] is None
    assert rp["status"] == "damaged" and "(created by R," in rp["notes"]
    status, body = _call(f"{server}/api/reference-points", "POST", {"name": "Socket X", "reviewer": "R"})
    assert status == 400 and b"already named" in body
    status, body = _call(f"{server}/api/reference-points", "POST", {"name": "unlisted 54.0883 12.1290", "reviewer": "R"})
    assert status == 400 and b"generated name" in body
    names = [r["name"] for r in json.loads(_call(f"{server}/api/reference-points")[1])]
    assert "Socket X" in names
    status, _ = _call(f"{server}/api/regroup", "POST", {})  # kept: made by hand
    detail = json.loads(_call(f"{server}/api/reference-points/{rp['reference_point_id']}")[1])
    assert detail["name"] == "Socket X" and detail["templates"] == []
    assert detail["matches"] == {"accepted": 0, "confirmed": 0, "candidate": 0, "rejected": 0}
    plates = json.loads(_call(f"{server}/api/map")[1])["plates"]
    assert any(p["name"] == "Socket X" and p["lat"] is None for p in plates)
    csv_text = _call(f"{server}/api/export.csv?status=none")[1].decode()
    assert "Socket X" in csv_text and "Gelnhausen" not in csv_text


INGOLSTADT_UTM = (48.7772539, 11.3921578)       # 32U 675740,7 5405454,8 (the plate in IMG_0402)


@pytest.mark.parametrize("text", ["32U 675740,70 5405454,80", "UTM 32U 675740.7 E 5405454.8 N",
                                  "Zone 32 Ostwert 675740,7 Nordwert 5405454,8", "32 675740,70 5405454,80",
                                  "UTM32 675740.7 5405454.8", "32 675740.7, 5405454.8"])
def test_official_position_utm(text):
    from gps_plate_reader.truth_app import official_position
    p = official_position(text, "ETRS89")
    assert p["format"] == "UTM" and p["epsg"] == 25832
    assert abs(p["lat"] - INGOLSTADT_UTM[0]) < 1e-6 and abs(p["lon"] - INGOLSTADT_UTM[1]) < 1e-6


def test_official_position_degrees_and_errors():
    from gps_plate_reader.truth_app import official_position
    assert official_position("48° 46,6352' N 11° 23,5294' E")["format"] == "DMM"
    for bad in ("", "hello", "32 12 5405454,8", "61 675740 5405454"):
        with pytest.raises(ValueError):
            official_position(bad)


def test_official_text_sets_the_decimal_values(server, db):
    conn = connect(db)
    rp_id = conn.execute("SELECT reference_point_id FROM reference_point WHERE origin = 'discovered'").fetchone()[0]
    url = f"{server}/api/reference-points/{rp_id}"
    rp = json.loads(_call(url, "POST", {"reviewer": "P", "official_text": "32U 675740,70 5405454,80",
                                        "official_lat": "1", "official_lon": "2",       # ignored: the text decides
                                        "official_system": "ETRS89", "official_source": "https://example.org"})[1])
    assert rp["official_text"] == "32U 675740,70 5405454,80"
    assert abs(rp["official_lat"] - INGOLSTADT_UTM[0]) < 1e-6 and abs(rp["official_lon"] - INGOLSTADT_UTM[1]) < 1e-6
    status, body = _call(url, "POST", {"reviewer": "P", "official_text": "not a position"})
    assert status == 400 and "not understood" in json.loads(body)["error"]
    status, body = _call(f"{server}/api/official-position?text=32+675740,7+5405454,8")
    assert status == 200 and json.loads(body)["format"] == "UTM"
    assert _call(f"{server}/api/official-position?text=xyz")[0] == 400


def test_ground_truth_names_the_plate_of_a_photo_without_reading(db):
    # images 483, 496-499: the model found no plate, the reviewer named the physical plate;
    # the photo belongs under that plate in the tree and in the map's image list
    from gps_plate_reader import export
    from gps_plate_reader.truth import add_truth
    conn = connect(db)
    rp = conn.execute("INSERT INTO reference_point (name, origin, notes) VALUES ('Wiesbaden', 'discovered', 'x')").lastrowid
    conn.execute("INSERT INTO image (cache_code, source, url, file_name, sha256, downloaded) "
                 "VALUES ('GCX', 'listing', 'u3', '3.jpg', 's3', 1)")
    add_truth(conn, 3, "R", plate_no=0, has_plate=False, reference_point_id=rp)
    rows = {r["image_id"]: r for r in list_images(conn)}
    assert rows[3]["physical"] == [rp]
    (row,) = [r for r in export.results(conn) if r["reference_point_id"] == rp]
    assert row["image_ids"] == [3]


def test_map_folder_filter(server, db, tmp_path):
    from gps_plate_reader import export
    conn = connect(db)
    plates = [p for p in export.results(conn) if p["image_ids"]]
    assert plates and all(p["folders"] == [tmp_path.name] for p in plates)    # fixture photos lie in tmp_path
    assert [p["reference_point_id"] for p in export.results(conn, folder=tmp_path.name)] == \
        [p["reference_point_id"] for p in plates]
    assert export.results(conn, folder="Elsewhere") == []
    status, body = _call(f"{server}/api/export.csv?folder=Elsewhere")
    assert status == 200 and len(body.decode().strip().splitlines()) == 1                # header only
