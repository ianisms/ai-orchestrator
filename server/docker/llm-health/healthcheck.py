#!/usr/bin/env python3
"""Docker health check for the llm (vLLM) service. Standard library only.

Until the first success after a server start: GET /health_generate. vLLM
answers 200 when the engine can run a forward pass (one dummy pass when idle,
3 ms measured; no GPU work when busy) and 503 with a JSON reason otherwise.
/v1/models only proves the HTTP server is up.

After that: GET /health (API server and engine processes alive, 0.2 ms, no GPU
work). Set GENERATION_PROBE_EVERY_TIME to True to keep probing
/health_generate every interval instead; this file is read on every probe, so
the change needs no restart. It is off because the effect of a forward pass
every 10 s on the card's idle power state has not been measured.

Once per server process: a warm-up. The first long prompt after a start pays
for kernel loading and compilation that vLLM's own start-up warm-up does not
cover (it logs "Triton kernel JIT compilation during inference"). The warm-up
sends a filler prompt of about the same length as a real turn (11.7k tokens)
twice, so the long cold prefill and the short cached-prefix prefill both run
before the container reports healthy. It does not prime the real system prompt
and tool block; the first real turn after an llm-only restart still prefills
those once (about 0.2 s measured on 2026-12-14).

The warm-up is best effort: its outcome never makes the container unhealthy.
A marker file named after the start time of PID 1 keeps it to one run per
server process. A recreated container has an empty /tmp and a restarted one
has a new PID 1 start time, so both warm up again.

Exit 0 = healthy, 1 = not ready. The last line printed shows up in
`docker inspect llm --format '{{json .State.Health}}'`.
"""
import json
import os
import sys
import time
import urllib.error
import urllib.request

BASE = os.environ.get("LLM_HEALTH_BASE_URL", "http://127.0.0.1:8000")
MARKER_DIR = os.environ.get("LLM_HEALTH_MARKER_DIR", "/tmp")
GENERATION_PROBE_EVERY_TIME = False
PROBE_TIMEOUT_S = 4          # vLLM waits this long for the engine before answering 503
WARMUP_TIMEOUT_S = 10        # per warm-up request; the Compose timeout (30s) covers probe + 2 requests
FILLER_LINES = 490           # 11,673 prompt tokens with the Qwen3.6 tokenizer (measured 2026-12-14)


def server_start_id() -> str:
    """Start time of PID 1 in clock ticks; changes whenever the server process is new."""
    try:
        with open("/proc/1/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[19]
    except Exception:
        return "unknown"


def probe(generation: bool) -> tuple[bool, str]:
    name = "health_generate" if generation else "health"
    url = f"{BASE}/{name}" + (f"?timeout_s={PROBE_TIMEOUT_S}" if generation else "")
    try:
        with urllib.request.urlopen(url, timeout=PROBE_TIMEOUT_S + 2) as r:
            return r.status == 200, f"{name} {r.status}"
    except urllib.error.HTTPError as e:
        return False, f"{name} {e.code} {e.read(300).decode(errors='replace')}"
    except Exception as e:
        return False, f"{name} failed: {e!r}"


def warm_up() -> str:
    with urllib.request.urlopen(f"{BASE}/v1/models", timeout=3) as r:
        model = json.load(r)["data"][0]["id"]
    filler = "".join(
        f"Note {i}: the spare batteries, the label maker and two extension cords are in the hallway closet.\n"
        for i in range(FILLER_LINES)
    )
    body = json.dumps({
        "model": model,
        "messages": [
            {"role": "system", "content": filler},
            {"role": "user", "content": "Reply with the single word OK."},
        ],
        "max_tokens": 8,
        "temperature": 0,
    }).encode()
    parts = []
    for name in ("cold", "cached"):
        req = urllib.request.Request(
            f"{BASE}/v1/chat/completions", data=body, headers={"Content-Type": "application/json"}
        )
        t0 = time.monotonic()
        with urllib.request.urlopen(req, timeout=WARMUP_TIMEOUT_S) as r:
            usage = json.load(r).get("usage") or {}
        parts.append(f"{name} {time.monotonic() - t0:.2f}s")
    return f"warm-up ok ({usage.get('prompt_tokens')} prompt tokens): " + ", ".join(parts)


def main() -> int:
    marker = os.path.join(MARKER_DIR, f"llm-warm.{server_start_id()}")
    warm = os.path.exists(marker)
    ok, detail = probe(generation=GENERATION_PROBE_EVERY_TIME or not warm)
    if not ok:
        print(detail)
        return 1
    if warm:
        print(f"{detail}; warm since start")
        return 0
    try:
        result = warm_up()
    except Exception as e:
        result = f"warm-up failed, not retried: {e!r}"
    try:
        with open(marker, "w") as f:
            f.write(result + "\n")
    except OSError as e:
        result += f" (marker not written: {e!r})"
    print(f"{detail}; {result}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
