#!/bin/bash
# Daily collection for the scheduled GitHub Actions workflow (FR-2.3).
#
# Usage: ops/actions_collect.sh DATA_CHECKOUT [DATE]
#
#   DATA_CHECKOUT  a checkout of the private data repository
#                  (broiisapro/cad-etf-holdings-data by default); raw files and
#                  their sidecars live under <DATA_CHECKOUT>/raw and are
#                  committed and pushed there, never to this repository (D77).
#   DATE           YYYY-MM-DD; defaults to today in America/Toronto.
#
# Order: daily holdings and fund metrics, verify, push; quarterly disclosures
# that are due within a time budget (ops/collect_budget.sh), verify, push; then
# rebuild the dataset from that store and report QA. The first push happens
# before the quarterly pass and both before the build, so neither a timeout nor
# a QA failure loses collected files. <DATA_CHECKOUT>/.etfh/quarterly_checks.json
# holds the last check date of every quarterly fund and is committed with the
# raw files, so it survives between runs. The QA
# markdown report is appended to $GITHUB_STEP_SUMMARY when the runner sets it;
# derived aggregates go to $RUNNER_TEMP/aggregates for the workflow artifact.
#
# Before the build, `etfh sources --health` says how current every daily source
# is (counts and dates only); the table goes to the job summary. When the
# workflow also sets ETFH_RUN_URL and GITHUB_TOKEN, ops/alert_issue.sh keeps one
# tracking issue per stale or partly delivering source (key source-<id>) and
# closes it on recovery. Such a source alone does not turn the run red, so a
# known outage cannot hide a new failure.
#
# Requires ETFH_USER_AGENT, ETFH_GIT_NAME and ETFH_GIT_EMAIL (repository
# variables in the workflow; identity is passed with `git -c`, so no git config
# is ever changed and D14 holds). Written for Linux and macOS: no GNU-only
# options, no `readlink -f`, no `date -d`.
set -euo pipefail

usage() {
    echo "usage: $0 DATA_CHECKOUT [DATE]" >&2
    exit 2
}

if [ "$#" -lt 1 ] || [ "$#" -gt 2 ]; then
    usage
fi

fail() {
    echo "etfh: error: $*" >&2
    exit 2
}

DATA_ARG="$1"
DATE="${2:-}"

if [ ! -d "$DATA_ARG" ]; then
    fail "data checkout not found: $DATA_ARG"
fi
DATA="$(cd "$DATA_ARG" && pwd)"

if [ -z "$DATE" ]; then
    DATE="$(TZ=America/Toronto date +%Y-%m-%d)"
fi
case "$DATE" in
    [0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]) ;;
    *) fail "DATE must be YYYY-MM-DD, got '$DATE'" ;;
esac

# Fail before collecting: the workflow checks the same names up front, this
# keeps the script safe when run by hand. Only the names are printed.
missing=()
for name in ETFH_USER_AGENT ETFH_GIT_NAME ETFH_GIT_EMAIL; do
    if [ -z "${!name:-}" ]; then
        missing+=("$name")
    fi
done
if [ "${#missing[@]}" -gt 0 ]; then
    fail "missing required environment variable(s): ${missing[*]}"
fi

if ! command -v uv >/dev/null 2>&1; then
    fail "uv is not on PATH; install uv (the workflow does this) or add it to PATH"
fi

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO"

# RUNNER_TEMP is set by GitHub Actions; the fallback keeps a hand-run usable
# without writing build output into the checkout.
RUNNER_TEMP="${RUNNER_TEMP:-${TMPDIR:-/tmp}/etfh-actions}"
BUILD_DIR="$RUNNER_TEMP/build"
AGGREGATES_DIR="$RUNNER_TEMP/aggregates"
mkdir -p "$BUILD_DIR" "$AGGREGATES_DIR"
RAW="$DATA/raw"
CHECK_LOG=".etfh/quarterly_checks.json"
. "$REPO/ops/collect_budget.sh"

# Commit and push what the pass before it collected (FR-2.3). Nothing to commit
# is fine (a re-run, or a day the issuers have not published yet). The data
# checkout may be a detached HEAD (actions/checkout of a second repository), so
# the push names the branch explicitly and falls back to the data repository's
# default. The quarterly check log goes with the raw files so the next runner
# knows what was already checked.
push_raw() {
    local label="$1" branch
    if [ ! -d "$RAW" ]; then
        echo "etfh: no raw directory under $DATA; nothing to commit"
        return 0
    fi
    git -C "$DATA" add -- raw
    if [ -f "$DATA/$CHECK_LOG" ]; then
        git -C "$DATA" add -- "$CHECK_LOG"
    fi
    if git -C "$DATA" diff --cached --quiet; then
        echo "etfh: no new raw files for $DATE ($label)"
        return 0
    fi
    git -C "$DATA" -c user.name="$ETFH_GIT_NAME" -c user.email="$ETFH_GIT_EMAIL" \
        commit -q -m "data: $label $DATE"
    branch="$(git -C "$DATA" rev-parse --abbrev-ref HEAD)"
    if [ "$branch" = "HEAD" ]; then
        branch="main"
    fi
    git -C "$DATA" push origin "HEAD:$branch"
    echo "etfh: pushed raw files for $DATE ($label) to $branch"
}

# A collector that crashes must not cost the files already on disk: note it,
# push what verifies, and turn the run red at the end.
COLLECT_FAILED=""
note_failure() {
    echo "etfh: warning: $1 exited $2; continuing with what was collected" >&2
    COLLECT_FAILED="$COLLECT_FAILED $1"
}

# One tracking issue per daily source that is stale (issue #250) or delivers only
# some of its funds (issue #261). alert_issue.sh comments once per distinct
# link, so the link of such a source names the ISO week, not the run: one comment
# a week however often the workflow runs. Its stdin is closed so that gh cannot
# swallow the rest of the report.
alert_sources() {
    local report="$1" line source_id title week_url status=0
    week_url="${ETFH_RUN_URL%/runs/*}/workflows/collect.yml?week=$(date -u +%G-W%V)"
    while IFS= read -r line; do
        case "$line" in
            "health: source="*) ;;
            *) continue ;;
        esac
        source_id="${line#health: source=}"
        source_id="${source_id%% *}"
        title="Daily source $source_id has stopped delivering"
        case "$line" in
            *" status=partial") title="Daily source $source_id delivers only some of its funds" ;;
        esac
        case "$line" in
            *" status=stale" | *" status=partial")
                ops/alert_issue.sh open "source-$source_id" "$title" "$week_url" </dev/null ||
                    status=1
                ;;
            *" status=ok")
                ops/alert_issue.sh close "source-$source_id" "$title" "$ETFH_RUN_URL" </dev/null ||
                    status=1
                ;;
        esac
    done <<<"$report"
    return "$status"
}

# Judged on today's date, also when an older DATE was collected.
report_sources() {
    local report table
    report="$(uv run etfh sources --health --raw "$RAW" --date today)" || return 1
    printf '%s\n' "$report"
    if [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then
        table="$(uv run etfh sources --health --raw "$RAW" --date today --format markdown)" ||
            return 1
        printf '%s\n\n' "$table" >> "$GITHUB_STEP_SUMMARY"
    fi
    if [ -n "${ETFH_RUN_URL:-}" ]; then
        alert_sources "$report" || return 1
    fi
}

echo "etfh: collect start $DATE data=$DATA $(date -u +%Y-%m-%dT%H:%M:%SZ)"
DAILY_LOG="$RUNNER_TEMP/collect-daily.log"
uv run etfh collect --kind daily --max-minutes "$DAILY_MAX_MINUTES" --date "$DATE" --raw "$RAW" |
    tee "$DAILY_LOG" || note_failure "collect-daily" "$?"
# A daily file that was not fetched today is gone tomorrow, so a daily pass
# that ran out of time is a failure to report, unlike the quarterly one.
if grep -q '^stopped: time budget' "$DAILY_LOG"; then
    note_failure "collect-daily" "early (time budget)"
fi
uv run etfh collect-aum --date "$DATE" --raw "$RAW" || note_failure "collect-aum" "$?"
uv run python -m etfh.rawcheck verify "$RAW"
push_raw "collect"

# The quarterly pass is the slow, resumable part, so it runs only after the
# daily files are safe, and only for the time that is left (bash counts SECONDS
# from the start of this script).
QUARTERLY_MINUTES="$(quarterly_minutes "$SECONDS")"
if [ "$QUARTERLY_MINUTES" -gt 0 ]; then
    echo "etfh: quarterly pass start, budget $QUARTERLY_MINUTES min, $((SECONDS / 60)) min elapsed"
    uv run etfh collect --kind quarterly --max-minutes "$QUARTERLY_MINUTES" \
        --date "$DATE" --raw "$RAW" || note_failure "collect-quarterly" "$?"
    uv run python -m etfh.rawcheck verify "$RAW"
    push_raw "collect quarterly"
else
    echo "etfh: quarterly pass skipped: $((SECONDS / 60)) min already elapsed"
fi

# Before the build, so a build failure cannot hide a source that went quiet.
report_sources || note_failure "source-health" "$?"

uv run etfh build --raw "$RAW" --out "$BUILD_DIR"

# QA exits 0 only when every errored file is excluded and reported; 3 means the
# informational unmatched gate fired. Either way the report is published and the
# derived aggregates still run, so the script's status carries QA's status.
QA_STATUS=0
if QA_REPORT="$(uv run etfh qa --db "$BUILD_DIR/etfh.duckdb" --format markdown)"; then
    QA_STATUS=0
else
    QA_STATUS=$?
fi
if [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then
    printf '%s\n' "$QA_REPORT" >> "$GITHUB_STEP_SUMMARY"
else
    printf '%s\n' "$QA_REPORT"
fi

uv run etfh export --db "$BUILD_DIR/etfh.duckdb" --out "$AGGREGATES_DIR" --asof "$DATE"

# A red run must say why in the log, not only in the step summary. The raw
# files were already pushed above (D77 order), so the message says that too.
if [ "$QA_STATUS" -ne 0 ]; then
    case "$QA_STATUS" in
        1) QA_REASON="database inconsistent or missing tables (an errored input is not accounted for as excluded)" ;;
        3) QA_REASON="unmatched-weight threshold exceeded (informational gate)" ;;
        *) QA_REASON="unexpected QA exit status" ;;
    esac
    echo "etfh: qa exited $QA_STATUS: $QA_REASON; raw files for $DATE were pushed before the build (D77)" >&2
    echo "::error::etfh qa exited $QA_STATUS: $QA_REASON; see the job summary for the publish-safe QA report"
fi

echo "etfh: collect done $DATE qa_exit=$QA_STATUS elapsed=$((SECONDS / 60))min"
if [ -n "$COLLECT_FAILED" ] && [ "$QA_STATUS" -eq 0 ]; then
    echo "::error::collection step(s) failed:$COLLECT_FAILED; the files collected before that were pushed"
    exit 1
fi
exit "$QA_STATUS"
