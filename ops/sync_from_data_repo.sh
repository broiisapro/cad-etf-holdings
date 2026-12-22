#!/bin/bash
# Pull the private data repository and sync its raw store into this checkout.
#
# Usage: ops/sync_from_data_repo.sh DATA_CHECKOUT RAW_DIR
#
# The Mac is a consumer of the data repository Actions collects into (D77,
# D92): pull the data checkout fast-forward only, verify its raw store, copy
# missing file/sidecar pairs into RAW_DIR without overwriting anything (a
# conflicting destination file is reported and the run exits non-zero), then
# rebuild the dataset and report QA exactly like ops/run_collect.sh.
#
# Invoked by ops/collect_guard.sh in sync mode (installed by
# ops/install_launchd.sh --mode sync DATA_CHECKOUT) or by hand. Loads
# <repo>/.env when present so launchd sees the same settings as collection,
# uses the same uv search list as ops/run_collect.sh and never echoes secret
# values. The QA exit status is the script's exit status, so the job fails
# exactly when QA fails.
set -euo pipefail

usage() {
    echo "usage: $0 DATA_CHECKOUT RAW_DIR" >&2
    exit 2
}

if [ "$#" -ne 2 ]; then
    usage
fi

CALLER_PWD="$PWD"
abs_path() {
    case "$1" in
        /*) printf '%s\n' "$1" ;;
        *) printf '%s/%s\n' "$CALLER_PWD" "$1" ;;
    esac
}
DATA_CHECKOUT="$(abs_path "$1")"
RAW_DIR="$(abs_path "$2")"

if [ ! -d "$DATA_CHECKOUT" ]; then
    echo "etfh: error: data checkout not found: $DATA_CHECKOUT" >&2
    exit 2
fi
if ! git -C "$DATA_CHECKOUT" rev-parse --git-dir >/dev/null 2>&1; then
    echo "etfh: error: $DATA_CHECKOUT is not a git checkout" >&2
    exit 2
fi
if [ -e "$RAW_DIR" ] && [ ! -d "$RAW_DIR" ]; then
    echo "etfh: error: raw store path is not a directory: $RAW_DIR" >&2
    exit 2
fi

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# launchd starts jobs with a minimal PATH, so add the directories uv commonly
# lives in (uv's installer, cargo, Homebrew on Apple Silicon and Intel).
# ETFH_UV_DIRS replaces that list; an empty value skips the search, which lets
# a test run against a PATH it controls without probing the host.
UV_DIRS="${ETFH_UV_DIRS-$HOME/.local/bin:$HOME/.cargo/bin:/opt/homebrew/bin:/usr/local/bin}"
if [ -n "$UV_DIRS" ]; then
    export PATH="$UV_DIRS:${PATH}"
fi

cd "$REPO"

if ! command -v uv >/dev/null 2>&1; then
    if [ -n "$UV_DIRS" ]; then
        echo "etfh: error: uv is not on PATH (looked in $UV_DIRS and the inherited PATH); install uv or add its directory to PATH" >&2
    else
        echo "etfh: error: uv is not on PATH; install uv or add its directory to PATH" >&2
    fi
    exit 2
fi

if [ -f "$REPO/.env" ]; then
    set -a
    . "$REPO/.env"
    set +a
fi

echo "etfh: sync start $(date -u +%Y-%m-%dT%H:%M:%SZ) data=$DATA_CHECKOUT"
git -C "$DATA_CHECKOUT" pull --ff-only

DATA_RAW="$DATA_CHECKOUT/raw"
uv run etfh verify-raw --raw "$DATA_RAW"

SYNC_STATUS=0
uv run etfh sync-raw --from "$DATA_RAW" --to "$RAW_DIR" || SYNC_STATUS=$?
if [ "$SYNC_STATUS" -ne 0 ]; then
    echo "etfh: error: sync-raw exited $SYNC_STATUS; conflicts are reported above and never overwritten" >&2
    exit "$SYNC_STATUS"
fi
echo "synced raw from $DATA_CHECKOUT to $RAW_DIR"

BUILD_ARGS=(--raw "$RAW_DIR" --out "$REPO/build")
if [ "${ETFH_OPENFIGI:-0}" = "1" ]; then
    BUILD_ARGS+=(--openfigi)
fi
uv run etfh build "${BUILD_ARGS[@]}" || {
    echo "etfh: warning: build exited $?; continuing to QA" >&2
}

QA_STATUS=0
uv run etfh qa --db "$REPO/build/etfh.duckdb" || QA_STATUS=$?
echo "etfh: sync done $(date -u +%Y-%m-%dT%H:%M:%SZ) qa_exit=$QA_STATUS"
exit "$QA_STATUS"
