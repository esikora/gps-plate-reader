import io

import pytest
from PIL import Image as PILImage

from gps_plate_reader.db import connect
from gps_plate_reader.download import download_all
from gps_plate_reader.images import full_size_url


@pytest.mark.parametrize("url, expected", [
    ("https://s3.amazonaws.com/gs-geo-images/00000000-0000-4000-8000-000000000004_l.jpg",
     "https://s3.amazonaws.com/gs-geo-images/00000000-0000-4000-8000-000000000004.jpg"),
    ("https://img.geocaching.com/abc_I.JPG", "https://img.geocaching.com/abc.JPG"),
    ("https://img.geocaching.com/abc.jpg", "https://img.geocaching.com/abc.jpg"),
    ("https://img.geocaching.com/my_label.jpg", "https://img.geocaching.com/my_label.jpg"),
    ("https://img.geocaching.com/abc_l.jpg?x=1", "https://img.geocaching.com/abc.jpg?x=1"),
])
def test_full_size_url(url, expected):
    assert full_size_url(url) == expected


def _jpeg(w=40, h=30) -> bytes:
    buf = io.BytesIO()
    PILImage.new("RGB", (w, h), "red").save(buf, "JPEG")
    return buf.getvalue()


@pytest.fixture
def conn():
    c = connect(":memory:")
    c.execute("INSERT INTO cache (gc_code, name, imported_at) VALUES ('GCX', 'x', 'now')")
    c.executemany(
        "INSERT INTO image (cache_code, source, url, file_name) VALUES ('GCX', 'listing', ?, ?)",
        [("https://h/a_l.jpg", "a_l.jpg"), ("https://h/b.jpg", "b.jpg"), ("https://h/bad.jpg", "bad.jpg")],
    )
    return c


def test_download_all(conn, tmp_path):
    requested = []

    def fake_fetch(url):
        requested.append(url)
        if "bad" in url:
            raise ValueError("unexpected content type 'text/html'")
        return _jpeg()

    stats = download_all(conn, tmp_path, fetch=fake_fetch, progress=lambda _: None)
    assert stats == {"todo": 3, "ok": 2, "failed": 1}
    assert "https://h/a_l.jpg" not in requested and "https://h/a.jpg" in requested

    rows = {r["file_name"]: r for r in conn.execute("SELECT * FROM image")}
    assert set(rows) == {"a.jpg", "b.jpg", "bad.jpg"}      # thumbnail name replaced
    a = rows["a.jpg"]
    assert a["downloaded"] == 1 and a["url"] == "https://h/a.jpg"
    assert (a["width"], a["height"]) == (40, 30) and len(a["sha256"]) == 64
    assert (tmp_path / "GCX" / "a.jpg").exists()
    assert rows["bad.jpg"]["downloaded"] == 0 and "content type" in rows["bad.jpg"]["download_error"]
    assert not (tmp_path / "GCX" / "bad.jpg").exists()

    # second run: only the failed one is retried; --skip-failed retries nothing
    requested.clear()
    download_all(conn, tmp_path, fetch=fake_fetch, progress=lambda _: None)
    assert requested == ["https://h/bad.jpg"]
    assert download_all(conn, tmp_path, fetch=fake_fetch, skip_failed=True,
                        progress=lambda _: None)["todo"] == 0
