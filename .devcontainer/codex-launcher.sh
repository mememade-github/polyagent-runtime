#!/bin/bash
set -e

CODEX_NPM_PREFIX="${CODEX_NPM_PREFIX:-${HOME}/.npm-global}"
CODEX_REAL_BIN="${CODEX_REAL_BIN:-${CODEX_NPM_PREFIX}/bin/codex}"
CODEX_LOCK="${CODEX_LOCK:-${CODEX_NPM_PREFIX}/.codex-update.lock}"
# The installed package, and where a reinstall keeps it until it succeeds.
pkg="$CODEX_NPM_PREFIX/lib/node_modules/@openai/codex"
bak="$CODEX_NPM_PREFIX/.codex-pkg-bak"

# A relative symlink moved to $bak can dangle there, so -e alone misses it.
path_present() {
    [ -e "$1" ] || [ -L "$1" ]
}

codex_real_version() {
    [ -x "$CODEX_REAL_BIN" ] || return 0
    "$CODEX_REAL_BIN" --version 2>/dev/null | awk '{print $2}' || true
}

codex_latest_version() {
    command -v npm >/dev/null 2>&1 || return 0
    # A failed lookup yields nothing, even if npm printed a version first.
    out=$(npm view @openai/codex version 2>/dev/null) || return 0
    printf '%s\n' "$out"
}

codex_healthy() {
    [ -x "$CODEX_REAL_BIN" ] && "$CODEX_REAL_BIN" --version >/dev/null 2>&1
}

# Reinstall @openai/codex without destroying a working install. The real binary
# ships as a nested platform optional dep (@openai/codex-<os>-<arch>); npm's
# default in-place reinstall renames the existing package dir aside, which on
# 9p/overlay filesystems fails with ENOTEMPTY and leaves the platform binary
# uninstalled -- a half-install that only throws at run time. So move the current
# package aside ourselves first: a plain rename to a fresh name never hits
# ENOTEMPTY, and npm then installs into an empty target and never performs its
# own failing rename. If the install does not yield a healthy codex, restore the
# preserved package -- a failed reinstall must never leave the prefix with no
# codex at all (npm view can succeed and npm install still fail).
codex_clean_install() {
    had_pkg=0
    rm -rf "$CODEX_NPM_PREFIX"/lib/node_modules/@openai/.codex-* 2>/dev/null || true
    # mv would nest the package inside a backup directory that is still there.
    rm -rf "$bak" || true
    if path_present "$bak"; then
        echo "codex launcher: could not clear stale backup $bak; aborting reinstall" >&2
        return 1
    fi
    if path_present "$pkg"; then
        had_pkg=1
        if ! mv "$pkg" "$bak"; then
            echo "codex launcher: could not back up existing install; aborting reinstall" >&2
            return 1
        fi
    fi
    if npm install -g --prefix "$CODEX_NPM_PREFIX" @openai/codex@latest && codex_healthy; then
        rm -rf "$bak" 2>/dev/null || true
        return 0
    fi
    if path_present "$bak"; then
        echo "codex launcher: reinstall failed; keeping previous install" >&2
        if ! ( rm -rf "$pkg" && mkdir -p "$(dirname "$pkg")" && mv "$bak" "$pkg" ); then
            echo "codex launcher: failed to restore previous install from $bak" >&2
        fi
    elif [ "$had_pkg" -eq 1 ]; then
        echo "codex launcher: reinstall failed; backup $bak missing, leaving $pkg untouched" >&2
    else
        echo "codex launcher: reinstall failed; no previous install to keep" >&2
        rm -rf "$pkg" 2>/dev/null || true
    fi
    return 1
}

# Status codes (exit status of --update-only, read by setup-env.sh step 4):
#   0  reinstalled to the latest version, or already at it; or
#      SKIP_CODEX_UPDATE=1 (skips update checks; codex_recover_backup still
#      runs first, under flock when available, on any launcher invocation to
#      recover/clean a leftover .codex-pkg-bak)
#   3  latest version not checked (npm missing, or registry unreachable while
#      the real binary is executable); the current install is left as it is.
#      Registry unreachable with no executable binary: a reinstall is tried.
#   4  reinstall failed, or was aborted before npm ran because the stale backup
#      could not be cleared or the package could not be moved to it; an
#      installed codex (normally the previous one) still runs
#   5  reinstall failed or was aborted as in 4; no working codex is installed
# Any other non-zero status is an unexpected failure.
codex_update_if_needed() {
    [ "${SKIP_CODEX_UPDATE:-}" = "1" ] && return 0
    command -v npm >/dev/null 2>&1 || return 3
    mkdir -p "$CODEX_NPM_PREFIX"

    current="$(codex_real_version)"
    latest="$(codex_latest_version)"
    # Offline guard: registry unreachable but an executable binary exists -> do
    # nothing. MUST precede codex_clean_install and MUST test -x (not
    # codex_healthy): without the registry a reinstall is expected to fail, so
    # even for a half-install it would move the package aside only to restore
    # it, and an interruption or a failed restore would leave no codex in place.
    if [ -z "$latest" ] && [ -x "$CODEX_REAL_BIN" ]; then
        return 3
    fi
    # Version drift OR half-install (unhealthy) -> clean reinstall. A failed
    # reinstall must not abort under set -e: codex_clean_install moves the
    # package aside and restores it on failure, or leaves it untouched when it
    # aborts before npm runs; running the binary decides between 4 and 5.
    if [ -z "$latest" ] || ! codex_healthy || { [ -n "$current" ] && [ "$current" != "$latest" ]; }; then
        codex_clean_install && return 0
        codex_healthy && return 4
        return 5
    fi
    # Functional gate: npm can exit 0 yet leave a half-install on 9p, so judge
    # by actually running the binary.
    codex_healthy
}

codex_recover_backup() {
    path_present "$bak" || return 0
    if ! codex_healthy; then
        rm -rf "$pkg" && mkdir -p "$(dirname "$pkg")" && mv "$bak" "$pkg"
    else
        rm -rf "$bak"
    fi
}

codex_update_locked() {
    if command -v flock >/dev/null 2>&1; then
        ( flock 9 || exit 1; codex_recover_backup && codex_update_if_needed ) 9>"$CODEX_LOCK"
    else
        codex_recover_backup && codex_update_if_needed
    fi
}

mkdir -p "$CODEX_NPM_PREFIX"
if [ "${1:-}" = "--update-only" ]; then
    codex_update_locked
    exit $?
fi

# Keep npm output out of the session; stdout belongs to codex (`codex exec`
# output is piped). A failed reinstall gets one line on stderr; a skipped or
# unchecked update stays quiet.
update_status=0
codex_update_locked >/dev/null 2>&1 || update_status=$?
case "$update_status" in
    0|3) ;;
    4) echo "codex launcher: update failed; running installed codex $(codex_real_version)" >&2 ;;
    5) echo "codex launcher: update failed; no working codex is installed" >&2 ;;
    *) echo "codex launcher: update failed (status $update_status)" >&2 ;;
esac

if [ ! -x "$CODEX_REAL_BIN" ]; then
    echo "codex launcher: missing executable: $CODEX_REAL_BIN" >&2
    exit 127
fi

exec "$CODEX_REAL_BIN" "$@"
