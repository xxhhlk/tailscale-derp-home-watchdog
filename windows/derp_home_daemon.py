#!/usr/bin/env python3
# ============================================================================
# derp_home_daemon.py  (Windows)
#
# Resident trigger that drives derp_home_watchdog.py at a 3 second cadence.
#
# WHY IT EXISTS
#   Windows Task Scheduler has a 1 minute minimum repetition, so a scheduled
#   task alone would take up to ~70 s to react to a dead home DERP region.
#   This daemon brings the trigger down to POLL seconds.
#
# DIVISION OF WORK
#   This script   = fast trigger. One cheap `status --json --peers=false` per
#                   round; the full decision runs only when needed.
#   derp_home_watchdog.py = the actual decision plus clearing the
#                   force-prefer-derp afterwards.
#
# FAILBACK CHECK
#   Every RETURN_EVERY rounds (~60 s) the watchdog is also invoked with no
#   alert pending, which is exactly the path that checks whether PRIMARY has
#   recovered. This is the Windows equivalent of the Linux per-minute cron.
#
# SINGLE INSTANCE AND KEEP-ALIVE
#   A named mutex (Local\derp_watchdog_daemon) makes sure only one daemon runs.
#   `--ensure` (called by the scheduled task every 5 minutes) does nothing when
#   the daemon is alive and restarts it otherwise.
# ============================================================================

import ctypes
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import derp_home_watchdog as wd

POLL = 3                  # poll interval (seconds)
RETURN_EVERY = 20         # run a failback check every N rounds (~60 s)
CREATE_NO_WINDOW = 0x08000000
DETACHED_PROCESS = 0x00000008
MUTEX = "Local\\derp_watchdog_daemon"
FORCED_RE = re.compile(r'"forced":\s*[1-9]')
ERROR_ALREADY_EXISTS = 183


def log(msg):
    wd.log("[daemon] " + msg)


def mutex_taken():
    """Create the named mutex; True when another instance already holds it."""
    ctypes.windll.kernel32.CreateMutexW(None, False, MUTEX)
    return ctypes.windll.kernel32.GetLastError() == ERROR_ALREADY_EXISTS


def status_text():
    try:
        p = subprocess.run(
            [wd.TS] + wd.STATUS_ARGS,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=15, creationflags=CREATE_NO_WINDOW,
        )
        return p.stdout.decode("utf-8", "replace")
    except Exception:
        return ""


def pythonw():
    """Prefer pythonw.exe so nothing flashes a console window."""
    exe = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    return exe if os.path.exists(exe) else sys.executable


def ensure():
    """Start the daemon detached unless one is already running."""
    if mutex_taken():
        return
    subprocess.Popen(
        [pythonw(), os.path.abspath(__file__)],
        creationflags=DETACHED_PROCESS | CREATE_NO_WINDOW,
        close_fds=True,
    )


def run_loop():
    if mutex_taken():
        return  # another instance is already running
    log("daemon start pid=%d poll=%ds" % (os.getpid(), POLL))
    n = 0
    while True:
        try:
            fire = "relay server with ID" in status_text()
            if not fire:
                try:
                    with open(wd.STATE, encoding="utf-8") as f:
                        fire = bool(FORCED_RE.search(f.read()))
                except Exception:
                    pass
            n += 1
            if fire or n % RETURN_EVERY == 0:
                wd.run_once()
        except Exception as e:
            log("loop error: %r" % e)
        time.sleep(POLL)


if __name__ == "__main__":
    try:
        os.makedirs(wd.BASE, exist_ok=True)
    except Exception:
        pass
    if len(sys.argv) > 1 and sys.argv[1] == "--ensure":
        ensure()
    else:
        run_loop()
