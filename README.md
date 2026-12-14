# gps-plate-reader

[![Tests](https://github.com/esikora/gps-plate-reader/actions/workflows/tests.yml/badge.svg)](https://github.com/esikora/gps-plate-reader/actions/workflows/tests.yml)

Reads the coordinates printed on survey reference plates from geocachers' photos, checks
them, and collects them per plate on a map. Everything runs locally: a vision language
model in [Ollama](https://ollama.com) reads the text, deterministic Python decides.

## Why

Across Germany, survey offices and cities have set up **GNSS reference points**: plates on
the ground, measured to the centimetre, that print their own position, so anyone can
check a GPS device or phone against them. Most plates print the point twice (geographic
coordinates and UTM), often with the height and the agency's name.

The virtual geocache [GCBJ5Y4](https://coord.info/GCBJ5Y4) ("Borstel prüft sein
GPS-Gerät") asks finders to visit such a plate and log a photo of it. Within months
hundreds of photos of plates all over the country came together, but only as pictures
in log entries: there is no list of the plates and their coordinates, and many plates
are not among the stations of the listing.

This project turns those photos into that list: it reads each plate, converts the
coordinates, checks every reading against the plate's second format, other photos of the
same plate and the place names on the plate, and exports one checked position per
physical plate. It was built for this cache but works on any GSAK GPX export whose log
photos show such plates.

## Key features

- **Local plate reading** with a vision language model (default `qwen3.5:35b-a3b` in
  Ollama, CPU only): finds the plates in a photo, straightens each one and transcribes it.
  No photo leaves your computer.
- **Deterministic parsing** of the printed formats: decimal degrees, degrees and minutes,
  degrees/minutes/seconds, UTM; German number formats and labels (Breite/Länge,
  Ostwert/Nordwert, n. B./ö. L.); ETRS89/WGS84. Conversion with `pyproj`.
- **Checks instead of trust:** the geographic and UTM values of a plate must agree; a
  single misread digit is found and explained; place names on the plate (state, agency,
  city) must fit the position.
- **Physical plates:** photos of the same plate are grouped, their readings confirm or
  outvote each other, plates not in the listing are discovered and named by place.
- **Review page** in the browser: every photo with its detected plates, readings and checks,
  a ground-truth form, a tree by physical plate, and a map of all plates.
- **Recognition by look:** a plate whose coordinates are unreadable or gone (a stolen
  disc) can still be found in photos by image matching against a template.
- **QR codes** on the plates are decoded (OpenCV, no model): usually the provider's web
  page, sometimes the page of the plate itself; shown with the plate and exported.
- **Tags** on photos, typed by you (e.g. who is on a photo): filter by them and copy the
  tagged photos into a folder, e.g. for a collage.
- **Export** as CSV and GPX: one row and one waypoint per physical plate.
- **Reproducible:** prompts, model answers, settings and timings are stored with every
  run; parser improvements are applied to stored answers without running the model again.

## Requirements

- **Python 3.12** and [uv](https://docs.astral.sh/uv/). Developed and tested on Windows 11;
  the code is plain Python and should run elsewhere.
- [Ollama](https://ollama.com) with a vision model: `qwen3.5:35b-a3b` takes 22 GB of disk;
  it runs on 32 GB RAM. On the CPU (i5-6600) a photo takes about 3–4 minutes (482 photos:
  about 27 hours). Setup, model choice and hardware notes:
  [docs/ollama-setup.md](docs/ollama-setup.md).
- A GPX export of the cache **with all logs**, e.g. from [GSAK](https://gsak.net), and
  internet access for the image download, the place data and the map tiles.

## Setup

    git clone https://github.com/esikora/gps-plate-reader.git
    cd gps-plate-reader
    uv sync
    ollama pull qwen3.5:35b-a3b

Ollama must run CPU-only on machines whose GPU crashes it (the default `--num-gpu 0`); with
an NVIDIA card pass `--num-gpu -1` to `extract-plates`.

## Usage

Your data stays in `data/` (database, photos, place data, exports); none of it is part of
the repository.

**1. Import the cache and download the photos**

    uv run import-gpx data/GCBJ5Y4_GSAK_Export_all_Logs.gpx    # -> data/plates.sqlite
    uv run download-images                                     # -> data/images/<GC code>/

The import reads the listing, the logs, all image links and the stations (child
waypoints). Both commands can be run again: new logs and images are added, failed
downloads are retried, nothing done is lost.

**Own photos (optional).** Photos of plates you took yourself, not (yet) in a log: put them
in a folder of their own under `data/images/` and register them:

    uv run import-photos data/images/<your folder>

JPEG, PNG, WebP and the phone format HEIC are read in place. The folder's name becomes a
filter in the review page ("Folder"), next to the folder of the downloaded photos
(`data/images/<GC code>/`). Run it again after adding photos. The GPS position your phone
stored in a photo is kept as a check: readings near it count as plausible, readings far
from it are flagged, and a photo whose plate can't be read joins the plate next to it. It
never replaces the position printed on the plate.

**Tags (optional).** In the photo details on the review page, type a tag above the photo
(e.g. the team or person on it) and press Enter; × removes it. "Tags" at the top lists
only photos with any of the ticked tags. To copy the tagged photos into a folder (e.g. for
a collage; `--jpeg` converts HEIC):

    uv run export-photos --tag Team_AKF --tag <name> --to data/collage-<name> --jpeg

Photos with any of the given tags are copied; photos turned on the review page are
written turned (as JPEG).

**2. Fetch the place data (once)**

    uv run fetch-geodata               # German state outlines and place names, ~11 MB

Used to check the place names on a plate against its position. Without it, that check is
skipped.

**3. Read the plates**

    uv run extract-plates --model qwen3.5:35b-a3b --sample 25   # try a few first
    uv run extract-plates --model qwen3.5:35b-a3b               # all photos not read yet
    uv run extract-plates --model qwen3.5:35b-a3b --ids 61,69   # chosen photos
    uv run extract-plates --model qwen3.5:35b-a3b --folder <your folder>   # only one folder
    uv run extract-plates --model qwen3.5:35b-a3b --file photo.jpg --out result.json   # any file, no database

Long runs can be stopped and started again; photos already read with the same model and
settings are skipped. Start them in a terminal of their own.

**4. Review**

    uv run gps-plate-reader            # opens http://127.0.0.1:8765/

See [The review page](#the-review-page).

**5. Export the result**

    uv run export-plates                       # -> data/export/plates.csv, plates.gpx
    uv run export-plates --status confirmed    # only confirmed positions

One row per physical plate: the position from the photos and its status (`confirmed`:
geographic and UTM agree; `single`: one format or one photo only; `conflict`: readings
disagree), the reading it comes from, the number of photos and of agreeing ones, the cache
station and its distance, official coordinates where entered, and the photos. The GPX has
one waypoint per plate with a position (green flag: confirmed).

## Tools

| Command | What it does |
|---|---|
| `import-gpx` | Import a GSAK GPX export: listing, logs, image links, stations |
| `download-images` | Download the full-size photos (`--limit`, `--workers`, `--skip-failed`) |
| `import-photos` | Register your own photos from a local folder (also HEIC) |
| `fetch-geodata` | Download state outlines and place names for the place check |
| `extract-plates` | Detect and read the plates with the vision model, parse and store |
| `reparse-plates` | Parse the stored readings again after a parser update (no model) and regroup |
| `gps-plate-reader` | Start the review page with map (local only, port 8765) |
| `export-plates` | Write the result as CSV and GPX |
| `export-photos` | Copy the photos with any of the given tags into a folder |
| `match-plates` | Find a plate in photos by its look (templates, run, list) |
| `ground-truth` | Record what a plate really says, score the readings (`add`, `list`, `evaluate`, …) |
| `pixel-quality` | Measure how much detail each plate has in its photo |
| `parse-coords` | Parse a coordinate text on the command line (for trying formats) |

`uv run <command> --help` lists the options.

## The review page

![The map view of the review page: 77 physical plates across Germany, coloured by status, with the list of plates on the left](docs/images/review-map.png)

`uv run gps-plate-reader` starts a small local server (only reachable from this computer)
and opens the page. Enter your name at the top; it is stored with everything you record.
Two views, switched at the top or with `m`:

**Details**
- **List of photos** on the left, by default those that need a look first (contradicting
  place names, conflicting readings, single unverified readings, low confidence, no
  coordinates). Filters for digit-repair hints, low pixel quality and visual matches.
  "By physical plate" shows a tree: one group per plate with its photos ("− all" / "+ all"
  fold every group). Copies of the same file appear once (×2). "Folder" and "Tags" limit
  the list to a folder or to photos with any of the ticked tags.
- **Photo header** (folds away with the title, remembered): file, where the plates in the
  photo are (links to Apple Maps and Google Maps), photo GPS, QR codes, log text.
- **Tool line** above the photo: tags (type and press Enter to add one, × removes it),
  ⟲ / ⟳ to turn a photo shown the wrong way round (phones held flat over a plate often
  store the wrong orientation; the turn is kept for next time and used by
  `export-photos`), "all plates" (outlines of all plates or only the selected one),
  "+ match template".
- **Photo** with the detected plates (box, corners, numbers in reading order). Wheel to
  zoom, drag to pan. The bar below the photo sets its height.
- **Model runs** below the photo: each reading with its coordinates, checks, repair hints
  and pixel quality, and the visual matches of the photo (confirm or reject). For a photo
  with a GPS position (own phone photos): where it was taken, how exact, and how far that
  is from each plate in the photo, and each reading's distance to it. QR codes found in
  the photo, with the plate they lie on.
- **Ground truth** on the right: what the plate really says. Type the text as printed
  (`?` for an illegible character, `[8?]` for a probable one); the page shows at once what
  the parser makes of it. Draw the true corners if the detection is off. `g` folds the
  column.
- **Physical plates:** "edit" changes a plate's name, official data, status, official
  coordinates and notes, lists its match templates, and creates new plates. Official
  coordinates can be pasted as published, e.g. UTM `32U 675740,70 5405454,80`: the
  conversion to decimal degrees is shown while you type and stored with the text.
  "Regroup" links all readings to plates again.
- **"+ match template":** draw a rectangle around a plate and its surroundings, choose the
  plate: all photos are searched for it in the background.
- Keys: `j` / `k` next / previous photo, `g` fold ground truth, `m` switch view.
- **About** (top right): sources, licenses and credits.

**Map**
- Every physical plate at its position, coloured by status (black ring: a station of the
  cache), with a filterable list and CSV/GPX download of what is shown. A plate without
  photos yet is shown at its official position, else at its cache waypoint. "Folder"
  in the top line shows only the plates with a photo in that folder (e.g. your own photos);
  it is the same choice as in Details.
- Selecting a plate shows its single readings, the cache station, the official position
  and the GPS positions of its photos; the popup links the position to Apple Maps and
  Google Maps, shows its QR codes and opens its photos in Details or its edit dialog.
  A photo with ground truth is shown at the position you reviewed (green); what the model
  misread on it is a small grey circle without a line ("model misread: … from the ground
  truth of this photo"), so a misread does not look like a plate somewhere else.

The map loads [Leaflet](https://leafletjs.com) and the OpenStreetMap tiles from the
internet; Details works offline.

## Data and privacy

The photos and logs belong to the geocachers who posted them. They are downloaded into
`data/` for your own use and are not part of this repository; please don't publish them.
The exported positions are read from plates in public places.

## How it works

```mermaid
flowchart TD
  gpx[GPX export] -- import-gpx --> db[(listing, logs,<br>image links, stations)]
  db -- download-images --> photos[photos]
  photos -- extract-plates --> read[detect, straighten,<br>transcribe each plate]
  read --> check[parse + check]
  check --> plates[physical plates:<br>photos grouped,<br>readings cross-checked]
  plates -- export-plates --> out[CSV, GPX]
```

Details for developers, the design documents and the rules for changes:
[README-DEV.md](README-DEV.md). Open tasks: [BACKLOG.md](BACKLOG.md).

## Contributing

Bug reports and ideas are welcome as issues; pull requests only after agreement in an issue:
[CONTRIBUTING.md](CONTRIBUTING.md). Security problems: privately, see [SECURITY.md](SECURITY.md).

## Attributions

- **Model:** [Qwen3.5](https://huggingface.co/Qwen) (`qwen3.5:35b-a3b`) by the Qwen team,
  Alibaba Cloud, Apache License 2.0; run with [Ollama](https://ollama.com) (MIT).
- **Python libraries:** [NumPy](https://numpy.org) (BSD-3-Clause),
  [OpenCV](https://opencv.org) (`opencv-python-headless`, Apache 2.0),
  [Pillow](https://python-pillow.org) (MIT-CMU), [pyproj](https://pyproj4.github.io/pyproj/)
  (MIT) with [PROJ](https://proj.org) (MIT); tests with [pytest](https://pytest.org) (MIT).
- **HEIC photos:** [pillow-heif](https://github.com/bigcat88/pillow_heif) (BSD-3-Clause; its
  binary wheels are GPL-2.0, as they bundle libheif and libde265 (LGPL-3.0) and x265
  (GPL-2.0)). Installed from PyPI by `uv sync`, not distributed with this repository.
- **Map:** [Leaflet](https://leafletjs.com) (BSD-2-Clause); map data ©
  [OpenStreetMap](https://www.openstreetmap.org/copyright) (ODbL), tiles by the OpenStreetMap
  Foundation under its [tile usage policy](https://operations.osmfoundation.org/policies/tiles/).
- **Place data** (fetched by `fetch-geodata`, not distributed): German state outlines ©
  GeoBasis-DE / [BKG](https://www.bkg.bund.de) (2023), NUTS250, simplified by
  [geoBoundaries](https://www.geoboundaries.org), [dl-de/by-2-0](https://www.govdata.de/dl-de/by-2-0); places with 1000+ inhabitants from
  [GeoNames](https://www.geonames.org) (cities1000), CC BY 4.0.
- **Photos and logs:** the finders of [GCBJ5Y4](https://coord.info/GCBJ5Y4) on
  geocaching.com; the cache listing by its owners. Not distributed.

## License

[MIT](LICENSE) for the code and documentation of this repository. The model, libraries and
data listed under [Attributions](#attributions) keep their own licenses; the photos and logs
of the geocachers are not covered.
