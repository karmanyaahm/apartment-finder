"""Rule evaluators. Each returns (status, reason). Missing input never rejects: it returns needs_check."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from ..plans import baths_note

PASS, FAIL, CHECK = "pass", "fail", "needs_check"
# place-level outcomes only (filter.place_outcome), never a listing's status: no_listings, plans known but none of the
# fitting ones is an offer (no price, unavailable); incomplete, nothing usable known (no plan, beds or price)
NO_LISTINGS = "no_listings"
INCOMPLETE = "incomplete"
RANK = {PASS: 0, CHECK: 1, NO_LISTINGS: 2, FAIL: 3, INCOMPLETE: 4}

# A straight-line estimate decides a commute rule only when clearly on one side of the threshold.
EST_PASS_RATIO = 0.67
EST_FAIL_RATIO = 1.5
# A KNN range (min..max of up to 3 nearby places' Google times, filter.knn), padded by KNN_PAD_MIN on each side (the
# true time is often just outside it), passes when its padded max is within the limit and fails only when
# KNN_FAIL_MARGIN x its padded min is over it; anything between is needs_check (user, 2026-11-25: on a boundary take
# the version that keeps more places).
KNN_FAIL_MARGIN = 0.9
KNN_PAD_MIN = 0.5


@dataclass
class Ctx:
    """Everything a rule may need beyond the listing row itself."""
    trips: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)  # (point_id, mode) -> best
    nearest: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)  # (set, mode) -> best
    annotations: dict[str, dict[str, Any]] = field(default_factory=dict)  # attribute -> latest
    untrusted: set[str] = field(default_factory=set)  # fields of this listing's source with low accuracy
    commute_rules: list[dict[str, Any]] = field(default_factory=list)  # the goal's counted commute rules (net_commute)
    people: int | None = None  # the goal's `people` (sharing the rent): price_per_person = price_month / people


# ---------------------------------------------------------------- net commute: one term per commute rule of a goal
# (a roommate each). A term is the minutes that rule reads: commute_any, its fastest option with a time; near, the
# nearest point of the set by that mode. Unknown terms are never counted as 0.
AGGS = ["total", "mean", "median", "spread"]  # spread: standard deviation, low = everyone's commute is alike


def in_net(rule: dict[str, Any], must: bool) -> bool:
    """Whether a commute_any / near rule is a term of its goal's net commute: its `in_net` when set (the editor's
    'count in net commute' box), else a must-have counts and a nice-to-have does not."""
    return rule.get("in_net", must)


def commute_trips(rules: list[dict[str, Any]], trips: dict[tuple[str, str], dict[str, Any]],
                  nearest: dict[tuple[str, str], dict[str, Any]]) -> list[dict[str, Any]]:
    """The trip behind each commute rule's term, in rule order: {rule (its label), mode, point (the destination's
    point id, None when no trip), set (a near rule's point set), minutes (None: skipped, `why` says so), provider, est
    (an estimate: estimate or knn), min / max (a KNN range; `minutes` is its neighbours' median)}. The one place a term is chosen: commute_terms,
    the net_commute rule and the dashboard's trip list all read it."""
    out: list[dict[str, Any]] = []
    for r in rules:
        if r["type"] == "commute_any":
            ts = [(o["mode"], t) for o in r["options"]
                  if (t := trips.get((r["target"], o["mode"]))) and t.get("minutes") is not None]
            why = f"no time yet for {' or '.join(o['mode'] for o in r['options'])}"
            d: dict[str, Any] = {"point": r["target"]}
        elif r["type"] == "near":
            ts = [(r["mode"], t) for t in [nearest.get((r["set"], r["mode"]))] if t and t.get("minutes") is not None]
            why = f"no {r['mode']} time yet to any point of {r['set']}"
            d = {"set": r["set"], "point": None}
        else:
            continue
        mode, best = min(ts, key=lambda mt: mt[1]["minutes"]) if ts else (None, None)
        d.update(rule=_label(r), mode=mode or r.get("mode"), minutes=None, provider=None)
        if best:
            d.update(point=best.get("point_id") or d["point"],
                     minutes=best["minutes"], provider=best["provider"])
            if best["provider"] == "knn":
                d.update(min=best.get("min"), max=best.get("max"), n=len(best.get("neighbors") or []))
        else:
            d["why"] = why
        d["est"] = d["provider"] in ("estimate", "knn")
        out.append(d)
    return out


def commute_terms(rules: list[dict[str, Any]], trips: dict[tuple[str, str], dict[str, Any]],
                  nearest: dict[tuple[str, str], dict[str, Any]]) -> list[tuple[float | None, bool]]:
    """(minutes or None, is an estimate) per commute rule, in rule order (commute_trips)."""
    return [(d["minutes"], d["est"]) for d in commute_trips(rules, trips, nearest)]


def aggregate(values: list[float], agg: str) -> float | None:
    """total, mean, median or spread (population standard deviation) of known minutes; None when there are none."""
    if not values:
        return None
    if agg == "total":
        return float(sum(values))
    mean = sum(values) / len(values)
    if agg == "mean":
        return mean
    if agg == "median":
        v = sorted(values)
        n = len(v)
        return float(v[n // 2]) if n % 2 else (v[n // 2 - 1] + v[n // 2]) / 2
    if agg == "spread":
        return (sum((x - mean) ** 2 for x in values) / len(values)) ** 0.5
    raise ValueError(f"unknown aggregate {agg!r}")


def _label(rule: dict[str, Any]) -> str:
    t = rule["type"]
    if t == "equals":
        return f"{rule['field']} = {rule['value']}"
    if t == "max":
        return f"{rule['field']} {'<' if rule.get('strict') else '<='} {rule['value']}"
    if t == "min":
        return f"{rule['field']} {'>' if rule.get('strict') else '>='} {rule['value']}"
    if t == "size_options":
        return "size " + " or ".join(f"{o['beds']}bd/{o['min_baths']}+ba" for o in rule["options"])
    if t == "dates_cover":
        return f"available {rule['start']} to {rule['end']}"
    if t == "commute_any":
        target = rule["target"].split(":", 1)[-1]
        return f"to {target}: " + " or ".join(f"{o['mode']} <= {o['max']}" for o in rule["options"])
    if t == "near":
        return f"{rule['mode']} to {rule['set']} <= {rule['max']}"
    if t == "amenity":
        return f"has {rule['name']}"
    if t == "known":
        return f"{rule['field']} known"
    if t == "net_commute":
        return f"net commute ({rule['agg']}) <= {rule['max']}"
    if t == "not_operator":
        return f"not {rule['name']}"
    if t == "parking_cost":
        return f"parking for {rule['spots']:g} spot{'s' if rule['spots'] != 1 else ''}"
    return t


def _untrusted(ctx: Ctx, *fields: str) -> str | None:
    bad = [f for f in fields if f in ctx.untrusted]
    return f"low measured accuracy for {', '.join(bad)} from this source" if bad else None


def _minutes_status(trip: dict[str, Any] | None, limit: float) -> tuple[str, str]:
    if not trip or trip.get("minutes") is None:
        return CHECK, "not computed"
    if trip["provider"] == "knn":
        lo, hi = trip["min"], trip["max"]
        n = len(trip.get("neighbors") or []) or 1
        span = f"{lo:.0f} min" if round(lo) == round(hi) else f"{lo:.0f}-{hi:.0f} min"
        src = f"{n} nearby Google route{'s' if n > 1 else ''}"
        if hi + KNN_PAD_MIN <= limit:
            return PASS, f"{span} ({src})"
        if KNN_FAIL_MARGIN * (lo - KNN_PAD_MIN) > limit:
            return FAIL, f"{span} ({src})"
        return CHECK, f"{src} span {span}, too close to call"
    m, est = trip["minutes"], trip["provider"] == "estimate"
    tag = f"{m:.0f} min{' (estimate)' if est else ''}"
    if trip.get("far"):  # knn.far_estimate: the nearest Google times at any distance
        km = [n["km"] for n in trip.get("neighbors") or []]
        tag = (f"{'Google found no route; ' if trip.get('no_route') else ''}{m:.0f} min (estimate: nearest "
               f"{len(km)} Google route{'s' if len(km) > 1 else ''} {min(km):.1f}-{max(km):.1f} km away)")
    if not est:
        return (PASS if m <= limit else FAIL), tag
    if m <= limit * EST_PASS_RATIO:
        return PASS, tag
    if m >= limit * EST_FAIL_RATIO:
        return FAIL, tag
    return CHECK, tag + ", too close to call without routing"


NO_PEOPLE = "goal has no 'people'"


def parking_cost(readings: list[dict[str, Any]], spots: int) -> dict[str, Any]:
    """What `spots` parking spaces add to the rent a month, from ONE reading (never fields mixed from two): the
    first of a row's ordered parking readings (filter.parking_fields' order: the row's own, then its place's building
    statements) that says no parking, included or paid. Included and stating at least `spots` spaces -> 0; paid with
    a monthly price -> spots x that price (each space at the stated price); no parking -> `none`; anything else
    (included with fewer or no stated spaces, paid without a price, cost never stated) -> usd None, `why` says what
    is missing. {usd, spots, why, ev (the quote and its source)}."""
    out: dict[str, Any] = {"spots": spots, "usd": None}
    for p in readings:
        ev = f'"{" | ".join(p.get("evidence") or [])}" ({p.get("source")})'
        if p.get("offered") == "no":
            return {**out, "none": True, "why": "no parking offered", "ev": ev}
        if p.get("offered") != "yes" or p.get("cost") not in ("included", "paid"):
            continue
        k, usd = p.get("spots"), p.get("usd_month")
        if p["cost"] == "included":
            if k is not None and k >= spots:
                return {**out, "usd": 0.0, "why": f"{k:g} included", "ev": ev}
            more = f"{k:g} included, {spots - k:g} more at a price not stated" if k is not None else \
                "included, number of spaces not stated"
            return {**out, "why": more, "ev": ev}
        if usd is None:
            return {**out, "why": "paid, price not stated", "ev": ev}
        return {**out, "usd": float(usd) * spots, "why": f"${usd:,.0f}/spot", "ev": ev}
    return {**out, "why": "parking cost not stated", "ev": None}


def row_parking_cost(row: dict[str, Any], spots: int) -> dict[str, Any]:
    """parking_cost of a row: its ordered readings; when none of them says no parking, included or paid, the
    reading its place's card shows (`parking_place`, filter.place_parking: the most informative of any listing at the
    place, e.g. a Craigslist post at a building whose own-site plan row decides), still one reading read whole."""
    c = parking_cost(row.get("parking_readings") or [], spots)
    if c["why"] != "parking cost not stated" or not row.get("parking_place"):
        return c
    f = parking_cost([row["parking_place"]], spots)
    return f if f["why"] == "parking cost not stated" else {**f, "why": f"{f['why']}, from another listing here"}


def parking_cost_text(c: dict[str, Any]) -> str:
    """'+$150/mo for 2 spots', '$0 for 2 spots', 'no parking', '? for 2 spots': the card's and the reason's words."""
    n = f"{c['spots']:g} spot{'s' if c['spots'] != 1 else ''}"
    if c.get("none"):
        return "no parking"
    if c["usd"] is None:
        return f"? for {n}"
    return f"+${c['usd']:,.0f}/mo for {n}" if c["usd"] else f"$0 for {n}"


def field_value(f: str, row: dict[str, Any], people: int | None) -> Any:
    """A listing field as rules read it. price_per_person is derived here, never stored: the monthly price over the
    goal's `people` (None when the price is unknown or the goal sets no people)."""
    if f == "price_per_person":
        pm = row.get("price_month")
        return pm / people if pm is not None and people else None
    return row.get(f)


def evaluate(rule: dict[str, Any], row: dict[str, Any], ctx: Ctx) -> tuple[str, str]:
    t = rule["type"]
    label = _label(rule)

    if t == "equals":
        f = rule["field"]
        v = row.get(f)
        if v is None:
            return CHECK, f"{label}: {f} unknown"
        if (u := _untrusted(ctx, f)):
            return CHECK, f"{label}: {u}"
        if isinstance(rule["value"], bool):
            v = bool(v)  # SQLite returns JSON booleans as 0/1
        ok = v == rule["value"]
        ev = row.get(f"{f}_evidence")  # restriction: the quote that states the limit
        return (PASS, label) if ok else (FAIL, f"{label}: is {v}" + (f", {ev}" if ev else ""))

    if t == "not_operator":
        # who rents the offer out (filter.listing_operators): fails on positive evidence only; no lister named is
        # a pass, not needs_check (an exclusion has nothing to check: most offers name no operator)
        name = rule["name"].strip().lower()
        how = next((v for k, v in (row.get("operators") or {}).items() if k.lower() == name), None)
        return (FAIL, f"{label}: is {rule['name']}, {how}") if how else (PASS, label)

    if t == "parking_cost":
        # the added monthly cost of the wanted spaces (lower is better): pass only at $0, a stated cost or no parking
        # is a fail (a nice-to-have: it only ranks), unknown is needs_check naming what is missing
        c = row_parking_cost(row, rule["spots"])
        why = f"{parking_cost_text(c)} ({c['why']}{', ' + c['ev'] if c.get('ev') else ''})"
        return (CHECK if c["usd"] is None and not c.get("none") else PASS if c["usd"] == 0 else FAIL), f"{label}: {why}"

    if t in ("max", "min"):
        f = rule["field"]
        if f == "price_per_person" and not ctx.people:
            return CHECK, f"{label}: {NO_PEOPLE}"
        v = field_value(f, row, ctx.people)
        deps = ("price", "beds") if f == "price_per_bed" else ("price",) if f in ("price_month", "price_per_person") \
            else (f,)
        if v is None:
            return CHECK, f"{label}: {f} unknown"
        if (u := _untrusted(ctx, *deps)):
            return CHECK, f"{label}: {u}"
        lim, strict = rule["value"], rule.get("strict")
        ok = (v < lim if strict else v <= lim) if t == "max" else (v > lim if strict else v >= lim)
        if row.get(f"{f}_floor") and ok == (t == "max"):
            # a lower bound (building_units: the units seen, not the building's total): it decides only a floor
            # that already passes a `min` or already fails a `max`; otherwise the true value may lie either side
            return CHECK, f"{label}: at least {v:,.0f} known ({row.get(f'{f}_evidence') or 'lower bound'})"
        ev = f", {row[f'{f}_evidence']}" if f == "building_units" and row.get(f"{f}_evidence") else ""  # its source
        via = f", price from {row['price_from']}" if row.get("price_from") and f.startswith("price") else ""
        if f == "price_per_person":  # "2,500 = 7,500 / 3"
            via = f" = {row['price_month']:,.0f} / {ctx.people}{via}"
        return (PASS, f"{label} ({v:,.0f}{via}{ev})") if ok else (FAIL, f"{label}: is {v:,.0f}{via}{ev}")

    if t == "size_options":
        beds, baths = row.get("beds"), row.get("baths")
        if beds is None:
            return CHECK, f"{label}: beds unknown"
        opts = [o for o in rule["options"] if o["beds"] == beds]
        if not opts:
            if (u := _untrusted(ctx, "beds")):
                return CHECK, f"{label}: {u}"
            return FAIL, f"{label}: is {beds:g}bd"
        if baths is None:
            return CHECK, f"{label}: baths unknown"
        if (u := _untrusted(ctx, "beds", "baths")):
            return CHECK, f"{label}: {u}"
        via = f" ({baths_note(row['baths_from'])})" if row.get("baths_from") else ""  # borrowed / drawing
        if any(baths >= o["min_baths"] for o in opts):
            return PASS, f"{beds:g}bd/{baths:g}ba{via}"
        return FAIL, f"{label}: is {beds:g}bd/{baths:g}ba{via}"

    if t == "dates_cover":
        start, end = rule["start"], rule["end"]
        # a stated minimum stay longer than the goal's stay fails whatever the dates (filter.min_stay); unknown: as before
        ms = row.get("min_stay_days")
        if ms is not None:
            import datetime as _dt
            days = (_dt.date.fromisoformat(end) - _dt.date.fromisoformat(start)).days
            if ms > days:
                return FAIL, f"{label}: minimum stay {ms:g} days ({row.get('min_stay_evidence')}), the stay is {days}"
        ci, co = row.get("query_checkin"), row.get("query_checkout")
        if ci and co and ci <= start and co >= end:
            return PASS, f"{label} (returned for query {ci} to {co})"
        af, at = row.get("available_from"), row.get("available_to")
        if af is None:
            return CHECK, f"{label}: availability unknown"
        if (u := _untrusted(ctx, "available_from")):
            return CHECK, f"{label}: {u}"
        if af > start:
            return FAIL, f"{label}: available from {af}"
        if at is not None and at < end:
            return FAIL, f"{label}: available only until {at}"
        return PASS, label

    if t == "commute_any":
        results = [(o, *_minutes_status(ctx.trips.get((rule["target"], o["mode"])), o["max"]))
                   for o in rule["options"]]
        detail = "; ".join(f"{o['mode']} {r}" for o, _, r in results)
        if any(s == PASS for _, s, _ in results):
            return PASS, f"{label} ({detail})"
        if all(s == FAIL for _, s, _ in results):
            return FAIL, f"{label}: {detail}"
        return CHECK, f"{label}: {detail}"

    if t == "near":
        s, r = _minutes_status(ctx.nearest.get((rule["set"], rule["mode"])), rule["max"])
        return s, f"{label}: {r}"

    if t == "amenity":
        name = rule["name"].lower()
        ann = ctx.annotations.get(name)
        if ann and ann.get("rating") is not None:
            return (PASS if ann["rating"] >= 3 else FAIL), f"{label}: user rated {ann['rating']}/5"
        am = row.get("amenities")
        if isinstance(am, str):
            am = json.loads(am)
        if am is None:
            return CHECK, f"{label}: amenities unknown"
        words = [w.lower() for w in rule.get("match") or [name]]  # e.g. gym: ["gym", "fitness"]
        excl = [w.lower() for w in rule.get("exclude") or []]  # e.g. parking: ["no parking"]
        hit = next((a for a in am if any(w in a.lower() for w in words) and not any(x in a.lower() for x in excl)),
                   None)
        return (PASS, f"{label}: {hit}") if hit else (FAIL, f"{label}: not listed")

    if t == "known":
        if rule["field"] == "price_per_person" and not ctx.people:
            return CHECK, f"{label}: {NO_PEOPLE}"
        known = field_value(rule["field"], row, ctx.people) is not None
        return (PASS, label) if known else (CHECK, f"{rule['field']} unknown")

    if t == "net_commute":
        terms = commute_terms(ctx.commute_rules, ctx.trips, ctx.nearest)
        if not terms:
            return CHECK, f"{label}: the goal has no commute rules"
        unknown = sum(m is None for m, _ in terms)
        if unknown:
            return CHECK, f"{label}: {unknown} of {len(terms)} commute times not computed"
        v = aggregate([m for m, _ in terms], rule["agg"])
        s, tag = _minutes_status({"minutes": v, "provider": "estimate" if any(e for _, e in terms) else "google"},
                                 rule["max"])
        return s, f"{label}: {tag}"

    raise ValueError(f"unknown rule type {t!r}")


def fact(rule: dict[str, Any], row: dict[str, Any], people: int | None = None) -> dict[str, Any]:
    """The attribute a rule judges, for showing a failure on that attribute (the dashboard's cards):
    `f` names it (a listing field, or beds / baths / available / commute / near / amenity), `v` is this listing's
    value, and commute rules carry their point (`pt` or `set`) and modes; price_per_person carries the goal's `people`
    (`n`)."""
    t = rule["type"]
    if t in ("equals", "max", "min", "known"):
        v = field_value(rule["field"], row, people)
        if t == "equals" and isinstance(rule["value"], bool) and v is not None:
            v = bool(v)  # SQLite returns JSON booleans as 0/1
        out = {"f": rule["field"], "v": v}
        if row.get(f"{rule['field']}_evidence"):
            out["ev"] = row[f"{rule['field']}_evidence"]
        if rule["field"] == "price_per_person" and people:
            out["n"] = people
        if rule.get("strict"):  # a strict limit fails on equality: the card says ">= lim" / "<= lim"
            out["strict"] = True
        if t == "min":  # a floor: the card says "< lim"
            return {**out, "lim": rule["value"], "min": True}
        return {**out, "lim": rule["value"]} if t == "max" else out
    if t == "size_options":
        beds = row.get("beds")
        if beds is None or not any(o["beds"] == beds for o in rule["options"]):
            return {"f": "beds", "v": beds}
        return {"f": "baths", "v": row.get("baths")}
    if t == "dates_cover":
        return {"f": "available", "v": row.get("available_from")}
    if t == "commute_any":
        return {"f": "commute", "pt": rule["target"], "modes": [o["mode"] for o in rule["options"]]}
    if t == "near":
        return {"f": "near", "set": rule["set"], "modes": [rule["mode"]]}
    if t == "amenity":
        return {"f": "amenity", "v": rule["name"]}
    if t == "net_commute":
        return {"f": "net_commute", "agg": rule["agg"], "lim": rule["max"]}
    if t == "not_operator":
        return {"f": "operator", "v": rule["name"]}
    if t == "parking_cost":
        c = row_parking_cost(row, rule["spots"])
        return {"f": "parking_cost", "v": c["usd"], "spots": rule["spots"]}
    return {"f": t}


def combine(statuses: list[str]) -> str:
    return max(statuses, key=lambda s: RANK[s]) if statuses else PASS


# ---------------------------------------------------------------- rule shapes (goals edited in the dashboard)
# parking (extract's and render's `parking` reading, filter.parking_values): spaces that come with the home (0 when
# the text says no parking) and the monthly price of one (0 when included)
# building_units: how many units the building has (filter.building; 1 = a house), the same for every listing there
# price_per_person: price_month / the goal's `people` (a goal-level number, e.g. 3 roommates in a 4bd), derived at
# evaluate time; under a goal without people it is needs_check
# my_rating: your own stars for the place (its latest 'overall' rating in the drawer, 1-5; unrated is unknown)
NUMERIC_FIELDS = ["price", "price_month", "price_per_bed", "price_per_person", "beds", "baths", "sqft",
                  "parking_spots", "parking_usd_month", "building_units", "my_rating"]
# is_apartment_building: filter.building (True: 5+ units or an apartment-building type with no house type; False:
# a house type; else unknown), the same for every listing there
EQUALS_FIELDS: dict[str, list[Any]] = {"term": ["short", "long"], "furnished": [True, False],
                                       "private_bath": [True, False],
                                       "kind": ["apartment", "house", "townhome", "entire_place", "room"],
                                       # who may rent (extract's reading, pooled per place); 'none' = no limit
                                       "restriction": ["none", "income", "senior", "veterans", "student", "employer",
                                                       "other"],
                                       # a space comes with the rent at no extra charge; false: none, street only, paid
                                       "parking_included": [True, False],
                                       "is_apartment_building": [True, False]}
KNOWN_FIELDS = [*NUMERIC_FIELDS, "furnished", "private_bath", "term", "kind", "available_from", "address",
                "property_name", "restriction", "parking_included", "is_apartment_building"]
# type -> (label, required keys, optional keys): what the editor offers and validate_rule checks
RULE_TYPES: dict[str, tuple[str, list[str], list[str]]] = {
    "max": ("field at most", ["field", "value"], ["strict"]),
    "min": ("field at least", ["field", "value"], ["strict"]),
    "equals": ("field equals", ["field", "value"], []),
    "size_options": ("beds / baths", ["options"], []),
    "dates_cover": ("available for dates", ["start", "end"], []),
    "commute_any": ("commute to a point", ["target", "options"], ["in_net"]),
    "near": ("nearest point of a set", ["set", "mode", "max"], ["in_net"]),
    "amenity": ("amenity", ["name"], ["match", "exclude"]),
    "known": ("field known", ["field"], []),
    "net_commute": ("net commute", ["agg", "max"], []),
    "not_operator": ("not rented out by", ["name"], []),  # an operator of config/operators.toml
    # what N parking spaces add to the rent a month (parking_cost; lower is better, $0 passes): for nice-to-haves
    "parking_cost": ("parking cost for spots", ["spots"], []),
}


def _num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def validate_rule(rule: Any, *, modes: list[str], points: set[str], sets: set[str]) -> str | None:
    """Why `rule` cannot be evaluated (a message naming the problem), or None when it is fine. The checks are the
    shapes `evaluate` and `fact` read: a rule that passes never raises there."""
    if not isinstance(rule, dict):
        return "a rule must be an object"
    t = rule.get("type")
    if t not in RULE_TYPES:
        return f"unknown rule type {t!r} (one of {', '.join(RULE_TYPES)})"
    _, req, opt = RULE_TYPES[t]
    missing = [k for k in req if rule.get(k) in (None, "")]
    if missing:
        return f"{t}: missing {', '.join(missing)}"
    extra = set(rule) - {"type", *req, *opt}
    if extra:
        return f"{t}: unknown key {', '.join(sorted(extra))}"
    if t in ("max", "min"):
        if rule["field"] not in NUMERIC_FIELDS:
            return f"{t}: field must be one of {', '.join(NUMERIC_FIELDS)}"
        if not _num(rule["value"]):
            return f"{t}: value must be a number"
        if not isinstance(rule.get("strict", False), bool):
            return f"{t}: strict must be true or false"
    if t == "equals":
        if rule["field"] not in EQUALS_FIELDS:
            return f"equals: field must be one of {', '.join(EQUALS_FIELDS)}"
        if rule["value"] not in EQUALS_FIELDS[rule["field"]] or type(rule["value"]) is not type(
                EQUALS_FIELDS[rule["field"]][0]):
            return f"equals: {rule['field']} must be one of {EQUALS_FIELDS[rule['field']]}"
    if t == "known" and rule["field"] not in KNOWN_FIELDS:
        return f"known: field must be one of {', '.join(KNOWN_FIELDS)}"
    if t == "size_options":
        opts = rule["options"]
        if not isinstance(opts, list) or not opts or not all(
                isinstance(o, dict) and set(o) == {"beds", "min_baths"} and _num(o["beds"]) and _num(o["min_baths"])
                for o in opts):
            return "size_options: options must be a non-empty list of {beds, min_baths} numbers"
    if t == "dates_cover":
        import datetime as _dt
        try:
            a, b = _dt.date.fromisoformat(rule["start"]), _dt.date.fromisoformat(rule["end"])
        except (TypeError, ValueError):
            return "dates_cover: start and end must be dates (YYYY-MM-DD)"
        if a > b:
            return "dates_cover: start is after end"
    if t == "commute_any":
        if rule["target"] not in points:
            return f"commute_any: unknown point {rule['target']!r}"
        opts = rule["options"]
        if not isinstance(opts, list) or not opts or not all(
                isinstance(o, dict) and set(o) == {"mode", "max"} and o["mode"] in modes and _num(o["max"])
                and o["max"] > 0 for o in opts):
            return f"commute_any: options must be a non-empty list of {{mode, max}} (mode one of {', '.join(modes)}, " \
                   "max minutes > 0)"
    if t == "near":
        if rule["set"] not in sets:
            return f"near: unknown point set {rule['set']!r}"
        if rule["mode"] not in modes:
            return f"near: mode must be one of {', '.join(modes)}"
        if not _num(rule["max"]) or rule["max"] <= 0:
            return "near: max must be minutes > 0"
    if t in ("commute_any", "near") and not isinstance(rule.get("in_net", True), bool):
        return f"{t}: in_net must be true or false"
    if t == "net_commute":
        if rule["agg"] not in AGGS:
            return f"net_commute: agg must be one of {', '.join(AGGS)}"
        if not _num(rule["max"]) or rule["max"] <= 0:
            return "net_commute: max must be minutes > 0"
    if t == "parking_cost" and not (_num(rule["spots"]) and rule["spots"] >= 1 and rule["spots"] == int(rule["spots"])):
        return "parking_cost: spots must be a whole number of spaces, 1 or more"
    if t == "not_operator" and not (isinstance(rule["name"], str) and rule["name"].strip()):
        return "not_operator: name must be text"
    if t == "amenity":
        if not isinstance(rule["name"], str) or not rule["name"].strip():
            return "amenity: name must be text"
        for k in ("match", "exclude"):
            v = rule.get(k)
            if v is not None and not (isinstance(v, list) and all(isinstance(w, str) and w.strip() for w in v)):
                return f"amenity: {k} must be a list of words"
    return None
