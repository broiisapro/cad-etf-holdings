#!/bin/bash
# Open, update or close the single tracking issue for a failing workflow run.
#
# Usage:
#   ops/alert_issue.sh open  KEY TITLE RUN_URL
#   ops/alert_issue.sh close KEY TITLE RUN_URL
#
#   KEY      short stable identifier for the alert (for example "collect")
#   TITLE    issue title used when the alert issue is first created
#   RUN_URL  link to the failing or recovering workflow run
#
# Uses the gh CLI with GITHUB_TOKEN (the workflow job token). There is at most
# one open issue per KEY, labelled ops-alert and carrying a hidden key marker
# in its body. A missing label is created; if that fails too, the issue is
# opened without it, because an alert without a label beats no alert. An
# unlabelled issue counts only when the workflow's own account opened it:
# anybody can paste a marker into a public issue.
#
# The first failure creates the issue and adds a comment with the run link and
# UTC date; later failures add another comment to the same issue instead of
# opening a new one. Repeating open for a run that is already recorded is a
# no-op. close comments "recovered in <run>" and closes the open
# issue; with no open issue it does nothing. Both commands are idempotent.
#
# The private data repository is never read or printed here (D77).
set -euo pipefail

usage() {
    echo "usage: ops/alert_issue.sh open|close KEY TITLE RUN_URL" >&2
    exit 2
}

fail() {
    echo "etfh: error: $*" >&2
    exit 2
}

if [ "$#" -ne 4 ]; then
    usage
fi

ACTION="$1"
KEY="$2"
TITLE="$3"
RUN_URL="$4"

case "$ACTION" in
    open | close) ;;
    *) usage ;;
esac

case "$KEY" in
    "" | *[!A-Za-z0-9._-]*) fail "KEY must contain only letters, digits, '.', '_' or '-': '$KEY'" ;;
esac
if [ -z "$TITLE" ]; then
    fail "TITLE must not be empty"
fi
case "$RUN_URL" in
    https://*) ;;
    *) fail "RUN_URL must start with https://, got '$RUN_URL'" ;;
esac
if [ -z "${GITHUB_TOKEN:-}" ]; then
    fail "GITHUB_TOKEN is not set (the workflow passes the job token)"
fi
if ! command -v gh >/dev/null 2>&1; then
    fail "gh CLI is not on PATH"
fi

LABEL="ops-alert"
RUN_DATE="${ALERT_DATE:-$(date -u +%Y-%m-%d)}"
KEY_MARKER="<!-- ops-alert key: $KEY -->"
FAILURE_MARKER="<!-- ops-alert failure: $RUN_URL -->"
RECOVERY_MARKER="<!-- ops-alert recovery: $RUN_URL -->"

# Print the number of the open alert issue carrying this key's marker.
find_open_issue() {
    gh issue list --state open --limit 1000 --json number,body,labels,author \
        --jq "([.[] | select(.body | contains(\"$KEY_MARKER\"))
            | select(any(.labels[]; .name == \"$LABEL\") or .author.login == \"app/github-actions\")]
            | .[0].number) // empty"
}

# Create the alert issue with body $1 and print its URL. gh refuses an unknown
# label before it creates anything, so trying again cannot leave two issues.
create_issue() {
    if gh issue create --title "$TITLE" --body "$1" --label "$LABEL"; then
        return 0
    fi
    echo "etfh: warning: could not open the alert with label $LABEL; creating the label" >&2
    if gh label create "$LABEL" --color d93f0b --description "Automated failure alerts" >&2 &&
        gh issue create --title "$TITLE" --body "$1" --label "$LABEL"; then
        return 0
    fi
    echo "etfh: warning: opening the alert without label $LABEL" >&2
    gh issue create --title "$TITLE" --body "$1"
}

if [ "$ACTION" = "open" ]; then
    number="$(find_open_issue)"
    if [ -z "$number" ]; then
        body="Automated alert for the \`$KEY\` workflow.

This issue is maintained by \`ops/alert_issue.sh\`. New failing runs are added as comments with the run link and date; it closes automatically when a run succeeds again.

$KEY_MARKER"
        url="$(create_issue "$body")"
        number="${url##*/}"
        case "$number" in
            "" | *[!0-9]*) fail "could not determine the issue number from gh output: $url" ;;
        esac
    else
        comments="$(gh issue view "$number" --comments)"
        if printf '%s\n' "$comments" | grep -Fq -- "$FAILURE_MARKER"; then
            echo "etfh: alert '$KEY' already records failure $RUN_URL in issue #$number"
            exit 0
        fi
    fi
    gh issue comment "$number" --body "Failed run on $RUN_DATE: $RUN_URL

$FAILURE_MARKER" >/dev/null
    echo "etfh: recorded failure $RUN_URL in alert issue #$number"
else
    number="$(find_open_issue)"
    if [ -z "$number" ]; then
        echo "etfh: no open alert for '$KEY'"
        exit 0
    fi
    comments="$(gh issue view "$number" --comments)"
    if ! printf '%s\n' "$comments" | grep -Fq -- "$RECOVERY_MARKER"; then
        gh issue comment "$number" --body "recovered in $RUN_URL

$RECOVERY_MARKER" >/dev/null
    fi
    gh issue close "$number" --reason completed >/dev/null
    echo "etfh: closed alert issue #$number ($RUN_URL)"
fi
