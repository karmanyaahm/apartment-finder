from aptfinder.intake.render import check_plans

PAGE = ("Park Place | 851 Church Street, Mountain View, CA 94041 | Floor Plans\nNorth 2CR\n2 Beds - 2 Baths\n"
        "965 sq. ft.\n** Utilities Included\nStarting at $6,145\nAvailable Now\nSouth 1AR\n1 Bed - 1 Bath\n745 sq. ft.\n"
        "Starting at $4,500\nAvailable Dec 6\nThe Dean | Starting at $4,073 | Beds : Studio - 3")


def test_plans_are_kept_only_with_what_the_page_states():
    got = check_plans([
        {"name": "North 2CR", "beds": 2, "baths": 2, "sqft": 965, "price": 6145, "available": "Available Now"},
        {"name": "South 1AR", "beds": 1, "baths": 1, "sqft": 745, "price": 4600, "available": "Available Dec 6"},
        {"name": "North 3A", "beds": 3, "baths": 2, "sqft": 1100, "price": 7000},  # not on the page
    ], PAGE)
    assert [p["name"] for p in got] == ["North 2CR", "South 1AR"]
    assert got[0] == {"name": "North 2CR", "beds": 2.0, "baths": 2.0, "sqft": 965.0, "price": 6145.0,
                      "available": "Available Now"}
    assert "price" not in got[1] and got[1]["sqft"] == 745.0  # $4,600 is not on the page: dropped


# ---------------------------------------------------------------- outcomes, failure vs not (classification)
from aptfinder.intake.apify import classify_failure, failed_requests, log_errors, same_url  # noqa: E402
from aptfinder.intake.render import (MAX_UNIT_PAGES, PAGE_FUNCTION, last_outcomes, select, site_outcome,  # noqa: E402
                                     site_text)

ERROR_ITEM = {"#error": True, "#debug": {"requestId": "x", "url": "https://blocked.example/", "method": "GET",
                                         "retryCount": 2, "statusCode": 403,
                                         "errorMessages": ["Request blocked - received 403 status code.\n  at ..."]}}


def test_failure_classification():
    assert classify_failure(403, []) == "blocked" and classify_failure(429, []) == "blocked"
    assert classify_failure(None, ["Request blocked - received 403 status code."]) == "blocked"
    assert classify_failure(None, ["page.goto: Timeout 120000ms exceeded."]) == "timeout"
    assert classify_failure(None, ["pageFunction timed out after 240 seconds"]) == "timeout"
    assert classify_failure(None, ["page.goto: net::ERR_TIMED_OUT at https://sevensmv.com/"]) == "timeout"  # real, 11-24
    assert classify_failure(None, ["net::ERR_NAME_NOT_RESOLVED"]) == "error"
    assert failed_requests([ERROR_ITEM, {"site": "a", "text": "x"}]) == [
        {"url": "https://blocked.example/", "status": 403, "messages": ["Request blocked - received 403 status code."]}]
    assert same_url("http://www.Sevensmv.com/", "https://sevensmv.com") and not same_url("https://a.com/x", "https://a.com/y")


def test_log_lines_name_the_failure_of_a_url():
    log = ("2026-11-24T10:00:01.000Z INFO  PlaywrightCrawler: Starting the crawler.\n"
           "2026-11-24T10:00:09.000Z WARN  PlaywrightCrawler: Reclaiming failed request back to the list or queue. "
           "Request blocked - received 429 status code. {\"id\":\"a\",\"url\":\"https://essex.example/montclaire\","
           "\"retryCount\":1}\n"
           "2026-11-24T10:00:30.000Z ERROR PlaywrightCrawler: Request failed and reached maximum retries. "
           "page.goto: Timeout 120000ms exceeded. {\"id\":\"b\",\"url\":\"https://slow.example/\",\"retryCount\":2}\n")
    status, msgs = log_errors(log, "https://essex.example/montclaire/")
    assert status == 429 and len(msgs) == 1 and classify_failure(status, msgs) == "blocked"
    status, msgs = log_errors(log, "https://slow.example")
    assert status is None and classify_failure(status, msgs) == "timeout"
    assert log_errors(log, "https://fine.example/") == (None, [])


def test_site_outcome_failure_vs_not():
    text = "Plan A1 1 bed 700 sq ft $3,000 " * 20
    ok = site_outcome("https://a.example/", [{"site": "a", "kind": "start", "status": 200, "text": text}], [], None)
    assert ok["outcome"] == "read"
    empty = site_outcome("https://a.example/", [{"site": "a", "kind": "start", "status": 200, "text": "Loading"}],
                         [], None)
    assert empty["outcome"] == "empty" and empty["error"] == "7 characters of text"
    blocked = site_outcome("https://blocked.example", [], failed_requests([ERROR_ITEM]), None)
    assert blocked == {"outcome": "blocked", "http_status": 403, "error": "Request blocked - received 403 status code."}
    log = "ERROR PlaywrightCrawler: Request failed. page.goto: Timeout 120000ms exceeded. {\"url\":\"https://t.example/\"}"
    assert site_outcome("https://t.example/", [], [], log)["outcome"] == "timeout"
    assert site_outcome("https://n.example/", [], [], "")["outcome"] == "not_returned"


def test_site_text_puts_unit_pages_in_with_their_own_budget():
    pages = [{"kind": "units", "url": f"https://a.example/plan/{i}", "text": f"Unit {i}0{i} $4,{i}00"} for i in range(7)]
    pages += [{"kind": "start", "url": "https://a.example/", "text": "S" * 50000},
              {"kind": "floorplans", "url": "https://a.example/floorplans", "text": "Plan B2"}]
    t = site_text(pages)
    assert t.index("[page https://a.example/]") < t.index("floorplans") < t.index("/plan/0")
    assert t.count("[page ") == 2 + MAX_UNIT_PAGES and "Unit 404 $4,400" in t and "/plan/6" not in t
    assert "S" * 12001 not in t  # the start page is cut to its budget


def test_page_function_follows_plan_unit_links_within_scope_and_never_actions():
    assert "const MAX_UNITS = 5;" in PAGE_FUNCTION and "__MAX_UNIT_PAGES__" not in PAGE_FUNCTION
    assert "kind: 'units', scope" in PAGE_FUNCTION and "NEVER.test(h.slice(scope.length))" in PAGE_FUNCTION
    import re
    units = re.compile(r"^(view|see|show)\s+(available\s+)?(apartments|units|homes)\b|^available\s+(units|apartments)\b"
                       r"|^view\s+availability$", re.I)
    assert units.pattern.replace("\\\\", "\\") in PAGE_FUNCTION.replace("\\\\", "\\")
    for t in ("VIEW APARTMENTS", "View units", "Available units", "View available units"):
        assert units.search(t), t
    for t in ("Apply now", "Schedule a tour", "View all floor plans"):
        assert not units.search(t), t


def _render_run(conn, areas, started="2026-11-24T10:00:00+00:00"):
    import json

    conn.execute("INSERT INTO runs (started_at, finished_at, component, source, params, counts, status) "
                 "VALUES (?, ?, 'intake', 'direct', ?, ?, 'ok')",
                 (started, started, json.dumps({"render": True, "areas": list(areas)}), json.dumps({"areas": areas})))


def test_retry_selection(conn):
    _render_run(conn, {"old#render": {"state": "complete", "items": 3}, "b#render": {"state": "failed"}},
                "2026-11-01T10:00:00+00:00")
    _render_run(conn, {"b#render": {"state": "failed", "outcome": "blocked", "http_status": 403},
                       "ok#render": {"state": "complete", "outcome": "ok", "items": 4},
                       "np#render": {"state": "empty", "outcome": "no_plans"},
                       "t#render": {"state": "failed", "outcome": "timeout"}},
                "2099-01-01T00:00:00+00:00")
    last = last_outcomes(conn)
    assert last["old"]["outcome"] == "ok" and last["b"]["outcome"] == "blocked" and last["b"]["http_status"] == 403
    got = select(["ok", "never", "old", "np", "b", "t"], last)
    assert [s for s, _ in got] == ["b", "t", "never", "old"]  # failures first, then never, then stale
    assert got[0][1].startswith("retry: blocked (HTTP 403)") and "will retry" in got[0][1]
    assert [s for s, _ in select(["ok", "never", "b", "t"], last, retry_failed=True)] == ["b", "t"]


def test_a_failed_render_retires_nothing(conn):
    """Only ok (state complete) and no_plans (state empty) prove a plan is gone; a failure proves nothing."""
    from aptfinder.store import append_observation, finish_run, start_run

    r1 = start_run(conn, "intake", "direct", {"render": True, "areas": ["s#render"], "scope": "partial"})
    append_observation(conn, r1, "direct", "s:r:a1", {"beds": 1, "extra": {"area": "s#render", "platform": "render"}},
                       price=3000, price_basis="month")
    finish_run(conn, r1, "ok", {"areas": {"s#render": {"state": "complete", "outcome": "ok", "items": 1}}})
    r2 = start_run(conn, "intake", "direct", {"render": True, "areas": ["s#render"], "scope": "partial"})
    finish_run(conn, r2, "ok", {"areas": {"s#render": {"state": "failed", "outcome": "blocked", "items": 0}}})
    assert conn.execute("SELECT active FROM listings").fetchone()[0] == 1
    r3 = start_run(conn, "intake", "direct", {"render": True, "areas": ["s#render"], "scope": "partial"})
    finish_run(conn, r3, "ok", {"areas": {"s#render": {"state": "empty", "outcome": "no_plans", "items": 0}}})
    assert conn.execute("SELECT active FROM listings").fetchone()[0] == 0


# ---------------------------------------------------------------- discovered sites: not fetched is not rejected
def test_a_page_not_fetched_is_retried_only_a_missing_address_rejects(tmp_path, monkeypatch):
    from aptfinder import settings
    from aptfinder.config import check_outcome, load_sites
    from aptfinder.intake.discover import retryable, unfetched

    d = tmp_path / "cfg"
    d.mkdir()
    found = "".join(f'[[found]]\nid = "{i}"\nurl = "https://{i}.example/"\nplace_key = "p_{i}"\n\n'
                    for i in ("old403", "blocked", "noaddr", "again"))
    checks = ('[[check]]\nid = "old403"\nok = false\nreason = "page not fetched"\n\n'  # written before outcomes
              '[[check]]\nid = "blocked"\nok = false\noutcome = "blocked"\nhttp_status = 403\n'
              'reason = "page not fetched: blocked (HTTP 403)"\n\n'
              '[[check]]\nid = "noaddr"\nok = false\nreason = "page does not show the street address"\n\n'
              '[[check]]\nid = "again"\nok = false\nreason = "page not fetched"\n\n'
              '[[check]]\nid = "again"\nok = true\noutcome = "ok"\nreason = "address shown; rows: 2"\n')
    (d / "discovered_sites.toml").write_text(found + checks)
    monkeypatch.setattr(settings, "CONFIG_DIR", d)
    assert set(load_sites()) == {"old403", "blocked", "again"}  # only the missing address drops a site
    assert check_outcome({"ok": False, "reason": "page has no text"}) == "empty"
    assert retryable() == ["old403", "blocked"]  # the latest check of 'again' is ok
    assert unfetched("https://x.example/", "")["outcome"] == "not_fetched"
    log = 'WARN CheerioCrawler: Request blocked - received 403 status code. {"url":"https://x.example/"}'
    assert unfetched("https://x.example", log) | {"error": None} == {
        "outcome": "blocked", "http_status": 403, "error": None, "reason": "page not fetched: blocked (HTTP 403)"}


def test_render_plans_get_a_drawing_only_from_the_page_images():
    from aptfinder.intake.render import page_drawings
    from aptfinder.plans import match_drawing

    pages = [{"url": "https://www.sofiaaptliving.com/", "images": [
        {"src": "https://cdn.prod.website-files.com/6a91/6b04_imgi_7_clara-770(2).png", "alt": "1x1-770",
         "cls": "floor-plan-image"},
        {"src": "https://cdn.prod.website-files.com/6a91/6b04_imgi_6_daniela(4).png", "alt": "1x1-763",
         "cls": "floor-plan-image"},
        {"src": "https://cdn.prod.website-files.com/6a91/kitchen.jpg", "alt": "1x1-770 kitchen", "cls": "gallery"}]},
        {"url": "https://www.sofiaaptliving.com/floorplans", "text": "old raw file: no images"}]
    d = page_drawings(pages)
    assert match_drawing("1x1-770", d) == "https://cdn.prod.website-files.com/6a91/6b04_imgi_7_clara-770(2).png"
    assert "https://cdn.prod.website-files.com/6a91/kitchen.jpg" not in d.values()  # a room photo, not a drawing
    assert "images" in PAGE_FUNCTION and "alt" in PAGE_FUNCTION


# ---------------------------------------------------------------- a long render is not cut by a fixed deadline
def test_render_deadline_scales_with_sites_and_apify_gets_it(monkeypatch):
    from aptfinder.intake import apify
    from aptfinder.intake.render import run_timeout, site_outcome

    assert run_timeout(4) == 900 and run_timeout(10) == 900 and run_timeout(20) == 900 and run_timeout(53) == 45 * 53 and run_timeout(125) == 45 * 125
    sent = {}

    class C:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def post(self, path, json=None, params=None):
            sent.update(params or {})
            r = type("R", (), {"status_code": 201, "headers": {}})()
            r.json = lambda: {"data": {"id": "x", "status": "SUCCEEDED", "defaultDatasetId": "d"}}
            return r

    monkeypatch.setattr(apify, "guard", lambda usd: usd)
    monkeypatch.setattr(apify, "_client", C)
    monkeypatch.setattr(apify, "_get_json", lambda c, path, **k: [])
    apify.run_actor("a/b", {}, max_items=1, max_charge_usd=0.5, timeout_s=run_timeout(53))
    assert sent["timeout"] == 45 * 53 + 120  # Apify's own limit past ours: its 3600 s default would cut first
    # a site the stopped run never reached is retried, and says why
    o = site_outcome("https://a.example/", [], [], "", run_status="ABORTED")
    assert o["outcome"] == "not_returned" and "ABORTED" in o["error"]
    assert "no item" in site_outcome("https://a.example/", [], [], "")["error"]


# ---------------------------------------------------------------- batches of sites, actor runs in parallel
import json  # noqa: E402


def _batch_setup(conn, monkeypatch, tmp_path, n_sites, run_actor):
    from aptfinder import settings
    from aptfinder.intake import render

    sites = {f"s{k}": {"url": f"https://s{k}.example/", "name": f"S{k}"} for k in range(n_sites)}
    monkeypatch.setattr(render, "load_sites", lambda **k: sites)
    monkeypatch.setattr(render, "precheck_many", lambda urls: {sid: {"outcome": "proceed"} for sid in urls})
    monkeypatch.setattr(render, "load_sources", lambda: {"spend": {"reserve_usd": 0.3}})
    monkeypatch.setattr(render, "spend_room", lambda sources, cap: (cap, None))
    monkeypatch.setattr("aptfinder.intake.apify.run_actor", run_actor)
    monkeypatch.setattr(render, "ask", lambda name, text, model, cap: (
        [{"name": "Plan A", "beds": 1, "sqft": 700, "price": 3000}], None, 0.001, None))
    monkeypatch.setattr(render, "_site_address", lambda conn, sid, s: (f"1 {sid} St, Palo Alto", None))
    monkeypatch.setattr(render.identity, "run", lambda conn: {})
    monkeypatch.setattr(render, "settle", lambda recs: round(sum(r["usd"] or 0 for r in recs), 4))  # no Apify call
    monkeypatch.setattr(settings, "RAW_DIR", tmp_path / "raw")
    return render, sites


def _items(run_input):
    return [{"site": u["userData"]["site"], "kind": "start", "status": 200, "url": u["url"],
             "text": "Plan A 1 bed 700 sqft $3,000 per month. " * 10} for u in run_input["startUrls"]]


def test_render_batches_run_at_once_under_a_cap_split_up_front(conn, monkeypatch, tmp_path):
    import threading
    import time

    from aptfinder.intake.apify import ActorRun

    state = {"now": 0, "peak": 0, "caps": [], "timeouts": [], "memory": set(), "sizes": []}
    lock = threading.Lock()

    def run_actor(actor, run_input, *, max_items, max_charge_usd, timeout_s, memory_mb, **kw):
        with lock:
            state["now"] += 1
            state["peak"] = max(state["peak"], state["now"])
            state["caps"].append(max_charge_usd)
            state["timeouts"].append(timeout_s)
            state["memory"].add(memory_mb)
            state["sizes"].append(len(run_input["startUrls"]))
        time.sleep(0.2)
        with lock:
            state["now"] -= 1
        return ActorRun(actor, f"r{run_input['startUrls'][0]['userData']['site']}", "SUCCEEDED", _items(run_input),
                        0.03, None, "u", usage_usd=0.03)

    render, sites = _batch_setup(conn, monkeypatch, tmp_path, 10, run_actor)
    plan = render.render(conn, dry_run=True, max_apify_usd=0.9, batch=4, parallel=32)
    assert plan["actor_runs"] == 3 and plan["usd_per_run"] == 0.3
    t = time.monotonic()
    res = render.render(conn, max_apify_usd=0.9, batch=4, parallel=32)
    assert time.monotonic() - t < 0.5  # 3 runs of 0.2 s at once, not 0.6 s one after another
    assert state["peak"] == 3 and state["caps"] == [0.3, 0.3, 0.3] and sorted(state["sizes"]) == [2, 4, 4]
    assert state["timeouts"] == [900, 900, 900] and state["memory"] == {2048}
    assert res["actor_runs"] == res["runs_started"] == 3 and res["warnings"] == [] and res["observations"] == 10
    assert all(o["outcome"] == "ok" for o in res["outcomes"].values()) and len(res["outcomes"]) == 10
    assert len(list((tmp_path / "raw" / "render").glob("run*_00?.json"))) == 3
    row = conn.execute("SELECT status, counts FROM runs ORDER BY id DESC LIMIT 1").fetchone()
    c = json.loads(row["counts"])
    assert row["status"] == "ok" and len(c["apify_runs"]) == 3 and c["usd_per_run"] == 0.3
    # --parallel 1: one run after another
    state.update(peak=0, caps=[])
    render.render(conn, sites=list(sites), max_apify_usd=0.9, batch=4, parallel=1)
    assert state["peak"] == 1


def test_render_a_refused_batch_is_a_warning_and_the_others_are_kept(conn, monkeypatch, tmp_path):
    from aptfinder.intake.apify import ActorRun

    def run_actor(actor, run_input, **kw):
        if any(u["userData"]["site"] == "s4" for u in run_input["startUrls"]):
            raise RuntimeError("Apify refused to start apify/playwright-scraper: HTTP 402 "
                               "actor-memory-limit-exceeded: By launching this job you will exceed the memory limit")
        return ActorRun(actor, "r", "SUCCEEDED", _items(run_input), 0.03, None, "u", usage_usd=0.03)

    render, sites = _batch_setup(conn, monkeypatch, tmp_path, 10, run_actor)
    res = render.render(conn, max_apify_usd=0.9, batch=4, parallel=32)
    assert res["runs_started"] == 2 and len(res["warnings"]) == 1
    assert "batch 2 (s4, s5, s6, s7)" in res["warnings"][0] and "memory limit" in res["warnings"][0]
    refused = {sid for sid, o in res["outcomes"].items() if o["outcome"] == "not_returned"}
    assert refused == {"s4", "s5", "s6", "s7"} and "no Apify run" in res["outcomes"]["s4"]["error"]
    assert {sid for sid, o in res["outcomes"].items() if o["outcome"] == "ok"} == set(sites) - refused
    # transient: --retry-failed picks exactly those
    last = render.last_outcomes(conn)
    assert {s for s, _ in render.select(list(sites), last, retry_failed=True)} == refused


def test_render_a_claude_failure_keeps_the_other_runs(conn, monkeypatch, tmp_path):
    import pytest

    from aptfinder.intake.apify import ActorRun
    from aptfinder.intake.discover import Blocker

    render, sites = _batch_setup(conn, monkeypatch, tmp_path, 8, lambda actor, run_input, **kw: ActorRun(
        actor, "r", "SUCCEEDED", _items(run_input), 0.03, None, "u", usage_usd=0.03))

    def ask(name, text, model, cap):
        raise Blocker("claude call failed: error_max_budget_usd")

    monkeypatch.setattr(render, "ask", ask)
    with pytest.raises(Blocker):
        render.render(conn, max_apify_usd=0.9, batch=4, parallel=32)
    row = conn.execute("SELECT status, counts FROM runs ORDER BY id DESC LIMIT 1").fetchone()
    c = json.loads(row["counts"])
    assert row["status"] == "error" and len(c["apify_runs"]) == 2 and c["apify_usd"] == 0.06  # both runs' charge
    assert {a["outcome"] for a in c["areas"].values()} == {"not_read"}
    assert len(list((tmp_path / "raw" / "render").glob("*.json"))) == 2


# ---------------------------------------------------------------- residential proxy, picked automatically
def _proxy_run(conn, areas, started, proxy=None):
    params = {"render": True, "areas": list(areas), **({"proxy": proxy} if proxy else {})}
    conn.execute("INSERT INTO runs (started_at, finished_at, component, source, params, counts, status) "
                 "VALUES (?, ?, 'intake', 'direct', ?, ?, 'ok')",
                 (started, started, json.dumps(params), json.dumps({"areas": areas})))


def test_residential_is_derived_from_the_outcome_records(conn):
    from aptfinder.intake.render import last_outcomes, needs_residential

    t0, t1, t2 = "2026-11-01T10:00:00+00:00", "2026-12-01T10:00:00+00:00", "2026-12-21T10:00:00+00:00"
    _proxy_run(conn, {"b#render": {"state": "failed", "outcome": "blocked", "http_status": 403},
                      "bt#render": {"state": "failed", "outcome": "blocked", "http_status": 403},
                      "flip#render": {"state": "failed", "outcome": "blocked"},
                      "dc#render": {"state": "complete", "outcome": "ok", "items": 2}}, t0, proxy="datacenter")
    # legacy: a --residential run recorded the proxy on the run only (the five sites of 2026-12-21)
    _proxy_run(conn, {"legacy#render": {"state": "complete", "outcome": "ok", "items": 3}}, t1, proxy="residential")
    _proxy_run(conn, {"bt#render": {"state": "failed", "outcome": "timeout", "proxy": "residential"},
                      "flip#render": {"state": "complete", "outcome": "ok", "items": 1, "proxy": "datacenter"},
                      "never_blocked#render": {"state": "failed", "outcome": "timeout", "proxy": "datacenter"}}, t2)
    last = last_outcomes(conn)
    assert needs_residential(last["b"])  # last outcome blocked
    assert needs_residential(last["bt"])  # blocked, then a residential timeout: stays residential
    assert needs_residential(last["legacy"]) and last["legacy"]["proxy"] == "residential"
    assert not needs_residential(last["flip"])  # its last ok render went through the datacenter proxy
    assert not needs_residential(last["dc"]) and not needs_residential(last["never_blocked"])
    assert not needs_residential(None)


def _proxy_runner(state):
    from aptfinder.intake.apify import ActorRun

    def run_actor(actor, run_input, *, max_items, max_charge_usd, est_usd=None, **kw):
        res = run_input["proxyConfiguration"].get("apifyProxyGroups") == ["RESIDENTIAL"]
        sids = [u["userData"]["site"] for u in run_input["startUrls"]]
        state.append({"residential": res, "sites": sids, "cap": max_charge_usd, "est": est_usd,
                      "hooks": "preNavigationHooks" in run_input})
        if res:  # run_actor's own up-front check: the estimate must fit the run's share
            assert est_usd is not None and est_usd <= max_charge_usd
        else:
            assert est_usd is None
        return ActorRun(actor, "r", "SUCCEEDED", _items(run_input), 0.03, None, "u", usage_usd=0.03)
    return run_actor


def test_residential_sites_get_their_own_batches_and_a_share_that_fits(conn, monkeypatch, tmp_path):
    state = []
    render, sites = _batch_setup(conn, monkeypatch, tmp_path, 10, _proxy_runner(state))
    _proxy_run(conn, {"s1#render": {"state": "failed", "outcome": "blocked", "http_status": 403},
                      "s6#render": {"state": "complete", "outcome": "ok", "items": 2, "proxy": "residential"},
                      "s7#render": {"state": "complete", "outcome": "ok", "items": 2, "proxy": "datacenter"}},
               "2099-01-01T00:00:00+00:00")
    plan = render.render(conn, sites=list(sites), dry_run=True, max_apify_usd=1.5, batch=4, parallel=32)
    assert plan["residential"] == {"s1": "last render blocked", "s6": "last render went residential"}
    assert plan["actor_runs"] == 3 and plan["residential_runs"] == 1  # [s1, s6], then 8 datacenter sites in 2
    assert plan["usd_per_residential_run"][0] >= 0.16 and plan["estimated_apify_usd"] >= 0.16
    assert any("residential: last render blocked" in why for sid, _, why in plan["sites"] if sid == "s1")
    res = render.render(conn, sites=list(sites), max_apify_usd=1.5, batch=4, parallel=32)
    assert res["warnings"] == [] and res["residential_runs"] == 1 and res["observations"] == 10
    resi = [r for r in state if r["residential"]]
    assert len(resi) == 1 and sorted(resi[0]["sites"]) == ["s1", "s6"] and resi[0]["hooks"]
    assert resi[0]["est"] == 0.16
    assert sorted(s for r in state if not r["residential"] for s in r["sites"]) == sorted(set(sites) - {"s1", "s6"})
    assert {r["cap"] for r in state if not r["residential"]} == {plan["usd_per_run"]}
    assert res["outcomes"]["s1"]["proxy"] == "residential" and res["outcomes"]["s0"]["proxy"] == "datacenter"
    last = render.last_outcomes(conn)  # s1 rendered ok through residential: it stays residential
    assert render.needs_residential(last["s1"]) and not render.needs_residential(last["s0"])


def test_residential_flag_forces_every_site_and_no_record_means_datacenter(conn, monkeypatch, tmp_path):
    state = []
    render, sites = _batch_setup(conn, monkeypatch, tmp_path, 6, _proxy_runner(state))
    plan = render.render(conn, dry_run=True, max_apify_usd=1.5, batch=4)
    assert plan["residential"] == {} and plan["residential_runs"] == 0 and plan["usd_per_residential_run"] == []
    render.render(conn, sites=["s0", "s1"], max_apify_usd=1.5, batch=4)
    assert [r["residential"] for r in state] == [False]
    state.clear()
    plan = render.render(conn, sites=list(sites), dry_run=True, residential=True, max_apify_usd=1.5, batch=4)
    assert set(plan["residential"]) == set(sites) and plan["residential_runs"] == 2
    res = render.render(conn, sites=list(sites), residential=True, max_apify_usd=1.5, batch=4)
    assert res["warnings"] == [] and all(r["residential"] for r in state) and len(state) == 2


def test_a_residential_batch_over_the_room_is_refused_up_front_the_others_run(conn, monkeypatch, tmp_path):
    from aptfinder.intake import apify

    state = []
    real = _proxy_runner(state)

    def run_actor(actor, run_input, *, max_charge_usd, est_usd=None, **kw):
        if est_usd and est_usd > max_charge_usd:  # run_actor's own check
            raise apify.SpendRefused(f"estimated ${est_usd:.2f} (residential proxy) is more than ${max_charge_usd}")
        return real(actor, run_input, max_charge_usd=max_charge_usd, est_usd=est_usd, **kw)

    render, sites = _batch_setup(conn, monkeypatch, tmp_path, 6, run_actor)
    _proxy_run(conn, {f"s{k}#render": {"state": "failed", "outcome": "blocked"} for k in range(4)},
               "2099-01-01T00:00:00+00:00")
    res = render.render(conn, sites=list(sites), max_apify_usd=0.2, batch=4)  # 0.32 + one datacenter run > 0.2
    assert len(res["warnings"]) == 1 and "residential proxy" in res["warnings"][0]
    assert {s for s, o in res["outcomes"].items() if o["outcome"] == "not_returned"} == {"s0", "s1", "s2", "s3"}
    assert res["outcomes"]["s4"]["outcome"] == "ok"
