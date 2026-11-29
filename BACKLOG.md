# Backlog

Open tasks only. Design and findings belong in `docs/`.

## Now
- [ ] Cleanup before the first push to GitHub: check the tracked files for geocachers' data
      (names, log texts, image URLs, readings of their photos in docs and tests)
      and for third-party content; add a license; delete branch `backup-before-squash`
- [ ] Review images 72 (Dresden (2)) and 177 (Berlin (6)): PaddleOCR reads them with a passing
      cross-check equal to a VLM value (docs/model-evaluation.md)
- [ ] Pixel quality step 2: calibrate the class thresholds (`pixel-quality` output) with more
      ground truth; check the "unknown" plates (no text rows found) and the 7 px plates that
      were read correctly (images 185, 261)
- [ ] Pixel quality: find the coordinates' text size (rows of digit-shaped glyphs, or match
      characters per row with the transcribed coordinate lines) instead of all-text `char_px`

## After the full run
- [ ] Review the 13 visual-match candidates of the Rostock socket; set Rostock's status to `damaged`
- [ ] Visual matching for other stations: templates from confirmed photos (with surroundings:
      plates of one series look identical), to link unreadable photos
- [ ] Second model for plates whose estimate is still `conflict`/`single` and for set-aside
      single readings (real plates waiting for a second photo)
- [ ] Manual check of the remaining plates
- [ ] Human review of suspect and unverified plates (`gps-plate-reader`); aim at 20-30 reviewed
      photos (high-priority flags first) as test set for prompts and repairs
- [ ] Copy rule borderline case: weak shared word `referenz` (Mannheim, image 317); check
      after more ground truth
- [ ] Names of discovered plates: a state word on the plate can match a village
      ("Mecklenburg" from "Mecklenburg-Vorpommern"); skip place names that are part of a state name
- [ ] Digit-confusion statistics over all repairs (which glyph pairs) as input for the prompt
      or a second model
- [ ] Check how far hallucinations are caused by the prompt (e.g. the example layout, no
      explicit "write [?] or nothing if unreadable")
- [ ] Try enhanced or alternative prompts (fallback / verification pass) against the
      reviewed images
- [ ] Pixel quality step 3 (after calibration): use `pixel_class` in `quality`, the
      physical-plate rules, digit repair stage 2 and the review priority
- [ ] Ground truth: "obstructed" flag for painted-over plates (before any stroke detector)

## Later
- [ ] Use station waypoints and coordinates in log texts for plausibility
- [ ] LLM interpreter fallback for texts the parser cannot handle (only if needed)
- [ ] MGRS in the parser
- [ ] Author CONTRIBUTING.md (from README "Development") once others contribute or the repo goes public
- [ ] `num_gpu` default per machine (config or environment variable) instead of hard-coded 0
- [ ] After the RTX 3060: re-run timings, re-check the model choice
- [ ] GPU runs remotely on Google Colab (GPU quota from Google AI Pro); the official Colab MCP
      server would let Claude Code drive the notebook (model download, DB up/down, batches)
- [ ] Ground truth with several reviewers: `v_ground_truth` groups by plate number only;
      match rows of different reviewers by region first (only if several people review)
- [ ] Ground truth: rows for false detections ("this object is not a plate", with region,
      no plate number) so such readings are scored instead of `unscored` (only when seen)
- [ ] Store wall time for failed extractions (now 0)
- [ ] After the full run: count photos without readable coordinates; if many, a short extra
      pass (`--ids`) that transcribes note cards/signs in the whole photo ("ROSTOCK 13.2.26")
      to link them to their station by name (support only, like log text)
- [ ] Consider task 1 without preview text by default (saves output tokens; needs a new PROMPT_VERSION)

## Options (only when test images show the need; see docs/plate-reading.md)
- [ ] Corner bounding rectangle as box fallback
- [ ] Rotate and retry on a sideways crop
- [ ] Orientation classifier
- [ ] YOLO plate detector to replace task 1
- [ ] Pixel quality per text line and paint/stroke detection for painted-over plates
- [ ] Open-vocabulary detectors YOLO-World and YOLOE (find plates by text prompt, no training)
