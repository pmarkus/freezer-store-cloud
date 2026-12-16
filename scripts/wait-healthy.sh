#!/usr/bin/env bash
# Waits for the freshly started deploy container to answer GET /health. Used by `make _deploy`.
#
# Exit status:
#   0  /health answered
#   1  DEPLOY_TIMEOUT seconds passed without an answer (the caller rolls back)
#   2  the container stopped (state exited, dead or restarting, the last being a crash loop under
#      --restart unless-stopped): fails at once, the wait is not spent
#
# Environment:
#   CONTAINER         container name (required)
#   PORT              host port that serves /health (required)
#   DEPLOY_TIMEOUT    seconds to wait in total (default 1800)
#   DEPLOY_POLL       seconds between checks (default 2)
#   DOCKER, CURL      command names, overridable for tests (default docker, curl)
set -u

CONTAINER="${CONTAINER:?CONTAINER is required}"
PORT="${PORT:?PORT is required}"
DEPLOY_TIMEOUT="${DEPLOY_TIMEOUT:-1800}"
DEPLOY_POLL="${DEPLOY_POLL:-2}"
DOCKER="${DOCKER:-docker}"
CURL="${CURL:-curl}"

[[ $DEPLOY_TIMEOUT =~ ^[0-9]+$ ]] || { echo "wait-healthy: DEPLOY_TIMEOUT must be a whole number of seconds" >&2; exit 2; }
[[ $DEPLOY_POLL =~ ^[0-9]+([.][0-9]+)?$ ]] || { echo "wait-healthy: DEPLOY_POLL must be a number of seconds" >&2; exit 2; }

start="$(date +%s%N)"
while :; do
    if "$CURL" -fsS "http://127.0.0.1:$PORT/health" >/dev/null 2>&1; then
        exit 0
    fi
    state="$("$DOCKER" container inspect -f '{{.State.Status}}' "$CONTAINER" 2>/dev/null || echo unknown)"
    case "$state" in
        exited|dead|restarting)
            echo "wait-healthy: container $CONTAINER is $state; not waiting for /health" >&2
            exit 2
            ;;
    esac
    elapsed=$(( ($(date +%s%N) - start) / 1000000000 ))   # whole seconds, from a nanosecond clock
    if [ "$elapsed" -ge "$DEPLOY_TIMEOUT" ]; then
        echo "wait-healthy: no answer on /health after ${DEPLOY_TIMEOUT}s" >&2
        exit 1
    fi
    sleep "$DEPLOY_POLL"
done
