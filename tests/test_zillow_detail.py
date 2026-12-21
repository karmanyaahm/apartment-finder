"""Zillow detail pages: fetched per zpid (raw only), read by `extract zillow`, stale statuses to Verify."""

from __future__ import annotations

import json

import pytest

from aptfinder.intake import base
from aptfinder.intake import extract as ex
from aptfinder.intake import zillow_detail as zd
from aptfinder.intake.apify import ActorRun
from aptfinder.store import append_observation, finish_run, start_run

# trimmed from the probe (Apify run q1FIQJc3BZcd1FTeO, 2026-11-25)
BUILDING = {  # Harken: a building zpid returns one representative unit's page (2 bd, $6,853)
    "zillow_id": 466640639, "home_status": "FOR_RENT", "home_type": "APARTMENT", "bedrooms": 2,
    "listing_price": 6853,
    "description": "Harken is a modern apartment community that blends nostalgic charm with contemporary comfort.",
    "whats_special": ["Warm finishes", "More space", "Resort-style pool", "Natural light"],
    "reso_facts": {"feesAndDues": [{"type": "Deposit", "fee": "$500"}, {"type": "Application", "fee": "$0"},
                                   {"type": "Pet", "fee": "$65 monthly"}],
                   "allowedPets": ["Cats", "Dogs", "Small Dogs"],
                   "communityFeatures": ["Clubhouse", "Fitness Center", "Pool", "Smoke Free"],
                   "poolFeatures": ["Pool"], "leaseTerm": "Contact For Details", "furnished": False,
                   "bedrooms": 2, "bathrooms": 2,
                   "atAGlanceFacts": [{"factLabel": "Date available", "factValue": "Mon Jan 4 2027"}]}}
UNIT = {  # a single-family house
    "zillow_id": 122197342, "home_status": "FOR_RENT", "home_type": "SINGLE_FAMILY", "bedrooms": 6,
    "listing_price": 40000,
    "description": "The owner leases the home to a tenant who pays for their own electricity, water, gas, propane, "
                   "and internet expenses.",
    "whats_special": [],
    "reso_facts": {"feesAndDues": [{"type": "Deposit", "fee": "$40,000"}], "allowedPets": ["No Pets"],
                   "laundryFeatures": ["In Unit"], "cooling": ["Air Conditioner", "Central Air"],
                   "parkingFeatures": ["Attached", "Garage", "Off Street"], "leaseTerm": "6 Month",
                   "furnished": True}}
FOR_SALE = {  # 104 Evandale Ave: held as an active rental, the page now says for sale
    "zillow_id": 124743044, "home_status": "FOR_SALE", "home_type": "TOWNHOUSE", "bedrooms": 3,
    "listing_price": 1798000,
    "description": "Sophisticated interiors, refined finishes, and effortless functionality define this townhome.",
    "whats_special": [], "reso_facts": {"feesAndDues": [{"type": "HOA", "fee": "$270 monthly"}], "furnished": False},
    "price_history": [{"date": "2026-11-24", "event": "Price change", "price": 6800},
                      {"date": "2026-11-11", "event": "Listed for sale", "price": 1798000}]}


def _zillow(conn):
    """One full Zillow search run: Harken's 1bd and 2bd rows (one zpid), the house, the townhouse."""
    run = start_run(conn, "intake", "zillow", {"scope": "full"})
    for sid, zpid, beds, price in (("466640639:1bd", 466640639, 1, 3900), ("466640639:2bd", 466640639, 2, 5100),
                                   ("122197342", 122197342, 6, 40000), ("124743044", 124743044, 3, 5200)):
        append_observation(conn, run, "zillow", sid, {"address": f"{zpid} Main St, Palo Alto, CA 94301",
                                                       "beds": beds, "lat": 37.44, "lon": -122.16, "kind": "apartment",
                                                       "extra": {"zpid": zpid}},
                           url="https://x", price=price, price_basis="month")
    finish_run(conn, run, "ok", {})


@pytest.fixture
def fake(monkeypatch, tmp_path):
    calls = []
    pages = {"466640639": BUILDING, "122197342": UNIT, "124743044": FOR_SALE}

    def run_actor(actor, run_input, *, max_items, max_charge_usd, **kw):
        calls.append(run_input["zpids"])
        items = [pages[z] for z in run_input["zpids"] if z in pages]
        return ActorRun(actor, f"r{len(calls)}", "SUCCEEDED", items, 0.0, {"page": len(items)}, "u")

    monkeypatch.setattr("aptfinder.intake.apify.run_actor", run_actor)
    monkeypatch.setattr(base, "event_cost", lambda actor, ev: 0.001 * sum((ev or {}).values()))
    monkeypatch.setattr(base, "account_remaining_usd", lambda: 5.0)
    monkeypatch.setattr(base, "load_sources", lambda: {"spend": {"max_usd_per_run": 1.0, "reserve_usd": 1.0}})
    monkeypatch.setattr(zd, "load_sources", base.load_sources)
    monkeypatch.setattr(zd.settings, "RAW_DIR", tmp_path / "raw")
    monkeypatch.setattr(zd.settings, "DATA_DIR", tmp_path)
    return calls


def test_one_page_per_zpid_raw_only_never_coverage_or_retiring(conn, fake):
    _zillow(conn)
    before = conn.execute("SELECT COUNT(*) FROM observations").fetchone()[0]
    assert zd.fetch(conn, max_usd=1.0, dry_run=True)["to_fetch"] == 3
    res = zd.fetch(conn, max_usd=1.0, batch=2)
    assert sorted(fake) == [["122197342", "124743044"], ["466640639"]]  # the building's two rows share one page
    assert res["fetched"] == 3 and res["failed"] == 0 and res["cost_usd"] == 0.003
    assert res["stale"] == {"124743044": "FOR_SALE (2026-11-24 Price change $6,800)"}
    assert conn.execute("SELECT COUNT(*) FROM observations").fetchone()[0] == before  # no listing, no place
    run = conn.execute("SELECT * FROM runs WHERE source = 'zillow_detail'").fetchone()
    assert json.loads(run["params"])["scope"] == "targeted" and run["status"] == "ok"
    assert conn.execute("SELECT COUNT(*) FROM listings WHERE source = 'zillow' AND active = 1").fetchone()[0] == 4
    assert not [k for k in base.coverage(conn) if k[0] == "zillow_detail"]
    # a second run fetches nothing: every zpid has a page
    assert zd.fetch(conn, max_usd=1.0)["to_fetch"] == 0 and len(fake) == 2


def test_budget_guard_stops_before_the_reserve(conn, fake, monkeypatch):
    _zillow(conn)
    monkeypatch.setattr(base, "account_remaining_usd", lambda: 1.01)  # reserve 1.00
    res = zd.fetch(conn, max_usd=1.0)
    assert fake == [] and res["status"] == "error" and "reserve" in res["warnings"][0]


def test_detail_lines_leave_out_unit_values_and_placeholders():
    lines = ex.raw_lines("zillow", BUILDING)
    text = "\n".join(lines)
    assert "Community features: Clubhouse; Fitness Center; Pool; Smoke Free" in lines
    assert "Fees: Application: $0; Pet: $65 monthly" in lines  # the unit's deposit is left out
    assert "Pets allowed: Cats; Dogs; Small Dogs" in lines
    assert "6853" not in text and "Jan 4" not in text and "Contact For Details" not in text
    assert "Furnished" not in text  # false is a default on every page, never a statement
    assert "Furnished: yes" in ex.raw_lines("zillow", UNIT)
    assert "Pets allowed: No Pets" in ex.raw_lines("zillow", UNIT)


def test_a_buildings_rows_never_get_the_representative_units_flags():
    # a building's page is one unit's: its furnished, laundry, appliances and cooling flags are not the building's
    page = {**UNIT, "reso_facts": {**UNIT["reso_facts"], "appliances": ["Washer", "Dryer"],
                                   "communityFeatures": ["Fitness Center"]}}
    unit = ex.raw_lines("zillow", page)
    bld = ex.raw_lines("zillow", page, building=True)
    for line in ("Furnished: yes", "Laundry: In Unit", "Appliances: Washer; Dryer",
                 "Cooling: Air Conditioner; Central Air"):
        assert line in unit and line not in bld
    for line in ("Pets allowed: No Pets", "Parking: Attached; Garage; Off Street", "Lease term: 6 Month",
                 "Community features: Fitness Center"):
        assert line in bld
    assert any(x.startswith("Description: The owner leases") for x in bld)


def test_reread_limited_by_source_id_pattern(conn, fake):
    _zillow(conn)
    zd.fetch(conn, max_usd=1.0)
    stub = lambda batch, model, cap: ([{"key": b["key"], "facts": {}} for b in batch], 0.0)  # noqa: E731
    assert ex.extract(conn, "zillow", ask_fn=stub)["listings"] == 4
    res = ex.extract(conn, "zillow", reread=True, id_like="%:%", ask_fn=stub)
    assert res["listings"] == 2 and res["observations"] == 2  # Harken's two bedroom rows only


def test_extract_reads_the_page_and_a_building_sends_one_text(conn, fake, monkeypatch):
    _zillow(conn)
    zd.fetch(conn, max_usd=1.0)
    seen = []

    def stub(batch, model, cap):
        seen.extend(b["text"] for b in batch)
        return [{"key": b["key"], "facts": {"gym": {"value": True, "evidence": "Fitness Center"}}
                 if "Fitness Center" in b["text"] else {"in_unit_laundry": {"value": True, "evidence": "In Unit"}}}
                for b in batch], 0.001

    res = ex.extract(conn, "zillow", ask_fn=stub)
    assert res["listings"] == 4 and res["to_ask"] == 3  # Harken's 1bd and 2bd rows share one text
    assert any("Description: The owner leases the home" in t for t in seen)
    d = json.loads(conn.execute("SELECT data FROM latest_obs WHERE source_id = '466640639:2bd'").fetchone()["data"])
    assert d["beds"] == 2 and "Gym / fitness center (read from text)" in d["amenities"]
    assert d["extra"]["extracted"]["facts"]["gym"]["evidence"] == "Fitness Center"
    p = conn.execute("SELECT price FROM latest_obs WHERE source_id = '466640639:1bd'").fetchone()["price"]
    assert p == 3900  # the page's $6,853 / 2 bd never reaches our rows


def test_for_sale_page_is_a_verify_item_until_checked(conn, fake):
    from aptfinder import verify
    from aptfinder.store import append_check

    _zillow(conn)
    zd.fetch(conn, max_usd=1.0)
    items = verify.stale_queue(conn)
    assert [i["listings"][0]["source_id"] for i in items] == ["124743044"]
    assert items[0]["fields"] == ["price_month"]
    assert items[0]["reason"] == ("Zillow's page now says for sale, not for rent (latest: 2026-11-24 Price change "
                                  "$6,800): still offered?")
    assert items[0] in verify.all_conflicts(conn)
    append_check(conn, "user", "conflict", "price", "cannot_tell", observation_id=items[0]["listings"][0]["obs_id"],
                 stored_value=5200, note="sold")
    assert verify.stale_queue(conn) == []


# 411 Forest Ave, Palo Alto (zpid 453786796): an `apartmentComplex` search card with no unitsGroup, beds, baths or
# price ('Price on Request'); its own page (run 367) holds the unit's beds, baths and area, and listing_price 0
FOREST = {"zillow_id": 453786796, "home_status": "FOR_RENT", "home_type": "APARTMENT", "bedrooms": 1, "bathrooms": 1,
          "living_area": 515, "listing_price": 0, "rent_zestimate": 3436,
          "description": "Located on one of the best streets in downtown Palo Alto, this Victorian, with four "
                         "apartment homes in it, and the cottage behind it are ideally located.",
          "reso_facts": {"bathroomsFull": 1, "bedrooms": 1, "allowedPets": ["No Pets"]}}


def test_unit_facts_of_a_single_units_page():
    assert zd.unit_facts(FOREST) == {"beds": 1, "baths": 1, "sqft": 515}  # price on request: unknown, never 0
    kiely = {**FOREST, "bathrooms": 2, "reso_facts": {"bathroomsFull": 1, "bathroomsHalf": 1}, "living_area": ""}
    assert zd.unit_facts(kiely) == {"beds": 1, "baths": 1.5}  # full + half / 2, as the search parser; '' area
    assert zd.unit_facts({**FOREST, "listing_price": 3450})["price"] == 3450
    assert "price" not in zd.unit_facts({**FOR_SALE})  # a sale price is no rent
    assert "sqft" not in zd.unit_facts({**FOREST, "living_area": 110})  # 892 Gallatin Dr, 2 bd: a typo


def test_units_missing_fills_a_single_unit_from_its_page_never_a_buildings_rows(conn, fake):
    _zillow(conn)
    run = start_run(conn, "intake", "zillow", {"scope": "targeted"})
    append_observation(conn, run, "zillow", "453786796", {"address": "411 Forest Ave, Palo Alto, CA 94301",
                                                          "lat": 37.44, "lon": -122.16, "kind": "apartment",
                                                          "property_name": "411 - 419 Forest Ave",
                                                          "extra": {"zpid": 453786796}},
                       url="https://x", price=None, price_basis="month")
    finish_run(conn, run, "ok", {})
    raw = zd.settings.RAW_DIR / "zillow_detail"
    raw.mkdir(parents=True)
    (raw / "run1_01.json").write_text(json.dumps({"items": [BUILDING, UNIT, FOREST]}))
    stub = lambda batch, model, cap: ([{"key": b["key"], "facts": {}} for b in batch], 0.0)  # noqa: E731
    res = ex.extract(conn, "zillow", units_missing=True, ask_fn=stub)
    # Forest and the house (no baths; its page gives none); never Harken's bedroom rows (a representative unit's)
    assert res["listings"] == 2 and res["units"] == {"beds (zillow page)": 1, "baths (zillow page)": 1,
                                                     "sqft (zillow page)": 1}
    r = conn.execute("SELECT data, price FROM latest_obs WHERE source_id = '453786796'").fetchone()
    d = json.loads(r["data"])
    assert (d["beds"], d["baths"], d["sqft"], r["price"]) == (1, 1, 515, None)
    assert d["extra"]["extracted"]["units"]["beds"] == {"value": 1, "from": "zillow page"}
    for sid in ("466640639:1bd", "466640639:2bd"):
        assert json.loads(conn.execute("SELECT data FROM latest_obs WHERE source_id = ?",
                                       (sid,)).fetchone()["data"]).get("baths") is None


def test_beds_and_baths_from_text_need_the_number_next_to_the_word():
    row = "Name: Park Plaza Apartments\nFloor plan: 1S (Standard) Floor Plan\nThe building has 2 bedroom homes."
    assert ex.check_units({"beds": {"value": 1, "evidence": "1S (Standard)"}}, row, whole=False) == {}
    assert ex.check_units({"beds": {"value": 2, "evidence": "2 bedroom"}}, row, whole=False) == {}  # building text
    assert ex.check_units({"beds": {"value": 2, "evidence": "2 bedroom"}}, row, whole=True)["beds"]["value"] == 2
    cl = "Title: Bright/quiet/massive Mission 2 br/1 bath overlooking garden"
    got = ex.check_units({"beds": {"value": 2, "evidence": "2 br/1 bath"},
                          "baths": {"value": 2, "evidence": "2 br/1 bath"}}, cl, whole=True)
    assert got == {"beds": {"value": 2, "evidence": "2 br/1 bath"}}  # the 2 is the bedrooms', not the baths'
    assert ex.check_units({"baths": {"value": 1, "evidence": "1 bath"}}, cl, whole=True)["baths"]["value"] == 1
    sro = "Title: Clay Street SRO\nSRO/0BA Room/Share"
    assert ex.check_units({"baths": {"value": 0, "evidence": "SRO/0BA"}}, sro, whole=True) == {}
    zl = "Title: 1 Bed / 1 Bath: Type D\nFloor plan: Studio"
    assert ex.check_units({"beds": {"value": 0, "evidence": "Studio"}, "baths": {"value": 1, "evidence": "1 Bath"}},
                          zl, whole=False) == {"beds": {"value": 0, "evidence": "Studio"},
                                               "baths": {"value": 1, "evidence": "1 Bath"}}


def test_a_plan_row_without_beds_sends_its_plan_name_others_keep_their_text(conn, monkeypatch, tmp_path):
    monkeypatch.setattr(ex.settings, "DATA_DIR", tmp_path)
    run = start_run(conn, "intake", "direct", {"scope": "full"})
    for sid, plan, beds in (("verve:r:2-bed", "2 Bed / 2 Bath", None), ("verve:r:1-bed", "1 Bedroom", 1)):
        append_observation(conn, run, "direct", sid, {"property_name": "Verve", "floor_plan": plan, "beds": beds,
                                                      "baths": 1 if beds else None, "kind": "apartment",
                                                      "description": "Verve offers 1 and 2 bedroom homes near "
                                                                     "Caltrain with a gym."},
                           url="https://x", price=None, price_basis="month")
    finish_run(conn, run, "ok", {})
    seen = {}

    def stub(batch, model, cap):
        seen.update({b["key"]: b["text"] for b in batch})
        return [{"key": b["key"], "beds": {"value": 2, "evidence": "2 Bed"},
                 "baths": {"value": 2, "evidence": "2 Bath"}} for b in batch], 0.0

    res = ex.extract(conn, "direct", ask_fn=stub)
    assert sum("Floor plan: 2 Bed / 2 Bath" in t for t in seen.values()) == 1
    assert not any("Floor plan: 1 Bedroom" in t for t in seen.values())  # its beds are known: text unchanged
    assert res["units"] == {"beds (text)": 1, "baths (text)": 1}
    d = json.loads(conn.execute("SELECT data FROM latest_obs WHERE source_id = 'verve:r:2-bed'").fetchone()["data"])
    assert (d["beds"], d["baths"]) == (2, 2)
    assert d["extra"]["extracted"]["units"]["baths"] == {"value": 2, "evidence": "2 Bath", "from": "text"}
    d1 = json.loads(conn.execute("SELECT data FROM latest_obs WHERE source_id = 'verve:r:1-bed'").fetchone()["data"])
    assert d1["beds"] == 1 and "units" not in d1["extra"]["extracted"]


def test_batches_run_in_parallel_under_a_cap_split_up_front(conn, monkeypatch, tmp_path):
    """--parallel: runs overlap, each gets max_usd / runs as its charge cap, every result is ingested in the caller."""
    import threading
    import time

    _zillow(conn)
    state = {"now": 0, "peak": 0, "caps": [], "threads": set()}
    lock = threading.Lock()

    def run_actor(actor, run_input, *, max_items, max_charge_usd, **kw):
        with lock:
            state["now"] += 1
            state["peak"] = max(state["peak"], state["now"])
            state["caps"].append(max_charge_usd)
        time.sleep(0.2)
        with lock:
            state["now"] -= 1
        return ActorRun(actor, f"r{run_input['zpids'][0]}", "SUCCEEDED", [{"zillow_id": int(z), "home_status": "FOR_RENT",
                        "description": "x"} for z in run_input["zpids"]], 0.0, {"page": 1}, "u", usage_usd=0.001)

    monkeypatch.setattr("aptfinder.intake.apify.run_actor", run_actor)
    monkeypatch.setattr(base, "event_cost", lambda actor, ev: 0.0)
    monkeypatch.setattr(base, "account_remaining_usd", lambda: 5.0)
    monkeypatch.setattr(base, "load_sources", lambda: {"spend": {"max_usd_per_run": 1.0, "reserve_usd": 1.0}})
    monkeypatch.setattr(zd, "load_sources", base.load_sources)
    monkeypatch.setattr(zd.settings, "RAW_DIR", tmp_path / "raw")
    monkeypatch.setattr(zd.settings, "DATA_DIR", tmp_path)
    t = time.monotonic()
    res = zd.fetch(conn, max_usd=0.9, batch=1, parallel=3)
    assert time.monotonic() - t < 0.5  # 3 runs of 0.2 s at once, not 0.6 s one after another
    assert state["peak"] == 3 and state["caps"] == [0.3, 0.3, 0.3] and sum(state["caps"]) <= 0.9
    assert res["fetched"] == 3 and res["usd_per_run"] == 0.3 and len(res["apify_runs"]) == 3
    assert len(list((tmp_path / "raw" / "zillow_detail").glob("*.json"))) == 3


def test_a_failed_batch_is_reported_and_the_others_ingested(conn, fake, monkeypatch):
    from aptfinder.intake.apify import SpendRefused

    _zillow(conn)
    real = __import__("aptfinder.intake.apify", fromlist=["run_actor"]).run_actor

    def flaky(actor, run_input, **kw):
        if "122197342" in run_input["zpids"]:
            raise SpendRefused("Apify credit left $0.10 minus reserve $0.30 leaves $-0.20; no run started")
        return real(actor, run_input, **kw)

    monkeypatch.setattr("aptfinder.intake.apify.run_actor", flaky)
    res = zd.fetch(conn, max_usd=1.0, batch=1, parallel=3)
    assert res["fetched"] == 2 and res["failed"] == 1 and res["status"] == "ok"
    assert any("no run" in w and "no run started" in w for w in res["warnings"])
