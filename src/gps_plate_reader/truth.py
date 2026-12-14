"""Ground truth per plate in a photo, and scoring of model readings against it.

    uv run ground-truth add --image 102 --plate-no 3 --reviewer "Name" --basis crop \\
        --has-plate yes --printed yes --legible no --place Hannover
    uv run ground-truth list [--image 102]
    uv run ground-truth evaluate [--model M] [--algo-version V] [--details]
    uv run ground-truth places
    uv run ground-truth repairs

One row per reviewer and plate; `v_ground_truth` picks the row that counts (human before
model, then the most recent). Plates are numbered in reading order: row by row from the top,
left to right within a row; plate_no 0 with has_plate = 0 records a photo without a plate.
The reviewer's text is parsed like a plate transcription; its first valid coordinate is
stored as lat/lon. `evaluate` scores every model reading of a reviewed photo; nothing is
stored, so the scores always reflect the current parser. `printed_names` (names as printed
on the plate, ';'-separated) are looked for in each transcription; `places` runs the place
check on the true position and the printed names (a test of places.py, no model involved).
`repairs` compares the digit repairs of the plates' own cross-checks (repair.py) with the
reviewed positions: is the repaired value the true one?
"""

from __future__ import annotations

import argparse
import re
import json
import sqlite3
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .db import DEFAULT_DB, connect
from types import SimpleNamespace

from .parse_coords import CROSS_CHECK_OK_M, parse_plate_text, resolution_m
from . import places
from .places import distance_m, normalize

CORRECT_M = 5           # minimum tolerance; otherwise the printed precision of both values
MATCH_M = 1_000         # a reading this close to a truth plate is a reading of that plate
MATCH_OVERLAP = 0.5     # or: its polygon shares this much of the smaller area with the true region

# verdicts, in the order of the summary
VERDICTS = ("correct", "partly", "misread", "missed", "not_detected", "invented",
            "ok_none", "false_plate", "unscored")


def add_truth(conn: sqlite3.Connection, image_id: int, reviewer: str, *, plate_no: int = 1,
              reviewer_kind: str = "human", basis: str | None = None, has_plate: bool | None = None,
              coordinates_printed: bool | None = None, legible: str | None = None,
              text: str | None = None, printed_names: str | None = None, place: str | None = None,
              reference_point_id: int | None = None,
              region: list | None = None, notes: str | None = None, reviewed_at: str | None = None) -> int:
    _check_plate_no(plate_no, has_plate)
    best = exact_position(text)
    with conn:
        return conn.execute(
            "INSERT INTO ground_truth (image_id, plate_no, region, reviewed_at, reviewer, reviewer_kind, "
            "basis, has_plate, coordinates_printed, legible, text, lat, lon, printed_names, place, "
            "reference_point_id, notes) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (image_id, plate_no, json.dumps(region) if region else None,
             reviewed_at or datetime.now(timezone.utc).isoformat(timespec="seconds"),
             reviewer, reviewer_kind, basis, _flag(has_plate), _flag(coordinates_printed), legible,
             text, best.lat if best else None, best.lon if best else None, printed_names, place,
             reference_point_id, notes)).lastrowid


def _check_plate_no(plate_no: int, has_plate) -> None:
    if has_plate in (False, 0) and plate_no != 0:
        raise ValueError("a photo without a plate is recorded as plate no. 0")
    if plate_no == 0 and has_plate not in (False, 0):
        raise ValueError("plate no. 0 means 'no plate in the photo'; number plates from 1 in reading order")


def exact_position(text: str | None):
    """The exact position of a text with a fully legible coordinate. A '?' elsewhere does
    not matter: in a height ('??4,5 m'), a label ('n????. Breite') or another coordinate
    (UTM legible, the geographic value not: image 193). A coordinate is fully legible when
    it comes out the same with every '?' as 0 and as 9. Otherwise none (scored by range)."""
    if not text:
        return None
    if not unknown_chars(text):
        return parse_plate_text(text).best
    base = _strip_guesses(text)
    low = parse_plate_text(UNKNOWN_RE.sub("0", base)).coordinates
    high = parse_plate_text(UNKNOWN_RE.sub("9", base)).coordinates
    same = (c for c in low if c.valid and any(h.valid and (h.format, h.lat, h.lon) == (c.format, c.lat, c.lon)
                                             for h in high))
    return next(same, None)                         # in the parser's order: the cross-checked first


def partial_cross_check(text: str | None) -> tuple | None:
    """Cross-check of a text with '?': the fully legible coordinate against the range of the
    partly legible one of the other kind (geographic vs UTM), e.g. image 434 with a legible
    DMS and the northing '5806748,?? m'. (exact, other format, distance m, allowed m), or
    None if there is no such pair."""
    if not text or not unknown_chars(text) or not (exact := exact_position(text)):
        return None
    base = _strip_guesses(text)

    def other(fill: str):
        r = parse_plate_text(UNKNOWN_RE.sub(fill, base))
        return next((c for c in r.coordinates if c.valid and (c.format == "UTM") != (exact.format == "UTM")), None)

    low = other("0")
    high = next((c for c in (other(d) for d in "95") if c), None)   # 9 can be impossible (minutes)
    if not low or not high or low.format != high.format:
        return None
    if low.format == "UTM" and low.parsed["zone"] != high.parsed["zone"]:
        return None                                 # '?2U': zone 02 vs 52, no range in one zone
    if (low.lat, low.lon) == (high.lat, high.lon):
        return None                                 # fully legible too: the parser's own cross-check
    box = (min(low.lat, high.lat), max(low.lat, high.lat), min(low.lon, high.lon), max(low.lon, high.lon))
    allowed = max(CROSS_CHECK_OK_M, resolution_m(exact) + resolution_m(low))
    return exact, low.format, _box_distance(exact.lat, exact.lon, box), allowed


def update_positions(conn: sqlite3.Connection) -> list[tuple[int, tuple, tuple]]:
    """Parse every row's text again (after parser changes, by reparse-plates); the review
    time stays. Returns (truth_id, old, new) of the rows whose position changed."""
    changed = []
    with conn:
        for r in conn.execute("SELECT truth_id, text, lat, lon FROM ground_truth").fetchall():
            best = exact_position(r["text"])
            new = (best.lat, best.lon) if best else (None, None)
            if new != (r["lat"], r["lon"]):
                conn.execute("UPDATE ground_truth SET lat = ?, lon = ? WHERE truth_id = ?", (*new, r["truth_id"]))
                changed.append((r["truth_id"], (r["lat"], r["lon"]), new))
    return changed


def _flag(value: bool | None) -> int | None:
    return None if value is None else int(value)


EDITABLE = ("plate_no", "region", "basis", "has_plate", "coordinates_printed", "legible", "text",
            "printed_names", "place", "reference_point_id", "notes")


def update_truth(conn: sqlite3.Connection, truth_id: int, reviewer: str, **fields) -> None:
    """Change a row; only its own reviewer may. The position is parsed again from the text,
    reviewed_at is set to now."""
    row = conn.execute("SELECT * FROM ground_truth WHERE truth_id = ?", (truth_id,)).fetchone()
    if row is None:
        raise KeyError(truth_id)
    if row["reviewer"] != reviewer:
        raise PermissionError(f"row {truth_id} belongs to {row['reviewer']}")
    unknown = set(fields) - set(EDITABLE)
    if unknown:
        raise ValueError(f"not editable: {', '.join(sorted(unknown))}")
    values = {k: row[k] for k in EDITABLE} | fields
    _check_plate_no(values["plate_no"], values["has_plate"])
    if isinstance(values["region"], list):
        values["region"] = json.dumps(values["region"])
    for k in ("has_plate", "coordinates_printed"):
        values[k] = _flag(values[k]) if isinstance(values[k], bool) else values[k]
    best = exact_position(values["text"])
    values |= {"lat": best.lat if best else None, "lon": best.lon if best else None,
               "reviewed_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    with conn:
        conn.execute(f"UPDATE ground_truth SET {', '.join(f'{k} = ?' for k in values)} WHERE truth_id = ?",
                     (*values.values(), truth_id))


def delete_truth(conn: sqlite3.Connection, truth_id: int, reviewer: str) -> None:
    row = conn.execute("SELECT reviewer FROM ground_truth WHERE truth_id = ?", (truth_id,)).fetchone()
    if row is None:
        raise KeyError(truth_id)
    if row["reviewer"] != reviewer:
        raise PermissionError(f"row {truth_id} belongs to {row['reviewer']}")
    with conn:
        conn.execute("DELETE FROM ground_truth WHERE truth_id = ?", (truth_id,))


@dataclass
class Score:
    image_id: int
    extraction_id: int
    model: str
    algo_version: str
    plate_no: int | None        # truth plate (None: reading without a truth plate)
    plate_id: int | None        # model reading (None: truth plate not detected)
    verdict: str
    distance_m: float | None = None
    names: str | None = None    # printed names in the transcription: found / partly / missed


def names_found(printed_names: str | None, transcription: str | None) -> str | None:
    """How many of the printed names (';'-separated) appear in the transcription. A name
    counts if each of its words does; words of 6+ letters may differ in one letter."""
    names = [n for n in (printed_names or "").split(";") if normalize(n)]
    if not names:
        return None
    words = normalize(transcription or "").split()
    found = sum(all(w in words or (len(w) >= places.TYPO_MIN_CHARS and places._one_letter_off(w, words))
                    for w in normalize(n).split()) for n in names)
    return "found" if found == len(names) else "partly" if found else "missed"


def _box(polygon) -> tuple[float, float, float] | None:
    """(top, bottom, left) of a plate polygon (JSON or a list of [x, y]) in image pixels."""
    try:
        pts = json.loads(polygon) if isinstance(polygon, str) else polygon
        xs, ys = [p[0] for p in pts], [p[1] for p in pts]
        return min(ys), max(ys), min(xs)
    except (TypeError, ValueError, IndexError, KeyError):
        return None


def reading_order(readings, key: str = "polygon") -> list:
    """Readings in the order of plate_no: row by row from the top (plates whose boxes overlap
    vertically form a row), left to right within a row. Without a polygon at the end."""
    boxed = sorted(((b, r) for r in readings if (b := _box(r[key]))), key=lambda br: br[0][0])
    rows: list[list] = []
    for b, r in boxed:
        if rows and b[0] < max(rb[1] for rb, _ in rows[-1]):
            rows[-1].append((b, r))
        else:
            rows.append([(b, r)])
    ordered = [r for row in rows for _, r in sorted(row, key=lambda br: br[0][2])]
    return ordered + [r for r in readings if _box(r[key]) is None]


def numbering(rows) -> dict:
    """Check one reviewer's plate numbers in one photo. Rows with a region are numbered in
    reading order on the numbers the rows without a region leave free; those keep theirs.
    Returns {"changes": {truth_id: (old, new)}, "issues": [text]}."""
    plates = [r for r in rows if r["has_plate"] != 0]
    placed = reading_order([r for r in plates if _box(r["region"])], key="region")
    fixed = [r for r in plates if not _box(r["region"])]
    taken = {r["plate_no"] for r in fixed}
    free = (n for n in range(1, len(plates) + len(taken) + 1) if n not in taken)
    changes = {r["truth_id"]: (r["plate_no"], n) for r, n in zip(placed, free) if r["plate_no"] != n}
    issues = []
    nos = sorted(r["plate_no"] for r in plates)
    if dup := sorted({n for n in nos if nos.count(n) > 1}):
        issues.append(f"plate no. {', '.join(map(str, dup))} used twice")
    if missing := sorted(set(range(1, max(nos, default=0) + 1)) - set(nos)):
        issues.append(f"plate no. {', '.join(map(str, missing))} missing")
    if 0 in nos:
        issues.append("plate no. 0 is only for 'no plate in the photo'")
    if changes:
        issues.append("by the regions: " + ", ".join(f"row {t}: {a} → {b}" for t, (a, b) in changes.items()))
    if fixed and len(plates) > 1:
        issues.append(f"without a region (number not checked): row {', '.join(str(r['truth_id']) for r in fixed)}")
    return {"changes": changes, "issues": issues}


def renumber(conn: sqlite3.Connection, image_ids: list[int], reviewer: str) -> dict:
    """Apply numbering() to the reviewer's rows of these photos (copies of one file)."""
    marks = ",".join("?" * len(image_ids))
    rows = conn.execute(f"SELECT * FROM ground_truth WHERE image_id IN ({marks}) AND reviewer = ?",
                        (*image_ids, reviewer)).fetchall()
    changes = numbering(rows)["changes"]
    for tid, (_, new) in changes.items():
        update_truth(conn, tid, reviewer, plate_no=new)
    return changes


UNKNOWN_RE = re.compile(r"(?<!\[)\?(?!\])")   # '?' for an illegible character, not '[5?]'


def unknown_chars(text: str | None) -> int:
    """Illegible characters ('?') in a reviewer's text; '[5?]' (a probable 5) does not count."""
    return len(UNKNOWN_RE.findall(_strip_guesses(text or "")))


def _strip_guesses(text: str) -> str:
    return re.sub(r"\[([^\[\]?]{1,4})\?\]", r"\1", text)


def bounds(text: str | None) -> tuple[float, float, float, float] | None:
    """(lat_min, lat_max, lon_min, lon_max) a partly legible coordinate can lie in: every '?'
    filled with 0 and with 9; where 9 is impossible (the tens of minutes or seconds), that '?'
    becomes 5, from the left, the others stay 9 ('??.???' -> 59.999). None if nothing parses."""
    if not text or not unknown_chars(text):
        return None
    base = _strip_guesses(text)
    low = parse_plate_text(UNKNOWN_RE.sub("0", base)).best
    spots = [m.start() for m in UNKNOWN_RE.finditer(base)]
    chars = list(base)
    for i in spots:
        chars[i] = "9"
    high = None
    for i in [None, *spots]:
        if i is not None:
            chars[i] = "5"
        high = parse_plate_text("".join(chars)).best
        if high and (low is None or high.format == low.format):
            break
    if not low or not high:
        return None
    return (min(low.lat, high.lat), max(low.lat, high.lat), min(low.lon, high.lon), max(low.lon, high.lon))


def _box_distance(lat: float, lon: float, box) -> float:
    return distance_m(lat, lon, min(max(lat, box[0]), box[1]), min(max(lon, box[2]), box[3]))


def _verdict(truth, coords: list[tuple[float, float, float]]) -> tuple[str, float | None]:
    if truth["has_plate"] == 0:
        return ("invented" if coords else "false_plate"), None
    if truth["coordinates_printed"] == 0 or truth["legible"] == "no":
        return ("invented" if coords else "ok_none"), None
    if truth["lat"] is None:
        box = bounds(truth["text"])
        if box is None:
            return "unscored", None
        if not coords:
            return "missed", None
        # partly legible: correct if consistent with every legible digit
        dists = [(_box_distance(lat, lon, box), res) for lat, lon, res in coords]
        hits = sum(d <= max(CORRECT_M, res) for d, res in dists)
        return ("correct" if hits == len(dists) else "partly" if hits else "misread"), max(d for d, _ in dists)
    if not coords:
        return "missed", None
    truth_res = resolution_m(exact_position(truth["text"]))
    dists = [(distance_m(lat, lon, truth["lat"], truth["lon"]), res) for lat, lon, res in coords]
    hits = sum(d <= max(CORRECT_M, res + truth_res) for d, res in dists)
    verdict = "correct" if hits == len(dists) else "partly" if hits else "misread"
    return verdict, max(d for d, _ in dists)


def evaluate(conn: sqlite3.Connection, model: str | None = None,
             algo_version: str | None = None, image_id: int | None = None) -> list[Score]:
    truths = defaultdict(list)
    where = "WHERE image_id = ?" if image_id is not None else ""
    for t in conn.execute(f"SELECT * FROM v_ground_truth {where} ORDER BY image_id, plate_no",
                          () if image_id is None else (image_id,)):
        truths[t["image_id"]].append(t)
    sql = "SELECT * FROM extraction WHERE image_id = ? AND status IN ('ok', 'no_plate')"
    params: list = []
    if model:
        sql += " AND model = ?"
        params.append(model)
    if algo_version:
        sql += " AND algo_version = ?"
        params.append(algo_version)
    scores = []
    for image_id, image_truths in truths.items():
        plates = [t for t in image_truths if t["plate_no"] >= 1 and t["has_plate"] != 0]
        for ex in conn.execute(sql + " ORDER BY extraction_id", [image_id, *params]):
            readings, coords = _readings(conn, ex["extraction_id"])
            pairs = _match(readings, coords, plates)
            matched = {t["plate_no"] for _, t in pairs if t is not None}
            for r, t in pairs:
                if t is None:
                    # no truth row for this plate: only a photo recorded as plate-less says more
                    no_plate = next((x for x in image_truths if x["has_plate"] == 0), None)
                    verdict, d = _verdict(no_plate, coords[r["plate_id"]]) if no_plate else ("unscored", None)
                else:
                    verdict, d = _verdict(t, coords[r["plate_id"]])
                names = names_found(t["printed_names"], r["plate_text"]) if t is not None else None
                scores.append(Score(image_id, ex["extraction_id"], ex["model"], ex["algo_version"],
                                    t["plate_no"] if t is not None else None, r["plate_id"], verdict, d,
                                    names))
            for t in plates:
                if t["plate_no"] not in matched:
                    legible = t["coordinates_printed"] != 0 and t["legible"] in ("yes", "partly")
                    scores.append(Score(image_id, ex["extraction_id"], ex["model"], ex["algo_version"],
                                        t["plate_no"], None, "not_detected" if legible else "ok_none"))
    return scores


def _readings(conn: sqlite3.Connection, extraction_id: int) -> tuple[list, dict]:
    """The plates of one run and their valid coordinates (lat, lon, resolution) by plate_id."""
    readings = conn.execute("SELECT plate_id, polygon, plate_text FROM plate WHERE extraction_id = ?",
                            (extraction_id,)).fetchall()
    coords = {r["plate_id"]: [
        (c["lat"], c["lon"], resolution_m(SimpleNamespace(format=c["format"], parsed=json.loads(c["parsed"]))))
        for c in conn.execute("SELECT lat, lon, format, parsed FROM coordinate "
                              "WHERE plate_id = ? AND valid = 1", (r["plate_id"],))]
        for r in readings}
    return readings, coords


def truth_pairs(conn: sqlite3.Connection, image_ids=None) -> dict[int, sqlite3.Row]:
    """plate_id -> the counting ground-truth row its sighting is paired with (as in the
    scoring), for every sighting of a photo with ground-truth plates (or of `image_ids` only)."""
    truths = defaultdict(list)
    for t in conn.execute("SELECT * FROM v_ground_truth WHERE plate_no >= 1 AND has_plate IS NOT 0"):
        if image_ids is None or t["image_id"] in image_ids:
            truths[t["image_id"]].append(t)
    pairs = {}
    for image_id, plates in truths.items():
        for (eid,) in conn.execute("SELECT extraction_id FROM extraction WHERE image_id = ?", (image_id,)).fetchall():
            for r, t in _match(*_readings(conn, eid), plates):
                if t is not None:
                    pairs[r["plate_id"]] = t
    return pairs


def truth_links(conn: sqlite3.Connection, pairs: dict | None = None) -> dict[int, int]:
    """plate_id -> reference_point_id for every sighting paired with a counting ground-truth
    row that names its physical plate."""
    pairs = truth_pairs(conn) if pairs is None else pairs
    return {pid: t["reference_point_id"] for pid, t in pairs.items() if t["reference_point_id"]}


def truth_positions(conn: sqlite3.Connection, pairs: dict | None = None) -> dict[int, tuple]:
    """plate_id -> (lat, lon, resolution_m) of the paired ground-truth row, where the row
    has an exact position (a reviewer read the coordinate)."""
    pairs = truth_pairs(conn) if pairs is None else pairs
    out = {}
    for pid, t in pairs.items():
        if t["lat"] is not None and (pc := exact_position(t["text"])):
            out[pid] = (t["lat"], t["lon"], resolution_m(pc))
    return out


@dataclass
class RepairCheck:
    image_id: int
    plate_id: int
    digits: int                 # changed numbers (one digit each)
    repair: str                 # 'DMM longitude.deg 5 → 9 (5→9)'
    right: bool                 # the repaired value is the reviewed position
    distance_m: float           # repaired value <-> reviewed position


def check_repairs(conn: sqlite3.Connection) -> list[RepairCheck]:
    """Each reading paired with a ground-truth row that has an exact position and whose own
    cross-check failed with a unique repair (parsed again: the current parser counts)."""
    out = []
    pairs = truth_pairs(conn)
    for p in conn.execute("SELECT plate_id, image_id, plate_text FROM plate ORDER BY image_id, plate_id"):
        t = pairs.get(p["plate_id"])
        if t is None or t["lat"] is None or not (truth := exact_position(t["text"])):
            continue
        r = parse_plate_text(p["plate_text"] or "")
        if not r.repair:
            continue
        fmt, rep = r.repair
        d = distance_m(rep.lat, rep.lon, truth.lat, truth.lon)
        out.append(RepairCheck(p["image_id"], p["plate_id"], len(rep.changes), rep.describe(fmt),
                               d <= max(CORRECT_M, resolution_m(truth) + CROSS_CHECK_OK_M), d))
    return out


def check_places(conn: sqlite3.Connection) -> list[tuple]:
    """Place check on the true position and the printed names: must be 'consistent'.
    Returns (image_id, plate_no, printed_names, result, note) per truth row with both."""
    gazetteer = places.Gazetteer.load(places.GEO_DIR)
    if gazetteer is None:
        raise RuntimeError("no geodata: run `uv run fetch-geodata`")
    out = []
    for t in conn.execute("SELECT * FROM v_ground_truth WHERE lat IS NOT NULL AND printed_names IS NOT NULL "
                          "AND image_id = source_image_id ORDER BY image_id, plate_no"):
        r = gazetteer.check(t["lat"], t["lon"], t["printed_names"].replace(";", "\n"))
        out.append((t["image_id"], t["plate_no"], t["printed_names"],
                    r.result if r else "none", r.note if r else "nothing recognized"))
    return out


def _rect(points) -> tuple[float, float, float, float] | None:
    """(x0, y0, x1, y1) around a polygon given as JSON or a list of [x, y]."""
    try:
        pts = json.loads(points) if isinstance(points, str) else points
        xs, ys = [p[0] for p in pts], [p[1] for p in pts]
        return min(xs), min(ys), max(xs), max(ys)
    except (TypeError, ValueError, IndexError, KeyError):
        return None


def _overlap(a, b) -> float:
    """Shared area of two rectangles as a share of the smaller one (0..1)."""
    w, h = min(a[2], b[2]) - max(a[0], b[0]), min(a[3], b[3]) - max(a[1], b[1])
    if w <= 0 or h <= 0:
        return 0.0
    smaller = min((a[2] - a[0]) * (a[3] - a[1]), (b[2] - b[0]) * (b[3] - b[1]))
    return w * h / smaller if smaller > 0 else 0.0


def _match(readings, coords, plates):
    """Pair readings with truth plates: by position first (a coordinate within MATCH_M of
    the truth), then by region (the detected polygon covers at least MATCH_OVERLAP of the
    smaller of it and the true region), then by number (the k-th reading in reading order
    <-> plate_no k). A reading without a truth row gets None."""
    pairs, free, rest = [], list(plates), []
    for r in readings:
        near = [(min((distance_m(la, lo, t["lat"], t["lon"]) for la, lo, _ in coords[r["plate_id"]]),
                     default=float("inf")), t) for t in free if t["lat"] is not None]
        d, t = min(near, key=lambda x: x[0], default=(float("inf"), None))
        if d <= MATCH_M:
            pairs.append((r, t))
            free.remove(t)
        else:
            rest.append(r)
    # by region, best overlap first
    cands = sorted(((ov, i, j) for i, r in enumerate(rest) if (a := _rect(r["polygon"]))
                    for j, t in enumerate(free) if t["region"] and (b := _rect(t["region"]))
                    and (ov := _overlap(a, b)) >= MATCH_OVERLAP), reverse=True)
    used_r, used_t = set(), set()
    for _, i, j in cands:
        if i not in used_r and j not in used_t:
            pairs.append((rest[i], free[j]))
            used_r.add(i)
            used_t.add(j)
    rest = [r for i, r in enumerate(rest) if i not in used_r]
    free = [t for j, t in enumerate(free) if j not in used_t]
    by_no = {t["plate_no"]: t for t in free}
    for k, r in enumerate(reading_order(readings), start=1):
        if r in rest:
            pairs.append((r, by_no.pop(k, None)))
    return pairs


def _yes_no(value: str) -> bool:
    if value.lower() not in ("yes", "no"):
        raise argparse.ArgumentTypeError("yes or no")
    return value.lower() == "yes"


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", type=Path, default=DEFAULT_DB)
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("add", help="record what you see on one plate of a photo")
    a.add_argument("--image", type=int, required=True, help="image id")
    a.add_argument("--plate-no", type=int, default=1,
                   help="plate in the photo, reading order (default 1); 0 with --has-plate no")
    a.add_argument("--reviewer", required=True, help="your name, or a model id")
    a.add_argument("--kind", choices=["human", "model"], default="human")
    a.add_argument("--basis", choices=["photo", "crop", "text"], help="what was looked at")
    a.add_argument("--has-plate", type=_yes_no, help="yes / no (omit: can't tell)")
    a.add_argument("--printed", type=_yes_no, help="are coordinates printed on the plate? (omit: can't tell)")
    a.add_argument("--legible", choices=["yes", "partly", "no"], help="are the coordinates legible?")
    a.add_argument("--text", help="printed text as you read it (coordinates, names)")
    a.add_argument("--names", help="names as printed on the plate (town, state, agency), ';'-separated")
    a.add_argument("--place", help="where the plate is, from any source (say which in --notes)")
    a.add_argument("--rp", type=int, help="reference_point_id of the physical plate")
    a.add_argument("--notes")
    ls = sub.add_parser("list", help="list all ground-truth rows")
    ls.add_argument("--image", type=int)
    ev = sub.add_parser("evaluate", help="score model readings of reviewed photos")
    ev.add_argument("--model")
    ev.add_argument("--algo-version")
    ev.add_argument("--details", action="store_true", help="one line per reading")
    sub.add_parser("places", help="place check on the true positions and printed names")
    sub.add_parser("repairs", help="are the digit repairs right? (reviewed positions)")
    args = ap.parse_args(argv)
    sys.stdout.reconfigure(encoding="utf-8")

    conn = connect(args.db)
    if args.cmd == "add":
        tid = add_truth(conn, args.image, args.reviewer, plate_no=args.plate_no, reviewer_kind=args.kind,
                        basis=args.basis, has_plate=args.has_plate, coordinates_printed=args.printed,
                        legible=args.legible, text=args.text, printed_names=args.names, place=args.place,
                        reference_point_id=args.rp, notes=args.notes)
        row = conn.execute("SELECT lat, lon FROM ground_truth WHERE truth_id = ?", (tid,)).fetchone()
        pos = f", position {row['lat']:.6f} {row['lon']:.6f}" if row["lat"] is not None else ""
        print(f"ground truth {tid} recorded{pos}")
    elif args.cmd == "list":
        where, params = ("WHERE g.image_id = ?", (args.image,)) if args.image else ("", ())
        counts = {r[0] for r in conn.execute("SELECT truth_id FROM v_ground_truth")}
        for r in conn.execute(f"SELECT * FROM ground_truth g {where} "
                              "ORDER BY image_id, plate_no, reviewed_at", params):
            pos = f" {r['lat']:.6f},{r['lon']:.6f}" if r["lat"] is not None else ""
            mark = "*" if r["truth_id"] in counts else " "
            print(f"{mark} image {r['image_id']} plate {r['plate_no']}  {r['reviewed_at']}  {r['reviewer']} "
                  f"({r['reviewer_kind']}, {r['basis']}): plate={r['has_plate']} printed={r['coordinates_printed']} "
                  f"legible={r['legible']} place={r['place']}{pos}")
            for k in ("text", "printed_names", "notes"):
                if r[k]:
                    print(f"      {k}: {r[k]}")
        print("(* = the row that counts)")
    elif args.cmd == "repairs":
        checks = check_repairs(conn)
        for c in checks:
            print(f"{'  ' if c.right else '!!'} image {c.image_id} plate {c.plate_id}: {c.digits} digit(s) "
                  f"{c.repair}: {'right' if c.right else 'wrong'} ({c.distance_m:.1f} m from the reviewed position)")
        for n in sorted({c.digits for c in checks}):
            cs = [c for c in checks if c.digits == n]
            photos = {conn.execute("SELECT coalesce(sha256, image_id) FROM image WHERE image_id = ?",
                                   (c.image_id,)).fetchone()[0] for c in cs}
            print(f"{n} digit(s): {sum(c.right for c in cs)} of {len(cs)} readings right ({len(photos)} photos)")
    elif args.cmd == "places":
        for image_id, plate_no, names, result, note in check_places(conn):
            flag = "  " if result == "consistent" else "!!"
            print(f"{flag} image {image_id} plate {plate_no}: {result} ({note})  names: {names}")
    else:
        scores = evaluate(conn, args.model, args.algo_version)
        by_run, names_by_run = defaultdict(Counter), defaultdict(Counter)
        for s in scores:
            by_run[(s.model, s.algo_version)][s.verdict] += 1
            if s.names:
                names_by_run[(s.model, s.algo_version)][s.names] += 1
        for key, counts in sorted(by_run.items()):
            names = names_by_run[key]
            line = f"{key[0]} {key[1]}: " + ", ".join(f"{v} {counts[v]}" for v in VERDICTS if counts[v])
            if names:
                line += "; names " + ", ".join(f"{k} {names[k]}" for k in ("found", "partly", "missed") if names[k])
            print(line)
        if args.details:
            for s in scores:
                d = f" {s.distance_m:.0f} m" if s.distance_m is not None else ""
                n = f", names {s.names}" if s.names else ""
                print(f"  image {s.image_id} plate_no {s.plate_no} plate_id {s.plate_id} "
                      f"(extraction {s.extraction_id}): {s.verdict}{d}{n}")


if __name__ == "__main__":
    main()
