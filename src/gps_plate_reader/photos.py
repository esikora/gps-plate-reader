"""Own photos: register the image files of a local folder (`import-photos`).

    uv run import-photos data/images/Team_AKF

Photos that are not (yet) in a cache's logs, e.g. your own. Their GPS position, if the phone
stored one, is kept as the photo position (exif.py). Each file becomes an image with
source 'local', no cache and no log; the folder's name is its folder in the review page
(filter "Folder"), like data/images/<GC code>/ for the downloaded photos. The files stay
where they are and are read in place: JPEG, PNG, WebP and the phone format HEIC/HEIF.
Running it again adds new files and updates changed ones; nothing else is touched.
Then read them with `uv run extract-plates --model ... --folder <folder name>`.
"""

from __future__ import annotations

import argparse
import hashlib
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from . import qr
from .db import DEFAULT_DB, connect
from .exif import read_position, store_position
from .vlm import load_image

PHOTO_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif"}


def folder_of(local_path: str | None, cache_code: str | None = None) -> str | None:
    """The folder an image is listed under: the name of the folder its file lies in."""
    return Path(local_path).parent.name if local_path else cache_code


def _stored_path(p: Path) -> str:
    """Relative to the working directory where possible, as the downloaded photos."""
    try:
        return p.resolve().relative_to(Path.cwd().resolve()).as_posix()
    except ValueError:
        return p.resolve().as_posix()


def import_folder(conn: sqlite3.Connection, folder: Path) -> dict:
    """Register the photos of `folder` (not its subfolders). Returns counts and errors."""
    out = {"new": 0, "changed": 0, "unchanged": 0, "errors": []}
    now = datetime.now(UTC).isoformat(timespec="seconds")
    for p in sorted(folder.iterdir(), key=lambda q: q.name.lower()):
        if not p.is_file() or p.suffix.lower() not in PHOTO_SUFFIXES:
            continue
        try:
            data = p.read_bytes()
            width, height = load_image(p).size          # upright size, as stored coordinates
        except (OSError, ValueError) as e:
            out["errors"].append(f"{p.name}: {type(e).__name__}: {e}")
            continue
        sha = hashlib.sha256(data).hexdigest()
        url = f"local:{folder.name}/{p.name}"
        row = conn.execute("SELECT image_id, sha256 FROM image WHERE url = ?", (url,)).fetchone()
        if row is None:
            conn.execute(
                """INSERT INTO image (cache_code, log_id, source, name, url, file_name, downloaded,
                                      downloaded_at, local_path, sha256, width, height)
                   VALUES (NULL, NULL, 'local', ?, ?, ?, 1, ?, ?, ?, ?, ?)""",
                (p.stem, url, p.name, now, _stored_path(p), sha, width, height))
            image_id = conn.execute("SELECT image_id FROM image WHERE url = ?", (url,)).fetchone()[0]
            store_position(conn, image_id, read_position(p))
            qr.scan_image(conn, image_id, p)
            out["new"] += 1
        elif row["sha256"] != sha:
            conn.execute("""UPDATE image SET local_path = ?, sha256 = ?, width = ?, height = ?,
                                             downloaded_at = ? WHERE image_id = ?""",
                         (_stored_path(p), sha, width, height, now, row["image_id"]))
            store_position(conn, row["image_id"], read_position(p))
            qr.scan_image(conn, row["image_id"], p)
            out["changed"] += 1
        else:
            out["unchanged"] += 1
    conn.commit()
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Register own photos from local folders (no cache, no log).")
    ap.add_argument("folders", type=Path, nargs="+", help="folder(s) with photos, e.g. data/images/Team_AKF")
    ap.add_argument("--db", type=Path, default=DEFAULT_DB)
    args = ap.parse_args(argv)
    conn = connect(args.db)
    for folder in args.folders:
        if not folder.is_dir():
            print(f"{folder}: not a folder")
            return 1
        r = import_folder(conn, folder)
        print(f"{folder.name}: {r['new']} new, {r['changed']} changed, {r['unchanged']} unchanged"
              + (f", {len(r['errors'])} not readable" if r["errors"] else ""))
        for e in r["errors"]:
            print("  " + e)
        if r["changed"]:
            print("  changed files keep their old readings: read them again with "
                  "extract-plates --redo --ids ...")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
