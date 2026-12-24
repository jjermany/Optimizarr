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

    # Capabilities granted with --cap-add are lost when leaving root. Carry
    # PERFMON across as an ambient capability so intel_gpu_top (dashboard GPU
    # usage) keeps working. The probe fails harmlessly when the container was
    # started without --cap-add=PERFMON, and we drop everything as before.
    cap_args="--inh-caps=-all"
    if setpriv --reuid="$PUID" --regid="$PGID" --groups="$groups" \
        --inh-caps=-all,+perfmon --ambient-caps=+perfmon -- true 2>/dev/null; then
        cap_args="--inh-caps=-all,+perfmon --ambient-caps=+perfmon"
    fi

    echo "entrypoint: running as uid=$PUID gid=$PGID groups=$groups caps=${cap_args}"
    # shellcheck disable=SC2086  # cap_args is intentionally word-split
    exec setpriv --reuid="$PUID" --regid="$PGID" --groups="$groups" $cap_args -- "$@"
fi

exec "$@"
