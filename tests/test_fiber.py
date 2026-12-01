from __future__ import annotations

import csv
import io
import zipfile

from fastapi.testclient import TestClient

from aptfinder import fiber
from aptfinder.store.seed import seed_db
from aptfinder.web.app import create_app

COLS = ["frn", "provider_id", "brand_name", "location_id", "technology", "max_advertised_download_speed",
        "max_advertised_upload_speed", "low_latency", "business_residential_code", "state_usps", "block_geoid",
        "h3_res8_id"]


def bdc(brand, loc, block, code="R", down=1000, up=1000, tech="50"):
    return dict(zip(COLS, ["1", "2", brand, loc, tech, str(down), str(up), "1", code, "CA", block, "h"]))


ROWS = [
    bdc("AT&T", "1", "060855095001000", "X", 5000, 5000),
    bdc("AT&T", "1", "060855095001000", "R", 1000, 1000),  # the same location twice: counted once
    bdc("AT&T", "2", "060855095001000", "R", 300, 300),
    bdc("Sonic Telecom, LLC", "3", "060855095001000", "R", 10000, 10000),  # a comma in the brand
    bdc("Biz Only", "4", "060855095001000", "B"),  # business only: left out
    bdc("Copper", "5", "060855095001000", tech="10"),  # not fiber: left out
    bdc("AT&T", "6", "060750101001000"),  # San Francisco: not one of our counties
]


def test_reduce_counts_distinct_residential_locations_and_max_speeds(tmp_path):
    rows = fiber.reduce_rows(ROWS)
    assert rows == [dict(block="060855095001000", provider="AT&T", locs=2, down=5000, up=5000),
                    dict(block="060855095001000", provider="Sonic Telecom, LLC", locs=1, down=10000, up=10000)]
    # straight from a zip, as the FCC ships it, and back through the reference file
    z = tmp_path / "bdc.zip"
    buf = io.StringIO()
    w = csv.DictWriter(buf, COLS)
    w.writeheader()
    w.writerows(ROWS)
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("bdc.csv", buf.getvalue())
    assert fiber.reduce_zip(z) == rows
    out = tmp_path / "ref.csv"
    fiber.write_reference(out, rows, "bdc.zip")
    assert out.read_text().splitlines()[0].startswith("# FCC BDC fiber")
    blocks, counties = fiber.load_blocks(out)
    assert counties == fiber.COUNTIES
    # most locations first
    assert [p["provider"] for p in blocks["060855095001000"]] == ["AT&T", "Sonic Telecom, LLC"]


def test_join_has_three_states_and_unknown_never_means_none(tmp_path):
    out = tmp_path / "ref.csv"
    fiber.write_reference(out, fiber.reduce_rows(ROWS), "bdc.zip")
    blocks, counties = fiber.load_blocks(out)
    cache = dict()
    cache[fiber.key(37.39789572, -122.08740981)] = "060855095001000"  # fiber block
    cache[fiber.key(37.4, -122.1)] = "060855096001001"  # covered county, nothing reported
    cache[fiber.key(37.7, -122.4)] = "060750101001000"  # a county the file does not cover
    cache[fiber.key(37.5, -122.2)] = None  # the geocoder found no block
    f = fiber.fiber_for(37.39789572, -122.08740981, cache, blocks, counties)
    assert f[0] == dict(provider="AT&T", locs=2, down=5000, up=5000)
    assert fiber.fiber_for(37.4, -122.1, cache, blocks, counties) == []
    assert fiber.fiber_for(37.7, -122.4, cache, blocks, counties) is None
    assert fiber.fiber_for(37.5, -122.2, cache, blocks, counties) is None
    assert fiber.fiber_for(37.3, -122.0, cache, blocks, counties) is None  # not looked up
    assert fiber.fiber_for(None, None, cache, blocks, counties) is None
    assert fiber.fiber_for(37.4, -122.1, cache, dict(), ()) is None  # no reference file at all
    assert fiber.approximate(None) and fiber.approximate("Mountain View, CA")
    assert not fiber.approximate("1600 Villa Street, Mountain View, CA 94041")


def test_fill_caches_answers_never_errors(tmp_path):
    calls = []

    def lookup(lat, lon):
        calls.append((lat, lon))
        if lat > 38:
            raise RuntimeError("HTTP 500")
        return None if lat > 37.9 else "060855095001000"

    cache = dict()
    cache[fiber.key(37.0, -122.0)] = "060850000000000"
    saved = []
    res = fiber.fill([(37.0, -122.0), (37.4, -122.1), (37.4, -122.1), (37.95, -122.1), (38.5, -122.1)], cache,
                     lookup=lookup, workers=2, tries=2, save=saved.append, pause=0)
    assert res["asked"] == 3 and res["found"] == 1 and res["no_block"] == 1 and res["failed"] == 1
    assert cache[fiber.key(37.4, -122.1)] == "060855095001000"
    assert fiber.key(37.95, -122.1) in cache and cache[fiber.key(37.95, -122.1)] is None
    assert fiber.key(38.5, -122.1) not in cache  # an error is retried next time, never cached
    assert (37.0, -122.0) not in calls and calls.count((38.5, -122.1)) == 2
    assert saved


def test_places_api_carries_fiber(tmp_path, monkeypatch):
    db = tmp_path / "seed.db"
    seed_db(db, with_trips=True)
    c = TestClient(create_app(db))
    first = c.get("/api/places").json()
    assert all(p["fiber"] is None for p in first)  # no cache: unknown everywhere
    ref = tmp_path / "ref.csv"
    cache_file = tmp_path / "blocks.json"
    p0 = next(p for p in first if p["lat"] is not None)
    block = "060855095001000"
    fiber.write_reference(ref, fiber.reduce_rows([bdc("AT&T", "1", block, "X", 5000, 5000)]), "bdc.zip")
    cache = dict()
    cache[fiber.key(p0["lat"], p0["lon"])] = block
    fiber.save_cache(cache, cache_file)
    monkeypatch.setattr(fiber, "reference_path", lambda: ref)
    monkeypatch.setattr(fiber, "cache_path", lambda: cache_file)
    c = TestClient(create_app(db))
    got = next(p for p in c.get("/api/places").json() if p["place_key"] == p0["place_key"])
    assert got["fiber"] == [dict(provider="AT&T", locs=1, down=5000, up=5000)]
    assert got["fiber_approx"] == fiber.approximate(p0["address"])
    d = c.get(f"/api/places/{p0['place_key']}").json()
    assert d["place"]["fiber"] == got["fiber"]
