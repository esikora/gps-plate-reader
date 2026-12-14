"""QR codes: decoding, storing, which plate a code lies on, and where they are shown."""

import json

import cv2
import numpy as np
from PIL import Image

from gps_plate_reader import export, extract, qr
from gps_plate_reader.db import connect
from gps_plate_reader.truth_app import image_detail, list_images, reference_point_detail

URL = "http://ldbv.bayern.de/service/qrcode/005.html"


def _qr_photo(path, text=URL, at=(300, 200), module=6, size=(900, 700)):
    """A grey photo with a QR code (top left corner `at`); returns its outline."""
    code = cv2.QRCodeEncoder.create().encode(text)
    code = cv2.copyMakeBorder(code, 4, 4, 4, 4, cv2.BORDER_CONSTANT, value=255)
    code = cv2.resize(code, None, fx=module, fy=module, interpolation=cv2.INTER_NEAREST)
    img = np.full((size[1], size[0]), 140, np.uint8)
    x, y = at
    img[y:y + code.shape[0], x:x + code.shape[1]] = code
    Image.fromarray(img).save(path)
    return [[x, y], [x + code.shape[1], y], [x + code.shape[1], y + code.shape[0]], [x, y + code.shape[0]]]


def test_decode_photo(tmp_path):
    _qr_photo(tmp_path / "a.jpg")
    ((text, corners),) = qr.scan_file(tmp_path / "a.jpg")
    assert text == URL and len(corners) == 4
    cx = sum(p[0] for p in corners) / 4
    assert 300 < cx < 300 + 33 * 6 + 48          # in pixels of the photo


def test_no_code(tmp_path):
    Image.new("RGB", (400, 300), "white").save(tmp_path / "a.jpg")
    assert qr.scan_file(tmp_path / "a.jpg") == []


def test_plate_of():
    code = [[10, 10], [20, 10], [20, 20], [10, 20]]
    plates = [(1, [[0, 0], [5, 0], [5, 5], [0, 5]]), (2, [[0, 0], [30, 0], [30, 30], [0, 30]])]
    assert qr.plate_of(code, plates) == 2
    assert qr.plate_of(code, [(1, [[100, 100], [200, 100], [200, 200]])]) is None   # beside the plate
    assert qr.plate_of(code, [(7, None)]) == 7                                       # one plate, no outline
    assert qr.plate_of(None, [(7, None), (8, None)]) is None


def _db_with_photo(tmp_path, polygon):
    conn = connect(tmp_path / "t.sqlite")
    conn.execute("INSERT INTO cache (gc_code, name, imported_at) VALUES ('GCX', 'x', 'now')")
    _qr_photo(tmp_path / "1.jpg")
    conn.execute("INSERT INTO image (cache_code, source, url, file_name, sha256, downloaded, local_path) "
                 "VALUES ('GCX', 'listing', 'u1', '1.jpg', 's1', 1, ?)", (str(tmp_path / "1.jpg"),))
    ex = conn.execute("INSERT INTO extraction (image_id, algo, algo_version, model, extracted_at, status) "
                      "VALUES (1, 'test', '0', 'm', 'now', 'ok')").lastrowid
    rp = conn.execute("INSERT INTO reference_point (name) VALUES ('Ingolstadt')").lastrowid
    conn.execute("INSERT INTO plate (extraction_id, image_id, plate_text, polygon, reference_point_id, link_method) "
                 "VALUES (?, 1, 'Vermessungs-Punkt', ?, ?, 'manual')", (ex, json.dumps(polygon), rp))
    conn.commit()
    return conn, rp


def test_reparse_scans_once_and_links_to_the_plate(tmp_path):
    conn, rp = _db_with_photo(tmp_path, [[250, 150], [600, 150], [600, 500], [250, 500]])
    extract.reparse(conn)
    assert [r["text"] for r in conn.execute("SELECT text FROM qr_code")] == [URL]
    assert conn.execute("SELECT version, found FROM qr_scan").fetchone()[:] == (qr.QR_VERSION, 1)
    assert qr.update(conn) == (0, 0)                        # not scanned again
    assert list_images(conn)[0]["qr"] is True
    d = image_detail(conn, 1)
    assert d["image"]["qr_codes"][0]["text"] == URL
    assert d["extractions"][0]["plates"][0]["qr_codes"] == [URL]
    assert reference_point_detail(conn, rp)["qr_codes"] == [URL]
    (row,) = [r for r in export.results(conn) if r["reference_point_id"] == rp]
    assert row["qr_codes"] == [URL] and URL in export.to_csv([row])
    gpx = export.to_gpx([row | {"lat": 48.77, "lon": 11.39, "est_status": "single"}])
    assert f'<link href="{URL}">' in gpx and f"QR code: {URL}" in gpx


def test_code_beside_the_plate_is_not_the_plates(tmp_path):
    conn, rp = _db_with_photo(tmp_path, [[700, 10], [890, 10], [890, 120], [700, 120]])
    extract.reparse(conn)
    assert image_detail(conn, 1)["image"]["qr_codes"][0]["text"] == URL      # still shown for the photo
    assert reference_point_detail(conn, rp)["qr_codes"] == []


def test_new_scan_version_scans_again(tmp_path, monkeypatch):
    conn, _ = _db_with_photo(tmp_path, [[250, 150], [600, 150], [600, 500], [250, 500]])
    assert qr.update(conn) == (1, 1)
    monkeypatch.setattr(qr, "QR_VERSION", qr.QR_VERSION + 1)
    assert qr.update(conn) == (1, 1)
    assert conn.execute("SELECT count(*) FROM qr_code").fetchone()[0] == 1
