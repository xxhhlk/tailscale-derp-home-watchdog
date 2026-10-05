# tailscale-derp-home-watchdog

A small watchdog that works around a Tailscale client bug: **when the DERP
region a node is currently homed on goes down, the client does not move to
another region.** This tool detects the dead home region, forces the client
onto a reachable one, and — once the original region comes back — forces it
back.

Two implementations are included, both tested in production:

| Platform | Trigger | Failover | Failback |
| --- | --- | --- | --- |
| Linux / router (`linux/`) | resident daemon, 2 s poll | seconds | ~3 min |
| Windows (`windows/`) | resident daemon, 3 s poll | ~15 s | ~3 min |

---

## The problem

`wgengine/magicsock/derp.go`, `maybeSetNearestDERP()`:

```go
preferredDERP := report.PreferredDERP
if preferredDERP == 0 {
    // Perhaps UDP is blocked. Pick a deterministic but arbitrary one.
    preferredDERP = c.pickDERPFallback()
}
```

and `pickDERPFallback()` returns `c.myDerp` unchanged whenever `myDerp != 0`.

So once netcheck degrades `PreferredDERP` to `0` (it cannot decide on a region —
in the reproduction the dead region's STUN probes ate the whole `ReportTimeout`
budget and the HTTPS fallback never ran), the client keeps the dead region
forever. Two symptoms make this easy to confirm:

* `tailscale status --json` shows a `Health` entry like
  `could not connect to the relay server with ID '900'`
* `tailscale debug metrics` shows `derp_home_change` frozen and
  `derp_home_fallback` stuck at `0`

A standalone `tailscale netcheck` run *does* compute a correct preferred region,
which is what makes this confusing at first.

Reproduced on the same client version with three different failure modes (a TCP
forwarder that accepts then closes, a soft port failure, and a hard
connection-refused), over both a tunnelled and a direct path — none of them
switched. Other clients on the tailnet showed the same behaviour.

## What this does

Forces the client onto a working region with the only reliable lever Tailscale
exposes:

```
tailscale debug force-prefer-derp <region-id>
tailscale debug force-prefer-derp 0     # clear the override
```

`force-prefer-derp 0` is issued again as soon as the move is confirmed, so the
client is never pinned permanently.

## How it decides

**Failover** (a home region is unreachable) requires all three:

1. `Health` in `tailscale status --json` contains
   `could not connect to the relay server with ID 'N'`
2. `N` is the current home region (`Self.Relay` resolved through
   `tailscale debug derp-map`)
3. another region answers on its DERP port over TCP — the fastest one wins

**Failback** (the primary region is healthy again) requires the primary to probe
OK `RETURN_STREAK` times in a row, and is rate-limited by `RETURN_COOLDOWN` so a
flapping primary does not cause ping-ponging. The client is sticky, so
recovering the primary is not enough on its own.

### Why raw TCP probes instead of `tailscale netcheck`

`netcheck` waits for a full report (3–5 s). All the decision needs is "is that
other region reachable", which is one TCP connect (~1 RTT, tens of ms).

**Important caveat:** if the probe path goes through a TCP forwarder that
accepts the local connection *before* dialing the target, a dead target still
completes the handshake. A bare `connect()` therefore reports success. Both
implementations `recv()` once after connecting and treat an immediate `EOF` as
"dead".

## Repository layout

```
linux/
  derp_home_watchdog.py     decision + action (failover, failback, force clear)
  derp_home_daemon.sh       resident 2 s trigger, --ensure / --stop / --status
  services-start.example    boot-hook snippet (starts daemon, registers cron)
windows/
  derp_home_watchdog.py     same logic, Windows host adaptation
  derp_home_daemon.py       resident 3 s trigger, --ensure / single instance
  derp_check.py             one-shot diagnostic
  install-scheduled-task.ps1  registers/removes the keep-alive scheduled task
```

## Requirements

* Tailscale CLI reachable (`tailscale status`, `tailscale debug derp-map`,
  `tailscale debug force-prefer-derp`)
* At least two DERP regions in your tailnet's DERP map — this is aimed at
  self-hosted DERP setups
* Linux: Python 3, `flock` (i.e. `fcntl`), a shell
* Windows: Python 3 (the installer looks for `pythonw.exe`), Task Scheduler

## Install

### Linux / router

```sh
# 1. copy the scripts
cp linux/derp_home_watchdog.py linux/derp_home_daemon.sh /jffs/MyScripts/
chmod 755 /jffs/MyScripts/derp_home_daemon.sh

# 2. edit the paths / PRIMARY at the top of both files for your box
#    (TS, PY, WD, SELF, and PRIMARY in derp_home_watchdog.py)

# 3. register the boot hook
#    append the block from linux/services-start.example to /jffs/scripts/services-start

# 4. start it now
/bin/sh /jffs/MyScripts/derp_home_daemon.sh --ensure
```

`cru` entries live in tmpfs, so the boot hook re-registers them on every boot.
That is why the snippet is idempotent.

### Windows

```powershell
# 1. copy the scripts
New-Item -ItemType Directory -Force C:\ProgramData\derp-watchdog
Copy-Item windows\*.py C:\ProgramData\derp-watchdog\

# 2. edit PRIMARY / paths at the top of derp_home_watchdog.py

# 3. register the keep-alive task (elevated PowerShell)
powershell -ExecutionPolicy Bypass -File windows\install-scheduled-task.ps1
```

The task uses two triggers: `AtLogOn` (start promptly) and a time-based
repetition every 5 minutes (keep-alive). **A task with only an `AtLogOn` trigger
does not start its repetition while a user is already logged on**, which would
leave the keep-alive dead — hence the second trigger.

To remove it:

```powershell
powershell -ExecutionPolicy Bypass -File windows\install-scheduled-task.ps1 -Uninstall
```

## Configuration

Everything lives in a small block at the top of `derp_home_watchdog.py`:

| Setting | Default | Meaning |
| --- | --- | --- |
| `PRIMARY` | `900` | region id you want to stay on; fail over when it dies, fail back once it recovers |
| `COOLDOWN` | `300` | minimum seconds between two failover actions |
| `FORCE_CLEAR_AFTER` | `600` | drop a stale `force-prefer-derp` after this long |
| `RETURN_STREAK` | `3` | consecutive good primary probes before failing back |
| `RETURN_COOLDOWN` | `600` | minimum seconds between two failbacks |
| `PROBE_TIMEOUT` | `0.8` | TCP connect timeout per probe |
| `ALIVE_TIMEOUT` | `0.5` | how long to wait for EOF after connect |
| `REWARN` | `1800` | re-log a persistent failure at most this often |

`PRIMARY` is deliberately a hardcoded region id. Set it to your own; list your
regions with:

```sh
tailscale debug derp-map | grep -E '"RegionID|RegionCode'
```

## Verifying

Run the diagnostic to see the current state and whether each region answers:

```sh
# Linux
/opt/bin/python3 /jffs/MyScripts/derp_home_watchdog.py   # one round, logs only
# Windows
python C:\ProgramData\derp-watchdog\derp_check.py
```

To test failover end to end, stop the DERP server of your primary region and
watch the log:

```
2026-10-05 05:36:36 home 900 (relay 900) unreachable -> force-prefer-derp 901  probe=15ms
2026-10-05 05:36:39 switch confirmed: home=901; cleared force-prefer-derp
```

Then start it again and watch the failback (a few minutes later):

```
2026-10-05 05:40:43 home 901 != primary 900, primary reachable (probe=0ms) -> force-prefer-derp 900
2026-10-05 05:40:55 switch confirmed: home=900; cleared force-prefer-derp
```

Measured end to end: failover ~13–15 s (of which ~10 s is the client's own
failure detection, which no watchdog can shorten), failback ~3 min.

## Notes and limitations

* Failover only acts when another region is genuinely reachable; if every region
  is down, or the control plane is unreachable, nothing happens.
* The client's own failure detection (~10 s) is unavoidable and dominates the
  failover time.
* The client may occasionally return to the preferred region on its own after
  roughly 20 minutes, but this is slow and not guaranteed — hence the explicit
  failback.
* `tailscale debug force-prefer-derp` is an undocumented debug command. It is
  the only reliable lever available today; if it changes, the action step needs
  updating.
* Upstream has an open report for the underlying bug (tailscale/tailscale
  #15776, filed by a Tailscale developer, open for well over a year with no
  fix). This tool is a workaround, not a fix.

## License

MIT — see [LICENSE](LICENSE).
