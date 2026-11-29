"""The ModeMix gate: builds the one request body itself, reserves a ledger slot, sends it once, returns JSON.

    python -m modemix_gate route    < request.json   ({"origin": [lat, lon], "destination": [lat, lon], "mode", "depart_at"})
    python -m modemix_gate status [--json]

Only this module knows the key and the URL. The key is the one `MODEMIX_API=` line of the project's `.env` (read here,
never loaded into any environment; the app's settings drop it). The ledger and the cap are files shared by every
checkout on this machine; the cap is a plain integer only the user edits. Every attempt counts
(any HTTP status, a timeout, a network error): the row is written, under a file lock, before the request is sent.
There are no retries of any kind. The real transport refuses to run with any non-default file path, or under pytest.
"""

from __future__ import annotations

import fcntl
import json
import math
import os
import sqlite3
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

HOME = Path.home()
DEFAULT_LEDGER = HOME / ".local" / "state" / "aptf-modemix" / "ledger.sqlite"
DEFAULT_CAP = HOME / ".config" / "aptf-modemix" / "cap"
# the project root, as aptfinder.settings resolves it (APTF_ROOT, else the checkout this package sits in)
ROOT = Path(os.environ.get("APTF_ROOT", Path(__file__).resolve().parents[2]))
DEFAULT_ENV = ROOT / ".env"
KEY_VAR = "MODEMIX_API"
_URL = "https://api.modemix.io/v1/directions"
_HOST = "api.modemix.io"
TIMEOUT_S = 45.0
# our mode name -> ModeMix's access mode; transit is always on. Nothing else is routable through the gate.
MODES = {"transit": "walk", "bike_train_bike": "bike"}
REQUEST_FIELDS = ("origin", "destination", "mode", "depart_at")
MAX_AHEAD_S = 14 * 86400
BODY_KEEP = 200_000  # bytes of each response body kept in the ledger (a parser bug must not cost a second request)

LEDGER_DDL = """
CREATE TABLE IF NOT EXISTS requests (
    id INTEGER PRIMARY KEY,
    ts TEXT NOT NULL,
    mode TEXT NOT NULL,
    origin TEXT NOT NULL,
    destination TEXT NOT NULL,
    depart_at INTEGER NOT NULL,
    outcome TEXT NOT NULL,          -- reserved (sent, no answer recorded yet), http, timeout, network_error
    http_status INTEGER,
    no_route_reason TEXT,
    n_routes INTEGER,
    body TEXT
)
"""


class GateError(Exception):
    """A refusal or failure, reported as {"ok": false, "refused": code, "error": message}. Never carries a secret."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def read_cap(path: Path) -> int:
    try:
        text = path.read_text().strip()
    except FileNotFoundError:
        raise GateError("no_cap", f"no cap file ({path}): nothing is sent until the user writes one") from None
    try:
        cap = int(text)
    except ValueError:
        raise GateError("bad_cap", f"the cap file ({path}) is not a plain integer: nothing is sent") from None
    if cap < 0:
        raise GateError("bad_cap", f"the cap file ({path}) is negative: nothing is sent")
    return cap


def read_key(path: Path) -> str:
    """The value of the one MODEMIX_API= line of the .env at `path`; no other line is read into anything."""
    try:
        lines = path.read_text().splitlines()
    except FileNotFoundError:
        lines = []
    for line in lines:
        name, sep, value = line.strip().removeprefix("export ").partition("=")
        if sep and name.strip() == KEY_VAR:
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                value = value[1:-1].strip()
            if value:
                return value
    raise GateError("no_key", f"{KEY_VAR} not set in .env ({path}): nothing is sent")


def validate(req: Any) -> dict[str, Any]:
    """Only coordinates, one of our two mode names and a departure time; anything else is refused (not a proxy)."""
    if not isinstance(req, dict):
        raise GateError("bad_request", "the request must be a JSON object")
    extra = sorted(k for k in req if k not in REQUEST_FIELDS)
    if extra:
        raise GateError("bad_request", f"unknown fields {extra}")
    out: dict[str, Any] = {}
    for k in ("origin", "destination"):
        v = req.get(k)
        if (not isinstance(v, (list, tuple)) or len(v) != 2
                or not all(isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) for x in v)
                or not (-90 <= v[0] <= 90 and -180 <= v[1] <= 180)):
            raise GateError("bad_request", f"{k} must be [lat, lon]")
        out[k] = (round(float(v[0]), 6), round(float(v[1]), 6))
    if req.get("mode") not in MODES:
        raise GateError("bad_request", f"mode must be one of {sorted(MODES)}")
    out["mode"] = req["mode"]
    t = req.get("depart_at")
    now = time.time()
    if not isinstance(t, int) or isinstance(t, bool) or not (now - 60 <= t <= now + MAX_AHEAD_S):
        raise GateError("bad_request", "depart_at must be unix seconds between now and 14 days ahead")
    out["depart_at"] = t
    return out


def body_for(req: dict[str, Any]) -> dict[str, Any]:
    (olat, olon), (dlat, dlon) = req["origin"], req["destination"]
    return {"origin": {"latitude": olat, "longitude": olon}, "destination": {"latitude": dlat, "longitude": dlon},
            "depart_at": req["depart_at"], "mode": MODES[req["mode"]], "transit": True}


def compact_routes(routes: Any) -> list[dict[str, Any]]:
    out = []
    for r in routes if isinstance(routes, list) else []:
        if not isinstance(r, dict):
            continue
        legs = []
        for leg in r.get("legs") or []:
            if not isinstance(leg, dict):
                continue
            line = leg.get("line")
            legs.append({"type": leg.get("type"), "vehicle": leg.get("vehicle"),
                         "line": line.get("name") if isinstance(line, dict) else None,
                         "duration_seconds": leg.get("duration_seconds"), "distance_meters": leg.get("distance_meters")})
        kept = {k: r.get(k) for k in ("duration_seconds", "distance_meters", "transfers", "departure", "arrival", "fare")}
        out.append({**kept, "legs": legs})
    return out


class Gate:
    def __init__(self, ledger_path: Path | None = None, cap_path: Path | None = None, env_path: Path | None = None,
                 transport: httpx.BaseTransport | None = None):
        if transport is None:
            # the real key and URL only ever run against the one shared ledger and cap
            if ledger_path is not None or cap_path is not None or env_path is not None:
                raise GateError("refused", "the real transport runs only with the default ledger, cap and .env files")
            if os.environ.get("PYTEST_CURRENT_TEST"):
                raise GateError("refused", "the real ModeMix transport is refused under pytest")
        elif (ledger_path is None or Path(ledger_path) == DEFAULT_LEDGER or cap_path is None
              or Path(cap_path) == DEFAULT_CAP or env_path is None or Path(env_path) == DEFAULT_ENV):
            raise GateError("refused", "a fake transport needs its own ledger, cap and .env files")
        self.ledger = Path(ledger_path or DEFAULT_LEDGER)
        self.cap_path = Path(cap_path or DEFAULT_CAP)
        self.env_path = Path(env_path or DEFAULT_ENV)
        self.transport = transport

    # ---------------------------------------------------------------- ledger
    def _db(self) -> sqlite3.Connection:
        self.ledger.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        db = sqlite3.connect(self.ledger, timeout=30)
        db.execute(LEDGER_DDL)
        return db

    @contextmanager
    def _locked(self):
        self.ledger.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with open(self.ledger.with_name(self.ledger.name + ".lock"), "a") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def used(self) -> int:
        if not self.ledger.exists():
            return 0
        db = self._db()
        try:
            return db.execute("SELECT COUNT(*) FROM requests").fetchone()[0]
        finally:
            db.close()

    def reserve(self, req: dict[str, Any]) -> tuple[int, int, int]:
        """Write the request's row before it is sent, under the lock; refuse at the cap. Returns (row id, used, cap)."""
        with self._locked():
            cap = read_cap(self.cap_path)
            db = self._db()
            try:
                used = db.execute("SELECT COUNT(*) FROM requests").fetchone()[0]
                if used >= cap:
                    raise GateError("at_cap", f"ModeMix cap reached: {used} of {cap} requests used on this machine; "
                                              f"nothing was sent (only the user raises the cap, in {self.cap_path})")
                cur = db.execute("INSERT INTO requests (ts, mode, origin, destination, depart_at, outcome) "
                                 "VALUES (?, ?, ?, ?, ?, 'reserved')",
                                 (_now_iso(), req["mode"], json.dumps(req["origin"]), json.dumps(req["destination"]),
                                  req["depart_at"]))
                db.commit()
                return cur.lastrowid, used + 1, cap
            finally:
                db.close()

    def _record(self, row: int, outcome: str, http_status: int | None = None, reason: str | None = None,
                n_routes: int | None = None, body: str | None = None) -> None:
        db = self._db()
        try:
            db.execute("UPDATE requests SET outcome=?, http_status=?, no_route_reason=?, n_routes=?, body=? "
                       "WHERE id=?", (outcome, http_status, reason, n_routes, body[:BODY_KEEP] if body else None, row))
            db.commit()
        finally:
            db.close()

    # ---------------------------------------------------------------- the one request
    def route(self, raw: Any) -> dict[str, Any]:
        req = validate(raw)
        key = read_key(self.env_path)  # before a slot is reserved: no key, nothing counted
        row, used, cap = self.reserve(req)
        out: dict[str, Any] = {"used": used, "cap": cap}
        client = httpx.Client(transport=self.transport or httpx.HTTPTransport(retries=0), timeout=TIMEOUT_S,
                              trust_env=False, follow_redirects=False)
        try:
            try:
                resp = client.post(_URL, json=body_for(req), headers={"x-api-key": key})
            except httpx.TimeoutException:
                self._record(row, "timeout")
                return scrub({**out, "ok": False, "http_status": None,
                              "error": f"ModeMix request timed out after {TIMEOUT_S:g} s (counted; not retried)"}, key)
            except httpx.HTTPError as e:  # str(e) may carry the URL: only the class name goes out
                self._record(row, "network_error", body=type(e).__name__)
                return scrub({**out, "ok": False, "http_status": None,
                              "error": f"ModeMix network error ({type(e).__name__}; counted, not retried)"}, key)
        finally:
            client.close()
        text = resp.text
        try:
            data = resp.json()
        except ValueError:
            data = None
        if resp.status_code != 200 or not isinstance(data, dict):
            detail = data.get("detail") if isinstance(data, dict) else None
            if detail is None:
                detail = "(not JSON)" if data is None else "(no detail)"
            elif not isinstance(detail, str):
                detail = json.dumps(detail)
            self._record(row, "http", resp.status_code, body=text)
            return scrub({**out, "ok": False, "http_status": resp.status_code,
                          "error": f"ModeMix HTTP {resp.status_code}: {detail[:300]} (counted; not retried)"}, key)
        routes = compact_routes(data.get("routes"))
        reason = data.get("no_route_reason")
        reason = reason if isinstance(reason, str) else None
        self._record(row, "http", 200, reason=reason, n_routes=len(routes), body=text)
        return scrub({**out, "ok": True, "http_status": 200, "routes": routes, "no_route_reason": reason}, key)

    def status(self, n: int = 10) -> dict[str, Any]:
        try:
            cap: int | None = read_cap(self.cap_path)
            cap_error = None
        except GateError as e:
            cap, cap_error = None, e.message
        key = ""
        try:
            key = read_key(self.env_path)
            key_ok, key_error = True, None
        except GateError as e:
            key_ok, key_error = False, e.message
        recent: list[dict[str, Any]] = []
        used = 0
        if self.ledger.exists():
            db = self._db()
            try:
                used = db.execute("SELECT COUNT(*) FROM requests").fetchone()[0]
                recent = [{"id": r[0], "ts": r[1], "mode": r[2], "outcome": r[3], "http_status": r[4],
                           "no_route_reason": r[5], "routes": r[6]}
                          for r in db.execute("SELECT id, ts, mode, outcome, http_status, no_route_reason, n_routes "
                                              "FROM requests ORDER BY id DESC LIMIT ?", (n,))]
            finally:
                db.close()
        return scrub({"used": used, "cap": cap, "left": max(0, cap - used) if cap is not None else 0, "key": key_ok,
                "cap_error": cap_error, "key_error": key_error, "recent": recent}, key)


def scrub(obj: dict[str, Any], key: str) -> dict[str, Any]:
    """Last pass over everything the gate prints: never the key, the URL or its host."""
    text = json.dumps(obj)
    for secret in (key, _URL, _HOST):
        if secret:
            text = text.replace(secret, "[redacted]")
    return json.loads(text)


def _emit(obj: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def real_status() -> dict[str, Any]:
    """Read-only (no request, no reservation), so it reads the real files under pytest too."""
    g = Gate.__new__(Gate)
    g.ledger, g.cap_path, g.env_path, g.transport = DEFAULT_LEDGER, DEFAULT_CAP, DEFAULT_ENV, None
    return g.status()


def main(argv: list[str] | None = None) -> None:
    """No flag changes a path, the transport or the cap: there are none."""
    args = sys.argv[1:] if argv is None else argv
    cmd = args[0] if args else ""
    try:
        if cmd == "route" and len(args) == 1:
            try:
                raw = json.loads(sys.stdin.read() or "null")
            except ValueError:
                raise GateError("bad_request", "stdin is not JSON") from None
            _emit(Gate().route(raw))
        elif cmd == "status" and args[1:] in ([], ["--json"]):
            s = real_status()
            if args[1:] == ["--json"]:
                _emit(s)
                return
            cap = s["cap"] if s["cap"] is not None else "?"
            print(f"ModeMix gate: {s['used']} of {cap} requests used on this machine, {s['left']} left "
                  f"(cap file {DEFAULT_CAP}; only you raise it)")
            print("key: present" if s["key"] else f"key: {s['key_error']}")
            if s["cap_error"]:
                print(f"cap: {s['cap_error']}")
            for r in s["recent"]:
                print(f"  #{r['id']}  {r['ts']}  {r['mode']:<16} {r['outcome']:<13} http {r['http_status']}  "
                      f"routes {r['routes']}  {r['no_route_reason'] or ''}")
        else:
            print("usage: python -m modemix_gate route < request.json  |  python -m modemix_gate status [--json]",
                  file=sys.stderr)
            sys.exit(64)
    except GateError as e:
        _emit({"ok": False, "refused": e.code, "error": e.message})
        sys.exit(1)
