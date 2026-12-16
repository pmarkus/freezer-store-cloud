#!/usr/bin/env bash
# Auto-deploy poller for the store repo. Runs in the foreground: Ctrl-C, SIGTERM or closing the
# terminal (SIGHUP) stops it and any deploy or sleep it is running. See README "Watch for new commits".
#
# Environment:
#   WATCH_INTERVAL    seconds between checks (default 10)
#   WATCH_DEPLOY_CMD  command run to deploy (default "make deploy"); split on whitespace, never eval'd
#   WATCH_ONCE=1      check once and exit (exit 1 if that deploy failed)
set -u

WATCH_INTERVAL="${WATCH_INTERVAL:-10}"
WATCH_DEPLOY_CMD="${WATCH_DEPLOY_CMD:-make deploy}"
WATCH_ONCE="${WATCH_ONCE:-0}"

log() { printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"; }
die() { log "error: $*"; exit 2; }

child=""
on_signal() {
    log "stopping on signal"
    if [ -n "$child" ]; then
        kill -TERM "$child" 2>/dev/null
        wait "$child" 2>/dev/null
    fi
    exit 130
}
trap on_signal HUP INT TERM

# Run "$@" in the background and wait for it, so that a trapped signal is handled at once.
run_child() {
    "$@" &
    child=$!
    wait "$child"
    local rc=$?
    child=""
    return "$rc"
}

[[ $WATCH_INTERVAL =~ ^[0-9]+([.][0-9]+)?$ ]] || die "WATCH_INTERVAL must be a number of seconds"
git rev-parse --git-dir >/dev/null 2>&1 || die "not a git checkout"
git remote get-url origin >/dev/null 2>&1 || die "no origin remote"

branch=""
default_ref="$(git symbolic-ref --quiet --short refs/remotes/origin/HEAD 2>/dev/null || true)"
branch="${default_ref#origin/}"
[ -n "$branch" ] || branch="main"

current="$(git symbolic-ref --quiet --short HEAD 2>/dev/null || true)"
[ "$current" = "$branch" ] || die "checked out on '${current:-detached HEAD}', not the default branch '$branch'"
[ -z "$(git status --porcelain)" ] || die "checkout is dirty; commit or stash first"

read -r -a deploy_cmd <<< "$WATCH_DEPLOY_CMD"
[ "${#deploy_cmd[@]}" -gt 0 ] || die "WATCH_DEPLOY_CMD is empty"

last_ok="$(git rev-parse HEAD)"     # the version this checkout is running
last_failed=""                      # remote SHA whose deploy failed; retried only when it changes
log "watching origin/$branch every ${WATCH_INTERVAL}s; running $last_ok"

check_once() {
    local remote target rc
    remote="$(git ls-remote origin "refs/heads/$branch" 2>/dev/null | cut -f1)"
    if [ -z "$remote" ]; then
        log "check: could not read origin/$branch; will retry"
        return 0
    fi
    target="$remote"
    if [ "$target" = "$last_ok" ]; then
        log "check: $target unchanged"
        return 0
    fi
    if [ "$target" = "$last_failed" ]; then
        log "check: $target already failed to deploy; waiting for a new commit"
        return 0
    fi
    if ! git fetch --quiet origin "$branch" 2>/dev/null; then
        log "check: fetch failed; will retry"
        return 0
    fi
    if ! git merge-base --is-ancestor "$last_ok" "$target" 2>/dev/null; then
        log "check: $target is not a fast-forward of $last_ok; refusing to deploy"
        last_failed="$target"
        return 0
    fi
    log "action: deploy $target (running $last_ok)"
    rc=0
    run_child "${deploy_cmd[@]}" || rc=$?
    if [ "$rc" -eq 0 ]; then
        last_ok="$target"
        log "result: deployed $target"
        return 0
    fi
    last_failed="$target"
    log "result: deploy of $target failed (exit $rc); keeping the running version, retry on the next commit"
    return "$rc"
}

if [ "$WATCH_ONCE" = "1" ]; then
    check_once
    exit $?
fi

while :; do
    check_once || true
    run_child sleep "$WATCH_INTERVAL"
done
