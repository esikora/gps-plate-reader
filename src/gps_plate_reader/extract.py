"""Run plate detection + transcription on images and store the results.

Usage:
  uv run extract-plates --model qwen3.5:35b-a3b --ids 12,40,77      # images from the DB
  uv run extract-plates --model qwen3.5:35b-a3b --sample 25          # random sample (seed 1)
  uv run extract-plates --model qwen3-vl:8b-instruct --file photo.jpg           # any file, no DB

Every run is stored as an `extraction` row (model, digest, Ollama version, settings, raw
answers), with `plate` and `coordinate` rows parsed deterministically by parse_coords.
Images already processed with the same model + algo version + mode are skipped (--redo
to repeat). Byte-identical images (same sha256) are sent to the model only once per run.
"""

from __future__ import annotations

import argparse
import json
import random
import sqlite3
import sys
from dataclasses import asdict
from datetime import UTC, datetime
from importlib.metadata import version as pkg_version
from pathlib import Path

from .db import DEFAULT_DB, connect
from .exif import update_positions as update_photo_positions
from .parse_coords import PlateResult, parse_plate_text
from .photos import folder_of
from .pixel_quality import update_plates as update_pixel_quality
from .qr import update as update_qr_codes
from .sightings import distance_m, update_groups
from .truth import update_positions as update_truth_positions
from .vlm import (
    CROP_MARGIN, DEFAULT_URL, DETECT_MAX_SIDE, DETECT_NUM_PREDICT, NUM_CTX, NUM_GPU, NUM_PREDICT, PROMPT_VERSION,
    READ_MAX_TOKENS, READ_MIN_SIDE, ImageReading, OllamaClient, OllamaError, PlateReading,
    read_image,
)

ALGO = "ollama-vlm"
ALGO_VERSION = f"{pkg_version('gps-plate-reader')}-{PROMPT_VERSION}"
CONFIDENCE_FACTOR = {"high": 1.0, "medium": 0.9, "low": 0.7}
PREVIEW_AGREE_M = 50           # preview (task 1) and full reading (task 2) agree within this


def settings(mode: str, num_gpu: int | None = 0, detect_max_side: int = DETECT_MAX_SIDE,
             read_max_tokens: int = READ_MAX_TOKENS) -> dict:
    return {"mode": mode, "prompt_version": PROMPT_VERSION, "temperature": 0, "num_ctx": NUM_CTX,
            "num_gpu": num_gpu, "num_predict": NUM_PREDICT,
            "detect_num_predict": DETECT_NUM_PREDICT, "think": False,
            "detect_max_side": detect_max_side, "read_max_tokens": read_max_tokens,
            "read_min_side": READ_MIN_SIDE, "crop_margin": CROP_MARGIN}


def quality(plate: PlateReading, parsed: PlateResult) -> float:
    """v2 heuristic: agreement of geographic and UTM values on the plate dominates; marked
    characters ([?] unreadable, 4[7?] unsure) and a low detection confidence lower it."""
    valid = [c for c in parsed.coordinates if c.valid]
    if not valid:
        q = 0.0
    elif parsed.cross_check == "ok":
        q = 1.0
    elif parsed.cross_check == "repaired":
        q = 0.8                                  # one value right, one digit of the other misread
    elif parsed.cross_check == "warn":
        q = 0.6
    elif parsed.cross_check == "mismatch":
        q = 0.2
    else:
        q = 0.7                                  # one representation only, nothing to compare
    text_factor = 0.5 if "[?]" in plate.text else 0.8 if "?]" in plate.text else 1.0
    return round(q * text_factor * CONFIDENCE_FACTOR.get(plate.confidence or "", 0.8), 3)


def parse(p: PlateReading) -> PlateResult:
    """Scan the whole transcription; works whatever grouping the model chose."""
    return parse_plate_text(p.text)


def preview_check_m(p: PlateReading, parsed: PlateResult) -> float | None:
    """Distance between the coordinate read in task 1 (low resolution) and task 2."""
    if not p.preview_text or not parsed.best:
        return None
    pre = parse_plate_text(p.preview_text).best
    if not pre:
        return None
    return distance_m(pre.lat, pre.lon, parsed.best.lat, parsed.best.lon)


def reading_status(parsed: PlateResult) -> str:
    if not parsed.best:
        return "none"
    if parsed.cross_check == "ok":
        return "confirmed"
    if parsed.cross_check in ("warn", "mismatch"):
        return "conflict"
    return "single"                              # one format only, or the cross-check repaired


def plate_columns(p: PlateReading, parsed: PlateResult) -> dict:
    """Columns of `plate` derived from the transcription (recomputed by reparse)."""
    return {"quality": quality(p, parsed), "preview_check_m": preview_check_m(p, parsed),
            "cross_check": parsed.cross_check, "reading_status": reading_status(parsed),
            "warnings": json.dumps(parsed.warnings, ensure_ascii=False) if parsed.warnings else None}


def store(conn: sqlite3.Connection, image_id: int, reading: ImageReading | None, *, model: str,
          digest: str | None, runtime: str, mode: str, num_gpu: int | None = 0,
          error: str | None = None, sizes: dict | None = None,
          error_details: dict | None = None) -> int:
    now = datetime.now(UTC).isoformat(timespec="seconds")
    with conn:
        if error or reading is None:
            cur = conn.execute(
                """INSERT INTO extraction (image_id, algo, algo_version, model, model_digest,
                       runtime_version, settings, extracted_at, status, error, raw_output)
                   VALUES (?,?,?,?,?,?,?,?, 'error', ?, ?)""",
                (image_id, ALGO, ALGO_VERSION, model, digest, runtime, json.dumps(settings(mode, num_gpu, **(sizes or {}))),
                 now, error,
                 json.dumps(error_details, ensure_ascii=False) if error_details else None))
            return cur.lastrowid

        has_plate = 1 if reading.plates else 0
        t = reading.timing()
        cur = conn.execute(
            """INSERT INTO extraction (image_id, algo, algo_version, model, model_digest,
                   runtime_version, settings, extracted_at, status, contains_plate, raw_output,
                   duration_ms, model_calls, load_ms, prompt_tokens, prompt_ms, output_tokens,
                   output_ms)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (image_id, ALGO, ALGO_VERSION, model, digest, runtime, json.dumps(settings(mode, num_gpu, **(sizes or {}))), now,
             "ok" if has_plate else "no_plate", has_plate,
             json.dumps(reading.raw, ensure_ascii=False), reading.duration_ms,
             t["model_calls"], t["load_ms"], t["prompt_tokens"], t["prompt_ms"],
             t["output_tokens"], t["output_ms"]))
        extraction_id = cur.lastrowid

        for p in reading.plates:
            parsed = parse(p)
            cols = plate_columns(p, parsed)
            plate_id = conn.execute(
                f"""INSERT INTO plate (extraction_id, image_id, polygon, plate_text, detect_confidence,
                                       preview_text, crop_method, {', '.join(cols)})
                    VALUES (?,?,?,?,?,?,?{',?' * len(cols)})""",
                (extraction_id, image_id, json.dumps(p.polygon) if p.polygon else None, p.text,
                 p.confidence, p.preview_text, p.crop, *cols.values())).lastrowid
            _store_coordinates(conn, image_id, plate_id, None, parsed)
        conn.execute("UPDATE image SET contains_plate = ?, extraction_done = 1 WHERE image_id = ?",
                     (has_plate, image_id))
    if reading.plates:
        update_pixel_quality(conn, [image_id])
        update_groups(conn)            # link the new sightings, update the estimates
    return extraction_id


def _store_coordinates(conn: sqlite3.Connection, image_id: int, plate_id: int,
                       ref_id: int | None, parsed: PlateResult) -> None:
    for c in parsed.coordinates:
        conn.execute(
            """INSERT INTO coordinate (origin, image_id, plate_id, reference_point_id,
                   source_text, format, coord_system, epsg, parsed, lat, lon, valid,
                   parse_error, cross_check_m, repair, repaired_lat, repaired_lon)
               VALUES ('plate',?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (image_id, plate_id, ref_id, c.source_text, c.format, c.coord_system, c.epsg,
             json.dumps(c.parsed, ensure_ascii=False), c.lat, c.lon, int(c.valid),
             "; ".join(c.errors) or None, parsed.cross_check_m, c.repair, c.repaired_lat, c.repaired_lon))


def reparse(conn: sqlite3.Connection, algo_version: str | None = None) -> list[tuple]:
    """Parse the stored plate texts again (after parser changes); no model involved.
    Replaces the plate's coordinate rows and derived columns, parses the ground-truth texts
    again, then regroups the sightings.
    Returns (image_id, plate_id, old summary, new summary) for plates whose result changed."""
    rows = conn.execute(
        """SELECT p.*, e.algo_version FROM plate p JOIN extraction e USING (extraction_id)
           WHERE ? IS NULL OR e.algo_version = ? ORDER BY p.plate_id""",
        (algo_version, algo_version)).fetchall()
    changed = []
    with conn:
        for row in rows:
            p = PlateReading(box_px=None, corners_px=None, confidence=row["detect_confidence"],
                             preview_text=row["preview_text"], text=row["plate_text"] or "",
                             crop=row["crop_method"] or "box")
            parsed = parse(p)
            old = _summary(conn.execute(
                "SELECT format, valid, cross_check_m FROM coordinate WHERE plate_id = ?",
                (row["plate_id"],)).fetchall())
            cols = plate_columns(p, parsed)
            conn.execute("DELETE FROM coordinate WHERE plate_id = ?", (row["plate_id"],))
            conn.execute(f"UPDATE plate SET {', '.join(f'{k} = ?' for k in cols)} WHERE plate_id = ?",
                         (*cols.values(), row["plate_id"]))
            _store_coordinates(conn, row["image_id"], row["plate_id"], None, parsed)
            new = _summary([(c.format, int(c.valid), parsed.cross_check_m) for c in parsed.coordinates])
            if new != old:
                changed.append((row["image_id"], row["plate_id"], old, new))
    # metrics only for plates not measured yet (~0.1 s each); every class from the metrics
    update_pixel_quality(conn, progress=print)
    for truth_id, old, new in update_truth_positions(conn):   # links by truth use them
        print(f"ground-truth row {truth_id}: position {old} -> {new}")
    looked, found = update_photo_positions(conn)               # photos without one yet
    if found:
        print(f"photo positions (EXIF GPS): {found} new of {looked} photos looked at")
    scanned, with_qr = update_qr_codes(conn, progress=lambda n, t: print(f"  QR scan {n}/{t}", flush=True))
    if scanned:
        print(f"QR codes: {with_qr} of {scanned} photos scanned have one")
    update_groups(conn)
    return changed


def _summary(coords) -> str:
    valid = sorted(f for f, v, _ in coords if v)
    check = next((m for f, v, m in coords if m is not None), None)
    return (" + ".join(valid) or "none") + (f", cross-check {check:.2f} m" if check is not None else "")


def reparse_main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="Parse stored plate texts again (no model)")
    ap.add_argument("--db", type=Path, default=DEFAULT_DB)
    ap.add_argument("--algo-version", help="only plates of extractions with this algo version")
    args = ap.parse_args(argv)
    conn = connect(args.db)
    changed = reparse(conn, args.algo_version)
    for image_id, plate_id, old, new in changed:
        print(f"image {image_id} plate {plate_id}: {old}  ->  {new}")
    print(f"{len(changed)} plate(s) changed")
    print_groups(conn)
    return 0


def print_groups(conn: sqlite3.Connection) -> None:
    rows = conn.execute("SELECT * FROM v_reference_point_summary WHERE sightings > 0 "
                        "ORDER BY origin DESC, name").fetchall()
    print()
    print(f"{len(rows)} physical plate(s) with sightings:")
    for r in rows:
        est = f"{r['est_lat']:.7f} {r['est_lon']:.7f} ({r['est_format']})" if r["est_lat"] else "no estimate"
        print(f"  [{r['origin']:10}] {r['name'][:32]:32} {r['est_status'] or '-':9} {est:38} "
              f"photos {r['photos']}, supporting {r['supporting_photos'] or 0}, "
              f"sightings {r['sightings']}, differing {r['differing_sightings']}")


def summarize(reading: ImageReading) -> str:
    if not reading.plates:
        return "no plate"
    parts = []
    for p in reading.plates:
        parsed = parse(p)
        b = parsed.best
        coord = f"{b.lat:.7f} {b.lon:.7f} (printed as {b.format})" if b else "no valid coordinate"
        check = f", cross-check {parsed.cross_check} {parsed.cross_check_m:.2f} m" \
            if parsed.cross_check else ""
        pre = preview_check_m(p, parsed)
        preview = f", preview {'agrees' if pre <= PREVIEW_AGREE_M else 'differs'} ({pre:.1f} m)" \
            if pre is not None else ", preview not compared"
        parts.append(f"{coord}{check}{preview}; {p.crop} crop {p.sent_size[0]}x{p.sent_size[1]}, "
                     f"confidence {p.confidence}")
    return " | ".join(parts)


def select_images(conn: sqlite3.Connection, args) -> list[sqlite3.Row]:
    rows = conn.execute("SELECT image_id, local_path, sha256, name, cache_code FROM image "
                        "WHERE downloaded = 1 ORDER BY image_id").fetchall()
    if args.folder:
        rows = [r for r in rows if folder_of(r["local_path"], r["cache_code"]) == args.folder]
    if args.ids:
        wanted = {int(i) for i in args.ids.split(",")}
        rows = [r for r in rows if r["image_id"] in wanted]
    if args.sample:
        rows = random.Random(args.seed).sample(rows, min(args.sample, len(rows)))
        rows.sort(key=lambda r: r["image_id"])
    if not args.redo:
        done = {r[0] for r in conn.execute(
            """SELECT image_id FROM extraction WHERE algo = ? AND algo_version = ? AND model = ?
               AND status <> 'error' AND json_extract(settings, '$.mode') = ?
               AND coalesce(json_extract(settings, '$.detect_max_side'), ?) = ?
               AND coalesce(json_extract(settings, '$.read_max_tokens'), ?) = ?""",
            (ALGO, ALGO_VERSION, args.model, args.mode, DETECT_MAX_SIDE, args.detect_max_side,
             READ_MAX_TOKENS, args.read_max_tokens))}
        rows = [r for r in rows if r["image_id"] not in done]
    if args.limit:
        rows = rows[: args.limit]
    return rows


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--model", required=True, help="Ollama model tag, e.g. qwen3.5:35b-a3b")
    ap.add_argument("--mode", choices=["two-pass"], default="two-pass")
    ap.add_argument("--file", type=Path, nargs="+", help="image file(s) outside the DB; prints JSON")
    ap.add_argument("--out", type=Path, help="with --file: write the JSON here instead of stdout")
    ap.add_argument("--ids", help="comma separated image ids")
    ap.add_argument("--folder", help="only the photos of this folder, e.g. GCBJ5Y4 or the folder "
                                     "of your own photos (import-photos)")
    ap.add_argument("--sample", type=int, help="random sample of N downloaded images")
    ap.add_argument("--seed", type=int, default=1, help="seed for --sample (default 1)")
    ap.add_argument("--limit", type=int, help="process at most N images")
    ap.add_argument("--redo", action="store_true", help="also process images done with these settings")
    ap.add_argument("--db", type=Path, default=DEFAULT_DB)
    ap.add_argument("--url", default=DEFAULT_URL, help=f"Ollama URL (default {DEFAULT_URL})")
    ap.add_argument("--num-gpu", type=int, default=NUM_GPU,
                    help="GPU layers (default 0 = CPU only; -1 lets Ollama decide)")
    ap.add_argument("--detect-max-side", type=int, default=DETECT_MAX_SIDE,
                    help=f"longest side sent for detection (default {DETECT_MAX_SIDE} px)")
    ap.add_argument("--read-max-tokens", type=int, default=READ_MAX_TOKENS,
                    help="image token budget for reading a plate; the straightened plate is sent at "
                         f"full resolution unless larger (default {READ_MAX_TOKENS} = about "
                         f"{READ_MAX_TOKENS * 1024 / 1e6:.1f} MP)")
    args = ap.parse_args(argv)

    num_gpu = None if args.num_gpu is not None and args.num_gpu < 0 else args.num_gpu
    client = OllamaClient(args.url, num_gpu=num_gpu)
    try:
        runtime = f"ollama {client.version()}"
        digest = client.digest(args.model)
    except OllamaError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    print(f"{args.model} ({(digest or '?')[:12]}), {runtime}, mode {args.mode}, algo {ALGO_VERSION}")

    try:
        run = _run_files if args.file else _run_db
        return run(client, args, digest, runtime, num_gpu)
    finally:
        try:
            client.unload(args.model)      # free RAM before a next model is loaded
        except OllamaError:
            pass


def _sizes(args) -> dict:
    return {"detect_max_side": args.detect_max_side, "read_max_tokens": args.read_max_tokens}


def _run_files(client, args, digest, runtime, num_gpu) -> int:
    out, failed, text = [], 0, "[]"
    for path in args.file:
        print(f"--- {path}", flush=True)
        entry = {"file": str(path), "model": args.model, "digest": digest, "runtime": runtime,
                 "settings": settings(args.mode, num_gpu, args.detect_max_side, args.read_max_tokens)}
        try:
            reading = read_image(client, args.model, path, args.mode, progress=print, **_sizes(args))
        except (OllamaError, OSError) as e:
            failed += 1
            print(f"ERROR {e}", flush=True)
            entry["error"] = str(e)
            if getattr(e, "details", None):
                entry["error_details"] = e.details
        else:
            print(f"{reading.duration_ms / 1000:.0f}s: {summarize(reading)}", flush=True)
            entry |= {"duration_ms": reading.duration_ms, "timing": reading.timing(),
                      "raw": reading.raw, "plates": [
                          {**asdict(p), "polygon": p.polygon, "parsed": (r := parse(p)).to_dict(),
                           "quality": quality(p, r), "preview_check_m": preview_check_m(p, r)}
                          for p in reading.plates]}
        out.append(entry)
        text = json.dumps(out, ensure_ascii=False, indent=2)
        if args.out:                       # rewritten after every file: partial runs survive
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
    if args.out:
        print(f"results written to {args.out}")
    else:
        print(text)
    return 1 if failed else 0


def _run_db(client, args, digest, runtime, num_gpu) -> int:
    conn = connect(args.db)
    rows = select_images(conn, args)
    print(f"{len(rows)} image(s) to process")
    by_sha: dict[str, ImageReading] = {}
    failed = 0
    for n, row in enumerate(rows, 1):
        label = f"[{n}/{len(rows)}] image {row['image_id']}"
        reading, error, details = by_sha.get(row["sha256"]), None, None
        if reading is None:
            try:
                reading = read_image(client, args.model, row["local_path"], args.mode, **_sizes(args))
                by_sha[row["sha256"]] = reading
            except (OllamaError, OSError) as e:
                error, details = str(e), getattr(e, "details", None)
        store(conn, row["image_id"], reading, model=args.model, digest=digest, runtime=runtime,
              mode=args.mode, num_gpu=num_gpu, error=error,
              sizes=_sizes(args), error_details=details)
        if error:
            failed += 1
            print(f"{label} ERROR {error}", flush=True)
        else:
            print(f"{label} {reading.duration_ms / 1000:.0f}s: {summarize(reading)}", flush=True)
    conn.close()
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
