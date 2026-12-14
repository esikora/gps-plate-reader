"""Group plate sightings into physical plates (reference points) and combine their readings.

A `plate` row is one sighting: one plate in one photo, read by one extraction run. This
module decides which physical plate (`reference_point`) each sighting shows, and what the
best coordinate of each physical plate is. It is deterministic and recomputes everything
from the stored readings, so it can run after every extraction and after re-parsing.

Linking, in this order (a manual link, link_method 'manual', is never changed):
0. truth:      a sighting paired with a counting ground-truth row that names its physical
               plate (truth.truth_links, pairing as in the scoring) -> that plate
1. waypoint:   any valid coordinate of the sighting lies within LINK_WAYPOINT_M of a station
               waypoint of the listing -> that station's reference point (nearest wins)
2. coordinate: the remaining sightings are clustered: two sightings belong together if any of
               their valid coordinates are within CLUSTER_M. A cluster within CLUSTER_M of the
               readings of a plate already linked (by ground truth or by hand, e.g. a
               discovered plate whose first photo a reviewer confirmed) joins that plate.
               Each other cluster is a plate that the listing does not define -> reference
               point with origin 'discovered'
   copy:       a cluster from one photo whose own cross-check did not pass (unverified) is a
               misread copy of a known plate if it lies within COPY_M of that plate and its
               text shares a word with it that few known plates have (COPY_WORD_PLATES), e.g.
               'Spechtsbrunn' or 'Hannover'; it joins that plate (link_method 'text') instead
               of becoming a new one. Known: listed stations with sightings and verified
               clusters (two photos or a passed cross-check). A real second plate of the same
               town stays separate as soon as a second photo or its cross-check confirms it.
3. photo:      a sighting without a valid coordinate in a photo with a GPS position (exif.py,
               own phone photos) joins the physical plate nearest to that position, if one
               lies within photo_limit_m (PHOTO_NEAR_M, more for a vague phone position);
               plate positions from its linked readings, else its station waypoint
4. text:       a sighting without a valid coordinate joins the sighting whose transcription is
               most similar (ratio >= TEXT_SIMILARITY), e.g. a reading with a garbled number

Names of discovered plates: the place named on the plate (place check), else the nearest
place of the gazetteer, else 'unlisted <lat> <lon>'; repeated names get ' (2)', ' (3)'.
Generated names follow the estimate; a name given by hand is kept.

Any coordinate counts for linking, not only the first: a misread digit typically moves one
representation by kilometres, while the other one still points to the right plate. Except
on a plate with cross_check 'repaired' (a unique one-digit repair explains the mismatch):
its misread value takes no part, and the other value counts as verified.

Estimate per reference point: every valid coordinate of its sightings is a candidate. A
candidate is supported by each photo that has a coordinate agreeing with it (within the
printed precision of both). Ranking: photos whose own cross-check passed (or whose
ground-truth row confirms that coordinate), then photos whose cross-check was repaired
(one digit), then all photos,
then the finer printed precision. Byte-identical photos (same sha256) and several readings
of the same photo (different models) count as one photo. If two disagreeing values have
equal support, the station waypoint of a listed plate (within LINK_WAYPOINT_M) or the GPS
position of one of its photos (within photo_limit_m) breaks the tie when only one of them
lies near it (status 'single': nothing confirms it, but the other value is ruled out).

Plausibility, before linking. A coordinate takes part in linking and in the estimate if
1. it is established: another photo agrees within CLUSTER_M, or it is part of its plate's
   passed cross-check or the other value of a repaired one (unless the place on the
   plate contradicts it), or it lies within LINK_WAYPOINT_M of a station waypoint, or it
   agrees (within the printed precision of both) with the exact position of the counting
   ground-truth row its sighting is paired with (a reviewer read it in the photo), or it
   lies within photo_limit_m of the GPS position of its own photo (exif.py); else
2. its place check (places.py) decides: kept only if a place or state named on the plate
   itself confirms it. A place named only in the log, or no verdict, is not enough: a
   single unverified reading is too often invented by the model (unreadable plates read
   as complete texts) or misread. It waits for a second photo.
3. Without geodata (no `fetch-geodata`), instead: kept if a known plate (station waypoint
   or established reading) lies within PLAUSIBLE_M.
A set-aside coordinate stays in the database (place_check / place_note, estimate_m) but takes
no part in linking or in the estimate, so misreads stay out of the physical plates while new
plates are accepted once verified. Nothing is hard-coded about where the plates are.
"""

from __future__ import annotations

import difflib
import json
import math
import re
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from types import SimpleNamespace

from . import places
from .parse_coords import CROSS_CHECK_OK_M, resolution_m

LINK_WAYPOINT_M = 300       # sighting -> listing station
CLUSTER_M = 100             # sighting <-> sighting (plates not in the listing)
TEXT_SIMILARITY = 0.8
TEXT_MIN_CHARS = 40         # shorter transcriptions are too unspecific to link by text
PLAUSIBLE_M = 50_000        # without geodata: unverified single reading farther from every known plate
COPY_M = 25_000             # unverified cluster this close to a known plate ...
COPY_WORD_PLATES = 2        # ... sharing a word that at most this many known plates have: a copy
COPY_WORD_CHARS = 5         # shorter words are too common
PHOTO_NEAR_M = 100          # reading <-> GPS position of its photo: plausible, or link a photo
PHOTO_FAR_M = 500           # farther: the reading is suspect (flag in the review page)


def photo_limit_m(accuracy_m: float | None) -> float:
    """How far a plate may lie from the photo's GPS position: PHOTO_NEAR_M, or twice the
    positioning error the phone reported if that is larger."""
    return max(PHOTO_NEAR_M, 2 * (accuracy_m or 0))


@dataclass
class _Coord:
    coordinate_id: int
    plate_id: int
    lat: float
    lon: float
    res_m: float
    place: places.PlaceCheck | None = None


@dataclass
class _Sighting:
    plate_id: int
    photo: str
    reference_point_id: int | None
    link_method: str | None
    text: str
    cross_check_ok: bool
    log_text: str = ""
    coords: list[_Coord] = field(default_factory=list)
    implausible: list[_Coord] = field(default_factory=list)   # far from every known plate
    truth_confirmed: set[int] = field(default_factory=set)   # coordinate_ids agreeing with ground truth
    repaired: bool = False                                   # own cross-check repaired (one digit)
    misread: list[_Coord] = field(default_factory=list)       # the repaired (misread) value
    repair_confirmed: set[int] = field(default_factory=set)  # the other value, which the repair confirms
    photo_pos: tuple[float, float, float | None] | None = None   # GPS of the photo: lat, lon, accuracy


def distance_m(lat1, lon1, lat2, lon2) -> float:
    r = 6_371_000
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = (math.sin((p2 - p1) / 2) ** 2
         + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2)
    return 2 * r * math.asin(math.sqrt(a))


def _near(a: _Coord, b: _Coord, limit_m: float) -> bool:
    if abs(a.lat - b.lat) * 111_000 > limit_m:          # cheap pre-filter
        return False
    return distance_m(a.lat, a.lon, b.lat, b.lon) <= limit_m


def _agree(a: _Coord, b: _Coord) -> bool:
    """Same value within the printed precision of both (as for the cross-check)."""
    return _near(a, b, max(CROSS_CHECK_OK_M, a.res_m + b.res_m))


def _normalized(text: str) -> str:
    return " ".join(re.sub(r"[^0-9a-zäöüß]+", " ", text.lower()).split())


def _load(conn: sqlite3.Connection) -> dict[int, _Sighting]:
    sightings = {}
    for r in conn.execute(
            """SELECT p.plate_id, p.image_id, p.reference_point_id, p.link_method, p.plate_text,
                      p.cross_check, i.sha256, l.text AS log_text
               FROM plate p JOIN image i ON i.image_id = p.image_id
               LEFT JOIN log_entry l ON l.log_id = i.log_id"""):
        sightings[r["plate_id"]] = _Sighting(
            r["plate_id"], r["sha256"] or f"image:{r['image_id']}", r["reference_point_id"],
            r["link_method"], r["plate_text"] or "", r["cross_check"] == "ok", r["log_text"] or "",
            repaired=r["cross_check"] == "repaired")
    for r in conn.execute(
            """SELECT coordinate_id, plate_id, format, parsed, lat, lon, repair FROM coordinate
               WHERE origin = 'plate' AND valid = 1 AND lat IS NOT NULL AND plate_id IS NOT NULL"""):
        if s := sightings.get(r["plate_id"]):
            pc = SimpleNamespace(format=r["format"], parsed=json.loads(r["parsed"]))
            c = _Coord(r["coordinate_id"], r["plate_id"], r["lat"], r["lon"], resolution_m(pc))
            (s.misread if s.repaired and r["repair"] else s.coords).append(c)
    positions = {r["image_id"]: (r["lat"], r["lon"], json.loads(r["parsed"] or "{}").get("accuracy_m"))
                 for r in conn.execute("SELECT image_id, lat, lon, parsed FROM coordinate "
                                       "WHERE origin = 'exif' AND lat IS NOT NULL")}
    if positions:
        for r in conn.execute("SELECT plate_id, image_id FROM plate"):
            if (s := sightings.get(r["plate_id"])) and (pos := positions.get(r["image_id"])):
                s.photo_pos = pos
    return sightings


_gazetteers: dict = {}


def _gazetteer() -> places.Gazetteer | None:
    """State outlines and place names from data/geo (None if not fetched: no place checks)."""
    key = str(places.GEO_DIR)
    if key not in _gazetteers:
        _gazetteers[key] = places.Gazetteer.load(places.GEO_DIR)
    return _gazetteers[key]


def _set_aside_implausible(conn, sightings: dict[int, _Sighting], place_checked: bool,
                           truth_positions: dict[int, tuple] | None = None) -> None:
    stations = [(w["lat"], w["lon"]) for w in conn.execute(
        "SELECT lat, lon FROM waypoint WHERE reference_point_id IS NOT NULL AND lat IS NOT NULL")]
    coords = sorted(((c, s) for s in sightings.values() for c in s.coords), key=lambda cs: cs[0].lat)
    window = CLUSTER_M / 111_000
    established: set[int] = set()
    for k, (a, sa) in enumerate(coords):
        for b, sb in coords[k + 1:]:
            if b.lat - a.lat > window:
                break
            if sa.photo != sb.photo and _near(a, b, CLUSTER_M):
                established |= {a.coordinate_id, b.coordinate_id}
    for s in sightings.values():
        if s.cross_check_ok:
            established |= {a.coordinate_id for a in s.coords for b in s.coords
                            if a is not b and _agree(a, b)}
    for c, _ in coords:
        if any(distance_m(c.lat, c.lon, lat, lon) <= LINK_WAYPOINT_M for lat, lon in stations):
            established.add(c.coordinate_id)
    # a reviewer read the coordinate in the photo: the reading that agrees with it is right
    for plate_id, (lat, lon, res) in (truth_positions or {}).items():
        if s := sightings.get(plate_id):
            s.truth_confirmed = {c.coordinate_id for c in s.coords
                                 if distance_m(c.lat, c.lon, lat, lon) <= max(CROSS_CHECK_OK_M, c.res_m + res)}
            established |= s.truth_confirmed
    # the phone's GPS position of the photo: a reading close to it is plausible
    for s in sightings.values():
        if s.photo_pos:
            lat, lon, acc = s.photo_pos
            established |= {c.coordinate_id for c in s.coords
                            if distance_m(c.lat, c.lon, lat, lon) <= photo_limit_m(acc)}
    # digit repair stage 2: a unique one-digit repair confirms the other value of the plate,
    # unless the place named on the plate contradicts it
    for s in sightings.values():
        if s.repaired:
            s.repair_confirmed = {c.coordinate_id for c in s.coords
                                  if not (c.place and c.place.result == "contradicts")}
            established |= s.repair_confirmed
    known = stations + [(c.lat, c.lon) for c, _ in coords if c.coordinate_id in established]
    lat_window = PLAUSIBLE_M / 111_000

    def plausible(c: _Coord) -> bool:
        if c.coordinate_id in established:
            return True
        if place_checked:
            return bool(c.place and c.place.result == "consistent" and c.place.on_plate)
        return any(abs(lat - c.lat) <= lat_window and distance_m(c.lat, c.lon, lat, lon) <= PLAUSIBLE_M
                   for lat, lon in known)

    for s in sightings.values():
        s.implausible = [c for c in s.coords if not plausible(c)]
        s.coords = [c for c in s.coords if plausible(c)]


def _link_waypoints(conn, sightings: dict[int, _Sighting]) -> None:
    stations = [(w["reference_point_id"], w["lat"], w["lon"]) for w in conn.execute(
        "SELECT reference_point_id, lat, lon FROM waypoint "
        "WHERE reference_point_id IS NOT NULL AND lat IS NOT NULL")]
    for s in sightings.values():
        if s.link_method == "manual":
            continue
        s.reference_point_id, s.link_method = None, None
        best = min(((distance_m(c.lat, c.lon, lat, lon), rp) for c in s.coords
                    for rp, lat, lon in stations), default=None)
        if best and best[0] <= LINK_WAYPOINT_M:
            s.reference_point_id, s.link_method = best[1], "waypoint"


def _link_by_truth(sightings: dict[int, _Sighting], links: dict[int, int]) -> None:
    """A ground-truth row naming the physical plate decides (except over manual links)."""
    for plate_id, rp in links.items():
        s = sightings.get(plate_id)
        if s and s.link_method != "manual":
            s.reference_point_id, s.link_method = rp, "truth"


def _clusters(sightings: list[_Sighting]) -> list[list[_Sighting]]:
    parent = list(range(len(sightings)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    coords = sorted(((c, i) for i, s in enumerate(sightings) for c in s.coords),
                    key=lambda ci: ci[0].lat)
    lat_window = CLUSTER_M / 111_000
    for k, (a, i) in enumerate(coords):
        for b, j in coords[k + 1:]:
            if b.lat - a.lat > lat_window:
                break
            if _near(a, b, CLUSTER_M):
                parent[find(i)] = find(j)
    groups: dict[int, list[_Sighting]] = {}
    for i, s in enumerate(sightings):
        groups.setdefault(find(i), []).append(s)
    return list(groups.values())


def _verified(group: list[_Sighting]) -> bool:
    return len({s.photo for s in group}) >= 2 or any(s.cross_check_ok or s.truth_confirmed
                                                     or s.repair_confirmed for s in group)


def _words(group: list[_Sighting]) -> set[str]:
    return {w for s in group for w in _normalized(s.text).split()
            if len(w) >= COPY_WORD_CHARS and w.isalpha()}


def _find_copies(clusters: list[list[_Sighting]], known: list[tuple]) -> dict[int, tuple]:
    """Unverified clusters that are misread copies of a known plate: index -> known key."""
    words = {key: _words(group) for key, group in known}
    plates_with = Counter(w for ws in words.values() for w in ws)
    copies = {}
    for i, group in enumerate(clusters):
        if _verified(group):
            continue
        mine, best = _words(group), None
        for key, other in known:
            if not any(plates_with[w] <= COPY_WORD_PLATES for w in mine & words[key]):
                continue
            d = min(distance_m(a.lat, a.lon, b.lat, b.lon)
                    for s in group for a in s.coords for t in other for b in t.coords)
            if d <= COPY_M and (best is None or d < best[0]):
                best = (d, key)
        if best:
            copies[i] = best[1]
    return copies


def _link_discovered(conn, sightings: dict[int, _Sighting], previous: dict[int, int | None]) -> None:
    """Cluster the sightings not linked to a station; each cluster is a discovered plate,
    unless it is a misread copy of a known plate (see the module doc). A cluster keeps the
    discovered reference point most of its sightings had before."""
    discovered = {r[0] for r in conn.execute(
        "SELECT reference_point_id FROM reference_point WHERE origin = 'discovered'")}
    open_ = [s for s in sightings.values() if s.reference_point_id is None and s.coords]
    claimed: set[int] = {s.reference_point_id for s in sightings.values()
                         if s.link_method == "manual" and s.reference_point_id}
    clusters = sorted(_clusters(open_), key=lambda g: -len(g))     # big clusters choose first
    stations: dict[int, list[_Sighting]] = {}
    for s in sightings.values():
        if s.reference_point_id and s.coords:
            stations.setdefault(s.reference_point_id, []).append(s)
    known = [(("rp", rp), g) for rp, g in stations.items()]
    known += [(("cluster", i), g) for i, g in enumerate(clusters) if _verified(g)]
    copies = _find_copies(clusters, known)
    cluster_rp: dict[int, int] = {}
    for i, group in enumerate(clusters):
        # next to the readings of a plate linked already (ground truth, by hand): that plate
        near = [(d, rp) for rp, g in stations.items()
                if (d := min(distance_m(a.lat, a.lon, b.lat, b.lon)
                             for s in group for a in s.coords for t in g for b in t.coords)) <= CLUSTER_M]
        if near:
            rp = min(near)[1]
            cluster_rp[i] = rp
            for s in group:
                s.reference_point_id, s.link_method = rp, "coordinate"
            continue
        if i in copies:
            continue
        votes = Counter(previous[s.plate_id] for s in group
                        if previous[s.plate_id] in discovered and previous[s.plate_id] not in claimed)
        if votes:
            rp = votes.most_common(1)[0][0]
        else:
            c = _estimate(group)[0]
            rp = conn.execute("INSERT INTO reference_point (name, origin) VALUES (?, 'discovered')",
                              (_unique_name(conn, f"unlisted {c.lat:.4f} {c.lon:.4f}"),)).lastrowid
        claimed.add(rp)
        cluster_rp[i] = rp
        for s in group:
            s.reference_point_id, s.link_method = rp, "coordinate"
    for i, (kind, ref) in copies.items():
        rp = ref if kind == "rp" else cluster_rp[ref]
        for s in clusters[i]:
            s.reference_point_id, s.link_method = rp, "text"


def _unique_name(conn, name: str) -> str:
    n, candidate = 1, name
    while conn.execute("SELECT 1 FROM reference_point WHERE name = ?", (candidate,)).fetchone():
        n += 1
        candidate = f"{name} ({n})"
    return candidate


_AUTO_NAME_RE = re.compile(r"unlisted -?\d+\.\d{4} -?\d+\.\d{4}(?: \(\d+\))?")


_PLATE_PLACE_RE = re.compile(r"plate names (.+) \(\d+ km\)$")


def generated_name(name: str, city: str | None) -> bool:
    """A name the regroup made (and may change): "unlisted <lat> <lon>" or the city (+ " (n)")."""
    return bool(_AUTO_NAME_RE.fullmatch(name)
                or (city and re.fullmatch(re.escape(city) + r"(?: \(\d+\))?", name)))


def _place_name(group: list[_Sighting], lat: float, lon: float, gazetteer) -> str | None:
    """The place named on the plate (most photos), else the nearest place."""
    named = Counter()
    for s in group:
        for n in {m[1] for c in s.coords if c.place and c.place.on_plate and c.place.result == "consistent"
                  and (m := _PLATE_PLACE_RE.match(c.place.note))}:
            named[n] += 1
    if named:
        return named.most_common(1)[0][0]
    near = gazetteer.places_near(lat, lon) if gazetteer else []
    return near[0][0][0] if near else None


def _name_discovered(conn, groups: dict[int, list[_Sighting]], gazetteer) -> None:
    """Generated names follow the estimate, which can move when a misread value is set aside.
    Names given by hand are kept; the id never changes."""
    rows = conn.execute("SELECT reference_point_id, name, city, est_lat, est_lon, origin "
                        "FROM reference_point ORDER BY reference_point_id").fetchall()
    auto = [r for r in rows if r["origin"] == "discovered" and r["est_lat"] is not None
            and generated_name(r["name"], r["city"])]
    auto_ids = {r["reference_point_id"] for r in auto}
    used = {r["name"] for r in rows if r["reference_point_id"] not in auto_ids}
    wanted = {}
    for r in auto:
        lat, lon = r["est_lat"], r["est_lon"]
        place = _place_name(groups.get(r["reference_point_id"], []), lat, lon, gazetteer)
        base = place or f"unlisted {lat:.4f} {lon:.4f}"
        name, n = base, 1
        while name in used:
            n += 1
            name = f"{base} ({n})"
        used.add(name)
        wanted[r["reference_point_id"]] = (name, place, gazetteer.state_at(lat, lon) if gazetteer else None)
    for rp in wanted:                                   # free the names first (UNIQUE)
        conn.execute("UPDATE reference_point SET name = ? WHERE reference_point_id = ?", (f"~{rp}", rp))
    for rp, (name, city, state) in wanted.items():
        conn.execute("UPDATE reference_point SET name = ?, city = ?, state = ? WHERE reference_point_id = ?",
                     (name, city, state, rp))


_similarities: dict[tuple[str, str], float] = {}


def _similarity(text: str, m: difflib.SequenceMatcher) -> float:
    """difflib ratio of `text` and the matcher's text; 0 when it cannot reach TEXT_SIMILARITY.
    Cached: the review page regroups after each saved row, mostly with the same texts."""
    key = (text, m.b)
    if key not in _similarities:
        m.set_seq1(text)
        _similarities[key] = (m.ratio() if m.real_quick_ratio() >= TEXT_SIMILARITY
                              and m.quick_ratio() >= TEXT_SIMILARITY else 0.0)
    return _similarities[key]


def _link_by_photo(conn, sightings: dict[int, _Sighting]) -> None:
    """Sightings without a valid coordinate in a photo with a GPS position join the nearest
    physical plate within photo_limit_m (module doc, step 3)."""
    if not any(s.photo_pos for s in sightings.values()):
        return
    coords: dict[int, list[_Coord]] = {}
    for s in sightings.values():
        if s.reference_point_id and s.coords:
            coords.setdefault(s.reference_point_id, []).extend(s.coords)
    where = {rp: (sum(c.lat for c in cs) / len(cs), sum(c.lon for c in cs) / len(cs))
             for rp, cs in coords.items()}
    for w in conn.execute("SELECT reference_point_id, lat, lon FROM waypoint "
                          "WHERE reference_point_id IS NOT NULL AND lat IS NOT NULL"):
        where.setdefault(w["reference_point_id"], (w["lat"], w["lon"]))
    for s in sightings.values():
        if s.reference_point_id or s.coords or not s.photo_pos or s.link_method == "manual":
            continue
        lat, lon, acc = s.photo_pos
        best = min(((distance_m(lat, lon, plat, plon), rp) for rp, (plat, plon) in where.items()),
                   default=None)
        if best and best[0] <= photo_limit_m(acc):
            s.reference_point_id, s.link_method = best[1], "photo"


def _link_by_text(sightings: dict[int, _Sighting]) -> None:
    # one matcher per linked text: difflib indexes the second sequence, so it is built once
    # and only the first one is swapped (indexing it per pair took seconds per regroup)
    linked = [(s, difflib.SequenceMatcher(None, "", _normalized(s.text)))
              for s in sightings.values() if s.reference_point_id]
    for s in sightings.values():
        if s.reference_point_id or s.coords:
            continue
        text = _normalized(s.text)
        if len(text) < TEXT_MIN_CHARS:
            continue
        best, best_ratio = None, TEXT_SIMILARITY
        for other, m in linked:
            if (ratio := _similarity(text, m)) >= best_ratio:
                best, best_ratio = other, ratio
        if best:
            s.reference_point_id, s.link_method = best.reference_point_id, "text"


def _estimate(group: list[_Sighting], stations: list[tuple[float, float]] = ()
              ) -> tuple[_Coord, str, int] | None:
    """Best coordinate of one physical plate, its status and the number of supporting photos."""
    coords = [c for s in group for c in s.coords]
    if not coords:
        return None
    by_plate = {s.plate_id: s for s in group}

    def support(cand: _Coord) -> tuple[set, set, set]:
        photos, checked, repaired = set(), set(), set()
        for c in coords:
            if _agree(cand, c):
                s = by_plate[c.plate_id]
                photos.add(s.photo)
                if s.cross_check_ok or c.coordinate_id in s.truth_confirmed:
                    checked.add(s.photo)
                elif c.coordinate_id in s.repair_confirmed:
                    repaired.add(s.photo)
        return checked, repaired, photos

    scored = []
    for cand in coords:
        checked, repaired, photos = support(cand)
        scored.append(((len(checked), len(repaired), len(photos), -cand.res_m), cand, photos))
    scored.sort(key=lambda x: x[0], reverse=True)
    (top, best, photos) = scored[0]
    rival = next(((sc, c, ph) for sc, c, ph in scored[1:] if not _agree(c, best)), None)

    # where the plate must be: its station waypoint, the GPS positions of its photos
    anchors = [(lat, lon, LINK_WAYPOINT_M) for lat, lon in stations]
    anchors += [(s.photo_pos[0], s.photo_pos[1], photo_limit_m(s.photo_pos[2])) for s in group if s.photo_pos]

    def at_station(c: _Coord) -> bool:
        return any(distance_m(c.lat, c.lon, lat, lon) <= limit for lat, lon, limit in anchors)

    if rival and rival[0][:3] == top[:3]:
        if at_station(best) != at_station(rival[1]):
            if at_station(rival[1]):
                _, best, photos = rival
            status = "single"
        else:
            status = "conflict"
    elif top[0] >= 1 or top[1] >= 1 or top[2] >= 2:
        status = "confirmed"
    else:
        status = "single"
    return best, status, len(photos)


ESTIMATE_HINT = "vs estimate: "


def _estimate_repair(conn, c: _Coord, best: _Coord) -> str | None:
    """A unique digit repair that makes a differing reading equal to its plate's estimate
    (an explanation, never support: see repair.py)."""
    from .parse_coords import ParsedCoordinate
    from .repair import repairs, unique_repair
    row = conn.execute("SELECT format, epsg, parsed FROM coordinate WHERE coordinate_id = ?",
                       (c.coordinate_id,)).fetchone()
    pc = ParsedCoordinate("", row["format"], None, row["epsg"], json.loads(row["parsed"]))
    allowed = max(CROSS_CHECK_OK_M, c.res_m + best.res_m)
    found = unique_repair([(pc.format, r) for r in repairs(pc, best.lat, best.lon, allowed)])
    return f"{ESTIMATE_HINT}{found[1].describe(found[0])} ({found[1].distance_m:.2f} m)" if found else None


def _store_estimate_hints(conn, hints: dict[int, list[str]]) -> None:
    """Replace the 'vs estimate' entries in plate.warnings (the parser's entries stay)."""
    for plate_id, raw in conn.execute("SELECT plate_id, warnings FROM plate WHERE warnings LIKE ? OR plate_id IN "
                                      f"({','.join(map(str, hints)) or 'NULL'})", (f"%{ESTIMATE_HINT}%",)).fetchall():
        kept = [w for w in json.loads(raw or "[]") if not w.startswith(ESTIMATE_HINT)]
        conn.execute("UPDATE plate SET warnings = ? WHERE plate_id = ?",
                     (json.dumps(kept + hints.get(plate_id, []), ensure_ascii=False), plate_id))


def warm_caches(conn: sqlite3.Connection) -> None:
    """Fill the caches of update_groups (gazetteer, place checks, text similarities) by
    regrouping an in-memory copy of the database: the review page regroups after saving a
    row, which takes seconds while the caches are empty and well under a second afterwards.
    The database itself is not written."""
    copy = sqlite3.connect(":memory:")
    try:
        conn.backup(copy)
        copy.row_factory = conn.row_factory
        copy.execute("PRAGMA foreign_keys = ON")
        update_groups(copy)
    finally:
        copy.close()


def update_groups(conn: sqlite3.Connection) -> dict[str, int]:
    """Link all sightings to reference points, create/remove discovered points, recompute
    the estimates. Returns counts for reporting."""
    with conn:
        sightings = _load(conn)
        previous = {pid: s.reference_point_id for pid, s in sightings.items()}
        conn.execute("UPDATE coordinate SET place_check = NULL, place_note = NULL WHERE origin = 'plate'")
        if gazetteer := _gazetteer():
            for s in sightings.values():
                for c in s.coords:
                    c.place = gazetteer.check(c.lat, c.lon, s.text, s.log_text)
                    if c.place:
                        conn.execute("UPDATE coordinate SET place_check = ?, place_note = ? "
                                     "WHERE coordinate_id = ?", (c.place.result, c.place.note, c.coordinate_id))
        from .truth import truth_links, truth_pairs, truth_positions   # truth imports db/places only
        pairs = truth_pairs(conn)
        _set_aside_implausible(conn, sightings, gazetteer is not None, truth_positions(conn, pairs))
        _link_waypoints(conn, sightings)
        _link_by_truth(sightings, truth_links(conn, pairs))
        _link_discovered(conn, sightings, previous)
        _link_by_photo(conn, sightings)
        _link_by_text(sightings)

        for s in sightings.values():
            conn.execute("UPDATE plate SET reference_point_id = ?, link_method = ?, group_check = NULL "
                         "WHERE plate_id = ?", (s.reference_point_id, s.link_method, s.plate_id))
            conn.execute("UPDATE coordinate SET reference_point_id = ?, estimate_m = NULL "
                         "WHERE plate_id = ?", (s.reference_point_id, s.plate_id))
        # a discovered plate without readings goes, unless someone worked on it: official data,
        # notes (also "created by" of a plate made by hand), ground truth, or visual matching
        # (its templates and matches would go with it)
        conn.execute(
            """DELETE FROM reference_point WHERE origin = 'discovered'
               AND reference_point_id NOT IN (SELECT reference_point_id FROM plate
                                              WHERE reference_point_id IS NOT NULL)
               AND reference_point_id NOT IN (SELECT reference_point_id FROM ground_truth
                                              WHERE reference_point_id IS NOT NULL)
               AND reference_point_id NOT IN (SELECT reference_point_id FROM match_template)
               AND reference_point_id NOT IN (SELECT reference_point_id FROM visual_match)
               AND official_lat IS NULL AND status IS NULL AND notes IS NULL""")

        groups: dict[int, list[_Sighting]] = {}
        for s in sightings.values():
            if s.reference_point_id:
                groups.setdefault(s.reference_point_id, []).append(s)
        conn.execute("""UPDATE reference_point SET est_lat = NULL, est_lon = NULL, est_status = NULL,
                        est_coordinate_id = NULL, photos = NULL, supporting_photos = NULL""")
        stations: dict[int, list] = {}
        for w in conn.execute("SELECT reference_point_id, lat, lon FROM waypoint "
                              "WHERE reference_point_id IS NOT NULL AND lat IS NOT NULL"):
            stations.setdefault(w["reference_point_id"], []).append((w["lat"], w["lon"]))
        counts = Counter()
        hints: dict[int, list[str]] = {}
        for rp, group in groups.items():
            photos = len({s.photo for s in group})
            est = _estimate(group, stations.get(rp, []))
            if est is None:
                conn.execute("UPDATE reference_point SET photos = ? WHERE reference_point_id = ?",
                             (photos, rp))
                continue
            best, status, supporting = est
            counts[status] += 1
            conn.execute(
                """UPDATE reference_point SET est_lat = ?, est_lon = ?, est_status = ?,
                       est_coordinate_id = ?, photos = ?, supporting_photos = ?
                   WHERE reference_point_id = ?""",
                (best.lat, best.lon, status, best.coordinate_id, photos, supporting, rp))
            for s in group:
                for c in s.coords + s.implausible + s.misread:
                    conn.execute("UPDATE coordinate SET estimate_m = ? WHERE coordinate_id = ?",
                                 (distance_m(c.lat, c.lon, best.lat, best.lon), c.coordinate_id))
                    if not _agree(c, best) and (hint := _estimate_repair(conn, c, best)):
                        hints.setdefault(s.plate_id, []).append(hint)
                if s.coords:
                    agrees = any(_agree(c, best) for c in s.coords)
                    conn.execute("UPDATE plate SET group_check = ? WHERE plate_id = ?",
                                 ("agrees" if agrees else "differs", s.plate_id))
        _store_estimate_hints(conn, hints)
        _name_discovered(conn, groups, gazetteer)
        counts["linked"] = sum(1 for s in sightings.values() if s.reference_point_id)
        counts["unlinked"] = len(sightings) - counts["linked"]
        counts["implausible"] = sum(len(s.implausible) for s in sightings.values())
        counts["discovered"] = conn.execute(
            "SELECT count(*) FROM reference_point WHERE origin = 'discovered'").fetchone()[0]
    return dict(counts)
