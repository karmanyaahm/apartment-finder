#!/usr/bin/env bash
# Refresh every source at once (design.md "Refresh presets"). Run from the repo on the box:
#   scripts/refresh.sh partial|full|full+airbnb [--dry-run]
# 1. snapshots the database (AGENTS.md rule 14), 2. starts one process per source in parallel (no Haiku reading, no
# follow-ups; logs in data/refresh-<ts>/), 3. when all have ended: `extract all` (Haiku, cached text free) and one
# `followup` (geocode, identity, estimates), serially.
#   partial      Redwood City to Mountain View (--partial: areas with partial_skip left out, no-yield own sites
#                left out); no portfolio, google_places or airbnb
#   full         every source and area except airbnb
#   full+airbnb  full plus airbnb
# Env: INTAKE (default "nix run .#intake --"), DBCMD ("nix run .#db --"), EXTRACT_USD (2.0).
set -uo pipefail

preset="${1:-}"; dry="${2:-}"
INTAKE="${INTAKE:-nix run .#intake --}"
DBCMD="${DBCMD:-nix run .#db --}"
case "$preset" in
  partial) srcs=(craigslist zillow apartments_com zumper furnishedfinder rentcafe direct prometheus blueground)
           flag=--partial ;;
  full) srcs=(craigslist zillow apartments_com zumper furnishedfinder rentcafe portfolio google_places direct
              prometheus blueground); flag= ;;
  full+airbnb) srcs=(craigslist zillow apartments_com zumper furnishedfinder rentcafe portfolio google_places direct
                     prometheus blueground airbnb); flag= ;;
  *) echo "usage: $0 partial|full|full+airbnb [--dry-run]" >&2; exit 64 ;;
esac
cd "$(dirname "$0")/.."

cmd_for() {  # the shell command of one source's process
  local s="$1" run="$INTAKE run $1 --reload --no-extract --no-followup $flag"
  case "$s" in
    zillow) echo "$run && $INTAKE zillow-detail --max-usd 1.0 && $INTAKE zillow-buildings --max-usd 0.5" ;;
    direct) echo "$run && $INTAKE render --max-usd 1.5 --parallel 12 $flag" ;;  # 12: see design.md "Refresh presets"
    prometheus) echo "$INTAKE prometheus $flag" ;;
    blueground) echo "$INTAKE blueground" ;;
    *) echo "$run" ;;
  esac
}

if [ "$dry" = --dry-run ]; then
  for s in "${srcs[@]}"; do echo "[parallel] $(cmd_for "$s")"; done
  echo "[serial]   $INTAKE extract all --max-usd ${EXTRACT_USD:-2.0}"; echo "[serial]   $INTAKE followup"
  exit 0
fi

ts="$(date -u +%Y%m%dT%H%M%SZ)"; logs="data/refresh-$ts"; mkdir -p "$logs"
echo "credit before: $($INTAKE credit)"
$DBCMD backup "data/backup-$ts.db" || { echo "snapshot failed: nothing started" >&2; exit 1; }
declare -A pid
for s in "${srcs[@]}"; do
  bash -c "$(cmd_for "$s")" >"$logs/$s.log" 2>&1 &
  pid[$s]=$!; echo "started $s (pid ${pid[$s]}) -> $logs/$s.log"
done
fail=()
for s in "${srcs[@]}"; do
  if wait "${pid[$s]}"; then echo "done   $s"; else echo "FAILED $s (exit $?): tail $logs/$s.log"; fail+=("$s"); fi
  grep -E "BLOCKED|WARNINGS|Traceback|database is locked" "$logs/$s.log" | head -5 | sed "s/^/  $s: /"
done
echo "serial: extract all, then followup"
$INTAKE extract all --max-usd "${EXTRACT_USD:-2.0}" >"$logs/extract.log" 2>&1 || echo "extract stopped: see $logs/extract.log"
$INTAKE followup 2>&1 | tee "$logs/followup.log"
echo "credit after: $($INTAKE credit)"
echo "snapshot data/backup-$ts.db; logs $logs; failed: ${fail[*]:-none}"
[ ${#fail[@]} -eq 0 ]
