"""Place consistency: does a reading lie where its plate (or its log) says it is?

Two offline sources, fetched once with `uv run fetch-geodata` into data/geo/:
- states.geojson: outlines of the German states (BKG via geoBoundaries, dl-de/by-2-0)
- places.tsv: places with 1000+ inhabitants worldwide (GeoNames cities1000, CC BY 4.0)

The lookup goes from the reading to the names, not the other way round:
In this order:
1. place on the plate: a place within PLACE_RADIUS_M of the reading is named on the plate
   -> consistent (strongest; also outranks state words of sponsors and the like)
2. state on the plate: the plate names a state directly or through its agency ("Bayerische
   Vermessungsverwaltung", "LGB", "GeoSN"). The reading must lie in (or within
   STATE_TOLERANCE_M of) one of the named states -> consistent, otherwise contradicts.
3. far place on the plate (only if the plate names no state): the plate names a town with
   REVERSE_MIN_POP+ inhabitants, but the reading is farther than REVERSE_FAR_M from every
   place of that name -> contradicts ("Landeshauptstadt Hannover" read at 5° N). Not with a
   state named: state agencies print their head office on plates far away.
4. place or state in the log text -> consistent. Logs list many places of a whole trip, so
   log text can only support a reading, never contradict it.
Place names on the plate may differ in one letter (misread 'BOSTOCK' for ROSTOCK).
"""

from __future__ import annotations

import argparse
import io
import json
import math
import re
import sys
import unicodedata
import urllib.request
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

GEO_DIR = Path("data/geo")
STATES_URL = ("https://github.com/wmgeolab/geoBoundaries/raw/9469f09/releaseData/gbOpen/DEU/ADM1/"
              "geoBoundaries-DEU-ADM1_simplified.geojson")
PLACES_URL = "https://download.geonames.org/export/dump/cities1000.zip"

STATE_TOLERANCE_M = 5_000    # plates near a state border
PLACE_RADIUS_M = 25_000      # a named place this close supports the reading
MIN_NAME_CHARS = 4           # shorter place names match too much text
TYPO_MIN_CHARS = 6           # names this long may differ in one letter (plate text only)
REVERSE_MIN_POP = 5_000      # far place on the plate: only towns of this size count
REVERSE_FAR_M = 50_000       # ... and the reading must be this far from all of that name
_CELL = 0.5                  # grid cell (degrees) for the place lookup

# State named on the plate, directly or through its survey agency. Patterns run on normalized
# text (lower case, umlauts as ae/oe/ue, ß as ss). An abbreviation used by several agencies
# names all their states: (L)VermGeo is Sachsen-Anhalt, Rheinland-Pfalz and Schleswig-Holstein.
STATE_PATTERNS = {
    "Baden-Württemberg": r"baden\W?wuerttemberg",
    "Bayern": r"\bbayer(?:n|isch)",
    "Berlin": r"\bberlin",
    "Brandenburg": r"\bbrandenburg|\blgb\b",
    "Bremen": r"\bbremen\b|\bbremerhaven",
    "Hamburg": r"\bhamburg",
    "Hessen": r"\bhess(?:en|isch)",
    "Mecklenburg-Vorpommern": r"\bmecklenburg|\bvorpommern|\blaiv\b|\butm mv\b|\bmv\b$",
    "Niedersachsen": r"\bniedersachs|\blgln\b",
    "Nordrhein-Westfalen": r"\bnordrhein|\bnrw\b",      # not 'Westfalen' alone: sponsor names
    "Rheinland-Pfalz": r"\brheinland\W?pfalz|\bl?vermgeo\b",
    "Saarland": r"\bsaarland",
    "Sachsen": r"\bsachsen\b(?!\W?anhalt)|\bgeosn\b",
    "Sachsen-Anhalt": r"\bsachsen\W?anhalt|\bl?vermgeo\b",
    "Schleswig-Holstein": r"\bschleswig|\bholstein|\bl?vermgeo\b",
    "Thüringen": r"\bthuering",
}
_STATE_RES = {s: re.compile(p) for s, p in STATE_PATTERNS.items()}
# words that occur on plates and are also place names
_STOP_NAMES = {"punkt", "stadt", "mitte", "nord", "west", "sued", "berg", "dorf", "land", "hohe",
               "hoehe", "zone", "lage", "amt", "geo", "east", "north", "breite", "laenge",
               "amsterdam"}         # 'Pegel Amsterdam': height reference, not the location
# words that introduce a town name on a plate (besides any word ending in 'stadt')
_TOWN_WORDS = {"gemeinde", "landkreis", "kreis", "markt", "city", "ville", "gemeente"}


def normalize(text: str) -> str:
    t = text.casefold()
    for a, b in (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss")):
        t = t.replace(a, b)
    t = unicodedata.normalize("NFKD", t).encode("ascii", "ignore").decode()
    return " ".join(re.sub(r"[^a-z0-9]+", " ", t).split())


def distance_m(lat1, lon1, lat2, lon2) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = (math.sin((p2 - p1) / 2) ** 2
         + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2)
    return 2 * 6_371_000 * math.asin(math.sqrt(a))


def _in_ring(lat: float, lon: float, ring: list) -> bool:
    inside = False
    j = len(ring) - 1
    for i in range(len(ring)):
        xi, yi = ring[i]
        xj, yj = ring[j]
        if (yi > lat) != (yj > lat) and lon < (xj - xi) * (lat - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return inside


@dataclass
class _State:
    name: str
    polygons: list          # [[outer ring, hole, ...], ...] with [lon, lat] points
    bbox: tuple             # lon_min, lat_min, lon_max, lat_max

    def contains(self, lat: float, lon: float) -> bool:
        x0, y0, x1, y1 = self.bbox
        if not (x0 <= lon <= x1 and y0 <= lat <= y1):
            return False
        return any(_in_ring(lat, lon, poly[0]) and not any(_in_ring(lat, lon, h) for h in poly[1:])
                   for poly in self.polygons)


@dataclass(frozen=True)       # frozen: Gazetteer.check hands out cached instances
class PlaceCheck:
    result: str             # consistent | contradicts
    note: str
    on_plate: bool = True   # False: only the log names the place (support, no proof)


@dataclass
class Gazetteer:
    states: list[_State] = field(default_factory=list)
    places: dict = field(default_factory=dict)     # grid cell -> [(names, lat, lon)]
    by_name: dict = field(default_factory=dict)    # normalized name -> [(lat, lon, name)], towns only
    _checked: dict = field(default_factory=dict, repr=False)   # check() results by arguments

    @classmethod
    def load(cls, geo_dir: Path = GEO_DIR) -> Gazetteer | None:
        """None if the data has not been fetched: place checks are skipped then."""
        states_file, places_file = geo_dir / "states.geojson", geo_dir / "places.tsv"
        if not states_file.exists() or not places_file.exists():
            return None
        g = cls()
        for f in json.loads(states_file.read_text(encoding="utf-8"))["features"]:
            g.add_state(f["properties"]["shapeName"], f["geometry"])
        with places_file.open(encoding="utf-8") as fh:
            for line in fh:
                names, lat, lon, *pop = line.rstrip("\n").split("\t")
                g.add_place(names.split("|"), float(lat), float(lon), int(pop[0] or 0) if pop else 0)
        return g

    def add_state(self, name: str, geometry: dict) -> None:
        polys = geometry["coordinates"] if geometry["type"] == "MultiPolygon" else [geometry["coordinates"]]
        pts = [p for poly in polys for p in poly[0]]
        bbox = (min(p[0] for p in pts), min(p[1] for p in pts), max(p[0] for p in pts), max(p[1] for p in pts))
        self.states.append(_State(name, polys, bbox))

    def add_place(self, names: list[str], lat: float, lon: float, population: int = 0) -> None:
        key = (math.floor(lat / _CELL), math.floor(lon / _CELL))
        self.places.setdefault(key, []).append((names, lat, lon))
        if population >= REVERSE_MIN_POP:
            for n in {normalize(name) for name in names}:
                self.by_name.setdefault(n, []).append((lat, lon, names[0]))

    def state_at(self, lat: float, lon: float) -> str | None:
        return next((s.name for s in self.states if s.contains(lat, lon)), None)

    def states_near(self, lat: float, lon: float) -> set[str]:
        """States at the point or within STATE_TOLERANCE_M of it (8 probe points)."""
        d_lat = STATE_TOLERANCE_M / 111_000
        d_lon = d_lat / max(math.cos(math.radians(lat)), 0.1)
        probes = [(lat, lon)] + [(lat + d_lat * math.sin(a), lon + d_lon * math.cos(a))
                                 for a in (k * math.pi / 4 for k in range(8))]
        return {s for p in probes if (s := self.state_at(*p))}

    def places_near(self, lat: float, lon: float) -> list[tuple[list[str], float]]:
        r_cells = math.ceil(PLACE_RADIUS_M / 111_000 / _CELL / max(math.cos(math.radians(lat)), 0.1))
        ci, cj = math.floor(lat / _CELL), math.floor(lon / _CELL)
        out = []
        for i in range(ci - 1, ci + 2):
            for j in range(cj - r_cells, cj + r_cells + 1):
                for names, plat, plon in self.places.get((i, j), []):
                    if (d := distance_m(lat, lon, plat, plon)) <= PLACE_RADIUS_M:
                        out.append((names, d))
        return sorted(out, key=lambda nd: nd[1])

    def _named_place(self, lat: float, lon: float, text: str, typos: bool = False
                     ) -> tuple[str, float] | None:
        padded = f" {text} "
        words = text.split()
        for names, d in self.places_near(lat, lon):
            for name in names:
                n = normalize(name)
                if len(n) < MIN_NAME_CHARS or n in _STOP_NAMES:
                    continue
                if f" {n} " in padded or (typos and len(n) >= TYPO_MIN_CHARS and _one_letter_off(n, words)):
                    return name, d
        return None

    def _far_place(self, lat: float, lon: float, text: str) -> tuple[str, float] | None:
        """A town (REVERSE_MIN_POP+) named on the plate as a town ('Landeshauptstadt Hannover',
        'Barbarossastadt Gelnhausen', 'Gemeinde X'), farther than REVERSE_FAR_M from the
        reading wherever a place of that name lies. Only names after such a town word count:
        other words can be place names too ('Friedrich Robert Helmert')."""
        words = text.split()
        starts = [k + 1 for k, w in enumerate(words[:-1]) if w.endswith("stadt") or w in _TOWN_WORDS]
        for k in starts:
            for size in (3, 2, 1):
                n = " ".join(words[k:k + size])
                if len(n) < MIN_NAME_CHARS or n in _STOP_NAMES or not (hits := self.by_name.get(n)):
                    continue
                nearest = min(distance_m(lat, lon, plat, plon) for plat, plon, _ in hits)
                if nearest > REVERSE_FAR_M:
                    return hits[0][2], nearest
        return None

    def check(self, lat: float, lon: float, plate_text: str, log_text: str = "") -> PlaceCheck | None:
        """Cached: a regroup checks every coordinate again, mostly with the same arguments
        (the review page regroups after each saved row)."""
        key = (lat, lon, plate_text, log_text)
        if key not in self._checked:
            self._checked[key] = self._check(lat, lon, plate_text, log_text)
        return self._checked[key]

    def _check(self, lat: float, lon: float, plate_text: str, log_text: str = "") -> PlaceCheck | None:
        plate_n, log_n = normalize(plate_text), normalize(log_text)
        if hit := self._named_place(lat, lon, plate_n, typos=True):
            return PlaceCheck("consistent", f"plate names {hit[0]} ({hit[1] / 1000:.0f} km)")
        named = {s for s, rx in _STATE_RES.items() if rx.search(plate_n)}
        if named and self.states:
            near = self.states_near(lat, lon)
            if near & named:                    # only the state(s) it lies in: LVermGeo names three
                return PlaceCheck("consistent", f"plate names {', '.join(sorted(near & named))}")
            where = ", ".join(sorted(near)) or "outside Germany"
            return PlaceCheck("contradicts", f"plate names {', '.join(sorted(named))}; reading in {where}")
        if not named and (far := self._far_place(lat, lon, plate_n)):
            return PlaceCheck("contradicts", f"plate names {far[0]}, reading {far[1] / 1000:.0f} km away")
        if hit := self._named_place(lat, lon, log_n):
            return PlaceCheck("consistent", f"log names {hit[0]} ({hit[1] / 1000:.0f} km)", False)
        log_named = {s for s, rx in _STATE_RES.items() if rx.search(log_n)}
        if log_named and self.states and self.states_near(lat, lon) & log_named:
            return PlaceCheck("consistent", f"log names {', '.join(sorted(log_named))}", False)
        return None


def _one_letter_off(name: str, words: list[str]) -> bool:
    """Some sequence of words in the text equals `name` except for one letter."""
    size = name.count(" ") + 1
    for k in range(len(words) - size + 1):
        cand = " ".join(words[k:k + size])
        if len(cand) == len(name) and sum(a != b for a, b in zip(cand, name)) == 1:
            return True
    return False


# ---------------------------------------------------------------------------
# fetch-geodata
# ---------------------------------------------------------------------------

def _get(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "gps-plate-reader"})
    with urllib.request.urlopen(req, timeout=300) as resp:
        return resp.read()


def _place_names(row: list[str]) -> list[str]:
    """Name, ASCII name and the alternate names written in Latin letters, without duplicates."""
    names = [row[1], row[2]] + row[3].split(",")
    seen, out = set(), []
    for n in names:
        n = n.strip()
        key = normalize(n)
        if len(key) >= MIN_NAME_CHARS and key not in seen and re.fullmatch(r"[\w\s.'’()-]+", n) \
                and all(c.isascii() or unicodedata.name(c, "").startswith("LATIN") for c in n if c.isalpha()):
            seen.add(key)
            out.append(n)
    return out


def fetch(geo_dir: Path = GEO_DIR) -> None:
    geo_dir.mkdir(parents=True, exist_ok=True)
    print(f"states: {STATES_URL}")
    (geo_dir / "states.geojson").write_bytes(_get(STATES_URL))
    print(f"places: {PLACES_URL}")
    with zipfile.ZipFile(io.BytesIO(_get(PLACES_URL))) as z:
        raw = z.read("cities1000.txt").decode("utf-8")
    n = 0
    with (geo_dir / "places.tsv").open("w", encoding="utf-8", newline="\n") as out:
        for line in raw.splitlines():
            row = line.split("\t")
            if names := _place_names(row):
                out.write(f"{'|'.join(names)}\t{row[4]}\t{row[5]}\t{row[14] or 0}\n")
                n += 1
    print(f"{n} places written to {geo_dir / 'places.tsv'}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Download state outlines and place names for the "
                                             "place consistency check (data/geo/).")
    ap.add_argument("--dir", type=Path, default=GEO_DIR)
    fetch(ap.parse_args(argv).dir)
    return 0


if __name__ == "__main__":
    sys.exit(main())
