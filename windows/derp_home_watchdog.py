#!/usr/bin/env python3
# ============================================================================
# derp_home_watchdog.py  (Windows)
#
# Force a Tailscale client off an unreachable "home" DERP region, and back
# once that region recovers.
#
# Same logic as the Linux version; only the host-specific parts differ:
#   - tailscale.exe path and a ProgramData folder for log / state / lock
#   - msvcrt file locking instead of fcntl.flock
#   - CREATE_NO_WINDOW on every child process (no console flash)
#   - `status --json --peers=false` (see PERFORMANCE below)
#
# WHY THIS EXISTS
#   A Tailscale client does not switch to another DERP region when its current
#   home region goes down. Root cause is in wgengine/magicsock/derp.go,
#   maybeSetNearestDERP():
#
#       preferredDERP = report.PreferredDERP
#       if preferredDERP == 0:
#           preferredDERP = c.pickDERPFallback()   # <- here
#
#   and pickDERPFallback() returns c.myDerp unchanged whenever myDerp != 0.
#   So once netcheck degrades PreferredDERP to 0 (it cannot decide on a
#   region), the dead home region is kept forever and the derp_home_fallback
#   counter never moves either.
#
# DETECTION (all three layers must pass before acting)
#   L1  "Health" in `tailscale status --json` contains
#         "could not connect to the relay server with ID 'N'"
#   L2  that N is the current home region (Self.Relay mapped through derp-map)
#   L3  another region in the derp-map answers on its DERP port over TCP
#       (the fastest reachable one wins)
#
# ACTION
#   `tailscale debug force-prefer-derp P` makes the next netcheck report
#   prefer P, so magicsock moves home. Once the move is confirmed (or after
#   FORCE_CLEAR_AFTER seconds) it is cleared with `force-prefer-derp 0`, so the
#   client is never pinned to P permanently.
#
# PRIMARY / BACKUP AND FAILBACK
#   PRIMARY is the region you want to stay on. When it goes down the watchdog
#   fails over to any reachable region; when PRIMARY recovers it moves back,
#   because the client is sticky and will not return by itself. Failback needs
#   PRIMARY to probe OK RETURN_STREAK times in a row and is rate limited by
#   RETURN_COOLDOWN so a flapping primary does not cause ping-ponging.
#
# WHY TCP PROBES INSTEAD OF `tailscale netcheck`
#   netcheck waits for a full report (3-5 s). All we need to know is whether
#   the other region is reachable, which is one TCP connect (~1 RTT).
#   NOTE: when the probe path goes through a TCP forwarder that accepts the
#   local connection before dialing the target, a dead target still completes
#   the handshake. So after connect() we recv() once: an immediate EOF means
#   the target is actually dead.
#
# PERFORMANCE
#   `status --json --peers=false` drops the peer list, which is all this script
#   needs. Measured ~165 ms -> ~45 ms per call on Windows, so a 3 s poll costs
#   well under 1% of one core.
#
# SCOPE / LIMITS
#   Failover only acts when another region is really reachable.
#   Failback only acts when PRIMARY is really reachable.
#   If every region is down (or the control plane is gone), nothing happens.
#
# Callers:
#   derp_home_daemon.py - resident 3 s poll (failover + force-clear confirm,
#                         and a failback check every ~60 s)
#   manual              - `python derp_home_watchdog.py` runs one round
# ============================================================================

import json
import msvcrt
import os
import re
import socket
import subprocess
import sys
import time

# --- configuration ----------------------------------------------------------

TS = r"C:\Program Files\Tailscale\tailscale.exe"   # tailscale CLI
BASE = r"C:\ProgramData\derp-watchdog"             # folder for log/state/lock
LOG = os.path.join(BASE, "watchdog.log")
STATE = os.path.join(BASE, "state.json")
LOCK = os.path.join(BASE, "watchdog.lock")

STATUS_ARGS = ["status", "--json", "--peers=false"]
CREATE_NO_WINDOW = 0x08000000

LOG_MAX = 262144          # rotate the log once it grows past this (bytes)
COOLDOWN = 300            # min seconds between two failover actions
FORCE_CLEAR_AFTER = 600   # drop a stale force-prefer-derp after this many seconds
REWARN = 1800             # re-log a persistent failure at most every 30 minutes
PROBE_TIMEOUT = 0.8       # TCP connect timeout per probe (seconds)
ALIVE_TIMEOUT = 0.5       # how long to wait for EOF after connect (seconds)

PRIMARY = 900             # region id to stay on; fail over when it dies,
                          # fail back once it recovers
RETURN_STREAK = 3         # consecutive successful PRIMARY probes needed to fail back
RETURN_COOLDOWN = 600     # min seconds between two failback actions

DEAD_RE = re.compile(r"relay server with ID '(\d+)'")

_lock_fd = None


# --- helpers ----------------------------------------------------------------

def log(msg):
    line = "%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line)
        if os.path.getsize(LOG) > LOG_MAX:
            with open(LOG, "r", encoding="utf-8", errors="replace") as f:
                tail = f.readlines()[-400:]
            with open(LOG + ".tmp", "w", encoding="utf-8") as f:
                f.writelines(tail)
            os.replace(LOG + ".tmp", LOG)
    except Exception:
        pass


def run(args, timeout=40):
    try:
        p = subprocess.run(
            [TS] + args,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            creationflags=CREATE_NO_WINDOW,
        )
        return p.stdout.decode("utf-8", "replace")
    except Exception as e:
        log("run %s failed: %s" % (" ".join(args), e))
        return ""


def load_json(out):
    """Parse JSON starting at the first '{' (CLI output may be prefixed by logs)."""
    if not out:
        return None
    i = out.find("{")
    if i < 0:
        return None
    try:
        return json.loads(out[i:])
    except Exception:
        return None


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


def home_region_id(derpmap, code):
    """Map a RegionCode (what Self.Relay shows) to its numeric region id."""
    if not derpmap or not code:
        return 0
    for rid, reg in (derpmap.get("Regions") or {}).items():
        if reg.get("RegionCode") == code:
            return int(rid)
    return 0


def region_by_id(derpmap, rid):
    for k, reg in (derpmap.get("Regions") or {}).items():
        try:
            if int(k) == rid:
                return reg
        except Exception:
            pass
    return None


# --- probing ----------------------------------------------------------------

def tcp_probe(host, port, timeout=PROBE_TIMEOUT):
    """Connect and make sure the peer did not close right away.

    Returns the connect time in seconds, or None when unreachable.

    A TCP forwarder may complete the local handshake and only then discover
    that the target is dead, so a bare connect() is not enough: recv() once and
    treat an immediate EOF as "dead".
    """
    if not host or host in ("none", "0.0.0.0"):
        return None
    try:
        infos = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
    except Exception:
        return None
    for family, stype, proto, _, sa in infos:
        s = socket.socket(family, stype, proto)
        s.settimeout(timeout)
        t0 = time.monotonic()
        try:
            s.connect(sa)
            d = time.monotonic() - t0
            s.settimeout(ALIVE_TIMEOUT)
            try:
                if s.recv(1) == b"":
                    continue  # peer closed at once -> target is unreachable
            except socket.timeout:
                pass          # silent but still connected -> alive
            except Exception:
                continue
            return d
        except Exception:
            pass
        finally:
            try:
                s.close()
            except Exception:
                pass
    return None


def region_probe_time(reg, timeout=PROBE_TIMEOUT):
    """Fastest connect time across the region's nodes, or None if none answer."""
    best = None
    for node in (reg.get("Nodes") or []):
        port = node.get("DERPPort") or 0
        if not port:
            continue
        for key in ("IPv4", "IPv6", "HostName"):
            host = (node.get(key) or "").strip()
            if not host or host == "none":
                continue
            d = tcp_probe(host, port, timeout)
            if d is not None:
                if best is None or d < best:
                    best = d
                break  # this node answered, no need to try its other addresses
    return best


def pick_alternate(derpmap, dead, timeout=PROBE_TIMEOUT):
    """Fastest reachable region other than `dead`."""
    best_id, best_t = 0, None
    for rid, reg in (derpmap.get("Regions") or {}).items():
        try:
            rid = int(rid)
        except Exception:
            continue
        if rid == dead:
            continue
        t = region_probe_time(reg, timeout)
        if t is not None and (best_t is None or t < best_t):
            best_id, best_t = rid, t
    return best_id, best_t


# --- failback ---------------------------------------------------------------

def maybe_return_to_primary(st, now, self_relay):
    """No alert: move back to PRIMARY once it has been reachable long enough.

    The client is sticky, so recovering PRIMARY is not enough on its own.
    Debounce with RETURN_STREAK consecutive good probes plus RETURN_COOLDOWN
    between two failbacks, so a flapping PRIMARY does not cause ping-ponging.
    """
    derpmap = load_json(run(["debug", "derp-map"]))
    if not derpmap:
        return
    home = home_region_id(derpmap, self_relay)
    if not home:
        return

    if home == PRIMARY:
        if st.get("primary_streak"):
            st["primary_streak"] = 0
            save_state(st)
        return

    reg = region_by_id(derpmap, PRIMARY)
    t = region_probe_time(reg, PROBE_TIMEOUT) if reg else None
    if t is None:
        if st.get("primary_streak"):
            st["primary_streak"] = 0
            save_state(st)
        return

    streak = (st.get("primary_streak") or 0) + 1
    st["primary_streak"] = streak
    save_state(st)
    if streak < RETURN_STREAK:
        return
    if now - (st.get("last_return") or 0) < RETURN_COOLDOWN:
        return

    run(["debug", "force-prefer-derp", str(PRIMARY)])
    # last_action is deliberately not touched here: it is the failover cooldown
    # timer, and a failback must not reset its window (otherwise a primary that
    # dies again right after recovering would be stuck on the backup).
    st.update({"forced": PRIMARY, "forced_at": now,
               "last_return": now, "primary_streak": 0})
    save_state(st)
    log("home %s != primary %s, primary reachable (probe=%.0fms) "
        "-> force-prefer-derp %s" % (home, PRIMARY, (t or 0) * 1000, PRIMARY))


# --- main decision ----------------------------------------------------------

def main():
    st = load_state()
    now = time.time()

    status = load_json(run(STATUS_ARGS))
    if status is None:
        return

    health = status.get("Health") or []
    self_relay = ((status.get("Self") or {}).get("Relay") or "").strip()

    dead = 0
    for h in health:
        m = DEAD_RE.search(h)
        if m:
            dead = int(m.group(1))
            break

    derpmap = None

    # ---- a force is already set: confirm it took effect, or time it out ----
    forced = st.get("forced") or 0
    if forced:
        derpmap = load_json(run(["debug", "derp-map"]))
        home = home_region_id(derpmap, self_relay)
        if home == forced:
            run(["debug", "force-prefer-derp", "0"])
            log("switch confirmed: home=%s; cleared force-prefer-derp" % home)
            st["forced"] = 0
            save_state(st)
            return
        if now - (st.get("forced_at") or 0) > FORCE_CLEAR_AFTER:
            run(["debug", "force-prefer-derp", "0"])
            log("force-prefer-derp %s timed out; cleared" % forced)
            st["forced"] = 0
            save_state(st)
            return
        return  # wait for the next round

    if dead == 0:
        maybe_return_to_primary(st, now, self_relay)
        return  # no unreachable-region alert

    if derpmap is None:
        derpmap = load_json(run(["debug", "derp-map"]))
    home = home_region_id(derpmap, self_relay)
    if home and home != dead:
        # The dead region is not our home (the client keeps other regions
        # around for some peers) - leave it alone.
        return

    if now - (st.get("last_action") or 0) < COOLDOWN:
        return

    # ---- L3: find a reachable alternate region (one TCP probe, ~1 RTT) ----
    alt, alt_t = pick_alternate(derpmap, dead)

    if not alt:
        if now - (st.get("last_warn") or 0) > REWARN:
            st["last_warn"] = now
            save_state(st)
            log("home %s unreachable, but no other region is TCP-reachable; "
                "nothing to do" % (home or self_relay))
        return

    run(["debug", "force-prefer-derp", str(alt)])
    st.update({"last_action": now, "forced": alt, "forced_at": now, "dead": dead})
    save_state(st)
    log("home %s (relay %s) unreachable -> force-prefer-derp %s  probe=%.0fms"
        % (home or self_relay, dead, alt, (alt_t or 0) * 1000))


# --- cross-process lock -----------------------------------------------------

def acquire_lock():
    """Non-blocking cross-process lock via msvcrt (released when we exit)."""
    global _lock_fd
    fd = -1
    try:
        fd = os.open(LOCK, os.O_CREAT | os.O_RDWR)
        if os.fstat(fd).st_size == 0:
            os.write(fd, b"0")
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        _lock_fd = fd
        return True
    except Exception:
        if fd >= 0:
            try:
                os.close(fd)
            except Exception:
                pass
        return False


def release_lock():
    global _lock_fd
    if _lock_fd is None:
        return
    try:
        os.lseek(_lock_fd, 0, os.SEEK_SET)
        msvcrt.locking(_lock_fd, msvcrt.LK_UNLCK, 1)
    except Exception:
        pass
    try:
        os.close(_lock_fd)
    except Exception:
        pass
    _lock_fd = None


def run_once():
    """One full decision, guarded by a non-blocking lock (shared entry point)."""
    if not acquire_lock():
        return
    try:
        main()
    except Exception as e:
        log("unexpected: %s" % e)
    finally:
        release_lock()


if __name__ == "__main__":
    try:
        os.makedirs(BASE, exist_ok=True)
    except Exception:
        pass
    run_once()
