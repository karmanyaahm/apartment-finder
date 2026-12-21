"""Craigslist's one-circle sweep (2026-12-20), the partial refresh's skips, and a clean stop on a guard refusal."""

from __future__ import annotations

import pytest

from aptfinder.config import load_areas
from aptfinder.intake import ADAPTERS, apify, base, lease
from aptfinder.intake.apify import ActorRun, SpendRefused
from aptfinder.intake.base import coverage, load_sources, run_source
from aptfinder.intake.partial import area_of_address, skipped_areas

CFG = {"actor": "solidcode/craigslist-scraper", "radius_miles": 1.5, "max_results": 50, "max_usd_per_run": 6.0,
       "sweep": [{"id": "small", "lat": 37.4118, "lon": -122.1826, "miles": 8},
                 {"id": "big", "lat": 37.4226, "lon": -122.1297, "miles": 12}]}


def zips():
    return [a for a in load_areas() if a.kind == "zip"]


def test_example_config_circles_hold_their_zips():
    cfg = load_sources()["craigslist"]
    kept = [a for a in zips() if not a.partial_skip]
    assert len(kept) == 15 and len(zips()) == 22
    assert lease.craigslist_circle(cfg, kept)["id"] == "rwc_mv"  # the partial refresh: Redwood City to Mountain View
    assert lease.craigslist_circle(cfg, zips())["id"] == "rwc_santa_clara"  # every ZIP
    url = lease.craigslist_input(cfg, kept)["startUrls"][0]["url"]
    assert url == "https://sfbay.craigslist.org/search/apa?lat=37.4118&lon=-122.1826&search_distance=8"


def test_no_circle_holds_is_refused():
    cfg = {**CFG, "sweep": [{"id": "tiny", "lat": 37.39, "lon": -122.08, "miles": 2}]}
    with pytest.raises(ValueError, match="no sweep circle"):
        lease.craigslist_input(cfg, zips())


def test_rows_go_to_the_nearest_zip_of_the_run():
    ids = ["94301", "94041"]
    assert lease.craigslist_area({"latitude": 37.4487, "longitude": -122.157}, ids) == "94301"  # downtown Palo Alto
    assert lease.craigslist_area({"latitude": 37.39, "longitude": -122.08}, ids) == "94041"
    assert lease.craigslist_area({"latitude": 37.39, "longitude": -122.08}, ["94301"]) == "94301"  # no radius test
    assert lease.craigslist_area({}, ids) is None


def item(pid, la=37.4487, lo=-122.157):
    return {"postId": pid, "url": f"https://x/{pid}", "latitude": la, "longitude": lo, "priceUsd": 3000,
            "attributes": {"bedrooms": "1"}, "title": "t"}


@pytest.fixture
def cl(monkeypatch, tmp_path):
    plan = {"status": "SUCCEEDED", "usd": 0.5}
    calls = []

    def run_actor(actor, run_input, *, max_items, max_charge_usd, timeout_s=900, memory_mb=None, **kw):
        calls.append({"input": run_input, "max_items": max_items, "cap": max_charge_usd, "timeout": timeout_s})
        if plan.get("refuse"):
            raise SpendRefused("Apify credit left $0.10 minus reserve $0.30 leaves $-0.20; no run started")
        its = plan["items"]
        return ActorRun(actor, "r1", plan["status"], list(its), plan["usd"], {"apify-default-dataset-item": len(its)},
                        "u", usage_usd=plan["usd"])

    monkeypatch.setattr(apify, "run_actor", run_actor)
    monkeypatch.setattr(base, "event_cost", lambda actor, ev: 0.0)
    monkeypatch.setattr(base, "account_remaining_usd", lambda: 20.0)
    monkeypatch.setattr(base, "load_sources", lambda: {"spend": {"max_usd_per_run": 1.0, "reserve_usd": 0.3},
                                                       "craigslist": CFG})
    monkeypatch.setattr(base.settings, "RAW_DIR", tmp_path / "raw")
    return calls, plan


def test_sweep_is_one_run_deduped_and_credits_every_zip(conn, cl):
    calls, plan = cl
    plan["items"] = [item(1), item(1), item(2, 37.39, -122.08)]  # the actor repeats a posting: stored once
    ps = [a for a in zips() if a.id in ("94301", "94041")]
    res = run_source(conn, ADAPTERS["craigslist"], ps)
    assert len(calls) == 1 and calls[0]["cap"] == 6.0 and calls[0]["timeout"] == 3600  # the source's own cap
    assert calls[0]["input"]["maxResults"] == 50
    assert res.counts["observations"] == 2
    assert res.counts["areas"]["94301"] == {"items": 1, "state": "complete", "cost_usd": 0.25}
    assert res.counts["areas"]["94041"]["state"] == "complete"
    tags = dict(conn.execute("SELECT source_id, json_extract(data, '$.extra.area') FROM observations").fetchall())
    assert tags == {"1": "94301", "2": "94041"}


@pytest.mark.parametrize("why", ["max_results", "charge_cap", "lagging_charge", "aborted"])
def test_cut_short_sweep_credits_no_zip(conn, cl, why, monkeypatch):
    calls, plan = cl
    plan["items"] = [item(i) for i in range(50 if why == "max_results" else 3)]
    if why == "charge_cap":
        plan["usd"] = 5.9
    if why == "lagging_charge":  # SUCCEEDED, under max_results, usage not yet posted, but the rows used the cap
        plan["items"] = [item(i) for i in range(45)]
        plan["usd"] = 0.01
        monkeypatch.setitem(CFG, "max_usd_per_run", 0.08)
    if why == "aborted":
        plan["status"] = "ABORTED"
    ps = [a for a in zips() if a.id == "94301"]
    res = run_source(conn, ADAPTERS["craigslist"], ps)
    assert res.counts["areas"]["94301"]["state"] == "partial"
    assert not any(v["state"] in ("complete", "empty") for k, v in coverage(conn).items() if k[0] == "craigslist")


def test_guard_refusal_stops_cleanly(conn, cl):
    calls, plan = cl
    plan["refuse"] = True
    res = run_source(conn, ADAPTERS["craigslist"], [a for a in zips() if a.id == "94301"])
    assert res.status == "error" and res.counts["observations"] == 0
    assert res.counts["areas"]["94301"]["state"] == "not_reached"
    assert any("no run started" in w for w in res.warnings)
    assert conn.execute("SELECT status FROM runs WHERE id = ?", (res.run_id,)).fetchone()[0] == "error"


def test_partial_skips_from_config():
    sk = skipped_areas()
    assert set(sk) == {"94070", "94085", "94086", "94087", "95051", "95054", "95089", "Sunnyvale", "Santa Clara",
                       "sunnyvale", "lawrence"}
    assert all("Redwood City to Mountain View" in v for v in sk.values())
    areas = load_areas()
    assert area_of_address("1 Main St, Sunnyvale, CA 94086", areas).id in ("94086", "Sunnyvale")
    assert area_of_address("100 Aspen Way, Mountain View, CA 94040", areas) is None
    assert area_of_address("5 Elm St, San Carlos, CA 94070", areas).id == "94070"
    assert area_of_address("1 Main St, Redwood City, CA 94063", areas) is None  # 94070's OSM label is Redwood City


def test_cli_partial_leaves_marked_areas_out(conn, tmp_path, capsys, monkeypatch):
    from aptfinder.intake import cli

    db = tmp_path / "t.db"
    cli.main(["--db", str(db), "run", "zillow", "--partial", "--dry-run", "--reload"])
    out = capsys.readouterr().out
    line = next(ln for ln in out.splitlines() if ln.startswith("zillow: 15 areas"))
    assert "94086" not in line and "94070" not in line and "94301" in line
    assert "--partial leaves out 7" in out


def test_partial_refused_when_no_area_is_marked(tmp_path, monkeypatch):
    from aptfinder.intake import cli, partial

    monkeypatch.setattr(partial, "skipped_areas", lambda *a, **k: {})
    with pytest.raises(SystemExit, match="no area carries partial_skip"):
        cli.main(["--db", str(tmp_path / "t.db"), "run", "zillow", "--partial", "--dry-run"])
