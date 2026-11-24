"""Import a GSAK GPX export (listing, logs, images, child waypoints) into SQLite.

Usage:  uv run import-gpx data/GCBJ5Y4_GSAK_Export_all_Logs.gpx [--db data/plates.sqlite]

Re-running is safe: source data is upserted, processing state (download / extraction
columns) is never touched.
"""

from __future__ import annotations

import argparse
import re
import sqlite3
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlparse

from .db import DEFAULT_DB, connect
from .images import full_size_url

NS = {
    "gpx": "http://www.topografix.com/GPX/1/0",
    "gs": "http://www.groundspeak.com/cache/1/0/1",
    "gsak": "http://www.gsak.net/xmlv1/6",
}

UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
IMG_SRC_RE = re.compile(r"<img\b[^>]*?\bsrc\s*=\s*[\"']([^\"']+)[\"']", re.I)

GERMAN_STATES = [  # longest first so "Sachsen-Anhalt" wins over "Sachsen"
    "Mecklenburg-Vorpommern", "Nordrhein-Westfalen", "Baden-Württemberg", "Schleswig-Holstein",
    "Rheinland-Pfalz", "Sachsen-Anhalt", "Niedersachsen", "Brandenburg", "Thüringen",
    "Saarland", "Sachsen", "Hamburg", "Bremen", "Hessen", "Bayern", "Berlin",
]
# Parentheticals that belong to the official city name.
CITY_NAME_SUFFIXES = ("(Oder)", "(Saale)", "(Elster)")


# ---------------------------------------------------------------------------
# Parsed records
# ---------------------------------------------------------------------------

@dataclass
class Cache:
    gc_code: str
    name: str
    owner: str | None
    cache_type: str | None
    lat: float | None
    lon: float | None
    placed_at: str | None
    url: str | None
    short_description: str | None
    long_description: str | None


@dataclass
class Log:
    log_id: int
    log_date: str | None
    log_type: str | None
    author: str
    author_id: int | None
    text: str | None


@dataclass
class Image:
    url: str
    log_id: int | None          # None = listing image
    guid: str | None
    name: str | None
    description: str | None

    @property
    def source(self) -> str:
        return "listing" if self.log_id is None else "log"

    @property
    def file_name(self) -> str:
        return Path(urlparse(self.url).path).name


@dataclass
class Waypoint:
    code: str
    lat: float | None
    lon: float | None
    comment: str | None
    description: str | None
    waypoint_type: str | None


@dataclass
class GpxData:
    cache: Cache
    logs: list[Log] = field(default_factory=list)
    images: list[Image] = field(default_factory=list)
    waypoints: list[Waypoint] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------

def _text(el: ET.Element | None, path: str) -> str | None:
    if el is None:
        return None
    found = el.find(path, NS)
    if found is None or found.text is None:
        return None
    value = found.text.strip()
    return value or None


def _float(value: str | None) -> float | None:
    return float(value) if value not in (None, "") else None


def _int(value: str | None) -> int | None:
    return int(value) if value not in (None, "") else None


def _image(el: ET.Element, log_id: int | None) -> Image | None:
    url = _text(el, "gsak:iimage")
    if not url:
        return None
    return Image(
        url=full_size_url(url),
        log_id=log_id,
        guid=_text(el, "gsak:iguid"),
        name=_text(el, "gsak:iname"),
        description=_text(el, "gsak:idescription"),
    )


def parse_gpx(path: str | Path) -> GpxData:
    root = ET.parse(path).getroot()
    wpts = root.findall("gpx:wpt", NS)
    main = next((w for w in wpts if w.find("gs:cache", NS) is not None), None)
    if main is None:
        raise ValueError(f"{path}: no geocache waypoint (<groundspeak:cache>) found")

    gc = main.find("gs:cache", NS)
    gc_code = _text(main, "gpx:name")
    cache = Cache(
        gc_code=gc_code,
        name=_text(gc, "gs:name") or gc_code,
        owner=_text(gc, "gs:owner") or _text(gc, "gs:placed_by"),
        cache_type=_text(gc, "gs:type"),
        lat=_float(main.get("lat")),
        lon=_float(main.get("lon")),
        placed_at=_text(main, "gpx:time"),
        url=_text(main, "gpx:url"),
        short_description=_text(gc, "gs:short_description"),
        long_description=_text(gc, "gs:long_description"),
    )
    data = GpxData(cache=cache)

    for log_el in gc.findall("gs:logs/gs:log", NS):
        finder = log_el.find("gs:finder", NS)
        data.logs.append(Log(
            log_id=int(log_el.get("id")),
            log_date=_text(log_el, "gs:date"),
            log_type=_text(log_el, "gs:type"),
            author=(finder.text or "").strip() if finder is not None else "",
            author_id=_int(finder.get("id")) if finder is not None else None,
            text=_text(log_el, "gs:text"),
        ))

    ext = main.find("gsak:wptExtension", NS)
    if ext is not None:
        for el in ext.findall("gsak:CacheImages/gsak:CacheImage", NS):
            if img := _image(el, None):
                data.images.append(img)
        for el in ext.findall("gsak:LogImages/gsak:LogImage", NS):
            if img := _image(el, _int(_text(el, "gsak:ilogid"))):
                data.images.append(img)

    # Images embedded in the listing HTML that GSAK did not list as cache images
    # (the HTML usually references the same image via an S3 '_l' thumbnail URL).
    known_guids = {i.guid.lower() for i in data.images if i.guid}
    known_urls = {i.url for i in data.images}
    for src in IMG_SRC_RE.findall(cache.long_description or ""):
        src = full_size_url(src)
        m = UUID_RE.search(src)
        guid = m.group(0).lower() if m else None
        if src in known_urls or (guid and guid in known_guids):
            continue
        data.images.append(Image(url=src, log_id=None, guid=guid, name=None, description=None))
        known_urls.add(src)
        if guid:
            known_guids.add(guid)

    for w in wpts:
        if w is main or _text(w, "gsak:wptExtension/gsak:Parent") != gc_code:
            continue
        data.waypoints.append(Waypoint(
            code=_text(w, "gpx:name"),
            lat=_float(w.get("lat")),
            lon=_float(w.get("lon")),
            comment=_text(w, "gpx:cmt"),
            description=_text(w, "gpx:desc"),
            waypoint_type=_text(w, "gpx:type"),
        ))
    return data


def split_station_comment(comment: str) -> tuple[str, str | None, str | None, str | None]:
    """Split a waypoint comment like 'Sachsen Freiberg' into (name, city, state, notes).

    A multi-word parenthetical is treated as a note ('(mit Schreibfehler ...)'); one-word
    ones are part of the name ('Frankfurt (Oder)', 'Rostock (Ehemaliger-Kontrollpunkt)').
    """
    comment = comment.strip()
    notes = None
    m = re.search(r"\s*\(([^()]*\s[^()]*)\)\s*$", comment)
    if m:
        notes = m.group(1).strip()
        comment = comment[: m.start()].strip()

    state = next((s for s in GERMAN_STATES if comment == s or comment.startswith(s + " ")
                  or comment.startswith(s + "-")), None)
    rest = comment[len(state):].strip() if state else comment
    if not state or rest.startswith("-"):     # e.g. 'Berlin-Marzahn-Hellersdorf'
        name, city = comment, state or comment
    elif rest:
        name = rest
        city = rest.split(",")[0].strip()
        if not city.endswith(CITY_NAME_SUFFIXES):   # '(Ehemaliger-Kontrollpunkt)' is a qualifier
            city = re.sub(r"\s*\([^()]*\)$", "", city).strip()
    else:                                     # city state: 'Bremen', 'Hamburg'
        name = city = state
    return name, city, state, notes


# ---------------------------------------------------------------------------
# Storing
# ---------------------------------------------------------------------------

def store(conn: sqlite3.Connection, data: GpxData, source_file: str | None = None) -> dict[str, int]:
    now = datetime.now(UTC).isoformat(timespec="seconds")
    c = data.cache
    with conn:
        conn.execute(
            """INSERT INTO cache (gc_code, name, owner, cache_type, lat, lon, placed_at, url,
                                  short_description, long_description, source_file, imported_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(gc_code) DO UPDATE SET
                 name=excluded.name, owner=excluded.owner, cache_type=excluded.cache_type,
                 lat=excluded.lat, lon=excluded.lon, placed_at=excluded.placed_at, url=excluded.url,
                 short_description=excluded.short_description,
                 long_description=excluded.long_description,
                 source_file=excluded.source_file, imported_at=excluded.imported_at""",
            (c.gc_code, c.name, c.owner, c.cache_type, c.lat, c.lon, c.placed_at, c.url,
             c.short_description, c.long_description, source_file, now),
        )

        conn.executemany(
            """INSERT INTO log_entry (log_id, cache_code, log_date, log_type, author, author_id, text)
               VALUES (?,?,?,?,?,?,?)
               ON CONFLICT(log_id) DO UPDATE SET
                 log_date=excluded.log_date, log_type=excluded.log_type, author=excluded.author,
                 author_id=excluded.author_id, text=excluded.text""",
            [(l.log_id, c.gc_code, l.log_date, l.log_type, l.author, l.author_id, l.text)
             for l in data.logs],
        )

        # Images whose log is not in the export would violate the FK -> treat as orphans.
        log_ids = {l.log_id for l in data.logs}
        images = [i for i in data.images if i.log_id is None or i.log_id in log_ids]
        orphans = len(data.images) - len(images)
        conn.executemany(
            """INSERT INTO image (guid, cache_code, log_id, source, name, description, url, file_name)
               VALUES (?,?,?,?,?,?,?,?)
               ON CONFLICT(url) DO UPDATE SET
                 guid=excluded.guid, log_id=excluded.log_id, source=excluded.source,
                 name=excluded.name, description=excluded.description""",
            [(i.guid, c.gc_code, i.log_id, i.source, i.name, i.description, i.url, i.file_name)
             for i in images],
        )

        for w in data.waypoints:
            ref_id = None
            if w.comment:
                name, city, state, notes = split_station_comment(w.comment)
                conn.execute(
                    """INSERT INTO reference_point (name, city, state, notes) VALUES (?,?,?,?)
                       ON CONFLICT(name) DO NOTHING""",
                    (name, city, state, notes),
                )
                ref_id = conn.execute(
                    "SELECT reference_point_id FROM reference_point WHERE name = ?", (name,)
                ).fetchone()[0]
            conn.execute(
                """INSERT INTO waypoint (code, cache_code, lat, lon, comment, description,
                                         waypoint_type, reference_point_id)
                   VALUES (?,?,?,?,?,?,?,?)
                   ON CONFLICT(code) DO UPDATE SET
                     lat=excluded.lat, lon=excluded.lon, comment=excluded.comment,
                     description=excluded.description, waypoint_type=excluded.waypoint_type,
                     reference_point_id=COALESCE(waypoint.reference_point_id,
                                                 excluded.reference_point_id)""",
                (w.code, c.gc_code, w.lat, w.lon, w.comment, w.description, w.waypoint_type, ref_id),
            )

    return {
        "logs": len(data.logs),
        "images_listing": sum(1 for i in images if i.log_id is None),
        "images_log": sum(1 for i in images if i.log_id is not None),
        "images_orphaned": orphans,
        "waypoints": len(data.waypoints),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("gpx", type=Path, help="GSAK GPX export file")
    ap.add_argument("--db", type=Path, default=DEFAULT_DB, help=f"SQLite file (default {DEFAULT_DB})")
    args = ap.parse_args(argv)

    data = parse_gpx(args.gpx)
    conn = connect(args.db)
    try:
        stats = store(conn, data, source_file=args.gpx.name)
    finally:
        conn.close()
    print(f"{data.cache.gc_code} '{data.cache.name}' -> {args.db}")
    for key, value in stats.items():
        print(f"  {key:16} {value}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
