# Parsing and per-plate checks

How a transcription becomes checked coordinates (`parse_coords.py`, `extract.py`). Overview: [README-DEV](../README-DEV.md#how-it-works); combining several photos: [physical-plates.md](physical-plates.md).

`parse_plate_text` takes the transcription in any layout:

1. **Uncertainty marks** are removed and reported as warnings.
2. **Fields:** the UTM zone is taken out first; label keywords (Breite, Länge, Ostwert,
   Nordwert, East, North, N/E, …) split the text into label/value fields. A value runs to the
   end of its line, or is the next line if the label stands alone (also in brackets:
   `N (nördl. Breite)` above `49° 27,259'`). A label *after* a value on the same line
   (`32 573 796,61 m E (East)`) takes no value. An axis letter in brackets right after a
   label belongs to it (`Ostwert(E): Zone 32U 448080,38 m`, Mainz: before the fix the value
   began with `(E):` and the UTM value failed). "nördl. Breite" after a value is a
   hemisphere; a single `B`/`L` after an angle (`13°22,3013' L`) marks latitude/longitude
   and is taken as north/east (all plates of this project are in Germany). The angle mark
   before them may be typographic: Bavarian plates print the prime `′` (U+2032), which
   the model copies (`48° 46,6352′ nördl. Breite`); `’ ´ ″ ”` count as well. Before the
   fix the prime hid the hemisphere, "Breite" became a label and the geographic value was
   lost (own photos of Ingolstadt and Köln: UTM only, no cross-check).
3. **Formats:** DD, DMM (`N48 20.465`), DMS and UTM. Numbers follow the German or English
   convention, decided per number (`705.061,388` vs `394243.0`); digit groups separated by
   spaces are accepted, also a northing with the millions not split off (`6020 051,28`,
   Kiel); an easting with the zone in front (`32515730,2`) is split.
4. **Noise:** heights (ellipsoidal, NHN, DHHN), dates and other numbers are ignored. A
   geographic value printed coarser than 100 m (`51°0`, cut off at the crop edge) is invalid:
   survey plates print metre precision or finer. Labels cut off at the crop edge (`Läng:`,
   `Breit:`) and Japanese/Chinese hemisphere words (東経 = E, 北緯 = N) are understood.
5. **UTM by numbers:** if labels are missing, misplaced or in two columns, UTM is taken
   from the numbers alone: exactly one easting-sized value, one northing-sized value and one
   zone, otherwise nothing. The zone may stand in brackets without a band letter in front
   of the easting (`(32) 357 283,38m Ost (E)`, Köln). A UTM word (`UTM`, `Zone`, `Ost`,
   `Nord`, `East` …) must occur somewhere, or a zone with band letter right before a number
   (`32U 686487,0 E` / `5536244,4 N` without `UTM`, Bavarian plates).
6. **Zone letter:** `32U` is a latitude band, `33N` the northern hemisphere. The printed zone
   is always used (extended zones exist: Rostock at 12.1°E is printed in zone 32).
7. **Datum:** ETRS89 (EPSG 4258, UTM 25832/25833), WGS84 if printed; for this purpose the
   two are the same.

Every coordinate on the plate is kept. **Cross-check:** the closest geographic/UTM pair is
compared. Tolerance: at least 1 m, otherwise the printed precision of both (a plate with
integer seconds gets ~30 m). Up to 3× the tolerance is `warn`, beyond that `mismatch`:
almost always a misread digit.

**Digit repair hint** (`repair.py`, on a `mismatch`): which misread digit explains it? Every
number (latitude, longitude, easting, northing, zone) may have one digit replaced by a glyph
the model confuses (6/8, 5/6, 5/8, 3/8, 0/8, 5/9, 8/9, 1/7, 0/6), at most two numbers, in
either format, as few changes as possible. A repair counts if it is the only one that makes
both formats agree within the tolerance, or clearly the closest (5× closer than the next:
the tolerance is at least 1 m while the right digit on a centimetre plate matches within
centimetres). It goes into the plate's warnings, e.g. `repair: UTM northing 5845784.48 →
5845764.48 (8→6) would pass the cross-check (0.01 m)`; nothing is changed. Two wrong digits
in one number (Frankfurt (Oder): 469840 read as 468540) are not repaired. If both formats
contain a misread digit, a repair of one towards the other's error is possible (image 432);
the hint against the estimate ([physical-plates.md](physical-plates.md)) then tells better.

**Stage 2: a unique one-digit repair decides** (`cross_check` = `repaired`): the other value
is the plate's value (`best`, first in the list), the misread one keeps its parsed value and
carries `repair` with `repaired_lat`/`repaired_lon`. Basis: all 13 one-digit repairs of
reviewed plates (12 photos, Nov 2026) were right, the single two-digit repair (image 432)
was wrong, so a two-digit repair stays a hint (`mismatch`). `uv run ground-truth repairs`
recomputes this comparison. The text the model read is never changed.

## Ground truth: the two sample plates

The texts of two plate photos (Rostock, Meißen; the photos are not in the repository) are
the parser's reference cases (`tests/test_parse_coords.py`).
On both plates the geographic and UTM values agree (checked with pyproj: Rostock < 1 mm,
Meißen ~7 cm).

**Rostock**, "Kontrollpunkt für mobile Navigation", Rostock:
- `Länge: 12°08'07,69422"`, `Breite: 54°05'18,01434"`: DMS with decimal comma, longitude first
- `Zone 32U`, `Ostwert 705.061,388 m`, `Nordwert 5.997.896,517 m`: UTM with German
  separators, extended zone 32 at 12.1°E
- ETRS89 / WGS84. Expected: lat **54.0883373**, lon **12.1354706**
- Distractors: Ellipsoidisch 53,363 m; Normalhöhe 14,984 m ü. NHN

**Meißen**, "Geodätischer Referenzpunkt", Landkreis Meißen:
- `51.163280° n. B.`, `13.487485° ö. L.`: DD with decimal point
- `UTM Zone 33N E 394243.0 m N 5669070.0 m`: N = hemisphere, not latitude band
- ETRS89 (heights DHHN92). Expected: lat **51.163280**, lon **13.487485**
- Distractors: ellips. Höhe 150.3 m; Normalhöhe 107.1 m; handwritten "28. Juni 2026"; note card

## Per-plate assessment (`extract.py`)

| Value | Meaning |
|---|---|
| `reading_status` | `confirmed` own cross-check ok · `single` one format only · `conflict` own cross-check failed · `none` no valid coordinate |
| `quality` | 0–1 heuristic: cross-check (ok 1.0, none 0.7, warn 0.6, mismatch 0.2) × marked characters (`[?]` 0.5, `x[y?]` 0.8) × detection confidence (high 1.0, medium 0.9, low 0.7) |
| `preview_check_m` | distance between the coordinate read in task 1 and in task 2. Weak signal: the preview often misreads digits |
