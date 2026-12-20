"""The app's ModeMix provider (aptfinder.modemix) and its web endpoints, over a fake gate (never the subprocess)."""

from __future__ import annotations

import importlib
import json
import os
import time

import pytest
from fastapi.testclient import TestClient

from aptfinder import modemix
from aptfinder.filter import best_trips
from aptfinder.store.seed import seed_db
from aptfinder.store import connect
from aptfinder.web.app import create_app

DPA = "commute_targets:Downtown Palo Alto"
REN = "commute_targets:Rengstorff industrial complex"
REAL_CALL_GATE = modemix.call_gate  # taken at import, before conftest swaps it out; used only with subprocess.run faked

ROUTE = {"duration_seconds": 1860, "distance_meters": 9100, "transfers": 1,
         "legs": [{"type": "walk", "vehicle": None, "line": None, "duration_seconds": 360, "distance_meters": 400},
                  {"type": "transit", "vehicle": "rail", "line": "Caltrain Local", "duration_seconds": 1320,
                   "distance_meters": 8500},
                  {"type": "walk", "vehicle": None, "line": None, "duration_seconds": 180, "distance_meters": 200}]}


class FakeGate:
    def __init__(self, answer=None, left=40):
        self.calls, self.answer, self.left = [], answer, left

    def __call__(self, args, payload=None):
        if args == ["status", "--json"]:
            return {"used": 40 - self.left, "cap": 40, "left": self.left, "key": True}
        self.calls.append(payload)
        if self.answer:
            return self.answer(payload)
        return {"ok": True, "http_status": 200, "used": len(self.calls), "cap": 40, "no_route_reason": None,
                "routes": [{**ROUTE, "duration_seconds": 2400}, ROUTE]}


@pytest.fixture
def seeded(tmp_path, monkeypatch):
    db = tmp_path / "seed.db"
    seed_db(db, with_trips=True)
    gate = FakeGate()
    monkeypatch.setattr(modemix, "call_gate", gate)
    conn = connect(db)
    pk = conn.execute("SELECT place_key FROM places WHERE lat IS NOT NULL AND place_key NOT LIKE '%~%' "
                      "ORDER BY place_key LIMIT 1").fetchone()[0]
    return db, conn, gate, pk


def test_one_request_per_place_target_mode_and_fastest_kept(seeded):
    db, conn, gate, pk = seeded
    items = modemix.plan(conn, [pk])
    assert [(p.id, m) for _, p, m in items] == [(DPA, "transit"), (DPA, "bike_train_bike"),
                                                (REN, "transit"), (REN, "bike_train_bike")]
    loc = {pk: tuple(conn.execute("SELECT lat, lon FROM places WHERE place_key = ?", (pk,)).fetchone())}
    res = modemix.route_items(conn, items, loc)
    assert res["error"] is None and res["requests"] == 4 and len(gate.calls) == 4  # never decomposed into legs
    assert set(gate.calls[0]) == {"origin", "destination", "mode", "depart_at"}  # nothing else goes to the gate
    assert gate.calls[1]["mode"] == "bike_train_bike" and gate.calls[0]["depart_at"] > time.time()
    got = modemix.latest(conn, pk)
    assert got[f"{DPA}|transit"]["minutes"] == 31.0  # the fastest of the two routes
    assert got[f"{DPA}|transit"]["summary"] == "walk 6m · Caltrain Local 22m · walk 3m"
    assert conn.execute("SELECT COUNT(*) FROM api_calls WHERE provider = 'modemix' AND ok = 1").fetchone()[0] == 4
    row = conn.execute("SELECT depart_assumption, o_lat FROM trips WHERE provider = 'modemix' LIMIT 1").fetchone()
    assert row[0] == "weekday_0830" and row[1] is not None
    assert modemix.plan(conn, [pk]) == []  # routed pairs are not asked again


def test_no_route_is_needs_check_and_not_asked_again(seeded):
    db, conn, gate, pk = seeded
    gate.answer = lambda p: {"ok": True, "http_status": 200, "routes": [], "no_route_reason": "outside_coverage"}
    items = modemix.plan(conn, [pk])[:1]
    loc = {pk: tuple(conn.execute("SELECT lat, lon FROM places WHERE place_key = ?", (pk,)).fetchone())}
    r = modemix.route_items(conn, items, loc)["results"][0]
    assert r["minutes"] is None and r["no_route_reason"] == "outside_coverage"
    assert modemix.latest(conn, pk)[f"{DPA}|transit"]["no_route_reason"] == "outside_coverage"
    assert len(modemix.plan(conn, [pk])) == 3


def test_error_stops_the_run_without_retry(seeded):
    db, conn, gate, pk = seeded
    gate.answer = lambda p: {"ok": False, "http_status": 401, "error": "ModeMix HTTP 401: invalid key", "used": 1, "cap": 40}
    loc = {pk: tuple(conn.execute("SELECT lat, lon FROM places WHERE place_key = ?", (pk,)).fetchone())}
    res = modemix.route_items(conn, modemix.plan(conn, [pk]), loc)
    assert len(gate.calls) == 1 and res["requests"] == 1 and res["new_trips"] == 0 and "401" in res["error"]
    assert [tuple(r) for r in conn.execute("SELECT ok, note FROM api_calls WHERE provider = 'modemix'")] == [(0, "ModeMix HTTP 401: invalid key")]
    assert conn.execute("SELECT COUNT(*) FROM trips WHERE provider = 'modemix'").fetchone()[0] == 0


def test_gate_refusal_sends_and_logs_nothing(seeded):
    db, conn, gate, pk = seeded
    gate.answer = lambda p: {"ok": False, "refused": "at_cap", "error": "ModeMix cap reached: 40 of 40"}
    loc = {pk: tuple(conn.execute("SELECT lat, lon FROM places WHERE place_key = ?", (pk,)).fetchone())}
    res = modemix.route_items(conn, modemix.plan(conn, [pk]), loc)
    assert res["requests"] == 0 and "cap reached" in res["error"]
    assert conn.execute("SELECT COUNT(*) FROM api_calls WHERE provider = 'modemix'").fetchone()[0] == 0


def test_run_cap_checked_before_each_call(seeded, monkeypatch):
    db, conn, gate, pk = seeded
    caps = {**modemix.load_caps(), "max_calls_per_run": 2}
    monkeypatch.setattr(modemix, "load_caps", lambda: caps)
    loc = {pk: tuple(conn.execute("SELECT lat, lon FROM places WHERE place_key = ?", (pk,)).fetchone())}
    res = modemix.route_items(conn, modemix.plan(conn, [pk]), loc)
    assert len(gate.calls) == 2 and res["requests"] == 2 and "cap of 2" in res["error"]


def test_refusal_up_front(seeded):
    db, conn, gate, pk = seeded
    assert modemix.refusal(4, conn, {"key": True, "left": 3, "cap": 40}).startswith("4 requests is more than the gate")
    assert "max_calls_per_run" in modemix.refusal(61, conn, {"key": True, "left": 400, "cap": 400})
    assert "no key" in modemix.refusal(1, conn, {"key": False, "left": 0})
    assert modemix.refusal(4, conn, {"key": True, "left": 4, "cap": 40}) is None


def test_modemix_trips_never_reach_goals_or_knn(seeded):
    db, conn, gate, pk = seeded
    before = best_trips(conn)[pk]
    loc = {pk: tuple(conn.execute("SELECT lat, lon FROM places WHERE place_key = ?", (pk,)).fetchone())}
    modemix.route_items(conn, modemix.plan(conn, [pk]), loc)
    after = best_trips(conn)[pk]
    assert after == before and all(t["provider"] != "modemix" for t in after.values())


def test_settings_drop_modemix_env(monkeypatch):
    from aptfinder import settings

    monkeypatch.setenv("MODEMIX_API", "x")
    monkeypatch.setenv("modemix_other", "y")
    importlib.reload(settings)
    assert not [k for k in os.environ if k.upper().startswith("MODEMIX")]


def test_web_drawer_dry_run_and_typed_run(seeded):
    db, conn, gate, pk = seeded
    c = TestClient(create_app(db))
    assert c.get("/api/meta").json()["modemix"] is True
    assert c.get(f"/api/places/{pk}").json()["modemix"] == {}
    r = c.post(f"/api/modemix/place/{pk}").json()
    assert r["requests"] == 4 and r["trips"][f"{REN}|bike_train_bike"]["minutes"] == 31.0
    assert c.get(f"/api/places/{pk}").json()["modemix"][f"{DPA}|transit"]["summary"].startswith("walk 6m")
    assert c.post(f"/api/modemix/place/{pk}").json()["requests"] == 0  # nothing asked twice
    d = c.post("/api/modemix/dry_run", json={"scope": "zone"}).json()
    assert len(gate.calls) == 4 and d["refusal"] is None  # a dry run sends nothing
    n = d["requests"]
    assert n > 0 and d["cost_usd"] == round(n * 0.005, 3) and d["gate"]["left"] == 40
    assert c.post("/api/modemix/run", json={"scope": "zone", "confirm_requests": n + 1}).status_code == 400
    gate.left = n - 1  # bigger than the gate's remaining budget: refused whole, before anything is sent
    bad = c.post("/api/modemix/run", json={"scope": "zone", "confirm_requests": n})
    assert bad.status_code == 400 and "remaining budget" in bad.json()["detail"] and len(gate.calls) == 4
    gate.left = 40
    assert c.post("/api/modemix/run", json={"scope": "zone", "confirm_requests": n}).status_code == 200
    for _ in range(200):
        s = c.get("/api/compute/status").json()
        if s["state"] != "running":
            break
        time.sleep(0.05)
    assert s["state"] == "done" and s["spec"]["provider"] == "modemix" and s["result"]["api_calls"] == n, s
    assert len(gate.calls) == 4 + n
    log = c.get("/api/compute/log").json()[0]
    assert log["source"] == "modemix" and log["params"]["from"] == "dashboard" and log["counts"]["api_calls"] == n
    assert c.post("/api/modemix/dry_run", json={"scope": "zone"}).json()["requests"] == 0


def test_gate_command_prefers_installed_script_beside_program(tmp_path, monkeypatch):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    prog = bindir / ".aptf-web-wrapped"
    prog.write_text("")
    monkeypatch.setattr(modemix.sys, "argv", [str(prog)])
    monkeypatch.setattr(modemix.shutil, "which", lambda name: None)
    assert modemix.gate_command() == [modemix.sys.executable, "-m", "modemix_gate"]  # no script: the dev fallback
    script = bindir / "aptf-modemix-gate"
    script.write_text("#!/bin/sh\n")
    script.chmod(0o755)
    assert modemix.gate_command() == [str(script.resolve())]


def test_gate_without_json_names_stderr_and_did_not_run(seeded, monkeypatch):
    conn = seeded[1]
    import subprocess as sp
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"], seen["env"] = cmd, kw["env"]
        return sp.CompletedProcess(cmd, 1, stdout="", stderr="Traceback ...\nModuleNotFoundError: No module named modemix_gate\n")

    monkeypatch.setattr(modemix.subprocess, "run", fake_run)
    monkeypatch.setattr(modemix, "call_gate", REAL_CALL_GATE)
    monkeypatch.setenv("MODEMIX_API", "secret")
    with pytest.raises(modemix.ModemixError) as e:
        modemix.call_gate(["status", "--json"])
    assert "exit 1" in str(e.value) and "No module named modemix_gate" in str(e.value)
    assert not any(k.upper().startswith("MODEMIX") for k in seen["env"])
    st = modemix.gate_status()
    assert st["ran"] is False and st["key"] is False
    msg = modemix.refusal(1, conn, st)
    assert msg.startswith("the ModeMix gate did not run:") and "no key" not in msg
    assert "no key" in modemix.refusal(1, conn, {"used": 0, "cap": 40, "left": 40, "key": False})
