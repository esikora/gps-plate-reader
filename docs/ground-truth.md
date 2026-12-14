# Ground truth: recording what a plate really says

How to record ground truth in the review page (`uv run gps-plate-reader`) or with
`uv run ground-truth add`, and how it is used. Table and columns: [database.md](database.md#ground-truth).

## Rows

- One row per **reviewer and plate in a photo**. Several reviewers may record the same plate;
  `v_ground_truth` uses a human row before a model row, then the most recent. You can change
  or delete only your own rows. The review page shows a stored row read-only; "Edit"
  unlocks it, "Save" stores it, "Cancel" brings back the stored values. Someone else's row
  can be copied as a new row of your own.
- **Plate number:** in reading order, row by row from the top, left to right within a row
  (the numbers shown on the photo). Count every plate, also one the model did not detect:
  the numbers on the photo then differ from yours, so set the **region** of such a plate
  and of its neighbours (see below). A photo without any plate gets one row with plate
  no. 0 and "Plate in photo: no"; 0 is not allowed otherwise.
- Signs and plates without coordinates in the same photo (an agency sign, a "Geodätischer
  Referenzpunkt" header) get their own row with "Coordinates printed: no".
- **Identical files** (same hash, e.g. one photo in two logs) share their rows: record once.

## Plate, printed, legible

| Plate in photo | Coordinates printed | Coordinates legible |
|---|---|---|
| no | – (set automatically) | – (set automatically) |
| yes / can't tell | no (e.g. a bronze disc) | – (set automatically) |
| yes / can't tell | can't tell | no (set automatically) |
| yes / can't tell | yes | **choose:** yes / partly / no |

"Legible" refers to the coordinates only, as seen in the photo at full resolution (zoom in).

## Text

The **printed coordinates as you read them**, with their labels; other lines are not needed.

- Copy what is printed, including labels, hemisphere words and the symbols `°`, `'`, `"`
  (write them even where they are hard to see: they are always printed and the parser needs
  them to tell latitude from longitude): `Länge: 13° 03' 28,963"`,
  `49° 56,9641' nördl. Breite`, `32U 686487,0 E`.
- **Illegible character:** `?`, one per character, only for digits and letters:
  `Länge: 11° 33' ??,???"`, `Nordwert: 5 777 ??5,9 m`. Never use `?` for a symbol.
- **Probable character:** in brackets with a question mark: `[8?]` (as the model is asked
  to write it). It is taken as read.
- "Copy model text" fills the field with the selected model reading as a start; correct it
  against the photo.

While typing, the page shows what the parser makes of the text: the position, or for a text
with `?` the range the position can lie in. A coordinate with `?` is shown as partly legible
(not as an error); next to a legible coordinate of the other kind (geographic vs UTM) it is
cross-checked by its legible digits, which catches a typo in the legible digits as well. A
UTM zone with `?` (`?2U`) gives no cross-check: its fills lie in different zones.

**A fully legible coordinate** → exact position (`lat`, `lon`), also when a `?` stands
outside it: in a height (`??4,5 m`), a label (`n????. Breite`) or the other coordinate (UTM
legible, geographic not). A coordinate is fully legible when it comes out the same with
every `?` as 0 and as 9. **A `?` in every coordinate** → no exact position; scored by range: every `?` filled with 0 and with 9 (5 where 9 is impossible,
e.g. the tens of minutes) spans the area the position can lie in. Unknown degrees make the
range very large; such a row only shows whether a reading contradicts the legible digits.
`reparse-plates` parses the rows' texts again after parser changes (the review time stays).

## Names and place

- **Names printed on the plate:** town, state and agency exactly as printed, separated by
  `;` (`Landeshauptstadt Kiel; LGB`, `Bayerische Vermessungsverwaltung`). Not the title.
  The scoring checks whether the model read them; `ground-truth places` checks that the place
  check accepts the true position with these names.
- **Where the plate is:** from any source (e.g. a note in the photo, the log); say which in
  the notes.
- **Physical plate:** the reference point, if you know it. Type its name, or a part of
  its name, city or state that only one plate has (case and accents do not matter: `koeln`
  finds Köln); the line under the field says which plate that is and which others have a
  similar name (`Potsdam`: also Potsdam (2), Potsdam (3)), or which plates match.
  `#12` also works for an id. A plate is named after its listing entry, not always after
  the place on it (Diesdorf is "Magdeburg"). This also **links** the model's
  reading of this plate to it (`link_method` `truth`), even if the reading is invented or set
  aside: the reading is paired with your row as in the scoring (position, region, number).
  Saving or deleting such a row regroups the physical plates (well under a second: place
  checks and text similarities are cached; the server fills the caches in the background
  during its first seconds by regrouping an in-memory copy of the database). An invented
  coordinate stays set aside and does not move the plate's estimate. A photo in which the
  model found no plate (a plate it missed, or the spot of a plate without it: plate no. 0)
  is listed under the plate you name, in the tree and in the map's image list; it adds no
  reading, so its photo count and estimate stay as they are.

## Region

If the detected corners are wrong, set the true ones: "from detection" (then drag the
handles) or "click 4 corners" (top left, top right, bottom right, bottom left). Handles stay
within the image. "From detection" takes the corners of the selected detected plate.

The scoring pairs a reading with your row by position first, then by region, then by
number. With an illegible plate only region and number are left, so in a photo with an
undetected plate give each row a region: otherwise the readings are paired by number and
shift onto the wrong plates.

**Numbering help:** once a region is set (4th click, handle dragged, "from detection"),
"Plate no." is filled in from its position among your other regions in the photo; you
can overwrite it. Below your rows the page warns about numbers used twice, gaps, plate
no. 0 with a plate, numbers that do not match the regions' reading order, and rows without
a region (not checked). "Renumber by region" numbers your rows with a region in reading
order, on the numbers your rows without a region leave free, after a confirmation.

## Scoring

`uv run ground-truth evaluate [--details]` scores every model reading of the reviewed
photos (verdicts: [database.md](database.md#ground-truth)). It is computed on demand, so it
follows the current parser. Plates of a reviewed photo without a row of their own are
`unscored`.

`uv run ground-truth repairs` checks the digit repairs of the plates' own cross-checks
against the reviewed positions: per reading, is the repaired value the true one, and a
summary per number of changed digits (the basis for repair stage 2, [parsing.md](parsing.md)).
