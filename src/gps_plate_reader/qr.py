"""QR codes on plates: found and decoded with OpenCV, no model.

Many plates carry a QR code with the provider's web page (e.g. the state survey office),
some with the page of the plate itself. The decoded text is stored per photo (`qr_code`)
with its corners; which plate it belongs to is derived from the plate outlines when shown.
`reparse-plates`, `import-photos` and `download-images` scan photos not scanned yet with
the current QR_VERSION.
"""

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import cv2
import numpy as np

QR_VERSION = 1                 # change when the detection changes: all photos are scanned again
# Full size for small codes, half size for large ones. On the 519 photos of GCBJ5Y4 the
# ArUco-based detector at these two sizes found every code the classic detector found too.
SCALES = (1.0, 0.5)
_detector = None


def _get_detector():
    global _detector
    if _detector is None:
        cv2.utils.logging.setLogLevel(cv2.utils.logging.LOG_LEVEL_ERROR)   # errors only: some codes give a harmless "ECI is not supported" warning
        _detector = cv2.QRCodeDetectorAruco()
    return _detector


def decode(grey: np.ndarray) -> list[tuple[str, list[list[float]]]]:
    """(text, corners in pixels of `grey`) per distinct QR code found."""
    found: dict[str, list] = {}
    for scale in SCALES:
        g = grey if scale == 1.0 else cv2.resize(grey, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
        try:
            ok, texts, points, _ = _get_detector().detectAndDecodeMulti(g)
        except cv2.error:
            continue
        if not ok:
            continue
        for text, pts in zip(texts, points if points is not None else []):
            if text and text not in found:
                found[text] = [[round(float(x) / scale, 1), round(float(y) / scale, 1)] for x, y in pts]
    return list(found.items())


def scan_file(path: str | Path) -> list[tuple[str, list[list[float]]]]:
    from .vlm import load_image   # upright like the plate outlines; registers the HEIF opener
    return decode(cv2.cvtColor(np.asarray(load_image(path)), cv2.COLOR_RGB2GRAY))


def store(conn: sqlite3.Connection, image_id: int, codes: list[tuple[str, list]]) -> None:
    conn.execute("DELETE FROM qr_code WHERE image_id = ?", (image_id,))
    conn.executemany("INSERT OR IGNORE INTO qr_code (image_id, text, polygon) VALUES (?, ?, ?)",
                     [(image_id, t, json.dumps(p)) for t, p in codes])
    conn.execute("INSERT OR REPLACE INTO qr_scan (image_id, version, scanned_at, found) VALUES (?, ?, ?, ?)",
                 (image_id, QR_VERSION, datetime.now(UTC).isoformat(timespec="seconds"), len(codes)))


def scan_image(conn: sqlite3.Connection, image_id: int, path: str | Path) -> int:
    codes = scan_file(path)
    store(conn, image_id, codes)
    return len(codes)


def update(conn: sqlite3.Connection, progress=None) -> tuple[int, int]:
    """Scan downloaded photos not scanned with QR_VERSION; returns (scanned, with a code)."""
    todo = conn.execute(
        """SELECT i.image_id, i.local_path FROM image i LEFT JOIN qr_scan s USING (image_id)
           WHERE i.downloaded = 1 AND i.local_path IS NOT NULL
             AND (s.version IS NULL OR s.version <> ?) ORDER BY i.image_id""", (QR_VERSION,)).fetchall()
    with_code = 0
    for n, r in enumerate(todo, start=1):
        if not Path(r["local_path"]).is_file():
            continue
        try:
            with_code += scan_image(conn, r["image_id"], r["local_path"]) > 0
        except (OSError, ValueError, cv2.error) as e:
            print(f"  image {r['image_id']}: QR scan failed: {e}")
            continue
        if n % 25 == 0:
            conn.commit()
            if progress:
                progress(n, len(todo))
    conn.commit()
    return len(todo), with_code


def _inside(pt, poly) -> bool:
    return cv2.pointPolygonTest(np.array(poly, dtype=np.float32), (float(pt[0]), float(pt[1])), False) >= 0


def codes_of_image(conn: sqlite3.Connection, image_id: int) -> list[dict]:
    return [{"text": r["text"], "polygon": json.loads(r["polygon"]) if r["polygon"] else None}
            for r in conn.execute("SELECT text, polygon FROM qr_code WHERE image_id = ? ORDER BY qr_id", (image_id,))]


def plate_of(code_polygon, plates: list[tuple[int, list | None]]) -> int | None:
    """The plate (id, outline) whose outline holds the code's centre; with one plate in the
    photo and no outline, that plate."""
    if code_polygon:
        cx = sum(p[0] for p in code_polygon) / len(code_polygon)
        cy = sum(p[1] for p in code_polygon) / len(code_polygon)
        for pid, poly in plates:
            if poly and len(poly) >= 3 and _inside((cx, cy), poly):
                return pid
    if len(plates) == 1 and not plates[0][1]:
        return plates[0][0]
    return None


def plate_codes(conn: sqlite3.Connection, image_ids: list[int] | None = None) -> dict[int, list[str]]:
    """QR texts per plate_id: the codes of its photo that lie on it (see plate_of)."""
    codes: dict[int, list] = {}
    for r in conn.execute("SELECT image_id, text, polygon FROM qr_code ORDER BY qr_id"):
        if image_ids is None or r["image_id"] in image_ids:
            codes.setdefault(r["image_id"], []).append((r["text"], json.loads(r["polygon"]) if r["polygon"] else None))
    if not codes:
        return {}
    by_run: dict[int, list] = {}
    marks = ",".join("?" * len(codes))
    for p in conn.execute(f"SELECT plate_id, extraction_id, image_id, polygon FROM plate WHERE image_id IN ({marks})",
                          list(codes)):
        by_run.setdefault(p["extraction_id"], []).append(p)
    out: dict[int, list[str]] = {}
    for plates in by_run.values():
        outlines = [(p["plate_id"], json.loads(p["polygon"]) if p["polygon"] else None) for p in plates]
        for text, poly in codes[plates[0]["image_id"]]:
            if (pid := plate_of(poly, outlines)) is not None:
                out.setdefault(pid, []).append(text)
    return out


def codes_by_reference_point(conn: sqlite3.Connection) -> dict[int, list[str]]:
    """Distinct QR texts per physical plate, the most frequent first."""
    per_plate = plate_codes(conn)
    counts: dict[int, dict[str, int]] = {}
    for p in conn.execute("SELECT plate_id, reference_point_id FROM plate WHERE reference_point_id IS NOT NULL"):
        for t in per_plate.get(p["plate_id"], []):
            c = counts.setdefault(p["reference_point_id"], {})
            c[t] = c.get(t, 0) + 1
    return {rp: sorted(c, key=lambda t: -c[t]) for rp, c in counts.items()}
