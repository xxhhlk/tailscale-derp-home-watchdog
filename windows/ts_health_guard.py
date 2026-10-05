#!/usr/bin/env python3
# ============================================================================
# ts_health_guard.py - self-heal guard for a wedged Tailscale service (Windows)
#
# Deploy to: C:\ProgramData\tailscale-guard\ts_health_guard.py
#
# WHY THIS EXISTS
#   Incident (2026-10-06): the Windows service "Tailscale" got stuck in
#   STOP_PENDING. tailscaled was still alive but caught in a start/shutdown
#   loop:
#
#       localapi: [POST] /localapi/v0/start
#       Start
#       Switching ipn state NoState -> Starting
#       [v1] authReconfig: skipping because in shutdown
#       client connected / disconnected (DOMAIN\user)   <- many times per ms
#
#   Consequences: the local API stopped answering (tailscale status and
#   debug derp-map both timed out), the GUI showed "Connecting", and the
#   service log flooded at ~220 KB/s (930 MB for the day). tailscaled had
#   also leaked ~500 UDP sockets.
#
#   SCM's built-in "restart the service on failure" recovery does NOT help
#   here: the process never terminated, it just wedged, so SCM has nothing to
#   react to. This guard fills that hole.
#
# TRIGGERS (any one is enough to repair)
#   A. the service reports STOP_PENDING for STOPPENDING_STRIKES polls in a row
#      (a normal stop is instantaneous; a persistent one means it cannot stop)
#   B. `tailscale status --json --peers=false` times out STATUS_FAIL_STRIKES
#      times in a row (normally 40-50 ms)
#      NOTE the distinction: a timeout means "wedged", while a fast non-zero
#      exit means "the service is simply stopped" and is NOT a fault, so a
#      user who stopped Tailscale deliberately is never fought
#   C. the newest service log grows faster than LOG_GROW_MB per minute
#
# REPAIR
#   1. taskkill /f /im tailscaled.exe   (a wedged process will not stop
#                                        gracefully, so it has to be killed)
#   2. wait for SCM's recovery policy to bring it back; if it does not,
#      run `sc start Tailscale`
#   3. kill leftover `tailscale.exe` CLI children
#      (the GUI is tailscale-ipn.exe and is left alone)
#   4. wait for and verify: service RUNNING and the local API no longer
#      timing out
#
# ANTI-STORM / ANTI-COLLISION
#   - a service that is STOPPED is left alone
#   - at most one repair per COOLDOWN seconds
#   - more than ESCALATE_COUNT repairs inside ESCALATE_WINDOW backs off to
#     ESCALATE_COOLDOWN and logs a WARNING (that is no longer a one-off, it
#     needs a human)
#
# RELATION TO derp_home_daemon.py
#   Completely independent. The DERP watchdog moves the client between
#   regions; this guard rescues the service. While the client is wedged the
#   DERP watchdog is blind (its status poll times out, so it sees no alert),
#   which is exactly why this second layer is needed.
#
# SINGLE INSTANCE / KEEP-ALIVE
#   Named mutex Local\tailscale_guard_daemon. A scheduled task calls
#   --ensure periodically to restart the daemon if it died.
# ============================================================================

import ctypes
import json
import os
import re
import subprocess
import sys
import time

BASE = r"C:\ProgramData\tailscale-guard"
LOG = os.path.join(BASE, "guard.log")
STATE = os.path.join(BASE, "state.json")
TS_EXE = r"C:\Program Files\Tailscale\tailscale.exe"
SVC_LOG_DIR = r"C:\ProgramData\Tailscale\Logs"
MUTEX = "Local\\tailscale_guard_daemon"

POLL = 5                    # main loop interval (seconds)
STATUS_EVERY = 4            # probe the local API every N loops (~20 s)
LOGGROW_EVERY = 12          # check log growth every N loops (~60 s)

STATUS_TIMEOUT = 10         # timeout for the status command (seconds)
STOPPENDING_STRIKES = 4     # consecutive STOP_PENDING polls that mean wedged (~20 s)
STATUS_FAIL_STRIKES = 3     # consecutive status timeouts that mean wedged (~60 s)
LOG_GROW_MB = 30            # log growth threshold (MB per minute)

COOLDOWN = 300              # minimum seconds between two repairs
ESCALATE_WINDOW = 1800      # window used to count repairs (seconds)
ESCALATE_COUNT = 3          # more repairs than this in the window -> back off
ESCALATE_COOLDOWN = 1800    # back-off interval (seconds)

LOG_MAX = 262144            # own log is truncated past this (256 KB)
CREATE_NO_WINDOW = 0x08000000
DETACHED_PROCESS = 0x00000008
ERROR_ALREADY_EXISTS = 183

SVC_STOPPED = 1
SVC_START_PENDING = 2
SVC_STOP_PENDING = 3
SVC_RUNNING = 4
SVC_NAMES = {1: "STOPPED", 2: "START_PENDING", 3: "STOP_PENDING", 4: "RUNNING",
             5: "CONTINUE_PENDING", 6: "PAUSE_PENDING", 7: "PAUSED", 0: "UNKNOWN"}

STATE_RE = re.compile(r"STATE\s*:\s*(\d+)")


def log(msg):
    line = "%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        if os.path.exists(LOG) and os.path.getsize(LOG) > LOG_MAX:
            with open(LOG, "r", encoding="utf-8", errors="replace") as f:
                tail = f.read()[-LOG_MAX // 2:]
            with open(LOG, "w", encoding="utf-8") as f:
                f.write(tail)
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line)
    except Exception:
        pass


def load_state():
    try:
        with open(STATE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(st):
    try:
        with open(STATE, "w", encoding="utf-8") as f:
            json.dump(st, f)
    except Exception:
        pass


def run(args, timeout):
    """Run a command. Returns None on timeout or error (the child is killed)."""
    try:
        return subprocess.run(
            args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=timeout, creationflags=CREATE_NO_WINDOW,
        )
    except Exception:
        return None


def service_state():
    """SCM state code (1=STOPPED 3=STOP_PENDING 4=RUNNING ...), 0 if unknown."""
    p = run(["sc.exe", "query", "Tailscale"], 15)
    if not p or p.returncode != 0:
        return 0
    m = STATE_RE.search(p.stdout.decode("utf-8", "replace"))
    return int(m.group(1)) if m else 0


def status_probe():
    """Probe the local API. Returns (kind, seconds). kind: ok / error / timeout."""
    t0 = time.monotonic()
    p = run([TS_EXE, "status", "--json", "--peers=false"], STATUS_TIMEOUT)
    dt = time.monotonic() - t0
    if p is None:
        return "timeout", dt      # wedged: the only "stuck" signal
    if p.returncode != 0:
        return "error", dt        # failed fast (e.g. service stopped), not wedged
    return "ok", dt


def newest_service_log():
    try:
        files = [os.path.join(SVC_LOG_DIR, f)
                 for f in os.listdir(SVC_LOG_DIR) if f.endswith(".txt")]
    except Exception:
        return None
    if not files:
        return None
    return max(files, key=lambda p: os.path.getmtime(p))


def mutex_taken():
    ctypes.windll.kernel32.CreateMutexW(None, False, MUTEX)
    return ctypes.windll.kernel32.GetLastError() == ERROR_ALREADY_EXISTS


def pythonw():
    exe = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    return exe if os.path.exists(exe) else sys.executable


def ensure():
    if mutex_taken():
        return
    subprocess.Popen(
        [pythonw(), os.path.abspath(__file__)],
        creationflags=DETACHED_PROCESS | CREATE_NO_WINDOW,
        close_fds=True,
    )


def repair(reason):
    """Run one repair. Returns whether the client came back. Respects cooldown."""
    st = load_state()
    now = time.time()
    last = st.get("last_repair", 0)
    history = [t for t in st.get("history", []) if now - t < ESCALATE_WINDOW]

    cool = COOLDOWN
    if len(history) >= ESCALATE_COUNT:
        cool = ESCALATE_COOLDOWN
        log("WARNING: %d repairs within %d min -> backing off to %ds (needs attention)"
            % (len(history), ESCALATE_WINDOW // 60, cool))
    if now - last < cool:
        log("skip repair (%ds cooldown left): %s" % (int(cool - (now - last)), reason))
        return False

    log("REPAIR begin: %s" % reason)
    st["last_repair"] = now
    st["history"] = history + [now]
    save_state(st)

    # 1. kill the wedged tailscaled
    run(["taskkill", "/f", "/im", "tailscaled.exe"], 30)
    time.sleep(3)

    # 2. let SCM's recovery policy restart it; start it explicitly if it did not
    code = service_state()
    for _ in range(8):
        if code == SVC_RUNNING:
            break
        time.sleep(2)
        code = service_state()
    if code != SVC_RUNNING:
        log("SCM recovery did not fire (state=%s); sc start" % SVC_NAMES.get(code, code))
        run(["sc.exe", "start", "Tailscale"], 30)

    # 3. clear leftover CLI children (the GUI, tailscale-ipn.exe, is untouched)
    run(["taskkill", "/f", "/im", "tailscale.exe"], 30)

    # 4. verify: service RUNNING and the local API no longer timing out
    ok = False
    kind, dt = "?", 0.0
    for _ in range(12):
        time.sleep(5)
        code = service_state()
        kind, dt = status_probe()
        if code == SVC_RUNNING and kind != "timeout":
            ok = True
            break
    log("REPAIR %s (service=%s, api=%s %.0fms)"
        % ("OK" if ok else "FAILED", SVC_NAMES.get(code, code), kind, dt * 1000))
    return ok


def run_loop():
    if mutex_taken():
        return
    log("guard start pid=%d poll=%ds" % (os.getpid(), POLL))
    stop_strikes = 0
    status_strikes = 0
    logbase = None      # (path, size, monotonic)
    n = 0
    while True:
        try:
            n += 1
            code = service_state()

            # A. persistent STOP_PENDING
            stop_strikes = stop_strikes + 1 if code == SVC_STOP_PENDING else 0

            # B. local API timeouts (only probed while the service is RUNNING)
            if code == SVC_RUNNING and n % STATUS_EVERY == 0:
                kind, dt = status_probe()
                if kind == "timeout":
                    status_strikes += 1
                    log("probe: api TIMEOUT %.1fs (strike %d)" % (dt, status_strikes))
                else:
                    if status_strikes:
                        log("probe: api recovered (%s %.0fms)" % (kind, dt * 1000))
                    status_strikes = 0

            # C. log flooding
            grow = 0.0
            if n % LOGGROW_EVERY == 0:
                p = newest_service_log()
                if p:
                    try:
                        sz = os.path.getsize(p)
                        if logbase and logbase[0] == p:
                            span = time.monotonic() - logbase[2]
                            if span > 30:
                                grow = (sz - logbase[1]) / 1048576.0 / (span / 60.0)
                        logbase = (p, sz, time.monotonic())
                    except Exception:
                        pass

            reason = None
            if stop_strikes >= STOPPENDING_STRIKES:
                reason = "service stuck in STOP_PENDING (%d strikes)" % stop_strikes
            elif status_strikes >= STATUS_FAIL_STRIKES:
                reason = "local API unresponsive (%d timeouts)" % status_strikes
            elif grow > LOG_GROW_MB:
                reason = "service log flooding (%.0f MB/min)" % grow

            if reason and repair(reason):
                stop_strikes = 0
                status_strikes = 0
                logbase = None
        except Exception as e:
            log("loop error: %r" % e)
        time.sleep(POLL)


def check_once():
    """Decide without acting, for manual inspection (--check)."""
    code = service_state()
    kind, dt = status_probe()
    p = newest_service_log()
    sz = os.path.getsize(p) if p else 0
    print("service state = %d (%s)" % (code, SVC_NAMES.get(code, "?")))
    print("status probe  = %s in %.0f ms" % (kind, dt * 1000))
    print("newest log    = %s (%d bytes)" % (p, sz))
    verdict = "HEALTHY" if (code == SVC_RUNNING and kind == "ok") else "SUSPECT"
    print("verdict       = %s" % verdict)


if __name__ == "__main__":
    try:
        os.makedirs(BASE, exist_ok=True)
    except Exception:
        pass
    arg = sys.argv[1] if len(sys.argv) > 1 else ""
    if arg == "--ensure":
        ensure()
    elif arg == "--check":
        check_once()
    elif arg == "--selftest":
        print("selftest repair:", "OK" if repair("selftest (forced)") else "FAILED")
    else:
        run_loop()
