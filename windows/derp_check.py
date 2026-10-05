#!/usr/bin/env python3
# ============================================================================
# derp_check.py
#
# One-shot diagnostic: what region is this client homed on, is anything
# unhealthy, and is each region actually reachable over TCP right now.
#
# Region codes are printed as-is (they come from the DERP map), but the
# numeric region id is printed too, so the output stays readable even on a
# console whose code page mangles non-ASCII names.
#
# Usage:
#   python derp_check.py
# ============================================================================

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import derp_home_watchdog as w

st = w.load_json(w.run(w.STATUS_ARGS)) or {}
dm = w.load_json(w.run(["debug", "derp-map"])) or {}

home = w.home_region_id(dm, ((st.get("Self") or {}).get("Relay") or "").strip())

print("backend    :", st.get("BackendState"))
print("home_region:", home, "(primary is %d)" % w.PRIMARY)
print("health     :", st.get("Health"))
for rid, reg in (dm.get("Regions") or {}).items():
    t = w.region_probe_time(reg)
    print("region %s code=%s probe=%s" % (
        rid, reg.get("RegionCode"),
        ("%.0fms" % (t * 1000)) if t is not None else "UNREACHABLE"))
