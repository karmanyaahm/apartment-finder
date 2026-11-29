"""The ModeMix gate (src/modemix_gate): ledger, cap, no retries, no secrets out. Never the network: a fake transport."""

from __future__ import annotations

import json
import re
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest

from modemix_gate import gate as G

ROOT = Path(__file__).resolve().parents[1]
KEY = "sk-test-SECRET-0123456789"


def req(**kw):
    return {"origin": [37.44, -122.16], "destination": [37.4419, -122.1430], "mode": "transit",
            "depart_at": int(time.time()) + 3600, **kw}


OK_BODY = {"routes": [
    {"duration_seconds": 1800, "distance_meters": 9000, "transfers": 0, "departure": 1, "arrival": 2, "fare": None,
     "legs": [{"type": "walk", "duration_seconds": 360, "distance_meters": 400},
              {"type": "transit", "vehicle": "rail", "line": {"name": "Caltrain Local"}, "duration_seconds": 1320,
               "distance_meters": 8500},
              {"type": "walk", "duration_seconds": 120, "distance_meters": 100}]},
    {"duration_seconds": 2400, "distance_meters": 9500, "transfers": 1, "legs": []}],
    "no_route_reason": None}


def make(tmp_path, handler, cap=5, key=KEY):
    (tmp_path / "cap").write_text(f"{cap}\n")
    kp = tmp_path / ".env"
    kp.write_text("APTF_OTHER=1\n" + (f"MODEMIX_API={key}\n" if key is not None else ""))
    calls = []

    def h(request):
        calls.append(request)
        return handler(request)

    g = G.Gate(tmp_path / "ledger.sqlite", tmp_path / "cap", kp, transport=httpx.MockTransport(h))
    return g, calls


def test_builds_the_body_itself_and_sends_once(tmp_path):
    g, calls = make(tmp_path, lambda r: httpx.Response(200, json=OK_BODY))
    out = g.route(req(mode="bike_train_bike"))
    assert out["ok"] and out["used"] == 1 and out["cap"] == 5 and len(calls) == 1
    sent = json.loads(calls[0].content)
    assert sent["mode"] == "bike" and sent["transit"] is True
    assert sent["origin"] == {"latitude": 37.44, "longitude": -122.16} and "depart_at" in sent
    assert calls[0].headers["x-api-key"] == KEY
    assert out["routes"][0]["legs"][1] == {"type": "transit", "vehicle": "rail", "line": "Caltrain Local",
                                          "duration_seconds": 1320, "distance_meters": 8500}
    assert g.used() == 1 and g.status()["recent"][0]["http_status"] == 200


def test_refuses_at_cap_without_sending(tmp_path):
    g, calls = make(tmp_path, lambda r: httpx.Response(200, json=OK_BODY), cap=2)
    g.route(req())
    g.route(req())
    with pytest.raises(G.GateError) as e:
        g.route(req())
    assert e.value.code == "at_cap" and len(calls) == 2 and g.used() == 2


def test_zero_or_missing_cap_refuses(tmp_path):
    g, calls = make(tmp_path, lambda r: httpx.Response(200, json=OK_BODY), cap=0)
    with pytest.raises(G.GateError):
        g.route(req())
    (tmp_path / "cap").unlink()
    with pytest.raises(G.GateError) as e:
        g.route(req())
    assert e.value.code == "no_cap" and not calls


@pytest.mark.parametrize("respond", [
    lambda r: httpx.Response(401, json={"detail": "invalid key"}),
    lambda r: httpx.Response(429, json={"detail": "slow down"}),
    lambda r: httpx.Response(503, text="<html>down</html>"),
    lambda r: httpx.Response(422, json={"detail": [{"loc": ["body"], "msg": "bad"}]}),
])
def test_every_error_counts_once_and_is_not_retried(tmp_path, respond):
    g, calls = make(tmp_path, respond)
    out = g.route(req())
    assert not out["ok"] and len(calls) == 1 and g.used() == 1
    assert f"HTTP {out['http_status']}" in out["error"]


def test_error_detail_passes_through(tmp_path):
    g, _ = make(tmp_path, lambda r: httpx.Response(400, json={"detail": "origin outside service area"}))
    out = g.route(req())
    assert out["http_status"] == 400 and "origin outside service area" in out["error"]


@pytest.mark.parametrize("exc", [httpx.ReadTimeout, httpx.ConnectError])
def test_timeouts_and_network_errors_count(tmp_path, exc):
    def boom(r):
        raise exc(f"failed talking to {G._URL} with {KEY}", request=r)

    g, calls = make(tmp_path, boom)
    out = g.route(req())
    assert not out["ok"] and len(calls) == 1 and g.used() == 1
    assert KEY not in json.dumps(out) and "modemix.io" not in json.dumps(out)


def test_output_never_contains_key_or_url(tmp_path):
    g, _ = make(tmp_path, lambda r: httpx.Response(403, json={"detail": f"key {KEY} at {G._URL} refused"}))
    out = json.dumps(g.route(req()))
    assert KEY not in out and "modemix.io" not in out and "x-api-key" not in out
    (tmp_path / "b").mkdir()
    g2, _ = make(tmp_path / "b",
                 lambda r: httpx.Response(200, json={**OK_BODY, "no_route_reason": KEY}))
    assert KEY not in json.dumps(g2.route(req()))
    assert KEY not in json.dumps(g2.status())


def test_no_route_is_a_result(tmp_path):
    g, _ = make(tmp_path, lambda r: httpx.Response(200, json={"routes": [], "no_route_reason": "outside_coverage"}))
    out = g.route(req())
    assert out["ok"] and out["routes"] == [] and out["no_route_reason"] == "outside_coverage"
    assert g.status()["recent"][0]["no_route_reason"] == "outside_coverage"


@pytest.mark.parametrize("bad", [
    {"mode": "walk"}, {"mode": "drive"}, {"origin": [91, 0]}, {"origin": "37,-122"}, {"depart_at": 5},
    {"depart_at": int(time.time()) + 30 * 86400}, {"url": "https://example.com"}, {"max_results": 6},
])
def test_bad_requests_are_refused_before_a_slot(tmp_path, bad):
    g, calls = make(tmp_path, lambda r: httpx.Response(200, json=OK_BODY))
    with pytest.raises(G.GateError) as e:
        g.route(req(**bad))
    assert e.value.code == "bad_request" and not calls and g.used() == 0


def test_no_key_refuses_before_a_slot(tmp_path):
    g, calls = make(tmp_path, lambda r: httpx.Response(200, json=OK_BODY), key=None)
    with pytest.raises(G.GateError) as e:
        g.route(req())
    assert e.value.code == "no_key" and "MODEMIX_API not set in .env" in e.value.message
    assert not calls and g.used() == 0
    (tmp_path / ".env").unlink()  # a worktree without .env
    with pytest.raises(G.GateError) as e:
        g.route(req())
    assert e.value.code == "no_key" and "MODEMIX_API not set in .env" in e.value.message and g.used() == 0


def test_key_is_only_the_one_env_line(tmp_path, monkeypatch):
    p = tmp_path / ".env"
    p.write_text("# c\nAPIFY_TOKEN=a\nMODEMIX_API_OLD=no\nexport MODEMIX_API = \"k1\"\n")
    monkeypatch.delenv("MODEMIX_API", raising=False)
    monkeypatch.delenv("MODEMIX_API_OLD", raising=False)
    assert G.read_key(p) == "k1"
    assert "MODEMIX_API" not in os.environ and "MODEMIX_API_OLD" not in os.environ  # read, never loaded
    p.write_text("MODEMIX_API=\n")
    with pytest.raises(G.GateError):
        G.read_key(p)


def test_lock_holds_the_cap_under_concurrency(tmp_path):
    g, calls = make(tmp_path, lambda r: (time.sleep(0.01), httpx.Response(200, json=OK_BODY))[1], cap=4)
    errors = []

    def one():
        try:
            g.route(req())
        except G.GateError as e:
            errors.append(e.code)

    ts = [threading.Thread(target=one) for _ in range(12)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(calls) == 4 and g.used() == 4 and errors == ["at_cap"] * 8


def test_real_transport_refuses_overrides_and_pytest(tmp_path):
    with pytest.raises(G.GateError):
        G.Gate(ledger_path=tmp_path / "l.sqlite")  # real key + URL never with another ledger
    with pytest.raises(G.GateError) as e:
        G.Gate()  # PYTEST_CURRENT_TEST is set
    assert "pytest" in e.value.message
    fake = httpx.MockTransport(lambda r: httpx.Response(200, json=OK_BODY))
    with pytest.raises(G.GateError):
        G.Gate(G.DEFAULT_LEDGER, tmp_path / "cap", tmp_path / ".env", transport=fake)  # a fake never on the real ledger


def test_subprocess_refuses_under_pytest():
    before = G.real_status()["used"]
    p = subprocess.run([sys.executable, "-m", "modemix_gate", "route"], input=json.dumps(req()), text=True,
                       capture_output=True, env={**os.environ, "PYTEST_CURRENT_TEST": "x"}, timeout=60)
    assert p.returncode == 1 and json.loads(p.stdout)["refused"] == "refused"
    assert G.real_status()["used"] == before
    p = subprocess.run([sys.executable, "-m", "modemix_gate", "route", "--ledger", "/tmp/x"], capture_output=True,
                       text=True, timeout=60)
    assert p.returncode == 64  # no flags at all


def test_app_never_knows_the_url_or_key():
    """The app knows only the gate's module name; the gate is never imported by the app, nor the app by the gate."""
    banned = ["modemix.io", "MODEMIX_API", "aptf-modemix/key", "aptf-modemix\", \"key", "x-api-key",
              "import modemix_gate", "from modemix_gate"]
    for f in (ROOT / "src" / "aptfinder").rglob("*"):
        if f.is_file() and f.suffix in (".py", ".js", ".html", ".toml", ".css"):
            text = f.read_text(errors="ignore")
            for b in banned:
                assert b not in text, f"{b} in {f}"
    for f in (ROOT / "src" / "modemix_gate").rglob("*.py"):
        assert not re.search(r"^\s*(import|from)\s+(aptfinder|\.\.)", f.read_text(), re.M), f
