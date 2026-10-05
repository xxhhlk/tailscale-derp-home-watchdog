#!/bin/sh
# ============================================================================
# derp_home_daemon.sh
#
# Resident trigger that drives derp_home_watchdog.py at a 2 second cadence.
#
# WHY IT EXISTS
#   derp_home_watchdog.py's logic is fine, but on a cron schedule the best you
#   get is 1 minute granularity. This daemon brings the trigger down to POLL
#   seconds, so failover happens in seconds instead of a minute.
#
# DIVISION OF WORK
#   This script   = fast trigger. One grep per round; on a hit it runs the
#                   watchdog in the background and moves on.
#   derp_home_watchdog.py = the actual decision (L1 Health alert / L2 the alert
#                   region is our home / L3 another region answers over TCP)
#                   plus clearing the force-prefer-derp afterwards.
#
# COST
#   `tailscale status --json` is tens of milliseconds; python only starts when
#   there is something to do (an alert, or a force waiting to be cleared).
#
# WHY --ensure INSTEAD OF RUNNING DIRECTLY
#   cron entries live in tmpfs on routers, so they must be re-registered after
#   a reboot, and if the daemon dies nothing brings it back. Both the boot
#   hook and cron therefore only call `--ensure`: if it is alive, do nothing;
#   if it is gone, start it with nohup.
#
# LIVENESS (two layers, to avoid both false positives and duplicates)
#   L1  the pid in the pidfile exists and /proc/<pid>/cmdline mentions this
#       script (guards against pid reuse)
#   L2  fall back to scanning /proc for a matching daemon (a cmdline without
#       --ensure/--stop/--status); if found, write the pidfile back. This stops
#       --ensure from spawning duplicates after the pidfile is lost.
#
# EXIT CLEANUP RACE
#   The TERM/INT trap only removes the pidfile when it still contains our own
#   pid. Otherwise: --stop kills the old daemon, the new daemon writes its pid,
#   and the old daemon's late trap would delete the *new* pidfile.
#   The trap deliberately does not catch HUP: nohup already ignores it, and
#   catching it would let a closing session take the daemon down.
#
# cron (registered by the boot hook; tmpfs, so re-register after a reboot):
#   */2 * * * * /bin/sh /jffs/MyScripts/derp_home_daemon.sh --ensure
# ============================================================================

export PATH=/opt/sbin:/opt/bin:/sbin:/bin:/usr/sbin:/usr/bin:$PATH

TS=/opt/bin/tailscale
PY=/opt/bin/python3
WD=/jffs/MyScripts/derp_home_watchdog.py
SELF=/jffs/MyScripts/derp_home_daemon.sh
PIDF=/var/run/derp_home_daemon.pid
STATE=/tmp/derp_home_watchdog.state
LOG=/opt/var/log/derp_home_watchdog.log

POLL=2                 # poll interval (seconds)
CMDNAME="derp_home_daemon.sh"

log() {
    echo "$(date '+%F %T') [daemon] $*" >> "$LOG"
    sz=$(wc -c < "$LOG" 2>/dev/null)
    if [ -n "$sz" ] && [ "$sz" -gt 262144 ]; then
        tail -n 400 "$LOG" > "$LOG.tmp" 2>/dev/null && mv -f "$LOG.tmp" "$LOG"
    fi
}

# Is this cmdline a daemon that is actually running the loop?
# (--ensure/--stop/--status are one-shot invocations, not the loop)
is_daemon_cmdline() {
    case "$1" in
        *"$CMDNAME"*)
            case "$1" in
                *--ensure*|*--stop*|*--status*) return 1 ;;
                *) return 0 ;;
            esac
            ;;
    esac
    return 1
}

alive() {
    if [ -f "$PIDF" ]; then
        p=$(cat "$PIDF" 2>/dev/null)
        if [ -n "$p" ] && kill -0 "$p" 2>/dev/null; then
            c=$(tr '\0' ' ' < "/proc/$p/cmdline" 2>/dev/null)
            if is_daemon_cmdline "$c"; then
                return 0
            fi
        fi
    fi
    # pidfile is not trustworthy - scan /proc and rewrite it if we find the
    # daemon. The trailing 2>/dev/null hides "can't open /proc/<pid>/cmdline"
    # for short-lived processes, which cron would otherwise spam into syslog.
    for d in /proc/[0-9]*; do
        p=${d#/proc/}
        c=$(tr '\0' ' ' < "$d/cmdline" 2>/dev/null) || continue
        if is_daemon_cmdline "$c"; then
            echo "$p" > "$PIDF"
            return 0
        fi
    done 2>/dev/null
    return 1
}

case "$1" in
    --ensure)
        if ! alive; then
            nohup /bin/sh "$SELF" >/dev/null 2>&1 &
            sleep 1
        fi
        exit 0
        ;;
    --stop)
        if alive; then
            p=$(cat "$PIDF" 2>/dev/null)
            kill "$p" 2>/dev/null
            # Wait for it to really exit, otherwise the --ensure that follows
            # would still see it alive and skip starting a new one.
            i=0
            while [ "$i" -lt 5 ] && kill -0 "$p" 2>/dev/null; do
                sleep 1
                i=$((i + 1))
            done
        fi
        rm -f "$PIDF"
        exit 0
        ;;
    --status)
        if alive; then
            echo "running pid=$(cat "$PIDF" 2>/dev/null)"
        else
            echo "stopped"
        fi
        exit 0
        ;;
esac

echo $$ > "$PIDF"
trap 'if [ "$(cat "$PIDF" 2>/dev/null)" = "$$" ]; then rm -f "$PIDF"; fi; log "daemon exit pid=$$"; exit 0' TERM INT
log "daemon start pid=$$ poll=${POLL}s"

while :; do
    fire=0
    # an unreachable-region alert -> let the watchdog decide
    if "$TS" status --json 2>/dev/null | grep -q "relay server with ID"; then
        fire=1
    fi
    # a force set on a previous round and not cleared yet -> confirm/clear it
    if [ "$fire" = "0" ] && [ -f "$STATE" ]; then
        grep -q '"forced": [1-9]' "$STATE" 2>/dev/null && fire=1
    fi

    if [ "$fire" = "1" ]; then
        # run in the background so probing never blocks the poll loop;
        # the watchdog takes its own flock, so overlapping calls exit at once.
        "$PY" "$WD" >/dev/null 2>&1 &
    fi

    sleep "$POLL"
done
