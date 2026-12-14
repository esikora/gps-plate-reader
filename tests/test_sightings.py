from gps_plate_reader import extract
from gps_plate_reader.db import connect
from gps_plate_reader.sightings import update_groups

ROSTOCK = """Kontrollpunkt für mobile Navigation
Länge: 12°08'07,69422"
Breite: 54°05'18,01434"
UTM-Koordinaten Zone 32U
Ostwert 705.061,388 m
Nordwert 5.997.896,517 m
Bezugssystem: ETRS89 / WGS84"""

# Gelnhausen (not a station of the listing): photo A read correctly, photo B with a
# misread easting (1.7 km off) - as images 411 and 334 of the first run
GELNHAUSEN_A = """AMT FÜR BODENMANAGEMENT BÜDINGEN GPS - Referenzpunkt
50° 12' 10" nördl. Breite 32 513 582,51 East
09° 11' 25" östl. Länge 5 561 203,56 North
Höhe: 157,3 m über NN"""
GELNHAUSEN_B = GELNHAUSEN_A.replace("513 582,51", "515 321,87")
GELNHAUSEN_GARBLED = (GELNHAUSEN_A.replace("50° 12' 10\"", "5[?]° 1[?]").replace("09° 11' 25\"", "[?]")
                      .replace("5 561 203,56", "5 [?]"))


def _db():
    conn = connect(":memory:")
    conn.execute("INSERT INTO cache (gc_code, name, imported_at) VALUES ('GCX', 'x', 'now')")
    conn.execute("INSERT INTO reference_point (name) VALUES ('Rostock')")
    conn.execute("INSERT INTO waypoint (code, cache_code, lat, lon, reference_point_id) "
                 "VALUES ('17X', 'GCX', 54.088333, 12.135467, 1)")
    return conn


def _station_near_gelnhausen(conn):
    """A listed station 20 km from Gelnhausen (Hanau): a known plate within PLAUSIBLE_M."""
    rp = conn.execute("INSERT INTO reference_point (name) VALUES ('Hanau')").lastrowid
    conn.execute("INSERT INTO waypoint (code, cache_code, lat, lon, reference_point_id) "
                 "VALUES ('18X', 'GCX', 50.1264, 8.9283, ?)", (rp,))


def _sighting(conn, text, sha):
    image_id = conn.execute(
        "INSERT INTO image (cache_code, source, url, file_name, sha256) VALUES ('GCX', 'listing', ?, 'f', ?)",
        (f"u{sha}{conn.execute('SELECT count(*) FROM image').fetchone()[0]}", sha)).lastrowid
    ex = conn.execute("INSERT INTO extraction (image_id, algo, algo_version, extracted_at, status) "
                      "VALUES (?, 'test', '0', 'now', 'ok')", (image_id,)).lastrowid
    return conn.execute("INSERT INTO plate (extraction_id, image_id, plate_text, detect_confidence) "
                        "VALUES (?, ?, ?, 'high')", (ex, image_id, text)).lastrowid


def _plate(conn, plate_id):
    return conn.execute("SELECT * FROM plate WHERE plate_id = ?", (plate_id,)).fetchone()


def _point(conn, rp):
    return conn.execute("SELECT * FROM reference_point WHERE reference_point_id = ?", (rp,)).fetchone()


def test_station_linked_even_if_the_geographic_value_is_misread():
    conn = _db()
    p = _sighting(conn, ROSTOCK.replace("54°05'", "51°05'"), "a")     # latitude 330 km off
    extract.reparse(conn)
    row = _plate(conn, p)
    assert (row["reference_point_id"], row["link_method"]) == (1, "waypoint")
    assert row["reading_status"] == "conflict"
    rp = _point(conn, 1)
    # one photo, two values; the station waypoint rules out the misread latitude
    assert rp["est_status"] == "single" and abs(rp["est_lat"] - 54.08834) < 1e-4


def test_conflict_stays_open_without_station():
    conn = _db()
    _station_near_gelnhausen(conn)
    p = _sighting(conn, GELNHAUSEN_B, "a")                # unlisted plate, own cross-check fails
    extract.reparse(conn)
    assert _point(conn, _plate(conn, p)["reference_point_id"])["est_status"] == "conflict"


# GELNHAUSEN_A misread in both formats (lat +3.7 km, northing +4 km): one unverified photo
GELNHAUSEN_COPY = GELNHAUSEN_A.replace("12' 10", "14' 10").replace("5 561 203", "5 565 203")


def test_misread_copy_joins_the_known_plate():
    conn = _db()
    a, b = _sighting(conn, GELNHAUSEN_A, "a"), _sighting(conn, GELNHAUSEN_A, "b")
    copy = _sighting(conn, GELNHAUSEN_COPY, "c")
    extract.reparse(conn)
    known = _plate(conn, a)["reference_point_id"]
    pc = _plate(conn, copy)
    assert (pc["reference_point_id"], pc["link_method"], pc["group_check"]) == (known, "text", "differs")
    assert _point(conn, known)["est_status"] == "confirmed"
    assert conn.execute("SELECT count(*) FROM reference_point WHERE origin = 'discovered'").fetchone()[0] == 1


def test_unverified_plate_without_a_shared_word_stays_separate():
    conn = _db()
    a, b = _sighting(conn, GELNHAUSEN_A, "a"), _sighting(conn, GELNHAUSEN_A, "b")
    other = _sighting(conn, "50° 14' 10\" N\n09° 11' 25\" E\nUTM 32U 513582,51 E\n5565203,56 N", "c")
    extract.reparse(conn)
    assert _plate(conn, other)["reference_point_id"] not in (None, _plate(conn, a)["reference_point_id"])


def test_unlisted_plate_from_two_photos_misread_resolved():
    conn = _db()
    a, b = _sighting(conn, GELNHAUSEN_A, "a"), _sighting(conn, GELNHAUSEN_B, "b")
    extract.reparse(conn)
    pa, pb = _plate(conn, a), _plate(conn, b)
    assert pa["reference_point_id"] == pb["reference_point_id"] != 1
    assert pa["link_method"] == pb["link_method"] == "coordinate"
    assert (pa["reading_status"], pb["reading_status"]) == ("confirmed", "conflict")
    assert pa["group_check"] == pb["group_check"] == "agrees"          # B's geographic value agrees
    rp = _point(conn, pa["reference_point_id"])
    assert rp["origin"] == "discovered" and rp["name"].startswith("unlisted 50.20")
    assert (rp["est_status"], rp["photos"], rp["supporting_photos"]) == ("confirmed", 2, 2)
    utm_b = conn.execute("SELECT estimate_m FROM coordinate WHERE plate_id = ? AND format = 'UTM'",
                         (b,)).fetchone()[0]
    assert 1500 < utm_b < 2000                            # the misread value is marked

    # stable: regrouping keeps the discovered point, a new sighting joins it
    rp_id = pa["reference_point_id"]
    c = _sighting(conn, GELNHAUSEN_A, "c")
    extract.reparse(conn)
    assert _plate(conn, c)["reference_point_id"] == rp_id
    assert conn.execute("SELECT count(*) FROM reference_point WHERE origin = 'discovered'").fetchone()[0] == 1


def test_identical_files_count_as_one_photo():
    conn = _db()
    _station_near_gelnhausen(conn)
    _sighting(conn, GELNHAUSEN_B, "same")
    p = _sighting(conn, GELNHAUSEN_B, "same")
    extract.reparse(conn)
    rp = _point(conn, _plate(conn, p)["reference_point_id"])
    assert rp["photos"] == 1 and rp["est_status"] == "conflict"


def test_link_by_text_and_manual_link_kept():
    conn = _db()
    a = _sighting(conn, GELNHAUSEN_A, "a")
    g = _sighting(conn, GELNHAUSEN_GARBLED, "g")
    extract.reparse(conn)
    assert _plate(conn, g)["link_method"] == "text"
    assert _plate(conn, g)["reference_point_id"] == _plate(conn, a)["reference_point_id"]

    conn.execute("UPDATE plate SET reference_point_id = 1, link_method = 'manual' WHERE plate_id = ?", (g,))
    update_groups(conn)
    assert (_plate(conn, g)["reference_point_id"], _plate(conn, g)["link_method"]) == (1, "manual")


def test_cached_similarity_is_the_difflib_ratio():
    import difflib
    from gps_plate_reader.sightings import TEXT_SIMILARITY, _similarity
    a, b, far = "geodaetischer referenzpunkt gelnhausen", "geodaetscher referenzpunkt gelnhauzen", "xyz 123"
    m = difflib.SequenceMatcher(None, "", b)
    assert _similarity(a, m) == difflib.SequenceMatcher(None, a, b).ratio() >= TEXT_SIMILARITY
    assert _similarity(a, m) == _similarity(a, m)               # second call from the cache
    assert _similarity(far, m) == 0.0                           # cannot reach the threshold


def test_warm_caches_does_not_write():
    from gps_plate_reader.sightings import warm_caches
    conn = _db()
    _sighting(conn, GELNHAUSEN_A, "a")
    _sighting(conn, GELNHAUSEN_GARBLED, "g")
    conn.commit()
    before = conn.total_changes
    warm_caches(conn)
    assert conn.total_changes == before
    assert conn.execute("SELECT count(*) FROM reference_point WHERE origin = 'discovered'").fetchone()[0] == 0


def test_orphaned_discovered_point_is_removed():
    conn = _db()
    p = _sighting(conn, GELNHAUSEN_A, "a")
    extract.reparse(conn)
    conn.execute("DELETE FROM plate WHERE plate_id = ?", (p,))
    update_groups(conn)
    assert conn.execute("SELECT count(*) FROM reference_point WHERE origin = 'discovered'").fetchone()[0] == 0


def test_far_away_misread_takes_no_part_in_the_estimate():
    # image 20: zone digits of the easting misread (22 for 32) -> a position in South America
    conn = _db()
    text = ("geographisch 54° 05,3002' N (nördl. Breite)\n12° 08,1282' E (östl. Länge)\n"
            "22 705 061,39 m E (East)\n5 997 896,52 m N (North)")
    p = _sighting(conn, text, "a")
    extract.reparse(conn)
    rp = _point(conn, _plate(conn, p)["reference_point_id"])
    assert rp["name"] == "Rostock" and abs(rp["est_lon"] - 12.1355) < 1e-3
    far = conn.execute("SELECT estimate_m FROM coordinate WHERE plate_id = ? AND format = 'UTM'",
                       (p,)).fetchone()
    assert far["estimate_m"] > 1_000_000          # kept and visible, but not the estimate


def test_far_away_plate_seen_in_two_photos_is_kept():
    # a real plate far from the listing (Sydney) in two photos: not a misread
    conn = _db()
    text = "Breite: 33° 51,408' S\nLänge: 151° 12,918' E"
    a, b = _sighting(conn, text, "a"), _sighting(conn, text, "b")
    extract.reparse(conn)
    rp = _point(conn, _plate(conn, a)["reference_point_id"])
    assert rp["origin"] == "discovered" and rp["est_status"] == "confirmed"
    assert _plate(conn, b)["reference_point_id"] == rp["reference_point_id"]


def test_two_unrelated_misreads_do_not_confirm_each_other():
    # images 53/59: zone 35 read for 33 in two photos, 300 km apart, far from every station
    conn = _db()
    a = _sighting(conn, "ZONE 35U E: 406433 N: 5602401", "a")
    b = _sighting(conn, "Zone: 35U E: 313 336,195m N: 5907185,664m", "b")
    extract.reparse(conn)
    assert _plate(conn, a)["reference_point_id"] is None
    assert _plate(conn, b)["reference_point_id"] is None


def test_far_away_plate_passing_its_own_cross_check_is_kept():
    conn = _db()
    # Sydney, geographic and UTM agree: established on its own, although 16,000 km away
    q = _sighting(conn, "33.85680° S\n151.21530° E\nUTM Zone 56H E 334900.6 m N 6252288.8 m", "b")
    extract.reparse(conn)
    assert _plate(conn, q)["cross_check"] == "ok"
    assert _point(conn, _plate(conn, q)["reference_point_id"])["origin"] == "discovered"


def test_unverified_single_far_from_known_plates_is_kept_out():
    # Gelnhausen, one photo, own cross-check fails, nothing known within 50 km: no plate yet
    conn = _db()
    p = _sighting(conn, GELNHAUSEN_B, "a")
    extract.reparse(conn)
    assert _plate(conn, p)["reference_point_id"] is None
    assert conn.execute("SELECT count(*) FROM reference_point WHERE origin = 'discovered'").fetchone()[0] == 0
    # a second photo agreeing with one of its values establishes the plate
    q = _sighting(conn, GELNHAUSEN_B, "b")
    extract.reparse(conn)
    assert _plate(conn, p)["reference_point_id"] == _plate(conn, q)["reference_point_id"] is not None


def _image_of(conn, plate_id):
    return _plate(conn, plate_id)["image_id"]


def test_ground_truth_position_establishes_the_agreeing_coordinate():
    # Kassel, image 465: one photo, cross-check fails, no place on the plate - but a reviewer
    # read the coordinate. The agreeing value counts, the misread one stays set aside.
    from gps_plate_reader.truth import add_truth
    conn = _db()
    p = _sighting(conn, GELNHAUSEN_B, "a")
    extract.reparse(conn)
    assert _plate(conn, p)["reference_point_id"] is None
    add_truth(conn, _image_of(conn, p), "R", has_plate=True, text=GELNHAUSEN_A)
    update_groups(conn)
    rp = _point(conn, _plate(conn, p)["reference_point_id"])
    assert rp["origin"] == "discovered" and abs(rp["est_lat"] - (50 + 12 / 60 + 10 / 3600)) < 1e-3
    utm = conn.execute("SELECT estimate_m FROM coordinate WHERE plate_id = ? AND format = 'UTM'",
                       (p,)).fetchone()
    assert utm["estimate_m"] is None or utm["estimate_m"] > 1_000      # the misread easting is no candidate


def test_ground_truth_position_elsewhere_establishes_nothing():
    from gps_plate_reader.truth import add_truth
    conn = _db()
    p = _sighting(conn, GELNHAUSEN_B, "a")
    extract.reparse(conn)
    add_truth(conn, _image_of(conn, p), "R", has_plate=True, text="Breite: 50° 30' 00\"\nLänge: 9° 30' 00\"")
    update_groups(conn)
    assert _plate(conn, p)["reference_point_id"] is None


def test_new_photo_joins_a_plate_linked_by_ground_truth():
    # Ingolstadt: the first photo is linked by a ground-truth row; a second photo of the same
    # plate (own photo, cross-check passed) became a plate of its own, "Ingolstadt (2)"
    from gps_plate_reader.truth import add_truth
    conn = _db()
    rp = conn.execute("INSERT INTO reference_point (name, origin, notes) VALUES ('Gelnhausen', 'discovered', 'x')").lastrowid
    first = _sighting(conn, GELNHAUSEN_A, "a")
    add_truth(conn, _image_of(conn, first), "R", has_plate=True, coordinates_printed=True, legible="no",
              reference_point_id=rp)
    extract.reparse(conn)
    assert tuple(_plate(conn, first)[k] for k in ("reference_point_id", "link_method")) == (rp, "truth")
    second = _sighting(conn, GELNHAUSEN_A, "b")
    extract.reparse(conn)
    assert tuple(_plate(conn, second)[k] for k in ("reference_point_id", "link_method")) == (rp, "coordinate")
    assert _point(conn, rp)["photos"] == 2
    assert conn.execute("SELECT count(*) FROM reference_point WHERE origin = 'discovered'").fetchone()[0] == 1
