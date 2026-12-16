"""Hardware-free test rig for the speaker client.

Runs the real ``modules.speaker.orchestrator.main()`` with:
  * a fake microphone (scripted, real-time, 20 ms frames that carry their own index),
  * a fake loudspeaker (real-time, optional acoustic leak back into the fake microphone),
  * a fake wake-word model (scores are scripted into the audio),
  * an in-process fake orchestrator gRPC server that records every frame it receives.

Nothing here needs ALSA, openWakeWord or a network. It is test support only and is
never imported by the client.
"""
from __future__ import annotations

import asyncio
import logging
import sys
import time
import types
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# openWakeWord is not installed off-device: provide a stub before the client imports it.
if "openwakeword" not in sys.modules:
    _oww = types.ModuleType("openwakeword")
    _oww_model = types.ModuleType("openwakeword.model")

    class _StubModel:  # replaced per-rig by FakeWakeModel
        def __init__(self, *a, **k):
            pass

        def predict(self, x):
            return {"stub": 0.0}

    _oww_model.Model = _StubModel
    _oww.model = _oww_model
    sys.modules["openwakeword"] = _oww
    sys.modules["openwakeword.model"] = _oww_model

import grpc  # noqa: E402

from modules.speaker import orchestrator as orch  # noqa: E402
from modules.speaker import playback_worker as playback_worker_mod  # noqa: E402
from modules.speaker import wakeword_loop as wakeword_loop_mod  # noqa: E402
from modules.speaker.config import AppConfig  # noqa: E402
from modules.speaker.protos import orchestrator_pb2 as pb  # noqa: E402
from modules.speaker.protos import orchestrator_pb2_grpc as pb_grpc  # noqa: E402

SR = 16000
FRAME_MS = 20
FRAME_SAMPLES = SR * FRAME_MS // 1000  # 320

# Frame kinds. A frame is [kind_code, idx_hi, idx_lo, body...]; the three header samples
# are small so they do not move the RMS that the client's energy VAD measures.
SIL, SPEECH, ECHO = 0, 1, 2
_KIND_NAMES = {SIL: "sil", SPEECH: "speech", ECHO: "echo"}
_AMP = {SIL: 30, SPEECH: 3000, ECHO: 1500}
_WAKE_BASE = 100  # header code 100+N means "wake model score N/100", body is speech


def make_frame(idx: int, kind: int = SIL, wake_score: float = 0.0) -> bytes:
    body = np.empty(FRAME_SAMPLES, dtype=np.int16)
    amp = _AMP[SPEECH if wake_score > 0 else kind]
    body[0::2] = amp
    body[1::2] = -amp
    body[0] = _WAKE_BASE + int(round(wake_score * 100)) if wake_score > 0 else kind
    body[1] = idx // 128
    body[2] = idx % 128
    return body.tobytes()


def decode_frame(frame: bytes) -> tuple[int, str]:
    s = np.frombuffer(frame[:6], dtype=np.int16)
    code = int(s[0])
    kind = "wake" if code >= _WAKE_BASE else _KIND_NAMES.get(code, "?")
    return int(s[1]) * 128 + int(s[2]), kind


@dataclass
class Segment:
    start_s: float
    end_s: float
    kind: int = SPEECH
    wake_score: float = 0.0  # >0: the fake wake model reports this score for these frames


@dataclass
class TurnRecord:
    turn_id: str
    reset_context: bool
    start_t: float                      # rig time the server saw Start
    frames: list = field(default_factory=list)   # (rig time received, frame idx, kind)
    eou_t: Optional[float] = None
    cancel_t: Optional[float] = None

    @property
    def idxs(self) -> list[int]:
        return [i for _t, i, _k in self.frames]

    def first_frame_t(self) -> Optional[float]:
        return self.frames[0][0] if self.frames else None


class Rig:
    """Owns the fakes and the scripted timeline. Rig time 0 is the first microphone frame."""

    def __init__(
        self,
        cfg: AppConfig,
        script: list[Segment],
        *,
        echo_leak: bool = True,          # True models a device with no working echo canceller
        acoustic_latency_ms: int = 80,   # loudspeaker -> processed microphone output
        device_buffer_ms: int = 80,      # playback "done" is reported this long before it is audible-done
        reply_tts_ms: int = 1500,        # length of the fake spoken reply (22.05 kHz)
        reply_chunk_ms: int = 100,
        reply_delay_ms: int = 300,       # fake server think time after EndOfUtterance
        reply_chunk_gap_ms: int = 5,     # time between reply chunks (the real server does not pace them)
    ):
        self.cfg = cfg
        self.script = script
        self.echo_leak = echo_leak
        self.acoustic_latency_s = acoustic_latency_ms / 1000.0
        self.device_buffer_s = device_buffer_ms / 1000.0
        self.reply_tts_ms = reply_tts_ms
        self.reply_chunk_ms = reply_chunk_ms
        self.reply_delay_s = reply_delay_ms / 1000.0
        self.reply_chunk_gap_s = reply_chunk_gap_ms / 1000.0
        self.t0: Optional[float] = None
        self.turns: list[TurnRecord] = []
        self.capture_t: dict[int, float] = {}        # frame idx -> rig time it left the fake mic
        self.capture_kind: dict[int, str] = {}
        self.contaminated: set[int] = set()          # frames captured while the loudspeaker was audible
        self.audible: list[list[float]] = []         # [start, end] rig-time intervals of loudspeaker sound
        self.plays: list[dict] = []                  # one per play_raw_stream call
        self.loop_stalls: list[float] = []           # event-loop stalls > 250 ms (rig time)
        self.streams_opened = 0
        self._server: Optional[grpc.aio.Server] = None
        self._main_task: Optional[asyncio.Task] = None
        self._saved: list[tuple] = []
        self.port = 0

    # ---- time helpers -------------------------------------------------
    def now(self) -> float:
        return time.monotonic() - (self.t0 if self.t0 is not None else time.monotonic())

    def is_audible(self, t: float) -> bool:
        lat = self.acoustic_latency_s
        return any(a + lat <= t < b + lat for a, b in self.audible)

    def _segment_at(self, t: float) -> Optional[Segment]:
        for seg in self.script:
            if seg.start_s <= t < seg.end_s:
                return seg
        return None

    # ---- fakes --------------------------------------------------------
    def _make_capture_cls(rig):  # noqa: N805
        class FakeCapture:
            def __init__(self, cfg, frames_q, log_prefix="mic"):
                self.cfg = cfg
                self.q = frames_q

            async def run(self):
                if rig.t0 is None:
                    rig.t0 = time.monotonic()
                idx = len(rig.capture_t)
                base = time.monotonic() - idx * (FRAME_MS / 1000.0)
                while True:
                    due = base + (idx + 1) * (FRAME_MS / 1000.0)
                    delay = due - time.monotonic()
                    if delay > 0:
                        await asyncio.sleep(delay)
                    t = rig.now()
                    mid = t - (FRAME_MS / 2000.0)
                    seg = rig._segment_at(mid)
                    kind, score = (seg.kind, seg.wake_score) if seg else (SIL, 0.0)
                    if rig.echo_leak and rig.is_audible(mid):
                        rig.contaminated.add(idx)
                        if kind == SIL:
                            kind = ECHO
                    frame = make_frame(idx, kind, score)
                    if int(self.cfg.channels) > 1:
                        mono = np.frombuffer(frame, dtype=np.int16)
                        frame = np.repeat(mono, int(self.cfg.channels)).tobytes()
                    rig.capture_t[idx] = t
                    rig.capture_kind[idx] = decode_frame(make_frame(idx, kind, score))[1]
                    try:
                        self.q.put_nowait(frame)
                    except asyncio.QueueFull:
                        try:
                            self.q.get_nowait()
                            self.q.put_nowait(frame)
                        except Exception:
                            pass
                    idx += 1

        return FakeCapture

    def _make_playback_cls(rig):  # noqa: N805
        class FakePlayback:
            """Mirrors AudioPlayback.play_raw_stream control flow; 'plays' in real time."""

            def __init__(self, *a, **k):
                self._until = 0.0

            async def stop(self, reason: str = "stop"):
                t = rig.now()
                if rig.audible and rig.audible[-1][1] > t:
                    rig.audible[-1][1] = t
                self._until = min(self._until, time.monotonic())
                if rig.plays and rig.plays[-1].get("end") is None:
                    rig.plays[-1]["stopped"] = reason

            async def play_raw_stream(self, pcm_iter, fmt, cancel_evt):
                rec = {"start": rig.now(), "sr": int(fmt.sample_rate_hz), "bytes": 0, "end": None, "cancelled": False}
                rig.plays.append(rec)
                try:
                    async for chunk in pcm_iter:
                        if cancel_evt.is_set():
                            raise asyncio.CancelledError()
                        if not chunk:
                            continue
                        dur = len(chunk) / 2.0 / float(fmt.sample_rate_hz) / max(1, int(fmt.channels))
                        mono_now = time.monotonic()
                        start = max(mono_now, self._until)
                        self._until = start + dur
                        a = start - rig.t0
                        if rig.audible and abs(rig.audible[-1][1] - a) < 1e-3:
                            rig.audible[-1][1] = a + dur
                        else:
                            rig.audible.append([a, a + dur])
                        rec["bytes"] += len(chunk)
                    # writer-queue join: returns once the data is in the device buffer, 1.0 s cap
                    wait = self._until - time.monotonic() - rig.device_buffer_s
                    if wait > 0:
                        await asyncio.sleep(min(1.0, wait))
                    rec["end"] = rig.now()
                except asyncio.CancelledError:
                    rec["cancelled"] = True
                    rec["end"] = rig.now()
                    await self.stop("cancel")
                    raise

        return FakePlayback

    def _make_model_cls(rig):  # noqa: N805
        class FakeWakeModel:
            def __init__(self, *a, **k):
                pass

            def predict(self, x):
                heads = np.asarray(x)[0::FRAME_SAMPLES]
                codes = [int(h) for h in heads if int(h) >= _WAKE_BASE]
                return {"fake_wake": (max(codes) - _WAKE_BASE) / 100.0 if codes else 0.01}

        return FakeWakeModel

    def _make_servicer(rig):  # noqa: N805
        class Servicer(pb_grpc.OrchestratorServicer):
            async def Converse(self, request_iterator, context):
                rig.streams_opened += 1
                out: asyncio.Queue = asyncio.Queue()
                cur: list[Optional[TurnRecord]] = [None]

                async def reply(turn: TurnRecord):
                    await asyncio.sleep(rig.reply_delay_s)
                    await out.put(pb.ServerMessage(transcript=pb.Transcript(turn_id=turn.turn_id, is_final=True, text="fake")))
                    await out.put(pb.ServerMessage(state=pb.State(phase=pb.State.THINKING, turn_id=turn.turn_id)))
                    n = max(1, rig.reply_tts_ms // rig.reply_chunk_ms)
                    chunk = b"\x01\x00" * (22050 * rig.reply_chunk_ms // 1000)
                    for i in range(n):
                        await out.put(pb.ServerMessage(audio=pb.TtsAudio(
                            turn_id=turn.turn_id, sample_rate_hz=22050, pcm_s16le=chunk, is_last=(i == n - 1))))
                        await asyncio.sleep(rig.reply_chunk_gap_s)

                async def ingest():
                    try:
                        async for msg in request_iterator:
                            which = msg.WhichOneof("msg")
                            if which == "start":
                                cur[0] = TurnRecord(msg.start.turn_id, bool(msg.start.reset_context), rig.now())
                                rig.turns.append(cur[0])
                                await out.put(pb.ServerMessage(state=pb.State(phase=pb.State.LISTENING, turn_id=msg.start.turn_id)))
                            elif which == "audio" and cur[0] is not None:
                                idx, kind = decode_frame(msg.audio.pcm_s16le)
                                cur[0].frames.append((rig.now(), idx, kind))
                            elif which == "eou" and cur[0] is not None and cur[0].eou_t is None:
                                cur[0].eou_t = rig.now()
                                asyncio.create_task(reply(cur[0]))
                            elif which == "cancel":
                                if cur[0] is not None:
                                    cur[0].cancel_t = rig.now()
                                break  # the real server stops reading the stream after Cancel
                    finally:
                        await out.put(None)

                task = asyncio.create_task(ingest())
                try:
                    while True:
                        m = await out.get()
                        if m is None:
                            return
                        yield m
                finally:
                    task.cancel()

        return Servicer()

    # ---- lifecycle ----------------------------------------------------
    async def __aenter__(self) -> "Rig":
        self._server = grpc.aio.server()
        pb_grpc.add_OrchestratorServicer_to_server(self._make_servicer(), self._server)
        self.port = self._server.add_insecure_port("127.0.0.1:0")
        await self._server.start()
        self.cfg.server_target = f"127.0.0.1:{self.port}"

        cfg = self.cfg

        def _patch(obj, name, value):
            self._saved.append((obj, name, obj.__dict__.get(name, getattr(obj, name))))
            setattr(obj, name, value)

        async def _no_reload(*a, **k):
            await asyncio.Event().wait()

        _patch(orch, "AudioCapture", self._make_capture_cls())
        _patch(playback_worker_mod, "AudioPlayback", self._make_playback_cls())
        _patch(wakeword_loop_mod, "Model", self._make_model_cls())
        _patch(orch, "watch_for_reload", _no_reload)
        _patch(orch, "setup_logger", lambda *a, **k: logging.getLogger("speaker"))
        _patch(AppConfig, "from_yaml", classmethod(lambda cls, path="": cfg))

        async def _stall_probe():
            last = time.monotonic()
            while True:
                await asyncio.sleep(0.05)
                t = time.monotonic()
                if t - last > 0.25:
                    self.loop_stalls.append(self.now())
                last = t

        self._probe = asyncio.create_task(_stall_probe())
        self._main_task = asyncio.create_task(orch.main(), name="speaker_main")
        while self.t0 is None:
            await asyncio.sleep(0.005)
        return self

    async def __aexit__(self, *exc) -> None:
        for t in (self._main_task, self._probe):
            if t is not None:
                t.cancel()
        try:
            await asyncio.wait_for(
                asyncio.gather(self._main_task, self._probe, return_exceptions=True), timeout=5.0
            )
        except asyncio.TimeoutError:
            pass
        for obj, name, value in reversed(self._saved):
            setattr(obj, name, value)
        if self._server is not None:
            try:
                await asyncio.wait_for(self._server.stop(0), timeout=5.0)
            except asyncio.TimeoutError:
                pass

    async def run_until(self, rig_time_s: float) -> None:
        while self.now() < rig_time_s:
            await asyncio.sleep(min(0.05, max(0.0, rig_time_s - self.now())))

    def supervisor_alive(self, name: str) -> bool:
        return any(t.get_name() == name and not t.done() for t in asyncio.all_tasks())


def base_config(tmp_dir: str) -> AppConfig:
    """Deployed timing values (config.yaml + the 'balanced' profile), written out
    explicitly so the tests do not depend on files outside the test directory."""
    cfg = AppConfig()
    cfg.session_id_base = "test-speaker"
    cfg.audio_driver = "alsa"
    cfg.mic_device = "fake"
    cfg.playback_device = "fake"
    cfg.mic_channels = 2
    cfg.mic_sample_rate_hz = SR
    cfg.mic_frame_ms = FRAME_MS
    cfg.wake_model_path = "fake.onnx"
    cfg.wake_threshold = 0.55
    cfg.wake_refractory_ms = 1200
    cfg.wake_score_log_every_n = 0
    cfg.wake_infer_chunk_ms = 80
    cfg.wake_preroll_ms = 400
    cfg.wake_chime_enable = True
    cfg.wake_chime_ms = 140
    cfg.min_commit_speech_ms = 200
    cfg.min_capture_ms = 600
    cfg.barge_in_enable = True
    cfg.barge_in_min_speech_frames = 4
    cfg.barge_in_prebuffer_ms = 200
    cfg.barge_in_settle_ms = 600
    cfg.followup_enable = False
    cfg.drain_max_frames = 8
    cfg.vad_rms_threshold = 165.0
    cfg.vad_silence_hangover_ms = 450
    cfg.vad_max_utterance_ms = 12000
    cfg.vad_adaptive_enable = True
    cfg.vad_adaptive_floor = 90.0
    cfg.vad_adaptive_ceiling = 420.0
    cfg.playback_guard_ms = 300
    cfg.capture_skip_playback_ms = 1200
    cfg.settle_silence_ms = 400
    cfg.settle_max_ms = 2000
    cfg.stt_send_timeout_ms = 0
    cfg.echo_suppress_enable = False
    cfg.vad_calibration_path = str(Path(tmp_dir) / "vad.json")
    cfg.conversation_id_state_path = str(Path(tmp_dir) / "conv.txt")
    cfg.health_path = str(Path(tmp_dir) / "health.json")
    cfg.log_path = ""
    # Long enough that no HTTP/2 keepalive ping is sent during a test.
    cfg.grpc_keepalive_time_ms = 600000
    cfg.grpc_keepalive_timeout_ms = 20000
    return cfg


def frame_index(t_s: float) -> int:
    """Index of the microphone frame that covers rig time t_s."""
    return int(t_s * 1000.0 // FRAME_MS)


def run(coro_factory, timeout_s: float = 60.0):
    """asyncio.run() with two guards: a normal timeout, and a hard exit with a
    stack dump if the event loop itself stops turning (which no timeout can catch)."""
    import faulthandler

    faulthandler.dump_traceback_later(timeout_s + 15.0, exit=True)
    try:
        return asyncio.run(asyncio.wait_for(coro_factory(), timeout=timeout_s))
    finally:
        faulthandler.cancel_dump_traceback_later()


def wake_then_command(wake_end_s: float, gap_ms: int, command_ms: int, wake_ms: int = 760, score: float = 0.9) -> list[Segment]:
    """A wake word ending at wake_end_s, then a spoken command gap_ms later."""
    hit_s = 0.08  # the last 80 ms chunk of the wake word carries the model score
    cmd_start = wake_end_s + gap_ms / 1000.0
    return [
        Segment(wake_end_s - wake_ms / 1000.0, wake_end_s - hit_s, SPEECH),
        Segment(wake_end_s - hit_s, wake_end_s, SPEECH, wake_score=score),
        Segment(cmd_start, cmd_start + command_ms / 1000.0, SPEECH),
    ]
