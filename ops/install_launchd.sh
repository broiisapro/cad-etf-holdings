#!/bin/bash
# Install the scheduled launchd job for cad-etf-holdings.
#
# Usage: ops/install_launchd.sh [--mode collect | --mode sync DATA_CHECKOUT]
#
# Default mode (collect) substitutes the __REPO__ and __HOME__ placeholders in
# ops/launchd/com.etfh.collect.plist, writes the result to
# ~/Library/LaunchAgents/com.etfh.collect.plist and prints the launchctl
# command to load it. launchd then runs ops/collect_guard.sh every 30 minutes
# and at login; the guard runs the collection at most once per local day
# (first chance after 18:00, or immediately when a day was missed, D64), so a
# sleeping or restarted laptop still collects.
#
# --mode sync DATA_CHECKOUT installs the same LaunchAgent label using
# ops/launchd/com.etfh.collect-sync.plist: the guard runs
# ops/sync_from_data_repo.sh DATA_CHECKOUT <repo>/raw instead, pulling what
# Actions collected into the private data repository (D77, D92). DATA_CHECKOUT
# must be an existing git clone of that repository. The job is never loaded
# automatically, and switching the human's Mac to sync mode is a human step.
set -euo pipefail

usage() {
    echo "usage: $0 [--mode collect | --mode sync DATA_CHECKOUT]" >&2
    exit 2
}

MODE=collect
DATA_CHECKOUT=""
if [ "$#" -eq 0 ]; then
    MODE=collect
elif [ "$1" = "--mode" ] && [ "$#" -ge 2 ]; then
    MODE="$2"
    shift 2
    case "$MODE" in
        collect)
            if [ "$#" -ne 0 ]; then
                usage
            fi
            ;;
        sync)
            if [ "$#" -ne 1 ]; then
                usage
            fi
            DATA_CHECKOUT="$1"
            case "$DATA_CHECKOUT" in
                /*) ;;
                *) DATA_CHECKOUT="$PWD/$DATA_CHECKOUT" ;;
            esac
            if [ ! -d "$DATA_CHECKOUT" ]; then
                echo "etfh: error: data checkout not found: $DATA_CHECKOUT" >&2
                exit 2
            fi
            if ! git -C "$DATA_CHECKOUT" rev-parse --git-dir >/dev/null 2>&1; then
                echo "etfh: error: $DATA_CHECKOUT is not a git checkout" >&2
                exit 2
            fi
            ;;
        *)
            echo "etfh: error: unknown mode '$MODE' (expected collect or sync)" >&2
            exit 2
            ;;
    esac
else
    usage
fi

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [ "$MODE" = "sync" ]; then
    SOURCE="$REPO/ops/launchd/com.etfh.collect-sync.plist"
else
    SOURCE="$REPO/ops/launchd/com.etfh.collect.plist"
fi
TARGET_DIR="$HOME/Library/LaunchAgents"
TARGET="$TARGET_DIR/com.etfh.collect.plist"
LOG_DIR="$HOME/Library/Logs/etfh"

REPO_ESC="${REPO//&/\\&}"
HOME_ESC="${HOME//&/\\&}"
DATA_ESC="${DATA_CHECKOUT//&/\\&}"

mkdir -p "$TARGET_DIR" "$LOG_DIR"
if [ "$MODE" = "sync" ]; then
    sed -e "s|__REPO__|$REPO_ESC|g" -e "s|__HOME__|$HOME_ESC|g" \
        -e "s|__DATA_CHECKOUT__|$DATA_ESC|g" "$SOURCE" > "$TARGET"
    echo "Installed $TARGET (runs ops/collect_guard.sh --mode sync every 30 minutes and at login;"
    echo "the guard pulls $DATA_CHECKOUT and syncs its raw store once a day after 18:00 local time;"
    echo "logs in $LOG_DIR)"
else
    sed -e "s|__REPO__|$REPO_ESC|g" -e "s|__HOME__|$HOME_ESC|g" "$SOURCE" > "$TARGET"
    echo "Installed $TARGET (runs ops/collect_guard.sh every 30 minutes and at login;"
    echo "the guard collects once a day after 18:00 local time; logs in $LOG_DIR)"
fi
echo "Load it with:"
echo "  launchctl bootstrap gui/$(id -u) \"$TARGET\""
echo "Unload it with:"
echo "  launchctl bootout gui/$(id -u) \"$TARGET\""
