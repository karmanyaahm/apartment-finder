"""aptf-fiber: which fiber-to-the-premises providers the FCC reports in each place's 2020 census block.

Reference data, not a log (AGENTS.md rule 6: non-listing reference data may be fetched directly):
- `fcc_fiber_blocks.csv` (config/, else the committed config.example/): the FCC Broadband Data Collection fiber file
  for California reduced to our counties, one row per (block, provider): distinct residential locations, max
  advertised down / up Mbps. Built by `aptf-fiber reduce <bdc zip>`; its first line names the source file.
- `data/census_blocks_cache.json`: rounded "lat,lon" -> 2020 block GEOID (null: the geocoder returned no block),
  filled by `aptf-fiber blocks` from the US Census geocoder (free, no key). Errors are never cached.

A place's `fiber` is null (unknown: no cached block, or a block in a county the file does not cover), [] (a covered
block with no fiber reported) or the providers. Block level only: the unit itself is checked on broadbandmap.fcc.gov.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import sqlite3
import time
import zipfile
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Iterable

from . import settings

FILE = "fcc_fiber_blocks.csv"
CACHE = "census_blocks_cache.json"
# Santa Clara, San Mateo, Alameda: every place in the database so far is in one of them (2026-12-01: 852 / 92 / 36)
COUNTIES = ("06085", "06081", "06001")
GEOCODER = ("https://geocoding.geo.census.gov/geocoder/geographies/coordinates?x={lon}&y={lat}"
            "&benchmark=Public_AR_Current&vintage=Census2020_Current&layers=Census%20Blocks&format=json")


def key(lat: float, lon: float) -> str:
    """The cache key of a position: 5 decimals (about 1 m), the same for the fill and the lookup."""
    return f"{round(lat, 5)},{round(lon, 5)}"


# ------------------------------------------------------------------ reduce the FCC file
def reduce_rows(rows: Iterable[dict[str, str]], counties: Iterable[str] = COUNTIES) -> list[dict[str, Any]]:
    """BDC rows -> one row per (block, brand) in the counties: FTTP (technology 50), residential or both (R, X)."""
    pre = tuple(counties)
    agg: dict[tuple[str, str], list] = defaultdict(lambda: [set(), 0, 0])
    for r in rows:
        b = r["block_geoid"]
        if not b.startswith(pre) or r["technology"] != "50" or r["business_residential_code"] not in ("R", "X"):
            continue
        a = agg[(b, r["brand_name"])]
        a[0].add(r["location_id"])
        a[1] = max(a[1], int(r["max_advertised_download_speed"] or 0))
        a[2] = max(a[2], int(r["max_advertised_upload_speed"] or 0))
    return [dict(block=b, provider=p, locs=len(v[0]), down=v[1], up=v[2]) for (b, p), v in sorted(agg.items())]


def write_reference(out: Path, rows: list[dict[str, Any]], source: str, counties: Iterable[str] = COUNTIES) -> None:
    with out.open("w", newline="") as f:
        f.write(f"# FCC BDC fiber (FTTP, residential R/X) by 2020 census block; source {source}; "
                f"counties {' '.join(counties)}\n")
        w = csv.DictWriter(f, ["block", "provider", "locs", "down", "up"], lineterminator="\n")
        w.writeheader()
        w.writerows(rows)


def reduce_zip(path: Path) -> list[dict[str, Any]]:
    with zipfile.ZipFile(path) as z:
        name = next(n for n in z.namelist() if n.endswith(".csv"))
        with z.open(name) as f:
            return reduce_rows(csv.DictReader(io.TextIOWrapper(f, encoding="utf-8", newline="")))


# ------------------------------------------------------------------ read the reference file and the cache
def reference_path() -> Path:
    p = settings.CONFIG_DIR / FILE
    return p if p.exists() else settings.ROOT / "config.example" / FILE


def cache_path() -> Path:
    return settings.DATA_DIR / CACHE


_BLOCKS: dict[Any, tuple[dict[str, list[dict[str, Any]]], tuple[str, ...]]] = dict()


def load_blocks(path: Path | None = None) -> tuple[dict[str, list[dict[str, Any]]], tuple[str, ...]]:
    """(block -> providers, most locations first; the counties the file covers). Empty when there is no file."""
    path = path or reference_path()
    if not path.exists():
        return dict(), ()
    k = (str(path), path.stat().st_mtime_ns)
    if k not in _BLOCKS:
        with path.open(newline="") as f:
            head = f.readline()
            counties = tuple(head.split("counties", 1)[1].split()) if "counties" in head else ()
            out: dict[str, list[dict[str, Any]]] = defaultdict(list)
            for r in csv.DictReader(f):
                out[r["block"]].append(dict(provider=r["provider"], locs=int(r["locs"]),
                                            down=int(r["down"]), up=int(r["up"])))
        for v in out.values():
            v.sort(key=lambda x: (-x["locs"], x["provider"]))
        _BLOCKS.clear()
        _BLOCKS[k] = (dict(out), counties)
    return _BLOCKS[k]


def load_cache(path: Path | None = None) -> dict[str, str | None]:
    path = path or cache_path()
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return dict()


def fiber_for(lat: float | None, lon: float | None, cache: dict[str, str | None],
              blocks: dict[str, list[dict[str, Any]]], counties: tuple[str, ...]) -> list[dict[str, Any]] | None:
    """None: unknown (no position, block not looked up or not found, a county the file does not cover).
    An empty list: the block is covered and the FCC reports no fiber there. Else the providers."""
    if lat is None or lon is None or not counties:
        return None
    block = cache.get(key(lat, lon))
    if not block or not block.startswith(counties):
        return None
    return blocks.get(block, [])


def approximate(address: str | None) -> bool:
    """A place without a street number (Airbnb, Furnished Finder, Craigslist: blurred map pins): its block is near."""
    return not (address or "").strip()[:1].isdigit()


def signature() -> tuple:
    """The two files' mtimes: the dashboard rebuilds its list when either changes."""
    return tuple(p.stat().st_mtime_ns if p.exists() else None for p in (reference_path(), cache_path()))


def place_fiber(place: dict[str, Any], cache: dict[str, str | None] | None = None) -> dict[str, Any]:
    """The fiber and fiber_approx fields of one place, from the current files."""
    blocks, counties = load_blocks()
    cache = load_cache() if cache is None else cache
    return dict(fiber=fiber_for(place.get("lat"), place.get("lon"), cache, blocks, counties),
                fiber_approx=approximate(place.get("address")))


# ------------------------------------------------------------------ fill the cache
def census_block(lat: float, lon: float) -> str | None:
    """The 2020 block GEOID at a position (None: the geocoder found none); raises on a network or HTTP error."""
    import httpx

    r = httpx.get(GEOCODER.format(lat=lat, lon=lon), timeout=30,
                  headers=dict([("User-Agent", "apartment-finder/0.1 (personal research script)")]))
    r.raise_for_status()
    b = r.json()["result"]["geographies"].get("Census Blocks") or []
    return b[0]["GEOID"] if b else None


def fill(positions: Iterable[tuple[float, float]], cache: dict[str, str | None],
         lookup: Callable[[float, float], str | None] = census_block, workers: int = 4, tries: int = 3,
         save: Callable[[dict], None] | None = None, pause: float = 2.0) -> dict[str, Any]:
    """Look up every position not in the cache (a few threads, retried); failures stay out of the cache."""
    todo = dict((key(la, lo), (la, lo)) for la, lo in positions if key(la, lo) not in cache)

    def one(k: str) -> tuple[str, str | None, str | None]:
        err = ""
        for i in range(tries):
            try:
                return k, lookup(*todo[k]), None
            except Exception as e:  # noqa: BLE001  (network, HTTP, an odd answer: retried, then reported)
                err = f"{type(e).__name__}: {e}"
                time.sleep(pause * (i + 1))
        return k, None, err

    errors: list[str] = []
    with ThreadPoolExecutor(workers) as ex:
        for n, (k, block, err) in enumerate(ex.map(one, sorted(todo)), 1):
            if err:
                errors.append(f"{k}: {err}")
                continue
            cache[k] = block
            if save and n % 100 == 0:
                save(cache)
    if save:
        save(cache)
    found = sum(1 for k in todo if cache.get(k))
    return dict(asked=len(todo), found=found, no_block=len(todo) - found - len(errors), failed=len(errors),
                errors=errors[:5])


def save_cache(cache: dict[str, str | None], path: Path | None = None) -> None:
    path = path or cache_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(cache, sort_keys=True))
    tmp.replace(path)


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="aptf-fiber", description=(__doc__ or "").split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("reduce", help="FCC BDC fiber zip -> the reference file (config.example/ by default)")
    r.add_argument("zip", type=Path)
    r.add_argument("--out", type=Path, default=settings.ROOT / "config.example" / FILE)
    sub.add_parser("blocks", help="look up the census block of every located place not cached yet")
    sub.add_parser("show", help="fiber counts over the places in the database")
    a = ap.parse_args(argv)
    if a.cmd == "reduce":
        rows = reduce_zip(a.zip)
        write_reference(a.out, rows, a.zip.name)
        print(f"{len(rows)} rows, {len(set(x['block'] for x in rows))} blocks -> {a.out}")
        return
    conn = sqlite3.connect(settings.DB_PATH)
    places = conn.execute("SELECT address, lat, lon FROM places WHERE lat IS NOT NULL").fetchall()
    if a.cmd == "blocks":
        cache = load_cache()
        print(f"{len(places)} located places; looking up the blocks not in {cache_path()}")
        print(fill([(la, lo) for _, la, lo in places], cache, save=save_cache))
        return
    blocks, counties = load_blocks()
    cache = load_cache()
    n: dict[str, int] = defaultdict(int)
    prov: dict[str, int] = defaultdict(int)
    for _, la, lo in places:
        f = fiber_for(la, lo, cache, blocks, counties)
        n["unknown" if f is None else "fiber" if f else "no fiber"] += 1
        for p in f or []:
            prov[p["provider"]] += 1
    print(dict(n), dict(sorted(prov.items(), key=lambda x: -x[1])))


if __name__ == "__main__":
    main()
