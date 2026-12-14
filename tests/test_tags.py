"""Free tags on images: storing, the review page (list, detail, API) and export-photos."""

import json

import pytest
from PIL import Image

from gps_plate_reader import tags
from gps_plate_reader.db import connect
from gps_plate_reader.truth_app import image_detail, list_images

from test_truth_app import _call, db, server  # noqa: F401  (fixtures)


@pytest.fixture()
def photos(tmp_path):
    conn = connect(tmp_path / "t.sqlite")
    for n, (name, sha) in enumerate((("a.jpg", "s1"), ("b.heic", "s2"), ("c.jpg", "s3"), ("a2.jpg", "s1")), start=1):
        p = tmp_path / "Own" / name
        p.parent.mkdir(exist_ok=True)
        Image.new("RGB", (20, 10), "red").save(p, "HEIF" if name.endswith(".heic") else "JPEG")
        conn.execute("INSERT INTO image (source, url, file_name, sha256, downloaded, local_path) "
                     "VALUES ('local', ?, ?, ?, 1, ?)", (f"local:Own/{name}", name, sha, str(p)))
    conn.commit()
    return conn


def test_clean():
    assert tags.clean("  Team_AKF ") == "Team_AKF"
    assert tags.clean("Knödel  fee") == "Knödel fee"
    for bad in ("", "   ", "a,b", "x" * 41):
        with pytest.raises(ValueError):
            tags.clean(bad)


def test_add_remove_and_spelling(photos):
    assert tags.add(photos, 1, "Team_AKF", "R") == "Team_AKF"
    assert tags.add(photos, 2, "team_akf") == "Team_AKF"        # the spelling in use wins
    tags.add(photos, 1, "Team_AKF")                                # twice: once
    tags.add(photos, 1, "augenadler")
    assert tags.tags_by_image(photos) == {1: ["augenadler", "Team_AKF"], 2: ["Team_AKF"]}
    assert tags.all_tags(photos) == ["augenadler", "Team_AKF"]
    with pytest.raises(KeyError):
        tags.add(photos, 99, "x")
    tags.add(photos, 4, "augenadler")                              # the same file as image 1
    tags.remove(photos, 1, "augenadler")                           # removed from both copies
    assert tags.tags_by_image(photos) == {1: ["Team_AKF"], 2: ["Team_AKF"]}


def test_review_page_list_and_detail(photos):
    tags.add(photos, 1, "Team_AKF")
    tags.add(photos, 4, "augenadler")                              # duplicate of 1: one list entry
    rows = {r["image_id"]: r for r in list_images(photos)}
    assert 4 not in rows and rows[1]["tags"] == ["augenadler", "Team_AKF"] and rows[3]["tags"] == []
    assert image_detail(photos, 1)["image"]["tags"] == ["augenadler", "Team_AKF"]


def test_export_any_of_the_tags(photos, tmp_path):
    tags.add(photos, 1, "Team_AKF")
    tags.add(photos, 4, "Team_AKF")                                # same file: copied once
    tags.add(photos, 2, "augenadler")
    tags.add(photos, 3, "Knödelfee77")
    out = tags.export(photos, ["Team_AKF", "augenadler"], tmp_path / "collage", jpeg=True)
    assert sorted(p.name for p in out) == ["a.jpg", "b.jpg"]       # HEIC converted
    assert Image.open(tmp_path / "collage" / "b.jpg").format == "JPEG"
    out = tags.export(photos, ["knödelfee77"], tmp_path / "c2")    # case does not matter
    assert [p.name for p in out] == ["c.jpg"]


def test_api(server, db):  # noqa: F811
    status, body = _call(f"{server}/api/images/1/tags", "POST", {"tag": " Team_AKF ", "reviewer": "R"})
    assert status == 200 and json.loads(body) == {"tag": "Team_AKF"}
    assert _call(f"{server}/api/images/1/tags", "POST", {"tag": "a,b"})[0] == 400
    assert _call(f"{server}/api/images/99/tags", "POST", {"tag": "x"})[0] == 404
    data = json.loads(_call(f"{server}/api/images")[1])
    assert data["tags"] == ["Team_AKF"] and data["images"][0]["tags"] == ["Team_AKF"]
    assert _call(f"{server}/api/images/1/tags?tag=Team_AKF", "DELETE")[0] == 200
    assert json.loads(_call(f"{server}/api/images")[1])["tags"] == []
