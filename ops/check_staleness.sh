#!/bin/bash
# Fail a scheduled run when the data repository's newest data date has not
# moved for too long. It runs after the collection, on what that left behind,
# so a stale store is reported but never keeps the daily files from being
# fetched (issue #261).
#
# Usage: ops/check_staleness.sh DATA_CHECKOUT [TODAY]
#
#   DATA_CHECKOUT  checkout of the private data repository with raw/ in the
#                  standard raw/<issuer>/<ticker>/<YYYY-MM-DD>/ layout
#   TODAY          YYYY-MM-DD; defaults to today in America/Toronto
#
# Only dates the issuer stated count (as_of_hint in the sidecar). A file without
# one, such as a quarterly PDF, is stored under the day it was fetched and says
# nothing about how current the data is. Dates after TODAY are ignored.
#
# The age is counted in business days, Monday to Friday, so a weekend adds
# nothing. The limit of 4 replaces a holiday calendar: 1 day for the normal
# publication lag, 2 for the longest run of TSX weekday closures (Christmas and
# Boxing Day; New Year and Good Friday close one day each) and 1 for a file
# that comes out a day late.
#
# A stale store, or one without any stated date, exits 1 with a clear message
# and an Actions ::error:: annotation so the collect job and its failure alert
# both go red. Written for Linux and macOS: no GNU-only options, no `date -d`.
set -euo pipefail

usage() {
    echo "usage: ops/check_staleness.sh DATA_CHECKOUT [TODAY]" >&2
    exit 2
}

fail() {
    echo "etfh: error: $*" >&2
    exit 2
}

if [ "$#" -lt 1 ] || [ "$#" -gt 2 ]; then
    usage
fi

DATA_ARG="$1"
TODAY="${2:-}"
DATE_RE='^[0-9]{4}-[0-9]{2}-[0-9]{2}$'
LIMIT_BUSINESS_DAYS=4

if [ ! -d "$DATA_ARG" ]; then
    fail "data checkout not found: $DATA_ARG"
fi
DATA="$(cd "$DATA_ARG" && pwd)"
RAW="$DATA/raw"

if [ -z "$TODAY" ]; then
    TODAY="$(TZ=America/Toronto date +%Y-%m-%d)"
fi
if ! printf '%s\n' "$TODAY" | grep -Eq "$DATE_RE"; then
    fail "TODAY must be YYYY-MM-DD, got '$TODAY'"
fi

# Days since 1970-01-01 for a proleptic Gregorian date (days_from_civil), in
# integer bash arithmetic so the script runs unchanged on Linux and macOS.
days_from_civil() {
    local y=$((10#$1)) m=$((10#$2)) d=$((10#$3))
    if [ "$m" -le 2 ]; then
        y=$((y - 1))
    fi
    local era=$(((y >= 0 ? y : y - 399) / 400))
    local yoe=$((y - era * 400))
    local mp=$((m + (m > 2 ? -3 : 9)))
    local doy=$(((153 * mp + 2) / 5 + d - 1))
    local doe=$((yoe * 365 + yoe / 4 - yoe / 100 + doy))
    echo $((era * 146097 + doe - 719468))
}

# Weekdays after day number $1 up to and including day number $2.
business_days_between() {
    local day count=0 weekday
    for ((day = $1 + 1; day <= $2; day++)); do
        # 1970-01-01 was a Thursday; 0 = Sunday, 6 = Saturday.
        weekday=$(((day + 4) % 7))
        if [ "$weekday" -ne 0 ] && [ "$weekday" -ne 6 ]; then
            count=$((count + 1))
        fi
    done
    echo "$count"
}

NEWEST=""
if [ -d "$RAW" ]; then
    # find reports grep's "no match" as a failure; an empty result is handled below.
    NEWEST="$(
        { find "$RAW" -mindepth 4 -maxdepth 4 -type f -name '*.meta.json' \
            -exec grep -hoE '"as_of_hint": *"[0-9]{4}-[0-9]{2}-[0-9]{2}"' {} + || true; } |
            sed -e 's/"$//' -e 's/.*"//' |
            awk -v today="$TODAY" '($0 "") <= (today "")' | sort | tail -n 1
    )"
fi

if [ -z "$NEWEST" ]; then
    echo "etfh: error: stale collection: no file with a stated data date up to $TODAY found under $DATA/raw (expected raw/<issuer>/<ticker>/<YYYY-MM-DD>/*.meta.json)" >&2
    echo "::error::staleness check failed: the data repository has no data date up to $TODAY"
    exit 1
fi

NEWEST_DAYS="$(days_from_civil "${NEWEST:0:4}" "${NEWEST:5:2}" "${NEWEST:8:2}")"
TODAY_DAYS="$(days_from_civil "${TODAY:0:4}" "${TODAY:5:2}" "${TODAY:8:2}")"
AGE="$(business_days_between "$NEWEST_DAYS" "$TODAY_DAYS")"
if [ "$AGE" -gt "$LIMIT_BUSINESS_DAYS" ]; then
    echo "etfh: error: stale collection: newest data date in the data repository is $NEWEST, $AGE business days before $TODAY (limit is $LIMIT_BUSINESS_DAYS)" >&2
    echo "::error::staleness check failed: newest data date is $NEWEST ($AGE business days old on $TODAY)"
    exit 1
fi

echo "etfh: collection freshness ok: newest data date $NEWEST is $AGE business day(s) before $TODAY"
