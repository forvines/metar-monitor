#!/bin/bash
# Fast-forward the installed METAR map and retry an interrupted/failed restart.
# Never discard or stash local configuration or airport visit history.

REPO_DIR="$HOME/Projects/metar_monitor"
LOG_FILE="$REPO_DIR/logs/update.log"
SERVICE=metar-monitor.service

cd "$REPO_DIR" || exit 1
mkdir -p "$REPO_DIR/logs" || exit 1
touch "$LOG_FILE" || exit 1

log() {
    printf '%s: %s\n' "$(date -Is)" "$*" >> "$LOG_FILE"
}

fail() {
    log "ERROR: $*"
    printf 'METAR updater: %s\n' "$*" >&2
    exit 1
}

# Keep lock and receipts out of the working tree. The pending target is
# written before the merge, so a crash after fast-forward cannot hide a
# restart that still needs to happen on the next run.
LOCK_FILE=$(git rev-parse --git-path metar-update.lock 2>>"$LOG_FILE") || fail 'Not a Git checkout.'
PENDING_FILE=$(git rev-parse --git-path metar-update.pending 2>>"$LOG_FILE") || fail 'Cannot locate update state.'
APPLIED_FILE=$(git rev-parse --git-path metar-update.applied 2>>"$LOG_FILE") || fail 'Cannot locate update state.'
command -v flock >/dev/null || fail 'flock is required to prevent overlapping updates.'
exec 9>"$LOCK_FILE" || fail 'Cannot open update lock.'
flock -n -E 75 9
LOCK_STATUS=$?
if [[ "$LOCK_STATUS" == 75 ]]; then
    log 'Update skipped: another update holds the lock.'
    exit 0
fi
[[ "$LOCK_STATUS" == 0 ]] || fail 'Unable to acquire update lock.'

write_revision() {
    local path=$1 revision=$2 temp
    temp=$(mktemp "${path}.XXXXXX") || return 1
    if ! printf '%s\n' "$revision" > "$temp" || ! mv -f "$temp" "$path"; then
        rm -f "$temp"
        return 1
    fi
}

BRANCH=$(git symbolic-ref --quiet --short HEAD 2>>"$LOG_FILE") || fail 'Detached HEAD; expected main.'
[[ "$BRANCH" == main ]] || fail "On branch $BRANCH; expected main. No checkout changed."

LOCAL=$(git rev-parse --verify HEAD 2>>"$LOG_FILE") || fail 'Cannot determine local revision.'
# Explicitly fetch main and do not use a stale remote-tracking SHA on failure.
GIT_TERMINAL_PROMPT=0 git fetch origin refs/heads/main:refs/remotes/origin/main >>"$LOG_FILE" 2>&1 || fail 'Fetch failed; no update or restart attempted.'
REMOTE=$(git rev-parse --verify 'refs/remotes/origin/main^{commit}' 2>>"$LOG_FILE") || fail 'Cannot determine fetched main revision.'

PENDING=''
if [[ -f "$PENDING_FILE" ]]; then
    PENDING=$(cat "$PENDING_FILE") || fail 'Cannot read pending revision.'
    [[ -n "$PENDING" ]] || fail 'Pending revision receipt is empty; inspect checkout.'
fi

if [[ "$LOCAL" != "$REMOTE" ]]; then
    git merge-base --is-ancestor "$LOCAL" "$REMOTE" >>"$LOG_FILE" 2>&1 || fail 'Cannot fast-forward main; review local commits. No restart attempted.'
    log "Updating checkout from $LOCAL to $REMOTE"
    write_revision "$PENDING_FILE" "$REMOTE" || fail 'Cannot record pending revision; no update attempted.'
    if ! git -c merge.autostash=false merge --ff-only "$REMOTE" >>"$LOG_FILE" 2>&1; then
        # If Git left HEAD untouched, restore the previous receipt. If it did
        # move HEAD (e.g. a post-merge hook failed), retain the new receipt.
        AFTER=$(git rev-parse --verify HEAD 2>>"$LOG_FILE") || fail 'Merge failed and HEAD cannot be verified; inspect checkout.'
        if [[ "$AFTER" == "$LOCAL" ]]; then
            if [[ -n "$PENDING" ]]; then
                write_revision "$PENDING_FILE" "$PENDING" || fail 'Merge failed; could not restore pending revision receipt.'
            else
                rm -f "$PENDING_FILE" || fail 'Merge failed; could not remove unused pending revision receipt.'
            fi
        fi
        fail 'Fast-forward failed; review Git output above. No restart attempted.'
    fi
    LOCAL=$(git rev-parse --verify HEAD 2>>"$LOG_FILE") || fail 'Cannot verify checkout after fast-forward.'
    [[ "$LOCAL" == "$REMOTE" ]] || fail 'Checkout did not reach fetched revision; no restart attempted.'
    log "Checkout updated to $LOCAL; service restart pending"
    PENDING=$REMOTE
fi

# No-op runs without an update receipt leave the service alone. A pending
# receipt survives failed restarts even when local and remote SHAs now match.
[[ -n "$PENDING" ]] || exit 0
[[ "$LOCAL" == "$PENDING" ]] || fail 'Pending revision differs from HEAD; inspect checkout before restart.'

log "Restarting $SERVICE for revision $LOCAL"
if ! sudo -n systemctl restart "$SERVICE" >>"$LOG_FILE" 2>&1; then
    fail "Service restart failed for $LOCAL; pending revision retained for retry."
fi
if ! systemctl is-active --quiet "$SERVICE" >>"$LOG_FILE" 2>&1; then
    fail "Service not active after restart of $LOCAL; pending revision retained for retry."
fi
write_revision "$APPLIED_FILE" "$LOCAL" || fail 'Restart succeeded but receipt write failed; pending revision retained.'
rm -f "$PENDING_FILE" || fail 'Restart succeeded but pending receipt could not be cleared.'
log "Service restarted for $LOCAL; systemd reports active."
