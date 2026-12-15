"""Tests for the gRPC keepalive settings and the container health check.

No audio hardware and no server: pure checks plus one short run of the real
health monitor against a closed local port.
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import tempfile
import time
import types
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# openWakeWord is not installed off-device; the client only needs the name to import.
if "openwakeword" not in sys.modules:
    _oww = types.ModuleType("openwakeword")
    _oww_model = types.ModuleType("openwakeword.model")
    _oww_model.Model = type("Model", (), {"__init__": lambda self, *a, **k: None})
    _oww.model = _oww_model
    sys.modules["openwakeword"] = _oww
    sys.modules["openwakeword.model"] = _oww_model

from modules.speaker import orchestrator as orch  # noqa: E402
from modules.speaker.capture_streamer import CaptureStreamer  # noqa: E402
from modules.speaker.config import AppConfig  # noqa: E402
from modules.speaker.events_bus import EventBus  # noqa: E402
from modules.speaker.grpc_client import (  # noqa: E402
    SERVER_DEFAULT_MIN_PING_INTERVAL_MS,
    OrchestratorGrpcConfig,
    channel_options,
    keepalive_warning,
)


# ---- keepalive -------------------------------------------------------------

def test_default_ping_interval_is_not_below_what_a_default_server_permits():
    assert SERVER_DEFAULT_MIN_PING_INTERVAL_MS == 300000
    assert AppConfig().grpc_keepalive_time_ms >= SERVER_DEFAULT_MIN_PING_INTERVAL_MS
    assert AppConfig().grpc_keepalive_permit_without_calls is False
    g = OrchestratorGrpcConfig(target="x", session_id="s")
    assert g.keepalive_time_ms >= SERVER_DEFAULT_MIN_PING_INTERVAL_MS
    assert g.keepalive_permit_without_calls is False


def test_shipped_config_yaml_is_not_below_the_server_minimum():
    data = yaml.safe_load((ROOT / "config" / "config.yaml").read_text(encoding="utf-8"))
    assert int(data["grpc_keepalive_time_ms"]) >= SERVER_DEFAULT_MIN_PING_INTERVAL_MS
    assert data["grpc_keepalive_permit_without_calls"] is False
    assert int(data["grpc_keepalive_timeout_ms"]) >= 5000


def test_channel_options_come_from_the_config():
    g = OrchestratorGrpcConfig(target="x", session_id="s", keepalive_time_ms=310000, keepalive_timeout_ms=10000)
    opts = dict(channel_options(g))
    assert opts["grpc.keepalive_time_ms"] == 310000
    assert opts["grpc.keepalive_timeout_ms"] == 10000
    assert opts["grpc.keepalive_permit_without_calls"] == 0
    g.keepalive_permit_without_calls = True
    assert dict(channel_options(g))["grpc.keepalive_permit_without_calls"] == 1


def test_warning_only_for_intervals_a_default_server_rejects():
    g = OrchestratorGrpcConfig(target="x", session_id="s")
    assert keepalive_warning(g) == ""
    g.keepalive_time_ms = 5000          # the previous setting
    assert "too_many_pings" in keepalive_warning(g)
    g.keepalive_time_ms = 20000
    assert keepalive_warning(g) != ""
    g.keepalive_time_ms = 300000
    assert keepalive_warning(g) == ""


def test_capture_streamer_passes_keepalive_settings_to_the_grpc_client():
    async def build():
        with tempfile.TemporaryDirectory() as td:
            cfg = AppConfig()
            cfg.vad_calibration_path = str(Path(td) / "vad.json")
            cfg.conversation_id_state_path = str(Path(td) / "conv.txt")
            cfg.grpc_keepalive_time_ms = 420000
            cfg.grpc_keepalive_timeout_ms = 15000
            cfg.grpc_keepalive_permit_without_calls = True
            s = CaptureStreamer(cfg, asyncio.Queue(), asyncio.Queue(), EventBus())
            return s.grpc.cfg

    g = asyncio.run(build())
    assert (g.keepalive_time_ms, g.keepalive_timeout_ms, g.keepalive_permit_without_calls) == (420000, 15000, True)


# ---- health check ------------------------------------------------------------

def _load_healthcheck(path: Path):
    spec = importlib.util.spec_from_file_location("speaker_healthcheck", ROOT / "docker" / "healthcheck.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.HEALTH_PATH = str(path)
    return mod


def test_healthcheck_reads_what_the_client_writes(capsys):
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "speaker_health.json"
        hc = _load_healthcheck(path)

        assert hc.main() == 1                                     # no file yet

        fresh = {"ts": time.time(), "server_reachable": True, "server_target": "x", "interval_s": 10.0, "timeout_s": 3.0}
        path.write_text(json.dumps(fresh))
        assert hc.main() == 0

        fresh["server_reachable"] = False                         # server down is reported, not unhealthy
        path.write_text(json.dumps(fresh))
        assert hc.main() == 0
        assert "server_reachable=False" in capsys.readouterr().out

        stale = dict(fresh, ts=time.time() - 60)                  # limit is 3 * (10 + 3) + 5 = 44 s
        path.write_text(json.dumps(stale))
        assert hc.main() == 1

        path.write_text(json.dumps({"server_reachable": True}))   # no timestamp at all
        assert hc.main() == 1

        path.write_text(json.dumps({"ts": time.time(), "server_reachable": True}))  # file from the unpatched client
        assert hc.main() == 0

        path.write_text("not json")
        assert hc.main() == 1


def test_health_monitor_refreshes_the_file_on_every_probe():
    async def scenario():
        with tempfile.TemporaryDirectory() as td:
            cfg = AppConfig()
            cfg.server_target = "127.0.0.1:1"      # nothing listens here
            cfg.health_path = str(Path(td) / "speaker_health.json")
            cfg.health_check_interval_s = 0.2
            cfg.health_check_timeout_s = 0.2
            stop = asyncio.Event()
            task = asyncio.create_task(orch._health_monitor(cfg, stop))
            seen = []
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline and len(set(seen)) < 3:
                await asyncio.sleep(0.1)
                try:
                    seen.append(json.loads(Path(cfg.health_path).read_text())["ts"])
                except Exception:
                    pass
            last = json.loads(Path(cfg.health_path).read_text())
            stop.set()
            await asyncio.wait_for(task, timeout=5.0)
            return seen, last

    seen, last = asyncio.run(scenario())
    assert len(set(seen)) >= 3, "ts must keep changing while the client is alive"
    assert last["server_reachable"] is False
    assert last["interval_s"] == 0.2 and last["timeout_s"] == 0.2
    hc_path = Path(tempfile.gettempdir()) / "unused"
    assert _load_healthcheck(hc_path).DEFAULT_MAX_AGE_S > 0
