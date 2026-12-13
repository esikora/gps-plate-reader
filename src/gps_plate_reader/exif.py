"""Photo positions: the GPS position a phone stores in a photo (EXIF).

A phone position is off by metres to tens of metres, the plate prints its own to the
centimetre: the photo position is never a candidate for a plate's estimate. It is a check:
a reading close to where the photo was taken is plausible, one far away is suspect, and a
photo without a readable coordinate can be linked to the plate near it (sightings.py).
It also shows how far the phone was off at each plate (review page).

Stored as a coordinate row with origin 'exif' for the image (no plate, no reference point);
`parsed` holds accuracy, altitude and the time taken. The downloaded geocaching photos carry
none (the platform strips positions); own photos (import-photos) usually do.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict, dataclass
from pathlib import Path

from PIL import Image

from .vlm import load_image  # noqa: F401  (registers the HEIC opener for Image.open)

GPS_IFD, EXIF_IFD = 0x8825, 0x8769
LAT_REF, LAT, LON_REF, LON, ALT_REF, ALT, H_ERROR = 1, 2, 3, 4, 5, 6, 31
TAKEN, TAKEN_OFFSET = 36867, 36881


@dataclass
class PhotoPosition:
    lat: float
    lon: float
    accuracy_m: float | None = None      # horizontal positioning error the phone reported
    altitude_m: float | None = None
    taken_at: str | None = None          # local time as the camera wrote it, ISO 8601

    def text(self) -> str:
        acc = f" ±{self.accuracy_m:.0f} m" if self.accuracy_m is not None else ""
        return f"EXIF GPS {self.lat:.6f}, {self.lon:.6f}{acc}"


def _degrees(dms) -> float:
    d, m, s = (float(x) for x in dms)
    return d + m / 60 + s / 3600


def _ref(v) -> str:
    return (v.decode("ascii", "ignore") if isinstance(v, bytes) else str(v or "")).strip().upper()


def read_position(path: str | Path) -> PhotoPosition | None:
    """The GPS position stored in the photo, or None (none stored, empty block, unreadable)."""
    try:
        with Image.open(path) as im:
            exif = im.getexif()
            gps, info = exif.get_ifd(GPS_IFD), exif.get_ifd(EXIF_IFD)
    except (OSError, ValueError):
        return None
    try:
        lat, lon = _degrees(gps[LAT]), _degrees(gps[LON])
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        return None
    lat = -lat if _ref(gps.get(LAT_REF)) == "S" else lat
    lon = -lon if _ref(gps.get(LON_REF)) == "W" else lon
    if not (-90 <= lat <= 90 and -180 <= lon <= 180) or (lat == 0 and lon == 0):
        return None
    pos = PhotoPosition(round(lat, 7), round(lon, 7))
    if (e := gps.get(H_ERROR)) is not None:
        pos.accuracy_m = round(float(e), 1)
    if (a := gps.get(ALT)) is not None:
        below = gps.get(ALT_REF) in (1, b"\x01")
        pos.altitude_m = round(-float(a) if below else float(a), 1)
    if taken := info.get(TAKEN):
        iso = str(taken).strip().replace(":", "-", 2).replace(" ", "T", 1)
        pos.taken_at = iso + (str(info.get(TAKEN_OFFSET)).strip() if info.get(TAKEN_OFFSET) else "")
    return pos


def store_position(conn: sqlite3.Connection, image_id: int, pos: PhotoPosition | None) -> None:
    """Replace the image's photo position (none: removed)."""
    conn.execute("DELETE FROM coordinate WHERE origin = 'exif' AND image_id = ?", (image_id,))
    if pos:
        conn.execute(
            """INSERT INTO coordinate (origin, image_id, source_text, format, coord_system, epsg,
                                       parsed, lat, lon, valid)
               VALUES ('exif', ?, ?, 'DD', 'WGS84', 4326, ?, ?, ?, 1)""",
            (image_id, pos.text(), json.dumps(asdict(pos)), pos.lat, pos.lon))


def update_positions(conn: sqlite3.Connection, image_ids: list[int] | None = None) -> tuple[int, int]:
    """Read the photo positions of the given images, else of all images that have none yet
    (cheap: only the metadata is read). Returns (photos looked at, positions found)."""
    if image_ids is None:
        rows = conn.execute(
            """SELECT image_id, local_path FROM image WHERE downloaded = 1 AND local_path IS NOT NULL
               AND image_id NOT IN (SELECT image_id FROM coordinate WHERE origin = 'exif')""").fetchall()
    else:
        marks = ",".join("?" * len(image_ids))
        rows = conn.execute(f"SELECT image_id, local_path FROM image WHERE image_id IN ({marks}) "
                            "AND local_path IS NOT NULL", image_ids).fetchall()
    found = 0
    for r in rows:
        pos = read_position(r[1]) if Path(r[1]).is_file() else None
        if pos or image_ids is not None:
            store_position(conn, r[0], pos)
        found += pos is not None
    conn.commit()
    return len(rows), found


def photo_positions_of(conn: sqlite3.Connection, image_id: int) -> PhotoPosition | None:
    r = conn.execute("SELECT parsed FROM coordinate WHERE origin = 'exif' AND image_id = ?",
                     (image_id,)).fetchone()
    return PhotoPosition(**json.loads(r[0])) if r else None


def photo_positions(conn: sqlite3.Connection) -> dict[int, PhotoPosition]:
    """image_id -> stored photo position."""
    out = {}
    for r in conn.execute("SELECT image_id, parsed FROM coordinate WHERE origin = 'exif'"):
        out[r[0]] = PhotoPosition(**json.loads(r[1]))
    return out
