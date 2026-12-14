# Plate reading

How a photo becomes a transcription of its plate (`vlm.py`, `extract.py`). Overview: [README-DEV](../README-DEV.md#how-it-works); what happens with the text: [parsing.md](parsing.md).

Earlier prompt versions (p1, p2) asked for detection, transcription and a field structure in
one answer. p2 read every digit of both sample plates correctly, but grouped the fields so
oddly that the parser failed. Since p3 the work is split into two simple tasks, and the
answer format of the reading task is free.

## Task 1: detect (whole image, longest side 1024 px)

Prompt `DETECT_PROMPT` in `vlm.py`, answer as JSON (schema enforced by Ollama):
- `bbox_2d`: bounding box; `corners`: four corners, starting where the text begins, then
  clockwise (this gives the orientation); both normalized to 0–1000
- `confidence`: high / medium / low that it is a plate with coordinates
- `text`: the text if readable at this resolution (the *preview*)

An empty list means no plate. One entry per plaque (p4: models listed every text block as a
plate before).

## Crop

- The corners are checked (`corners_usable`): convex, angles 40–140°, opposite sides at
  least 0.4 of each other, covering at least 30% of the bounding box and not more than 20%
  outside it.
- Usable corners: **perspective crop**: the plate is straightened by a perspective
  transform, so the text is upright and rectangular. Otherwise: **box crop** (bounding box
  plus 8% margin).
- The crop is sent at **full resolution**, downscaled only above 4096 image tokens (Qwen:
  ~1 token per 32×32 px, i.e. ~4.2 MP); tiny plates are upscaled to 768 px.

## Task 2: read (the crop)

Prompt `READ_PROMPT`: plain transcription, one printed line per line, an empty line between
groups, `4[7?]` for an unsure character, `[?]` for an unreadable one; handwriting, stickers
and QR codes are ignored. No output schema.

**Runaway detection:** sometimes the preview text of task 1 repeats itself until Ollama
aborts ("token repeat limit reached") or the output cap is hit (image 20: an invented
instruction list, 2048 tokens, 4.5 min). Then task 1 is asked once more with the preview
text forced to null (`DETECT_PROMPT_NO_TEXT`, schema `"text": null`). The failed attempt is
kept in `raw_output` as `detect_failed` and counts in the timings. Successful images are not
affected, so `PROMPT_VERSION` stays p4. If the retry runs away as well, the error names
task 1.

**Runaway reading:** task 2 can loop too, typically on the ring text of the old bronze discs
(Rostock), which carry no coordinates. Then the text generated before the abort is the
reading of that crop (the parser decides whether it holds a coordinate; the error is kept in
its `raw.read` entry), the box crop is tried as usual, and the image is stored instead of
failing as a whole. Failed images would otherwise be retried in every run and fail again
(temperature 0).

**Partial answers are kept:** the client streams every answer (`stream: true`), so when
Ollama aborts a call ("token repeat limit reached", timeout) the text so far is still there.
It ends up in `raw_output`: in `detect_failed` / `read` entries, and for an image that fails
as a whole together with the answers of its earlier calls (`raw`).

If the perspective crop yields no valid coordinate, the plate is read again from the box
crop (a wrong first corner turns the text sideways). The better reading is kept.

## Model settings

Temperature 0, `think: false`, context 8192, output caps 1024 (read) / 2048 (detect),
`num_gpu` 0 on this PC (machine-specific: its AMD card crashes Ollama; with an NVIDIA card use `--num-gpu -1`, see [ollama-setup.md](ollama-setup.md)). Thinking variants are avoided: `qwen3-vl:8b`
thinks despite `think: false` (35 min per image); see [ollama-setup.md](ollama-setup.md).

## Pixel quality (stored and shown, not yet used by any rule)

A measure of how much detail the photo holds for the plate. Small, blurred or distant plates
are where the model invents complete, plausible coordinates without marking any character as
unsure ([model-evaluation.md](model-evaluation.md)); upscaling tiny crops to 768 px adds no
detail but the model still reads them confidently. `[?]` markers almost never appear, and
the cross-check only helps when a plate carries two formats. A pixel-quality indicator is
an independent signal against hallucination and misreading.

**Computed deterministically in Python** (OpenCV, Pillow) from the original image and the
stored plate `polygon`, not from the sent (possibly upscaled) crop. Like the parser it can
be recomputed for all stored plates without re-running the model.

Metrics:
1. **Character height in original pixels** (strongest signal), measured on the straightened
   plate (see "as built" below). Plate height alone is not enough (layouts differ).
   Starting guess: < ~8 px unreadable, ~8–15 px digits at risk, > ~20 px readable.
2. **Sharpness:** stroke edge strength (variance of the Laplacian or edge width) normalised
   by contrast; catches focus and motion blur that a high resolution hides.
3. **Compression:** JPEG quality factor estimated from the quantization tables
   (`Image.quantization`); messenger and geocaching.com uploads are often downscaled and
   recompressed. Locally: 8×8 block artefacts inside the plate region.
4. **Contrast and glare:** text/background contrast (engraved metal is often low) and
   saturated highlight areas that wipe out parts of the plate.

Combined into an *effective resolution* (character height reduced by blur and compression)
and a class `unreadable` / `impaired` / `readable`, plus the raw metrics as JSON. The
three classes match the ground-truth field "coordinates legible: no / partly / yes"
([ground-truth.md](ground-truth.md)), so thresholds are calibrated on data, not guessed.

**Use:**
- `unreadable` and a parsed coordinate: very likely invented; does not create a physical
  plate on its own, top review priority.
- `impaired`: one-digit repairs ([parsing.md](parsing.md)) are a plausible misreading
  (input for digit repair stage 2).
- `readable` and a mismatch: rather a printing error or a parser problem than the image.
- Another factor in the `quality` heuristic.

**Painted-over plates** (lines or paint across digits) are harder:
- *Per-line quality map:* the text lines from metric 1 are scored separately; a coordinate
  line with clearly lower contrast or broken strokes than the others is flagged. On
  perspective crops the lines map to the parsed coordinate lines by order, so digit
  repairs could be limited to the impaired line.
- *Stroke detection:* paint or marker is usually saturated colour on grey/bronze metal
  (colour outliers in the plate region); long straight strokes across the text direction
  (Hough lines). Prone to false alarms from scratches, shadows and engraved frames.
- Until the frequency is known, an "obstructed" flag in the ground truth is cheaper than a
  detector.

**Step 1 as built** (`pixel_quality.py`, `uv run pixel-quality`): the plate is straightened
from its stored polygon at original resolution (`rectify`, no margin).
- *Character height:* a horizontal row profile failed (scratched metal, text covering only
  part of each row). Instead: local threshold that follows the local contrast
  (Sauvola-like, dark and light text), connected components shaped like a glyph (merged
  letters allowed, only the height counts), kept only if at least 2 neighbours of similar
  height share their top *and* bottom line close beside them. `char_px` is the median
  height weighted by box area, so leftover texture blobs weigh little.
- *Plates on their side* (PQ v2): a phone held flat over a plate may store the wrong
  orientation, the straightened plate then lies on its side and its vertical text forms
  no rows (own photo IMG_0402: 10 specks of 11 px upright → `impaired`; 93 characters of
  77 px turned). The search is repeated on the plate turned by 90°; the turn wins with 3×
  the characters and at least 20. Taking simply the larger count changed 53 classes, most
  by chance rows on small or noisy plates (0–5 characters either way) and a dot map read
  as vertical rows (image 9); with the rule 2 changed, both plates lying on their side.
- *Edge width:* (p95 − p5 of the grey values) / 99.5th percentile of the pixel gradient.
- *Plate size* `plate_px` = √(width × height) as a baseline without text detection.
- Provisional classes: unreadable if `char_px` < 8 or `effective` < 4, impaired below
  15 / 8, readable above; `unknown` if no text rows are found.

Findings (469 plates of the full run, medians):

| Group | n | plate_px | char_px | effective | unreadable/impaired/readable/unknown |
|---|---|---|---|---|---|
| cross-check ok | 129 | 895 | 20 | 11.7 | 2/41/85/1 |
| cross-check mismatch | 42 | 539 | 13 | 9.0 | 6/16/16/4 |
| one-digit repair hint | 11 | 617 | 16 | 8.6 | 1/4/5/1 |
| set aside (valid, no plate) | 44 | 303 | 11 | 6.6 | 14/13/8/9 |
| no valid coordinate | 191 | 163 | 11 | 7.3 | 36/34/39/82 |
| truth: legible no | 7 | 167 | 10 | 5.1 | 1/2/0/4 |
| truth: invented | 4 | 195 | 8 | 4.7 | 1/1/0/2 |

- The metrics separate the groups: a passed cross-check has about twice the character
  height of set-aside (mostly invented) readings; no plate judged "legible: no" comes out
  readable.
- **JPEG quality carries no signal:** nearly all photos are re-encoded at quality 75–80 on
  upload, so the local block artefacts would have to be measured instead (not done).
- The two "unreadable" plates with a passed cross-check (images 185, 261) have 7 px
  characters with very sharp edges: the unreadable threshold is probably lower.
- Kassel (image 465, right one-digit repair) is classed unreadable, Weida, Diesdorf and
  Erfurt-Nord impaired: consistent with misread digits.
- 99 plates are `unknown` (no text rows), mostly tiny or without printed text.

**Text sizes.** Plates mix headings, coordinates and fine print, and the coordinates are
not always the smallest text (Leipzig, image 113: fine print 14 px, coordinates ~28 px,
heading 35 px). So the characters are grouped into rows (union of linked neighbours) and
the rows into sizes (rows within 25% of the size's smallest row); `sizes` lists
`[height, characters, rows]` per size, and `small_px` is the smallest size with at least 6
characters (blobs: merged letters count once, so small fine print may fall short). Which
single value works best (469 plates; area under the curve for cross-check `ok` vs set
aside, and the share of plates below 8 px per group):

| Value | AUC ok > set aside | < 8 px: ok / mismatch / one-digit repair / set aside |
|---|---|---|
| `char_px` (area-weighted median, all text) | 0.76 | 2% / 14% / 9% / 25% |
| smallest size (≥ 6 characters) | 0.64 | 22% / 31% / 45% / 11% |
| size with most characters | 0.71 | 12% / 29% / 36% / 11% |
| largest size | 0.73 | – |

- `char_px` separates invented readings best, so it drives the class.
- The smallest size is a different signal: small text is present on 22% of `ok` plates but
  45% of the one-digit repair plates. It points to misread digits, not to invented plates.
  Both are stored; the review page shows all sizes so the reviewer sees which text is small.
- Which size the coordinates have is not known. Possible ways: rows of digit-shaped glyphs
  (equal height and width, separated by `.`/`,`), or matching the number of characters per
  row with the transcribed coordinate lines.

**Storage** (schema v12): `plate.pixel_quality` (JSON metrics with the measuring version
`v` = `PQ_VERSION`) and `plate.pixel_class`. `extract-plates` measures new plates;
`reparse-plates` and `pixel-quality` measure plates without metrics or with an older `v`
(~0.2 s per plate) and set every class from the stored metrics, so a threshold change needs
no new measurement. The review page shows the class as a chip, a line per reading and the
filter "low pixel quality".

**Order:** (1) script that computes metrics 1–3 for all stored plates, no schema change (done;
stored and shown since schema v12);
(2) compare with ground-truth "legible" and with outcomes as proxy labels (cross-check `ok`
≈ readable, the set-aside invented readings ≈ unreadable); (3) if they separate: schema
column, recomputed by `reparse-plates`, used in `quality` and the physical-plate rules;
(4) painted-over plates as a ground-truth flag first.

## Options for later (not implemented)

Added only when test images show the need:
- **Corner bounding rectangle as box fallback** (`vlm.read_image`): a plate is currently
  dropped if the model returns no usable `bbox_2d` and its corners fail `corners_usable`.
  Then the axis-aligned rectangle around the corners could serve as the box crop instead.
  Look for: detections with corners but an invalid/missing box (raw `detect.answer`).
- **Rotate and retry** when task 2 finds no usable coordinate on a straightened crop
  (wrong first corner → plate sideways/upside down): read again rotated by 180° (90°/270°),
  keep the reading whose cross-check passes.
- **Orientation classifier** instead of trusting the first corner: Tesseract OSD or a
  PaddleOCR orientation model (0/90/180/270°, milliseconds on the CPU).
- **Second independent reader** (e.g. PaddleOCR) on the same crop: agreeing digits = strong
  confidence, differing characters point to the ones to check. Test plan:
  [ocr-second-reader.md](ocr-second-reader.md).
- **YOLO plate detector** (OBB/pose variant for corners) trained on checked VLM boxes,
  to replace task 1 (~90 s per image on the CPU) once a few hundred plates are labelled.
