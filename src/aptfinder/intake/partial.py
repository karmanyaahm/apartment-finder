"""The partial refresh (`--partial`, `scripts/refresh.sh partial`): which areas and own sites it leaves out, and why.

Areas carry `partial_skip = "<reason>"` in config/areas.toml. A site (kind `site`: `run direct`, `render`, `prometheus`)
is left out when its address names a skipped ZIP or a skipped city area, and (`run direct`, `render`) when its
last render outcome says rendering it again yields nothing (`NO_YIELD`). Plain runs and the full presets ignore all of
this; the coverage ledger and the Pipeline panel show these areas as "skipped by partial refresh", not stale.
"""

from __future__ import annotations

import re

from ..config import Area, load_areas, load_sites

NO_YIELD = {"no_plans", "dead", "blocked"}  # last render outcome: the partial refresh does not render it again


def skipped_areas(areas: list[Area] | None = None, kind: str | None = None) -> dict[str, str]:
    """area id -> its partial_skip reason (of one kind, if given)."""
    return {a.id: a.partial_skip for a in (areas if areas is not None else load_areas())
            if a.partial_skip and (kind is None or a.kind == kind)}


def area_of_address(address: str | None, areas: list[Area]) -> Area | None:
    """The skipped area an address names: a skipped ZIP code, or ', <city>' of a skipped city area."""
    if not address:
        return None
    for a in areas:
        if not a.partial_skip:
            continue
        if a.kind == "zip" and re.search(rf"\b{a.id}\b", address):
            return a
        # city names only from city areas: a ZIP's `city` is OSM's label (94070, San Carlos, says "Redwood City")
        if a.kind == "city" and a.city and re.search(rf",\s*{re.escape(a.city)}\b", address, re.I):
            return a
    return None


def skipped_sites(conn, *, outcomes: bool = True) -> dict[str, str]:
    """site id -> why the partial refresh leaves it out: in a skipped area (by its address), or (outcomes=True) its
    last render outcome is in NO_YIELD."""
    from .render import _site_address, describe, last_outcomes

    areas = load_areas()
    last = last_outcomes(conn) if outcomes else {}
    out: dict[str, str] = {}
    for sid, s in load_sites().items():
        a = area_of_address(_site_address(conn, sid, s)[0], areas)
        if a:
            out[sid] = f"in {a.label}: {a.partial_skip}"
        elif outcomes and (last.get(sid) or {}).get("outcome") in NO_YIELD:
            out[sid] = f"last render {describe(last[sid])}"
    return out


def leave_out(conn, kind: str) -> dict[str, str]:
    """Area (or site) id -> reason, for one area kind."""
    return skipped_sites(conn) if kind == "site" else skipped_areas(kind=kind)
