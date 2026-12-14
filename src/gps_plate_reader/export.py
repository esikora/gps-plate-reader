"""The result: one row per physical plate (reference point) with its estimated position.

    uv run export-plates                      # data/export/plates.csv and plates.gpx
    uv run export-plates --status confirmed   # only confirmed estimates
    uv run export-plates --out somewhere/

The position is the estimate from the photos (`est_lat`/`est_lon`, see
docs/physical-plates.md); official coordinates, where entered by hand, are separate
columns. Plates without any coordinate are in the CSV with empty positions, not in the GPX.
The review page (`gps-plate-reader`) shows the same rows on a map.
"""

from __future__ import annotations

import argparse
import csv
import io
import sqlite3
import xml.etree.ElementTree as ET
from pathlib import Path

from . import places, qr, visual_match
from .db import DEFAULT_DB, connect
from .photos import folder_of

STATUSES = ("confirmed", "single", "conflict")
CSV_COLUMNS = ("reference_point_id", "name", "est_status", "lat", "lon", "est_format", "est_source_text",
               "photos", "supporting_photos", "sightings", "reviewed", "origin", "waypoint",
               "waypoint_m", "official_lat", "official_lon", "official_text", "official_m", "official_source",
               "official_name", "city", "state", "operator", "status", "image_ids",
               "matched_photos", "matched_image_ids", "qr_codes")


def distance_m(lat1, lon1, lat2, lon2) -> float | None:
    return None if None in (lat1, lon1, lat2, lon2) else places.distance_m(lat1, lon1, lat2, lon2)


def results(conn: sqlite3.Connection, statuses=None, folder: str | None = None) -> list[dict]:
    """All physical plates (listed, seen in photos, or kept by review or matching; the regroup
    removes discovered plates nobody worked on), with estimate, support and checks.
    `statuses`: keep only these est_status values (None: all, also plates without estimate).
    `folder`: only plates with a photo in this folder (photos.folder_of), e.g. own photos."""
    rows = conn.execute(
        """SELECT r.*, c.format AS est_format, c.source_text AS est_source_text,
                  w.code AS waypoint, w.lat AS wp_lat, w.lon AS wp_lon,
                  (SELECT count(*) FROM plate p WHERE p.reference_point_id = r.reference_point_id) AS sightings,
                  (SELECT count(DISTINCT g.image_id) FROM ground_truth g
                    WHERE g.reference_point_id = r.reference_point_id) AS reviewed
           FROM reference_point r
           LEFT JOIN coordinate c ON c.coordinate_id = r.est_coordinate_id
           LEFT JOIN waypoint w ON w.reference_point_id = r.reference_point_id
           ORDER BY r.name""").fetchall()
    images: dict[int, list[int]] = {}
    # its readings, and photos whose counting ground-truth row names it (also without a reading)
    for rp, image_id in conn.execute(
            """SELECT reference_point_id, image_id FROM plate WHERE reference_point_id IS NOT NULL
               UNION SELECT reference_point_id, image_id FROM v_ground_truth WHERE reference_point_id IS NOT NULL
               ORDER BY image_id"""):
        images.setdefault(rp, []).append(image_id)
    matched = visual_match.matched_images(conn)
    qr_codes = qr.codes_by_reference_point(conn)
    folders = {r["image_id"]: folder_of(r["local_path"], r["cache_code"])
               for r in conn.execute("SELECT image_id, local_path, cache_code FROM image")}
    out = []
    for r in rows:
        if statuses is not None and (r["est_status"] or "none") not in statuses:   # none: no position
            continue
        lat, lon = r["est_lat"], r["est_lon"]
        wp_m = distance_m(lat, lon, r["wp_lat"], r["wp_lon"])
        off_m = distance_m(lat, lon, r["official_lat"], r["official_lon"])
        out.append({
            "reference_point_id": r["reference_point_id"], "name": r["name"], "est_status": r["est_status"],
            "lat": lat, "lon": lon, "est_format": r["est_format"], "est_source_text": r["est_source_text"],
            "photos": r["photos"], "supporting_photos": r["supporting_photos"], "sightings": r["sightings"],
            "reviewed": r["reviewed"], "origin": r["origin"], "waypoint": r["waypoint"],
            "wp_lat": r["wp_lat"], "wp_lon": r["wp_lon"],
            "waypoint_m": None if wp_m is None else round(wp_m, 1),
            "official_lat": r["official_lat"], "official_lon": r["official_lon"],
            "official_m": None if off_m is None else round(off_m, 2),
            "official_text": r["official_text"],
            "official_source": r["official_source"], "official_name": r["official_name"],
            "city": r["city"], "state": r["state"], "operator": r["operator"], "status": r["status"],
            "image_ids": images.get(r["reference_point_id"], []),
            # photos recognised by their look (visual_match.py), without a reading of the plate
            "matched_image_ids": [i for i in matched.get(r["reference_point_id"], [])
                                  if i not in images.get(r["reference_point_id"], [])],
        })
        out[-1]["matched_photos"] = len(out[-1]["matched_image_ids"])
        out[-1]["qr_codes"] = qr_codes.get(r["reference_point_id"], [])   # decoded on its photos
        # the folders its photos lie in (readings, ground truth, visual matches)
        out[-1]["folders"] = sorted({folders[i] for i in out[-1]["image_ids"] + out[-1]["matched_image_ids"]
                                     if folders.get(i)})
        if folder and folder not in out[-1]["folders"]:
            out.pop()
    return out


def readings(conn: sqlite3.Connection, reference_point_id: int) -> list[dict]:
    """The single readings of one physical plate (for the map: how far they scatter).
    A reading of a photo with ground truth also carries the reviewed position (truth_lat,
    truth_lon, truth_m: its distance from the estimate): where the photo really puts the
    plate, whatever the model misread."""
    from .truth import truth_pairs, truth_positions          # truth imports this module's peers
    rows = [dict(r) for r in conn.execute(
        """SELECT c.coordinate_id, c.image_id, c.plate_id, c.format, c.lat, c.lon, c.source_text,
                  c.estimate_m, c.repair, p.cross_check
           FROM coordinate c LEFT JOIN plate p ON p.plate_id = c.plate_id
           WHERE c.reference_point_id = ? AND c.valid = 1 AND c.lat IS NOT NULL
           ORDER BY c.image_id, c.coordinate_id""", (reference_point_id,))]
    if not rows:
        return rows
    est = conn.execute("SELECT est_lat, est_lon FROM reference_point WHERE reference_point_id = ?",
                       (reference_point_id,)).fetchone()
    positions = truth_positions(conn, truth_pairs(conn, {r["image_id"] for r in rows}))
    for r in rows:
        lat, lon, _ = positions.get(r["plate_id"], (None, None, None))
        r["truth_lat"], r["truth_lon"] = lat, lon
        r["truth_m"] = distance_m(lat, lon, est["est_lat"], est["est_lon"]) if lat is not None and est else None
    return rows


def to_csv(rows: list[dict]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(CSV_COLUMNS)
    for r in rows:
        w.writerow(["" if r[k] is None else
                    " ".join(map(str, r[k])) if k in ("image_ids", "matched_image_ids", "qr_codes") else
                    f"{r[k]:.7f}" if k in ("lat", "lon", "official_lat", "official_lon") else r[k]
                    for k in CSV_COLUMNS])
    return buf.getvalue()


def _description(r: dict) -> str:
    parts = [f"estimate {r['est_status']}", f"{r['photos'] or 0} photo(s), {r['supporting_photos'] or 0} agreeing"]
    if r["reviewed"]:
        parts.append(f"reviewed in {r['reviewed']} photo(s)")
    if r["est_source_text"]:
        parts.append(f"read: {r['est_source_text']}")
    if r["waypoint"]:
        parts.append(f"cache waypoint {r['waypoint']}" + (f" ({r['waypoint_m']:.0f} m away)" if r["waypoint_m"] is not None else ""))
    if r["official_m"] is not None:
        parts.append(f"official position {r['official_m']:.2f} m away")
    if r["image_ids"]:
        parts.append("images " + ", ".join(map(str, r["image_ids"])))
    if r["matched_photos"]:
        parts.append(f"{r['matched_photos']} more photo(s) recognised by image matching")
    if r["qr_codes"]:
        parts.append("QR code: " + " ".join(r["qr_codes"]))
    return "; ".join(parts)


def to_gpx(rows: list[dict]) -> str:
    ns = "http://www.topografix.com/GPX/1/1"
    ET.register_namespace("", ns)
    gpx = ET.Element(f"{{{ns}}}gpx", version="1.1", creator="gps-plate-reader")
    meta = ET.SubElement(gpx, f"{{{ns}}}metadata")
    ET.SubElement(meta, f"{{{ns}}}name").text = "Survey plates read from photos"
    for r in rows:
        if r["lat"] is None:
            continue
        wpt = ET.SubElement(gpx, f"{{{ns}}}wpt", lat=f"{r['lat']:.7f}", lon=f"{r['lon']:.7f}")
        ET.SubElement(wpt, f"{{{ns}}}name").text = r["name"]
        ET.SubElement(wpt, f"{{{ns}}}desc").text = _description(r)
        for text in r["qr_codes"]:                     # web pages from the plate's QR code
            if text.lower().startswith(("http://", "https://", "www.")):
                link = ET.SubElement(wpt, f"{{{ns}}}link", href=text if "://" in text else f"http://{text}")
                ET.SubElement(link, f"{{{ns}}}text").text = "QR code on the plate"
        ET.SubElement(wpt, f"{{{ns}}}sym").text = "Flag, Green" if r["est_status"] == "confirmed" else "Flag, Red"
        ET.SubElement(wpt, f"{{{ns}}}type").text = f"plate {r['est_status']}"
    ET.indent(gpx)
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(gpx, encoding="unicode") + "\n"


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", type=Path, default=DEFAULT_DB)
    ap.add_argument("--out", type=Path, default=Path("data/export"), help="directory for plates.csv and plates.gpx")
    ap.add_argument("--status", action="append", choices=(*STATUSES, "none"),
                    help="only plates with this estimate status, none: without position (repeatable; default: all)")
    args = ap.parse_args(argv)
    conn = connect(args.db)
    try:
        rows = results(conn, args.status)
    finally:
        conn.close()
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "plates.csv").write_text(to_csv(rows), encoding="utf-8", newline="")
    (args.out / "plates.gpx").write_text(to_gpx(rows), encoding="utf-8", newline="")
    counts = {s: sum(r["est_status"] == s for r in rows) for s in STATUSES}
    print(f"{len(rows)} physical plates ({', '.join(f'{n} {s}' for s, n in counts.items())}, "
          f"{sum(r['lat'] is None for r in rows)} without position) -> {args.out / 'plates.csv'}, {args.out / 'plates.gpx'}")


if __name__ == "__main__":
    main()
