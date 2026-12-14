#!/usr/bin/env bash
# Folio launcher — uses venv with prompt_toolkit.
#
# Usage:
#   ./run.sh                    # normal run
#   FOLIO_VAULT=~/notes ./run.sh     # custom vault directory
#
# Self-update: the app exits with code 42 when the user chooses to update
# (^u). This launcher loop then pulls the latest code, reinstalls
# dependencies, and relaunches — so the user never drops to a shell. Any
# other exit (^Q quit, ^S shutdown, crash) just ends the loop normally.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [ -f "${SCRIPT_DIR}/.venv/bin/python3" ]; then
    PY="${SCRIPT_DIR}/.venv/bin/python3"
else
    PY="python3"   # fall back to system python (prompt_toolkit must be installed)
fi

# Restore program files that an interrupted update left empty.
#
# git writes the new files and the SD card catches up later; cut the power
# in between and the files are there with nothing in them. An empty
# folio.py is valid Python that does nothing, so Folio "started", exited
# cleanly, and left the deck at a bare shell with no error to explain it.
#
# Only files that are empty on disk but not in git are restored, so an
# edit is never overwritten. Skipped quietly without git or a checkout.
repair_emptied_files() {
    command -v git >/dev/null 2>&1 || return 0
    git -C "$SCRIPT_DIR" rev-parse --git-dir >/dev/null 2>&1 || return 0
    local f
    local emptied=()
    while IFS= read -r f; do
        if [ -f "${SCRIPT_DIR}/${f}" ] && [ ! -s "${SCRIPT_DIR}/${f}" ]; then
            emptied+=("$f")
        fi
    done < <(git -C "$SCRIPT_DIR" diff --name-only 2>/dev/null)
    [ "${#emptied[@]}" -eq 0 ] && return 0
    echo "Restoring ${#emptied[@]} file(s) emptied by an interrupted update…"
    git -C "$SCRIPT_DIR" checkout -- "${emptied[@]}" && sync
}

repair_emptied_files

# Hook support/foot-keys.ini into the deck's foot.ini, so foot sends
# Ctrl+Tab and Ctrl+1/2 as keys Folio can tell apart (to a terminal they
# are otherwise Tab and 1). One include= line, added once, right under
# [main]; the rest of the deck's foot.ini is left as it is. foot reads it
# when it starts, so it takes effect from the next restart. Skipped where
# foot isn't installed or has no foot.ini (a laptop, a fresh install).
hook_foot_keys() {
    local ini="${HOME}/.config/foot/foot.ini"
    local keys="${SCRIPT_DIR}/support/foot-keys.ini"
    command -v foot >/dev/null 2>&1 || return 0
    [ -f "$ini" ] && [ -f "$keys" ] || return 0
    grep -qF "include=${keys}" "$ini" && return 0
    foot --check-config >/dev/null 2>&1 || return 0   # already unreadable: leave it be
    if grep -q '^\[main\]' "$ini"; then
        sed -i "0,/^\[main\]/s||[main]\ninclude=${keys}|" "$ini"
    else
        sed -i "1i include=${keys}" "$ini"
    fi
    # A config foot can't read would start it with defaults and a warning;
    # take the line back out rather than risk that.
    if ! foot --check-config >/dev/null 2>&1; then
        sed -i "\|^include=${keys}\$|d" "$ini"
    fi
    sync
}

hook_foot_keys

while true; do
    # Imported, not run as a script: Python caches an imported module's
    # compiled bytecode in __pycache__ but recompiles a script on every
    # launch, which for folio.py on a Pi Zero 2 W was 0.66s each time.
    # main() exits with 42 and 43 itself, so the codes are unchanged; a
    # corrupt or stale cache is simply recompiled.
    "$PY" -c 'import sys; sys.path.insert(0, sys.argv.pop(1)); import folio; folio.main()' \
        "$SCRIPT_DIR" "$@"
    code=$?

    if [ "$code" -eq 43 ]; then
        continue              # plain relaunch (e.g. vault changed in Options)
    fi

    if [ "$code" -ne 42 ]; then
        exit "$code"          # normal quit / shutdown / error
    fi

    # Update requested.
    echo "Updating Folio…"
    if git -C "$SCRIPT_DIR" pull --ff-only; then
        "${SCRIPT_DIR}/setup.sh" || echo "Dependency update failed; continuing with current deps."
        # Onto the card now, not whenever the kernel gets round to it: a
        # deck switched off straight after updating otherwise comes back
        # with empty program files.
        sync
    else
        echo "Update failed (git pull). Continuing with the current version."
        sleep 2
    fi
    # exec a fresh launcher rather than looping.
    #
    # git pull has just rewritten this file underneath a running bash,
    # which reads a script incrementally by byte offset -- so continuing
    # the loop can resume at an offset that is now the middle of a
    # different line. exec replaces the process and re-reads from the
    # top, which is the only way to be sure the launcher that runs next
    # is the launcher that is now on disk.
    exec "${SCRIPT_DIR}/run.sh" "$@"
done
