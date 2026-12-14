"""Deterministic parsing of transcribed coordinate text (no model involved).

Input is what the VLM transcribed verbatim from a plate:

    {"system": "ETRS89 / WGS84",
     "fields": [{"label": "Breite", "value": "54°05'18,01434\\""}, ...]}

or free text (log entries): {"text": "Weida N 50° 46.388' E 012° 03.449'"}.

Supported formats: DD, DMM (degrees + decimal minutes, e.g. "N48 20.465 E011 14.176"),
DMS and UTM. German number formats and labels are handled; heights are ignored.

CLI:  uv run parse-coords plate.json      (or JSON on stdin)
"""

from __future__ import annotations

import json
import re
import sys
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from functools import lru_cache

from pyproj import CRS, Geod, Transformer

# ---------------------------------------------------------------------------
# Result types
# ---------------------------------------------------------------------------

CROSS_CHECK_OK_M = 1.0       # minimum tolerance geographic vs UTM on the same plate
CROSS_CHECK_WARN_FACTOR = 3  # up to 3x the tolerance: warn; beyond: likely a misread digit
COARSEST_PLATE_M = 100      # survey plates print metre precision or finer; coarser = cut off


@dataclass
class ParsedCoordinate:
    source_text: str
    format: str                    # DD | DMM | DMS | UTM
    coord_system: str | None       # as printed
    epsg: int | None               # CRS of the printed values
    parsed: dict                   # exact components (decimal values as strings)
    lat: float | None = None       # decimal degrees in the datum of `epsg`
    lon: float | None = None       # (ETRS89 ~ WGS84 for practical purposes)
    valid: bool = False
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    # a misread value explained by a unique one-digit repair (cross_check 'repaired'):
    repair: str | None = None              # 'longitude.min 03.055 → 08.055 (3→8)'
    repaired_lat: float | None = None      # the position with that digit changed
    repaired_lon: float | None = None


@dataclass
class PlateResult:
    coordinates: list[ParsedCoordinate] = field(default_factory=list)
    cross_check_m: float | None = None
    cross_check: str | None = None          # ok | warn | mismatch | repaired | None
    ignored: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    repair: tuple | None = None             # (format, repair.Repair) explaining a mismatch

    @property
    def best(self) -> ParsedCoordinate | None:
        """First valid coordinate (geographic preferred, as printed)."""
        return next((c for c in self.coordinates if c.valid), None)

    def to_dict(self) -> dict:
        return asdict(self)


# ---------------------------------------------------------------------------
# Numbers
# ---------------------------------------------------------------------------

_NUM_CHARS_RE = re.compile(r"\d[\d.,]*")


def parse_number(text: str, *, min_value: Decimal | int | None = None) -> str:
    """Normalize a printed number to a canonical decimal string ('705061.388').

    The separator convention is decided per number:
    - both '.' and ',': the last one is the decimal separator, the other groups thousands
    - only ',': decimal comma (unless several 3-digit groups: '1,234,567')
    - only '.': decimal point, unless several dots ('5.997.896') or the value would be
      below `min_value` while exactly 3 digits follow the dot ('705.061' as easting).
    Trailing unit 'm' and spaces are dropped. Digits are kept exactly (no rounding).
    """
    t = re.sub(r"\s*m\.?\s*$", "", text.strip())
    t = t.replace("\u202f", "").replace("\u00a0", "").replace(" ", "")
    if not re.fullmatch(r"\d[\d.,]*\d|\d", t):
        raise ValueError(f"not a number: {text!r}")

    def thousands(s: str, sep: str) -> str:
        if not re.fullmatch(rf"\d{{1,3}}(?:{re.escape(sep)}\d{{3}})+", s):
            raise ValueError(f"bad digit grouping: {text!r}")
        return s.replace(sep, "")

    dots, commas = t.count("."), t.count(",")
    if dots and commas:
        dec = "." if t.rfind(".") > t.rfind(",") else ","
        sep = "," if dec == "." else "."
        int_part, frac = t.rsplit(dec, 1)
        return f"{thousands(int_part, sep) if sep in int_part else int_part}.{frac}"
    if commas:
        if commas > 1:
            return thousands(t, ",")
        return t.replace(",", ".")
    if dots > 1:
        return thousands(t, ".")
    if dots == 1:
        int_part, frac = t.split(".")
        if min_value is not None and len(frac) == 3 and Decimal(t) < Decimal(min_value):
            return int_part + frac
    return t


# ---------------------------------------------------------------------------
# Angles (DD / DMM / DMS)
# ---------------------------------------------------------------------------

_CHAR_MAP = str.maketrans({
    "′": "'", "’": "'", "‘": "'", "´": "'", "`": "'",
    "″": '"', "”": '"', "“": '"', "„": '"',
    "º": "°", "˚": "°",
})

# German hemisphere abbreviations -> letters (nördl. Br., n. B., ö. L., östl. L., ...)
_HEMI_WORDS = [
    (re.compile(r"\bn(?:ördl|oerdl)?\.\s*Br?\.?", re.I), "N"),
    (re.compile(r"\bs(?:üdl|uedl)?\.\s*Br?\.?", re.I), "S"),
    (re.compile(r"(?<![A-Za-z])(?:ö|oe)(?:stl)?\.\s*L\.?", re.I), "E"),
    (re.compile(r"\bw(?:estl)?\.\s*L\.?", re.I), "W"),
]

_TOKEN_RE = re.compile(
    r"(?P<hemi>(?<![A-Za-zÄÖÜäöüß])[NSEOW](?![A-Za-zÄÖÜäöüß]))"
    r"|(?<![A-DF-MPQRT-VX-Za-z\d.,])(?P<num>\d+(?:[.,]\d+)?)\s*(?P<sym>[°'\"])?"
)
_SYMBOLS = ("°", "'", '"')
_FORMATS = {1: "DD", 2: "DMM", 3: "DMS"}


@dataclass
class Angle:
    hemi: str | None = None                                      # N S E W
    parts: list[tuple[str, str | None]] = field(default_factory=list)  # (number, symbol)
    errors: list[str] = field(default_factory=list)

    @property
    def format(self) -> str | None:
        return _FORMATS.get(len(self.parts))

    def components(self) -> list[str]:
        return [p.replace(",", ".") for p, _ in self.parts]

    def validate(self, max_deg: int = 180) -> list[str]:
        errs = list(self.errors)
        if not 1 <= len(self.parts) <= 3:
            errs.append(f"{len(self.parts)} numeric components")
            return errs
        comps = self.components()
        for i, (_, sym) in enumerate(self.parts):
            if sym is not None and sym != _SYMBOLS[i]:
                errs.append(f"symbol {sym!r} at position {i + 1}")
        if any("." in c for c in comps[:-1]):
            errs.append("decimal part before the last component")
        vals = [Decimal(c) for c in comps]
        if vals[0] > max_deg:
            errs.append(f"degrees {comps[0]} > {max_deg}")
        if any(v >= 60 for v in vals[1:]):
            errs.append("minutes/seconds >= 60")
        return errs

    def unsigned(self) -> Decimal:
        vals = [Decimal(c) for c in self.components()]
        return sum(v / Decimal(60) ** i for i, v in enumerate(vals))

    def signed(self) -> Decimal:
        return -self.unsigned() if self.hemi in ("S", "W") else self.unsigned()

    def as_dict(self) -> dict:
        d: dict = {"hemi": self.hemi}
        for key, comp in zip(("deg", "min", "sec"), self.components()):
            d[key] = comp
        return d


_DATUM_NAMES_RE = re.compile(r"ETRS\s*89|WGS\s*84|GRS\s*80|DHHN\s*\d+|EPSG:?\s*\d+", re.I)


def _prepare(text: str) -> str:
    t = _DATUM_NAMES_RE.sub(" ", text.translate(_CHAR_MAP).replace("''", '"'))
    for rx, letter in _HEMI_WORDS:
        t = rx.sub(f" {letter} ", t)
    return t


def parse_angles(text: str) -> list[Angle]:
    """Split text into angles. Hemisphere letters may be prefixes ('N48 20.465 E011 14.176')
    or suffixes ('51.163280° N'); symbols ° ' " are optional separators."""
    tokens = list(_TOKEN_RE.finditer(_prepare(text)))
    if not tokens:
        return []
    prefix_style = tokens[0].group("hemi") is not None
    angles: list[Angle] = []
    cur: Angle | None = None
    for tok in tokens:
        if hemi := tok.group("hemi"):
            hemi = "E" if hemi == "O" else hemi
            if prefix_style:
                cur = Angle(hemi=hemi)
                angles.append(cur)
            elif cur is not None and cur.hemi is None:
                cur.hemi = hemi
                cur = None                 # suffix closes the angle
            continue
        num, sym = tok.group("num"), tok.group("sym")
        starts_new = (
            cur is None
            or len(cur.parts) == 3
            # a decimal ends an angle - unless the next number is explicitly marked as
            # minutes/seconds ("48.5° 20'"), then it stays and validation rejects it
            or (cur.parts and re.search(r"[.,]", cur.parts[-1][0]) and sym not in ("'", '"'))
            or (cur.parts and sym == "°")
        )
        if starts_new:
            cur = Angle()
            angles.append(cur)
        cur.parts.append((num, sym))
    return [a for a in angles if a.parts]


# ---------------------------------------------------------------------------
# UTM
# ---------------------------------------------------------------------------

_ZONE_RE = re.compile(
    r"(?:(?i:\bUTM\b)\s*(?:(?i:Zone)\s*[:=]?\s*)?|(?i:\bZone\b)\s*[:=]?\s*|^\s*)"
    r"(?P<zone>\d{1,2})\s*(?P<letter>[C-HJ-NP-X])?(?![A-Za-z\d.,])"
)
_EN_RE = re.compile(
    r"(?P<lab>(?i:Ostwert|Rechtswert|Easting|East|Nordwert|Hochwert|Northing|North)"
    r"|(?<![A-Za-z\d])[ENO](?![A-Za-z]))\s*[:=]?\s*(?P<num>\d[\d.,]*\d)\s*m?\b"
)
_BANDS = "CDEFGHJKLMNPQRSTUVWX"


def latitude_band(lat: float) -> str | None:
    if not -80 <= lat <= 84:
        return None
    return _BANDS[min(int((lat + 80) // 8), len(_BANDS) - 1)]


@lru_cache(maxsize=None)
def _to_geographic(epsg: int) -> tuple[Transformer, int]:
    geo = CRS.from_epsg(epsg).geodetic_crs
    return Transformer.from_crs(CRS.from_epsg(epsg), geo, always_xy=True), geo.to_epsg()


def _datum(system: str | None, default: str) -> str:
    s = (system or "").upper()
    if "ETRS" in s:
        return "ETRS89"
    if "WGS" in s:
        return "WGS84"
    return default


def _utm_epsg(zone: int, south: bool, datum: str, warnings: list[str]) -> int:
    if datum == "ETRS89" and not south and 28 <= zone <= 38:
        return 25800 + zone
    if datum == "ETRS89":
        warnings.append(f"no ETRS89 UTM CRS for zone {zone}, using WGS84")
    return (32700 if south else 32600) + zone


def make_utm(zone_text: str, letter: str | None, easting: str, northing: str,
             system: str | None, source_text: str, default_datum: str = "ETRS89") -> ParsedCoordinate:
    """Build a UTM coordinate. The printed zone is always used (extended zones exist)."""
    pc = ParsedCoordinate(source_text=source_text, format="UTM", coord_system=system,
                          epsg=None, parsed={})
    zone = int(zone_text)
    try:
        e = parse_number(easting, min_value=1000)
        n = parse_number(northing, min_value=1000)
    except ValueError as exc:
        pc.errors.append(str(exc))
        return pc

    # The letter after the zone is either a latitude band (32U) or a hemisphere (33N).
    # 'N' means northern hemisphere in both readings. Bands C-M are southern; 'S' is
    # ambiguous (band S = 32-40°N vs. southern hemisphere) -> treated as band, flagged.
    band = letter if letter and letter != "N" else None
    south = bool(letter and letter in _BANDS[:10])          # C..M
    if letter == "S":
        pc.warnings.append("letter 'S' after zone is ambiguous (band S or southern hemisphere); "
                           "assumed band S (northern hemisphere)")
    if letter == "N" and Decimal(n) < 1_000_000:
        band = "N"                                           # really near the equator
    pc.parsed = {"zone": zone, "letter": letter, "band": band,
                 "hemisphere": "S" if south else "N", "easting": e, "northing": n}

    if not 1 <= zone <= 60:
        pc.errors.append(f"zone {zone} out of range")
    if not 100_000 <= Decimal(e) <= 900_000:
        pc.errors.append(f"easting {e} out of range")
    if not 0 <= Decimal(n) <= 10_000_000:
        pc.errors.append(f"northing {n} out of range")
    if pc.errors:
        return pc

    pc.epsg = _utm_epsg(zone, south, _datum(system, default_datum), pc.warnings)
    transformer, _ = _to_geographic(pc.epsg)
    lon, lat = transformer.transform(float(e), float(n))
    pc.lat, pc.lon = lat, lon
    if band and latitude_band(lat) != band:
        pc.warnings.append(f"band {band} does not match latitude {lat:.4f} "
                           f"(band {latitude_band(lat)})")
    pc.valid = True
    return pc


def make_geographic(lat: Angle, lon: Angle, system: str | None, source_text: str,
                    default_datum: str = "ETRS89") -> ParsedCoordinate:
    fmt = lat.format or lon.format or "DD"
    pc = ParsedCoordinate(source_text=source_text, format=fmt, coord_system=system,
                          epsg=None, parsed={"lat": lat.as_dict(), "lon": lon.as_dict()})
    if lat.format != lon.format:
        pc.warnings.append(f"latitude is {lat.format}, longitude is {lon.format}")
    pc.errors += [f"latitude: {e}" for e in lat.validate(90)]
    pc.errors += [f"longitude: {e}" for e in lon.validate(180)]
    if pc.errors:
        return pc
    pc.epsg = 4258 if _datum(system, default_datum) == "ETRS89" else 4326
    pc.lat, pc.lon = float(lat.signed()), float(lon.signed())
    pc.valid = True
    return pc


# ---------------------------------------------------------------------------
# Plate fields
# ---------------------------------------------------------------------------

_IGNORE_RE = re.compile(r"höhe|hoehe|ellips|\bNHN\b|DHHN|height|altitud|m\s*ü\.", re.I)
_SYSTEM_RE = re.compile(r"system|bezug|\bcrs\b|epsg", re.I)
_LAT_RE = re.compile(r"breite?|\blat|\bn\.\s*b\.|\bs\.\s*b\.", re.I)
_LON_RE = re.compile(r"l(?:ä|ae)nge?|\blon|\blng|ö\.\s*l\.|\bw\.\s*l\.", re.I)
_EAST_RE = re.compile(r"ostwert|rechtswert|easting|\beast\b|\bost\b", re.I)
_NORTH_RE = re.compile(r"nordwert|hochwert|northing|\bnorth\b|\bnord\b", re.I)
# zone in front of a labelled value: 'Ost: (32U) 550 251,23 m'
_VALUE_ZONE_RE = re.compile(r"\s*\(?(?P<zone>\d{1,2})\s?(?P<letter>[C-HJ-NP-X])\)?\s+(?=\d)")
_ZONE_LABEL_RE = re.compile(r"zone|\butm\b", re.I)
_ZONE_WORD_RE = re.compile(r"\b(?:utm|zone)\b", re.I)
_LEADING_LABEL_RE = re.compile(r"^\s*([A-Za-zÄÖÜäöüß][A-Za-zÄÖÜäöüß. ]*?)\s*[:=]?\s+(?=\d)")
_LAT_HEMIS, _LON_HEMIS = {"N", "S"}, {"E", "W"}


@dataclass
class _Collected:
    system: str | None = None
    lats: list[tuple[Angle, str]] = field(default_factory=list)
    lons: list[tuple[Angle, str]] = field(default_factory=list)
    zones: list[tuple[str, str | None, str]] = field(default_factory=list)
    eastings: list[tuple[str, str]] = field(default_factory=list)
    northings: list[tuple[str, str]] = field(default_factory=list)
    ignored: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _looks_angular(value: str) -> bool:
    """Degree symbol or hemisphere word: an angle, not a height."""
    return "°" in value or any(rx.search(value) for rx, _ in _HEMI_WORDS)


# '5 777 845,9 m', also with the millions not split off: '6020 051,28' (a northing)
_GROUPS = r"(?:\d{4}\s\d{3}|\d{1,3}(?:\s\d{3})+)"
_GROUPED_RE = re.compile(rf"\s*{_GROUPS}(?:[.,]\d+)?(?:\s*m)?\s*$")
# a grouped UTM value with its axis letter after it: '5 671 389,41 m N (North)', the label
# 'North' split off. Without this the groups would become an angle 5° 671' 389,41" N.
_GROUPED_AXIS_RE = re.compile(
    rf"\s*(?P<num>{_GROUPS}(?:[.,]\d+)?)\s*m?\s*(?P<axis>[NEO])(?![A-Za-z])[\s()]*$")


def _is_utm_number(value: str) -> bool:
    if "°" in value or "'" in value:
        return False
    if re.match(r"\s*\d{1,3}\s+\d", value) and not _GROUPED_RE.match(value):   # 'E011 14.176'
        return False
    try:
        return Decimal(parse_number(value, min_value=1000)) >= 1000
    except ValueError:
        return False


def _add_angles(c: _Collected, angles: list[Angle], role: str | None, text: str) -> bool:
    added = False
    for a in angles:
        if Decimal(a.components()[0]) > 180:       # '5991852,14 N (North)': a UTM value
            continue
        if len(a.parts) == 1 and not re.search(r"[.,]", a.parts[0][0]):
            continue                               # bare integer ('32E54800'): no real DD
        r = role
        if a.hemi in _LAT_HEMIS:
            if role == "lon":
                c.warnings.append(f"{text!r}: labelled longitude but hemisphere {a.hemi}")
            r = "lat"
        elif a.hemi in _LON_HEMIS:
            if role == "lat":
                c.warnings.append(f"{text!r}: labelled latitude but hemisphere {a.hemi}")
            r = "lon"
        if r == "lat":
            c.lats.append((a, text))
            added = True
        elif r == "lon":
            c.lons.append((a, text))
            added = True
    return added


def _add_inline_utm(c: _Collected, value: str, text: str, zone_labelled: bool) -> bool:
    """'UTM Zone 33N E 394243.0 m N 5669070.0 m', 'Zone 32U', '32U' (with zone label)."""
    m = _ZONE_RE.search(value)
    if not m or not (zone_labelled or _ZONE_WORD_RE.search(value)):
        return False
    c.zones.append((m.group("zone"), m.group("letter"), text))
    for en in _EN_RE.finditer(value, m.end()):
        lab = en.group("lab").lower()
        target = c.northings if lab.startswith(("n", "h")) else c.eastings
        target.append((en.group("num"), text))
    return True


def _classify(c: _Collected, label: str | None, value: str) -> None:
    label = (label or "").strip().rstrip(":").strip()
    text = f"{label}: {value}" if label else value
    if not value.strip():
        return
    if not label and (m := _LEADING_LABEL_RE.match(value)):    # 'Ostwert 705.061,388 m'
        label, value = m.group(1).strip(), value[m.end():]
    # Heights are noise - but 'ellipsoidisch: 51.163280° n. B. ...' is a geographic coordinate
    if (_IGNORE_RE.search(label) or _IGNORE_RE.search(value)) and not _looks_angular(value):
        c.ignored.append(text)
        return
    if label and _SYSTEM_RE.search(label):
        c.system = c.system or value.strip()
        return
    zone_labelled = bool(_ZONE_LABEL_RE.search(label))
    if (zone_labelled or _ZONE_WORD_RE.search(value)) and _add_inline_utm(c, value, text, zone_labelled):
        return
    if _EAST_RE.search(label) or _NORTH_RE.search(label):
        if m := _VALUE_ZONE_RE.match(value):
            c.zones.append((m.group("zone"), m.group("letter"), text))
            value = value[m.end():]
        (c.eastings if _EAST_RE.search(label) else c.northings).append((value, text))
        return
    if not label and (m := _GROUPED_AXIS_RE.match(value)) and _is_utm_number(m["num"]):
        (c.northings if m["axis"] == "N" else c.eastings).append((m["num"], text))
        return
    if label.upper() in {"N", "E", "O", "S", "W"} and _is_utm_number(value):
        (c.northings if label.upper() == "N" else c.eastings).append((value, text))
        return
    if label.upper() in {"N", "E", "O", "S", "W"}:
        value = f"{label.upper()} {value}"          # 'N' label = hemisphere prefix
        role = None
    elif _LAT_RE.search(label):
        role = "lat"
    elif _LON_RE.search(label):
        role = "lon"
    else:
        role = None
    if not _add_angles(c, parse_angles(value), role, text):
        c.ignored.append(text)


def _cross_check(result: PlateResult) -> None:
    """Compare the closest geographic/UTM pair; that pair moves to the front (-> `best`)."""
    geod = Geod(ellps="GRS80")
    pairs = [(geod.inv(g.lon, g.lat, u.lon, u.lat)[2], g, u)
             for g in result.coordinates if g.valid and g.format != "UTM"
             for u in result.coordinates if u.valid and u.format == "UTM"]
    if not pairs:
        return
    dist, geo, utm = min(pairs, key=lambda p: p[0])
    result.coordinates = [geo, utm] + [c for c in result.coordinates if c is not geo and c is not utm]
    result.cross_check_m = dist
    # Tolerance follows the printed precision: mm-precise plates must agree within ~1 m,
    # a plate printing DMM with 3 decimals (~1.9 m) gets correspondingly more slack.
    allowed = max(CROSS_CHECK_OK_M, resolution_m(geo) + resolution_m(utm))
    if dist <= allowed:
        result.cross_check = "ok"
    elif dist <= CROSS_CHECK_WARN_FACTOR * allowed:
        result.cross_check = "warn"
        result.warnings.append(f"geographic and UTM differ by {dist:.1f} m (allowed {allowed:.1f} m)")
    else:
        result.cross_check = "mismatch"
        result.warnings.append(f"geographic and UTM differ by {dist:.0f} m "
                               f"(allowed {allowed:.1f} m) - likely a misread digit")
        from .repair import cross_check_repair      # repair builds on this module
        if found := cross_check_repair(geo, utm):
            result.repair = found
            fmt, r = found
            result.warnings.append(f"repair: {r.describe(fmt)} would pass the cross-check "
                                   f"({r.distance_m:.2f} m)")
            if len(r.changes) == 1:
                # one misread digit explains it, and nothing else does: the other value is
                # the plate's value (digit repair stage 2, docs/parsing.md). Two changes stay
                # a hint: image 432 had both values wrong.
                misread, right = (geo, utm) if fmt == geo.format else (utm, geo)
                misread.repair = r.describe(fmt).split(" ", 1)[1]
                misread.repaired_lat, misread.repaired_lon = r.lat, r.lon
                result.cross_check = "repaired"
                result.coordinates = [right, misread] + result.coordinates[2:]


_M_PER_DEG = 111_320.0


def _decimals(s: str) -> int:
    return len(s.split(".")[1]) if "." in s else 0


def resolution_m(pc: ParsedCoordinate) -> float:
    """Size of one unit in the last printed digit, in metres (worst axis)."""
    if pc.format == "UTM":
        return max(10.0 ** -_decimals(pc.parsed[k]) for k in ("easting", "northing"))
    res = 0.0
    for axis in ("lat", "lon"):
        comps = [pc.parsed[axis][k] for k in ("deg", "min", "sec") if k in pc.parsed[axis]]
        unit_deg = 10.0 ** -_decimals(comps[-1]) / 60 ** (len(comps) - 1)
        res = max(res, unit_deg * _M_PER_DEG)
    return res


def _zone_prefix(easting: str) -> tuple[str, str] | None:
    """'32515730,2' / '32 674 775,3' (zone written in front of the easting) -> ('32', '515730.2')."""
    try:
        e = parse_number(easting, min_value=1000)
    except ValueError:
        return None
    int_part, _, frac = e.partition(".")
    if len(int_part) == 8 and 1 <= int(int_part[:2]) <= 60 and int_part[2] in "1234567":
        return str(int(int_part[:2])), int_part[2:] + (f".{frac}" if frac else "")
    return None


def parse_plate(fields: list[dict], system: str | None = None,
                default_datum: str = "ETRS89") -> PlateResult:
    """Parse the label/value fields transcribed from one plate."""
    c = _Collected(system=system)
    for f in fields:
        _classify(c, f.get("label"), str(f.get("value") or ""))

    result = PlateResult(ignored=c.ignored, warnings=c.warnings)
    # Every coordinate on the plate is kept: latitudes and longitudes pair up in order.
    for (lat, lt), (lon, ln) in zip(c.lats, c.lons):
        src = lt if lt == ln else f"{lt}; {ln}"
        _add_unique(result, make_geographic(lat, lon, c.system, src, default_datum))
    if bool(c.lats) != bool(c.lons):
        result.warnings.append("latitude or longitude missing")
    elif len(c.lats) != len(c.lons):
        result.warnings.append(f"{len(c.lats)} latitude(s) but {len(c.lons)} longitude(s); paired in order")

    utm_built = False
    for i, ((e, et), (n, nt)) in enumerate(zip(c.eastings, c.northings)):
        prefixed = _zone_prefix(e)
        if c.zones:
            zone, letter, zt = c.zones[min(i, len(c.zones) - 1)]
        elif prefixed:
            zone, letter, zt = prefixed[0], None, et
        else:
            continue
        if prefixed:
            if prefixed[0] != str(int(zone)):
                result.warnings.append(f"zone {zone} printed, easting starts with zone {prefixed[0]}")
            e = prefixed[1]
        src = "; ".join(dict.fromkeys([zt, et, nt]))
        _add_unique(result, make_utm(zone, letter, e, n, c.system, src, default_datum))
        utm_built = True
    if not utm_built and (c.eastings or c.northings):
        missing = [k for k, v in (("zone", c.zones), ("easting", c.eastings),
                                  ("northing", c.northings)) if not v]
        result.warnings.append(f"UTM incomplete: {', '.join(missing) or 'zone'} missing")
    for pc in result.coordinates:
        # '51°0' (value cut off at the crop edge) would pass as exactly 51°00'
        if pc.valid and pc.format != "UTM" and (res := resolution_m(pc)) > COARSEST_PLATE_M:
            pc.valid = False
            pc.errors.append(f"printed precision {res:.0f} m too coarse for a survey plate (cut off?)")
    _cross_check(result)
    return result


def _add_unique(result: PlateResult, pc: ParsedCoordinate) -> None:
    """The same value printed (or transcribed) twice counts once."""
    if not any(o.format == pc.format and o.parsed == pc.parsed for o in result.coordinates):
        result.coordinates.append(pc)


# ---------------------------------------------------------------------------
# Plate text in any layout (scan mode)
# ---------------------------------------------------------------------------

_UNCERTAIN_RE = re.compile(r"\[([^\[\]?]{1,4})\?\]")      # '5.997.8[9?]6,517'
_SCAN_ZONE_RE = re.compile(
    r"(?:(?i:\bUTM\b)\s*(?:(?i:Zone)\s*)?|(?i:\bZone\b)\s*)[:=]?\s*"
    r"(?P<zone>\d{1,2})\s*(?P<letter>[C-HJ-NP-X])?(?![A-Za-z\d.,])"
)
_L = r"(?<![A-Za-zÄÖÜäöüß])"
# the marks after an angle, typographic ones too (normalised by _CHAR_MAP only later):
# '48° 46,6352′ nördl. Breite' (Bavarian plates print the prime)
_ANGLE_MARKS = "°'\"′″’”´`º˚"
_SCAN_LABEL_RE = re.compile(
    rf"(?P<lab>{_L}(?i:normal\s*h(?:ö|oe)he|ellips\w*\.?(?:\s*h(?:ö|oe)he)?|h(?:ö|oe)he|height"
    r"|breite?|l(?:ä|ae)nge?|latitude|lat|longitude|lon|lng"
    r"|ostwert|rechtswert|easting|nordwert|hochwert|northing|ost|nord|east|north"
    r"|bezugssystem|koordinatensystem|lagesystem)(?![A-Za-zÄÖÜäöüß]))"
    # a letter right after an angle is its hemisphere ('10" N 32 513 582,51'), not a label
    rf"|(?P<letter>(?<![A-Za-zÄÖÜäöüß.,\d{_ANGLE_MARKS}])(?<![{_ANGLE_MARKS}]\s)[NEO](?=[^\S\n]*[:=]?\s*\d))"
)
# 'nördl. Breite' after a value is a hemisphere, not a label for what follows
_HEMI_AFTER_ANGLE_RE = re.compile(
    rf"(?<=[{_ANGLE_MARKS}])(?P<sp>[^\S\n]*)(?P<word>n(?:ö|oe)rdl|s(?:ü|ue)dl|(?:ö|oe)stl|westl)"
    r"(?:iche[rn]?)?\.?[^\S\n]*(?:breite|l(?:ä|ae)nge)\b", re.I)
_HEMI_LETTER = {"n": "N", "s": "S", "ö": "E", "o": "E", "w": "W"}
# "13°22,3013' L" / "52°31,3561' B": B(reite) / L(änge) after an angle. Taken as north / east:
# every plate of this project is in Germany.
_ROLE_AFTER_ANGLE_RE = re.compile(rf"(?<=[{_ANGLE_MARKS}])(?P<sp>[^\S\n]*)(?P<role>[BL])(?![A-Za-zÄÖÜäöüß.])")
_ROLE_HEMI = {"B": "N", "L": "E"}
# Japanese / Chinese: north latitude, south latitude, east longitude, west longitude
_CJK_HEMI = {"北緯": "N", "北纬": "N", "南緯": "S", "南纬": "S",
             "東経": "E", "东经": "E", "西経": "W", "西经": "W"}

# UTM by numbers alone (labels after the values, two-column layouts, zone mid-line)
_BIG_NUMBER_RE = re.compile(
    r"(?<![\d.,])(?:\d{4}[^\S\r\n]\d{3}|\d{1,3}(?:[ .  ]\d{3}){1,2}|\d{6,8})(?:,\d+|\.\d{1,3})?(?![\d])")
_BARE_ZONE_RE = re.compile(r"(?<![\w.,])(?P<zone>\d{1,2})(?P<letter>[C-HJ-NP-X])(?!\w)")
# zone without band letter, in brackets in front of the easting: '(32) 577 291 (Ost)'
_BRACKET_ZONE_RE = re.compile(r"\((?P<zone>\d{1,2})(?P<letter>[C-HJ-NP-X])?\)(?=[^\S\n]*\d)")
_UTM_HINT_RE = re.compile(r"utm|zone|ost|nord|east|north|rechts|hoch", re.I)
# a zone with band letter right before a number is a hint by itself ('32U 686487,0 E')
_ZONE_BEFORE_NUMBER_RE = re.compile(r"(?<![\w.,])\d{1,2}[C-HJ-NP-X][^\S\n]+\d")
# separator after a label; a comma may precede it ('Ostwert, Zone 33U: 468540,17 m', the
# zone is taken out first, leaving 'Ostwert, : 468540,17 m')
# after a label: an axis word in brackets ('Ostwert(E): Zone 32U 448080,38 m', Mainz), then , ; : =
_SCAN_SEP_RE = re.compile(r"[^\S\n]*(?:\((?i:E|N|O|East|North|Ost|Nord)\)[^\S\n]*)?(?:[,;][^\S\n]*)?[:=]?")


def _unlabelled(fields: list[dict], text: str) -> None:
    for line in text.splitlines():
        if line := " ".join(line.split()):
            fields.append({"label": None, "value": line})


def scan_fields(text: str) -> tuple[list[dict], list[str]]:
    """Split free plate text into label/value fields, independent of line breaks and grouping.

    The UTM zone is taken out first ('Ostwert: Zone 32U 705.061,388 m' -> zone 32U plus
    'Ostwert: 705.061,388 m'). Each label keyword starts a new field; text before the first
    label becomes a field without label. Hemisphere words after a value ('51.16° n. B.')
    stay in the value. Uncertainty marks '[9?]' are removed and reported."""
    warnings = []
    if marks := _UNCERTAIN_RE.findall(text):
        warnings.append(f"uncertain characters marked by the model: {', '.join(marks)}")
        text = _UNCERTAIN_RE.sub(r"\1", text)
    fields = []
    for m in _SCAN_ZONE_RE.finditer(text):
        fields.append({"label": "Zone", "value": m.group("zone") + (m.group("letter") or "")})
    text = _SCAN_ZONE_RE.sub(" ", text)

    marks = list(_SCAN_LABEL_RE.finditer(text))
    starts = [m.start() for m in marks] + [len(text)]
    _unlabelled(fields, text[: starts[0]])
    for m, end in zip(marks, starts[1:]):
        label = m.group("lab") or m.group("letter")
        rest = text[_SCAN_SEP_RE.match(text, m.end()).end(): end]
        # the value is the rest of the label's line, or the next line if the label stands alone
        # ('N (nördl. Breite)', 'E (East)'). A label after a value on its line
        # ('32 573 796,61 m E (East)') has no value of its own.
        if rest.split("\n")[0].strip(" \t)]:.,;"):
            first, _, more = rest.partition("\n")
        elif re.search(r"\d", text[text.rfind("\n", 0, m.start()) + 1: m.start()]):
            first, more = "", rest.partition("\n")[2]
        else:
            first, _, more = rest.lstrip(" \t)]:.,;").lstrip("\n").partition("\n")
        if value := " ".join(first.split()):
            fields.append({"label": label, "value": value})
        _unlabelled(fields, more)
    return fields, warnings


def parse_plate_text(text: str, system: str | None = None,
                     default_datum: str = "ETRS89") -> PlateResult:
    """Parse the transcribed text of one plate, whatever its layout or grouping."""
    if system is None and (names := _DATUM_NAMES_RE.findall(text)):
        names = [n for n in dict.fromkeys(names) if not n.upper().startswith("DHHN")]
        system = " / ".join(names) or None
    text = _HEMI_AFTER_ANGLE_RE.sub(
        lambda m: f"{m['sp'] or ' '}{_HEMI_LETTER[m['word'][0].lower()]}", text)
    text = _ROLE_AFTER_ANGLE_RE.sub(lambda m: f"{m['sp'] or ' '}{_ROLE_HEMI[m['role']]}", text)
    for word, hemi in _CJK_HEMI.items():               # 東経139°44'28.8869" -> E 139°44'...
        text = text.replace(word, f" {hemi} ")
    fields, warnings = scan_fields(text)
    result = parse_plate(fields, system, default_datum)
    result.warnings = warnings + result.warnings
    if not any(c.format == "UTM" for c in result.coordinates):
        if utm := scan_utm_numbers(_UNCERTAIN_RE.sub(r"\1", text), system, default_datum):
            result.coordinates.append(utm)
            result.warnings = [w for w in result.warnings if not w.startswith("UTM incomplete")]
            result.warnings.append("UTM found by its numbers (no usable labels)")
            _cross_check(result)
    return result


def scan_utm_numbers(text: str, system: str | None = None,
                     default_datum: str = "ETRS89") -> ParsedCoordinate | None:
    """UTM from the numbers alone: one easting-sized value (6 digits, or 8 with the zone in
    front), one northing-sized value (7 digits) and one zone. Anything ambiguous -> None."""
    if not (_UTM_HINT_RE.search(text) or _ZONE_BEFORE_NUMBER_RE.search(text)):
        return None
    eastings, northings = {}, {}
    for m in _BIG_NUMBER_RE.finditer(text):
        try:
            v = parse_number(m.group(0), min_value=1000)
        except ValueError:
            continue
        digits = len(v.partition(".")[0])
        if digits == 6 and 100_000 <= Decimal(v) <= 900_000:
            eastings.setdefault(v, (None, v, m.group(0)))
        elif digits == 8 and (pre := _zone_prefix(v)):
            eastings.setdefault(pre[1], (pre[0], pre[1], m.group(0)))
        elif digits == 7:
            northings.setdefault(v, m.group(0))
    zones = {(m["zone"].lstrip("0"), m["letter"]) for m in _SCAN_ZONE_RE.finditer(text)}
    zones |= {(m["zone"].lstrip("0"), m["letter"]) for m in _BARE_ZONE_RE.finditer(text)}
    zones |= {(m["zone"].lstrip("0"), m["letter"]) for m in _BRACKET_ZONE_RE.finditer(text)}
    if len(eastings) != 1 or len(northings) != 1:
        return None
    ((prefix_zone, e, e_text),) = eastings.values()
    ((n, n_text),) = northings.items()
    zone_numbers = {z for z, _ in zones}
    if len(zone_numbers) > 1 or (zone_numbers and prefix_zone and prefix_zone not in zone_numbers):
        return None
    if zones:
        zone, letter = max(zones, key=lambda z: z[1] is not None)
    elif prefix_zone:
        zone, letter = prefix_zone, None
    else:
        return None
    src = f"zone {zone}{letter or ''}; {e_text}; {n_text}"
    return make_utm(zone, letter, e, n, system, src, default_datum)


# ---------------------------------------------------------------------------
# Free text (log entries)
# ---------------------------------------------------------------------------

_WS = r"[^\S\r\n]"                                  # whitespace, but not across lines
_SEP = rf"(?:{_WS}*[°'\"′″’]{_WS}*|{_WS}*[.,]{_WS}*|{_WS}+)"  # each repetition needs a separator
_PAIR_RE = re.compile(
    rf"(?<![A-Za-z])[NS]{_WS}*\d{{1,2}}(?:{_SEP}\d+){{0,4}}{_WS}*[°'\"′″’]?"
    rf"{_WS}*[,;/]?{_WS}*"
    rf"(?<![A-Za-z])[EOW]{_WS}*\d{{1,3}}(?:{_SEP}\d+){{0,4}}[°'\"′″’]?"
)


def parse_text(text: str, default_datum: str = "WGS84") -> list[ParsedCoordinate]:
    """Find geocaching-style coordinate pairs ('N 49° 56.962' E 011° 35.973'') in text.
    Each pair is independent (no cross-check). Geocaching coordinates are WGS84."""
    found = []
    for m in _PAIR_RE.finditer(text):
        angles = parse_angles(m.group(0))
        lat = next((a for a in angles if a.hemi in _LAT_HEMIS), None)
        lon = next((a for a in angles if a.hemi in _LON_HEMIS), None)
        if lat and lon:
            found.append(make_geographic(lat, lon, None, m.group(0).strip(), default_datum))
    return found


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    raw = open(args[0], encoding="utf-8").read() if args else sys.stdin.read()
    data = json.loads(raw)
    if "fields" in data:
        out = parse_plate(data["fields"], data.get("system")).to_dict()
    else:
        out = [asdict(p) for p in parse_text(data.get("text", ""))]
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
