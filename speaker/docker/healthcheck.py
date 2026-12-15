#!/usr/bin/env python
import json
import os
import sys
import time

# Written by modules/speaker/orchestrator.py::_health_monitor on every probe:
#   {"ts": <unix time>, "server_reachable": bool, "server_target": str,
#    "interval_s": float, "timeout_s": float}
HEALTH_PATH = os.environ.get("SPEAKER_HEALTH_PATH", "/tmp/speaker_health.json")
DEFAULT_MAX_AGE_S = 45.0


def main() -> int:
    try:
        with open(HEALTH_PATH, "r", encoding="utf-8") as f:
            d = json.load(f)
    except Exception as exc:  # pragma: no cover - best effort health
        print(f"health: no file ({exc})")
        return 1

    # Healthy = the client's event loop refreshed the file recently. Three missed
    # probes (interval + probe timeout each) count as stale.
    try:
        max_age = 3.0 * (float(d["interval_s"]) + float(d["timeout_s"])) + 5.0
    except Exception:
        max_age = DEFAULT_MAX_AGE_S
    try:
        age = time.time() - float(d.get("ts", 0))
    except Exception:
        age = float("inf")
    if age > max_age:
        print(f"health: stale (last update {age:.0f}s ago, limit {max_age:.0f}s)")
        return 1

    # Server reachability is reported but does not make the client unhealthy.
    print(f"health: ok (server_reachable={bool(d.get('server_reachable'))})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
