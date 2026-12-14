"""Free tags on images (e.g. who is on a photo), set on the review page; export by tag.

Tags are whatever the reviewer types: nothing is predefined. `export-photos` copies the
originals of the images carrying any of the given tags into a folder (e.g. for a collage).
"""

import argparse
import re
import shutil
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from PIL import Image

from .db import DEFAULT_DB, connect

MAX_LEN = 40


def clean(tag: str) -> str:
    """A tag as stored: trimmed, inner whitespace collapsed; ValueError if empty or too long."""
    t = re.sub(r"\s+", " ", (tag or "").strip())
    if not t:
        raise ValueError("empty tag")
    if len(t) > MAX_LEN or "," in t:
        raise ValueError(f"a tag has at most {MAX_LEN} characters and no comma")
    return t


def _existing(conn: sqlite3.Connection, tag: str) -> str:
    """The spelling already in use for this tag (case-insensitive), else the tag itself."""
    row = conn.execute("SELECT tag FROM image_tag WHERE tag = ? COLLATE NOCASE LIMIT 1", (tag,)).fetchone()
    return row["tag"] if row else tag


def add(conn: sqlite3.Connection, image_id: int, tag: str, by: str | None = None) -> str:
    if not conn.execute("SELECT 1 FROM image WHERE image_id = ?", (image_id,)).fetchone():
        raise KeyError(image_id)
    t = _existing(conn, clean(tag))
    conn.execute("INSERT OR IGNORE INTO image_tag (image_id, tag, added_at, added_by) VALUES (?, ?, ?, ?)",
                 (image_id, t, datetime.now(UTC).isoformat(timespec="seconds"), (by or "").strip() or None))
    conn.commit()
    return t


def remove(conn: sqlite3.Connection, image_id: int, tag: str) -> None:
    """Remove the tag from the image and from other images of the same file (shown as one)."""
    conn.execute("""DELETE FROM image_tag WHERE tag = ? AND image_id IN (
                        SELECT image_id FROM image WHERE image_id = ? OR (sha256 IS NOT NULL AND sha256 =
                            (SELECT sha256 FROM image WHERE image_id = ?)))""", (tag, image_id, image_id))
    conn.commit()


def tags_by_image(conn: sqlite3.Connection) -> dict[int, list[str]]:
    out: dict[int, list[str]] = {}
    for r in conn.execute("SELECT image_id, tag FROM image_tag ORDER BY tag COLLATE NOCASE"):
        out.setdefault(r["image_id"], []).append(r["tag"])
    return out


def all_tags(conn: sqlite3.Connection) -> list[str]:
    return [r["tag"] for r in conn.execute("SELECT DISTINCT tag FROM image_tag ORDER BY tag COLLATE NOCASE")]


def tagged(conn: sqlite3.Connection, tags: list[str]) -> list[sqlite3.Row]:
    """Downloaded images carrying any of the tags; one per file (same sha256 = same photo)."""
    marks = ",".join("?" * len(tags))
    rows = conn.execute(
        f"""SELECT DISTINCT i.image_id, i.file_name, i.local_path, i.sha256, i.rotation FROM image i
            JOIN image_tag t USING (image_id)
            WHERE i.downloaded = 1 AND t.tag COLLATE NOCASE IN ({marks}) ORDER BY i.image_id""",
        [clean(t) for t in tags]).fetchall()
    seen, out = set(), []
    for r in rows:
        if r["sha256"] and r["sha256"] in seen:
            continue
        seen.add(r["sha256"])
        out.append(r)
    return out


# image.rotation (degrees clockwise) as a PIL transpose
_TURN = {90: Image.Transpose.ROTATE_270, 180: Image.Transpose.ROTATE_180, 270: Image.Transpose.ROTATE_90}


def export(conn: sqlite3.Connection, tags: list[str], to: Path, jpeg: bool = False) -> list[Path]:
    """Copy the originals of the tagged images into `to` (HEIC as JPEG with jpeg=True).
    A photo turned on the review page is written turned, as JPEG."""
    to.mkdir(parents=True, exist_ok=True)
    written = []
    for r in tagged(conn, tags):
        src = Path(r["local_path"] or "")
        if not src.is_file():
            print(f"  image {r['image_id']}: file missing ({src})")
            continue
        turn = _TURN.get(r["rotation"])
        if turn or (jpeg and src.suffix.lower() in (".heic", ".heif")):
            from .vlm import load_image   # upright (EXIF orientation applied); registers the HEIF opener
            dest = to / f"{src.stem}.jpg"
            im = load_image(src)
            (im.transpose(turn) if turn else im).save(dest, quality=92)
        else:
            dest = to / src.name
            shutil.copy2(src, dest)
        written.append(dest)
    return written


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="Copy the photos carrying any of the given tags into a folder.")
    ap.add_argument("--db", default=str(DEFAULT_DB))
    ap.add_argument("--tag", action="append", required=True, help="tag (repeat: photos with any of them)")
    ap.add_argument("--to", required=True, help="target folder (created if missing)")
    ap.add_argument("--jpeg", action="store_true", help="convert HEIC photos to JPEG")
    args = ap.parse_args(argv)
    conn = connect(args.db)
    files = export(conn, args.tag, Path(args.to), args.jpeg)
    print(f"{len(files)} photo(s) with tag {' or '.join(args.tag)} copied to {args.to}")
