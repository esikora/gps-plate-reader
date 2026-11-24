from pathlib import Path

import pytest

from gps_plate_reader.db import connect
from gps_plate_reader.gpx_import import parse_gpx, split_station_comment, store

GPX = """<?xml version="1.0" encoding="utf-8"?>
<gpx xmlns="http://www.topografix.com/GPX/1/0" version="1.0" creator="GSAK">
 <wpt lat="53.07" lon="8.80">
  <time>2026-02-03T08:00:00Z</time>
  <name>GCTEST1</name>
  <url>http://coord.info/GCTEST1</url>
  <type>Geocache|Virtual Cache</type>
  <gsak:wptExtension xmlns:gsak="http://www.gsak.net/xmlv1/6">
   <gsak:CacheImages>
    <gsak:CacheImage>
     <gsak:iname></gsak:iname><gsak:idescription></gsak:idescription>
     <gsak:iguid>00000000-0000-4000-8000-000000000001</gsak:iguid>
     <gsak:iimage>https://img.geocaching.com/00000000-0000-4000-8000-000000000001.jpg</gsak:iimage>
    </gsak:CacheImage>
   </gsak:CacheImages>
   <gsak:LogImages>
    <gsak:LogImage>
     <gsak:ilogid>111</gsak:ilogid>
     <gsak:iname>Rostock I am 01.01.26</gsak:iname><gsak:idescription></gsak:idescription>
     <gsak:iguid>00000000-0000-4000-8000-000000000002</gsak:iguid>
     <gsak:iimage>https://img.geocaching.com/00000000-0000-4000-8000-000000000003.jpg</gsak:iimage>
    </gsak:LogImage>
    <gsak:LogImage>
     <gsak:ilogid>999</gsak:ilogid>
     <gsak:iname></gsak:iname><gsak:idescription></gsak:idescription>
     <gsak:iguid>00000000-0000-0000-0000-000000000000</gsak:iguid>
     <gsak:iimage>https://img.geocaching.com/orphan.jpg</gsak:iimage>
    </gsak:LogImage>
   </gsak:LogImages>
  </gsak:wptExtension>
  <groundspeak:cache xmlns:groundspeak="http://www.groundspeak.com/cache/1/0/1" id="1">
   <groundspeak:name>Test cache</groundspeak:name>
   <groundspeak:owner id="5">Owner</groundspeak:owner>
   <groundspeak:type>Virtual Cache</groundspeak:type>
   <groundspeak:long_description html="True">&lt;img src="https://s3.amazonaws.com/gs-geo-images/00000000-0000-4000-8000-000000000001_l.jpg" /&gt;
&lt;img height="300" src="https://example.org/extra.png" /&gt;</groundspeak:long_description>
   <groundspeak:logs>
    <groundspeak:log id="111">
     <groundspeak:date>2026-10-28T12:00:00Z</groundspeak:date>
     <groundspeak:type>Found it</groundspeak:type>
     <groundspeak:finder id="42">finder_1</groundspeak:finder>
     <groundspeak:text encoded="False">Rostock I und II besucht</groundspeak:text>
    </groundspeak:log>
   </groundspeak:logs>
  </groundspeak:cache>
 </wpt>
 <wpt lat="54.08855" lon="12.12905">
  <name>01TEST1</name>
  <cmt>Mecklenburg-Vorpommern Rostock</cmt>
  <desc>Virtuelle Station</desc>
  <type>Waypoint|Virtual Stage</type>
  <gsak:wptExtension xmlns:gsak="http://www.gsak.net/xmlv1/6">
   <gsak:Parent>GCTEST1</gsak:Parent>
  </gsak:wptExtension>
 </wpt>
</gpx>
"""


@pytest.fixture
def gpx_file(tmp_path: Path) -> Path:
    p = tmp_path / "test.gpx"
    p.write_text(GPX, encoding="utf-8")
    return p


def test_parse(gpx_file):
    data = parse_gpx(gpx_file)
    assert data.cache.gc_code == "GCTEST1"
    assert data.cache.owner == "Owner"
    assert [(l.log_id, l.author, l.author_id) for l in data.logs] == [(111, "finder_1", 42)]
    urls = [i.url for i in data.images]
    # S3 thumbnail in the HTML duplicates the cache image (same guid) -> skipped
    assert not any("s3.amazonaws.com" in u for u in urls)
    assert "https://example.org/extra.png" in urls
    log_img = next(i for i in data.images if i.log_id == 111)
    assert log_img.name == "Rostock I am 01.01.26"
    assert log_img.file_name == "00000000-0000-4000-8000-000000000003.jpg"
    assert [w.code for w in data.waypoints] == ["01TEST1"]


def test_store_is_idempotent_and_keeps_processing_state(gpx_file):
    conn = connect(":memory:")
    data = parse_gpx(gpx_file)
    stats = store(conn, data)
    assert stats == {"logs": 1, "images_listing": 2, "images_log": 1,
                     "images_orphaned": 1, "waypoints": 1}

    conn.execute("UPDATE image SET downloaded = 1, contains_plate = 1")
    store(conn, data)
    rows = conn.execute("SELECT source, log_id, downloaded, contains_plate FROM image").fetchall()
    assert len(rows) == 3
    assert all(r["downloaded"] == 1 and r["contains_plate"] == 1 for r in rows)
    assert {(r["source"], r["log_id"]) for r in rows} == {("listing", None), ("log", 111)}

    ref = conn.execute(
        "SELECT r.name, r.city, r.state FROM waypoint w JOIN reference_point r USING (reference_point_id)"
    ).fetchone()
    assert tuple(ref) == ("Rostock", "Rostock", "Mecklenburg-Vorpommern")


@pytest.mark.parametrize("comment, expected", [
    ("Mecklenburg-Vorpommern Rostock", ("Rostock", "Rostock", "Mecklenburg-Vorpommern", None)),
    ("Sachsen-Anhalt Magdeburg", ("Magdeburg", "Magdeburg", "Sachsen-Anhalt", None)),
    ("Brandenburg Frankfurt (Oder)", ("Frankfurt (Oder)", "Frankfurt (Oder)", "Brandenburg", None)),
    ("Bremen", ("Bremen", "Bremen", "Bremen", None)),
    ("Berlin-Marzahn-Hellersdorf", ("Berlin-Marzahn-Hellersdorf", "Berlin", "Berlin", None)),
    ("Baden-Württemberg Mannheim, Paradeplatz",
     ("Mannheim, Paradeplatz", "Mannheim", "Baden-Württemberg", None)),
    ("Hessen Gelnhausen (mit Schreibfehler „UMT“ statt richtig „UTM“)",
     ("Gelnhausen", "Gelnhausen", "Hessen", "mit Schreibfehler „UMT“ statt richtig „UTM“")),
    ("Mecklenburg-Vorpommern Rostock (Ehemaliger-Kontrollpunkt)",
     ("Rostock (Ehemaliger-Kontrollpunkt)", "Rostock", "Mecklenburg-Vorpommern", None)),
])
def test_split_station_comment(comment, expected):
    assert split_station_comment(comment) == expected
