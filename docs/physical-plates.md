# Physical plates: linking photos and cross-validating readings

Many photos show the same physical plate, and some plates are not stations of the listing. This document describes how photos are linked to physical plates and how their readings confirm or outvote each other (`sightings.py`, internally called *sighting groups*). Overview: [README-DEV](../README-DEV.md#how-it-works); tables and columns: [database.md](database.md).

Each `plate` row is one **sighting**: one plate in one photo, read by one model run. Many
photos show the same physical plate, and loggers also photograph plates that are not
stations of the listing. `update_groups` links each sighting to a physical plate
(`reference_point`) and combines the readings. It recomputes everything and runs after each
stored image and in `reparse-plates`.

**Plausibility first:** new plates should be accepted while misreads stay out of the
physical plates. Each valid coordinate is decided in this order:
1. **Established** → kept: a coordinate from another photo agrees within 100 m, or the
   reading is part of its plate's passed cross-check (two formats in the same image agree),
   or it lies within 300 m of a station waypoint, or it agrees (within the printed
   precision of both) with the position of the counting ground-truth row its sighting is
   paired with: a reviewer read the coordinate in the photo (Kassel, image 465: one photo,
   cross-check failed, no place on the plate). The confirmed coordinate also ranks like a
   passed cross-check in the estimate; a misread value of the same reading stays out.
   Or its plate's cross-check is `repaired` (a unique one-digit repair, [parsing.md](parsing.md)):
   the other value is established unless the place on the plate contradicts it; the
   misread value takes no part in linking or the estimate. In the estimate such a photo
   ranks below a passed cross-check or a ground-truth confirmation, above unchecked photos;
   it makes the plate `confirmed`.
   Or it lies close to the **GPS position of its own photo** (see "Photo positions" below).
2. **Place check** (`places.py`, stored in `coordinate.place_check` / `place_note`): kept
   only if a place or state named **on the plate** confirms the reading. A contradiction, a
   place named only in the log, or no verdict → set aside: the reading waits for a second
   photo. Reason: for small or unreadable plates the model often invents a complete plate
   text, and such readings lie near known plates too (see below).
3. Only without geodata (no `fetch-geodata`): kept if a **known plate** (station waypoint or
   established reading) lies within 50 km (`PLAUSIBLE_M`).

A set-aside coordinate stays in the database, but takes no part in linking or in the
estimate. A sighting with only set-aside values has no physical plate (`reference_point_id`
NULL) until a second photo or a verified reading establishes it. Typical misreads caught:
zone 22/35/52 for 32/33, digits dropped from a northing, a wrong latitude degree.

**Place check:** does the reading lie where its plate (or its log) says? The lookup goes from
the reading to names, so no place names have to be recognized in free text:
1. A place within 25 km of the reading is named **on the plate** → consistent. Strongest
   signal; it also outranks state words of sponsors ("Salzgewinnungsgesellschaft
   Westfalen" on the Freiberg plate).
2. The plate names a **state**, directly or through its survey agency ("Bayerische
   Vermessungsverwaltung", "LGB", "GeoSN", "LAiV", …; table `STATE_PATTERNS`): the reading
   must lie in one of them (5 km tolerance at borders) → consistent, otherwise contradicts.
3. The plate names a **town far from the reading** → contradicts: a town of 5,000+
   inhabitants after a town word ("Landeshauptstadt Hannover", "Barbarossastadt Gelnhausen",
   "der Stadt Nürnberg", "Stadt Köln", "Gemeinde …"), and no place of that name lies within
   50 km (names of 4+ letters). Only names after a town word count, so person names
   ("Friedrich Robert Helmert") don't; and only when no state is named, because state
   agencies print their head office on plates far away.
4. A place within 25 km, or a state, is named **in the log** → consistent. Logs list the
   places of whole trips, so they only support a reading, never contradict it.

Place names on the plate may differ in one letter if they have 6+ letters ("BOSTOCK" →
Rostock). Agency abbreviations in the state table include LGB, GeoSN, LAiV, LGLN and
"UTM MV"; (L)VermGeo is used in Sachsen-Anhalt, Rheinland-Pfalz and Schleswig-Holstein and
names all three (the reading must lie in one of them). "Pegel Amsterdam" (height reference) is not a location.

Data (offline, `uv run fetch-geodata` → `data/geo/`, not in git): state outlines of the BKG
(via geoBoundaries, dl-de/by-2-0) and GeoNames `cities1000` (all places with 1000+
inhabitants, with alternate names; CC BY 4.0). Without the data the place check is skipped
and step 3 decides. The downloaded photos carry no GPS positions (their EXIF GPS blocks are
empty); own photos usually do (see "Photo positions").

Result after 91 images: 96 of 117 coordinates consistent, 12 contradicting, all misreads
(zone 22 → South America, zone 52 on the Gelnhausen plate, latitude 51° for 52° on the
Potsdam plate, 13° for 11° on the Magdeburg plate, a northing missing a digit on the Hannover
plate, positions in Ukraine, Poland, West Africa, Montana); 9 without verdict (plates naming
no place). Eschwege, Bremerhaven, Lindau and Würzburg (single readings, place-consistent) are
accepted; the misread Magdeburg photo, all of whose values contradict, is linked to its station
by its text.

After 360 images, the 50 km rule (then step 3 for every reading without a place verdict)
let invented plates through: with 86 known plates, almost every position in Germany lies
within 50 km of one. Of 42 single-reading plates, at least 15 were invented or misread:
digits like `49° 12' 34,56"` / `8° 45' 12,34"` or `H=234.567 m … BM 1234`, round values
(`51° 30' 00"`), the same seconds in latitude and longitude, invented dates, misread copies of
known plates (the Hamburg trig point with 52° for 53°). Signals compared with 146 verified
readings: detection confidence low/medium in 7 of 16 (verified: 2 of 146), median plate size
293 px (verified: 816 px), a place on the plate confirming the reading in 2 of 16 (verified:
almost all). Requiring the plate to name the place set aside 18 single-reading plates; one
of them (image 317) is now linked by its text to the Mannheim station it misread.

Notes:
- A place named in the log is not enough: logs list the places of whole trips, and a
  hallucinated reading near the logged town would pass.
- Not enough as known plates: *any* coordinate of another photo. Misreads of the same kind
  land in the same wrong region (zone 35 for 33 in two photos, 300 km apart) and would
  confirm each other.
- Nothing is hard-coded about where the plates are: outside Germany only place names help
  (GeoNames is worldwide), and a far plate is accepted as soon as it is verified or seen twice.

**Linking**, in this order:
1. **waypoint:** any valid coordinate of the sighting within 300 m of a station waypoint →
   that station (nearest wins). *Any* coordinate counts: a misread digit typically moves one
   representation by kilometres while the other still points to the right plate.
2. **coordinate:** the remaining sightings are clustered (any coordinates within 100 m).
   A cluster within 100 m of the readings of a plate linked already (by ground truth or by
   hand) joins that plate. Without this, a second photo of a plate whose first photo was
   linked by ground truth became a plate of its own ("Ingolstadt (2)" next to "Ingolstadt",
   0.1 m apart; an own photo of Hannover with the same misread UTM value as its truth-linked
   neighbour photo became "Südstadt").
   Each other cluster is a plate not in the listing → `reference_point` with origin `discovered`.
   A cluster keeps the discovered point most of its sightings had before, so ids stay stable.
   **Misread copies:** a cluster from one photo whose own cross-check did not pass is not a
   new plate if a known plate (a listed station with sightings, or a cluster with two photos
   or a passed cross-check) lies within 25 km and shares a word with it that at most two known
   plates have (5+ letters, e.g. `hannover`, `spechtsbrunn`, `mittelsachsen`). It joins that
   plate (`link_method` `text`) and shows up there as a differing reading. Template words
   of many plates (`senatsverwaltung`, `referenzpunkt`) do not count, so two Berlin plates
   stay apart. A real second plate in the same town separates as soon as a second photo or
   its cross-check confirms it. The full run had 20 such copies (Hannover 7, Potsdam 3,
   Erfurt-Nord 2, …).
   **Names:** the place named on the plate (from the place check), else the nearest place of
   the gazetteer, else `unlisted <lat> <lon>`; repeated names get ` (2)`, ` (3)` (`Berlin (4)`,
   `Kiel (2)` next to the listed Kiel). `city` and `state` are filled from it. Generated names
   follow the estimate; a name changed by hand is kept.
3. **photo:** a sighting without a valid coordinate in a photo with a GPS position joins the
   physical plate nearest to that position within 100 m (or twice the phone's reported
   error, if larger). Plate positions: the mean of its linked readings, else its station
   waypoint. E.g. an own photo whose plate the model read only as "Abt", taken 12 m from
   the Frankfurt am Main plate.
4. **text:** a sighting without a valid coordinate joins the sighting with the most similar
   transcription (similarity ≥ 0.8, at least 40 characters).
5. **truth:** a sighting paired with a counting ground-truth row that names its physical
   plate goes to that plate, before all rules above (recomputed each time, so changing or
   deleting the row changes the link; see [ground-truth.md](ground-truth.md)).
6. **manual** links are never changed. Discovered points without sightings are removed
   unless someone worked on them: status, notes, official coordinates, ground-truth rows,
   templates or visual matches (these would go with the plate).

A physical plate can also be **made by hand** (review page: map list or the template form):
origin `discovered`, no position until readings or official coordinates give one, "created
by" in its notes, so a regroup keeps it. Used for plates only recognised by visual matching.

**Estimate per physical plate:** every valid coordinate of its sightings is a candidate. A
candidate is supported by each photo with a coordinate that agrees with it (within the
printed precision of both). Ranking: supporting photos whose own cross-check passed, then
all supporting photos, then the finer printed precision. Byte-identical files and several
readings of the same photo (different models) count as **one** photo.

| `est_status` | Meaning |
|---|---|
| `confirmed` | supported by a reading that passed its own cross-check, or by 2+ photos |
| `single` | one reading, nothing to compare; or a tie decided by the station waypoint (the other value lies outside 300 m) or by the GPS position of one of its photos (outside 100 m) |
| `conflict` | disagreeing values with equal support; needs another photo, another model or a manual check |

Every coordinate gets its distance to the estimate (`estimate_m`), every sighting
`group_check` = `agrees` / `differs`. So a misread value stays visible even when its plate
is confirmed by other photos. A differing value gets a **digit repair hint** against the
estimate if one misread digit (or one in each of two numbers) explains the difference, e.g.
`vs estimate: UTM northing 5629725.6 → 5628725.6 (9→8)` (search as for the cross-check,
[parsing.md](parsing.md)). It is an explanation, never support: a reading repaired towards the
estimate would otherwise confirm the estimate with itself. Recomputed at each regrouping.

Known limits: two plates closer than 100 m would merge; a misread value landing within 100 m
of another plate would join their groups.

## Photo positions (EXIF GPS)

Phone photos store where they were taken (EXIF GPS). The downloaded geocaching photos
have none (the platform strips them), own photos registered with `import-photos` usually
do: 35 of the first 37. `exif.py` reads position, reported error (`GPSHPositioningError`),
altitude and the time taken, without the model; `import-photos` and `download-images` store
it, `reparse-plates` fills in photos without one. Stored as a `coordinate` row with origin
`exif` for the image: no plate, no physical plate.

A phone is off by metres to tens of metres, the plate prints its own position to the
centimetre: **the photo position never enters a plate's estimate.** It is a check:
- **Plausibility:** a reading within 100 m of its photo's position (or twice the reported
  error) is established, like one near a station waypoint. A single own photo with a failed
  cross-check thus gives a plate at once.
- **Tie-break:** two disagreeing values with equal support (the plate's geographic and UTM
  value disagree, one photo): the one near the photo position wins, status `single`.
- **Linking:** a sighting without a valid coordinate joins the plate near the photo
  (linking step 3).
- **Review page:** a reading more than 500 m from its photo's position is flagged
  `far from photo`; the details show the photo position, its error and how far it lies
  from each plate in the photo; the map shows the photo positions of the selected plate.

First own photos: the plates' printed positions and the phone positions agreed within
1–2 m (iPhone, reported error 3–14 m).

## Visual matching: photos without readable text

Some plates cannot be read at all: the Rostock station (waypoint 01BJ5Y4) lost its disc with
the coordinates, and dozens of visitors photographed the empty socket in its stone slab. The
logs don't tell which station a photo shows (every trip log names Rostock), so the photos are
recognised by their look (`visual_match.py`, `uv run match-plates`, review page).

A **template** is a cut-out of one photo showing the plate together with the surface right
around it (stains, joints, the bolt): that makes it unique. Each photo is searched:

1. **SIFT** keypoints and descriptors on the grey image (photo scaled to 1400 px, template to
   1000 px): spots found at any scale and rotation, each described by 128 numbers (histograms
   of gradient directions around it). Robust to zoom, rotation and light, not to a different
   object that looks alike.
2. **Ratio test** (Lowe, 0.75): a template spot keeps its nearest photo spot only if that is
   clearly closer than the second nearest, so repeated texture (paving, gravel) drops out.
3. **RANSAC homography**: the largest set of these pairs that one perspective mapping of the
   template plane explains (8 px tolerance). Its size is the score (`inliers`).
4. **Plausibility of the mapping**: the template's outline in the photo must be convex, cover
   at least 0.05 % of the photo, and no side may shrink below 12 % of the longest. This
   removed the only false hit above 30 points (image 38, Gelnhausen, 34).

From 40 points a photo counts as a photo of the plate; 15–39 is a candidate for review
(confirm / reject on the review page; the verdict survives later runs). A match adds a
photo, never a coordinate: the estimate stays with the readings.

**Rostock socket** (templates: listing image 1, socket of image 15; Nov 2026): 61 of 482 photos
matched, 48 from 40 up to 1713 points, all of which showed the socket on a contact sheet, and
13 candidates of 17–37 points (on a first look nearly all true, many selfies with the slab in a
corner). Not found: wide shots with the socket tiny (image 56: 14 points). All 482 photos take
about 3 minutes on the CPU.

**Limits:** it recognises one object, not a kind of object. Plates of one series (e.g. the
Bavarian ones) look identical apart from the digits: their templates need the surroundings,
or they match each other's photos.
