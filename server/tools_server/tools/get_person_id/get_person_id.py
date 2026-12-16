"""get_person_id — meta-tool for transparent person identification.

Flow
----
1. Orchestrator tees client turn audio into a WAV file and injects
   ``[AUDIO_REF session_id=X audio_id=Y]`` into the LLM system context.

2. LLM calls this tool when it needs to know who is speaking, passing the
   session_id and audio_id from the current [AUDIO_REF].

3. Tool first checks the SQLite session cache.  If there is a live hit it
   returns the person's name immediately — no audio processing needed.

4. On a cache miss, it reads the WAV file and runs NeMo speaker embedding
   + cosine similarity against enrolled person profiles.

5. If confidence >= threshold, the result is cached and the name returned.

6. If no biometric match, the tool returns a sentinel string telling the LLM
   to ask the user their name, then call again with stated_name set.

7. On a stated_name call the tool records a PENDING enrollment and does not
   identify the speaker. A stated name is a claim, not proof: it never joins a
   profile and never sets the session identity. Pending enrollments take effect
   only after approval (scripts/approve_enrollment.py today; phone approval later).

8. identify_speaker is a second, orchestrator-only tool (hidden from the model)
   that returns the best match and raw score as JSON, with no cache and no
   enrollment. The orchestrator's voice gate applies its own threshold to it.

Container paths
---------------
  audio:   /app/state/client_audio/{session_id}_{audio_id}.wav
  profile: /app/state/speaker_identity.json  (shared with speaker_identity)
  cache:   /app/state/person_sessions.sqlite3
"""


import concurrent.futures
import json
import logging
import math
import re
import sqlite3
import threading
import time
import wave
from pathlib import Path
from typing import Annotated, Any, List, Optional

from pydantic import Field

from utils.tool_config import load_tool_config
from utils.tool_logging import log_tool_call, log_tool_result
from utils.tool_meta import get_param_meta, get_tool_config

_DEFAULT_AUDIO_DIR = Path("/app/state/client_audio")
_DEFAULT_STATE_FILE = Path("/app/state/speaker_identity.json")
_DEFAULT_SESSION_DB = Path("/app/state/person_sessions.sqlite3")
_DEFAULT_THRESHOLD = 0.78
_DEFAULT_PENDING_FILE = Path("/app/state/pending_enrollments.json")
_MAX_PENDING = 20
# session_id comes from the client; keep it to a plain token so it cannot steer the file path.
_SAFE_REF = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


def _safe_ref(value: str) -> bool:
    return bool(_SAFE_REF.match(value)) and ".." not in value


def _load_pending(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        items = data.get("pending") if isinstance(data, dict) else None
        return [x for x in items if isinstance(x, dict)] if isinstance(items, list) else []
    except Exception:
        return []


def _save_pending(path: Path, items: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"pending": items[-_MAX_PENDING:]}, ensure_ascii=True, indent=2), encoding="utf-8")


_DEFAULT_TTL_S = 3600

_MODEL_CACHE: dict[str, object] = {}
# One load at a time: the warm-up thread and the first tool call can ask for the model together.
_MODEL_LOCK = threading.Lock()


# ------------------------------------------------------------------ #
# Config                                                               #
# ------------------------------------------------------------------ #

def _load_config() -> dict[str, Any]:
    return load_tool_config(__file__)


# ------------------------------------------------------------------ #
# Person profile store (mirrors speaker_identity internals)           #
# ------------------------------------------------------------------ #

def _load_profiles(state_file: Path) -> dict[str, Any]:
    if not state_file.exists():
        return {}
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
        profiles = data.get("profiles") if isinstance(data, dict) else None
        return profiles if isinstance(profiles, dict) else {}
    except Exception:
        return {}


def _live_profiles(profiles: dict[str, Any]) -> dict[str, Any]:
    """Profiles that may identify someone: a revoked profile (voice_enrollment.py
    revoke) keeps its record but is never matched against."""
    return {pid: e for pid, e in profiles.items()
            if isinstance(e, dict) and e.get("revoked_at") is None and isinstance(e.get("mean_embedding"), list)}


def _profile_threshold(entry: dict[str, Any]) -> float | None:
    """The per-user match threshold fixed at enrollment, if the profile has one."""
    raw = entry.get("threshold") if isinstance(entry, dict) else None
    if raw is None or isinstance(raw, bool):
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def _save_profiles(state_file: Path, profiles: dict[str, Any]) -> None:
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(
        json.dumps({"profiles": profiles}, ensure_ascii=True, indent=2),
        encoding="utf-8",
    )


# ------------------------------------------------------------------ #
# NeMo embedding                                                       #
# ------------------------------------------------------------------ #

def _cosine(a: list[float], b: list[float]) -> float:
    n = min(len(a), len(b))
    if n <= 0:
        return 0.0
    dot = na = nb = 0.0
    for i in range(n):
        av, bv = float(a[i]), float(b[i])
        dot += av * bv
        na += av * av
        nb += bv * bv
    if na <= 0.0 or nb <= 0.0:
        return 0.0
    return dot / (math.sqrt(na) * math.sqrt(nb))


def _average_embeddings(items: list[list[float]]) -> list[float]:
    if not items:
        return []
    dim = min(len(x) for x in items if x)
    if dim <= 0:
        return []
    avg = [0.0] * dim
    count = 0
    for emb in items:
        if len(emb) < dim:
            continue
        for i in range(dim):
            avg[i] += float(emb[i])
        count += 1
    if count == 0:
        return []
    avg = [v / count for v in avg]
    norm = math.sqrt(sum(v * v for v in avg))
    if norm > 0:
        avg = [v / norm for v in avg]
    return avg


def _get_nemo_model(config: dict[str, Any]):
    import os
    import sys
    aliases = {"small": "titanet_small", "medium": "ecapa_tdnn", "large": "titanet_large"}
    raw_name = str(config.get("model_name") or os.getenv("SPEAKER_NEMO_MODEL_NAME") or "titanet_large").strip()
    model_name = aliases.get(raw_name.lower(), raw_name)
    device = str(config.get("device") or os.getenv("SPEAKER_NEMO_DEVICE") or "auto").strip().lower()
    cache_key = f"{model_name}::{device}"

    # Reuse model already loaded by speaker_identity if present.
    try:
        si_mod = sys.modules.get("tools.speaker_identity.speaker_identity")
        if si_mod is not None:
            si_cache = getattr(si_mod, "_MODEL_CACHE", {})
            cached = si_cache.get(cache_key)
            if isinstance(cached, tuple) and len(cached) == 2:
                return cached
    except Exception:
        pass

    cached = _MODEL_CACHE.get(cache_key)
    if isinstance(cached, tuple) and len(cached) == 2:
        return cached

    with _MODEL_LOCK:
        cached = _MODEL_CACHE.get(cache_key)
        if isinstance(cached, tuple) and len(cached) == 2:
            return cached

        import torch
        from nemo.collections.asr.models import EncDecSpeakerLabelModel

        target = "cuda" if (device in {"auto", ""} and torch.cuda.is_available()) else (
            device if device not in {"auto", ""} else "cpu"
        )
        model = EncDecSpeakerLabelModel.from_pretrained(model_name=model_name)
        model = model.to(target)
        model.eval()
        result = (model, torch)
        _MODEL_CACHE[cache_key] = result
        return result


def _warm_up(config: dict[str, Any], log: logging.Logger) -> None:
    """Import torch and NeMo and load the speaker model, so the first real call does not pay for it."""
    started = time.monotonic()
    try:
        _get_nemo_model(config)
        log.info("speaker model warm-up done in %.1fs", time.monotonic() - started)
    except Exception as exc:
        log.warning("speaker model warm-up failed: %r", exc)


_EMBEDDING_TIMEOUT_S = 10


def _extract_embedding(wav_path: Path, config: dict[str, Any]) -> list[float]:
    model, torch = _get_nemo_model(config)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(model.get_embedding, str(wav_path))
        try:
            emb_tensor = future.result(timeout=_EMBEDDING_TIMEOUT_S)
        except concurrent.futures.TimeoutError:
            raise RuntimeError(f"NeMo embedding timed out after {_EMBEDDING_TIMEOUT_S}s")
    if hasattr(emb_tensor, "detach"):
        emb_tensor = emb_tensor.detach()
    if hasattr(emb_tensor, "cpu"):
        emb_tensor = emb_tensor.cpu()
    if hasattr(emb_tensor, "flatten"):
        emb_tensor = emb_tensor.flatten()
    emb = emb_tensor.tolist() if hasattr(emb_tensor, "tolist") else list(emb_tensor)
    if not emb:
        raise RuntimeError("NeMo returned empty embedding")
    vals = [float(v) for v in emb]
    norm = float(torch.linalg.vector_norm(torch.tensor(vals)))
    if norm > 0:
        vals = [v / norm for v in vals]
    return vals


# ------------------------------------------------------------------ #
# Clip quality (same measures as speaker_enrollment_coach, from a file) #
# ------------------------------------------------------------------ #

def _percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    idx = int(round((len(s) - 1) * p))
    return s[max(0, min(len(s) - 1, idx))]


def _clip_quality(wav_path: Path) -> dict[str, float]:
    """Duration, peak, clipping ratio, RMS level, silence ratio and an SNR
    estimate for a PCM16 WAV. The enrollment session compares these against its
    policy; a clip that fails is spoken back as a tip and never embedded."""
    with wave.open(str(wav_path), "rb") as wf:
        channels = int(wf.getnchannels())
        sample_width = int(wf.getsampwidth())
        sample_rate = int(wf.getframerate())
        frame_count = int(wf.getnframes())
        frames = wf.readframes(frame_count)
    if sample_width != 2 or channels < 1 or frame_count <= 0:
        raise ValueError("WAV must be PCM16 with at least one channel and one frame")
    ints = [int.from_bytes(frames[i:i + 2], "little", signed=True) for i in range(0, len(frames), 2)]
    if channels > 1:
        ints = [int(round(sum(ints[i:i + channels]) / channels)) for i in range(0, len(ints), channels)]
    samples = [v / 32768.0 for v in ints]
    n = max(1, len(samples))
    peak = max(abs(v) for v in samples) if samples else 0.0
    rms = math.sqrt(sum(v * v for v in samples) / n)
    frame = max(160, int(sample_rate * 0.02))
    hop = max(80, int(sample_rate * 0.01))
    frame_rms = [math.sqrt(sum(v * v for v in samples[i:i + frame]) / frame)
                 for i in range(0, max(0, len(samples) - frame), hop)]
    noise = _percentile(frame_rms, 0.20) if frame_rms else rms
    speech = _percentile(frame_rms, 0.90) if frame_rms else rms
    return {
        "duration_s": round(n / max(1, sample_rate), 3),
        "sample_rate_hz": float(sample_rate),
        "peak": round(peak, 5),
        "clipping_ratio": round(sum(1 for v in samples if abs(v) >= 0.995) / n, 5),
        "rms_dbfs": round(20.0 * math.log10(max(rms, 1e-9)), 2),
        "silence_ratio": round(sum(1 for v in samples if abs(v) < 0.01) / n, 5),
        "estimated_snr_db": round(20.0 * math.log10(max(speech, 1e-9) / max(noise, 1e-9)), 2),
    }


# ------------------------------------------------------------------ #
# SQLite session cache                                                 #
# ------------------------------------------------------------------ #

def _open_session_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=5.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS person_sessions (
            session_id    TEXT PRIMARY KEY,
            profile_id    TEXT NOT NULL,
            display_name  TEXT NOT NULL,
            method        TEXT NOT NULL,
            confidence    REAL,
            identified_at INTEGER NOT NULL,
            expires_at    INTEGER NOT NULL
        )
    """)
    conn.commit()
    return conn


def _cache_get(conn: sqlite3.Connection, session_id: str) -> Optional[str]:
    now = int(time.time())
    row = conn.execute(
        "SELECT display_name FROM person_sessions WHERE session_id=? AND expires_at>?",
        (session_id, now),
    ).fetchone()
    return str(row["display_name"]) if row else None


def _cache_set(
    conn: sqlite3.Connection,
    session_id: str,
    profile_id: str,
    display_name: str,
    method: str,
    confidence: Optional[float],
    ttl_s: int,
) -> None:
    now = int(time.time())
    conn.execute(
        """
        INSERT INTO person_sessions
            (session_id, profile_id, display_name, method, confidence, identified_at, expires_at)
        VALUES (?,?,?,?,?,?,?)
        ON CONFLICT(session_id) DO UPDATE SET
            profile_id=excluded.profile_id,
            display_name=excluded.display_name,
            method=excluded.method,
            confidence=excluded.confidence,
            identified_at=excluded.identified_at,
            expires_at=excluded.expires_at
        """,
        (session_id, profile_id, display_name, method, confidence, now, now + ttl_s),
    )
    conn.commit()


def _cache_purge(conn: sqlite3.Connection) -> None:
    conn.execute("DELETE FROM person_sessions WHERE expires_at<=?", (int(time.time()),))
    conn.commit()


# ------------------------------------------------------------------ #
# Tool registration                                                    #
# ------------------------------------------------------------------ #

def register(server) -> List[str]:
    log = logging.getLogger("tools.get_person_id")
    config = _load_config()

    audio_dir = Path(str(config.get("audio_dir") or _DEFAULT_AUDIO_DIR))
    state_file = Path(str(config.get("state_file") or _DEFAULT_STATE_FILE))
    session_db_path = Path(str(config.get("session_db") or _DEFAULT_SESSION_DB))
    pending_file = Path(str(config.get("pending_file") or _DEFAULT_PENDING_FILE))
    threshold = float(config.get("confidence_threshold") or _DEFAULT_THRESHOLD)
    ttl_s = int(config.get("session_ttl_s") or _DEFAULT_TTL_S)
    max_samples = 8

    tool_description, param_meta = get_tool_config(
        config,
        "get_person_id",
        (
            "Identify the person speaking in the current turn using audio captured by the client. "
            "Call with session_id and audio_id from the current [AUDIO_REF] context. "
            "If the person cannot be identified, the tool instructs you to ask their name "
            "and call again with stated_name."
        ),
    )
    sid_desc, sid_alias, sid_title = get_param_meta(
        param_meta, "session_id", "The session_id from the current [AUDIO_REF] context tag."
    )
    aid_desc, aid_alias, aid_title = get_param_meta(
        param_meta, "audio_id", "The audio_id from the current [AUDIO_REF] context tag."
    )
    name_desc, name_alias, name_title = get_param_meta(
        param_meta,
        "stated_name",
        "The person's name as they just stated it. Pass this to enroll their voice.",
    )

    def _field_kwargs(description: str, alias: str | None, title: str | None) -> dict[str, object]:
        kwargs: dict[str, object] = {"description": description}
        if alias:
            kwargs["alias"] = alias
        if title:
            kwargs["title"] = title
        return kwargs

    session_db_conn: Optional[sqlite3.Connection] = None

    def _get_db() -> sqlite3.Connection:
        nonlocal session_db_conn
        if session_db_conn is None:
            session_db_conn = _open_session_db(session_db_path)
        return session_db_conn

    @server.tool(name="get_person_id", description=tool_description)
    def get_person_id(
        session_id: Annotated[str, Field(**_field_kwargs(sid_desc, sid_alias, sid_title))],
        audio_id: Annotated[str, Field(**_field_kwargs(aid_desc, aid_alias, aid_title))],
        stated_name: Annotated[
            str | None,
            Field(**_field_kwargs(name_desc, name_alias, name_title)),
        ] = None,
    ) -> str:
        log_tool_call(log, "get_person_id", session_id=session_id, audio_id=audio_id,
                      stated_name=stated_name)

        sid = str(session_id or "").strip()
        aid = str(audio_id or "").strip()
        if not sid or not aid:
            return log_tool_result(log, "get_person_id",
                                   "session_id and audio_id are required (read them from [AUDIO_REF]).")
        if not _safe_ref(sid) or not _safe_ref(aid):
            return log_tool_result(log, "get_person_id", "Invalid audio reference. Ask who is speaking.")

        db = _get_db()
        _cache_purge(db)

        # ---- Fast path: session cache hit (no audio processing needed) ----
        if not stated_name:
            cached_name = _cache_get(db, sid)
            if cached_name:
                log.debug("get_person_id cache hit session_id=%s name=%s", sid, cached_name)
                return log_tool_result(log, "get_person_id", cached_name)

        # ---- Locate WAV file ----
        wav_path = audio_dir / f"{sid}_{aid}.wav"
        if not wav_path.exists():
            return log_tool_result(
                log, "get_person_id",
                "Audio reference not found or expired. Ask the user who is speaking."
            )

        # ---- Validate WAV ----
        try:
            with wave.open(str(wav_path), "rb") as wf:
                if wf.getnframes() < 1:
                    raise ValueError("empty WAV")
        except Exception as exc:
            return log_tool_result(log, "get_person_id",
                                   f"Audio file unreadable: {exc}. Ask who is speaking.")

        # ---- Stated name: record a pending enrollment, never identify ----
        # A stated name is a claim. It must not join an existing profile (anyone could
        # say "I'm Alice") and must not set the session identity used for per-person data.
        if stated_name:
            name_clean = str(stated_name).strip()[:64]
            profile_id = re.sub(r"[^a-z0-9_]", "", name_clean.lower().replace(" ", "_"))
            display_name = name_clean.title()
            if not profile_id:
                return log_tool_result(log, "get_person_id", "Unknown speaker. Treat them as a guest.")
            try:
                emb = _extract_embedding(wav_path, config)
            except Exception as exc:
                log.warning("get_person_id pending enrollment embedding failed: %r", exc)
                return log_tool_result(log, "get_person_id",
                                       "Unknown speaker. Treat them as a guest for this conversation.")
            pending = _load_pending(pending_file)
            pending.append({
                "profile_id": profile_id,
                "display_name": display_name,
                "embedding": emb,
                "created_at": int(time.time()),
                "session_id": sid,
            })
            _save_pending(pending_file, pending)
            log.info("get_person_id pending enrollment recorded profile_id=%s", profile_id)
            return log_tool_result(
                log, "get_person_id",
                f"Speaker says they are {display_name}, but this is not verified. Their voice sample is "
                "saved for approval. Until it is approved, treat them as a guest: do not access "
                "per-person data (calendar, reminders, preferences) for anyone."
            )

        # ---- Biometric identification path ----
        try:
            emb = _extract_embedding(wav_path, config)
        except Exception as exc:
            log.warning("get_person_id embedding failed: %r", exc)
            return log_tool_result(
                log, "get_person_id",
                "Person identification unavailable right now. Ask who is speaking."
            )

        profiles = _load_profiles(state_file)
        if not profiles:
            return log_tool_result(
                log, "get_person_id",
                "No person profiles enrolled yet. Ask who is speaking, then call get_person_id "
                "again with stated_name to register them."
            )

        best_id = ""
        best_score = -1.0
        best_threshold = threshold
        for pid, entry in _live_profiles(profiles).items():
            score = float(_cosine(emb, [float(x) for x in entry["mean_embedding"]]))
            if score > best_score:
                best_score = score
                best_id = str(pid)
                # The person's own threshold from enrollment wins over the tool default.
                own = _profile_threshold(entry)
                best_threshold = max(threshold, own) if own is not None else threshold

        if best_score >= best_threshold and best_id:
            display_name = best_id.replace("_", " ").title()
            _cache_set(db, sid, best_id, display_name, "biometric", best_score, ttl_s)
            log.info("get_person_id identified profile_id=%s score=%.3f", best_id, best_score)
            return log_tool_result(log, "get_person_id", display_name)

        return log_tool_result(
            log, "get_person_id",
            "Person not recognised. Ask who is speaking, then call get_person_id again "
            "with stated_name set to their name."
        )

    @server.tool(
        name="identify_speaker",
        description="Orchestrator-only. Best speaker match and raw score for a turn's audio, as JSON.",
    )
    def identify_speaker(session_id: str, audio_id: str) -> str:
        sid = str(session_id or "").strip()
        aid = str(audio_id or "").strip()
        empty = json.dumps({"profile_id": "", "score": None})
        if not _safe_ref(sid) or not _safe_ref(aid):
            return empty
        wav_path = audio_dir / f"{sid}_{aid}.wav"
        if not wav_path.exists():
            return empty
        try:
            emb = _extract_embedding(wav_path, config)
        except Exception as exc:
            log.warning("identify_speaker embedding failed: %r", exc)
            return empty
        best_id, best_score, best_threshold = "", None, None
        for pid, entry in _live_profiles(_load_profiles(state_file)).items():
            score = float(_cosine(emb, [float(x) for x in entry["mean_embedding"]]))
            if best_score is None or score > best_score:
                best_id, best_score, best_threshold = str(pid), score, _profile_threshold(entry)
        log.info("identify_speaker best=%s score=%s threshold=%s", best_id or "-",
                 "-" if best_score is None else f"{best_score:.3f}",
                 "-" if best_threshold is None else f"{best_threshold:.3f}")
        # threshold: the matched person's own threshold from enrollment, or null. The
        # orchestrator's voice gate floors it with VOICE_GATE_MIN_SCORE.
        return json.dumps({"profile_id": best_id, "score": best_score, "threshold": best_threshold})

    @server.tool(
        name="enrollment_sample",
        description="Orchestrator-only. Embedding and clip quality for one enrollment turn's audio, as JSON.",
    )
    def enrollment_sample(session_id: str, audio_id: str) -> str:
        """One sample for the admin-run enrollment session (core/voice_enrollment.py).

        Returns the normalised embedding plus the quality metrics the enrollment
        coach uses, so the orchestrator can refuse a clip that is too short, too
        quiet, clipped or noisy before it ever reaches a profile. Writes nothing:
        the session, not this tool, decides what becomes a profile.
        """
        sid = str(session_id or "").strip()
        aid = str(audio_id or "").strip()
        if not _safe_ref(sid) or not _safe_ref(aid):
            return json.dumps({"error": "bad reference"})
        wav_path = audio_dir / f"{sid}_{aid}.wav"
        if not wav_path.exists():
            return json.dumps({"error": "audio not found"})
        try:
            quality = _clip_quality(wav_path)
        except Exception as exc:
            log.warning("enrollment_sample quality failed: %r", exc)
            return json.dumps({"error": f"audio decode failed: {exc}"})
        try:
            emb = _extract_embedding(wav_path, config)
        except Exception as exc:
            log.warning("enrollment_sample embedding failed: %r", exc)
            return json.dumps({"error": f"embedding failed: {exc}", "quality": quality})
        return json.dumps({"embedding": emb, "quality": quality})

    # Runs in its own thread: register() returns at once, so server start and /healthz do not wait.
    # Set warm_up: false in this tool's config.yaml to go back to loading on the first call.
    if config.get("warm_up", True):
        threading.Thread(target=_warm_up, args=(config, log), name="speaker_model_warmup", daemon=True).start()

    return ["get_person_id", "identify_speaker", "enrollment_sample"]
