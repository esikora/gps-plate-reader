"""Digit repair hints: which misread digit explains a disagreement?

A plate whose geographic and UTM values disagree (own cross-check), or a reading that
differs from its physical plate's estimate, usually contains one misread digit: the model
confuses similar glyphs (6/8, 5/8, 5/9 ...). This module searches for the change that makes
the values agree: one digit per number (latitude, longitude, easting, northing, zone),
only from DIGIT_CONFUSIONS, as few changes as possible. A repair counts only if it is the
only one with that number of changes; then it is reported as a hint.

Nothing is corrected: the model's text and the parsed values stay as read, and a hint is
never support for a value (a reading "repaired" towards the estimate would otherwise
confirm the estimate with itself).
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from itertools import product

from .parse_coords import CROSS_CHECK_OK_M, ParsedCoordinate, _to_geographic, resolution_m
from .places import distance_m

# glyph pairs the model confuses (seen in the full run: 6/8, 5/8, 5/9, 8/9, 3/8)
_PAIRS = ("68", "56", "58", "38", "08", "59", "89", "17", "06")
DIGIT_CONFUSIONS: dict[str, str] = {}
for _a, _b in _PAIRS:
    DIGIT_CONFUSIONS[_a] = DIGIT_CONFUSIONS.get(_a, "") + _b
    DIGIT_CONFUSIONS[_b] = DIGIT_CONFUSIONS.get(_b, "") + _a
MAX_CHANGES = 2              # at most this many numbers changed, one digit each


@dataclass
class Repair:
    changes: list[tuple[str, str, str]]     # (field, as read, repaired), e.g. ('northing', '5845784.48', '5845764.48')
    lat: float
    lon: float
    distance_m: float                        # repaired value <-> the other value

    def describe(self, fmt: str) -> str:
        parts = []
        for name, old, new in self.changes:
            digits = next(f"{a}→{b}" for a, b in zip(old, new) if a != b)
            parts.append(f"{name} {old} → {new} ({digits})")
        return f"{fmt} {', '.join(parts)}"


def _variants(value: str) -> list[str]:
    """The value with one digit replaced by a confusable one."""
    out = []
    for i, ch in enumerate(value):
        for alt in DIGIT_CONFUSIONS.get(ch, ""):
            out.append(value[:i] + alt + value[i + 1:])
    return out


def _angle(parts: dict, max_deg: int) -> float | None:
    try:
        vals = [Decimal(parts[k]) for k in ("deg", "min", "sec") if k in parts]
    except (InvalidOperation, KeyError):
        return None
    if not vals or vals[0] > max_deg or any(v >= 60 for v in vals[1:]):
        return None
    v = sum(x / Decimal(60) ** i for i, x in enumerate(vals))
    return float(-v if parts.get("hemi") in ("S", "W") else v)


def _fields(pc: ParsedCoordinate) -> dict[str, str]:
    """The numbers of a coordinate as printed, by name ('latitude.min', 'easting', ...)."""
    p = pc.parsed
    if pc.format == "UTM":
        return {"zone": str(p["zone"]), "easting": p["easting"], "northing": p["northing"]}
    return {f"{name}.{k}": p[axis][k] for axis, name in (("lat", "latitude"), ("lon", "longitude"))
            for k in ("deg", "min", "sec") if k in p[axis]}


def _position(pc: ParsedCoordinate, values: dict[str, str]) -> tuple[float, float] | None:
    p = pc.parsed
    if pc.format == "UTM":
        try:
            zone, e, n = int(values["zone"]), float(values["easting"]), float(values["northing"])
        except ValueError:
            return None
        if not (1 <= zone <= 60 and 100_000 <= e <= 900_000 and 0 <= n <= 10_000_000) or pc.epsg is None:
            return None
        epsg = pc.epsg + zone - int(p["zone"])          # 258zz / 326zz / 327zz follow the zone
        try:
            transformer, _ = _to_geographic(epsg)
        except Exception:                               # no such CRS
            return None
        lon, lat = transformer.transform(e, n)
        return lat, lon
    lat_parts = {"hemi": p["lat"].get("hemi"), **{k.split(".")[1]: v for k, v in values.items() if k.startswith("latitude.")}}
    lon_parts = {"hemi": p["lon"].get("hemi"), **{k.split(".")[1]: v for k, v in values.items() if k.startswith("longitude.")}}
    lat, lon = _angle(lat_parts, 90), _angle(lon_parts, 180)
    return None if lat is None or lon is None else (lat, lon)


def _number(field: str) -> str:
    """Changes in 'latitude.min' and 'latitude.sec' are changes of one number."""
    return field.split(".")[0]


def repairs(pc: ParsedCoordinate, lat: float, lon: float, allowed_m: float) -> list[Repair]:
    """All repairs of `pc` with the fewest changes (1 or 2) that bring it within allowed_m
    of (lat, lon). Empty if none."""
    fields = _fields(pc)
    found: list[Repair] = []
    for k in range(1, MAX_CHANGES + 1):
        names = list(fields)
        for chosen in product(range(len(names)), repeat=k):
            if list(chosen) != sorted(set(chosen)):             # each combination once, ascending
                continue
            if len({_number(names[i]) for i in chosen}) < k:    # one digit per number
                continue
            for alts in product(*(_variants(fields[names[i]]) for i in chosen)):
                values = dict(fields) | {names[i]: a for i, a in zip(chosen, alts)}
                pos = _position(pc, values)
                if pos and (d := distance_m(pos[0], pos[1], lat, lon)) <= allowed_m:
                    found.append(Repair([(names[i], fields[names[i]], a) for i, a in zip(chosen, alts)],
                                        pos[0], pos[1], d))
        if found:
            return found
    return []


CLEAR_FACTOR = 5            # a repair this many times closer than the next one wins


def unique_repair(candidates: list[tuple[str, Repair]]) -> tuple[str, Repair] | None:
    """The repair among the candidates (role, repair) with the fewest changes, if it is the
    only one or clearly the closest (CLEAR_FACTOR): the tolerance can be metres while a
    centimetre-precise plate is matched within centimetres by the right digit."""
    if not candidates:
        return None
    fewest = min(len(r.changes) for _, r in candidates)
    best = sorted(((role, r) for role, r in candidates if len(r.changes) == fewest),
                  key=lambda c: c[1].distance_m)
    if len(best) == 1 or best[0][1].distance_m * CLEAR_FACTOR <= best[1][1].distance_m:
        return best[0]
    return None


def cross_check_repair(geo: ParsedCoordinate, utm: ParsedCoordinate) -> tuple[str, Repair] | None:
    """A unique repair of either value that makes the plate's own cross-check pass."""
    allowed = max(CROSS_CHECK_OK_M, resolution_m(geo) + resolution_m(utm))
    candidates = [(geo.format, r) for r in repairs(geo, utm.lat, utm.lon, allowed)]
    candidates += [(utm.format, r) for r in repairs(utm, geo.lat, geo.lon, allowed)]
    return unique_repair(candidates)
