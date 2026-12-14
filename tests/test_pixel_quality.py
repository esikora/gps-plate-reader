import json

from PIL import Image, ImageDraw, ImageFilter, ImageFont

from gps_plate_reader.pixel_quality import (PQ_VERSION, SMALL_MIN_CHARS, classify, jpeg_quality, measure,
                                            update_plates)

LINES = ["Breite: 54 05 18,01434", "Laenge: 12 08 07,69422", "Ostwert: 705.061,388 m",
         "Nordwert: 5.997.896,517 m"]


def _plate(size: int) -> Image.Image:
    """A grey plate with four lines of dark text whose cap height scales with `size`."""
    font = ImageFont.load_default(size=size)
    im = Image.new("RGB", (size * 16, size * 7), (190, 190, 185))
    d = ImageDraw.Draw(im)
    for i, line in enumerate(LINES):
        d.text((size, size * (1 + 1.4 * i)), line, fill=(40, 40, 40), font=font)
    return im


def _whole(im: Image.Image) -> list[list[int]]:
    return [[0, 0], [im.width, 0], [im.width, im.height], [0, im.height]]


def test_character_height_follows_the_text_size():
    small, large = _plate(12), _plate(36)
    a, b = measure(small, _whole(small)), measure(large, _whole(large))
    assert a.chars >= 20 and b.chars >= 20
    assert 6 <= a.char_px <= 14 and 22 <= b.char_px <= 40
    assert b.plate_px > 2.5 * a.plate_px


def test_blur_widens_edges_and_lowers_the_class():
    im = _plate(30)
    sharp = measure(im, _whole(im))
    blurred = im.filter(ImageFilter.GaussianBlur(4))
    soft = measure(blurred, _whole(blurred))
    assert soft.edge_px > 2 * sharp.edge_px
    assert sharp.klass == "readable" and soft.klass in ("impaired", "unreadable")


def test_no_text_is_unknown():
    im = Image.new("RGB", (300, 200), (128, 128, 128))
    pq = measure(im, _whole(im))
    assert pq.chars == 0 and pq.char_px is None and pq.klass == "unknown"


def test_classes():
    assert classify(5, 5) == "unreadable"
    assert classify(12, 10) == "impaired"
    assert classify(25, 3) == "unreadable"          # large but blurred
    assert classify(25, 15) == "readable"
    assert classify(None, None) == "unknown"


def test_jpeg_quality(tmp_path):
    im = _plate(20)
    for q in (50, 75, 92):
        path = tmp_path / f"q{q}.jpg"
        im.save(path, "JPEG", quality=q)
        assert abs(jpeg_quality(path) - q) <= 2
    png = tmp_path / "x.png"
    im.save(png)
    assert jpeg_quality(png) is None


def test_measure_stores_sizes_and_smallest():
    im = _plate(30)
    d = ImageDraw.Draw(im)
    small = ImageFont.load_default(size=10)
    d.text((30, 30 * 6.2), "Landesamt fuer Vermessung 2026", fill=(40, 40, 40), font=small)
    pq = measure(im, _whole(im))
    assert len(pq.sizes) >= 2 and pq.sizes[0][0] < 12 < pq.sizes[-1][0]
    # small_px: the smallest size with SMALL_MIN_CHARS blobs (merged letters count once)
    assert pq.small_px == next(px for px, n, _ in pq.sizes if n >= SMALL_MIN_CHARS)
    assert pq.char_px > pq.sizes[0][0]                  # the class follows all text, not the fine print
    stored = json.loads(pq.to_json())
    assert stored["v"] == PQ_VERSION and stored["sizes"] == pq.sizes


def test_update_plates_measures_once_and_reclasses(tmp_path, monkeypatch):
    from gps_plate_reader import pixel_quality
    from gps_plate_reader.db import connect
    path = tmp_path / "1.jpg"
    _plate(30).save(path, "JPEG", quality=90)
    conn = connect(tmp_path / "t.sqlite")
    conn.execute("INSERT INTO cache (gc_code, name, imported_at) VALUES ('GCX', 'x', 'now')")
    conn.execute("INSERT INTO image (cache_code, source, url, file_name, downloaded, local_path) "
                 "VALUES ('GCX', 'listing', 'u', '1.jpg', 1, ?)", (str(path),))
    ex = conn.execute("INSERT INTO extraction (image_id, algo, algo_version, model, extracted_at, status) "
                      "VALUES (1, 'test', '0', 'm', 'now', 'ok')").lastrowid
    conn.execute("INSERT INTO plate (extraction_id, image_id, polygon) VALUES (?, 1, ?)",
                 (ex, json.dumps([[0, 0], [480, 0], [480, 210], [0, 210]])))
    conn.execute("INSERT INTO plate (extraction_id, image_id) VALUES (?, 1)", (ex,))   # no polygon
    assert update_plates(conn) == 1
    (cls, m), (none_cls, none_m) = conn.execute(
        "SELECT pixel_class, pixel_quality FROM plate ORDER BY plate_id").fetchall()
    assert cls == "readable" and json.loads(m)["chars"] > 0 and none_cls is none_m is None
    assert update_plates(conn) == 0                      # stored: not measured again
    monkeypatch.setitem(pixel_quality.IMPAIRED, "char_px", 100)
    update_plates(conn)                                  # new threshold: class from stored metrics
    assert conn.execute("SELECT pixel_class FROM plate WHERE plate_id = 1").fetchone()[0] == "impaired"
    monkeypatch.setattr(pixel_quality, "PQ_VERSION", PQ_VERSION + 1)
    assert update_plates(conn) == 1                      # new measuring version: measured again


def test_text_on_its_side_is_found():
    # a phone held flat may store the wrong orientation: the straightened plate lies on its
    # side and its text runs vertically (own photo IMG_0402 measured 11 px instead of 77)
    im = _plate(30)
    upright = measure(im, _whole(im))
    for turned in (im.transpose(Image.Transpose.ROTATE_90), im.transpose(Image.Transpose.ROTATE_270)):
        m = measure(turned, _whole(turned))
        assert m.chars >= 0.8 * upright.chars and abs(m.char_px - upright.char_px) <= 0.15 * upright.char_px
