from __future__ import annotations

import logging
import os
import threading
import time
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ValidationError, field_validator

_LOG = logging.getLogger("orchestrator.settings")

_CONFIG_PATH_ENV = "ORCH_CONFIG_PATH"
_DEFAULT_CONFIG_PATH = "/ai/server/config/config.yaml"
_COMPONENT_CONFIG_PATH_ENV = "ORCH_COMPONENT_CONFIG_PATH"
_DEFAULT_COMPONENT_CONFIG_PATH = "/ai/server/modules/orchestrator/config/config.yaml"
# A config file that changed less than this long ago may still be in the middle of a save
# (editors that write in place truncate the file first); it is read on a later access.
_SETTLE_S = 0.2


class Settings(BaseModel):
    ORCH_GRPC_BIND: str = "[::]:7000"

    STT_GRPC_TARGET: str = "127.0.0.1:50051"
    LLM_BASE_URL: str = "http://127.0.0.1:8000"
    LLM_MODEL: str | None = None
    TTS_BASE_URL: str = "http://127.0.0.1:9001"
    LLM_PROMPT_PATH: str = "/ai/server/config/prompt.md"
    TOOLS_MCP_URL: str = "http://127.0.0.1:9102/mcp"

    DEFAULT_SAMPLE_RATE_HZ: int = 16000
    ORCH_BARGE_IN_MIN_BYTES: int = 640
    STT_EOS_IDLE_MS: int = 600

    BATCH_MAX_CHARS: int = 180
    BATCH_MAX_MS: int = 300

    LOG_DIR: str = "/ai/server/modules/orchestrator/logs"
    LOG_LEVEL: str = "INFO"
    ORCH_CODE_RELOAD: bool = False  # run_orchestrator.sh: restart the server when code under modules/ changes
    ORCH_SHUTDOWN_GRACE_S: float = 1.0
    ORCH_START_TIMEOUT_S: float = 2.0
    ORCH_OUTQ_MAX: int = 500
    ORCH_INQ_AUDIO_MAX: int = 300
    ORCH_INQ_TEXT_MAX: int = 50
    ORCH_PIPELINE_IDLE_TIMEOUT_S: float = 8.0
    ORCH_TURN_MAX_S: float = 90.0
    ORCH_LOG_KV: bool = True
    ORCH_LOG_STREAMING: bool = False
    ORCH_LOG_STREAM_EVERY_N: int = 50
    ORCH_METRICS_PORT: int = 9110
    ORCH_STATUS_ENABLED: bool = True
    ORCH_STATUS_PORT: int = 9111
    ENABLE_STORED_HISTORY: bool = False
    ORCH_HISTORY_DB: str = "/ai/server/state/orchestrator_history.sqlite3"
    ORCH_SESSION_TTL_S: float = 3600.0
    ORCH_SESSION_MAX: int = 200
    ORCH_SESSION_DEGRADE_THRESHOLD: float = 0.85
    ORCH_SESSION_HARD_EVICT_FACTOR: float = 1.25
    ORCH_HISTORY_DEGRADED_TOKENS: int = 512
    ORCH_TOOL_PARALLELISM: int = 1
    ORCH_TOOL_TIMEOUT_S: float = 20.0

    # Voice gate (modules/orchestrator/core/voice_gate.py). Ships in monitor mode:
    # decisions are logged, nothing is blocked, until the threshold is calibrated
    # and the approval flows exist.
    VOICE_GATE_MODE: str = "monitor"  # off | monitor | enforce
    VOICE_GATE_MIN_SCORE: float | None = None  # global floor; a profile's own threshold (enrollment) sits on top
    VOICE_GATE_TRUSTED_SPEAKER_NETS: list[str] = []  # CIDRs of speaker devices, e.g. ["192.0.2.50/32"]
    # Origin signal: False = the gRPC peer address must be in the trusted nets; True = the
    # turn must carry a verified device credential (security/SESSION_BINDING.md). Turn this
    # on once every speaker attests (DEVICE_IDENTITY_REQUIRE).
    VOICE_GATE_REQUIRE_DEVICE: bool = False
    VOICE_GATE_IDENTIFY_TOOL: str = "identify_speaker"
    VOICE_GATE_DEFAULT_RISK: str = "write"
    VOICE_GATE_TOOL_RISK: dict[str, str] = {
        "weather_forecast": "read",
        "current_time": "read",
        "news_search": "read",
        "stock_quote": "read",
        "translate": "read",
        "local_places_search": "read",
        "place_summary": "read",
        "place_details": "read",
        "network_status": "read",
        "server_health": "read",
        "get_person_id": "read",
        "homeassistant__homeassistant_GetLiveContext": "read",
        "homeassistant__GetDateTime": "read",
        "timer_alarm": "write",
        "household_memory": "write",
        "household_profiles": "write",
        "location_preferences": "write",
        "homeassistant__intent_HassTurnOn": "write",
        "homeassistant__intent_HassTurnOff": "write",
        "push_notify": "high",
        "homeassistant__HassBroadcast": "high",
        "speaker_identity": "high",
    }
    VOICE_GATE_READ_ACTIONS: dict[str, list[str]] = {
        "timer_alarm": ["status", "list"],
        "household_memory": ["get", "search"],
        "household_profiles": ["get", "get_active"],
        "location_preferences": ["get_default", "resolve_query"],
        "speaker_identity": ["verify", "identify", "list_enrollments"],
    }
    # Device identity (modules/orchestrator/core/device_identity.py). The registry
    # holds enrolled speaker keys; scripts/enroll_device.py manages it. The
    # credential is verified at connect, enforced when DEVICE_IDENTITY_REQUIRE is on,
    # and read by the voice gate when VOICE_GATE_REQUIRE_DEVICE is on.
    DEVICE_REGISTRY_PATH: str = "/ai/server/state/device_registry.json"
    DEVICE_CHALLENGE_TTL_S: int = 30
    DEVICE_CREDENTIAL_TTL_S: int = 600  # 300 to 900
    # Refuse a Converse stream that presents no valid x-device-credential (fail closed).
    # Off until every speaker runs with device_identity_enable; then on.
    DEVICE_IDENTITY_REQUIRE: bool = False

    # Admin-run voice enrollment (modules/orchestrator/core/voice_enrollment.py,
    # scripts/enroll_voice.py, security/VOICE_ENROLLMENT.md). Sessions are bound to a
    # device; a stream with no device identity never enters enrollment unless the
    # development switch below is set.
    VOICE_ENROLLMENT_SESSIONS_PATH: str = "/ai/server/state/voice_enrollment_sessions.json"
    VOICE_ENROLLMENT_PROFILES_PATH: str = "/ai/server/state/speaker_identity.json"
    VOICE_ENROLLMENT_SAMPLE_TOOL: str = "enrollment_sample"
    VOICE_ENROLLMENT_ALLOW_UNBOUND_DEVICE: bool = False

    ORCH_TOOL_RESULT_MAX_CHARS: int = 3000
    ORCH_TOOL_SUMMARY_MAX_CHARS: int = 6000
    # After tools run, speak the reply the model writes with the tool results in context
    # (two LLM calls per tool turn). False restores the separate plain-style synthesis call.
    ORCH_TOOL_DIRECT_ANSWER: bool = True
    ORCH_READINESS_WAIT_S: float = 120.0
    ORCH_READINESS_POLL_S: float = 2.0

    STT_GRPC_TIMEOUT_S: float = 90.0
    STT_REQ_TIMEOUT_S: float = 0.25
    LLM_IDLE_TIMEOUT_S: float = 10.0
    LLM_TEMPERATURE: float = 0.3
    LLM_TOP_P: float = 0.95
    LLM_HISTORY_TOKENS: int = 3072
    LLM_MAX_TOKENS: int = 200
    LLM_WARMUP_DELAY_MS: int = 0
    LLM_WARMUP_ENABLED: bool = True
    LLM_TOOL_DESCRIPTIONS_MAX: int = 0
    TTS_HTTP_TIMEOUT_S: float = 30.0

    TTS_EXPAND: str = "general"

    @field_validator("TTS_EXPAND", mode="before")
    @classmethod
    def _coerce_tts_expand(cls, v: Any) -> str:
        if isinstance(v, int):
            return "general" if v else "none"
        return str(v)

    TTS_SENTENCE_PAUSE_MS: int = 60
    TTS_CROSSFADE_MS: int = 16
    TTS_MIN_CHUNK_CHARS: int = 25
    TTS_MIN_CHUNK_WORDS: int = 4
    TTS_HIGHPASS_HZ: float = 100.0
    TTS_TARGET_PEAK: float = 0.65
    TTS_MAX_GAIN: float = 4.0
    TTS_FADE_MS: float = 3.0
    TTS_TAIL_MS: float = 10.0
    TTS_PITCH_SEMITONES: float = 0.8
    TTS_SPEAKING_RATE: float = 1.08
    TTS_MOOD: str = "neutral"
    TTS_MOODS: dict = {}
    TTS_SPEAKER_ID: int | None = None


class SettingsError(RuntimeError):
    """A config file or an environment override cannot be turned into valid Settings."""


def _yaml_error_text(exc: yaml.YAMLError) -> str:
    # Position and reason only; the offending line of the file is not echoed into the log.
    problem = getattr(exc, "problem", None) or exc.__class__.__name__
    context = getattr(exc, "context", None)
    text = f"{context}: {problem}" if context else str(problem)
    mark = getattr(exc, "problem_mark", None)
    if mark is not None:
        text += f" (line {mark.line + 1}, column {mark.column + 1})"
    return text


def _short(value: Any, limit: int = 60) -> str:
    text = repr(value)
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _read_yaml(path: Path) -> dict[str, Any]:
    """Keys of one config file, upper-cased. A missing or empty file is {}; a broken one raises."""
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError) as exc:
        raise SettingsError(f"{path}: cannot read file: {exc}") from exc

    try:
        data = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        raise SettingsError(f"{path}: YAML syntax error: {_yaml_error_text(exc)}") from exc

    if data is None:
        return {}
    if not isinstance(data, dict):
        raise SettingsError(f"{path}: top level must be 'KEY: value' lines, found a {type(data).__name__}")

    return {str(k).upper(): v for k, v in data.items()}


def _load_settings(global_path: Path, component_path: Path) -> Settings:
    """Build Settings from environment > component YAML > global YAML > field default.

    Both files are parsed and every value is validated before anything is returned,
    so a caller either gets a complete Settings object or a SettingsError.
    """
    global_data = _read_yaml(global_path)
    component_data = _read_yaml(component_path)
    values: dict[str, Any] = {}
    sources: dict[str, str] = {}

    for name in Settings.model_fields:
        env_val = os.getenv(name)
        if env_val is not None:
            values[name] = env_val
            sources[name] = f"environment variable {name}"
            continue
        if name in component_data:
            values[name] = component_data[name]
            sources[name] = str(component_path)
            continue
        if name in global_data:
            values[name] = global_data[name]
            sources[name] = str(global_path)

    try:
        return Settings(**values)
    except ValidationError as exc:
        problems = []
        for err in exc.errors():
            loc = [str(part) for part in err.get("loc") or ()]
            source = sources.get(loc[0], "code default") if loc else "unknown"
            problems.append(f"{'.'.join(loc) or '?'} (from {source}): {err.get('msg')}, got {_short(err.get('input'))}")
        raise SettingsError("invalid value: " + "; ".join(problems)) from exc


def _file_state(path: Path) -> tuple | None:
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        return ("unreadable", exc.errno)
    return (st.st_mtime_ns, st.st_size)


def _gone(state: tuple | None) -> bool:
    return state is None or state[1] == 0


def _settling(*states: tuple | None) -> bool:
    now = time.time_ns()
    limit = int(_SETTLE_S * 1e9)
    return any(st is not None and isinstance(st[0], int) and 0 <= now - st[0] < limit for st in states)


class SettingsProxy:
    """Hot-reloading view of Settings.

    Every attribute read checks the two config files (mtime and size). When one changed
    and has been left alone for _SETTLE_S, the whole configuration is rebuilt and validated
    first, and only then swapped in. If that fails, or the main file has vanished or been
    emptied, the last good settings stay in use, one warning is logged, and the next attempt
    happens when a file changes again. If there are no good settings yet (process start),
    the read raises SettingsError instead of running on code defaults.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._settings: Settings | None = None  # last good settings
        self._seen: tuple | None = None  # file state at the last load attempt
        self._error: str | None = None  # why the last load attempt failed
        self._had_content = (False, False)  # (main file, component file) were non-empty at the last good load
        self._gone_since: float | None = None

    def _config_path(self) -> Path:
        return Path(os.getenv(_CONFIG_PATH_ENV, _DEFAULT_CONFIG_PATH))

    def _component_config_path(self) -> Path:
        return Path(os.getenv(_COMPONENT_CONFIG_PATH_ENV, _DEFAULT_COMPONENT_CONFIG_PATH))

    def _mid_save(self, states: tuple) -> bool:
        """True while a changed file should not be read yet because a save may be in progress."""
        if any(had and _gone(st) for had, st in zip(self._had_content, states)):
            # A file that had content looks missing or empty: an editor writing in place
            # truncates first. Act on it only if it stays that way.
            now = time.monotonic()
            if self._gone_since is None:
                self._gone_since = now
            if now - self._gone_since < _SETTLE_S:
                return True
        else:
            self._gone_since = None
        return _settling(*states)

    def _load_if_needed(self) -> Settings:
        path = self._config_path()
        component_path = self._component_config_path()
        note: tuple[int, str] | None = None

        with self._lock:
            states = (_file_state(path), _file_state(component_path))
            seen = (path, states[0], component_path, states[1])
            current = self._settings
            if seen != self._seen and not (current is not None and self._mid_save(states)):
                loaded: Settings | None = None
                problem = ""
                try:
                    if self._had_content[0] and _gone(states[0]):
                        raise SettingsError(f"{path}: file is missing or empty (it was not when the settings in use were loaded)")
                    loaded = _load_settings(path, component_path)
                except SettingsError as exc:
                    problem = str(exc)

                if current is not None and (_file_state(path), _file_state(component_path)) != states:
                    pass  # a file changed while it was being read: look again on the next access
                elif loaded is None:
                    self._seen = seen
                    self._error = problem
                    if current is not None:
                        note = (
                            logging.WARNING,
                            f"config reload failed; keeping the last good settings until the file changes again: {problem}",
                        )
                else:
                    recovered = self._error is not None
                    self._seen = seen
                    self._settings = loaded
                    self._error = None
                    self._had_content = (not _gone(states[0]), not _gone(states[1]))
                    if states[0] is None:
                        note = (logging.WARNING, f"config file {path} not found; using code defaults and environment variables only")
                    elif current is not None:
                        note = (logging.INFO, f"config reloaded from {path}" + (" (earlier error cleared)" if recovered else ""))
                    current = loaded
            error = self._error

        if note is not None:
            _LOG.log(note[0], note[1])
        if current is None:
            raise SettingsError(f"cannot start without valid settings: {error}")
        return current

    def __getattr__(self, name: str) -> Any:
        return getattr(self._load_if_needed(), name)


settings = SettingsProxy()
