#!/bin/bash
# Sleep-proof daily guard for cad-etf-holdings (D64).
#
# launchd runs this every 30 minutes and at login. It starts the day's pass at
# most once per local calendar day: the first chance at or after 18:00 local
# time, or immediately when the previous day was missed. A calendar-only
# trigger proved unreliable on a laptop (sleep, restarts), so the schedule is a
# poll and this guard is the "once a day" decision.
#
# Usage: ops/collect_guard.sh [--mode collect | --mode sync DATA_CHECKOUT]
#
# No arguments (the default, installed for collection) runs ops/run_collect.sh.
# --mode sync DATA_CHECKOUT runs ops/sync_from_data_repo.sh DATA_CHECKOUT
# <repo>/raw instead, so the Mac consumes the data repository Actions collects
# into behind the same once-a-day guard (D77, D92).
#
# The day is stamped only when the run reported at least one source/fund
# fetched or confirmed unchanged (a line starting "fetched " or "unchanged ")
# or, in sync mode, at least one successful sync (a line starting "synced ",
# printed only after verify-raw and sync-raw succeed). A network outage
# therefore leaves the day open and the next 30-minute run retries. The guard
# always exits 0 so launchd does not mark the job as failed for a collection
# problem; the run's own output and the guard log carry the details.
#
# State: <repo>/.cache/etfh/last-collect-date
# Log:   ${ETFH_LOG_DIR:-$HOME/Library/Logs/etfh}/guard.log
#
# ETFH_GUARD_NOW="YYYY-MM-DD HH:MM" replaces the wall clock. It exists for the
# hermetic tests in tests/test_ops.py; production runs never set it.
set -euo pipefail

MODE=collect
DATA_CHECKOUT=""
if [ "$#" -gt 0 ]; then
    if [ "$1" != "--mode" ] || [ "$#" -lt 2 ]; then
        echo "usage: $0 [--mode collect | --mode sync DATA_CHECKOUT]" >&2
        exit 2
    fi
    MODE="$2"
    case "$MODE" in
        collect)
            if [ "$#" -ne 2 ]; then
                echo "etfh-guard: error: --mode collect takes no extra arguments" >&2
                exit 2
            fi
            ;;
        sync)
            if [ "$#" -ne 3 ]; then
                echo "etfh-guard: error: --mode sync requires DATA_CHECKOUT" >&2
                exit 2
            fi
            DATA_CHECKOUT="$3"
            ;;
        *)
            echo "etfh-guard: error: unknown mode '$MODE' (expected collect or sync)" >&2
            exit 2
            ;;
    esac
fi

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
STATE_DIR="$REPO/.cache/etfh"
STAMP="$STATE_DIR/last-collect-date"
LOG_DIR="${ETFH_LOG_DIR:-$HOME/Library/Logs/etfh}"
LOG="$LOG_DIR/guard.log"
START_HOUR=18

if [ -n "${ETFH_GUARD_NOW:-}" ]; then
    NOW="$ETFH_GUARD_NOW"
else
    NOW="$(date '+%Y-%m-%d %H:%M')"
fi
TODAY="${NOW%% *}"
CLOCK="${NOW#* }"
HOUR="${CLOCK%%:*}"
case "$TODAY" in
    [0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]) ;;
    *)
        echo "etfh-guard: error: ETFH_GUARD_NOW must be 'YYYY-MM-DD HH:MM', got '$NOW'" >&2
        exit 2
        ;;
esac
case "$HOUR" in
    '' | *[!0-9]*)
        echo "etfh-guard: error: ETFH_GUARD_NOW has no numeric hour, got '$NOW'" >&2
        exit 2
        ;;
esac
HOUR=$((10#$HOUR))

# BSD date (macOS) speaks -j -f; GNU date falls back to -d.
yesterday_of() {
    local day="$1"
    if date -j -f "%Y-%m-%d" "$day" "+%Y-%m-%d" >/dev/null 2>&1; then
        date -j -v-1d -f "%Y-%m-%d" "$day" "+%Y-%m-%d"
    else
        date -d "$day -1 day" "+%Y-%m-%d"
    fi
}
YESTERDAY="$(yesterday_of "$TODAY")"
LAST="$(cat "$STAMP" 2>/dev/null || echo none)"

mkdir -p "$LOG_DIR"
log() { echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) $*" >>"$LOG"; }

if [ "$LAST" = "$TODAY" ]; then
    exit 0
fi
if [ "$LAST" = "$YESTERDAY" ] && [ "$HOUR" -lt "$START_HOUR" ]; then
    exit 0
fi

if [ "$MODE" = "sync" ]; then
    log "starting sync (last=$LAST, now=$NOW, data=$DATA_CHECKOUT)"
else
    log "starting collection (last=$LAST, now=$NOW)"
fi
OUTPUT="$(mktemp "${TMPDIR:-/tmp}/etfh-guard.XXXXXX")"
trap 'rm -f "$OUTPUT"' EXIT
rc=0
if [ "$MODE" = "sync" ]; then
    bash "$REPO/ops/sync_from_data_repo.sh" "$DATA_CHECKOUT" "$REPO/raw" >"$OUTPUT" 2>&1 || rc=$?
else
    bash "$REPO/ops/run_collect.sh" >"$OUTPUT" 2>&1 || rc=$?
fi
cat "$OUTPUT"
count="$(grep -cE '^(fetched|unchanged|synced) ' "$OUTPUT" || true)"
mkdir -p "$STATE_DIR"
if [ "${count:-0}" -gt 0 ]; then
    printf '%s\n' "$TODAY" >"$STAMP"
    if [ "$MODE" = "sync" ]; then
        log "done rc=$rc; $count sync(es) reported; stamped $TODAY"
    else
        log "done rc=$rc; $count source/fund pair(s) fetched or unchanged; stamped $TODAY"
    fi
else
    if [ "$MODE" = "sync" ]; then
        log "done rc=$rc; nothing synced, not stamped; retry in 30 min"
    else
        log "done rc=$rc; nothing fetched (network down?), not stamped; retry in 30 min"
    fi
fi
exit 0
