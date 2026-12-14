import pytest

from gps_plate_reader.parse_coords import (
    latitude_band,
    make_utm,
    parse_angles,
    parse_number,
    parse_plate,
    parse_plate_text,
    parse_text,
    scan_fields,
)

# ---------------------------------------------------------------------------
# Ground truth plates (see docs/parsing.md)
# ---------------------------------------------------------------------------

ROSTOCK = [
    {"label": None, "value": "Kontrollpunkt für mobile Navigation"},
    {"label": "Länge", "value": "12°08'07,69422\""},
    {"label": "Breite", "value": "54°05'18,01434\""},
    {"label": "Zone", "value": "32U"},
    {"label": "Ostwert", "value": "705.061,388 m"},
    {"label": "Nordwert", "value": "5.997.896,517 m"},
    {"label": "Ellipsoidisch", "value": "53,363 m"},
    {"label": "Normalhöhe", "value": "14,984 m ü. NHN"},
]

MEISSEN = [
    {"label": None, "value": "Geodätischer Referenzpunkt"},
    {"label": None, "value": "51.163280° n. B."},
    {"label": None, "value": "13.487485° ö. L."},
    {"label": None, "value": "UTM Zone 33N E 394243.0 m N 5669070.0 m"},
    {"label": "ellips. Höhe", "value": "150.3 m"},
    {"label": "Normalhöhe", "value": "107.1 m"},
    {"label": None, "value": "28. Juni 2026"},
]


def _by_format(result):
    return {c.format: c for c in result.coordinates}


def test_rostock():
    r = parse_plate(ROSTOCK, system="ETRS89 / WGS84")
    c = _by_format(r)
    assert set(c) == {"DMS", "UTM"}
    dms, utm = c["DMS"], c["UTM"]
    assert dms.valid and utm.valid
    assert dms.lat == pytest.approx(54.0883373, abs=1e-7)
    assert dms.lon == pytest.approx(12.1354706, abs=1e-7)
    assert dms.parsed["lat"] == {"hemi": None, "deg": "54", "min": "05", "sec": "18.01434"}
    assert dms.epsg == 4258
    # extended zone: printed zone 32 is used although 12.13°E is normally zone 33
    assert utm.parsed == {"zone": 32, "letter": "U", "band": "U", "hemisphere": "N",
                          "easting": "705061.388", "northing": "5997896.517"}
    assert utm.epsg == 25832
    assert utm.lat == pytest.approx(54.0883373, abs=1e-7)
    assert r.cross_check == "ok" and r.cross_check_m < 0.001
    assert any("Ellipsoidisch" in i for i in r.ignored)
    assert any("NHN" in i for i in r.ignored)
    assert not utm.warnings


def test_meissen():
    r = parse_plate(MEISSEN, system="ETRS89")
    c = _by_format(r)
    assert set(c) == {"DD", "UTM"}
    dd, utm = c["DD"], c["UTM"]
    assert (dd.lat, dd.lon) == (pytest.approx(51.163280, abs=1e-9), pytest.approx(13.487485, abs=1e-9))
    assert dd.parsed == {"lat": {"hemi": "N", "deg": "51.163280"},
                         "lon": {"hemi": "E", "deg": "13.487485"}}
    # 'N' after the zone is the hemisphere, not latitude band N (equator)
    assert utm.parsed["letter"] == "N" and utm.parsed["band"] is None
    assert utm.parsed["easting"] == "394243.0" and utm.epsg == 25833
    assert not utm.warnings
    assert r.cross_check == "ok" and 0.01 < r.cross_check_m < 0.2   # ~7 cm
    assert len(r.ignored) >= 4                                        # title, heights, date


def test_misread_digit_is_flagged():
    fields = [dict(f) for f in ROSTOCK]
    fields[4]["value"] = "705.016,388 m"            # 61 -> 16
    r = parse_plate(fields, system="ETRS89")
    assert r.cross_check == "mismatch" and r.cross_check_m > 40


def test_band_mismatch_warning():
    pc = make_utm("32", "T", "705061.388", "5997896.517", "ETRS89", "x")
    assert pc.valid and any("band T" in w for w in pc.warnings)


def test_utm_incomplete():
    r = parse_plate([{"label": "Ostwert", "value": "705061.388"},
                     {"label": "Nordwert", "value": "5997896.517"}])
    assert not r.coordinates and any("zone missing" in w for w in r.warnings)


# ---------------------------------------------------------------------------
# Building blocks
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("text, min_value, expected", [
    ("705.061,388 m", 1000, "705061.388"),
    ("5.997.896,517 m", 1000, "5997896.517"),
    ("394243.0", 1000, "394243.0"),
    ("394243.0 m", 1000, "394243.0"),
    ("5669070.0", 1000, "5669070.0"),
    ("705.061", 1000, "705061"),           # dot as thousands separator in UTM context
    ("51.163280", None, "51.163280"),
    ("18,01434", None, "18.01434"),
    ("53,363 m", None, "53.363"),
    ("5,997,896.517", None, "5997896.517"),
    ("5 997 896,517", None, "5997896.517"),
])
def test_parse_number(text, min_value, expected):
    assert parse_number(text, min_value=min_value) == expected


@pytest.mark.parametrize("text", ["abc", "5.99.896,5", "", "1.2.3"])
def test_parse_number_rejects(text):
    with pytest.raises(ValueError):
        parse_number(text)


def _angles(text):
    return [(a.hemi, a.format, a.components()) for a in parse_angles(text)]


@pytest.mark.parametrize("text, expected", [
    # DMM, geocaching notation in all its variants
    ("N48 20.465 E011 14.176", [("N", "DMM", ["48", "20.465"]), ("E", "DMM", ["011", "14.176"])]),
    ("N 48° 20.465' E 011° 14.176'", [("N", "DMM", ["48", "20.465"]), ("E", "DMM", ["011", "14.176"])]),
    ("N48°20.465 E11°14.176", [("N", "DMM", ["48", "20.465"]), ("E", "DMM", ["11", "14.176"])]),
    ("N 48° 20,465′ O 11° 14,176′", [("N", "DMM", ["48", "20.465"]), ("E", "DMM", ["11", "14.176"])]),
    ("48°20,465' n. B.", [("N", "DMM", ["48", "20.465"])]),
    # DMS
    ("12°08'07,69422\"", [(None, "DMS", ["12", "08", "07.69422"])]),
    ("54°05′18,01434″ N", [("N", "DMS", ["54", "05", "18.01434"])]),
    ("N 54 05 18.01434", [("N", "DMS", ["54", "05", "18.01434"])]),
    ("12°08'07,69422'' ö. L.", [("E", "DMS", ["12", "08", "07.69422"])]),
    # DD
    ("51.163280° n. B.", [("N", "DD", ["51.163280"])]),
    ("13.487485° ö. L.", [("E", "DD", ["13.487485"])]),
    ("S 33.8568 W 151.2153", [("S", "DD", ["33.8568"]), ("W", "DD", ["151.2153"])]),
    ("54°05'18,01434\" (ETRS89)", [(None, "DMS", ["54", "05", "18.01434"])]),
])
def test_parse_angles(text, expected):
    assert _angles(text) == expected


@pytest.mark.parametrize("text, error", [
    ("N48 60.5 E011 14.176", ">= 60"),
    ("N 48.5° 20' E 11° 14'", "decimal part before"),
    ("N 95° 20.5' E 11° 14'", "> 90"),
])
def test_invalid_angles(text, error):
    pc = parse_text(text)
    assert len(pc) == 1 and not pc[0].valid
    assert any(error in e for e in pc[0].errors)


def test_dmm_signed_values():
    (pc,) = parse_text("Start bei S 33° 51.408' W 151° 12.918' ok")
    assert pc.valid and pc.format == "DMM"
    assert pc.lat == pytest.approx(-(33 + 51.408 / 60))
    assert pc.lon == pytest.approx(-(151 + 12.918 / 60))


def test_parse_text_log():
    text = ("19.05.2026 Bremen Bremerhaven\n"
            "08.06.2026 Bayern Bayreuth N 49° 56.962' E 011° 35.973'\n"
            "18.07.2026 Thüringen Weida N 50° 46.388' E 012° 03.449'\n"
            "Notiz: N48 20.465 E011 14.176")
    found = parse_text(text)
    assert [c.format for c in found] == ["DMM"] * 3
    assert all(c.valid and c.epsg == 4326 for c in found)
    assert found[0].lat == pytest.approx(49 + 56.962 / 60)
    assert found[0].lon == pytest.approx(11 + 35.973 / 60)
    assert found[2].source_text == "N48 20.465 E011 14.176"


def test_plate_with_dmm_and_hemisphere_labels():
    r = parse_plate([{"label": "N", "value": "48° 20.465'"}, {"label": "E", "value": "011° 14.176'"}])
    (c,) = r.coordinates
    assert c.format == "DMM" and c.valid
    assert c.lat == pytest.approx(48 + 20.465 / 60)


def test_single_letter_labels_for_utm():
    r = parse_plate([{"label": "Zone", "value": "32U"},
                     {"label": "E", "value": "705061.388"},
                     {"label": "N", "value": "5997896.517"}])
    (c,) = r.coordinates
    assert c.format == "UTM" and c.valid


@pytest.mark.parametrize("lat, band", [(54.09, "U"), (51.16, "U"), (47.5, "T"), (0.5, "N"), (-1, "M"),
                                       (83, "X")])
def test_latitude_band(lat, band):
    assert latitude_band(lat) == band


def test_cross_check_tolerance_follows_printed_precision():
    # DMM with 3 decimals (~1.9 m resolution) vs. UTM in whole metres: the true UTM
    # position (rounded to the metre) is ok; 45 m off in easting is a mismatch.
    from pyproj import Transformer

    from gps_plate_reader.parse_coords import resolution_m
    lat, lon = 54 + 5.300 / 60, 12 + 8.128 / 60
    e, n = Transformer.from_crs(4258, 25832, always_xy=True).transform(lon, lat)

    def plate(easting):
        return [{"label": None, "value": "N 54° 05.300' E 012° 08.128'"},
                {"label": None, "value": f"UTM Zone 32U E {easting:.0f} N {n:.0f}"}]

    r = parse_plate(plate(e))
    assert resolution_m(_by_format(r)["DMM"]) == pytest.approx(1.855, abs=0.01)
    assert r.cross_check == "ok"
    assert parse_plate(plate(e + 45)).cross_check == "mismatch"


def test_parse_text_stays_on_one_line():
    (pc,) = parse_text("N 54 5.312 E 12 7.743\n28.07 Rostock")
    assert pc.source_text == "N 54 5.312 E 12 7.743"


# ---------------------------------------------------------------------------
# Scan mode: free plate text in any grouping (answers of qwen3-vl:8b-instruct, p2)
# ---------------------------------------------------------------------------

ROSTOCK_GROUPED = """Geografische Koordinaten: Länge: 12°08'07,69422" Breite: 54°05'18,01434"
UTM-Koordinaten: Ostwert: Zone 32U 705.061,388 m Nordwert: 5.997.896,517 m
Höhe: Ellipsoidisch: 53,363 m Normalhöhe: 14,984 m ü. NHN
Bezugssystem: ETRS89 / WGS84
Kontrollpunkt für mobile Navigation"""

MEISSEN_GROUPED = """ETRS89:
UTM: Zone 33N E 394243.0 m
N: 5669070.0 m
ellipsoidisch: 51.163280° n. B. 13.487485° ö. L.
ellips. Höhe: 150.3 m
DHHN92:
Normalhöhe über NHH: 107.1 m"""


def _assert_both(r, lat, lon, max_m):
    assert [c.valid for c in r.coordinates] == [True, True] and r.coordinates[1].format == "UTM"
    assert r.cross_check == "ok" and r.cross_check_m < max_m
    best = r.best
    assert best.lat == pytest.approx(lat, abs=1e-6) and best.lon == pytest.approx(lon, abs=1e-6)


def test_scan_rostock_grouped():
    r = parse_plate_text(ROSTOCK_GROUPED)
    _assert_both(r, 54.0883373, 12.1354706, 0.01)
    assert r.coordinates[0].coord_system == "ETRS89 / WGS84"
    assert any("53,363" in t for t in r.ignored)


def test_scan_meissen_grouped():
    r = parse_plate_text(MEISSEN_GROUPED)
    _assert_both(r, 51.163280, 13.487485, 0.2)
    assert r.coordinates[0].epsg == 4258          # ETRS89 found without a system label


def test_scan_label_on_its_own_line():
    text = "Breite\n54°05'18,01434\"\nLänge\n12°08'07,69422\"\nZone 32U\nOstwert\n705.061,388 m\nNordwert\n5.997.896,517 m"
    r = parse_plate_text(text, "ETRS89")
    assert r.cross_check == "ok"


def test_scan_comma_after_label():
    # Frankfurt (Oder) plate, image 380: comma between label and zone
    r = parse_plate_text("Ostwert, Zone 33U: 468540,17 m\nNordwert: 5799525,48 m",
                         "ETRS89 / WGS84")
    (c,) = r.coordinates
    assert c.format == "UTM" and c.valid, c.errors
    assert c.parsed["zone"] == 33
    assert c.lat == pytest.approx(52.33, abs=0.1) and c.lon == pytest.approx(14.53, abs=0.1)


def test_bare_zone_before_the_easting_without_utm_label():
    # Bayreuth plate, image 107: '32U 686487,0 E' with no 'UTM', 'Ost' or 'Nord' in the text
    r = parse_plate_text("49° 56,9641' nördl. Breite\n11° 35,9733' östl. Länge\n32U 6[8?]6487,0 E\n5536244,4 N")
    utm = next(c for c in r.coordinates if c.format == "UTM")
    assert utm.valid and utm.parsed["zone"] == 32
    assert r.cross_check == "ok"


def test_grouped_utm_value_with_axis_letter_is_no_angle():
    # Hessen plate, image 20: '5 671 389,41 m N (North)' was also read as 5° 671' 389,41" N
    r = parse_plate_text("51° 11,3490' N (nördl. Breite)\n10° 03,3601' E (östl. Länge)\n"
                         "32 573 796,61 m E (East)\n5 671 389,41 m N (North)")
    assert sorted(c.format for c in r.coordinates) == ["DMM", "UTM"]
    assert all(c.valid for c in r.coordinates) and r.cross_check == "ok"


@pytest.mark.parametrize("text", [
    "UTM-Koordinaten\n32 573 771,47 East\n6020 051,28 North",       # Kiel, image 80
    "32U 573 771,47 m E (East)\n6020 051,28 m N (North)",
    "UTM Zone 32U\nE: 573771,47\nN: 6020 051,28",
])
def test_northing_with_millions_not_split_off(text):
    r = parse_plate_text(text)
    (c,) = [c for c in r.coordinates if c.format == "UTM"]
    assert c.valid and c.parsed["northing"] == "6020051.28"
    assert c.lat == pytest.approx(54.322985, abs=1e-6) and c.lon == pytest.approx(10.134252, abs=1e-6)


def test_scan_dmm_one_line():
    r = parse_plate_text("GPS-Referenzpunkt N48 20.465 E011 14.176")
    (c,) = r.coordinates
    assert c.format == "DMM" and c.valid
    assert c.lat == pytest.approx(48 + 20.465 / 60) and c.lon == pytest.approx(11 + 14.176 / 60)


def test_scan_uncertainty_marks():
    r = parse_plate_text(ROSTOCK_GROUPED.replace("5.997.896,517", "5.997.8[9?]6,517"))
    assert r.cross_check == "ok"
    assert any("uncertain" in w and "9" in w for w in r.warnings)


def test_scan_heights_and_dates_are_not_coordinates():
    fields, _ = scan_fields("ellips. Höhe 150.3 m\nNormalhöhe 107.1 m\n28. Juni 2026")
    r = parse_plate(fields)
    assert r.coordinates == [] and len(r.ignored) == 3


# ---------------------------------------------------------------------------
# Layouts from the first 25-image run (qwen3.5:35b-a3b, prompt p4), as transcribed
# ---------------------------------------------------------------------------

def _formats(r):
    return {c.format: c for c in r.coordinates if c.valid}


def test_zone_prefixed_easting_exposes_misread_degree():
    # image 61: '43°' misread (plate: 49°); easting with the zone in front, no zone line
    r = parse_plate_text("Geographisch\nBreite 43° 8,6326'\nLänge 9° 12,9411'\nUTM\n"
                         "East 32515730,2 m\nNorth 5443472,4 m\nEllipsoidische Höhe 204,9 m")
    utm = _formats(r)["UTM"]
    assert utm.parsed["zone"] == 32 and utm.parsed["easting"] == "515730.2"
    assert r.cross_check == "mismatch"


def test_zone_prefixed_easting_in_digit_groups():
    # image 292
    r = parse_plate_text("Geographische Koordinaten\nLänge: 11° 33' 11,180\"\nBreite: 52° 7' 24,503\"\n"
                         "UTM Koordinaten\nOstwert: E 32 674 775,3 m\nNordwert: N 5 777 845,9 m\n"
                         "Höhe\nNormalhöhe: 72,1 m ü. NHN\nBezugssystem ETRS89/WGS84")
    assert set(_formats(r)) == {"DMS", "UTM"} and r.cross_check == "ok"


def test_zone_in_the_middle_of_the_line():
    # images 131/392 (Bremen)
    r = parse_plate_text("Geographisch N (nördl. Breite) 53° 04,4945'\nE (östl. Länge) 008° 48,2237'\n"
                         "UTM E (East) 32U 486851,0m\nN (North) 5880621,5m\nHöhe: 5,3 m über NN")
    assert set(_formats(r)) == {"DMM", "UTM"} and r.cross_check == "ok"


def test_labels_after_values():
    # image 391 (Limburg)
    r = parse_plate_text("Geographisch 50° 22' 55,2152\" N (nördl. Breite)\n8° 5' 43,2284\" E (östl. Länge)\n"
                         "UTM 32U 435681,42 m E (East)\n5581496,24 m N (North)\nHöhe: 180,8 m ü. NHN")
    assert set(_formats(r)) == {"DMS", "UTM"} and r.cross_check == "ok"


def test_two_columns_geographic_and_utm():
    # image 411 (Gelnhausen): geographic and UTM values interleaved line by line
    r = parse_plate_text("Geographische Koordinaten / UTM - Koordinaten\n"
                         "50° 12' 10\" nördl. Breite 32 513 582,51 East\n"
                         "09° 11' 25\" östl. Länge 5 561 203,56 North\nHöhe: 157,3 m über NN")
    geo = _formats(r)["DMS"]
    assert geo.lat == pytest.approx(50.20278, abs=1e-5) and geo.lon == pytest.approx(9.19028, abs=1e-5)
    assert r.cross_check == "ok"


def test_misread_utm_values_do_not_become_angles():
    # image 69: easting misread as '32E54800,19', northing with the hemisphere letter after it
    r = parse_plate_text("UTM-Koordinaten:\n32E54800,19 E (East)\n5991852,14 N (North)\n"
                         "Geografisch:\n54° 04,2516' N (nördl. Breite)\n9° 58,9575' E (östl. Länge)")
    geo = _formats(r)["DMM"]
    assert geo.lat == pytest.approx(54.07086, abs=1e-5) and geo.lon == pytest.approx(9.98263, abs=1e-5)
    assert "UTM" not in _formats(r)


def test_number_scan_refuses_ambiguous_values():
    # image 334: several easting-sized values (geocentric x/y next to UTM) -> no guess
    r = parse_plate_text("trisch x = 3744492,82 m Y = 660412\nfisch lat = 53° 29' 53.333695\" N\n"
                         "hst = 32566488,91 m")
    assert "UTM" not in _formats(r)


def test_zone_without_band_in_brackets_labels_after_the_values():
    # image 84 (Köln)
    r = parse_plate_text("GPS-Referenzpunkt\n2018\nUTM\n(32) 577 291 (Ost)\n5665241(Nord)\nStadt Köln")
    utm = _formats(r)["UTM"]
    assert (utm.parsed["zone"], utm.parsed["easting"], utm.parsed["northing"]) == (32, "577291", "5665241")


def test_short_labels_zone_in_brackets_irregular_groups():
    # image 250 (Hannover), read by qwen3.8:27b
    r = parse_plate_text("Geografische Koordinaten (WGS84):\nLänge: 09° 44.28193'\nBreite: 52° 21.98643'\n"
                         "UTM-Koordinaten (ETRS89):\nOst: (32U) 550 251.23 m\nNord: 58 02 052.35 m\n"
                         "Höhe über NN (DHHN92): 53.64 m")
    utm = _formats(r)["UTM"]
    assert (utm.parsed["zone"], utm.parsed["easting"], utm.parsed["northing"]) == (32, "550251.23", "5802052.35")
    assert r.cross_check is not None


def test_hemisphere_words_in_brackets_are_not_values():
    # image 69 (qwen3.8): '(Ost)' / '(Nord)' after the values must not swallow anything
    r = parse_plate_text("UTM-Koordinaten:\n3253400,19 E (Ost)\n5591852,14 N (Nord)\n"
                         "Geografisch:\n54° 04,2516' N (nördl. Breite)\n9° 58,9575' E (östl. Länge)")
    assert _formats(r)["DMM"].lat == pytest.approx(54.07086, abs=1e-5)


def test_label_alone_in_brackets_value_on_next_line():
    # image 9 (Nürnberg): 'N (nördl. Breite)' / 'E (East)' stand alone, the value follows
    r = parse_plate_text("Geografisch\nN (nördl. Breite)\n49° 27,259'\nL (östl. Länge)\n11° 04,616'\n"
                         "UTM\nE (East)\n32U 650520\nN (North)\n5480035\nWGS84")
    assert _formats(r)["DMM"].lat == pytest.approx(49.454317, abs=1e-6)
    assert _formats(r)["UTM"].parsed["easting"] == "650520"
    assert r.cross_check == "ok"


def test_label_after_value_takes_no_value():
    # Eschwege layout: '... m E (East)' after the value must not take the next line
    r = parse_plate_text("Geografisch 51° 11,3490' N (nördl. Breite)\n10° 03,3601' E (östl. Länge)\n"
                         "UTM 32 573 796,61 m E (East)\n5 671 389,41 m N (North)")
    utm = _formats(r)["UTM"]
    assert (utm.parsed["easting"], utm.parsed["northing"]) == ("573796.61", "5671389.41")


def test_b_and_l_after_angles():
    # image 13 (Berlin): 'B' / 'L' after the value mark latitude / longitude
    r = parse_plate_text("Höhe:\nGeographisch: 13°22,3013' L Ellipsoidisch: 79,3 m\n52°31,3561' B\n"
                         "UTM: 33U 389628,6 E Normalhöhe: 40,5 m.ü. NHN\n5820410,0 N")
    dmm = _formats(r)["DMM"]
    assert (dmm.lat, dmm.lon) == (pytest.approx(52.522602, abs=1e-6), pytest.approx(13.371688, abs=1e-6))


def test_east_north_with_equals_next_to_geocentric_xyz():
    # image 23 (Hamburg): 'East = 32566488.91 m North = ...', geocentric X/Y/Z ignored
    r = parse_plate_text("– geozentrisch: X = 3744493.82 m Y = 660412.24 m Z = 5103750.75 m\n"
                         "– geografisch: Lat = 53° 29' 53.333695\" N Lon = 10° 0' 8.384803\" E\n"
                         "– UTM-Abb.: East = 32566488.91 m North = 5928155.26 m")
    assert _formats(r)["UTM"].parsed["easting"] == "566488.91"
    assert r.cross_check == "ok"


def test_japanese_hemisphere_words():
    # image 245: Japanese geodetic origin, Tokyo
    r = parse_plate_text("原点数値\n経度 東経139°44'28.8869\"\n緯度 北緯35°39'29.1572\"")
    geo = _formats(r)["DMS"]
    assert geo.lat == pytest.approx(35.65810, abs=1e-5) and geo.lon == pytest.approx(139.74136, abs=1e-5)


def test_cut_off_labels():
    # image 157: 'Läng:' / 'Breit:' at the crop edge
    geo = _formats(parse_plate_text("Läng: 09°45,6300'\nBreit: 52°21,7063'"))["DMM"]
    assert geo.lat == pytest.approx(52.36177, abs=1e-5) and geo.lon == pytest.approx(9.7605, abs=1e-5)


def test_cut_off_value_is_too_coarse_for_a_plate():
    # image 352: '11°0' / '51°0' cut off at the crop edge would read as exactly 51°00' / 11°00'
    r = parse_plate_text("Geografisch östliche Länge 11°0\nnördliche Breite 51°0")
    assert r.best is None and "too coarse" in r.coordinates[0].errors[0]
    assert parse_plate_text("N=49° 51' 15\" E=8° 24' 15\"").best is not None   # whole seconds: ok


@pytest.mark.parametrize("mark", ["′", "’", "´"])
def test_typographic_minute_mark_before_hemisphere_words(mark):
    # Bavarian plate (own photo IMG_0402): the prime ′ before 'nördl. Breite' hid the
    # hemisphere, 'Breite' became a label and the geographic value was lost
    r = parse_plate_text(f"Lage:\nGeographisch\n48° 46,6352{mark} nördl. Breite\n11° 23,5294{mark} östl. Länge\n"
                         "UTM\n32U 675740,7 E\n5405454,8 N\nHöhe:\n376,8 m ü. NHN\n"
                         "Koordinaten im Bezugssystem ETRS89/WGS84")
    geo = next(c for c in r.coordinates if c.format == "DMM")
    assert geo.valid and geo.lat == pytest.approx(48.777253, abs=1e-6) and geo.lon == pytest.approx(11.392157, abs=1e-6)
    assert r.cross_check == "ok"


@pytest.mark.parametrize("sep", ["(E)", " (E)"])
def test_axis_word_in_brackets_after_the_label(sep):
    # Mainz plates (own photos): 'Ostwert(E): Zone 32U 448080,38 m' took '(E): ...' as the value
    north = sep.replace("E", "N")
    r = parse_plate_text(f"Länge: 08° 16' 31,918\"\nBreite: 50° 00' 01,989\"\nUTM Koordinaten\n"
                         f"Ostwert{sep}: Zone 32U 448080,38 m\nNordwert{north}: 5538943,58 m\n"
                         "Bezugssystem ETRS89 / WGS 84")
    utm = next(c for c in r.coordinates if c.format == "UTM")
    assert utm.valid and utm.parsed["easting"] == "448080.38" and utm.parsed["northing"] == "5538943.58"
    assert r.cross_check == "ok"
