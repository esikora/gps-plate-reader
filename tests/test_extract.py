import json

import pytest
from PIL import Image, ImageDraw

from gps_plate_reader import extract
from gps_plate_reader.db import SCHEMA_VERSION, connect
from gps_plate_reader.vlm import (
    DETECT_PROMPT, DETECT_PROMPT_NO_TEXT, READ_PROMPT, OllamaError, box_to_pixels, clean_text, corners_usable, fit_tokens,
    order_clockwise, points_to_pixels, read_image, rectify,
)

ROSTOCK_TEXT = """Kontrollpunkt für mobile Navigation

Geografische Koordinaten
Länge: 12°08'07,69422"
Breite: 54°05'18,01434"

UTM-Koordinaten
Zone 32U
Ostwert 705.061,388 m
Nordwert 5.997.896,517 m

Ellipsoidisch 53,363 m
Normalhöhe 14,984 m ü. NHN

Bezugssystem: ETRS89 / WGS84"""

# preview at low resolution: one digit of the latitude seconds misread (18 -> 19, ~31 m)
ROSTOCK_PREVIEW = "Länge: 12°08'07,69422\" Breite: 54°05'19,01434\""


class FakeClient:
    """Answers like a model: one slightly tilted plate in the middle of the image."""

    def __init__(self, plates=True, corners=None, text=ROSTOCK_TEXT, texts=None):
        self.calls = []
        self.plates = plates
        self.corners = corners or [[260, 250], [750, 270], [740, 750], [250, 730]]
        self.texts = list(texts or [text])           # answers of successive read calls

    stats = {"load_duration": 2_000_000, "prompt_eval_count": 1000,
             "prompt_eval_duration": 30_000_000_000, "eval_count": 100,
             "eval_duration": 10_000_000_000}

    def chat_json(self, model, prompt, image_jpeg, schema):
        self.calls.append(prompt)
        assert prompt == DETECT_PROMPT
        plates = [{"bbox_2d": [250, 250, 750, 750], "corners": self.corners,
                   "confidence": "high", "text": ROSTOCK_PREVIEW}] if self.plates else []
        return {"plates": plates}, dict(self.stats)

    def chat_text(self, model, prompt, image_jpeg):
        self.calls.append(prompt)
        assert prompt == READ_PROMPT
        text = self.texts.pop(0) if len(self.texts) > 1 else self.texts[0]
        return f"```\n{text}\n```", dict(self.stats)


@pytest.fixture
def image_file(tmp_path):
    p = tmp_path / "plate.jpg"
    Image.new("RGB", (2000, 1000), "gray").save(p)
    return p


def test_box_to_pixels():
    # normalized 0-1000 -> original pixels
    assert box_to_pixels([250, 100, 750, 900], (1024, 512), (2000, 1000)) == [500, 100, 1500, 900]
    # values > 1000: pixels of the sent image
    assert box_to_pixels([512, 0, 1024, 512], (1024, 512), (2048, 1024)) == [1024, 0, 2048, 1024]
    assert box_to_pixels([10, 10, 11, 11], (1024, 512), (2000, 1000)) is None   # degenerate


def test_points_and_clockwise_order():
    pts = points_to_pixels([[250, 250], [750, 250], [750, 750], [250, 750]], (1024, 512), (2000, 1000))
    assert pts == [[500, 250], [1500, 250], [1500, 750], [500, 750]]
    # mixed-up order is repaired, the first corner (text start) stays first
    assert order_clockwise([[1500, 750], [500, 250], [500, 750], [1500, 250]]) == \
        [[1500, 750], [500, 750], [500, 250], [1500, 250]]


def test_corners_usable():
    box = [500, 250, 1500, 750]
    assert corners_usable([[500, 250], [1500, 250], [1500, 750], [500, 750]], box)
    assert not corners_usable([[500, 250], [1500, 750], [1500, 250], [500, 750]], box)  # crossed
    assert not corners_usable([[500, 250], [600, 250], [600, 300], [500, 300]], box)    # too small
    assert not corners_usable([[0, 0], [1500, 250], [1500, 750], [500, 750]], box)      # outside
    # qwen3-vl:8b-instruct on Rostock (p3): bottom left corner given next to the top left one
    rostock = [[25, 120], [1997, 161], [1997, 1409], [25, 137]]
    assert not corners_usable(rostock, [0, 95, 2021, 1424])
    # a plate photographed obliquely is still fine
    assert corners_usable([[600, 300], [1400, 250], [1450, 800], [550, 700]], box)


def test_rectify_straightens_and_orients():
    # white image, black square marker at the text start of a plate rotated by 90 degrees
    im = Image.new("RGB", (1000, 1000), "white")
    d = ImageDraw.Draw(im)
    d.rectangle([700, 200, 799, 299], fill="black")      # top right in the image
    corners = [[800, 200], [800, 800], [200, 800], [200, 200]]   # text starts top right
    out = rectify(im, corners, margin=0)
    assert out.size == (600, 600)
    assert out.getpixel((40, 40)) == (0, 0, 0)            # marker now at the top left
    assert out.getpixel((560, 560)) == (255, 255, 255)


def test_fit_tokens_keeps_full_resolution():
    assert fit_tokens(Image.new("RGB", (2000, 1300)), 4096).size == (2000, 1300)
    small = fit_tokens(Image.new("RGB", (2900, 2860)), 4096)
    assert small.width * small.height <= 4096 * 1024 and small.width > 2000
    assert max(fit_tokens(Image.new("RGB", (300, 200)), 4096, 768).size) == 768


def test_clean_text():
    assert clean_text("```text\nA\nB  \n\nC\n```") == "A\nB\n\nC"


def test_two_pass(image_file):
    client = FakeClient()
    r = read_image(client, "m", image_file)
    assert client.calls == [DETECT_PROMPT, READ_PROMPT]
    (p,) = r.plates
    assert p.box_px == [500, 250, 1500, 750] and p.crop == "perspective"
    assert p.corners_px[0] == [520, 250] and p.polygon == p.corners_px
    assert p.text == ROSTOCK_TEXT and p.confidence == "high"
    assert r.raw["read"][0]["prompt"] == READ_PROMPT and r.raw["detect"]["prompt"] == DETECT_PROMPT


def test_two_pass_falls_back_to_box(image_file):
    off = [[0, 0], [100, 0], [100, 100], [0, 100]]           # far off the bounding box
    (p,) = read_image(FakeClient(corners=off), "m", image_file).plates
    assert p.crop == "box" and p.polygon == [[500, 250], [1500, 250], [1500, 750], [500, 750]]
    crossed = [[250, 250], [750, 750], [750, 250], [250, 750]]   # repaired by order_clockwise
    (p,) = read_image(FakeClient(corners=crossed), "m", image_file).plates
    assert p.crop == "perspective"


def test_store(image_file):
    conn = connect(":memory:")
    conn.execute("INSERT INTO cache (gc_code, name, imported_at) VALUES ('GCX', 'x', 'now')")
    conn.execute("INSERT INTO reference_point (name) VALUES ('Rostock')")
    conn.execute("INSERT INTO waypoint (code, cache_code, lat, lon, reference_point_id) "
                 "VALUES ('01X', 'GCX', 54.08855, 12.12905, NULL)")
    conn.execute("INSERT INTO waypoint (code, cache_code, lat, lon, reference_point_id) "
                 "VALUES ('17X', 'GCX', 54.088333, 12.135467, 1)")
    conn.execute("INSERT INTO image (cache_code, source, url, file_name, downloaded, local_path) "
                 "VALUES ('GCX', 'listing', 'u', 'f', 1, ?)", (str(image_file),))

    reading = read_image(FakeClient(), "m", image_file)
    extract.store(conn, 1, reading, model="m", digest="abc", runtime="ollama 0", mode="two-pass")

    e = conn.execute("SELECT * FROM extraction").fetchone()
    assert (e["status"], e["model_digest"], e["contains_plate"]) == ("ok", "abc", 1)
    s = json.loads(e["settings"])
    assert s["mode"] == "two-pass" and s["prompt_version"] == "p4" and s["read_max_tokens"] == 4096
    assert (e["model_calls"], e["load_ms"], e["prompt_tokens"], e["prompt_ms"],
            e["output_tokens"], e["output_ms"]) == (2, 4, 2000, 60_000, 200, 20_000)
    p = conn.execute("SELECT * FROM plate").fetchone()
    assert p["quality"] == 1.0 and p["reference_point_id"] == 1
    assert (p["detect_confidence"], p["crop_method"]) == ("high", "perspective")
    assert len(json.loads(p["polygon"])) == 4 and p["plate_text"] == ROSTOCK_TEXT
    assert p["preview_text"] == ROSTOCK_PREVIEW and 25 < p["preview_check_m"] < 40
    coords = conn.execute("SELECT format, valid, lat, reference_point_id FROM coordinate").fetchall()
    assert sorted(c["format"] for c in coords) == ["DMS", "UTM"]
    assert all(c["valid"] == 1 and c["reference_point_id"] == 1 for c in coords)
    img = conn.execute("SELECT contains_plate, extraction_done FROM image").fetchone()
    assert tuple(img) == (1, 1)


def test_quality_drops_with_marked_characters(image_file):
    unsure = ROSTOCK_TEXT.replace("5.997.896", "5.997.8[9?]6")
    (p,) = read_image(FakeClient(text=unsure), "m", image_file).plates
    assert extract.quality(p, extract.parse(p)) == 0.8


def test_store_no_plate_and_error(image_file):
    conn = connect(":memory:")
    conn.execute("INSERT INTO cache (gc_code, name, imported_at) VALUES ('GCX', 'x', 'now')")
    conn.execute("INSERT INTO image (cache_code, source, url, file_name) VALUES ('GCX', 'listing', 'u', 'f')")
    reading = read_image(FakeClient(plates=False), "m", image_file)
    extract.store(conn, 1, reading, model="m", digest=None, runtime="r", mode="two-pass")
    extract.store(conn, 1, None, model="m", digest=None, runtime="r", mode="two-pass", error="boom")
    assert [r[0] for r in conn.execute("SELECT status FROM extraction ORDER BY 1")] == ["error", "no_plate"]
    assert conn.execute("SELECT contains_plate FROM image").fetchone()[0] == 0


def test_migration_from_v5(tmp_path):
    import sqlite3
    db = tmp_path / "old.sqlite"
    old = sqlite3.connect(db)
    old.executescript("""   -- the tables v6 changes, as they were in v5
        CREATE TABLE reference_point (reference_point_id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE,
            official_name TEXT, city TEXT, state TEXT, country TEXT NOT NULL DEFAULT 'DE', operator TEXT,
            status TEXT, official_lat REAL, official_lon REAL, official_system TEXT,
            official_source TEXT, notes TEXT);
        CREATE TABLE plate (plate_id INTEGER PRIMARY KEY, extraction_id INTEGER NOT NULL,
            image_id INTEGER NOT NULL, polygon TEXT, quality REAL, title TEXT, plate_text TEXT,
            reference_point_id INTEGER, detect_confidence TEXT, preview_text TEXT, crop_method TEXT,
            preview_check_m REAL);
        CREATE TABLE coordinate (coordinate_id INTEGER PRIMARY KEY, origin TEXT NOT NULL,
            image_id INTEGER, plate_id INTEGER, log_id INTEGER, reference_point_id INTEGER,
            source_text TEXT NOT NULL, format TEXT, coord_system TEXT, epsg INTEGER, parsed TEXT,
            lat REAL, lon REAL, valid INTEGER, parse_error TEXT, cross_check_m REAL);
        CREATE VIEW v_image_latest AS SELECT plate_id FROM plate;
        INSERT INTO reference_point (name) VALUES ('Rostock');
        PRAGMA user_version = 5;""")
    old.close()
    conn = connect(db)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert {"place_check", "place_note"} <= {r[1] for r in conn.execute("PRAGMA table_info(coordinate)")}
    cols = {r[1] for r in conn.execute("PRAGMA table_info(plate)")}
    assert {"cross_check", "warnings", "reading_status", "link_method", "group_check",
            "pixel_quality", "pixel_class"} <= cols      # v12
    assert conn.execute("SELECT origin FROM reference_point").fetchone()[0] == "listing"
    assert "reading_status" in {r[1] for r in conn.execute("PRAGMA table_info(v_image_latest)")}
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert {"match_template", "visual_match"} <= tables                                   # v14


def test_retry_with_box_crop_when_straightened_crop_fails(image_file):
    client = FakeClient(texts=["[?]", ROSTOCK_TEXT])
    r = read_image(client, "m", image_file)
    assert client.calls == [DETECT_PROMPT, READ_PROMPT, READ_PROMPT]
    assert [c["crop"] for c in r.raw["read"]] == ["perspective", "box"]
    (p,) = r.plates
    assert p.crop == "box" and p.text == ROSTOCK_TEXT
    assert r.timing()["model_calls"] == 3


def test_no_retry_when_first_reading_is_good(image_file):
    client = FakeClient()
    read_image(client, "m", image_file)
    assert len(client.calls) == 2


def test_reparse_replaces_coordinates(image_file):
    conn = connect(":memory:")
    conn.execute("INSERT INTO cache (gc_code, name, imported_at) VALUES ('GCX', 'x', 'now')")
    conn.execute("INSERT INTO image (cache_code, source, url, file_name) VALUES ('GCX', 'listing', 'u', 'f')")
    reading = read_image(FakeClient(text="Breite: 54°05'18,01434\"\nLänge: 12°08'07,69422\""), "m", image_file)
    extract.store(conn, 1, reading, model="m", digest=None, runtime="r", mode="two-pass")
    conn.execute("UPDATE plate SET plate_text = ?", (ROSTOCK_TEXT,))      # as if parsed by an older parser
    changed = extract.reparse(conn)
    assert [(c[2], c[3]) for c in changed] == [("DMS", "DMS + UTM, cross-check 0.00 m")]
    assert conn.execute("SELECT count(*) FROM coordinate").fetchone()[0] == 2
    assert conn.execute("SELECT quality FROM plate").fetchone()[0] == 1.0
    assert extract.reparse(conn) == []


class RunawayDetectClient(FakeClient):
    """Task 1 repeats itself in the preview text; the retry without preview works."""

    def chat_json(self, model, prompt, image_jpeg, schema):
        if prompt == DETECT_PROMPT:
            self.calls.append(prompt)
            raise OllamaError("/api/chat: HTTP 500 prediction aborted, token repeat limit reached")
        assert prompt == DETECT_PROMPT_NO_TEXT
        assert schema["properties"]["plates"]["items"]["properties"]["text"] == {"type": "null"}
        self.calls.append(prompt)
        plates = [{"bbox_2d": [250, 250, 750, 750], "corners": self.corners,
                   "confidence": "high", "text": None}]
        return {"plates": plates}, dict(self.stats)


def test_detect_retries_without_preview_text(image_file):
    client = RunawayDetectClient()
    reading = read_image(client, "m", image_file)
    assert client.calls[:2] == [DETECT_PROMPT, DETECT_PROMPT_NO_TEXT]
    assert "repeat limit" in reading.raw["detect_failed"]["error"]
    (p,) = reading.plates
    assert p.preview_text is None and "54°05'18,01434" in p.text
    assert reading.timing()["model_calls"] == 3       # failed detect, detect, read


def test_detect_other_errors_are_not_retried(image_file):
    class Down(FakeClient):
        def chat_json(self, *a):
            raise OllamaError("cannot reach Ollama")
    with pytest.raises(OllamaError):
        read_image(Down(), "m", image_file)


class RunawayReadClient(FakeClient):
    """Task 2 repeats itself on every crop (ring text of a bronze disc)."""

    def chat_text(self, model, prompt, image_jpeg):
        self.calls.append(prompt)
        raise OllamaError("/api/chat: prediction aborted, token repeat limit reached",
                          {"content": "KONTROLLPUNKT FÜR NAVIGATIONSGERÄTE " * 3, "stats": {}})


def test_runaway_read_keeps_the_partial_text(image_file):
    client = RunawayReadClient()
    reading = read_image(client, "m", image_file)
    (p,) = reading.plates
    assert p.text.startswith("KONTROLLPUNKT FÜR NAVIGATIONSGERÄTE")
    assert [r["crop"] for r in reading.raw["read"]] == ["perspective", "box"]
    assert all("repeat limit" in r["error"] for r in reading.raw["read"])


def test_finished_answer_beats_a_runaway_one_without_coordinates(image_file):
    class FirstRunsAway(FakeClient):
        def chat_text(self, model, prompt, image_jpeg):
            self.calls.append(prompt)
            if len(self.calls) == 2:                  # detect, then the straightened crop
                raise OllamaError("prediction aborted, token repeat limit reached",
                                  {"content": "1000000000", "stats": {}})
            return "BUNDESAMT FÜR KARTOGRAPHIE\nNAVIGATIONSSCHEIBE", dict(self.stats)
    (p,) = read_image(FirstRunsAway(), "m", image_file).plates
    assert p.crop == "box" and p.text.startswith("BUNDESAMT")


def test_runaway_detect_retry_failing_names_the_task(image_file):
    class Twice(FakeClient):
        def chat_json(self, *a):
            raise OllamaError("prediction aborted, token repeat limit reached")
    with pytest.raises(OllamaError, match=r"task 1 \(retry"):
        read_image(Twice(), "m", image_file)


def test_failed_image_keeps_the_answers_before_the_failure(image_file):
    class ReadDown(FakeClient):
        def chat_text(self, *a):
            raise OllamaError("cannot reach Ollama")
    with pytest.raises(OllamaError) as exc:
        read_image(ReadDown(), "m", image_file)
    assert exc.value.details["raw"]["detect"]["answer"]["plates"]
