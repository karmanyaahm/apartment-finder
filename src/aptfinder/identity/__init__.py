"""identity: dedupe rules that append to `links`. Never overrules a user link; appends only on change."""

from __future__ import annotations

import re
import sqlite3

from ..commute.geo import haversine_m
from ..store import COMMIT_EVERY, append_link
from ..store.keys import place_key, unit_key

# A listing with only coordinates joins the nearest address-keyed *building* within this distance:
# Craigslist complexes (Novo, Highland Gardens, ...) otherwise never meet their Apartments.com rows.
# Buildings only (a property name or 3+ listings): single-family houses sit closer than 80 m apart.
# Airbnb is excluded: it deliberately offsets map pins, so distance says nothing.
NEAR_M = 80.0
NO_NEAR_MERGE = {"airbnb"}

# address string -> Google's geocoded reading (identity/addresses.py); loaded by run()
_GEOCODES: dict = {}


def _address_place_key(address: str | None, city: str | None) -> str | None:
    """The building key for an address: Google's geocoded reading when it placed the address precisely, else the
    parser. Both use the same formula, so a clean address keeps its key either way."""
    parts = _GEOCODES.get(address) if address else None
    if parts and not parts.get("fallback"):
        from .addresses import place_key_from

        if (k := place_key_from(parts, city)):
            return k
    return place_key(address, city, None, None)


def stay_key(pk: str, row: sqlite3.Row | dict) -> str | None:
    """A furnished short stay rented by a third party (Blueground, an unnamed operator in its listing template,
    a Furnished Finder host) at a building's address is its own place, `<building>~<operator>`: a different
    landlord, closer to a hotel than to the building's leases. The building's own furnished option is not: it
    comes from the building (source `direct`) on long terms."""
    if row["term"] != "short" or row["source"] == "direct":
        return None
    who = re.sub(r"[^a-z0-9]+", "-", (row["operator"] or row["source"]).lower()).strip("-")
    return f"{pk}~{who}"


def _beds_price(row: sqlite3.Row | dict) -> str:
    beds = "" if row["beds"] is None else f"{row['beds']:g}b"
    price = "" if row["price"] is None else f"{row['price']:.0f}"
    return f"{beds}{price}"


def _unit(pk: str, row: sqlite3.Row | dict) -> str:
    """A listing that names its unit or floor plan joins that unit. In an apartment building (a named community,
    or kind apartment), one that names neither (a Craigslist ad giving only the building's address) is keyed by
    beds and price, so reposts of one ad merge but a studio and a 2-bed are not taken for one unit. A house or
    an unnamed place stays one unit, so two sources quoting it differently still conflict."""
    uk = unit_key(pk, row["address"], row["unit"], row["floor_plan"])
    get = (lambda k: row[k] if k in row.keys() else None) if hasattr(row, "keys") else row.get
    building = bool(get("property_name")) or get("kind") == "apartment"
    if uk == pk and building and (bp := _beds_price(row)):
        return f"{pk}/~{bp}"
    return uk


def decide(row: sqlite3.Row | dict) -> tuple[str, str, str, str] | None:
    """(rule, place_key, unit_key, reason) for one listing, or None when nothing identifies it."""
    pk = _address_place_key(row["address"], row["city"])
    if pk and (sk := stay_key(pk, row)):
        return ("addr_stay", sk, _unit(sk, row),
                f"third-party stay ({row['operator'] or row['source']}) at {row['address']!r}")
    if pk:
        return "addr_unit", pk, _unit(pk, row), f"address {row['address']!r}"
    if row["lat"] is not None and row["lon"] is not None:
        pk = place_key(None, None, row["lat"], row["lon"])
        bp = _beds_price(row)
        uk = f"{pk}/{bp}" if bp else pk
        return "geo_beds_price", pk, uk, f"no address; lat/lon {row['lat']:.4f},{row['lon']:.4f}"
    return None


def _near_address(decisions: dict, rows: list) -> None:
    """Re-point coordinate-only decisions at the nearest address place within NEAR_M (in place)."""
    pts: dict[str, list[tuple[float, float]]] = {}
    named: set[str] = set()
    for r in rows:
        d = decisions.get((r["source"], r["source_id"]))
        if d and d[0] == "addr_unit" and r["lat"] is not None:
            pts.setdefault(d[1], []).append((r["lat"], r["lon"]))
            if r["property_name"]:
                named.add(d[1])
    centroids = {pk: (sum(p[0] for p in v) / len(v), sum(p[1] for p in v) / len(v)) for pk, v in pts.items()
                 if pk in named or len(v) >= 3}
    cells: dict[tuple[int, int], list[str]] = {}
    for pk, (la, lo) in centroids.items():
        cells.setdefault((int(la * 500), int(lo * 500)), []).append(pk)  # ~200 m cells
    for r in rows:
        key = (r["source"], r["source_id"])
        d = decisions.get(key)
        if not d or d[0] != "geo_beds_price" or r["source"] in NO_NEAR_MERGE or r["term"] == "short":
            continue
        cx, cy = int(r["lat"] * 500), int(r["lon"] * 500)
        best, best_m = None, NEAR_M
        for i in (-1, 0, 1):
            for j in (-1, 0, 1):
                for pk in cells.get((cx + i, cy + j), []):
                    m = haversine_m((r["lat"], r["lon"]), centroids[pk])
                    if m <= best_m:
                        best, best_m = pk, m
        if best:
            suffix = d[2].split("/", 1)[1] if "/" in d[2] else ""
            decisions[key] = ("geo_near_address", best, f"{best}/{suffix}" if suffix else best,
                              f"no address; {best_m:.0f} m from address place")


def _decisions(conn: sqlite3.Connection) -> tuple[list, dict]:
    """(rows, rule decisions) over every listing: the address and coordinate rules, then coordinate-only listings
    re-pointed at a nearby building. Loads the geocode cache."""
    global _GEOCODES
    from .addresses import load_geocodes

    _GEOCODES = load_geocodes()
    rows = conn.execute(
        "SELECT source, source_id, address, unit, city, floor_plan, property_name, kind, lat, lon, beds, price, term, "
        "operator, url, json_extract(data, '$.extra.website') AS website, json_extract(data, '$.zip') AS zip "
        "FROM listings"
    ).fetchall()
    decisions = {(r["source"], r["source_id"]): decide(r) for r in rows}
    _near_address(decisions, rows)
    return rows, decisions


def range_report(conn: sqlite3.Connection) -> dict:
    """Dry run of the address-range merge (identity/ranges.py) on the current data: what it would merge, and the
    places inside a range that it leaves alone (near misses). Writes nothing."""
    from . import ranges

    rows, decisions = _decisions(conn)
    return ranges.candidates(conn, decisions, rows, _GEOCODES)


def run(conn: sqlite3.Connection) -> dict[str, int]:
    """Rebuild links; one process at a time (`store.exclusive`), so parallel intakes never append the same links."""
    from ..store import exclusive

    with exclusive(conn, "followup"):
        return _run(conn)


def _run(conn: sqlite3.Connection) -> dict[str, int]:
    from . import ranges, same_site

    rows, decisions = _decisions(conn)
    last_rule, prev_kept = {}, set()
    for r in conn.execute(
        "SELECT * FROM (SELECT l.*, ROW_NUMBER() OVER (PARTITION BY source, source_id ORDER BY id DESC)"
        " rn FROM links l WHERE author != 'user') WHERE rn = 1"):
        last_rule[(r["source"], r["source_id"])] = (r["place_key"], r["unit_key"])
        if r["author"] == same_site.AUTHOR:
            prev_kept.add(r["place_key"])
    counts = {"listings": len(rows), "linked": 0, "unchanged": 0, "unidentified": 0}
    # a building written as a house-number range absorbs the places inside it sharing its name or operator
    rm = ranges.candidates(conn, decisions, rows, _GEOCODES)["merges"]
    if rm:
        counts["range_merged_places"] = len(rm)
        counts["range_merged_listings"] = ranges.apply(decisions, rm)
    # obvious duplicate buildings (the same building-specific own website, under 100 m apart) join into one place
    cand = same_site.candidates(conn, decisions, rows, _GEOCODES)
    merged = same_site.merge_map(cand["pairs"], cand["n_listings"], prev_kept)
    if merged:
        counts["auto_merged_places"] = len(merged)
        counts["auto_merged_listings"] = same_site.apply(decisions, merged)
    for r in rows:
        d = decisions[(r["source"], r["source_id"])]
        if d is None:
            counts["unidentified"] += 1
            continue
        rule, pk, uk, reason = d
        if last_rule.get((r["source"], r["source_id"])) == (pk, uk):
            counts["unchanged"] += 1
            continue
        append_link(conn, rule, r["source"], r["source_id"], pk, uk, reason, commit=False)
        counts["linked"] += 1
        if counts["linked"] % COMMIT_EVERY == 0:  # decisions come from the one read above; write in short batches
            conn.commit()
    conn.commit()
    return counts
