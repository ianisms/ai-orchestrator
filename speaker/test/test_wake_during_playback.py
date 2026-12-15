"""Wake word during playback (config: wake_during_playback). No audio hardware needed.

Part 1 tests the new logic and each touched component with small fakes and always
runs. Part 2 drives the whole client through test/speaker_rig.py, which ships with
the wake-fast-start patch; those tests are skipped when that file is not present.
"""
from __future__ import annotations

import asyncio
import sys
import tempfile
import time
import types
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
for _p in (str(ROOT), str(ROOT / "test")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

# openWakeWord is not installed off-device: provide a stub before the client imports it.
if "openwakeword" not in sys.modules:
    _oww = types.ModuleType("openwakeword")
    _oww_model = types.ModuleType("openwakeword.model")

    class _StubModel:
        def __init__(self, *a, **k):
            pass

        def predict(self, x):
            return {"stub": 0.0}

    _oww_model.Model = _StubModel
    _oww.model = _oww_model
    sys.modules["openwakeword"] = _oww
    sys.modules["openwakeword.model"] = _oww_model

from modules.speaker import orchestrator as orch  # noqa: E402
from modules.speaker import playback_worker as playback_worker_mod  # noqa: E402
from modules.speaker import wakeword_loop as wakeword_loop_mod  # noqa: E402
from modules.speaker.config import AppConfig  # noqa: E402
from modules.speaker.events import PlaybackCompleteEvent, WakewordEvent  # noqa: E402
from modules.speaker.events_bus import EventBus  # noqa: E402
from modules.speaker.playback_worker import PlaybackWorker  # noqa: E402
from modules.speaker.wake_listener import WakeListener  # noqa: E402
from modules.speaker.wake_playback import PlaybackActivity, wake_threshold  # noqa: E402
from modules.speaker.wakeword_loop import WakewordConfig, WakewordLoop  # noqa: E402


def _run(coro, timeout_s: float = 20.0):
    return asyncio.run(asyncio.wait_for(coro, timeout=timeout_s))


# --------------------------------------------------------------------------
# Part 1: pure logic and single components
# --------------------------------------------------------------------------

def test_option_defaults_to_off():
    cfg = AppConfig()
    assert cfg.wake_during_playback is False
    assert cfg.wake_playback_threshold == 0.8
    shipped = AppConfig.from_yaml(str(ROOT / "config" / "config.yaml"))
    assert shipped.wake_during_playback is False
    assert shipped.wake_playback_threshold > shipped.wake_threshold


def test_wake_threshold_is_stricter_only_while_playing():
    assert wake_threshold(0.55, 0.8, playing=False) == 0.55
    assert wake_threshold(0.55, 0.8, playing=True) == 0.8
    # never easier than the normal threshold, and 0 means "no separate threshold"
    assert wake_threshold(0.55, 0.3, playing=True) == 0.55
    assert wake_threshold(0.55, 0.0, playing=True) == 0.55


def test_playback_activity_tracks_queued_audio_not_the_playing_flag():
    act = PlaybackActivity(tail_ms=300)
    assert not act.active(100.0)
    # 3 s of 22.05 kHz mono handed over in one burst at t=100
    for _ in range(30):
        act.chunk_queued(100.0, 4410, 22050)
    assert abs(act.remaining_s(100.0) - 3.0) < 1e-6
    assert act.active(102.9) and act.active(103.2)      # audio, then the 300 ms tail
    assert not act.active(103.31)
    # a later chunk starts from "now", not from the old end
    act.chunk_queued(110.0, 4410, 22050)
    assert abs(act.remaining_s(110.0) - 0.1) < 1e-6
    # an interrupt ends it at once, with no tail
    act.chunk_queued(110.0, 44100, 22050)
    act.stopped(110.5)
    assert not act.active(110.5)
    # empty chunks (the server's final marker) and bad rates are ignored
    act.chunk_queued(120.0, 0, 22050)
    act.chunk_queued(120.0, 100, 0)
    assert not act.active(120.0)


def _stereo_frame(value: int = 1000) -> bytes:
    return np.full(640, value, dtype=np.int16).tobytes()  # 20 ms, 2 channels


async def _tee_run(*, option: bool, playing: bool, guard: bool = False):
    mic_q, wake_q, utt_q, barge_q = (asyncio.Queue(maxsize=64) for _ in range(4))
    stop_evt, playing_evt, capturing_evt = asyncio.Event(), asyncio.Event(), asyncio.Event()
    if playing:
        playing_evt.set()
    last_end = {"ts": time.monotonic() if guard else 0.0}
    task = asyncio.create_task(orch.tee_mic(
        mic_q, wake_q, utt_q, stop_evt, playing_evt, last_end, 5000, capturing_evt,
        mic_channels=2, barge_q=barge_q, wake_during_playback=option,
    ))
    for _ in range(5):
        mic_q.put_nowait(_stereo_frame())
    await asyncio.sleep(0.05)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    return wake_q, utt_q, barge_q


def test_tee_feeds_only_the_wake_detector_during_playback():
    async def body():
        # option off: exactly today's behaviour, the detector hears nothing during playback
        wake_q, utt_q, barge_q = await _tee_run(option=False, playing=True)
        assert (wake_q.qsize(), utt_q.qsize(), barge_q.qsize()) == (0, 0, 5)
        # option on: the detector gets mono frames; the utterance path still gets nothing
        wake_q, utt_q, barge_q = await _tee_run(option=True, playing=True)
        assert (wake_q.qsize(), utt_q.qsize(), barge_q.qsize()) == (5, 0, 5)
        assert len(wake_q.get_nowait()) == 640  # 320 mono samples
        # the short guard after playback: same rule
        wake_q, utt_q, _ = await _tee_run(option=False, playing=False, guard=True)
        assert (wake_q.qsize(), utt_q.qsize()) == (0, 0)
        wake_q, utt_q, _ = await _tee_run(option=True, playing=False, guard=True)
        assert (wake_q.qsize(), utt_q.qsize()) == (5, 0)
        # idle: unchanged either way
        for option in (False, True):
            wake_q, utt_q, _ = await _tee_run(option=option, playing=False)
            assert (wake_q.qsize(), utt_q.qsize()) == (5, 5)

    _run(body())


class _ScoreModel:
    """Fake wake model: the score is the first sample of the chunk / 100."""

    def __init__(self, *a, **k):
        pass

    def predict(self, x):
        return {"fake": float(np.asarray(x)[0]) / 100.0}


def _chunk(score: float) -> bytes:
    c = np.zeros(1280, dtype=np.int16)  # 80 ms mono
    c[0] = int(round(score * 100))
    return c.tobytes()


async def _loop_events(monkeypatch, scores, *, playing, playback_threshold):
    monkeypatch.setattr(wakeword_loop_mod, "Model", _ScoreModel)
    ww_q, events_q = asyncio.Queue(), asyncio.Queue()
    loop = WakewordLoop(
        WakewordConfig(model_path="x", threshold=0.55, refractory_ms=0, score_log_every_n=0,
                       playback_threshold=playback_threshold),
        ww_q, events_q,
    )
    if playing is not None:
        loop.playing = lambda: playing
    task = asyncio.create_task(loop.run())
    for s in scores:
        ww_q.put_nowait(_chunk(s))
    await asyncio.sleep(0.2)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    out = []
    while not events_q.empty():
        out.append(events_q.get_nowait())
    return out


def test_detector_uses_the_higher_threshold_during_playback(monkeypatch):
    async def body():
        scores = [0.30, 0.60, 0.79, 0.85]
        idle = await _loop_events(monkeypatch, scores, playing=False, playback_threshold=0.8)
        assert [round(e["score"], 2) for e in idle] == [0.60, 0.79, 0.85]
        assert all(e["during_playback"] is False for e in idle)
        busy = await _loop_events(monkeypatch, scores, playing=True, playback_threshold=0.8)
        assert [round(e["score"], 2) for e in busy] == [0.85]
        assert busy[0]["during_playback"] is True
        # option off: no callback and no playback threshold -> unchanged detector
        legacy = await _loop_events(monkeypatch, scores, playing=None, playback_threshold=0.0)
        assert [round(e["score"], 2) for e in legacy] == [0.60, 0.79, 0.85]

    _run(body())


async def _listener_case(monkeypatch, *, with_option: bool, playing: bool):
    monkeypatch.setattr(wakeword_loop_mod, "Model", _ScoreModel)
    bus, playback_q, playing_evt = EventBus(), asyncio.Queue(), asyncio.Event()
    calls = []
    if playing:
        playing_evt.set()

    async def interrupt():
        calls.append("interrupt")
        playing_evt.clear()   # what the real one does: playback has stopped when it returns

    listener = WakeListener(
        WakewordConfig(model_path="x"), asyncio.Queue(), bus, playback_q, 16000, playing_evt,
        playback_active=(lambda: playing_evt.is_set()) if with_option else None,
        interrupt_playback=interrupt if with_option else None,
        chime_enable=False,
    )
    got = []

    async def collect():
        async for evt in bus.subscribe(topic="control"):
            got.append(evt)

    collector = asyncio.create_task(collect())
    task = asyncio.create_task(listener.run())
    await asyncio.sleep(0.02)
    listener.events_q.put_nowait({"type": "wake", "score": 0.9, "ts": time.monotonic()})
    await asyncio.sleep(0.1)
    for t in (task, collector):
        t.cancel()
    await asyncio.gather(task, collector, return_exceptions=True)
    return calls, [e for e in got if isinstance(e, WakewordEvent)]


def test_listener_interrupts_playback_only_when_the_option_is_on(monkeypatch):
    async def body():
        # option off + playing: the wake is ignored, as today
        calls, wakes = await _listener_case(monkeypatch, with_option=False, playing=True)
        assert calls == [] and wakes == []
        # option on + playing: playback is interrupted, then it is a normal wake
        calls, wakes = await _listener_case(monkeypatch, with_option=True, playing=True)
        assert calls == ["interrupt"] and len(wakes) == 1
        # not playing: a normal wake either way (the callback decides there is nothing to stop)
        calls, wakes = await _listener_case(monkeypatch, with_option=False, playing=False)
        assert calls == [] and len(wakes) == 1
        calls, wakes = await _listener_case(monkeypatch, with_option=True, playing=False)
        assert calls == ["interrupt"] and len(wakes) == 1

    _run(body())


class _FakeDevice:
    """Stands in for AudioPlayback: same play_raw_stream control flow, 10x faster than real time."""

    def __init__(self, *a, **k):
        self.stops: list[str] = []
        self.played: list[bytes] = []

    async def stop(self, reason: str = "stop"):
        self.stops.append(reason)

    async def play_raw_stream(self, pcm_iter, fmt, cancel_evt):
        try:
            async for chunk in pcm_iter:
                if cancel_evt.is_set():
                    raise asyncio.CancelledError()
                if chunk:
                    self.played.append(chunk)
                    await asyncio.sleep(0.01)
        except asyncio.CancelledError:
            await self.stop("cancel")
            raise


async def _worker(monkeypatch, *, option: bool, barge_evt=None):
    monkeypatch.setattr(playback_worker_mod, "AudioPlayback", _FakeDevice)
    q, bus, playing_evt = asyncio.Queue(), EventBus(), asyncio.Event()
    activity = PlaybackActivity() if option else None
    worker = PlaybackWorker(q, bus, playing_evt, activity=activity, barge_in_evt=barge_evt)
    done = []

    async def collect():
        async for evt in bus.subscribe(topic="playback"):
            if isinstance(evt, PlaybackCompleteEvent):
                done.append(evt.turn_id)

    collector = asyncio.create_task(collect())
    task = asyncio.create_task(worker.run({"ts": 0.0}))
    await asyncio.sleep(0.01)
    return worker, q, playing_evt, activity, task, collector, done


async def _close(task, collector):
    for t in (task, collector):
        t.cancel()
    await asyncio.gather(task, collector, return_exceptions=True)


def test_interrupt_stops_a_reply_and_the_next_one_still_plays(monkeypatch):
    async def body():
        worker, q, playing_evt, activity, task, collector, done = await _worker(monkeypatch, option=True)
        a, b = b"\x01\x00" * 2205, b"\x02\x00" * 2205  # 100 ms at 22.05 kHz
        for _ in range(3):
            q.put_nowait(("turn-a", a, 22050, False))   # reply still arriving: no last chunk yet
        await asyncio.sleep(0.1)
        assert playing_evt.is_set() and activity.active(time.monotonic())
        for _ in range(5):
            q.put_nowait(("turn-a", a, 22050, False))   # queued, not yet played
        t0 = time.monotonic()
        await worker.interrupt("wake")
        assert time.monotonic() - t0 < 0.5
        assert not playing_evt.is_set()
        assert not activity.active(time.monotonic())
        assert "wake" in worker.playback.stops
        assert q.empty() and not worker._stash
        played_a = len(worker.playback.played)
        assert played_a < 8                               # the queued rest was dropped
        # the worker is still alive and plays the next reply completely
        q.put_nowait(("turn-b", b, 22050, False))
        q.put_nowait(("turn-b", b, 22050, True))
        await asyncio.sleep(0.2)
        assert not task.done()
        assert worker.playback.played[played_a:] == [b, b]
        assert done == ["turn-a", "turn-b"]
        await _close(task, collector)

    _run(body())


def test_barge_in_cancel_ends_the_stream_without_waiting_for_another_chunk(monkeypatch):
    async def body():
        barge_evt = asyncio.Event()
        worker, q, playing_evt, _activity, task, collector, done = await _worker(
            monkeypatch, option=True, barge_evt=barge_evt)
        q.put_nowait(("turn-a", b"\x01\x00" * 2205, 22050, False))
        await asyncio.sleep(0.05)
        assert playing_evt.is_set()
        barge_evt.set()
        await asyncio.sleep(0.05)
        assert not playing_evt.is_set() and done == ["turn-a"]
        assert not task.done()                            # the playback task survived
        await _close(task, collector)

    _run(body())


def test_chunk_of_another_turn_mid_stream_does_not_stall_the_event_loop(monkeypatch):
    async def body():
        worker, q, playing_evt, _activity, task, collector, done = await _worker(monkeypatch, option=True)
        q.put_nowait(("turn-a", b"\x01\x00" * 2205, 22050, False))
        await asyncio.sleep(0.05)
        q.put_nowait(("turn-b", b"\x02\x00" * 2205, 22050, True))   # arrives before turn-a's last chunk
        ticks = 0
        end = time.monotonic() + 0.3
        while time.monotonic() < end:
            await asyncio.sleep(0.01)
            ticks += 1
        assert ticks > 10                                  # the loop kept turning
        q.put_nowait(("turn-a", b"", 22050, True))
        await asyncio.sleep(0.2)
        assert done == ["turn-a", "turn-b"]                # both played, in order
        await _close(task, collector)

    _run(body())


def test_worker_without_the_option_plays_as_before(monkeypatch):
    async def body():
        worker, q, playing_evt, activity, task, collector, done = await _worker(monkeypatch, option=False)
        assert activity is None
        q.put_nowait(("turn-a", b"\x01\x00" * 2205, 22050, False))
        q.put_nowait(("turn-a", b"\x01\x00" * 2205, 22050, True))
        await asyncio.sleep(0.2)
        assert done == ["turn-a"] and len(worker.playback.played) == 2
        assert worker.playback.stops == []
        await _close(task, collector)

    _run(body())


# --------------------------------------------------------------------------
# Part 2: the whole client on the hardware-free rig (needs test/speaker_rig.py)
# --------------------------------------------------------------------------

def _rig():
    return pytest.importorskip("speaker_rig", reason="test/speaker_rig.py ships with the wake-fast-start patch")


# The second command starts this long after the second wake word. Without the
# wake-fast-start patch the client is not listening for about 1.3 s after a wake word.
GAP_MS = 1800


async def _say_wake_during_reply(rig_mod, rig, *, after_s: float, score: float, gap_ms: int, command_ms: int = 1000):
    """Wait for the first spoken reply to start, then script a wake word that ends
    after_s later, followed gap_ms later by a 1 s command. Returns the wake end time."""
    while not any(p["sr"] == 22050 for p in rig.plays):
        await asyncio.sleep(0.01)
    reply_start = next(p["start"] for p in rig.plays if p["sr"] == 22050)
    wake_end = reply_start + after_s
    rig.script.extend(rig_mod.wake_then_command(wake_end, gap_ms=gap_ms, command_ms=command_ms, score=score))
    return reply_start, wake_end


def _scenario(*, option: bool, after_s: float, score: float = 0.9, barge_in: bool = False,
              reply_tts_ms: int = 6000, reply_chunk_gap_ms: int = 5, run_s: float = 10.0,
              gap_ms: int = GAP_MS, fast_start: bool = False):
    R = _rig()

    async def body():
        with tempfile.TemporaryDirectory() as tmp:
            cfg = R.base_config(tmp)
            cfg.wake_during_playback = option
            cfg.wake_playback_threshold = 0.8
            cfg.barge_in_enable = barge_in
            if fast_start:
                cfg.wake_fast_start = True
            script = R.wake_then_command(2.0, gap_ms=300, command_ms=1000)
            # echo_leak=False models a working echo canceller: the microphones do not hear the reply.
            async with R.Rig(cfg, script, echo_leak=False, reply_tts_ms=reply_tts_ms,
                             reply_chunk_gap_ms=reply_chunk_gap_ms) as rig:
                reply_start, wake_end = await _say_wake_during_reply(R, rig, after_s=after_s, score=score, gap_ms=gap_ms)
                await rig.run_until(wake_end + run_s)
                return {
                    "rig": rig,
                    "reply_start": reply_start,
                    "wake_end": wake_end,
                    "playback_alive": rig.supervisor_alive("sup_playback"),
                    "capture_alive": rig.supervisor_alive("sup_capture"),
                }

    return R.run(body, timeout_s=60.0)


def _command_frames_sent(rig, wake_end: float, gap_ms: int = GAP_MS) -> tuple[int, int]:
    """(frames of the second command that reached the server after the first turn, frames spoken)."""
    R = _rig()
    start = wake_end + gap_ms / 1000.0
    cmd = set(range(R.frame_index(start) + 1, R.frame_index(start + 1.0)))
    sent = set(i for t in rig.turns[1:] for i in t.idxs)
    return len(cmd & sent), len(cmd)


def test_e2e_option_off_wake_word_does_not_interrupt_the_reply():
    out = _scenario(option=False, after_s=0.6)
    rig = out["rig"]
    assert len(rig.turns) == 1, "the wake word during playback must be ignored when the option is off"
    first_reply = next(p for p in rig.plays if p["sr"] == 22050)
    assert first_reply["bytes"] == 6 * 22050 * 2           # the whole reply was played
    assert out["playback_alive"] and not rig.loop_stalls


def test_e2e_wake_word_early_in_the_reply_stops_it_and_starts_a_new_turn():
    out = _scenario(option=True, after_s=0.6)
    rig, wake_end = out["rig"], out["wake_end"]
    assert len(rig.turns) == 2
    # the reply was cut within 150 ms of the end of the wake word (80 ms detector chunk + scheduling)
    first_audio = next(iv for iv in rig.audible if iv[1] - iv[0] > 0.3)
    assert first_audio[1] <= wake_end + 0.15, (first_audio, wake_end)
    # the new turn carries the command, and its reply was played to the end
    second = rig.turns[1]
    assert second.reset_context is True
    assert second.start_t >= wake_end - 0.1
    sent, spoken = _command_frames_sent(rig, wake_end)
    assert sent >= spoken - 2, (sent, spoken)
    replies = [p for p in rig.plays if p["sr"] == 22050]
    assert len(replies) == 2 and replies[1]["bytes"] == 6 * 22050 * 2
    assert out["playback_alive"] and out["capture_alive"] and not rig.loop_stalls


def test_e2e_wake_word_late_in_a_buffered_reply_still_stops_it():
    # 3 s into a 6 s reply: the reply was handed to the audio device long ago, so the
    # client's "playing" flag is already clear while the loudspeaker is still sounding.
    out = _scenario(option=True, after_s=3.0)
    rig, wake_end = out["rig"], out["wake_end"]
    assert len(rig.turns) == 2
    first_audio = next(iv for iv in rig.audible if iv[1] - iv[0] > 0.3)
    assert first_audio[1] <= wake_end + 0.15, (first_audio, wake_end)
    assert out["playback_alive"] and not rig.loop_stalls


def test_e2e_weak_detection_during_playback_is_ignored():
    # score 0.70: above the normal threshold (0.55), below the playback threshold (0.80)
    out = _scenario(option=True, after_s=0.6, score=0.70)
    rig = out["rig"]
    assert len(rig.turns) == 1
    first_reply = next(p for p in rig.plays if p["sr"] == 22050)
    assert first_reply["bytes"] == 6 * 22050 * 2
    # ... and the same weak detection late in the reply, after the "playing" flag has cleared
    out = _scenario(option=True, after_s=3.0, score=0.70)
    assert len(out["rig"].turns) == 1


def test_e2e_reply_still_arriving_is_cancelled_on_the_server():
    # The server sends the reply in real time (100 ms chunks every 100 ms), so the turn is
    # still open when the wake word comes: the client must cancel it and use a new stream.
    out = _scenario(option=True, after_s=1.5, reply_chunk_gap_ms=100, run_s=14.0)
    rig, wake_end = out["rig"], out["wake_end"]
    assert len(rig.turns) == 2
    first, second = rig.turns
    assert first.cancel_t is not None and first.cancel_t <= wake_end + 0.4
    assert rig.streams_opened == 2
    first_reply, second_reply = [p for p in rig.plays if p["sr"] == 22050]
    assert first_reply["bytes"] < 3 * 22050 * 2            # nothing of the old reply after the wake word
    assert second_reply["bytes"] == 6 * 22050 * 2
    assert second.eou_t is not None
    assert out["playback_alive"] and out["capture_alive"] and not rig.loop_stalls


def test_e2e_barge_in_fires_first_then_the_wake_word_takes_over():
    # Barge-in enabled, reply fully received: barge-in is armed from 0.6 s to about 1.1 s
    # after the reply starts, and the wake word is speech, so barge-in fires 80 ms into it.
    # The barge-in turn would send the rest of the wake word to the server as a command;
    # when the detector then fires, that turn is abandoned and a normal wake turn follows.
    out = _scenario(option=True, after_s=1.5, barge_in=True, run_s=12.0)
    rig, wake_end = out["rig"], out["wake_end"]
    assert out["playback_alive"] and out["capture_alive"] and not rig.loop_stalls
    assert len(rig.turns) == 3
    _first, barge_turn, wake_turn = rig.turns
    first_audio = next(iv for iv in rig.audible if iv[1] - iv[0] > 0.3)
    assert first_audio[1] <= wake_end - 0.2                # stopped by barge-in, before the wake word ended
    assert barge_turn.reset_context is False
    assert barge_turn.cancel_t is not None and barge_turn.eou_t is None   # never answered
    assert wake_turn.reset_context is True and wake_turn.eou_t is not None
    sent, spoken = _command_frames_sent(rig, wake_end)
    assert sent >= spoken - 2, (sent, spoken)
    replies = [p for p in rig.plays if p["sr"] == 22050]
    assert len(replies) == 2 and replies[1]["bytes"] == 6 * 22050 * 2


def test_e2e_barge_in_enabled_reply_still_arriving():
    # Barge-in is not armed while a reply is still arriving, so here the wake word does the work.
    out = _scenario(option=True, after_s=1.5, barge_in=True, reply_chunk_gap_ms=100, run_s=14.0)
    rig, wake_end = out["rig"], out["wake_end"]
    assert out["playback_alive"] and out["capture_alive"] and not rig.loop_stalls
    assert len(rig.turns) == 2 and rig.turns[0].cancel_t is not None
    first_audio = next(iv for iv in rig.audible if iv[1] - iv[0] > 0.3)
    assert first_audio[1] <= wake_end + 0.15
    sent, spoken = _command_frames_sent(rig, wake_end)
    assert sent >= spoken - 2, (sent, spoken)


def test_e2e_together_with_wake_fast_start():
    # Both options on (needs the wake-fast-start patch): the command may follow the
    # wake word directly, and the reply still arriving is cancelled.
    if not hasattr(AppConfig(), "wake_fast_start"):
        pytest.skip("the wake-fast-start patch is not applied")
    out = _scenario(option=True, after_s=1.5, reply_chunk_gap_ms=100, run_s=12.0, gap_ms=500, fast_start=True)
    rig, wake_end = out["rig"], out["wake_end"]
    assert len(rig.turns) == 2 and rig.streams_opened == 2
    assert rig.turns[0].cancel_t is not None
    sent, spoken = _command_frames_sent(rig, wake_end, gap_ms=500)
    assert sent >= spoken - 2, (sent, spoken)
    second_reply = [p for p in rig.plays if p["sr"] == 22050][1]
    assert second_reply["bytes"] == 6 * 22050 * 2
    assert out["playback_alive"] and out["capture_alive"] and not rig.loop_stalls
