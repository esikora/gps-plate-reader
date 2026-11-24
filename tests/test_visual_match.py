"""Visual matching (visual_match.py) with synthetic photos: a textured patch, seen again
rotated and scaled in another photo, and a photo without it."""

import json

import cv2
import numpy as np
import pytest

from gps_plate_reader import export, visual_match as vm
from gps_plate_reader.truth_app import image_detail, list_images

from test_sightings import _db


def _texture(seed, h, w):
    rng = np.random.default_rng(seed)
    a = np.full((h, w), 200, np.uint8)
    for _ in range(int(h * w / 900)):           # dark and light blobs of many sizes, like stains
        c = (int(rng.integers(0, w)), int(rng.integers(0, h)))
        cv2.circle(a, c, int(rng.integers(2, 18)), int(rng.integers(0, 255)), -1)
    return cv2.GaussianBlur(a, (3, 3), 0)


@pytest.fixture()
def photos(tmp_path):
    socket = _texture(1, 300, 300)                          # the plate's surroundings
    first = _texture(2, 800, 600)
    first[250:550, 150:450] = socket
    other = _texture(3, 800, 600)                            # another place: no socket
    seen = _texture(4, 900, 700)
    rot = cv2.warpAffine(socket, cv2.getRotationMatrix2D((150, 150), 25, 0.8), (300, 300), borderValue=200)
    seen[400:700, 200:500] = rot
    paths = {}
    for name, a in (("first", first), ("other", other), ("seen", seen)):
        p = tmp_path / f"{name}.png"
        cv2.imwrite(str(p), a)
        paths[name] = str(p)
    conn = _db()                                              # reference point 1: Rostock (listed)
    ids = {}
    for name, p in paths.items():
        ids[name] = conn.execute(
            "INSERT INTO image (cache_code, source, url, file_name, sha256, downloaded, local_path) "
            "VALUES ('GCX', 'listing', ?, ?, ?, 1, ?)", (f"u-{name}", name, name, p)).lastrowid
    return conn, ids


def test_template_found_rotated_and_scaled_not_elsewhere(photos):
    conn, ids = photos
    vm.add_template(conn, 1, ids["first"], [150, 250, 450, 550], "socket")
    counts = vm.run(conn)
    rows = {r["image_id"]: r for r in conn.execute("SELECT * FROM visual_match")}
    assert ids["other"] not in rows
    assert rows[ids["seen"]]["inliers"] >= vm.MATCH_ACCEPT and rows[ids["first"]]["inliers"] >= vm.MATCH_ACCEPT
    quad = json.loads(rows[ids["seen"]]["quad"])
    cx, cy = np.mean(quad, axis=0)
    assert abs(cx - 350) < 15 and abs(cy - 550) < 15          # the socket's centre in that photo
    tx, ty, x, y = json.loads(rows[ids["seen"]]["pairs"])[0]
    assert 150 <= tx <= 450 and 250 <= ty <= 550                # template point in its photo's pixels
    assert counts["accepted"] == 2 and counts["photos"] == 3


def test_verdict_survives_a_new_run(photos):
    conn, ids = photos
    vm.add_template(conn, 1, ids["first"], [150, 250, 450, 550])
    vm.run(conn)
    vm.set_verdict(conn, ids["seen"], 1, "rejected", "R")
    vm.run(conn)
    r = conn.execute("SELECT * FROM visual_match WHERE image_id = ?", (ids["seen"],)).fetchone()
    assert r["verdict"] == "rejected" and r["reviewer"] == "R" and r["inliers"] > 0
    assert vm.status(r["verdict"], r["inliers"]) == "rejected"
    assert vm.matched_images(conn) == {1: [ids["first"]]}
    with pytest.raises(ValueError):
        vm.set_verdict(conn, ids["seen"], 1, "maybe", "R")


def test_status_by_score():
    assert vm.status(None, vm.MATCH_ACCEPT) == "accepted"
    assert vm.status(None, vm.MATCH_ACCEPT - 1) == "candidate"
    assert vm.status("confirmed", 0) == "confirmed"


def test_matches_in_review_page_and_export(photos):
    conn, ids = photos
    tid = vm.add_template(conn, 1, ids["first"], [150, 250, 450, 550], "socket")
    vm.run(conn)
    d = image_detail(conn, ids["seen"])
    (m,) = d["visual_matches"]
    assert m["status"] == "accepted" and m["template"]["template_id"] == tid and m["plate"]["name"] == "Rostock"
    assert image_detail(conn, ids["first"])["templates"][0]["name"] == "socket"
    listed = {r["image_id"]: r for r in list_images(conn)}
    assert listed[ids["seen"]]["physical"] == [1] and listed[ids["seen"]]["matches"][0]["status"] == "accepted"
    assert listed[ids["other"]]["matches"] == []
    rostock = next(r for r in export.results(conn) if r["reference_point_id"] == 1)
    assert rostock["matched_photos"] == 2 and rostock["image_ids"] == []
    assert "matched_photos" in export.to_csv([rostock]).splitlines()[0]


def test_delete_template_keeps_reviewed_matches(photos):
    conn, ids = photos
    tid = vm.add_template(conn, 1, ids["first"], [150, 250, 450, 550])
    vm.run(conn)
    vm.set_verdict(conn, ids["seen"], 1, "confirmed", "R")
    vm.delete_template(conn, tid)
    assert [r[0] for r in conn.execute("SELECT image_id FROM visual_match")] == [ids["seen"]]
    with pytest.raises(ValueError):
        vm.add_template(conn, 1, ids["first"], [0, 0, 10, 10])   # too small


def test_regroup_keeps_a_discovered_plate_known_only_from_matching(photos):
    from gps_plate_reader.sightings import update_groups
    conn, ids = photos
    rp = conn.execute("INSERT INTO reference_point (name, origin) VALUES ('Socket', 'discovered')").lastrowid
    gone = conn.execute("INSERT INTO reference_point (name, origin) VALUES ('Nobody', 'discovered')").lastrowid
    vm.add_template(conn, rp, ids["first"], [150, 250, 450, 550])
    vm.run(conn, {rp})
    update_groups(conn)
    kept = {r[0] for r in conn.execute("SELECT reference_point_id FROM reference_point")}
    assert rp in kept and gone not in kept
    assert conn.execute("SELECT count(*) FROM visual_match WHERE reference_point_id = ?", (rp,)).fetchone()[0] == 2
