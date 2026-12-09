#!/bin/sh
# Optional privilege drop. When PUID is set (e.g. PUID=99 PGID=100 on Unraid)
# the app runs as that user instead of root. Without PUID the container keeps
# its previous behaviour (root) so existing installs keep working.
set -e

if [ -n "${PUID:-}" ] && [ "$(id -u)" = "0" ]; then
    PGID="${PGID:-$PUID}"

    # Keep access to GPU render nodes for hardware encoding.
    groups="$PGID"
    for dev in /dev/dri/*; do
        [ -e "$dev" ] || continue
        groups="$groups,$(stat -c %g "$dev")"
    done
    groups="$(printf '%s' "$groups" | tr ',' '\n' | sort -un | paste -sd, -)"

    # App-owned state must be writable by the runtime user. Media under /data
    # is never chowned.
    for dir in /config /cache; do
        if [ -d "$dir" ]; then
            chown -R "$PUID:$PGID" "$dir" 2>/dev/null || echo "entrypoint: could not chown $dir" >&2
        fi
    done

    echo "entrypoint: running as uid=$PUID gid=$PGID groups=$groups"
    exec setpriv --reuid="$PUID" --regid="$PGID" --groups="$groups" --inh-caps=-all -- "$@"
fi

exec "$@"
