"""ModeMix trips: door-to-door transit and bike + transit times for places, through the ModeMix gate.

The app never holds ModeMix's key or URL. It runs the gate (`python -m modemix_gate`, a separate package it never
imports) as a subprocess with coordinates, our mode name and a departure time, and reads JSON back; the gate keeps
its own ledger and hard cap. This module is the app's own layer: caps in `config/modemix.toml` checked against the
`api_calls` log (provider modemix) before each gate call, one `api_calls` row per request the gate sent, and the
result appended to `trips` (provider modemix). ModeMix answers a whole trip, so it is not a commute `LegSource`:
exactly one request per (place, target, mode), never composed from legs.

ModeMix trips are a separate provider: `filter.best_trips` skips them (goals, KNN ranges and sampling read Google
and estimates only); the drawer shows them beside the Google/KNN table.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tomllib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from . import settings
from .commute.geo import haversine_m
from .commute.sources import next_departure
from .config import Point, load_points
from .store import append_trip, now_iso

PROVIDER = "modemix"
DEPART = "weekday_0830"  # as Google's transit: next_departure('weekday_0830'), the next Tuesday 08:30 Pacific
GATE_SCRIPT = "aptf-modemix-gate"
GATE_TIMEOUT_S = 120


class ModemixError(RuntimeError):
    """The gate refused, failed, or ModeMix answered an error: nothing more is sent in this run. `sent`: whether
    the failing request reached ModeMix (it is then billed and logged)."""

    def __init__(self, message: str, sent: bool = False):
        super().__init__(message)
        self.sent = sent


class CapReached(ModemixError):
    pass


def load_caps() -> dict[str, Any]:
    path = settings.CONFIG_DIR / "modemix.toml"
    if not path.exists():  # a config/ made before ModeMix: the committed defaults
        path = settings.ROOT / "config.example" / "modemix.toml"
    with open(path, "rb") as f:
        return tomllib.load(f)


def gate_command() -> list[str]:
    """How to start the gate: the installed `aptf-modemix-gate` beside the running program (the Nix build, whose
    wrapper puts the package on sys.path itself, so a bare `sys.executable -m modemix_gate` finds no module), else
    on PATH, else `sys.executable -m modemix_gate` (uv and dev runs)."""
    sibling = Path(sys.argv[0]).resolve().parent / GATE_SCRIPT if sys.argv and sys.argv[0] else None
    if sibling is not None and sibling.is_file() and os.access(sibling, os.X_OK):
        return [str(sibling)]
    found = shutil.which(GATE_SCRIPT)
    if found:
        return [found]
    return [sys.executable, "-m", "modemix_gate"]


def call_gate(args: list[str], payload: dict[str, Any] | None = None) -> dict[str, Any]:
    """Run the gate once and return its JSON. Never passes a MODEMIX* variable on (it has none to pass)."""
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("MODEMIX")}
    try:
        p = subprocess.run(gate_command() + args, input=json.dumps(payload) if payload is not None else "", text=True,
                           capture_output=True, timeout=GATE_TIMEOUT_S, env=env)
    except subprocess.TimeoutExpired:
        raise ModemixError(f"the ModeMix gate did not answer in {GATE_TIMEOUT_S} s", sent=True) from None
    lines = p.stdout.strip().splitlines()
    try:
        out = json.loads(lines[-1])
    except (IndexError, ValueError):
        tail = (p.stderr or "").strip()[-200:]
        raise ModemixError(f"the ModeMix gate gave no JSON (exit {p.returncode})" + (f": {tail}" if tail else ""),
                           sent=True) from None
    if not isinstance(out, dict):
        raise ModemixError("the ModeMix gate gave no JSON object", sent=True)
    return out


def gate_status() -> dict[str, Any]:
    """The gate's own count: used, cap, left, whether its key is present. Free (no request)."""
    try:
        return call_gate(["status", "--json"])
    except ModemixError as e:
        return {"used": None, "cap": None, "left": 0, "key": False, "ran": False, "error": str(e)}


def usage(conn: sqlite3.Connection, month: str | None = None) -> dict[str, Any]:
    """ModeMix requests the app logged this calendar month (UTC), against config/modemix.toml."""
    month = month or datetime.now(timezone.utc).strftime("%Y-%m")
    n = conn.execute("SELECT COUNT(*) FROM api_calls WHERE provider = ? AND ts LIKE ?",
                     (PROVIDER, f"{month}%")).fetchone()[0]
    caps = load_caps()
    return {"month": month, "calls": n, "cap": caps["monthly_call_cap"], "run_cap": caps["max_calls_per_run"],
            "price": caps["price_per_request_usd"], "est_cost_usd": round(n * caps["price_per_request_usd"], 3)}


def pairs(caps: dict[str, Any] | None = None, points: dict[str, list[Point]] | None = None) -> list[tuple[Point, str]]:
    caps = caps or load_caps()
    targets = (points or load_points()).get("commute_targets", [])
    return [(p, m) for p in targets if p.name in caps["targets"] for m in caps["modes"]]


def no_route_reason(legs: list[dict[str, Any]]) -> str | None:
    return next((l.get("no_route_reason") for l in legs if l.get("mode") == "none"), None)


def legs_text(legs: list[dict[str, Any]]) -> str:
    """'walk 6m · Caltrain Local 22m · bike 4m' (transfers and waits as 'transfer 3m')."""
    if no_route_reason(legs):
        return ""
    parts = []
    for l in legs:
        name = l.get("line") or (l.get("vehicle") if l.get("mode") == "transit" else None) or l.get("mode") or "?"
        parts.append(f"{name} {round(l.get('minutes') or 0)}m")
    return " · ".join(parts)


def summarize(route: dict[str, Any]) -> tuple[float, float | None, list[dict[str, Any]]]:
    legs = [{"mode": l.get("type"), "minutes": round((l.get("duration_seconds") or 0) / 60, 1),
             "distance_m": l.get("distance_meters"), "line": l.get("line"), "vehicle": l.get("vehicle")}
            for l in route.get("legs") or []]
    if legs:
        legs[0]["transfers"] = route.get("transfers")
    return round(route["duration_seconds"] / 60, 1), route.get("distance_meters"), legs


def latest(conn: sqlite3.Connection, place_key: str) -> dict[str, dict[str, Any]]:
    """'point_id|mode' -> the latest ModeMix trip of a place (or of the building a stay place reads), routed from
    where it is now (trips.is_current); minutes None with the no_route_reason when ModeMix found no route."""
    from .trips import is_current

    base = place_key.split("~", 1)[0]
    pos = {r[0]: (r[1], r[2]) for r in conn.execute(
        "SELECT place_key, lat, lon FROM places WHERE place_key IN (?, ?)", (place_key, base))}
    out: dict[str, dict[str, Any]] = {}
    for pk in dict.fromkeys((place_key, base)):  # the building's own trip, read last, wins over a stay's
        for r in conn.execute("SELECT * FROM trips WHERE provider = ? AND place_key = ? ORDER BY id", (PROVIDER, pk)):
            if is_current(r, pos.get(pk)):
                legs = json.loads(r["legs"] or "[]")
                out[f"{r['point_id']}|{r['mode']}"] = {
                    "minutes": r["minutes"], "distance_m": r["distance_m"], "legs": legs, "summary": legs_text(legs),
                    "no_route_reason": no_route_reason(legs), "computed_at": r["computed_at"], "id": r["id"]}
    return out


def plan(conn: sqlite3.Connection, place_keys: list[str], located: dict[str, tuple[float, float]] | None = None
         ) -> list[tuple[str, Point, str]]:
    """The requests a run over these places would send: per place, every configured (target, mode) within max_km
    that has no current ModeMix trip yet (a no-route answer counts: it is not asked again). Free."""
    from .trips import is_current

    caps = load_caps()
    prs = pairs(caps)
    if located is None:
        located = {r[0]: (r[1], r[2]) for r in conn.execute(
            "SELECT place_key, lat, lon FROM places WHERE lat IS NOT NULL")}
    have: set[tuple[str, str, str]] = set()
    for r in conn.execute("SELECT place_key, point_id, mode, o_lat, o_lon FROM (SELECT t.*, ROW_NUMBER() OVER ("
                          "PARTITION BY place_key, point_id, mode ORDER BY id DESC) rn FROM trips t "
                          "WHERE provider = ?) WHERE rn = 1", (PROVIDER,)):
        if is_current(r, located.get(r["place_key"])):
            have.add((r["place_key"], r["point_id"], r["mode"]))
    out = []
    for pk in place_keys:
        if pk not in located:
            continue
        for p, mode in prs:
            if (pk, p.id, mode) in have or haversine_m(located[pk], (p.lat, p.lon)) / 1000 > caps["max_km"]:
                continue
            out.append((pk, p, mode))
    return out


def refusal(n: int, conn: sqlite3.Connection, gate: dict[str, Any] | None = None) -> str | None:
    """Why a run of n requests may not start (checked whole, up front: a run never stops part way at a cap)."""
    gate = gate if gate is not None else gate_status()
    use = usage(conn)
    if gate.get("ran") is False:  # the gate failed to start or answer: says nothing about the key
        return f"the ModeMix gate did not run: {gate.get('error')}"
    if not gate.get("key"):
        return "the ModeMix gate has no key on this machine" + (f" ({gate['error']})" if gate.get("error") else "")
    left = gate.get("left") or 0
    if n > left:
        return f"{n} requests is more than the gate's remaining budget ({left} left of {gate.get('cap')})"
    if n > use["run_cap"]:
        return f"{n} requests is more than max_calls_per_run ({use['run_cap']}, config/modemix.toml)"
    if use["calls"] + n > use["cap"]:
        return (f"{n} requests would pass the monthly cap ({use['calls']} of {use['cap']} used this month, "
                "config/modemix.toml)")
    return None


def route_one(conn: sqlite3.Connection, place_key: str, origin: tuple[float, float], point: Point, mode: str,
              depart_at: int | None = None) -> dict[str, Any]:
    """One gate call for one place, target and mode; the trip is appended (minutes None and the reason when ModeMix
    found no route: unknown, never a fail). Raises ModemixError on a refusal or an error (nothing appended)."""
    use = usage(conn)
    if use["calls"] >= use["cap"]:
        raise CapReached(f"ModeMix monthly cap of {use['cap']} requests reached (config/modemix.toml)")
    depart_at = depart_at or int(next_departure(DEPART).timestamp())
    res = call_gate(["route"], {"origin": [origin[0], origin[1]], "destination": [point.lat, point.lon],
                                "mode": mode, "depart_at": depart_at})
    if res.get("refused"):  # nothing was sent: no api_calls row
        raise (CapReached if res["refused"] == "at_cap" else ModemixError)(res.get("error") or "the gate refused")
    reason = res.get("no_route_reason")
    conn.execute("INSERT INTO api_calls (ts, provider, mode, ok, note) VALUES (?, ?, ?, ?, ?)",
                 (now_iso(), PROVIDER, mode, 1 if res.get("ok") else 0, res.get("error") if not res.get("ok") else reason))
    conn.commit()
    if not res.get("ok"):
        raise ModemixError(res.get("error") or f"ModeMix HTTP {res.get('http_status')}", sent=True)
    routes = [r for r in res.get("routes") or [] if isinstance(r.get("duration_seconds"), (int, float))]
    if routes:
        minutes, dist, legs = summarize(min(routes, key=lambda r: r["duration_seconds"]))
    else:
        minutes, dist, legs = None, None, [{"mode": "none", "no_route_reason": reason or "no_route"}]
    tid = append_trip(conn, place_key, point.id, mode, minutes, dist, legs, DEPART, PROVIDER, origin=origin)
    return {"place_key": place_key, "point": point.id, "mode": mode, "minutes": minutes, "summary": legs_text(legs),
            "no_route_reason": None if routes else (reason or "no_route"), "routes": len(routes), "trip_id": tid,
            "gate_used": res.get("used"), "gate_cap": res.get("cap")}


def route_items(conn: sqlite3.Connection, items: list[tuple[str, Point, str]],
                located: dict[str, tuple[float, float]],
                progress: Callable[[int, int], None] | None = None) -> dict[str, Any]:
    """Send the planned requests one after another; stop at the first refusal or error (no retries)."""
    results: list[dict[str, Any]] = []
    error, sent = None, 0
    depart_at = int(next_departure(DEPART).timestamp())  # one departure for the whole run
    run_cap = load_caps()["max_calls_per_run"]
    for pk, p, mode in items:
        if sent >= run_cap:  # checked before each gate call, as well as up front (refusal)
            error = f"this run's cap of {run_cap} requests reached (max_calls_per_run, config/modemix.toml)"
            break
        try:
            results.append(route_one(conn, pk, located[pk], p, mode, depart_at))
            sent += 1
        except ModemixError as e:
            error, sent = str(e), sent + (1 if e.sent else 0)
            break
        if progress:
            progress(sent, len(results))
    return {"requests": sent, "new_trips": len(results), "results": results, "error": error}
