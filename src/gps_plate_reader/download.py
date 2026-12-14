"""Download listing/log images recorded in the database.

Usage:  uv run download-images [--db data/plates.sqlite] [--dir data/images] [--limit N]

Always fetches the full-size image (a '_l' / '_I' thumbnail suffix is stripped from the
URL). Files go to <dir>/<cache code>/<file name>. Already downloaded images are skipped;
failed ones are retried on the next run unless --skip-failed is given.
"""

from __future__ import annotations

import argparse
import hashlib
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from PIL import Image as PILImage

from . import qr
from .db import DEFAULT_DB, connect
from .exif import read_position, store_position
from .images import full_size_url, url_file_name

DEFAULT_DIR = Path("data/images")
USER_AGENT = "gps-plate-reader/0.1 (image download)"
TIMEOUT_S = 60


@dataclass
class Result:
    image_id: int
    url: str
    file_name: str
    path: Path | None = None
    sha256: str | None = None
    width: int | None = None
    height: int | None = None
    error: str | None = None


def _fetch(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
        ctype = resp.headers.get("Content-Type", "")
        if not ctype.startswith("image/"):
            raise ValueError(f"unexpected content type {ctype!r}")
        return resp.read()


def download_one(image_id: int, url: str, target_dir: Path, fetch=_fetch) -> Result:
    url = full_size_url(url)
    res = Result(image_id=image_id, url=url, file_name=url_file_name(url))
    path = target_dir / res.file_name
    try:
        if path.exists():                       # resume: file from an interrupted run
            data = path.read_bytes()
        else:
            data = fetch(url)
            tmp = path.with_name(path.name + ".part")
            tmp.write_bytes(data)
            tmp.replace(path)
        with PILImage.open(path) as im:         # also verifies it is a readable image
            res.width, res.height = im.size
        res.sha256 = hashlib.sha256(data).hexdigest()
        res.path = path
    except (urllib.error.URLError, OSError, ValueError, PILImage.UnidentifiedImageError) as e:
        path.unlink(missing_ok=True)
        res.error = f"{type(e).__name__}: {e}"
    return res


def _save(conn: sqlite3.Connection, r: Result) -> None:
    now = datetime.now(UTC).isoformat(timespec="seconds")
    if r.error:
        conn.execute("UPDATE image SET download_error = ? WHERE image_id = ?", (r.error, r.image_id))
        return
    conn.execute(
        """UPDATE image SET downloaded = 1, downloaded_at = ?, local_path = ?, sha256 = ?,
                            width = ?, height = ?, download_error = NULL
           WHERE image_id = ?""",
        (now, r.path.as_posix(), r.sha256, r.width, r.height, r.image_id),
    )
    store_position(conn, r.image_id, read_position(r.path))     # usually none: stripped on upload
    qr.scan_image(conn, r.image_id, r.path)
    # Store the full-size URL / name if the recorded one was a thumbnail (unless the
    # full-size URL is already recorded for another row).
    conn.execute(
        """UPDATE OR IGNORE image SET url = ?, file_name = ?
           WHERE image_id = ? AND url <> ?""",
        (r.url, r.file_name, r.image_id, r.url),
    )


def download_all(conn: sqlite3.Connection, image_dir: Path, *, limit: int | None = None,
                 skip_failed: bool = False, workers: int = 4, fetch=_fetch,
                 progress=print) -> dict[str, int]:
    sql = "SELECT image_id, cache_code, url FROM image WHERE downloaded = 0"
    if skip_failed:
        sql += " AND download_error IS NULL"
    sql += " ORDER BY image_id"
    if limit:
        sql += f" LIMIT {int(limit)}"
    todo = conn.execute(sql).fetchall()

    stats = {"todo": len(todo), "ok": 0, "failed": 0}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = []
        for row in todo:
            target = image_dir / row["cache_code"]
            target.mkdir(parents=True, exist_ok=True)
            futures.append(pool.submit(download_one, row["image_id"], row["url"], target, fetch))
        for n, fut in enumerate(as_completed(futures), 1):
            r = fut.result()
            with conn:                          # commit per image -> safe to interrupt
                _save(conn, r)
            stats["failed" if r.error else "ok"] += 1
            status = f"FAILED {r.error}" if r.error else f"{r.width}x{r.height}"
            progress(f"[{n}/{len(todo)}] {r.file_name} {status}")
    return stats


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db", type=Path, default=DEFAULT_DB, help=f"SQLite file (default {DEFAULT_DB})")
    ap.add_argument("--dir", type=Path, default=DEFAULT_DIR, help=f"image folder (default {DEFAULT_DIR})")
    ap.add_argument("--limit", type=int, help="download at most N images")
    ap.add_argument("--workers", type=int, default=4, help="parallel downloads (default 4)")
    ap.add_argument("--skip-failed", action="store_true", help="don't retry earlier failures")
    args = ap.parse_args(argv)

    conn = connect(args.db)
    start = time.monotonic()
    try:
        stats = download_all(conn, args.dir, limit=args.limit, skip_failed=args.skip_failed,
                             workers=args.workers)
    finally:
        conn.close()
    print(f"done in {time.monotonic() - start:.0f}s: {stats['ok']} downloaded, "
          f"{stats['failed']} failed (of {stats['todo']})")
    return 1 if stats["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
