"""Place consistency check with a small hand-made gazetteer (no data/geo needed)."""

from gps_plate_reader import extract, sightings
from gps_plate_reader.places import Gazetteer, normalize, _place_names

from test_sightings import _db, _plate, _point, _sighting


def _square(lon0, lat0, lon1, lat1):
    return {"type": "Polygon", "coordinates": [[[lon0, lat0], [lon1, lat0], [lon1, lat1], [lon0, lat1], [lon0, lat0]]]}


def _gazetteer():
    g = Gazetteer()
    g.add_state("Hessen", _square(7.8, 49.4, 10.2, 51.7))
    g.add_state("Bayern", _square(9.0, 47.3, 13.8, 50.5))     # overlaps on purpose: border zone
    g.add_state("Brandenburg", _square(11.3, 51.4, 14.8, 53.6))
    g.add_place(["Eschwege"], 51.1881, 10.0527)
    g.add_place(["Freiberg"], 50.9119, 13.3428)
    g.add_place(["Bremerhaven"], 53.5396, 8.5809)
    g.add_place(["Punkt"], 51.1881, 10.0527)                   # a place named like a plate word
    return g


def test_normalize():
    assert normalize("Thüringen, GROSSE Straße") == "thueringen grosse strasse"


def test_state_named_on_the_plate():
    g = _gazetteer()
    hessen = "HESSEN\nGeodätischer Referenzpunkt"
    assert g.check(51.189, 10.056, hessen).result == "consistent"
    bad = g.check(51.189, -49.944, hessen)                     # zone 22 for 32
    assert bad.result == "contradicts" and "outside Germany" in bad.note
    assert g.check(52.6, 13.0, "LGB\nKontrollpunkt").result == "consistent"     # agency -> state
    assert g.check(54.59, 17.04, "LGB\nKontrollpunkt").result == "contradicts"


def test_place_on_the_plate_outranks_state_words_of_sponsors():
    # Freiberg plate: sponsor 'Salzgewinnungsgesellschaft Westfalen' is no state
    text = "TU BERGAKADEMIE · FREIBERG\nSponsoren\nSalzgewinnungs Gesellschaft Westfalen"
    r = _gazetteer().check(50.920, 13.340, text)
    assert r.result == "consistent" and "Freiberg" in r.note


def test_log_text_supports_but_never_contradicts():
    g = _gazetteer()
    log = "Und wieder haben wir einen Kontrollpunkt besucht: 18-10-2026 Bremen, Bremerhaven"
    assert g.check(53.545, 8.572, "GPS Referenzpunkt", log).result == "consistent"
    assert g.check(5.0, 8.0, "GPS Referenzpunkt", log) is None
    assert g.check(51.19, 10.05, "Referenzpunkt") is None      # 'Punkt' is no place name


def test_check_is_cached_per_arguments():
    g = _gazetteer()
    a = g.check(51.189, 10.056, "HESSEN")
    assert g.check(51.189, 10.056, "HESSEN") is a                # same arguments: no new check
    assert g.check(51.189, -49.944, "HESSEN") is not a


def test_place_names_from_geonames_row():
    row = ["1", "München", "Muenchen", "Monaco di Baviera,Munich,Мюнхен,Mnichov"]
    assert _place_names(row) == ["München", "Monaco di Baviera", "Munich", "Mnichov"]


def test_contradicting_reading_is_set_aside_consistent_single_is_kept(monkeypatch):
    monkeypatch.setattr(sightings, "_gazetteer", _gazetteer)
    conn = _db()                                               # station: Rostock only
    # Eschwege: one photo, DMM correct, UTM with zone 22 (South America)
    esch = _sighting(conn, "HESSEN\ngeographisch 51° 11,3499' N (nördl. Breite)\n"
                           "10° 03,3401' E (östl. Länge)\n22 573 796,61 m E (East)\n"
                           "5 671 389,41 m N (North)", "a")
    extract.reparse(conn)
    row = _plate(conn, esch)
    rp = _point(conn, row["reference_point_id"])                 # accepted: plate names Hessen
    assert rp["origin"] == "discovered" and abs(rp["est_lon"] - 10.056) < 1e-3
    checks = dict(conn.execute("SELECT format, place_check FROM coordinate WHERE plate_id = ? AND valid = 1", (esch,)))
    assert checks == {"DMM": "consistent", "UTM": "contradicts"}


def test_reading_at_a_station_is_never_set_aside(monkeypatch):
    monkeypatch.setattr(sightings, "_gazetteer", _gazetteer)
    conn = _db()                                               # Rostock station, plate names Bayern
    p = _sighting(conn, "Bayerische Vermessungsverwaltung\nUTM 32U 705061,4 E\n5997896,5 N", "a")
    extract.reparse(conn)
    assert _plate(conn, p)["link_method"] == "waypoint"


def test_generated_name_follows_the_estimate_manual_name_is_kept(monkeypatch):
    monkeypatch.setattr(sightings, "_gazetteer", _gazetteer)
    conn = _db()
    p = _sighting(conn, "HESSEN\n51° 11,3499' N\n10° 03,3401' E", "a")
    extract.reparse(conn)
    rp = _plate(conn, p)["reference_point_id"]
    conn.execute("UPDATE reference_point SET name = 'unlisted 51.1892 -49.9440' WHERE reference_point_id = ?", (rp,))
    extract.reparse(conn)
    point = _point(conn, rp)                       # no place on the plate: the nearest place
    assert (point["name"], point["city"], point["state"]) == ("Eschwege", "Eschwege", "Hessen")
    conn.execute("UPDATE reference_point SET name = 'Werra plate' WHERE reference_point_id = ?", (rp,))
    extract.reparse(conn)
    assert _point(conn, rp)["name"] == "Werra plate"


def test_discovered_plate_named_after_the_place_on_it(monkeypatch):
    monkeypatch.setattr(sightings, "_gazetteer", _gazetteer)
    conn = _db()
    conn.execute("UPDATE reference_point SET name = 'Eschwege' WHERE reference_point_id = 1")   # name taken
    p = _sighting(conn, "Stadt Eschwege\n51° 11,3499' N\n10° 03,3401' E", "a")
    extract.reparse(conn)
    assert _point(conn, _plate(conn, p)["reference_point_id"])["name"] == "Eschwege (2)"


def _towns():
    g = _gazetteer()
    g.add_place(["Hannover", "Hanover"], 52.3744, 9.7386, 535_000)
    g.add_place(["Robert"], 30.0, -90.0, 6_000)                 # some town of that name
    g.add_place(["Rostock"], 54.0887, 12.1405, 209_000)
    return g


def test_far_town_named_on_the_plate_contradicts():
    g = _towns()
    text = "GPS-Referenzpunkt\nLandeshauptstadt Hannover"
    r = g.check(5.249, 9.456, text)                             # northing missing a digit
    assert r.result == "contradicts" and r.note == "plate names Hannover, reading 5240 km away"
    assert g.check(52.366, 9.738, text).result == "consistent"
    # short names count too (image 84: 'Stadt Köln', reading near Kassel)
    g.add_place(["Köln", "Cologne"], 50.9333, 6.95, 1_000_000)
    r = g.check(51.133, 10.105, "GPS-Referenzpunkt\nUTM\n(32) 577 291 (Ost)\nStadt Köln")
    assert r.result == "contradicts" and r.note.startswith("plate names Köln")


def test_person_names_and_state_plates_do_not_trigger_the_far_town_check():
    g = _towns()
    # 'Robert' is no town here: not after a town word
    assert g.check(50.586, 13.920, "Todestages von Friedrich Robert Helmert") is None
    # a state is named: the state decides (agencies print their head office)
    assert g.check(51.19, 10.05, "HESSEN\nLandeshauptstadt Hannover").result == "consistent"


def test_one_letter_misread_in_a_place_name_and_agency_abbreviations():
    g = _towns()
    r = g.check(54.089, 12.129, "KONTROLLPUNKT\nBEZUGSSYSTEM ETRS89/UTM MV\nBOSTOCK")
    assert r.result == "consistent" and "Rostock" in r.note
    g.add_state("Sachsen-Anhalt", _square(10.5, 51.0, 13.2, 53.0))
    assert g.check(52.12, 13.55, "Geodätischer Referenzpunkt\nVermGeo").result == "contradicts"
    # LVermGeo is also the agency of Rheinland-Pfalz and Schleswig-Holstein
    g.add_state("Schleswig-Holstein", _square(8.0, 53.4, 11.3, 55.1))
    kiel = g.check(54.32, 10.13, "Referenzpunkt\nLVermGeo")
    assert kiel.result == "consistent" and kiel.note == "plate names Schleswig-Holstein"
    assert g.check(52.12, 13.55, "Referenzpunkt\nLVermGeo").result == "contradicts"   # Brandenburg


def test_single_reading_needs_a_place_named_on_the_plate(monkeypatch):
    # image 208: an invented plate 15 km from a station, naming no place -> kept out,
    # although a known plate lies within PLAUSIBLE_M
    monkeypatch.setattr(sightings, "_gazetteer", _gazetteer)
    conn = _db()                                               # Rostock station
    p = _sighting(conn, "Geodätischer Referenzpunkt\nBreite: 54° 12' 34,56\" N\n"
                        "Länge: 12° 03' 12,34\" E", "a")
    extract.reparse(conn)
    assert _plate(conn, p)["reference_point_id"] is None
    # a second photo agreeing with it establishes the plate
    q = _sighting(conn, "Breite: 54° 12' 34,56\" N\nLänge: 12° 03' 12,34\" E", "b")
    extract.reparse(conn)
    assert _plate(conn, p)["reference_point_id"] == _plate(conn, q)["reference_point_id"] is not None


def test_log_names_the_place_only_as_support():
    r = _gazetteer().check(53.545, 8.572, "GPS Referenzpunkt", "Bremerhaven")
    assert r.result == "consistent" and not r.on_plate
    assert _gazetteer().check(53.545, 8.572, "Stadt Bremerhaven").on_plate
