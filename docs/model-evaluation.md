# Model evaluation

Which vision language model to use for reading the plates, and whether a second model is
worth running when the first one fails. All runs on the CPU (i5-6600, 32 GB DDR4-2133,
Ollama 0.40.16, `num_gpu` 0), temperature 0, thinking off. Setup and model versions:
[ollama-setup.md](ollama-setup.md); pipeline: [README-DEV](../README-DEV.md#how-it-works).

Status: November 2026, prompt p4, 7 + 25 test images. Re-check these conclusions after
the full run or a hardware change (RTX 3060 planned).

## Candidates

| Model | Type | Status |
|---|---|---|
| `qwen3.5:35b-a3b` | MoE, 3B parameters active per token, 22 GB | **recommended main model** |
| `qwen3.8:27b` | dense, newest generation, 17 GB | tested as quality reference and fallback: not recommended |
| `qwen3-vl:8b-instruct` | dense, previous generation, 6 GB | samples only; possible third reader |
| `qwen3-vl:8b` (default tag) | thinking variant | dropped: thinks despite `think: false`, ~35 min per image (decision in ollama-setup.md) |
| `qwen3.6:35b-a3b`, `qwen3-vl:30b`, `qwen3-vl:4b` | | not tested |

## How readings are judged

No hand-labelled test set is needed for most plates:
- **Own cross-check:** most plates print geographic and UTM coordinates. If both convert to
  the same point (within the printed precision), every digit of both is almost certainly
  right. A mismatch is almost always a misread digit.
- **Other photos of the same plate** (sighting groups) confirm or outvote a reading.
- **By eye** for the disputed cases below: the printed values were read from the photo and
  checked against each other with pyproj.

## Results

### Sample plates (Rostock, Meißen; [ground truth](parsing.md#ground-truth-the-two-sample-plates))

| Model | Rostock | Meißen | Time per image | Notes |
|---|---|---|---|---|
| `qwen3.5:35b-a3b` | correct, cross-check ok | correct, cross-check ok | 436 s / 445 s | ignores handwriting; ~8.6 output tokens/s |
| `qwen3-vl:8b-instruct` | correct | correct | 573 s / 672 s | also transcribes handwriting and note card; ~4 tokens/s |

### First database run: `qwen3.5:35b-a3b`, 23 random images

- 14 plates with coordinates in 13 images. 9 images without coordinates were recognized
  as such (logbooks, handwriting, signs), 1 image without any plate.
- 1 error: the model repeated itself until Ollama aborted (image 195).
- After the parser extensions, 7 plates pass their own cross-check, 4 mismatch (all real
  misreads), 2 have one format only.
- Time: ~210 s per image on average (40–451 s). Whole image detection ~80 s; the reading
  depends on the crop size (images with small plates are fast).
- Sighting groups (including the `qwen3.8:27b` readings below): 11 physical plates
  (5 listed, 6 discovered); 9 confirmed, 1 single, 1 conflict.

### Full run, batch 1: images 1–26 in order (25 images)

- 59 min, ~142 s per image (24–369 s); faster than the random sample because many log
  photos show small plates or none.
- 16 plates with coordinates, all linked; 3 images without plate; 4 detections without
  coordinates (signs, a geocoin, a city plaque without coordinates).
- 3 errors, all runaway answers: two bronze discs without coordinates (1, 3: repeat limit)
  and a Hessen plate (20: detection preview text looped until the 2048-token cap). Fixed by
  retrying the detection without preview text (see [plate-reading.md](plate-reading.md)).
- 3 plates were only half parsed (labels in brackets on their own line, `B`/`L` after the
  angle, `East =`/`North =` next to geocentric X/Y/Z); fixed in the parser. One of them
  (Berlin, image 13) then shows a real misread: 103 m between DMM and UTM.
- Sighting groups after this batch: 23 physical plates (8 listed, 15 discovered); 18
  confirmed, 3 single, 2 conflict. Every plate photographed twice so far agrees.

### Full run, batch 2 (overnight): first findings

- The detection retry recovered image 20 (Hessen plate). Its reading still has misread digits,
  among them the zone (`22` for `32`): a South American position that won the estimate tie.
  Fixed by a plausibility rule in the sighting groups: an unverified single detection farther
  than 50 km from every known plate, or one contradicting the state/place named on its plate,
  takes no part in linking or the estimate (after 70 images: 5 sightings kept out, all
  misreads; see [physical-plates.md](physical-plates.md)).
- Images 1, 3, 48, 56 (all the Rostock bronze disc, no coordinates) still failed with the
  repeat limit, presumably in task 2 (failed calls stored no answer then). Answers are now
  streamed, so the text before an abort is kept, and a runaway reading no longer fails the
  image, so these images are not retried in every run.

### Full run, batches 3 and 4 (images 78–360, 260 images)

- No errors; median 108 s per image overnight (7.2 h for 200 images). Disc photos no longer
  fail: 21 runaway readings were kept as partial text.
- **Invented plates:** for small, blurred or distant plates the model often returns a complete,
  plausible plate text with invented coordinates (`12,34"`, `234.567`, round seconds, dates
  like 01.01.2020, "Musterstadt"), never marking uncertainty. Most do not parse; those that do
  became physical plates through the 50 km rule. Now a single unverified reading needs a place
  named on the plate itself ([physical-plates.md](physical-plates.md)).
- Real far-away plate: the Japanese geodetic origin in Tokyo (image 245, Japanese labels).

### Full run, final batch (images 355–482, 122 images) and totals

- No errors, no runaway readings; 4.5 h, median 112 s per image (28–456 s).
- 113 plates, 67 with a valid coordinate; 54 linked, 13 set aside. Of the 13, 11 are
  invented or garbled (e.g. `50,123456° N / 8,765432° E` under "Landeshauptstadt Kiel",
  a Brandenburg plate whose Frankfurt (Oder) digits were shuffled into a Berlin position).
  The plate-place rule worked as intended. One real plate was lost: image 465 (Kassel). Its
  UTM matches the geographic value exactly except for the longitude degree (`5°` for `9°`),
  but the plate names no place, so the single reading waits for a second photo.
- **Digit confusions** decide most cross-check mismatches: 6↔8 (Wandlitz northing and
  easting, Erfurt-Nord northing), 5↔8 (Spechtsbrunn easting), 9↔5 (Kassel degree). The worn
  Frankfurt (Oder) plate (`469840,17`, the 9 barely visible) was read `468540,17` in two
  different photos. So agreement between photos is strong evidence, but not proof.
- **Misread copies of known plates become new physical plates.** A single unverified reading
  passes the plate-place rule if the plate names its town, so a misread Hannover, Potsdam or
  Spechtsbrunn plate is accepted as a new plate a few km from the real one. About 16 of the
  37 `single`/`conflict` discovered plates are such copies: Hannover 7, Potsdam 3,
  Erfurt-Nord 2, and one each for Spechtsbrunn, Neumünster and Magdeburg (Diesdorf), plus
  one 110 m from its plate, just beyond `CLUSTER_M`.
- Parser: `Ostwert, Zone 33U: 468540,17 m` (comma after the label) was not parsed; fixed.
  The reading (Frankfurt (Oder), image 380) says zone 35U instead of 33U, so it stays set
  aside (Belarus).
- **Digit repair hints** (after the run): 13 of 46 cross-check mismatches have a unique
  repair (Kassel 5→9, Spechtsbrunn 8→5, Erfurt-Nord 8→6, Wandlitz 8→6 twice, Diesdorf 8→5
  (`24,503"` on the photo) …); 26 readings differ from their plate's estimate by one or two
  digits. 12 of the 13 repairs agree with the estimate or the photo; image 432 has a wrong
  digit in both formats, so its repair matches the other format's error.
- Hallucinated counting (`1000 2000 … 100000`) on two low-confidence detections; harmless
  (no coordinate).

**Totals after the full run** (482 images, `qwen3.5:35b-a3b`, p4):

| | |
|---|---|
| images with a detected plate | 449 (469 plates) |
| plates with a valid coordinate | 277; linked 236 (waypoint 101, coordinate 128, text 7), set aside 43 |
| own cross-check | 127 ok, 44 mismatch, 2 warn, 296 one format or none |
| listed plates (17) | 14 confirmed, 2 single (Rostock, Ottweiler), Kiel unlinked: its plate was read (images 80/91, one file, discovered at 54.3230 10.0509) but lies 5.6 km from the station waypoint, beyond `LINK_WAYPOINT_M` |
| discovered plates (79) | 42 confirmed, 31 single, 6 conflict; about 16 of the single/conflict ones are misread copies (above) |
| after the copy rule ([physical-plates.md](physical-plates.md)) | 76 physical plates with sightings; discovered: 42 confirmed, 15 single, 3 conflict (20 copies joined their plate) |

### Problem images: `qwen3.8:27b` against `qwen3.5:35b-a3b`

The 6 images where qwen3.5 misread something or failed, plus the error image:

| Image | qwen3.5:35b-a3b | qwen3.8:27b | On the plate | Better |
|---|---|---|---|---|
| 61 | latitude 43° (misread), mismatch | **all correct**, cross-check ok | 49° 8,6326' | qwen3.8 |
| 195 | error (repetition) | **no plate** | no plate, only a bolt and a note card | qwen3.8 |
| 222 | longitude, latitude and northing wrong | **northing correct**, both geographic values wrong | 13° 27' 18,684"; 52° 45' 05,981"; N 5845764,48 | qwen3.8 (partly) |
| 250 | DMM correct, easting unreadable (`5.50 251,23`) | **all correct**, cross-check ok (after parser fix) | Ost (32U) 550 251,23 m | qwen3.8 |
| 69 | DMM and **northing correct**, easting garbled | DMM correct, **northing wrong** (559…), easting garbled | E 32564300,19; N 5991852,14 | qwen3.5 |
| 334 | two easting digits wrong | **zone read as 52** | Gelnhausen; image 411 (other photo) settles it | qwen3.5 |
| 390 | latitude wrong (copied from longitude) | **left out the geographic lines** | UTM correct in both | neither |

Time on these 7 images:

| | qwen3.5:35b-a3b | qwen3.8:27b |
|---|---|---|
| per image | 94–262 s, mean ~170 s | 402–1168 s, mean ~640 s (77 s for "no plate") |
| image prefill | ~28 tokens/s | ~6.5 tokens/s |
| output | ~9 tokens/s | ~2 tokens/s |

Per image, qwen3.8 is about **3.8× slower**.

Observations:
- The remaining errors come from the photos rather than the models. Image 69 is 576×1280 px
  with a small plate; 222 is a collage in which the plate fills a small part. Both models
  misread these, just differently.
- No error passed unnoticed: every misread value ended in a cross-check mismatch, a
  `conflict` or a value far from its plate's estimate.
- Image 222 stays `conflict`. Its current estimate (qwen3.5's UTM) is 60 m off. Only another
  photo or a manual check can settle it.

### PaddleOCR as second reader (Nov 2026)

Test plan and setup: [ocr-second-reader.md](ocr-second-reader.md). PaddleOCR 3.4.1
(PP-OCRv5 server detection, latin recognition, text-line orientation) read the same crops as
task 2 (`uv run ocr-plates`, branch `paddleocr-test`). Sets: A = 31 reviewed plates with
legible coordinates (the reviewed photos are mostly problem cases), B = 125 VLM readings
`confirmed`, C = 119 VLM readings `conflict`/`single`, D = 10 reviewed plates without
legible coordinates.

| Set | PaddleOCR | VLM (qwen3.5) |
|---|---|---|
| A (31) | 11 correct, 1 misread, 18 missed | 5 correct, 13 partly, 12 misread |
| A, values read by both (14) | 6 agree, all right; of 8 differing values OCR right 7, VLM right 1 | |
| B (125) | 47 confirmed, 43 single, 7 conflict, 28 none; of 151 values read by both 140 agree, the 11 differing ones are OCR misreads | all confirmed |
| C (119) | 99 nothing read; 5 confirmed and equal to a VLM value; 3 pick the UTM side of a VLM conflict; 7 read the VLM's single value again; 4 differ (2 of them 9 km and 100 km off) | 95 single, 24 conflict |
| D (10) | no coordinate | 4 invented |

- **Agreement is reliable:** none of the 163 values read alike by both (6 in A, 140 in B,
  17 in C) is wrong; in C all 17 lie on their physical plate's estimate from other photos.
- **Alone, OCR is not:** 11 misread values in B, 2 far-off ones in C, one misread `single`
  in A (image 49: `5650162.` for 5659162,5). Like the VLM, a lone reading proves nothing.
- **It misses most plates.** Causes in set A: garbled characters on engraved, reflective or
  small text, diagonal text (triangular Ottweiler plate) and ring text (Rostock discs), about
  11; labels and values in separate columns (Potsdam), 3; `°` read as `*`/`-`, a missing
  `'`, `E` as `F`, 2. Crops from the reviewed region are not better (10 correct, 5 misread):
  reading, not detection, is the limit.
- **Effect on the result:** of the 17 physical plates whose estimate is not `confirmed`, two
  would become confirmed (Dresden (2), image 72: OCR confirmed; Berlin (6), image 177: OCR
  confirmed, settles the conflict), three `single` plates get a second reader's agreement
  (Mecklenburg, Bad Kreuznach, Coburg). Everything else it settles is confirmed already.
- **Cost:** 18–23 s per crop (median; up to 120 s for large crops), about 5× faster than
  task 2, but double the planned 10 s. Setup on Windows: oneDNN must be off (Paddle 3.3
  error), the page-orientation model off (it turned an upright plate by 90°), one text box
  per line (joining a row's boxes breaks two-column plates). PaddleOCR pins OpenCV 4.10, so it
  runs in its own environment.

## Conclusions

### Which model is recommendable?

**`qwen3.5:35b-a3b`** as the only model for the full run:
- reads both sample plates exactly; on the random sample most plates pass their own
  cross-check
- ~210 s per image on the CPU, ~27 hours for all 482 images (MoE: only 3B parameters are
  computed per token, so it runs at small-model speed)
- ignores handwriting and note cards, which keeps the transcriptions clean

`qwen3.8:27b` reads somewhat differently, not clearly better, at ~4× the time.
`qwen3-vl:8b-instruct` is slower than qwen3.5 on this CPU and was only tested on the samples.

### Can one model be used as fallback when the primary model fails?

**Not as a general second stage, with the models tested so far.** qwen3.8 fixed 3 of the
6 failed plates completely or partly (61, 250, and the northing of 222) and correctly
found no plate in image 195. It made new errors on 3 others (69, 334, 390). Re-reading every
non-confirmed plate would cost ~10 min each and still leave the hard plates undecided.

What helps more:
1. **Other photos of the same plate.** The sighting groups already combine them: there are
   474 distinct photos for 17 listed stations (not all of them show a plate), and the misread
   Gelnhausen photo (334) is settled by another photo (411). Most failures are expected to resolve this way in the
   full run.
2. **A fallback only where no photo settles it**, after the full run: plates whose estimate
   is `conflict` or `single`. Then a second model is a cheap extra opinion on a few plates,
   not a stage for hundreds. A reading counts if it passes its own cross-check or agrees with
   another photo; a model that disagrees adds nothing.
3. **A manual check** for what remains. The database lists exactly which values disagree
   (`coordinate.estimate_m`).

### Is PaddleOCR worth adding as second reader?

**Not now.** By the decision rules of the test plan, agreement is reliable and it invents
nothing, but it settles too little (8 readings, 2 physical plates; target 10–15 readings)
and takes ~20 s per crop instead of below 10 s. Its readings of images 72 and 177 can be
used once, in a manual review. Worth a retry only with a better recogniser (a newer
PP-OCR, a model trained on plates) or if many unconfirmed plates remain after more photos.

Options not tested yet:
- Counting agreement of two *different* models on the same photo as support (image 69: both
  read the DMM line identically). It is weaker than another photo, since a blurry digit can
  mislead both models the same way.
- `qwen3-vl:8b-instruct` as a third reader on the problem images (~70 min).
- A faster sibling such as `qwen3.6:35b-a3b`, only if a fallback is needed for many plates.
- With the planned RTX 3060 (12 GB), the trade-offs change: 8B models run fully on the GPU,
  the large models only partly.
