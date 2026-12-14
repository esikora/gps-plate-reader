"""Pixel quality of a plate in its photo: how much detail is there to read?

    uv run pixel-quality [--remeasure] [--csv data/pixel_quality.csv] [--ids 27 465]

Measured from the original photo and the stored plate polygon (no model call), stored per
plate (`plate.pixel_quality` JSON, `plate.pixel_class`); docs/plate-reading.md#pixel-quality.
`extract-plates` measures new plates, `reparse-plates` measures plates without metrics or
measured by an older PQ_VERSION and sets every class from the stored metrics (a threshold
change needs no new measurement). The command measures what is missing, writes a CSV with
the outcomes and prints the metrics per outcome group to calibrate the thresholds.

Metrics, all in original image pixels:
- plate_px: square root of the plate's area (a baseline that needs no text detection)
- sizes: text sizes [height px, characters, rows], smallest first. Plates mix headings,
  coordinates and fine print, and which size the coordinates have is not known
- char_px: character height, median weighted by box area over all text (drives the class)
- small_px: the smallest size with at least SMALL_MIN_CHARS characters (fine print or
  small coordinates: the risk of misread digits)
- edge_px: edge width = contrast / steepest gradient (~1 px sharp, more when blurred)
- effective: char_px / edge_px, the character height in "blur widths"
- contrast (p95 - p5 of the grey values, 0-255) and glare (share of saturated pixels)
JPEG quality is only in the CSV: nearly all photos are re-encoded at 75-80 on upload.
"""

from __future__ import annotations

import argparse
import csv
import json
import sqlite3
import statistics
import sys
from collections import defaultdict
from dataclasses import asdict, dataclass
from pathlib import Path

import cv2
import numpy as np
from PIL import Image

from .db import DEFAULT_DB, connect
from .vlm import load_image, rectify

PQ_VERSION = 2              # bump when the measurement changes: stored metrics are redone
                            # v2: text rows also searched with the plate turned by 90°
DEFAULT_CSV = DEFAULT_DB.parent / "pixel_quality.csv"
CLASSES = ("unreadable", "impaired", "readable", "unknown")

# provisional class thresholds (to be calibrated with ground truth)
UNREADABLE = {"char_px": 8, "effective": 4}
IMPAIRED = {"char_px": 15, "effective": 8}
SMALL_MIN_CHARS = 6         # a text size counts for small_px with this many characters

MIN_CHAR_PX = 3             # smaller blobs are noise (or text nobody can read)
MIN_NEIGHBOURS = 2          # a character sits in a row of at least 3 similar ones
TURN_FACTOR = 3             # the plate turned by 90° wins with 3x the characters ...
TURN_MIN = 20               # ... and at least 20 (see characters)

# standard JPEG luminance table (ITU T.81 Annex K), quality 50
_STD_LUMA = [16, 11, 10, 16, 24, 40, 51, 61, 12, 12, 14, 19, 26, 58, 60, 55, 14, 13, 16, 24, 40, 57,
             69, 56, 14, 17, 22, 29, 51, 87, 80, 62, 18, 22, 37, 56, 68, 109, 103, 77, 24, 35, 55,
             64, 81, 104, 113, 92, 49, 64, 78, 87, 103, 121, 120, 101, 72, 92, 95, 98, 112, 100,
             103, 99]


@dataclass
class PixelQuality:
    plate_w: int                 # straightened plate size in original pixels
    plate_h: int
    plate_px: int                # sqrt(plate_w * plate_h): size without the text
    char_px: float | None        # area-weighted median character height (None: no text rows)
    small_px: float | None       # smallest text size with SMALL_MIN_CHARS characters
    chars: int                   # characters found in text rows
    sizes: list                  # [[height px, characters, rows], ...] smallest first
    edge_px: float | None
    effective: float | None
    contrast: float
    glare: float

    @property
    def klass(self) -> str:
        return classify(self.char_px, self.effective)

    def to_json(self) -> str:
        d = {k: (round(v, 3) if isinstance(v, float) else v) for k, v in asdict(self).items()}
        return json.dumps({"v": PQ_VERSION, **d})


def jpeg_quality(path: str | Path) -> int | None:
    """Quality factor (1-100, libjpeg scale) from the luminance table; None if not a JPEG."""
    try:
        with Image.open(path) as im:
            tables = getattr(im, "quantization", None)
    except OSError:
        return None
    if not tables or 0 not in tables:
        return None
    scale = 100 * sum(tables[0]) / sum(_STD_LUMA)      # order-independent (zigzag or not)
    q = 5000 / scale if scale > 100 else (200 - scale) / 2
    return max(1, min(100, round(q)))


# ---------------------------------------------------------------------------
# measuring
# ---------------------------------------------------------------------------

def characters(gray: np.ndarray) -> np.ndarray:
    """Character boxes as in _characters, with the plate as it is or, if that finds clearly
    more text, turned by 90°: a phone held flat over a plate may store the wrong orientation,
    and the straightened plate then lies on its side (vertical text forms no rows; IMG_0402:
    10 specks upright, 93 characters turned). Upside down needs no turn: its rows stay
    horizontal. "Clearly more" (TURN_FACTOR times, TURN_MIN characters): on small or noisy
    plates either direction finds a few chance rows. Boxes of a turned plate are in its frame."""
    upright = _characters(gray)
    if gray.shape[0] < 2 * MIN_CHAR_PX or gray.shape[1] < 2 * MIN_CHAR_PX:
        return upright
    turned = _characters(np.ascontiguousarray(np.rot90(gray)))
    clearly = len(turned) >= TURN_MIN and len(turned) >= TURN_FACTOR * len(upright)
    return turned if clearly else upright


def _characters(gray: np.ndarray) -> np.ndarray:
    """Boxes (x, y, w, h, row id) of the blobs that look like characters in a text row:
    local threshold (dark and light text, the polarity with more characters wins),
    connected components shaped like a glyph, each with MIN_NEIGHBOURS of similar height on
    the same line close beside it. Scratches, frames and texture rarely form such rows."""
    h, w = gray.shape
    if min(h, w) < 2 * MIN_CHAR_PX:
        return np.zeros((0, 5), int)
    # local mean and standard deviation (Sauvola-like): the threshold follows local contrast,
    # so faint embossed text on bright metal and dark paint on a shadowed plate both count
    block = max(11, (min(h, w) // 10) | 1)
    f = gray.astype(np.float32)
    mean = cv2.boxFilter(f, -1, (block, block))
    std = np.sqrt(np.maximum(cv2.boxFilter(f * f, -1, (block, block)) - mean * mean, 0))
    floor = max(4.0, 0.5 * float(np.median(std)))          # flat areas: no text
    best = np.zeros((0, 5), int)
    for binary in (f < mean - np.maximum(0.3 * std, floor),          # dark text
                   f > mean + np.maximum(0.3 * std, floor)):         # light text
        _, _, stats, _ = cv2.connectedComponentsWithStats(binary.astype(np.uint8), connectivity=8)
        s = stats[1:]
        bw, bh, area = s[:, 2], s[:, 3], s[:, 4]
        # merged letters are fine: only the height is measured
        keep = ((bh >= MIN_CHAR_PX) & (bh <= h / 4) & (bw <= 6 * bh)
                & (bw >= 0.12 * bh) & (area >= 0.15 * bw * bh))
        boxes = s[keep, :4]
        if len(boxes) > 4000:                     # texture: keep the largest, it is noise anyway
            boxes = boxes[np.argsort(-boxes[:, 3])[:4000]]
        rows = _in_rows(boxes)
        if len(rows) > len(best):
            best = rows
    return best


def _in_rows(boxes: np.ndarray) -> np.ndarray:
    """The boxes that sit in a text row, with a 5th column: the row id."""
    if len(boxes) < MIN_NEIGHBOURS + 1:
        return np.zeros((0, 5), int)
    x, y, bw, bh = (boxes[:, i].astype(np.float32) for i in range(4))
    bottom = y + bh
    count = np.zeros(len(boxes), int)
    edges = []
    for i in range(0, len(boxes), 1000):                    # chunks keep the matrices small
        sl = slice(i, i + 1000)
        tol = 0.2 * bh[sl, None]
        similar = np.abs(bh[sl, None] - bh[None, :]) <= tol
        # digits and capitals share top and bottom line; random blobs rarely do
        same_line = (np.abs(y[sl, None] - y[None, :]) <= tol) & (np.abs(bottom[sl, None] - bottom[None, :]) <= tol)
        gap = np.maximum(x[None, :] - (x[sl, None] + bw[sl, None]), x[sl, None] - (x[None, :] + bw[None, :]))
        close = gap <= 1.0 * bh[sl, None]
        near = similar & same_line & close
        near[np.arange(near.shape[0]), np.arange(i, i + near.shape[0])] = False
        count[sl] = near.sum(axis=1)
        a, b = np.nonzero(near)
        edges.append(np.stack([a + i, b], axis=1))
    keep = count >= MIN_NEIGHBOURS
    parent = np.arange(len(boxes))                          # union-find: rows = linked boxes

    def root(k):
        while parent[k] != k:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k

    for a, b in np.concatenate(edges):
        if keep[a] and keep[b]:
            ra, rb = root(a), root(b)
            if ra != rb:
                parent[ra] = rb
    rows = np.array([root(k) for k in range(len(boxes))])
    return np.column_stack([boxes, rows])[keep]


def text_sizes(chars: np.ndarray) -> list[list]:
    """Text sizes of a plate as [height px, characters, rows], smallest first: each row's
    height is its median character height; rows within 25% of the smallest row of a size
    belong to that size (height: mean weighted by characters)."""
    rows = []
    for rid in np.unique(chars[:, 4]) if len(chars) else []:
        r = chars[chars[:, 4] == rid]
        if len(r) >= MIN_NEIGHBOURS + 1:
            rows.append((float(np.median(r[:, 3])), len(r)))
    rows.sort()
    sizes: list[list] = []
    for px, n in rows:
        if sizes and px <= 1.25 * sizes[-1][3]:
            s = sizes[-1]
            s[0] = (s[0] * s[1] + px * n) / (s[1] + n)
            s[1] += n
            s[2] += 1
        else:
            sizes.append([px, n, 1, px])
    return [[round(px, 1), n, k] for px, n, k, _ in sizes]


def char_height(chars: np.ndarray) -> float | None:
    """Median character height weighted by box area: the few tiny blobs of texture that
    still pass as a row weigh little, the many coordinate digits a lot."""
    if not len(chars):
        return None
    h = chars[:, 3].astype(float)
    order = np.argsort(h)
    cum = np.cumsum((chars[:, 2] * chars[:, 3]).astype(float)[order])
    return float(h[order][np.searchsorted(cum, cum[-1] / 2)])


def edge_width(gray: np.ndarray) -> float | None:
    """Contrast / steepest gradient in px: ~1 for a sharp edge, the blur width otherwise."""
    lo, hi = np.percentile(gray, [5, 95])
    gx = np.abs(np.diff(gray, axis=1))
    gy = np.abs(np.diff(gray, axis=0))
    steep = np.percentile(np.concatenate([gx.ravel(), gy.ravel()]), 99.5)
    if hi - lo < 10 or steep <= 0:
        return None
    return float(max(1.0, (hi - lo) / steep))


def classify(char_px: float | None, effective: float | None) -> str:
    if char_px is None or effective is None:
        return "unknown"
    if char_px < UNREADABLE["char_px"] or effective < UNREADABLE["effective"]:
        return "unreadable"
    if char_px < IMPAIRED["char_px"] or effective < IMPAIRED["effective"]:
        return "impaired"
    return "readable"


def measure(im: Image.Image, polygon: list[list[int]]) -> PixelQuality:
    """Pixel quality of one plate: `im` is the upright original (vlm.load_image), `polygon`
    the stored plate polygon (corners clockwise from the text's top left, or the box)."""
    plate = rectify(im, polygon, margin=0) if len(polygon) == 4 else im.crop(_bbox(polygon))
    gray = np.asarray(plate.convert("L"), dtype=np.float32)
    chars = characters(gray)
    char_px = char_height(chars)
    sizes = text_sizes(chars)
    small = next((px for px, n, _ in sizes if n >= SMALL_MIN_CHARS), None)
    edge = edge_width(gray)
    effective = char_px / edge if char_px and edge else None
    lo, hi = np.percentile(gray, [5, 95])
    return PixelQuality(plate.width, plate.height, round((plate.width * plate.height) ** 0.5),
                        char_px, small, len(chars), sizes, edge, effective, float(hi - lo),
                        float((gray >= 250).mean()))


def _bbox(polygon) -> tuple[int, int, int, int]:
    xs, ys = [p[0] for p in polygon], [p[1] for p in polygon]
    return min(xs), min(ys), max(xs), max(ys)


# ---------------------------------------------------------------------------
# database
# ---------------------------------------------------------------------------

def class_of(metrics_json: str | None) -> str | None:
    """The class from stored metrics (current thresholds); None if not measured."""
    if not metrics_json:
        return None
    m = json.loads(metrics_json)
    return classify(m.get("char_px"), m.get("effective"))


def update_plates(conn: sqlite3.Connection, image_ids: list[int] | None = None,
                  remeasure: bool = False, progress=None) -> int:
    """Measure the plates without metrics (or measured by an older PQ_VERSION, or all with
    remeasure), then set every plate's class from its stored metrics. Returns the number of
    plates measured. Plates without polygon or image file stay NULL."""
    rows = conn.execute(
        """SELECT p.plate_id, p.image_id, p.polygon, p.pixel_quality, i.local_path
           FROM plate p JOIN image i USING (image_id)
           WHERE p.polygon IS NOT NULL ORDER BY p.image_id, p.plate_id""").fetchall()
    if image_ids is not None:
        rows = [r for r in rows if r["image_id"] in set(image_ids)]
    todo = [r for r in rows if remeasure or not r["pixel_quality"]
            or json.loads(r["pixel_quality"]).get("v") != PQ_VERSION]
    measured, im, im_id = 0, None, None
    with conn:
        for k, r in enumerate(todo, start=1):
            if r["image_id"] != im_id:
                im_id = r["image_id"]
                try:
                    im = load_image(r["local_path"]) if r["local_path"] else None
                except OSError as e:
                    print(f"image {im_id}: {e}", file=sys.stderr)
                    im = None
            if im is None:
                continue
            pq = measure(im, json.loads(r["polygon"]))
            conn.execute("UPDATE plate SET pixel_quality = ? WHERE plate_id = ?", (pq.to_json(), r["plate_id"]))
            measured += 1
            if progress and k % 50 == 0:
                progress(f"pixel quality: {k}/{len(todo)} plates measured")
        for pid, m in conn.execute("SELECT plate_id, pixel_quality FROM plate").fetchall():
            conn.execute("UPDATE plate SET pixel_class = ? WHERE plate_id = ?", (class_of(m), pid))
    return measured


# ---------------------------------------------------------------------------
# calibration report
# ---------------------------------------------------------------------------

def _outcomes(conn: sqlite3.Connection) -> dict[int, dict]:
    """plate_id -> what is known about its reading: cross-check, set aside, repair hint,
    ground-truth verdict and legibility."""
    from .truth import evaluate
    out = defaultdict(dict)
    for p in conn.execute(
            """SELECT p.plate_id, p.cross_check, p.reference_point_id, p.warnings,
                      (SELECT count(*) FROM coordinate c WHERE c.plate_id = p.plate_id AND c.valid = 1) AS n_valid
               FROM plate p"""):
        o = out[p["plate_id"]]
        o["cross_check"] = p["cross_check"]
        o["set_aside"] = bool(p["n_valid"] and p["reference_point_id"] is None)
        o["valid"] = bool(p["n_valid"])
        o["repair_1"] = any(w.startswith("repair: ") and w.count("→") == 2
                            for w in json.loads(p["warnings"] or "[]"))
    legible = {(t["image_id"], t["plate_no"]): t["legible"] for t in
               conn.execute("SELECT image_id, plate_no, legible FROM v_ground_truth")}
    for s in evaluate(conn):
        if s.plate_id is not None:
            out[s.plate_id]["verdict"] = s.verdict
            out[s.plate_id]["legible"] = legible.get((s.image_id, s.plate_no))
    return out


def report_rows(conn: sqlite3.Connection, image_ids: list[int] | None = None) -> list[dict]:
    """Stored metrics and outcomes of the plates of each image's latest run."""
    rows = conn.execute(
        """SELECT p.plate_id, p.image_id, p.pixel_quality, p.pixel_class, i.local_path FROM plate p
           JOIN image i USING (image_id)
           WHERE p.extraction_id = (SELECT max(extraction_id) FROM extraction x WHERE x.image_id = p.image_id)
             AND p.pixel_quality IS NOT NULL ORDER BY p.image_id, p.plate_id""").fetchall()
    if image_ids:
        rows = [r for r in rows if r["image_id"] in set(image_ids)]
    outcomes = _outcomes(conn)
    jpeg: dict[int, int | None] = {}
    out = []
    for r in rows:
        if r["image_id"] not in jpeg:
            jpeg[r["image_id"]] = jpeg_quality(r["local_path"]) if r["local_path"] else None
        m = json.loads(r["pixel_quality"])
        out.append({"image_id": r["image_id"], "plate_id": r["plate_id"], **m,
                    "sizes": " ".join(f"{px}x{n}" for px, n, _ in m["sizes"]),
                    "klass": r["pixel_class"], "jpeg_q": jpeg[r["image_id"]],
                    **outcomes.get(r["plate_id"], {})})
    return out


GROUPS = {
    "cross-check ok": lambda r: r.get("cross_check") == "ok",
    "cross-check mismatch": lambda r: r.get("cross_check") == "mismatch",
    "one-digit repair hint": lambda r: r.get("repair_1"),
    "set aside (valid, no plate)": lambda r: r.get("set_aside"),
    "no valid coordinate": lambda r: not r.get("valid"),
    "truth: legible yes": lambda r: r.get("legible") == "yes",
    "truth: legible partly": lambda r: r.get("legible") == "partly",
    "truth: legible no": lambda r: r.get("legible") == "no",
    "truth: correct": lambda r: r.get("verdict") == "correct",
    "truth: misread/partly": lambda r: r.get("verdict") in ("misread", "partly"),
    "truth: invented": lambda r: r.get("verdict") == "invented",
}


def summary(rows: list[dict]) -> str:
    def med(vals):
        vals = [v for v in vals if v is not None]
        return f"{statistics.median(vals):7.1f}" if vals else "      –"

    lines = ["medians per group; classes: unreadable/impaired/readable/unknown (no text rows found)",
             f"{'group':30} {'n':>4} {'plate_px':>8} {'char_px':>7} {'small':>7} {'edge_px':>7} "
             f"{'effect.':>7} {'jpeg_q':>7}  classes"]
    for name, pred in {"all plates": lambda r: True, **GROUPS}.items():
        g = [r for r in rows if pred(r)]
        if not g:
            continue
        k = {c: sum(r["klass"] == c for r in g) for c in CLASSES}
        lines.append(f"{name:30} {len(g):4} {med(r['plate_px'] for r in g)} "
                     f" {med(r['char_px'] for r in g)} {med(r['small_px'] for r in g)} "
                     f"{med(r['edge_px'] for r in g)} {med(r['effective'] for r in g)} "
                     f"{med(r['jpeg_q'] for r in g)}  " + "/".join(str(k[c]) for c in CLASSES))
    return "\n".join(lines)


CSV_KEYS = ["image_id", "plate_id", "klass", "plate_w", "plate_h", "plate_px", "char_px", "small_px",
            "chars", "sizes", "edge_px", "effective", "contrast", "glare", "jpeg_q",
            "cross_check", "set_aside", "valid", "repair_1", "verdict", "legible"]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Measure the pixel quality of the stored plates (those "
                                             "not measured yet), store it and report it per outcome group.")
    ap.add_argument("--db", type=Path, default=DEFAULT_DB)
    ap.add_argument("--csv", type=Path, default=DEFAULT_CSV)
    ap.add_argument("--ids", type=int, nargs="+", help="only these image ids")
    ap.add_argument("--remeasure", action="store_true", help="measure again even if stored")
    args = ap.parse_args(argv)
    conn = connect(args.db)
    n = update_plates(conn, args.ids, args.remeasure, progress=print)
    rows = report_rows(conn, args.ids)
    conn.close()
    with open(args.csv, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, CSV_KEYS, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({k: (round(v, 3) if isinstance(v, float) else v) for k, v in r.items()})
    print(summary(rows))
    print(f"\n{n} plate(s) measured; {len(rows)} plates of the latest runs -> {args.csv}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
