"""Tests for the fast wake start (wake_fast_start) and its pre-roll/chime gate.

No audio hardware: pure unit tests for modules/speaker/wake_preroll.py, then
end-to-end runs of the real client main() on the fakes in test/speaker_rig.py.
The end-to-end tests run in real time (a few seconds each).
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for p in (str(ROOT), str(Path(__file__).resolve().parent)):
    if p not in sys.path:
        sys.path.insert(0, p)

from modules.speaker.config import AppConfig  # noqa: E402
from modules.speaker.wake_preroll import CHIME_DROP, CHIME_KEEP, WakePreroll  # noqa: E402

import speaker_rig as rigmod  # noqa: E402
from speaker_rig import Rig, base_config, frame_index, wake_then_command  # noqa: E402


# --------------------------------------------------------------------------
# Pure unit tests
# --------------------------------------------------------------------------

def test_config_defaults_keep_legacy_behaviour():
    cfg = AppConfig()
    assert cfg.wake_fast_start is False
    assert cfg.wake_fast_chime == "drop"
    assert cfg.wake_fast_start_offset_ms == 0


def test_ring_returns_only_frames_after_timestamp_in_order():
    ring = WakePreroll(frame_ms=20, ring_ms=200)  # 10 frames
    for i in range(25):
        ring.push(i * 0.02, bytes([i]))
    assert ring.capacity_frames == 10
    assert ring.frames_since(-1.0) == [bytes([i]) for i in range(15, 25)]   # oldest fell off
    assert ring.frames_since(20 * 0.02) == [bytes([i]) for i in range(21, 25)]  # strictly after
    assert ring.frames_since(99.0) == []


def test_no_chime_window_is_exactly_the_legacy_rule():
    gate = WakePreroll()
    assert gate.drop_frame(1.0, playing=False) is False
    assert gate.drop_frame(1.0, playing=True) is True
    assert gate.chime_frames_dropped == 0


def test_chime_drop_covers_chime_plus_guard_then_releases():
    gate = WakePreroll(chime_policy=CHIME_DROP, chime_guard_ms=250)
    gate.chime_started(10.0, chime_ms=140)
    assert gate.drop_frame(10.00, playing=False) is True    # before the device even starts
    assert gate.drop_frame(10.10, playing=True) is True
    assert gate.drop_frame(10.38, playing=False) is True    # 140 + 250 ms not over yet
    assert gate.drop_frame(10.40, playing=False) is False   # window closed
    assert gate.drop_frame(10.50, playing=True) is True     # later playback: legacy rule again


def test_chime_window_stretches_while_playback_is_slow_but_is_capped():
    gate = WakePreroll(chime_policy=CHIME_DROP, chime_guard_ms=250, chime_max_ms=2000)
    gate.chime_started(10.0, chime_ms=140)
    assert gate.drop_frame(10.35, playing=True) is True     # still playing near the nominal end
    assert gate.drop_frame(10.55, playing=False) is True    # 10.35 + 250 ms guard
    assert gate.drop_frame(10.61, playing=False) is False
    gate.chime_started(20.0, chime_ms=140)
    t = 20.0
    while t < 21.99:                                        # playback that never ends
        assert gate.drop_frame(t, playing=True) is True
        t += 0.02
    assert gate.in_chime(22.01) is False                    # hard cap at chime_max_ms


def test_chime_keep_passes_frames_even_while_the_chime_plays():
    gate = WakePreroll(chime_policy=CHIME_KEEP)
    gate.chime_started(5.0, chime_ms=140)
    assert gate.drop_frame(5.05, playing=True) is False
    assert gate.drop_frame(5.50, playing=True) is True      # outside the window: legacy rule
    assert gate.chime_frames_dropped == 0


def test_unknown_chime_policy_falls_back_to_drop():
    assert WakePreroll(chime_policy="nonsense").chime_policy == CHIME_DROP


# --------------------------------------------------------------------------
# End-to-end on the fake rig (real orchestrator.main, real gRPC client)
# --------------------------------------------------------------------------

WAKE_END = 1.5       # rig seconds: the wake word ends here
WAKE_FIRST_HIT = frame_index(WAKE_END - 0.08)   # first frame the fake detector can fire on


def _run_scenario(gap_ms: int, command_ms: int, **overrides):
    async def scenario():
        with tempfile.TemporaryDirectory() as td:
            cfg = base_config(td)
            cfg.barge_in_enable = False     # isolate the wake path from barge-in
            for key, value in overrides.items():
                assert hasattr(cfg, key), key
                setattr(cfg, key, value)
            script = wake_then_command(WAKE_END, gap_ms, command_ms)
            cmd_end = WAKE_END + (gap_ms + command_ms) / 1000.0
            async with Rig(cfg, script) as rig:
                await rig.run_until(cmd_end + 2.2)
                return rig

    return rigmod.run(scenario, timeout_s=60.0)


def _command_frames(gap_ms: int, command_ms: int) -> range:
    start = WAKE_END + gap_ms / 1000.0
    return range(frame_index(start) + 1, frame_index(start + command_ms / 1000.0))


def test_fast_start_streams_from_the_wake_not_after_the_chime():
    rig = _run_scenario(200, 2000, wake_fast_start=True)
    assert rig.loop_stalls == []
    turn = rig.turns[0]
    idxs = turn.idxs
    # The turn opens as soon as the detector fires (legacy: about 1.2 s later,
    # see the legacy test below) ...
    assert turn.start_t - WAKE_END < 0.1
    # ... and the first audio follows once the chime window (140 ms chime +
    # 250 ms guard) is over, because the default policy keeps the chime out.
    assert turn.first_frame_t() - turn.start_t < 0.14 + 0.25 + 0.1
    # In order, no duplicates, nothing from before the detector could fire.
    assert idxs == sorted(set(idxs))
    assert min(idxs) >= WAKE_FIRST_HIT
    assert not (set(idxs) & rig.contaminated)               # no chime in the upstream audio
    # Cost of the chime: at most that window of the command, here its first ~200 ms.
    cmd = _command_frames(200, 2000)
    got = [i for i in cmd if i in set(idxs)]
    assert (got[0] - cmd[0]) * 20 <= 260
    assert got == list(range(got[0], cmd[-1] + 1))          # nothing missing after that
    assert turn.eou_t is not None and turn.eou_t > WAKE_END + 2.2   # ended by silence after the command


def test_fast_start_loses_nothing_when_the_user_starts_after_the_chime():
    rig = _run_scenario(500, 1500, wake_fast_start=True)
    idxs = set(rig.turns[0].idxs)
    assert all(i in idxs for i in _command_frames(500, 1500))
    assert not (idxs & rig.contaminated)


def test_fast_start_without_chime_loses_nothing_even_in_one_breath():
    rig = _run_scenario(60, 1500, wake_fast_start=True, wake_chime_enable=False)
    turn = rig.turns[0]
    assert rig.plays == [] or all(p["sr"] != 16000 for p in rig.plays)   # no chime was played
    assert all(i in set(turn.idxs) for i in _command_frames(60, 1500))


def test_fast_start_keep_policy_sends_the_chime_interval_too():
    rig = _run_scenario(200, 1500, wake_fast_start=True, wake_fast_chime="keep")
    idxs = set(rig.turns[0].idxs)
    assert all(i in idxs for i in _command_frames(200, 1500))
    assert idxs & rig.contaminated          # the chime is in the upstream audio: needs echo cancellation


def test_fast_start_without_chime_first_audio_is_immediate():
    rig = _run_scenario(60, 1500, wake_fast_start=True, wake_chime_enable=False)
    turn = rig.turns[0]
    assert turn.start_t - WAKE_END < 0.1
    assert turn.first_frame_t() - turn.start_t < 0.08


def test_fast_start_offset_skips_audio_after_the_detection():
    rig = _run_scenario(500, 1000, wake_fast_start=True, wake_chime_enable=False, wake_fast_start_offset_ms=200)
    turn = rig.turns[0]
    first = min(turn.idxs)
    assert frame_index(turn.start_t + 0.2) - 1 <= first <= frame_index(turn.start_t + 0.2) + 3
    assert all(i in set(turn.idxs) for i in _command_frames(500, 1000))


def test_fast_start_negative_offset_reaches_back_into_the_ring():
    rig = _run_scenario(500, 1000, wake_fast_start=True, wake_chime_enable=False, wake_fast_start_offset_ms=-300)
    turn = rig.turns[0]
    idxs = turn.idxs
    assert idxs == sorted(set(idxs))
    assert frame_index(turn.start_t - 0.3) - 1 <= min(idxs) <= frame_index(turn.start_t - 0.3) + 3


def test_fast_start_long_command_is_not_cut_short():
    rig = _run_scenario(500, 4500, wake_fast_start=True)
    turn = rig.turns[0]
    assert all(i in set(turn.idxs) for i in _command_frames(500, 4500))
    assert turn.eou_t is not None and turn.eou_t > WAKE_END + 5.0


def test_legacy_path_is_unchanged_when_the_option_is_off():
    rig = _run_scenario(200, 2000)          # wake_fast_start defaults to False
    turn = rig.turns[0]
    # Chime, then capture_skip_playback_ms (1200 ms) before anything is sent.
    assert turn.start_t - WAKE_END > 1.1
    assert turn.first_frame_t() - WAKE_END > 1.1
    # What is sent then is the queued idle audio from before the wake word,
    # the wake word itself, and 400 ms sent twice.
    idxs = turn.idxs
    assert min(idxs) < frame_index(WAKE_END - 0.76)
    assert len(idxs) - len(set(idxs)) == 20
