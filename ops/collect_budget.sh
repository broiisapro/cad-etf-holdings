#!/bin/bash
# Time budgets shared by ops/actions_collect.sh and ops/run_collect.sh.
#
# Sourced, not run. The daily pass takes most of a run and grows with the
# universe (each Evolve fund costs two requests at the recorded 10-second
# interval: its product page, which the metrics pass reuses, and its holdings
# file), so the quarterly pass gets what is left of the target instead of a
# fixed number. With the build and QA after it, a run aims at about 30 minutes
# and stays clear of the workflow's 45-minute limit.

# A safety net for the daily pass, not its normal length: a very slow host must
# not use up the job before the first push.
DAILY_MAX_MINUTES=25
# The quarterly pass should end this many minutes after the script started.
QUARTERLY_END_MINUTE=27
# Every run makes some quarterly progress even after a slow daily pass ...
QUARTERLY_MIN_MINUTES=5
# ... unless the daily pass was so slow that the build needs the time.
QUARTERLY_LATEST_START_MINUTE=33

# quarterly_minutes ELAPSED_SECONDS: print the budget in whole minutes.
quarterly_minutes() {
    local elapsed=$(($1 / 60))
    local minutes=$((QUARTERLY_END_MINUTE - elapsed))
    if [ "$elapsed" -ge "$QUARTERLY_LATEST_START_MINUTE" ]; then
        minutes=0
    elif [ "$minutes" -lt "$QUARTERLY_MIN_MINUTES" ]; then
        minutes="$QUARTERLY_MIN_MINUTES"
    fi
    echo "$minutes"
}
