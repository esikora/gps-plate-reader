"""Plate detection and verbatim transcription with a local VLM via the Ollama HTTP API.

Two simple tasks per image:
  1. detect: whole image, downscaled -> per plate: bounding box, four corners (in the reading
     order of the text, so they also give the orientation), confidence, and the text if it is
     readable at this resolution (JSON, because Python computes with the positions)
  2. read:   the plate cut from the full-resolution original and straightened with a
     perspective transform (downscaled only if over the model's token budget)
     -> plain text, line by line, groups separated by blank lines, unsure characters
     marked as 4[7?] and unreadable ones as [?]. No output schema.

The model only transcribes. All interpretation happens in parse_coords.
"""

from __future__ import annotations

import base64
import io
import json
import math
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image, ImageOps
from pillow_heif import register_heif_opener

register_heif_opener()      # own phone photos (HEIC/HEIF) open like any other image

PROMPT_VERSION = "p4"
DEFAULT_URL = "http://localhost:11434"
DETECT_MAX_SIDE = 1024        # task 1: whole image, downscaled
# Task 2: the straightened plate at full resolution, downscaled only above this many image
# tokens. Qwen3-VL turns each 32x32 pixel block into one token; 4096 tokens = about 4.2 MP
# (e.g. 2400 x 1750 px) and leave room in the 8192 token context for prompt and answer.
READ_MAX_TOKENS = 4096
PIXELS_PER_TOKEN = 32 * 32
READ_MIN_SIDE = 768           # tiny plates far away are upscaled to this
CROP_MARGIN = 0.08            # extra border around the plate, relative to its size
NUM_CTX = 8192
NUM_PREDICT = 1024            # output cap; a plate transcription is ~200-400 tokens
DETECT_NUM_PREDICT = 2048     # task 1: JSON with preview text, some models pretty-print it
# Layers offloaded to the GPU. 0 = CPU only: the AMD R9 380 is picked up via Vulkan and
# crashes llama-server (vkQueueSubmit: Invalid queue). Use None (Ollama decides) once an
# NVIDIA card is installed.
NUM_GPU: int | None = 0
TIMEOUT_S = 1800              # CPU inference of a 27B model can take many minutes

DETECT_PROMPT = """\
This photo was taken by a geocacher. Is there a survey or geodetic reference plate in it, \
that is a plaque with printed coordinates (for example a "Kontrollpunkt", "Referenzpunkt" or \
"Vermessungspunkt")? Signs without coordinates do not count. If there is none, return an \
empty list.
A plate is the whole plaque, not a single line or block of text on it: return one entry per \
plaque. Usually there is just one. The plate may fill most of the photo.
For each plate return:
- bbox_2d: its bounding box [x1, y1, x2, y2]
- corners: its four corners as [x, y], starting with the corner where the text begins (top \
left when the text is read normally), then clockwise
- confidence: how sure you are that it is a plate with coordinates: "high", "medium" or "low"
- text: its text exactly as printed, character by character, if it is readable at this \
resolution; otherwise null
All positions are relative to the image and normalized to 0-1000 (0,0 is the top left \
corner)."""

READ_PROMPT = """\
This image shows a survey reference plate, usually German. Transcribe all printed text on it \
exactly as written, character by character: digits, letters, symbols such as ° ' ", decimal \
and thousands separators, spaces and units. Do not convert, round, correct, translate or \
explain anything.
Write each printed line on its own line, in reading order. Put an empty line between \
separate groups or blocks of text.
If you are unsure about a character, write your best guess followed by a question mark in \
brackets, for example 4[7?]. Write [?] for a character you cannot read.
Ignore handwriting, stickers and QR codes. Answer with the transcription only."""

_POINT = {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2}
DETECT_SCHEMA = {
    "type": "object",
    "properties": {"plates": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "bbox_2d": {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 4},
            "corners": {"type": "array", "items": _POINT, "minItems": 4, "maxItems": 4},
            "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
            "text": {"type": ["string", "null"]}},
        "required": ["bbox_2d", "corners", "confidence", "text"]}}},
    "required": ["plates"],
}

# Retry of task 1 when its answer runs away (the preview text repeats itself until Ollama
# aborts or the output cap is hit): the same question without the preview text.
_TEXT_BULLET = DETECT_PROMPT[DETECT_PROMPT.index("- text:"): DETECT_PROMPT.index("All positions")]
DETECT_PROMPT_NO_TEXT = DETECT_PROMPT.replace(_TEXT_BULLET, "- text: always null\n")
DETECT_SCHEMA_NO_TEXT = json.loads(json.dumps(DETECT_SCHEMA))
DETECT_SCHEMA_NO_TEXT["properties"]["plates"]["items"]["properties"]["text"] = {"type": "null"}


def _runaway(e: Exception) -> bool:
    return "repeat limit" in str(e) or "cut off at num_predict" in str(e)


class OllamaError(RuntimeError):
    def __init__(self, message: str, details: dict | None = None):
        super().__init__(message)
        self.details = details          # e.g. thinking/partial answer of a cut-off call


class OllamaClient:
    def __init__(self, base_url: str = DEFAULT_URL, timeout: float = TIMEOUT_S,
                 num_gpu: int | None = NUM_GPU):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.num_gpu = num_gpu

    def options(self, num_predict: int = NUM_PREDICT) -> dict:
        opts = {"temperature": 0, "num_ctx": NUM_CTX, "num_predict": num_predict}
        if self.num_gpu is not None:
            opts["num_gpu"] = self.num_gpu
        return opts

    def _request(self, path: str, payload: dict | None = None) -> dict:
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(self.base_url + path, data=data,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as e:
            raise OllamaError(f"{path}: HTTP {e.code} {e.read().decode(errors='replace')}") from e
        except urllib.error.URLError as e:
            raise OllamaError(f"cannot reach Ollama at {self.base_url}: {e.reason}") from e
        except TimeoutError as e:
            raise OllamaError(f"{path}: no answer within {self.timeout:.0f}s") from e

    def _stream_chat(self, payload: dict) -> dict:
        """/api/chat with streaming: collects the chunks into one response like stream=False.
        If Ollama aborts mid-answer (e.g. "token repeat limit reached"), the OllamaError
        carries the answer so far in details["content"]."""
        req = urllib.request.Request(self.base_url + "/api/chat", data=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json"})
        content, thinking, last = [], [], {}

        def aborted(msg: str) -> OllamaError:
            return OllamaError(f"/api/chat: {msg}", {
                "prompt": payload["messages"][0]["content"].splitlines()[0][:80],
                "content": "".join(content), "thinking": "".join(thinking) or None,
                "stats": {"eval_count": len(content), "done_reason": "aborted"}})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                for line in resp:
                    if not line.strip():
                        continue
                    chunk = json.loads(line)
                    if "error" in chunk:
                        raise aborted(chunk["error"])
                    msg = chunk.get("message") or {}
                    content.append(msg.get("content") or "")
                    thinking.append(msg.get("thinking") or "")
                    last = chunk
        except urllib.error.HTTPError as e:
            err = OllamaError(f"/api/chat: HTTP {e.code} {e.read().decode(errors='replace')}")
            if content:
                err = aborted(str(err).removeprefix("/api/chat: "))
            raise err from e
        except urllib.error.URLError as e:
            raise OllamaError(f"cannot reach Ollama at {self.base_url}: {e.reason}") from e
        except TimeoutError as e:
            raise aborted(f"no answer within {self.timeout:.0f}s") from e
        last["message"] = {"content": "".join(content)}
        if any(thinking):
            last["message"]["thinking"] = "".join(thinking)
        return last

    def unload(self, model: str) -> None:
        """Free the model's RAM now instead of after Ollama's idle timeout."""
        self._request("/api/generate", {"model": model, "keep_alive": 0})

    def version(self) -> str:
        return self._request("/api/version")["version"]

    def digest(self, model: str) -> str | None:
        for m in self._request("/api/tags").get("models", []):
            if model in (m.get("name"), m.get("model")):
                return m.get("digest")
        raise OllamaError(f"model {model!r} is not pulled (ollama pull {model})")

    def chat(self, model: str, prompt: str, image_jpeg: bytes, schema: dict | None = None,
             num_predict: int = NUM_PREDICT) -> tuple[str, dict]:
        """One image + prompt -> answer text, plus timing/token stats."""
        payload = {
            "model": model,
            "messages": [{"role": "user", "content": prompt,
                          "images": [base64.b64encode(image_jpeg).decode()]}],
            "stream": True,          # keeps the partial answer if Ollama aborts the call
            "think": False,
            "options": self.options(num_predict),
        }
        if schema is not None:
            payload["format"] = schema
        try:
            resp = self._stream_chat(payload)
        except OllamaError as e:
            if "think" not in str(e) or "content" in (e.details or {}):
                raise
            payload.pop("think")                 # model without thinking support
            resp = self._stream_chat(payload)
        message = resp.get("message", {})
        content = message.get("content", "")
        stats = {k: resp.get(k) for k in ("total_duration", "load_duration", "prompt_eval_count",
                                          "prompt_eval_duration", "eval_count", "eval_duration",
                                          "done_reason")}
        stats["content_chars"] = len(content)
        if message.get("thinking"):                 # model thought despite think: false
            stats["thinking"] = message["thinking"]
        if resp.get("done_reason") == "length":
            raise OllamaError(f"answer cut off at num_predict={num_predict} tokens "
                              f"(thinking {len(message.get('thinking') or '')} chars, "
                              f"content {len(content)} chars): {content[:200]!r}",
                              {"prompt": prompt.splitlines()[0][:80], "stats": stats,
                               "content": content})
        return content, stats

    def chat_json(self, model: str, prompt: str, image_jpeg: bytes, schema: dict) -> tuple[dict, dict]:
        content, stats = self.chat(model, prompt, image_jpeg, schema, DETECT_NUM_PREDICT)
        try:
            return json.loads(content), stats
        except json.JSONDecodeError as e:
            raise OllamaError(f"model returned invalid JSON: {content[:200]!r}") from e

    def chat_text(self, model: str, prompt: str, image_jpeg: bytes) -> tuple[str, dict]:
        return self.chat(model, prompt, image_jpeg)


# ---------------------------------------------------------------------------
# Images
# ---------------------------------------------------------------------------

def load_image(path: str | Path) -> Image.Image:
    """Load with EXIF orientation applied (phone photos). All pixel coordinates we store
    refer to this upright image."""
    with Image.open(path) as im:
        return ImageOps.exif_transpose(im).convert("RGB")


def _scaled(im: Image.Image, scale: float) -> Image.Image:
    if scale == 1.0:
        return im
    return im.resize((round(im.width * scale), round(im.height * scale)), Image.LANCZOS)


def fit(im: Image.Image, max_side: int, min_side: int = 0) -> Image.Image:
    long_side = max(im.size)
    scale = min(1.0, max_side / long_side) if long_side > max_side else max(1.0, min_side / long_side)
    return _scaled(im, scale)


def fit_tokens(im: Image.Image, max_tokens: int, min_side: int = 0) -> Image.Image:
    """Keep the full resolution unless the image needs more than max_tokens image tokens."""
    pixels = im.width * im.height
    if pixels > max_tokens * PIXELS_PER_TOKEN:
        return _scaled(im, math.sqrt(max_tokens * PIXELS_PER_TOKEN / pixels))
    return _scaled(im, max(1.0, min_side / max(im.size)))


def jpeg(im: Image.Image) -> bytes:
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=92)
    return buf.getvalue()


def box_to_pixels(box: list[float], sent: tuple[int, int], original: tuple[int, int]) -> list[int] | None:
    """Model box -> pixel box in the original image. Boxes are requested normalized to
    0-1000; values above 1000 are taken as pixels of the image that was sent."""
    if len(box) != 4:
        return None
    x1, y1, x2, y2 = box
    x1, x2 = sorted((x1, x2))
    y1, y2 = sorted((y1, y2))
    if max(x2, y2) > 1000:                       # absolute pixels of the sent image
        sx, sy = original[0] / sent[0], original[1] / sent[1]
    else:
        sx, sy = original[0] / 1000, original[1] / 1000
    px = [round(x1 * sx), round(y1 * sy), round(x2 * sx), round(y2 * sy)]
    px = [max(0, min(v, lim)) for v, lim in zip(px, (*original, *original))]
    if px[2] - px[0] < 8 or px[3] - px[1] < 8:
        return None
    return px


def crop_with_margin(im: Image.Image, px: list[int]) -> Image.Image:
    x1, y1, x2, y2 = px
    mx, my = (x2 - x1) * CROP_MARGIN, (y2 - y1) * CROP_MARGIN
    return im.crop((max(0, round(x1 - mx)), max(0, round(y1 - my)),
                    min(im.width, round(x2 + mx)), min(im.height, round(y2 + my))))


def polygon(px: list[int]) -> list[list[int]]:
    x1, y1, x2, y2 = px
    return [[x1, y1], [x2, y1], [x2, y2], [x1, y2]]


def points_to_pixels(points: list, sent: tuple[int, int],
                     original: tuple[int, int]) -> list[list[int]] | None:
    """Four model points (normalized 0-1000, or pixels of the sent image if any value is
    above 1000) -> pixels in the original image."""
    if len(points) != 4 or any(not isinstance(p, list) or len(p) != 2 for p in points):
        return None
    if max(max(p) for p in points) > 1000:
        sx, sy = original[0] / sent[0], original[1] / sent[1]
    else:
        sx, sy = original[0] / 1000, original[1] / 1000
    return [[round(x * sx), round(y * sy)] for x, y in points]


def order_clockwise(pts: list[list[int]]) -> list[list[int]]:
    """Sort the corners clockwise (image y axis points down), keep the model's first corner
    first: it marks where the text begins, i.e. the orientation of the plate."""
    cx = sum(p[0] for p in pts) / 4
    cy = sum(p[1] for p in pts) / 4
    ordered = sorted(pts, key=lambda p: math.atan2(p[1] - cy, p[0] - cx))
    i = ordered.index(pts[0])
    return ordered[i:] + ordered[:i]


def _area(pts: list[list[int]]) -> float:
    return abs(sum(pts[i][0] * pts[i - 1][1] - pts[i - 1][0] * pts[i][1] for i in range(4))) / 2


def _convex(pts: list[list[int]]) -> bool:
    signs = set()
    for i in range(4):
        (x0, y0), (x1, y1), (x2, y2) = pts[i - 2], pts[i - 1], pts[i]
        cross = (x1 - x0) * (y2 - y1) - (y1 - y0) * (x2 - x1)
        if cross:
            signs.add(cross > 0)
    return len(signs) == 1


MIN_CORNER_ANGLE, MAX_CORNER_ANGLE = 40, 140      # degrees, interior angles
MIN_SIDE_RATIO = 0.4                              # shorter / longer of two opposite sides


def _angles(pts: list[list[int]]) -> list[float]:
    out = []
    for i in range(4):
        (ax, ay), (bx, by), (cx, cy) = pts[i - 1], pts[i], pts[(i + 1) % 4]
        v1, v2 = (ax - bx, ay - by), (cx - bx, cy - by)
        n = math.hypot(*v1) * math.hypot(*v2)
        if not n:
            return [0.0]
        cos = max(-1.0, min(1.0, (v1[0] * v2[0] + v1[1] * v2[1]) / n))
        out.append(math.degrees(math.acos(cos)))
    return out


def corners_usable(corners: list[list[int]] | None, box: list[int] | None) -> bool:
    """Corners must form a plausible view of a rectangular plate: convex, interior angles
    40-140 degrees, opposite sides not too different, and (when there is a bounding box) at
    least 30 % of its area with no corner far outside it."""
    if not corners or not _convex(corners) or _area(corners) < 64:
        return False
    if not all(MIN_CORNER_ANGLE <= a <= MAX_CORNER_ANGLE for a in _angles(corners)):
        return False
    sides = [math.dist(corners[i], corners[(i + 1) % 4]) for i in range(4)]
    for a, b in ((sides[0], sides[2]), (sides[1], sides[3])):
        if min(a, b) < MIN_SIDE_RATIO * max(a, b):
            return False
    if box:
        x1, y1, x2, y2 = box
        w, h = x2 - x1, y2 - y1
        if _area(corners) < 0.3 * w * h:
            return False
        if any(not (x1 - 0.2 * w <= x <= x2 + 0.2 * w and y1 - 0.2 * h <= y <= y2 + 0.2 * h)
               for x, y in corners):
            return False
    return True


def _solve(a: list[list[float]], b: list[float]) -> list[float]:
    """Gaussian elimination with partial pivoting (8x8, no numpy needed)."""
    n = len(b)
    m = [row[:] + [v] for row, v in zip(a, b)]
    for col in range(n):
        piv = max(range(col, n), key=lambda r: abs(m[r][col]))
        if abs(m[piv][col]) < 1e-12:
            raise ValueError("degenerate quadrilateral")
        m[col], m[piv] = m[piv], m[col]
        for r in range(n):
            if r != col:
                f = m[r][col] / m[col][col]
                m[r] = [x - f * y for x, y in zip(m[r], m[col])]
    return [m[i][n] / m[i][i] for i in range(n)]


def rectify(im: Image.Image, corners: list[list[int]], margin: float = CROP_MARGIN) -> Image.Image:
    """Cut the quadrilateral (clockwise, starting at the text's top left) out of the image and
    straighten it, keeping the original resolution; margin widens it on every side."""
    cx = sum(p[0] for p in corners) / 4
    cy = sum(p[1] for p in corners) / 4
    k = 1 + 2 * margin
    src = [(cx + (x - cx) * k, cy + (y - cy) * k) for x, y in corners]
    w = round(max(math.dist(src[0], src[1]), math.dist(src[3], src[2])))
    h = round(max(math.dist(src[0], src[3]), math.dist(src[1], src[2])))
    dst = [(0, 0), (w, 0), (w, h), (0, h)]
    # PIL maps each output pixel (x, y) to the input ((ax+by+c)/(gx+hy+1), (dx+ey+f)/(gx+hy+1))
    rows, rhs = [], []
    for (x, y), (u, v) in zip(dst, src):
        rows.append([x, y, 1, 0, 0, 0, -u * x, -u * y])
        rhs.append(u)
        rows.append([0, 0, 0, x, y, 1, -v * x, -v * y])
        rhs.append(v)
    coeffs = _solve(rows, rhs)
    return im.transform((w, h), Image.PERSPECTIVE, coeffs, Image.BICUBIC, fillcolor=(0, 0, 0))


# ---------------------------------------------------------------------------
# Pipeline
# ---------------------------------------------------------------------------

@dataclass
class PlateReading:
    box_px: list[int] | None
    corners_px: list[list[int]] | None          # clockwise from the text's top left
    confidence: str | None                      # task 1: high / medium / low
    preview_text: str | None                    # task 1: text read at low resolution
    text: str                                   # task 2: verbatim transcription
    crop: str                                   # 'perspective' or 'box'
    sent_size: tuple[int, int] | None = None

    @property
    def polygon(self) -> list[list[int]] | None:
        if self.crop == "perspective" and self.corners_px:
            return self.corners_px
        return polygon(self.box_px) if self.box_px else None


@dataclass
class ImageReading:
    plates: list[PlateReading] = field(default_factory=list)
    raw: dict = field(default_factory=dict)         # model answers + stats per task
    duration_ms: int = 0

    def calls(self) -> list[dict]:
        out = [self.raw[k] for k in ("detect_failed", "detect") if k in self.raw]
        return out + list(self.raw.get("read", []))

    def timing(self) -> dict:
        """Ollama's per-call stats (nanoseconds) summed and converted to ms."""
        stats = [c.get("stats") or {} for c in self.calls()]

        def total(key: str, ns: bool = True) -> int | None:
            vals = [s[key] for s in stats if s.get(key) is not None]
            if not vals:
                return None
            return round(sum(vals) / 1e6) if ns else sum(vals)

        return {"model_calls": len(stats), "load_ms": total("load_duration"),
                "prompt_tokens": total("prompt_eval_count", ns=False),
                "prompt_ms": total("prompt_eval_duration"),
                "output_tokens": total("eval_count", ns=False), "output_ms": total("eval_duration")}


_FENCE_RE = re.compile(r"^```[a-z]*\n|\n?```\s*$")


def clean_text(text: str) -> str:
    """Strip a markdown code fence and trailing spaces; keep the line structure."""
    text = _FENCE_RE.sub("", text.strip())
    return "\n".join(line.rstrip() for line in text.splitlines()).strip("\n")


def _reading_score(text: str) -> int:
    """0 = no valid coordinate, 1 = valid, 2 = cross-check passed. Only used to decide whether
    a second crop is worth reading; the stored interpretation is done in extract."""
    from .parse_coords import parse_plate_text
    r = parse_plate_text(text)
    if r.cross_check == "ok":
        return 2
    return 1 if r.best else 0


def read_image(client: OllamaClient, model: str, path: str | Path, mode: str = "two-pass",
               progress=lambda msg: None, *, detect_max_side: int = DETECT_MAX_SIDE,
               read_max_tokens: int = READ_MAX_TOKENS) -> ImageReading:
    if mode != "two-pass":
        raise ValueError(f"unknown mode {mode!r}")
    result = ImageReading()
    try:
        return _read_image(client, model, path, progress, detect_max_side, read_max_tokens, result)
    except OllamaError as e:
        # keep the answers of the calls before the failure for the run's raw_output
        e.details = {**(e.details or {}), "raw": result.raw} if result.raw else e.details
        raise


def _read_image(client, model, path, progress, detect_max_side, read_max_tokens,
                result: ImageReading) -> ImageReading:
    start = time.monotonic()
    im = load_image(path)

    # Task 1: find plates on the downscaled image
    small = fit(im, detect_max_side)
    prompt = DETECT_PROMPT
    try:
        answer, stats = client.chat_json(model, prompt, jpeg(small), DETECT_SCHEMA)
    except OllamaError as e:
        if not _runaway(e):
            raise
        progress(f"detect ran away ({str(e)[:80]}); asking again without preview text")
        details = e.details or {}
        result.raw["detect_failed"] = {"prompt": prompt, "error": str(e),
                                       "stats": details.get("stats") or {},
                                       "answer": details.get("content")}
        prompt = DETECT_PROMPT_NO_TEXT
        try:
            answer, stats = client.chat_json(model, prompt, jpeg(small), DETECT_SCHEMA_NO_TEXT)
        except OllamaError as e2:
            raise OllamaError(f"task 1 (retry without preview text): {e2}", e2.details) from e2
    result.raw["detect"] = {"prompt": prompt, "answer": answer, "stats": stats,
                            "sent_size": small.size}
    found = []
    for p in answer.get("plates", []):
        box = box_to_pixels(p.get("bbox_2d") or [], small.size, im.size)
        corners = points_to_pixels(p.get("corners") or [], small.size, im.size)
        corners = order_clockwise(corners) if corners else None
        if box or corners_usable(corners, None):
            found.append((p, box, corners))
    progress(f"detect: {len(found)} plate(s)")

    # Task 2: read each plate, straightened, at full resolution. If the straightened crop gives
    # no valid coordinate (e.g. corners slightly off), read the plain box crop as well and keep
    # the better reading. Both are kept in raw.
    result.raw["read"] = []
    for p, box, corners in found:
        methods = ["perspective", "box"] if corners_usable(corners, box) else ["box"]
        if not box:
            methods = ["perspective"]
        best = None
        for method in methods:
            crop = rectify(im, corners) if method == "perspective" else crop_with_margin(im, box)
            crop = fit_tokens(crop, read_max_tokens, READ_MIN_SIDE)
            entry = {"prompt": READ_PROMPT, "box_px": box, "corners_px": corners, "crop": method,
                     "sent_size": crop.size}
            finished = True
            try:
                text, stats = client.chat_text(model, READ_PROMPT, jpeg(crop))
            except OllamaError as e:
                if not _runaway(e):
                    raise
                # e.g. ring text around a bronze disc read in circles: keep what came before
                # the abort; the parser decides whether it holds a coordinate
                progress(f"read ran away on the {method} crop ({str(e)[:80]})")
                details = e.details or {}
                text, stats = details.get("content") or "", details.get("stats") or {}
                entry["error"] = str(e)
                finished = False
            result.raw["read"].append({**entry, "answer": text, "stats": stats})
            reading = PlateReading(
                box_px=box, corners_px=corners, confidence=p.get("confidence"),
                preview_text=p.get("text"), text=clean_text(text), crop=method,
                sent_size=crop.size)
            score = _reading_score(reading.text)
            # same score: an answer that finished beats a partial one (image 3: the box crop
            # gave the ring text of a disc, the straightened one ran away)
            if best is None or (score, finished) > best[0]:
                best = ((score, finished), reading)
            if score >= 1:                       # a valid coordinate: no retry needed
                break
        progress(f"read: {best[1].crop} crop {best[1].sent_size[0]}x{best[1].sent_size[1]}")
        result.plates.append(best[1])

    result.duration_ms = round((time.monotonic() - start) * 1000)
    return result
