# PaddleOCR as second reader: test plan

Status: **done (Nov 2026), not adopted**: agreement with the VLM is reliable and it invents
nothing, but it settles too few plates and is too slow. Results and decision:
[model-evaluation.md](model-evaluation.md#paddleocr-as-second-reader-nov-2026). Option
"Second independent reader" in
[plate-reading.md](plate-reading.md#options-for-later-not-implemented). The tool
(`ocr_check.py`, `tools/paddleocr_read.py`) is on branch `paddleocr-test`.

## Question

Does a classic OCR engine, run on the same plate crops as the VLM, add information that the
VLM reading and the cross-checks do not already give? Concretely:

1. **Accuracy:** how often does PaddleOCR read the coordinate values of a plate correctly?
2. **Agreement as signal:** if VLM and OCR agree on a value, is it right? If they differ,
   does the differing digit point at the VLM's misread digit?
3. **Open plates:** can it settle readings the VLM leaves open: `conflict` (own cross-check
   failed) and `single` (one format only, nothing to check against)?
4. **Cost:** time per crop on this CPU, install size, Windows support.

The OCR only reads. As with the VLM, its text goes through `parse_coords.py`, and Python
decides.

## Data (state Nov 2026)

| Set | Plates | Reference | Measures |
|---|---|---|---|
| **A** ground truth, coordinates legible | 18 `yes` + 12 `partly` (30 plates in 32 reviewed photos) | reviewed text and position | exact accuracy, per digit |
| **B** VLM reading `confirmed` | 130 readings | own cross-check passed: digits almost certainly right | accuracy on a larger set (proxy) |
| **C** VLM reading `conflict` / `single` | 37 / 118 readings | none, or other photos of the plate | what OCR would settle |
| **D** ground truth, not legible / no coordinates | 8 + 3 | must not produce a coordinate | false readings |

Breakdown by `pixel_class` (readable / impaired / unreadable / unknown) in every set, to see
whether OCR helps where the VLM struggles or only where it is good anyway.

## Setup

- PaddleOCR 3.x (PP-OCRv5 detection + recognition), CPU, latin model (German umlauts,
  `°`, `'`, `"`); text-line orientation on, which also tests the "orientation classifier"
  option. First check that `paddlepaddle` has CPU wheels for Windows and Python 3.12.
- ~~Optional dependency group `ocr`~~: PaddleOCR pins `opencv-contrib-python` 4.10, the
  project uses `opencv-python-headless` 5.1, and both install `cv2`. So the OCR runs in
  its own environment (`uv run --script tools/paddleocr_read.py`, inline dependencies);
  crops and results are exchanged as files.
- **Crops:** the same as task 2, rebuilt from `plate.polygon` (`vlm.rectify` for the
  perspective crop, `vlm.crop_with_margin` for the box crop, per `plate.crop_method`). No
  VLM call is needed. Variant for set A: crops from the ground-truth `region`, to separate
  detection errors from reading errors.
- **Text:** the recognised text boxes in reading order (top to bottom, left to right), one
  box per line (joining the boxes of a printed row breaks two-column plates), then
  `parse_coords.parse_plate_text`. Keep the per-box confidences.

## Script

`ocr_check.py` with a command `ocr-plates`, a test tool on branch `paddleocr-test` (not in main):

    uv run ocr-plates crops --set truth|confirmed|open|all [--ids ...] --out data/ocr/crops
    uv run --script tools/paddleocr_read.py data/ocr/crops/manifest.json data/ocr/paddle.json
    uv run ocr-plates report data/ocr/paddle.json --manifest data/ocr/crops/manifest.json [--details]

- Writes one JSON per run to `data/ocr/` (not in git): settings, version, per plate the
  lines with boxes and confidences, the parsed coordinates, the cross-check and the
  time taken. **No schema change** until the test has decided.
- The report compares with the VLM reading and the reference, per set:
  - plate has a valid coordinate (OCR / VLM / both);
  - own cross-check passes (OCR / VLM);
  - distance to the reference position, or "same value as the reference";
  - per coordinate field (latitude, longitude, easting, northing), the digits that differ
    between OCR and VLM, and which of them is right (sets A, B);
  - set C: OCR reading passes the cross-check, OCR agrees with one of the two conflicting
    values, or OCR repairs one (`repair.py` on its text);
  - set D: coordinates that OCR produces but should not;
  - seconds per crop.

## Decision

Worth building into the pipeline if all hold:

- **Agreement is reliable:** in sets A and B, a value read alike by VLM and OCR is right in
  at least 99 % of the fields.
- **It settles open plates:** in set C at least 10–15 readings become `confirmed` by an OCR
  reading that passes the cross-check, or by agreement with one side of a conflict, and
  none of those contradicts set A.
- **Few false readings:** in set D no coordinate that would pass a check.
- **Cost:** below about 10 s per crop on the CPU (the VLM needs ~100 s for task 2).

Otherwise the findings go into [model-evaluation.md](model-evaluation.md) and the option
stays closed.

## If it is worth it (later, separate design)

- Store OCR runs like VLM runs: `extraction` rows with model `paddleocr-<version>`, plates
  linked to the VLM plate they were read from, so `sightings` and the estimate count them as
  a second reading.
- Use differing digits as repair hints and review priority, not as an automatic change of
  the VLM's text (the text read is never changed).
- Reconsider the VLM's task 2 for plates OCR reads with a passing cross-check (time).

## Steps

1. Install check (wheels, model download), 5 crops by hand: does the output look usable?
2. `ocr_check.py` with crops from the database and set selection; run sets A and D.
3. Report against ground truth; if accuracy in set A is clearly poor, stop here.
4. Run sets B and C (about 300 crops), report, decide.
5. Write the findings into `model-evaluation.md`; update the backlog.
