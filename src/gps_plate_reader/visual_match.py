"""Visual matching: find a physical plate in photos by its look, not by its text.

    uv run match-plates template add --plate Rostock --image 15 --box 300 350 1400 1300 --name socket
    uv run match-plates template list
    uv run match-plates run [--plate Rostock] [--ids 25 56]    # ~3 min for all photos (CPU)
    uv run match-plates list [--plate Rostock] [--all]

For plates the model cannot read, e.g. the Rostock socket whose disc with the coordinates is
gone: dozens of visitors photographed the empty recess. A template is a cut-out of one photo
(table match_template); every photo is searched for it:

1. SIFT keypoints and descriptors on the grey image (photo scaled to PHOTO_PX, template to
   TEMPLATE_PX): blob-like spots at any scale and rotation, each described by a histogram of
   its gradient directions (128 values).
2. Every template descriptor takes its two nearest photo descriptors; Lowe's ratio test keeps
   it only if the nearest is clearly closer (RATIO) - unique spots, not repeated texture.
3. RANSAC homography: the largest set of these matches that one perspective mapping of the
   template plane explains (RANSAC_PX tolerance). Its size, `inliers`, is the score.
4. The mapping must look like a real view of the template (outline convex, not tiny, no
   side squeezed to a sliver), otherwise the match is dropped.

A photo with MATCH_ACCEPT+ inliers counts as a photo of the plate; MATCH_STORE+ is kept as a
candidate for review (review page: confirm / reject; a verdict survives later runs). The best
template per photo and plate is stored with its outline in the photo and a sample of matched
point pairs, which the review page draws. Matches add photos, never coordinates.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import cv2
import numpy as np

from .db import DEFAULT_DB, connect
from .vlm import load_image

ALGO_VERSION = "sift-ransac-1"
PHOTO_PX = 1400          # long side of the photo for feature detection
TEMPLATE_PX = 1000       # long side of the template
FEATURES = 4000          # SIFT keypoints per image at most
RATIO = 0.75             # Lowe's ratio test
RANSAC_PX = 8.0          # reprojection tolerance (scaled photo pixels)
MATCH_STORE = 15         # inliers to keep a candidate
MATCH_ACCEPT = 40        # inliers to count without review (images 1-470: no false match above 34)
PAIRS_KEPT = 40          # inlier pairs stored for the review page
MIN_AREA = 0.0005        # outline area / photo area
MIN_SIDE_RATIO = 0.12    # shortest / longest side of the outline


@dataclass
class Match:
    image_id: int
    reference_point_id: int
    template_id: int
    inliers: int
    matches: int
    quad: list            # template outline in photo pixels
    pairs: list = field(default_factory=list)


def status(verdict: str | None, inliers: int) -> str:
    """confirmed / rejected (reviewer), else accepted / candidate (score)."""
    return verdict or ("accepted" if inliers >= MATCH_ACCEPT else "candidate")


# SQL for "counts as a photo of the plate"
COUNTS_SQL = f"(verdict = 'confirmed' OR (verdict IS NULL AND inliers >= {MATCH_ACCEPT}))"


# ---------------------------------------------------------------------------
# features and matching
# ---------------------------------------------------------------------------

_sift = None


def _detector():
    global _sift
    if _sift is None:
        _sift = cv2.SIFT_create(nfeatures=FEATURES)
    return _sift


def _grey(path: str | Path, box=None, max_px: int = PHOTO_PX) -> tuple[np.ndarray, float]:
    """Upright grey image (EXIF orientation applied, as all stored pixel coordinates),
    optionally cut to box, scaled to max_px; returns the image and the scale."""
    im = load_image(path)
    if box:
        im = im.crop(tuple(int(round(v)) for v in box))
    a = cv2.cvtColor(np.asarray(im), cv2.COLOR_RGB2GRAY)
    s = min(1.0, max_px / max(a.shape))
    if s < 1:
        a = cv2.resize(a, None, fx=s, fy=s, interpolation=cv2.INTER_AREA)
    return a, s


def features(a: np.ndarray):
    kp, des = _detector().detectAndCompute(a, None)
    return np.float32([k.pt for k in kp]).reshape(-1, 2), des


def _plausible(quad: np.ndarray, photo_area: float) -> bool:
    if not cv2.isContourConvex(quad.astype(np.float32).reshape(-1, 1, 2)):
        return False
    if cv2.contourArea(quad.astype(np.float32)) < MIN_AREA * photo_area:
        return False
    sides = [np.linalg.norm(quad[i] - quad[(i + 1) % 4]) for i in range(4)]
    return min(sides) >= MIN_SIDE_RATIO * max(sides)


def match_one(tpl: dict, photo_pts, photo_des, photo_scale: float, photo_shape) -> tuple[int, int, list, list] | None:
    """Template (prepared by _template) against one photo: (inliers, ratio matches, outline
    in photo pixels, inlier pairs), or None."""
    if photo_des is None or tpl["des"] is None or len(photo_pts) < 10:
        return None
    knn = cv2.BFMatcher().knnMatch(tpl["des"], photo_des, k=2)
    good = [p[0] for p in knn if len(p) == 2 and p[0].distance < RATIO * p[1].distance]
    if len(good) < 8:
        return None
    src = tpl["pts"][[m.queryIdx for m in good]]
    dst = photo_pts[[m.trainIdx for m in good]]
    H, mask = cv2.findHomography(src, dst, cv2.RANSAC, RANSAC_PX)
    if H is None:
        return None
    inl = mask.ravel().astype(bool)
    h, w = tpl["shape"]
    corners = np.float32([[0, 0], [w, 0], [w, h], [0, h]]).reshape(-1, 1, 2)
    quad = cv2.perspectiveTransform(corners, H).reshape(-1, 2)
    if not _plausible(quad, photo_shape[0] * photo_shape[1]):
        return None
    x0, y0 = tpl["box"][:2]
    ts = tpl["scale"]
    pairs = [[round(float(a[0] / ts + x0), 1), round(float(a[1] / ts + y0), 1),
              round(float(b[0] / photo_scale), 1), round(float(b[1] / photo_scale), 1)]
             for a, b in zip(src[inl], dst[inl])]
    step = max(1, len(pairs) // PAIRS_KEPT)
    return (int(inl.sum()), len(good), [[round(float(x / photo_scale), 1), round(float(y / photo_scale), 1)] for x, y in quad],
            pairs[::step][:PAIRS_KEPT])


def _template(t: dict) -> dict:
    a, s = _grey(t["path"], t["box"], TEMPLATE_PX)
    pts, des = features(a)
    return t | {"pts": pts, "des": des, "scale": s, "shape": a.shape}


# ---------------------------------------------------------------------------
# runs: plan (reads the db) -> compute (no db) -> store (writes)
# ---------------------------------------------------------------------------

@dataclass
class Job:
    templates: list[dict]                 # template_id, reference_point_id, path, box
    images: list[tuple[int, str, str]]    # image_id, path, sha256
    plates: set[int]
    image_ids: set[int] | None            # None: all photos were searched


def plan(conn: sqlite3.Connection, rp_ids=None, image_ids=None) -> Job:
    q = """SELECT t.template_id, t.reference_point_id, t.box, i.local_path AS path
           FROM match_template t JOIN image i USING (image_id) WHERE i.local_path IS NOT NULL"""
    templates = [dict(r) | {"box": json.loads(r["box"])} for r in conn.execute(q)
                 if rp_ids is None or r["reference_point_id"] in rp_ids]
    images = [(r[0], r[1], r[2]) for r in conn.execute(
        "SELECT image_id, local_path, sha256 FROM image WHERE downloaded = 1 AND local_path IS NOT NULL ORDER BY image_id")
        if image_ids is None or r[0] in image_ids]
    return Job(templates, images, {t["reference_point_id"] for t in templates},
               set(image_ids) if image_ids is not None else None)


def compute(job: Job, progress=None, cancelled=lambda: False) -> list[Match]:
    tpls = [_template(t) for t in job.templates if Path(t["path"]).is_file()]
    found: list[Match] = []
    by_hash: dict[str, list[Match]] = {}
    for n, (image_id, path, sha) in enumerate(job.images, start=1):
        if cancelled():
            break
        if progress:
            progress(n, len(job.images))
        if sha and sha in by_hash:                       # same file: same result
            found += [Match(**{**m.__dict__, "image_id": image_id}) for m in by_hash[sha]]
            continue
        if not Path(path).is_file():
            continue
        a, s = _grey(path)
        pts, des = features(a)
        best: dict[int, Match] = {}
        for t in tpls:
            r = match_one(t, pts, des, s, a.shape)
            if r and r[0] >= MATCH_STORE and r[0] > getattr(best.get(t["reference_point_id"]), "inliers", 0):
                best[t["reference_point_id"]] = Match(image_id, t["reference_point_id"], t["template_id"], *r)
        found += best.values()
        if sha:
            by_hash[sha] = list(best.values())
    return found


def store(conn: sqlite3.Connection, job: Job, found: list[Match]) -> dict:
    """Replace the scores of the searched plates and photos; reviewer verdicts are kept (a
    reviewed match that is no longer found keeps its row with inliers 0)."""
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    searched = lambda image_id: job.image_ids is None or image_id in job.image_ids
    old = {(r["image_id"], r["reference_point_id"]): r for r in conn.execute("SELECT * FROM visual_match")
           if r["reference_point_id"] in job.plates and searched(r["image_id"])}
    new = {(m.image_id, m.reference_point_id): m for m in found}
    for key, r in old.items():
        if key in new:
            continue
        if r["verdict"]:
            conn.execute("UPDATE visual_match SET inliers = 0, matches = 0, quad = NULL, pairs = NULL, "
                         "algo_version = ?, matched_at = ? WHERE image_id = ? AND reference_point_id = ?", (ALGO_VERSION, now, *key))
        else:
            conn.execute("DELETE FROM visual_match WHERE image_id = ? AND reference_point_id = ?", key)
    for m in new.values():
        conn.execute(
            """INSERT INTO visual_match (image_id, reference_point_id, template_id, inliers, matches, quad, pairs,
                                         algo_version, matched_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT (image_id, reference_point_id) DO UPDATE SET template_id = excluded.template_id,
                 inliers = excluded.inliers, matches = excluded.matches, quad = excluded.quad,
                 pairs = excluded.pairs, algo_version = excluded.algo_version, matched_at = excluded.matched_at""",
            (m.image_id, m.reference_point_id, m.template_id, m.inliers, m.matches, json.dumps(m.quad),
             json.dumps(m.pairs), ALGO_VERSION, now))
    conn.commit()
    counts = {"photos": len(job.images), "found": len(new),
              "accepted": sum(m.inliers >= MATCH_ACCEPT for m in new.values())}
    counts["candidates"] = counts["found"] - counts["accepted"]
    return counts


def run(conn: sqlite3.Connection, rp_ids=None, image_ids=None, progress=None) -> dict:
    job = plan(conn, rp_ids, image_ids)
    if not job.templates:
        return {"photos": 0, "found": 0, "accepted": 0, "candidates": 0}
    return store(conn, job, compute(job, progress))


# ---------------------------------------------------------------------------
# templates and verdicts
# ---------------------------------------------------------------------------

def add_template(conn: sqlite3.Connection, rp_id: int, image_id: int, box=None, name: str | None = None,
                 created_by: str | None = None) -> int:
    row = conn.execute("SELECT local_path FROM image WHERE image_id = ?", (image_id,)).fetchone()
    if not row or not row[0]:
        raise KeyError(f"image {image_id} has no file")
    if not conn.execute("SELECT 1 FROM reference_point WHERE reference_point_id = ?", (rp_id,)).fetchone():
        raise KeyError(f"physical plate {rp_id}")
    w, h = load_image(row[0]).size
    x0, y0, x1, y1 = box or (0, 0, w, h)
    x0, x1 = sorted((max(0, min(w, x0)), max(0, min(w, x1))))
    y0, y1 = sorted((max(0, min(h, y0)), max(0, min(h, y1))))
    if x1 - x0 < 40 or y1 - y0 < 40:
        raise ValueError("the template must be at least 40 x 40 pixels")
    cur = conn.execute(
        "INSERT INTO match_template (reference_point_id, image_id, box, name, created_by, created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (rp_id, image_id, json.dumps([round(x0), round(y0), round(x1), round(y1)]), name or None, created_by,
         datetime.now(timezone.utc).isoformat(timespec="seconds")))
    conn.commit()
    return cur.lastrowid


def delete_template(conn: sqlite3.Connection, template_id: int) -> None:
    """Remove a template; its plate's unreviewed matches found by it go too (run again to
    find them with the other templates)."""
    row = conn.execute("SELECT reference_point_id FROM match_template WHERE template_id = ?", (template_id,)).fetchone()
    if not row:
        raise KeyError(f"template {template_id}")
    conn.execute("DELETE FROM visual_match WHERE template_id = ? AND verdict IS NULL", (template_id,))
    conn.execute("DELETE FROM match_template WHERE template_id = ?", (template_id,))
    conn.commit()


def set_verdict(conn: sqlite3.Connection, image_id: int, rp_id: int, verdict: str | None, reviewer: str) -> None:
    if verdict not in ("confirmed", "rejected", None):
        raise ValueError(f"verdict {verdict!r}")
    if not reviewer:
        raise ValueError("reviewer name missing")
    cur = conn.execute(
        "UPDATE visual_match SET verdict = ?, reviewer = ?, reviewed_at = ? WHERE image_id = ? AND reference_point_id = ?",
        (verdict, reviewer if verdict else None,
         datetime.now(timezone.utc).isoformat(timespec="seconds") if verdict else None, image_id, rp_id))
    if not cur.rowcount:
        raise KeyError(f"match of image {image_id} with plate {rp_id}")
    conn.commit()


def matched_images(conn: sqlite3.Connection) -> dict[int, list[int]]:
    """reference_point_id -> images that count as photos of it by visual match."""
    out: dict[int, list[int]] = {}
    for rp, image_id in conn.execute(f"SELECT reference_point_id, image_id FROM visual_match WHERE {COUNTS_SQL} "
                                     "ORDER BY image_id"):
        out.setdefault(rp, []).append(image_id)
    return out


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _plate_id(conn, plate: str) -> int:
    if plate.isdigit():
        return int(plate)
    row = conn.execute("SELECT reference_point_id FROM reference_point WHERE name = ?", (plate,)).fetchone()
    if not row:
        raise SystemExit(f"no physical plate named {plate!r}")
    return row[0]


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", type=Path, default=DEFAULT_DB)
    sub = ap.add_subparsers(dest="cmd", required=True)
    t = sub.add_parser("template", help="add, list or delete templates")
    tsub = t.add_subparsers(dest="tcmd", required=True)
    a = tsub.add_parser("add")
    a.add_argument("--plate", required=True, help="physical plate: name or id")
    a.add_argument("--image", type=int, required=True)
    a.add_argument("--box", type=float, nargs=4, metavar=("X0", "Y0", "X1", "Y1"), help="default: the whole photo")
    a.add_argument("--name")
    tsub.add_parser("list")
    d = tsub.add_parser("delete")
    d.add_argument("template_id", type=int)
    r = sub.add_parser("run", help="search the photos for the templates")
    r.add_argument("--plate", action="append", help="only this physical plate (repeatable)")
    r.add_argument("--ids", type=int, nargs="+", help="only these images")
    lst = sub.add_parser("list", help="stored matches")
    lst.add_argument("--plate")
    lst.add_argument("--all", action="store_true", help="also candidates and rejected matches")
    args = ap.parse_args(argv)
    conn = connect(args.db)
    try:
        if args.cmd == "template" and args.tcmd == "add":
            tid = add_template(conn, _plate_id(conn, args.plate), args.image, args.box, args.name, "cli")
            print(f"template {tid} added; run `match-plates run --plate {args.plate}` to search the photos")
        elif args.cmd == "template" and args.tcmd == "list":
            for row in conn.execute("""SELECT t.*, r.name AS plate FROM match_template t
                                       JOIN reference_point r USING (reference_point_id) ORDER BY template_id"""):
                print(f"{row['template_id']:4d}  {row['plate']:<30} image {row['image_id']:4d} box {row['box']}  {row['name'] or ''}")
        elif args.cmd == "template":
            delete_template(conn, args.template_id)
            print(f"template {args.template_id} deleted")
        elif args.cmd == "run":
            rps = {_plate_id(conn, p) for p in args.plate} if args.plate else None
            started = time.perf_counter()
            last = [0.0]

            def progress(n, total):
                if time.perf_counter() - last[0] > 5 or n == total:
                    last[0] = time.perf_counter()
                    print(f"  {n}/{total} photos", flush=True)
            c = run(conn, rps, set(args.ids) if args.ids else None, progress)
            print(f"{c['photos']} photos searched in {time.perf_counter() - started:.0f} s: {c['accepted']} accepted "
                  f"(>= {MATCH_ACCEPT} inliers), {c['candidates']} candidates for review")
        else:
            rp = _plate_id(conn, args.plate) if args.plate else None
            for row in conn.execute(
                    """SELECT m.*, r.name AS plate FROM visual_match m JOIN reference_point r USING (reference_point_id)
                       ORDER BY r.name, m.inliers DESC"""):
                st = status(row["verdict"], row["inliers"])
                if (rp is None or row["reference_point_id"] == rp) and (args.all or st in ("accepted", "confirmed")):
                    print(f"{row['plate']:<30} image {row['image_id']:4d}  {row['inliers']:5d} inliers  {st}")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
