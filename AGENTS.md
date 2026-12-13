# GPS plate reader — project context

Instructions for coding agents (Claude Code reads them through `CLAUDE.md`).

Goal: extract the coordinates of survey/reference plates from geocachers' photos (cache
GCBJ5Y4), convert them to decimal degrees (ETRS89 ≈ WGS84) and check them. Everything runs
locally: a vision language model in Ollama on the CPU reads the text, deterministic Python
parses and checks it, results go to SQLite (`data/plates.sqlite`).

## Documentation
- `BACKLOG.md`: open tasks for the code and the docs, one line each, no design or findings
- `CONTRIBUTING.md` (issues welcome, pull requests only after agreement in an issue, no
  photos or logs of other geocachers), `SECURITY.md` (private reporting through GitHub)
- `NOTES.local.md` (not in git): internal and local tasks: review of this data (image
  numbers), this PC, GitHub settings. Image numbers and other details of the local data go
  here, not into `BACKLOG.md`
- `README.md`: user facing (motivation, features, setup, usage, tools, review page,
  attributions)
- `README-DEV.md`: developer facing ("How it works": overview, principles, sources; command
  details, code layout, rules for changes), linking one design document per topic in `docs/`:
  `plate-reading.md`, `parsing.md` (incl. sample-plate ground truth), `physical-plates.md`,
  `database.md`, `ground-truth.md`, `model-evaluation.md`, `ocr-second-reader.md`,
  `ollama-setup.md` (incl. hardware)

Task tracking goes into `BACKLOG.md`; concepts, design and findings into the matching topic
document in `docs/` (new topic: new file, linked from README-DEV). Keep AGENTS.md to
context and working rules. Update the documents when the design, schema or findings change.

## Design rules
- **The model only reads; Python decides.** Formats, conversion and all checks are regex +
  `pyproj` in `parse_coords.py`. An LLM may interpret unparseable text later, but only by
  pointing to verbatim pieces.
- **Keep the raw material:** prompts, answers, settings and timings are stored per run, so
  parser changes are applied with `uv run reparse-plates`, not by re-running the model.
- Parser pitfalls that must stay handled (details in `docs/parsing.md`): German number
  formats per number (`705.061,388` vs `394243.0`); German labels (Breite/Länge, n. B./ö. L.,
  Ostwert/Nordwert, Ost/Nord); `32U` = latitude band vs `33N` = hemisphere; always the
  printed zone (Rostock at 12.1°E is in zone 32); heights, dates and handwriting are noise.
- The downloaded photos carry no GPS positions (EXIF GPS blocks are empty). Plausibility
  comes from place names: state/agency/city on the plate and in the log (`places.py`,
  `fetch-geodata`). Own photos (`import-photos`, image source `local`) usually have one
  (`exif.py`, coordinate origin `exif`): a check only, never part of a plate's estimate.
- Folders, not code, define the photo groups: an image's folder is the folder its file lies
  in (`photos.folder_of`); never hard-code folder or team names.

## Working rules
- Model runs take minutes per image (~200 s with qwen3.5). The user starts long runs in
  their own terminal. If a background run is stopped by the system (low memory), report
  it; do not restart it. Unload a model with `keep_alive: 0`.
- `num_gpu` is machine-specific. On this PC Ollama must run CPU-only (`num_gpu` 0, the
  default of the scripts) because its AMD card crashes it; with an NVIDIA card use `-1`.
- Development rules (parser, prompt, schema changes, code layout): README-DEV "Development".
  The database and images are not in git; back up `data/plates.sqlite` before migrations
  or bulk changes (`data/plates.sqlite.bak-*`).
- PowerShell: `python -c` with quotes breaks; put scripts in the scratchpad. `Set-Content`
  writes a BOM; avoid it for repository files.

## Current state (Nov 2026)
Schema v16, prompt p4 (`ALGO_VERSION` 0.1.0-p4), main model `qwen3.5:35b-a3b`. Open tasks:
`BACKLOG.md`.
