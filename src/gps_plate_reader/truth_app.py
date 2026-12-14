"""Ground-truth review tool: a small local web server and a browser page.

    uv run gps-plate-reader [--port 8765] [--no-browser]

The page (truth_ui/) lists the images with priority indicators, shows an image with the
detected plates (box and corners), the model readings and the ground-truth rows, and lets a
reviewer add rows or change and delete their own. The server only listens on 127.0.0.1.
"""

from __future__ import annotations

import argparse
import functools
import hashlib
import io
import json
import mimetypes
import re
import sqlite3
import threading
import time
import webbrowser
from dataclasses import asdict
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import exif, export, places, qr, tags, visual_match
from .db import DEFAULT_DB, connect
from .parse_coords import make_utm, parse_plate_text
from .photos import folder_of
from .places import distance_m
from .sightings import (ESTIMATE_HINT, PHOTO_FAR_M, generated_name, photo_limit_m, update_groups,
                        warm_caches)
from .truth import (add_truth, bounds, delete_truth, evaluate, numbering, reading_order, renumber,
                    exact_position, partial_cross_check, unknown_chars, update_truth)
from .vlm import load_image

CONFIDENCE_RANK = {"high": 0, "medium": 1, "low": 2}
# worst first: an image shows the lowest pixel class of its plates
PIXEL_RANK = {"unreadable": 0, "impaired": 1, "unknown": 2, "readable": 3}
PACKAGE_DIR = Path(__file__).parent
PLACE_RANGE_MAX_M = 20_000   # live check: place check for a partly legible text up to this range


def code_fingerprint(root: Path = PACKAGE_DIR) -> dict[str, str]:
    """Hash per Python/SQL file of the package: the code a running server has loaded can be
    compared with the files on disk (the page files in truth_ui/ are read per request)."""
    return {p.relative_to(root).as_posix(): hashlib.sha1(p.read_bytes()).hexdigest()
            for p in sorted([*root.rglob("*.py"), *root.rglob("*.sql")])}


CODE_AT_START = code_fingerprint()


def code_changes(start: dict[str, str] = CODE_AT_START, root: Path = PACKAGE_DIR) -> list[str]:
    """Files changed, added or removed since the server started."""
    now = code_fingerprint(root)
    return sorted(k for k in start.keys() | now.keys() if start.get(k) != now.get(k))


def regroup(conn) -> dict:
    """Regroup the sightings (links, estimates, names) with the loaded code; report what changed."""
    before = {r[0]: r[1] for r in conn.execute("SELECT plate_id, reference_point_id FROM plate")}
    counts = update_groups(conn)
    after = {r[0]: r[1] for r in conn.execute("SELECT plate_id, reference_point_id FROM plate")}
    physical = conn.execute("SELECT count(*) FROM reference_point WHERE photos IS NOT NULL").fetchone()[0]
    return {"physical": physical, "links_changed": sum(before.get(k) != v for k, v in after.items()),
            "confirmed": counts.get("confirmed", 0), "single": counts.get("single", 0),
            "conflict": counts.get("conflict", 0), "set_aside": counts.get("implausible", 0)}

# indicator -> (weight in the priority, explanation shown in the page)
FLAGS = {
    "kept_out": (3, "valid coordinates, but set aside (no physical plate)"),
    "contradicts": (3, "a coordinate contradicts the place named on the plate"),
    "conflict": (3, "own cross-check failed or the plate's estimate is in conflict"),
    "unverified": (2, "linked to a new plate that rests on one reading"),
    "low_conf": (2, "detection confidence low or medium"),
    "no_coords": (1, "plate found, but no valid coordinate read"),
    "text_link": (1, "linked to its plate only by text similarity"),
    "match_review": (1, "looks like a physical plate (visual match below the threshold): confirm or reject"),
    "error": (2, "the last model run failed"),
    "far_from_photo": (2, "a coordinate lies far from where the photo was taken (its GPS position)"),
}


# ---------------------------------------------------------------------------
# data
# ---------------------------------------------------------------------------

_REPAIR_DIGIT_RE = re.compile(r"\(\d→\d\)")      # one '(8→5)' per changed digit


def repair_hints(warnings: str | None) -> list[dict]:
    """Digit repair hints in a plate's warnings: 'cross-check' (parser) or 'estimate'
    (sightings), with the number of changed digits."""
    out = []
    for w in json.loads(warnings or "[]"):
        if w.startswith("repair: "):
            source = "cross-check"
        elif w.startswith(ESTIMATE_HINT):
            source = "estimate"
        else:
            continue
        out.append({"source": source, "digits": len(_REPAIR_DIGIT_RE.findall(w)), "text": w})
    return out


def _latest_extractions(conn) -> dict[int, sqlite3.Row]:
    return {r["image_id"]: r for r in conn.execute(
        "SELECT * FROM extraction e WHERE extraction_id = "
        "(SELECT max(extraction_id) FROM extraction x WHERE x.image_id = e.image_id)")}


def _far_from_photo(conn) -> set[int]:
    """plate_ids with a valid coordinate far from the GPS position of their photo."""
    pos = exif.photo_positions(conn)
    if not pos:
        return set()
    out = set()
    for c in conn.execute("SELECT plate_id, image_id, lat, lon FROM coordinate WHERE origin = 'plate' "
                          "AND valid = 1 AND lat IS NOT NULL AND plate_id IS NOT NULL"):
        if (p := pos.get(c["image_id"])) and \
                distance_m(c["lat"], c["lon"], p.lat, p.lon) > max(PHOTO_FAR_M, photo_limit_m(p.accuracy_m)):
            out.add(c["plate_id"])
    return out


def list_images(conn: sqlite3.Connection, reviewer: str | None = None) -> list[dict]:
    """One entry per downloaded image with the indicators of its latest model run."""
    latest = _latest_extractions(conn)
    far = _far_from_photo(conn)
    plates: dict[int, list] = {}
    for p in conn.execute(
            """SELECT p.*, r.origin AS rp_origin, r.est_status AS rp_status,
                      (SELECT count(*) FROM coordinate c WHERE c.plate_id = p.plate_id AND c.valid = 1) AS n_valid,
                      (SELECT count(*) FROM coordinate c WHERE c.plate_id = p.plate_id
                         AND c.place_check = 'contradicts') AS n_contradicts
               FROM plate p LEFT JOIN reference_point r USING (reference_point_id)"""):
        plates.setdefault(p["extraction_id"], []).append(p)
    matches: dict[int, list] = {}
    for m in conn.execute("""SELECT m.image_id, m.reference_point_id, m.inliers, m.verdict, r.name
                             FROM visual_match m JOIN reference_point r USING (reference_point_id)"""):
        matches.setdefault(m["image_id"], []).append(
            {"reference_point_id": m["reference_point_id"], "name": m["name"], "inliers": m["inliers"],
             "status": visual_match.status(m["verdict"], m["inliers"])})
    image_tags = tags.tags_by_image(conn)
    with_qr = {r[0] for r in conn.execute("SELECT DISTINCT image_id FROM qr_code")}
    # the physical plate a counting ground-truth row names: also for photos the model found
    # no plate in (a plate it missed, or the spot of a plate shown without it)
    named: dict[int, set] = {}
    for t in conn.execute("SELECT image_id, reference_point_id FROM v_ground_truth WHERE reference_point_id IS NOT NULL"):
        named.setdefault(t["image_id"], set()).add(t["reference_point_id"])
    truths: dict[int, list] = {}
    for t in conn.execute("SELECT image_id, reviewer FROM ground_truth"):
        truths.setdefault(t["image_id"], []).append(t["reviewer"])
    out, by_hash = [], {}
    for im in conn.execute(
            """SELECT i.image_id, i.source, i.file_name, i.width, i.height, i.sha256, i.local_path,
                      i.cache_code, l.author, l.log_date
               FROM image i LEFT JOIN log_entry l USING (log_id)
               WHERE i.downloaded = 1 ORDER BY i.image_id"""):
        ex = latest.get(im["image_id"])
        flags = set()
        ps = plates.get(ex["extraction_id"], []) if ex else []
        repairs = [h | {"plate_id": p["plate_id"]} for p in ps for h in repair_hints(p["warnings"])]
        for p in ps:
            if p["n_valid"] and p["reference_point_id"] is None:
                flags.add("kept_out")
            if p["n_contradicts"]:
                flags.add("contradicts")
            if p["cross_check"] == "mismatch" or p["rp_status"] == "conflict":   # not 'repaired'
                flags.add("conflict")
            if p["rp_origin"] == "discovered" and p["rp_status"] == "single":
                flags.add("unverified")
            if CONFIDENCE_RANK.get(p["detect_confidence"], 0) > 0:
                flags.add("low_conf")
            if not p["n_valid"]:
                flags.add("no_coords")
            if p["link_method"] == "text":
                flags.add("text_link")
            if p["plate_id"] in far:
                flags.add("far_from_photo")
        if ex and ex["status"] == "error":
            flags.add("error")
        ms = matches.get(im["image_id"], [])
        if any(m["status"] == "candidate" for m in ms):
            flags.add("match_review")
        seen_by_match = {m["reference_point_id"] for m in ms if m["status"] in ("accepted", "confirmed")}
        seen_by_match |= named.get(im["image_id"], set())
        reviewers = truths.get(im["image_id"], [])
        if im["sha256"] and (first := by_hash.get(im["sha256"])):
            # same file as an earlier image: fold into its entry
            first["duplicates"].append(im["image_id"])
            first["flags"] = sorted(set(first["flags"]) | flags, key=lambda f: -FLAGS[f][0])
            first["priority"] = sum(FLAGS[f][0] for f in first["flags"])
            first["truth_rows"] += len(reviewers)
            first["repairs"] += repairs
            first["pixel"] = min((c for c in [first["pixel"], *(p["pixel_class"] for p in ps)] if c),
                                 key=PIXEL_RANK.get, default=None)
            first["reviewed_by_me"] |= bool(reviewer) and reviewer in reviewers
            first["status"] = first["status"] or (ex["status"] if ex else None)
            first["physical"] = sorted(set(first["physical"]) | {p["reference_point_id"] for p in ps
                                                                  if p["reference_point_id"]} | seen_by_match)
            first["tags"] = sorted(set(first["tags"]) | set(image_tags.get(im["image_id"], [])), key=str.casefold)
            continue
        out.append({
            "image_id": im["image_id"], "source": im["source"], "file_name": im["file_name"],
            "folder": folder_of(im["local_path"], im["cache_code"]),
            "author": im["author"], "log_date": im["log_date"],
            "status": ex["status"] if ex else None, "plates": len(ps),
            "confidence": min((p["detect_confidence"] for p in ps if p["detect_confidence"]),
                              key=lambda c: -CONFIDENCE_RANK[c], default=None),
            "flags": sorted(flags, key=lambda f: -FLAGS[f][0]),
            "priority": sum(FLAGS[f][0] for f in flags),
            "truth_rows": len(reviewers),
            "reviewed_by_me": bool(reviewer) and reviewer in reviewers,
            "duplicates": [],
            "repairs": repairs,
            "pixel": min((p["pixel_class"] for p in ps if p["pixel_class"]), key=PIXEL_RANK.get, default=None),
            "physical": sorted({p["reference_point_id"] for p in ps if p["reference_point_id"]} | seen_by_match),
            "matches": ms,
            "tags": image_tags.get(im["image_id"], []),
            "qr": im["image_id"] in with_qr,
        })
        if im["sha256"]:
            by_hash[im["sha256"]] = out[-1]
    return out


def photo_positions_of_plate(conn, rp_id: int) -> list[dict]:
    """GPS positions of the photos of one physical plate (for the map), with how far each
    lies from the plate's estimate."""
    est = conn.execute("SELECT est_lat, est_lon FROM reference_point WHERE reference_point_id = ?",
                       (rp_id,)).fetchone()
    out = []
    for r in conn.execute(
            """SELECT DISTINCT c.image_id, c.lat, c.lon, c.parsed FROM coordinate c
               JOIN plate p ON p.image_id = c.image_id
               WHERE c.origin = 'exif' AND p.reference_point_id = ?""", (rp_id,)):
        info = json.loads(r["parsed"])
        d = distance_m(r["lat"], r["lon"], est["est_lat"], est["est_lon"]) if est and est["est_lat"] is not None else None
        out.append({"image_id": r["image_id"], "lat": r["lat"], "lon": r["lon"],
                    "accuracy_m": info.get("accuracy_m"), "taken_at": info.get("taken_at"),
                    "distance_m": round(d, 1) if d is not None else None})
    return out


def physical_plates(conn) -> dict[int, dict]:
    """Reference points by id, for grouping the list."""
    return {r["reference_point_id"]: dict(r) for r in conn.execute(
        "SELECT reference_point_id, name, origin, est_status, photos FROM reference_point")}


RP_EDITABLE = ("name", "official_name", "city", "operator", "status", "notes",
               "official_lat", "official_lon", "official_system", "official_source", "official_text")
# UTM with the zone number only, as agencies often publish it: "32 675740,70 5405454,80",
# "UTM32 675740.7 5405454.8" (the plate parser wants a band letter or labels)
_SEP = r"(?:[ \t]*[,;/][ \t]*|[ \t]+)"
_BARE_UTM_RE = re.compile(rf"^[ \t]*(?:UTM[ \t]*)?(\d{{1,2}}){_SEP}(\d[\d.,]*\d)(?:[ \t]*(?:E|O|Ost|East))?{_SEP}"
                          rf"(\d[\d.,]*\d)(?:[ \t]*(?:N|Nord|North))?[ \t]*$", re.I)


def official_position(text: str, system: str | None = None) -> dict:
    """Official coordinates as published (UTM, degrees and minutes, …) converted to decimal
    degrees with the plate parser; ValueError if the text holds no single position."""
    text = (text or "").strip()
    if not text:
        raise ValueError("no coordinates given")
    pc = parse_plate_text(text, system).best
    if pc is None and (m := _BARE_UTM_RE.match(text)):
        pc = make_utm(m[1], None, m[2], m[3], system, text)
        if not pc.valid:
            raise ValueError("UTM: " + "; ".join(pc.errors))
    if pc is None or not pc.valid:
        raise ValueError("not understood: e.g. 32U 675740,70 5405454,80 or 48° 46,6352' N 11° 23,5294' E")
    return {"format": pc.format, "lat": pc.lat, "lon": pc.lon, "epsg": pc.epsg, "warnings": pc.warnings}
RP_STATUS = ("active", "damaged", "removed", "unknown")
_EDITED_RE = re.compile(r"\n*\(edited by [^\n]*\)\s*$")


def reference_point(conn, rp_id: int) -> dict:
    row = conn.execute("SELECT * FROM reference_point WHERE reference_point_id = ?", (rp_id,)).fetchone()
    if not row:
        raise KeyError(rp_id)
    return dict(row)


def reference_point_detail(conn, rp_id: int) -> dict:
    """A physical plate for its dialog: the row, its templates and visual-match counts."""
    out = reference_point(conn, rp_id)
    out["templates"] = [dict(t) | {"box": json.loads(t["box"])} for t in conn.execute(
        """SELECT t.*, i.width AS image_width, i.height AS image_height FROM match_template t
           JOIN image i ON i.image_id = t.image_id WHERE t.reference_point_id = ? ORDER BY t.template_id""", (rp_id,))]
    counts = {"accepted": 0, "confirmed": 0, "candidate": 0, "rejected": 0}
    for m in conn.execute("SELECT verdict, inliers FROM visual_match WHERE reference_point_id = ?", (rp_id,)):
        counts[visual_match.status(m["verdict"], m["inliers"])] += 1
    out["matches"] = counts
    out["qr_codes"] = qr.codes_by_reference_point(conn).get(rp_id, [])
    return out


def _checked_values(old: dict, body: dict) -> dict:
    """The editable fields of `body`, cleaned and checked against the plate as it is (`old`)."""
    v = {k: (body[k].strip() if isinstance(body[k], str) else body[k]) or None
         for k in RP_EDITABLE if k in body}
    if v.get("official_text"):                   # as published: decides the decimal values
        system = v.get("official_system") if "official_system" in v else old.get("official_system")
        pos = official_position(v["official_text"], system)
        v["official_lat"], v["official_lon"] = pos["lat"], pos["lon"]
    for k in ("official_lat", "official_lon"):
        if v.get(k) is not None:
            try:
                v[k] = float(str(v[k]).replace(",", "."))
            except ValueError:
                raise ValueError(f"{k.replace('_', ' ')}: not a number") from None
    new = old | v
    if not new["name"]:
        raise ValueError("the name is missing")
    if new["origin"] == "discovered" and new["name"] != old["name"] and generated_name(new["name"], new["city"]):
        raise ValueError(f'"{new["name"]}" looks like a generated name and would be replaced at the next '
                         "regroup: choose another one")
    if new["status"] not in (None, *RP_STATUS):
        raise ValueError(f"status: one of {', '.join(RP_STATUS)}")
    lat, lon = new["official_lat"], new["official_lon"]
    if (lat is None) != (lon is None):
        raise ValueError("official coordinates: give both latitude and longitude")
    if lat is not None:
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise ValueError("official coordinates: latitude -90…90, longitude -180…180 (decimal degrees)")
        if not new["official_source"]:
            raise ValueError("official coordinates need their source (URL or document)")
    return v


def create_reference_point(conn, body: dict) -> dict:
    """A new physical plate by hand (review page), e.g. for a plate only recognised by visual
    matching: discovered, no position until readings or official coordinates give one.
    "created by" in its notes keeps it through regroups without readings."""
    reviewer = (body.get("reviewer") or "").strip()
    if not reviewer:
        raise ValueError("reviewer name missing")
    blank = {k: None for k in RP_EDITABLE} | {"origin": "discovered", "name": ""}
    v = _checked_values(blank, body)
    stamp = f"(created by {reviewer}, {datetime.now(timezone.utc):%Y-%m-%d})"
    v["notes"] = f"{v['notes']}\n{stamp}" if v.get("notes") else stamp
    try:
        with conn:
            rp_id = conn.execute(
                f"INSERT INTO reference_point (origin, {', '.join(v)}) VALUES ('discovered', {', '.join('?' * len(v))})",
                tuple(v.values())).lastrowid
    except sqlite3.IntegrityError:
        raise ValueError(f'another physical plate is already named "{v["name"]}"') from None
    return reference_point(conn, rp_id)


def update_reference_point(conn, rp_id: int, body: dict) -> dict:
    """Change a physical plate by hand (review page). A name set here is kept by every
    regroup, unless it looks generated ('Dresden (3)', 'unlisted …'): such a name is refused.
    Official coordinates need a source. The reviewer and date are noted in `notes`."""
    reviewer = (body.get("reviewer") or "").strip()
    if not reviewer:
        raise ValueError("reviewer name missing")
    old = reference_point(conn, rp_id)
    v = _checked_values(old, body)
    new = old | v
    notes = _EDITED_RE.sub("", new["notes"] or "")
    stamp = f"(edited by {reviewer}, {datetime.now(timezone.utc):%Y-%m-%d})"
    v["notes"] = f"{notes}\n{stamp}" if notes else stamp
    try:
        with conn:
            conn.execute(f"UPDATE reference_point SET {', '.join(f'{k} = ?' for k in v)} "
                         "WHERE reference_point_id = ?", (*v.values(), rp_id))
    except sqlite3.IntegrityError:
        raise ValueError(f'another physical plate is already named "{new["name"]}"') from None
    return reference_point(conn, rp_id)


def set_rotation(conn, image_id: int, rotation) -> int:
    """Turn for viewing (degrees clockwise), for the image and all copies of its file."""
    rotation = int(rotation) % 360
    if rotation not in (0, 90, 180, 270):
        raise ValueError("rotation must be 0, 90, 180 or 270")
    n = conn.execute("""UPDATE image SET rotation = ? WHERE image_id = ? OR (sha256 IS NOT NULL AND sha256 =
                            (SELECT sha256 FROM image WHERE image_id = ?))""", (rotation, image_id, image_id)).rowcount
    if not n:
        raise KeyError(image_id)
    conn.commit()
    return rotation


def _boxes(raw: dict) -> list[tuple[list, list]]:
    """(box_px, corners_px) per plate as sent to the reader (first crop per plate)."""
    seen, out = set(), []
    for r in raw.get("read", []) or []:
        key = json.dumps([r.get("box_px"), r.get("corners_px")])
        if key not in seen:
            seen.add(key)
            out.append((r.get("box_px"), r.get("corners_px")))
    return out


def image_detail(conn: sqlite3.Connection, image_id: int) -> dict:
    im = conn.execute(
        """SELECT i.image_id, i.source, i.file_name, i.url, i.width, i.height, i.local_path,
                  i.cache_code, i.rotation, l.author, l.log_date, l.log_type, l.text AS log_text
           FROM image i LEFT JOIN log_entry l USING (log_id) WHERE i.image_id = ?""", (image_id,)).fetchone()
    if im is None:
        raise KeyError(image_id)
    same = [r[0] for r in conn.execute(
        "SELECT image_id FROM image WHERE image_id = ? OR (sha256 IS NOT NULL AND sha256 = "
        "(SELECT sha256 FROM image WHERE image_id = ?)) ORDER BY image_id", (image_id, image_id))]
    marks = ",".join("?" * len(same))
    rps = {r["reference_point_id"]: dict(r) for r in conn.execute(
        "SELECT reference_point_id, name, origin, est_status, est_lat, est_lon FROM reference_point")}
    scores = {(s.extraction_id, s.plate_id): s for i in same for s in evaluate(conn, image_id=i)}
    extractions = []
    for ex in conn.execute(f"SELECT * FROM extraction WHERE image_id IN ({marks}) ORDER BY extraction_id DESC",
                           same):
        raw = json.loads(ex["raw_output"] or "{}")
        boxes = _boxes(raw)
        plates = conn.execute("SELECT * FROM plate WHERE extraction_id = ? ORDER BY plate_id",
                              (ex["extraction_id"],)).fetchall()
        order = {p["plate_id"]: k for k, p in enumerate(reading_order(plates), start=1)}
        plate_list = []
        for i, p in enumerate(plates):
            corners = json.loads(p["polygon"]) if p["polygon"] else None
            box = next((b for b, c in boxes if c == corners), None) or (boxes[i][0] if i < len(boxes) else None)
            s = scores.get((ex["extraction_id"], p["plate_id"]))
            plate_list.append({
                "plate_id": p["plate_id"], "order_no": order.get(p["plate_id"]), "corners": corners,
                "box": box, "detect_confidence": p["detect_confidence"], "preview_text": p["preview_text"],
                "plate_text": p["plate_text"], "crop_method": p["crop_method"],
                "reading_status": p["reading_status"], "cross_check": p["cross_check"],
                "warnings": json.loads(p["warnings"]) if p["warnings"] else [],
                "link_method": p["link_method"], "group_check": p["group_check"],
                "pixel_class": p["pixel_class"],
                "pixel_quality": json.loads(p["pixel_quality"]) if p["pixel_quality"] else None,
                "reference_point": rps.get(p["reference_point_id"]),
                "score": asdict(s) if s else None,
                "coordinates": [dict(c) for c in conn.execute(
                    """SELECT coordinate_id, format, source_text, lat, lon, valid, parse_error,
                              cross_check_m, estimate_m, place_check, place_note
                       FROM coordinate WHERE plate_id = ? ORDER BY coordinate_id""", (p["plate_id"],))],
            })
        missed = [asdict(s) for (eid, pid), s in scores.items() if eid == ex["extraction_id"] and pid is None]
        extractions.append({
            "extraction_id": ex["extraction_id"], "image_id": ex["image_id"],
            "model": ex["model"], "algo_version": ex["algo_version"],
            "extracted_at": ex["extracted_at"], "status": ex["status"], "error": ex["error"],
            "duration_s": round(ex["duration_ms"] / 1000) if ex["duration_ms"] else None,
            "plates": plate_list, "not_detected": missed,
        })
    counting = {r[0] for r in conn.execute("SELECT truth_id FROM v_ground_truth WHERE image_id = ?", (image_id,))}
    truth = [dict(t) | {"counts": t["truth_id"] in counting,
                        "region": json.loads(t["region"]) if t["region"] else None}
             for t in conn.execute(f"SELECT * FROM ground_truth WHERE image_id IN ({marks}) "
                                   "ORDER BY plate_no, reviewed_at", same)]
    templates = {r["template_id"]: dict(r) | {"box": json.loads(r["box"])} for r in conn.execute(
        """SELECT t.*, r.name AS plate, i.width AS image_width, i.height AS image_height
           FROM match_template t JOIN reference_point r USING (reference_point_id)
           JOIN image i ON i.image_id = t.image_id""")}
    vmatches = [dict(m) | {"quad": json.loads(m["quad"]) if m["quad"] else None,
                           "pairs": json.loads(m["pairs"]) if m["pairs"] else [],
                           "status": visual_match.status(m["verdict"], m["inliers"]),
                           "template": templates.get(m["template_id"]),
                           "plate": rps.get(m["reference_point_id"])}
                for m in conn.execute(f"SELECT * FROM visual_match WHERE image_id IN ({marks}) "
                                      "ORDER BY inliers DESC", same)]
    by_reviewer = {}
    for t in truth:
        by_reviewer.setdefault(t["reviewer"], []).append(t)
    checks = {who: numbering(rows) for who, rows in by_reviewer.items()}
    image = {k: im[k] for k in im.keys() if k != "local_path"}
    image["folder"] = folder_of(im["local_path"], im["cache_code"])
    image["tags"] = sorted({t for i in same for t in tags.tags_by_image(conn).get(i, [])}, key=str.casefold)
    image["qr_codes"] = qr.codes_of_image(conn, image_id)
    on_plate = qr.plate_codes(conn, same)
    for ex in extractions:
        for p in ex["plates"]:
            p["qr_codes"] = on_plate.get(p["plate_id"], [])
    # where the plates in the photo are: physical plates of its readings and accepted visual matches
    shown = {p["reference_point"]["reference_point_id"] for ex in extractions for p in ex["plates"] if p["reference_point"]}
    shown |= {m["reference_point_id"] for m in vmatches if m["status"] in ("accepted", "confirmed")}
    image["plate_locations"] = sorted(
        ({"reference_point_id": r, "name": rps[r]["name"], "lat": rps[r]["est_lat"], "lon": rps[r]["est_lon"],
          "est_status": rps[r]["est_status"]} for r in shown if r in rps and rps[r]["est_lat"] is not None),
        key=lambda x: x["name"])
    photo = exif.photo_positions_of(conn, image_id)
    image["photo_position"] = asdict(photo) if photo else None
    if photo:                     # how far the phone was off at each physical plate in the photo
        image["photo_position"]["plates"] = [
            {"name": r["name"], "distance_m": round(distance_m(photo.lat, photo.lon, r["est_lat"], r["est_lon"]), 1),
             "est_status": r["est_status"]}
            for r in conn.execute(
                """SELECT DISTINCT r.reference_point_id, r.name, r.est_lat, r.est_lon, r.est_status
                   FROM plate p JOIN reference_point r USING (reference_point_id)
                   WHERE p.image_id = ? AND r.est_lat IS NOT NULL""", (image_id,))]
        for ex in extractions:
            for p in ex["plates"]:
                for c in p["coordinates"]:
                    if c["valid"] and c["lat"] is not None:
                        c["photo_m"] = round(distance_m(c["lat"], c["lon"], photo.lat, photo.lon))
    return {"image": image, "extractions": extractions,
            "truth": truth, "duplicates": [i for i in same if i != image_id],
            "visual_matches": vmatches, "match_accept": visual_match.MATCH_ACCEPT,
            "templates": [t for t in templates.values() if t["image_id"] in same],
            "numbering": {who: {"issues": c["issues"], "changes": [[t, a, b] for t, (a, b) in c["changes"].items()]}
                          for who, c in checks.items()}}


def renumber_image(conn, body: dict) -> list:
    reviewer = (body.get("reviewer") or "").strip()
    if not reviewer:
        raise ValueError("reviewer name missing")
    image_id = int(body["image_id"])
    same = [r[0] for r in conn.execute(
        "SELECT image_id FROM image WHERE image_id = ? OR (sha256 IS NOT NULL AND sha256 = "
        "(SELECT sha256 FROM image WHERE image_id = ?))", (image_id, image_id))]
    return [[t, a, b] for t, (a, b) in renumber(conn, same, reviewer).items()]


def parse_preview(text: str, names: str = "", lat: float | None = None, lon: float | None = None) -> dict:
    """What the parser makes of a reviewer's text, and the place check with the printed names.
    Decided as for the stored row (truth.py): a coordinate with '?' is partly legible, not
    an error and no position (the parser alone would drop the '?' and take the rest)."""
    r = parse_plate_text(text or "")
    # a '?' in a coordinate makes the parser's own cross-check and repair meaningless
    unknown = any(unknown_chars(c.source_text) for c in r.coordinates)
    best = exact_position(text)
    out = {"coordinates": [{"format": c.format, "source_text": c.source_text, "lat": c.lat, "lon": c.lon,
                            "valid": c.valid, "errors": c.errors, "partly": bool(unknown_chars(c.source_text))}
                           for c in r.coordinates],
           "cross_check": None if unknown else r.cross_check, "cross_check_m": None if unknown else r.cross_check_m,
           "place": None, "partly": None, "repair": None, "position": None}
    if best:
        out["position"] = {"format": best.format, "lat": best.lat, "lon": best.lon}
    if unknown and (pc := partial_cross_check(text)):
        # the legible coordinate against the range of the partly legible one
        _, fmt, dist, allowed = pc
        out["cross_check"], out["cross_check_m"] = ("ok" if dist <= allowed else "mismatch"), dist
        out["cross_check_partly"] = fmt
    if r.repair and not unknown:                    # digit repair hint (repair.py)
        fmt, rep = r.repair
        out["repair"] = {"text": rep.describe(fmt), "lat": rep.lat, "lon": rep.lon, "distance_m": rep.distance_m}
    if not best and (box := bounds(text)):
        # partly legible: the range the true position can lie in
        out["partly"] = {"unknown": unknown_chars(text), "lat": [box[0], box[1]], "lon": [box[2], box[3]],
                         "size_m": round(max(distance_m(box[0], box[2], box[1], box[2]),
                                             distance_m(box[0], box[2], box[0], box[3])))}
        if out["partly"]["size_m"] <= PLACE_RANGE_MAX_M:   # the centre of a huge range says nothing
            lat, lon = (box[0] + box[1]) / 2, (box[2] + box[3]) / 2
    lat, lon = (best.lat, best.lon) if best else (lat, lon)
    if lat is not None and names and (g := _gazetteer()):
        check = g.check(lat, lon, names.replace(";", "\n"))
        out["place"] = {"result": check.result, "note": check.note} if check else \
            {"result": "none", "note": "no place or state recognized"}
    return out


_gaz = {}


def _gazetteer():
    if "g" not in _gaz:
        _gaz["g"] = places.Gazetteer.load(places.GEO_DIR)
    return _gaz["g"]


def reference_points(conn) -> list[dict]:
    """All physical plates (a discovered one without readings is removed by the regroup,
    unless it has ground truth, templates, matches or was edited or made by hand)."""
    return [dict(r) for r in conn.execute(
        """SELECT reference_point_id, name, city, state, origin, est_status, photos FROM reference_point
           ORDER BY origin DESC, name""")]


def _truth_fields(body: dict) -> dict:
    fields = {}
    for k in ("plate_no", "reference_point_id"):
        if k in body:
            fields[k] = None if body[k] in (None, "") else int(body[k])
    for k in ("has_plate", "coordinates_printed"):
        if k in body:
            fields[k] = None if body[k] in (None, "") else bool(body[k])
    for k in ("basis", "legible", "text", "printed_names", "place", "notes"):
        if k in body:
            fields[k] = (body[k] or "").strip() or None
    if fields.get("has_plate") is False:
        fields["coordinates_printed"], fields["legible"] = None, None     # not applicable
    elif "coordinates_printed" in fields:
        if fields["coordinates_printed"] is False:
            fields["legible"] = None
        elif fields["coordinates_printed"] is None:
            fields["legible"] = "no"                 # can't tell whether printed: not legible
        elif not fields.get("legible"):
            raise ValueError("coordinates printed: say whether they are legible")
    if "region" in body:
        fields["region"] = body["region"] or None
    return fields


def save_truth(conn, body: dict) -> int:
    """Add or change a row; if it sets or clears a physical plate, the sightings are regrouped
    (the row links its reading to that plate, see sightings.py)."""
    reviewer = (body.get("reviewer") or "").strip()
    if not reviewer:
        raise ValueError("reviewer name missing")
    fields = _truth_fields(body)
    if body.get("truth_id"):
        tid = int(body["truth_id"])
        old = conn.execute("SELECT reference_point_id, plate_no, region FROM ground_truth WHERE truth_id = ?",
                           (tid,)).fetchone()
        update_truth(conn, tid, reviewer, **fields)
        if old and (old["reference_point_id"] or fields.get("reference_point_id")):
            update_groups(conn)
        return tid
    tid = add_truth(conn, int(body["image_id"]), reviewer, reviewer_kind="human", **fields)
    if fields.get("reference_point_id"):
        update_groups(conn)
    return tid


def remove_truth(conn, truth_id: int, reviewer: str) -> None:
    row = conn.execute("SELECT reference_point_id FROM ground_truth WHERE truth_id = ?", (truth_id,)).fetchone()
    delete_truth(conn, truth_id, reviewer)
    if row and row["reference_point_id"]:
        update_groups(conn)


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

def add_template(conn, body: dict, matcher) -> dict:
    """A template drawn on the review page; the photos are searched for its plate at once."""
    who = (body.get("reviewer") or "").strip()
    if not who:
        raise ValueError("reviewer name missing")
    rp_id = int(body["reference_point_id"])
    tid = visual_match.add_template(conn, rp_id, int(body["image_id"]), [float(v) for v in body["box"]],
                                    (body.get("name") or "").strip(), who)
    return {"template_id": tid, "job": matcher.start(rp_id, reference_point(conn, rp_id)["name"])}


def _ui_file(name: str) -> bytes | None:
    if not re.fullmatch(r"[\w.-]+", name):
        return None
    f = resources.files(__package__).joinpath("truth_ui", name)
    return f.read_bytes() if f.is_file() else None


def _warm(db: Path) -> None:
    """Background thread at start: fill the regroup caches, so the first save is fast too."""
    started = time.perf_counter()
    try:
        conn = connect(db)
        try:
            warm_caches(conn)
        finally:
            conn.close()
    except Exception as e:                       # only a speed-up: the server works without it
        print(f"cache warm-up failed: {e}")
        return
    print(f"caches ready ({time.perf_counter() - started:.1f} s): saving a row takes well under a second")


class MatchJob:
    """One visual-matching run at a time, in a background thread (minutes for all photos):
    plan and store under the server's lock, the image work without it."""

    def __init__(self, db: Path, lock: threading.Lock):
        self.db, self.lock = db, lock
        self.state = {"running": False, "done": 0, "total": 0, "plate": None, "result": None, "error": None}

    def start(self, rp_id: int, name: str) -> dict:
        if self.state["running"]:
            raise PermissionError(f"matching for {self.state['plate']} is still running")
        self.state = {"running": True, "done": 0, "total": 0, "plate": name, "result": None, "error": None}
        threading.Thread(target=self._run, args=(rp_id,), daemon=True).start()
        return self.state

    def _progress(self, n, total):
        self.state["done"], self.state["total"] = n, total

    def _run(self, rp_id):
        try:
            with self.lock:
                conn = connect(self.db)
                try:
                    job = visual_match.plan(conn, {rp_id})
                finally:
                    conn.close()
            found = visual_match.compute(job, self._progress)
            with self.lock:
                conn = connect(self.db)
                try:
                    self.state["result"] = visual_match.store(conn, job, found)
                finally:
                    conn.close()
        except Exception as e:                   # shown in the page
            self.state["error"] = str(e)
        finally:
            self.state["running"] = False


# formats browsers cannot show (phone photos): served as JPEG, upright like vlm.load_image,
# so the stored plate coordinates fit
BROWSER_UNREADABLE = {".heic", ".heif"}


@functools.lru_cache(maxsize=16)
def _as_jpeg(path: str, mtime: float) -> bytes:
    buf = io.BytesIO()
    load_image(path).save(buf, "JPEG", quality=92)
    return buf.getvalue()


def make_handler(db: Path):
    lock = threading.Lock()          # one writer at a time; SQLite connection per request
    matcher = MatchJob(db, lock)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):  # quiet
            pass

        def _send(self, status, body: bytes, ctype: str, headers: dict | None = None):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, data, status=HTTPStatus.OK):
            self._send(status, json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json")

        def _error(self, status, message):
            self._json({"error": message}, status)

        def _body(self) -> dict:
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(n) or b"{}")

        def _run(self, fn):
            try:
                with lock:
                    conn = connect(db)
                    try:
                        return fn(conn)
                    finally:
                        conn.close()
            except KeyError as e:
                self._error(HTTPStatus.NOT_FOUND, f"not found: {e}")
            except PermissionError as e:
                self._error(HTTPStatus.FORBIDDEN, str(e))
            except (ValueError, TypeError, json.JSONDecodeError) as e:
                self._error(HTTPStatus.BAD_REQUEST, str(e))
            except sqlite3.OperationalError as e:
                if "locked" not in str(e):
                    raise
                self._error(HTTPStatus.CONFLICT, "the database is busy (is extract-plates running?): try again in a moment")

        def do_GET(self):
            url = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(url.query).items()}
            path = url.path
            if path in ("/", "/index.html"):
                path = "/ui/index.html"
            if path.startswith("/ui/"):
                body = _ui_file(path[4:])
                if body is None:
                    return self._error(HTTPStatus.NOT_FOUND, "no such file")
                ctype = mimetypes.guess_type(path)[0] or "application/octet-stream"
                return self._send(HTTPStatus.OK, body, ctype + ("; charset=utf-8" if ctype.startswith("text") or ctype.endswith("javascript") else ""))
            if path == "/api/images":
                return self._run(lambda c: self._json({"images": list_images(c, q.get("reviewer")),
                                                       "physical": physical_plates(c), "tags": tags.all_tags(c),
                                                       "flags": {k: v[1] for k, v in FLAGS.items()}}))
            if path == "/api/official-position":
                try:
                    return self._json(official_position(q.get("text", ""), q.get("system") or None))
                except ValueError as e:
                    return self._error(HTTPStatus.BAD_REQUEST, str(e))
            if path == "/api/status":
                return self._json({"code_changed": code_changes()})
            if path == "/api/reference-points":
                return self._run(lambda c: self._json(reference_points(c)))
            if path == "/api/map":
                return self._run(lambda c: self._json({"plates": export.results(c)}))
            if m := re.fullmatch(r"/api/map/(\d+)/readings", path):
                return self._run(lambda c: self._json(export.readings(c, int(m[1]))))
            if m := re.fullmatch(r"/api/map/(\d+)/photos", path):
                return self._run(lambda c: self._json(photo_positions_of_plate(c, int(m[1]))))
            if path == "/api/match-run":
                return self._json(matcher.state)
            if m := re.fullmatch(r"/api/export\.(csv|gpx)", path):
                return self._run(lambda c: self._download(c, m[1], q.get("status"), q.get("folder") or None))
            if m := re.fullmatch(r"/api/reference-points/(\d+)", path):
                return self._run(lambda c: self._json(reference_point_detail(c, int(m[1]))))
            if m := re.fullmatch(r"/api/images/(\d+)", path):
                return self._run(lambda c: self._json(image_detail(c, int(m[1]))))
            if m := re.fullmatch(r"/api/images/(\d+)/file", path):
                return self._run(lambda c: self._image_file(c, int(m[1])))
            self._error(HTTPStatus.NOT_FOUND, "unknown path")

        def _download(self, conn, kind, statuses, folder=None):
            rows = export.results(conn, statuses.split(",") if statuses else None, folder)
            body = (export.to_csv(rows) if kind == "csv" else export.to_gpx(rows)).encode("utf-8")
            ctype = "text/csv; charset=utf-8" if kind == "csv" else "application/gpx+xml"
            self._send(HTTPStatus.OK, body, ctype, {"Content-Disposition": f'attachment; filename="plates.{kind}"'})

        def _image_file(self, conn, image_id):
            row = conn.execute("SELECT local_path FROM image WHERE image_id = ?", (image_id,)).fetchone()
            if not row or not row["local_path"] or not Path(row["local_path"]).is_file():
                raise KeyError(image_id)
            p = Path(row["local_path"])
            if p.suffix.lower() in BROWSER_UNREADABLE:
                return self._send(HTTPStatus.OK, _as_jpeg(str(p), p.stat().st_mtime), "image/jpeg")
            self._send(HTTPStatus.OK, p.read_bytes(), mimetypes.guess_type(p.name)[0] or "image/jpeg")

        def do_POST(self):
            path = urlparse(self.path).path
            if path == "/api/truth":
                return self._run(lambda c: self._json({"truth_id": save_truth(c, self._body())}))
            if m := re.fullmatch(r"/api/reference-points/(\d+)", path):
                return self._run(lambda c: self._json(update_reference_point(c, int(m[1]), self._body())))
            if path == "/api/reference-points":
                return self._run(lambda c: self._json(create_reference_point(c, self._body())))
            if path == "/api/regroup":
                return self._run(lambda c: self._json(regroup(c)))
            if path == "/api/visual-matches":
                b = self._body()
                return self._run(lambda c: (visual_match.set_verdict(c, int(b["image_id"]), int(b["reference_point_id"]),
                                                                     b.get("verdict") or None, (b.get("reviewer") or "").strip()),
                                            self._json({"ok": True})))
            if path == "/api/match-templates":
                return self._run(lambda c: self._json(add_template(c, self._body(), matcher)))
            if path == "/api/match-run":
                b = self._body()
                return self._run(lambda c: self._json(matcher.start(int(b["reference_point_id"]),
                                                                    reference_point(c, int(b["reference_point_id"]))["name"])))
            if m := re.fullmatch(r"/api/images/(\d+)/rotation", path):
                b = self._body()
                return self._run(lambda c: self._json({"rotation": set_rotation(c, int(m[1]), b.get("rotation"))}))
            if m := re.fullmatch(r"/api/images/(\d+)/tags", path):
                b = self._body()
                return self._run(lambda c: self._json({"tag": tags.add(c, int(m[1]), b.get("tag", ""), b.get("reviewer"))}))
            if path == "/api/renumber":
                return self._run(lambda c: self._json({"changes": renumber_image(c, self._body())}))
            if path == "/api/parse":
                b = self._body()
                return self._json(parse_preview(b.get("text", ""), b.get("names", ""), b.get("lat"), b.get("lon")))
            self._error(HTTPStatus.NOT_FOUND, "unknown path")

        def do_DELETE(self):
            url = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(url.query).items()}
            if m := re.fullmatch(r"/api/truth/(\d+)", url.path):
                return self._run(lambda c: (remove_truth(c, int(m[1]), q.get("reviewer", "")),
                                            self._json({"deleted": int(m[1])})))
            if m := re.fullmatch(r"/api/images/(\d+)/tags", url.path):
                return self._run(lambda c: (tags.remove(c, int(m[1]), q.get("tag", "")), self._json({"ok": True})))
            if m := re.fullmatch(r"/api/match-templates/(\d+)", url.path):
                if not q.get("reviewer", "").strip():
                    return self._error(HTTPStatus.BAD_REQUEST, "reviewer name missing")
                return self._run(lambda c: (visual_match.delete_template(c, int(m[1])),
                                            self._json({"deleted": int(m[1])})))
            self._error(HTTPStatus.NOT_FOUND, "unknown path")

    return Handler


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", type=Path, default=DEFAULT_DB)
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args(argv)
    connect(args.db).close()                     # migrate before serving
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(args.db))
    url = f"http://127.0.0.1:{args.port}/"
    print(f"ground-truth tool at {url}  (Ctrl+C to stop)")
    threading.Thread(target=_warm, args=(args.db,), daemon=True).start()
    if not args.no_browser:
        threading.Timer(0.5, webbrowser.open, (url,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
