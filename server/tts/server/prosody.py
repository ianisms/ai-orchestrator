from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple, Union

# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------

@dataclass
class ProsodySegment:
    """One segment of text with optional prosody annotations."""
    text: str
    mood: Optional[str] = None
    overrides: Dict[str, float] = field(default_factory=dict)
    pause_before_ms: int = 0


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_RESERVED_KEYS = frozenset({"pause", "default", "pitch", "rate"})

_NUMERIC_KEY_MAP = {
    "pitch": "pitch_semitones",
    "rate": "speaking_rate",
}

_CLAMP_RANGES: Dict[str, Tuple[float, float]] = {
    "pitch_semitones": (-6.0, 6.0),
    "speaking_rate": (0.5, 1.5),
}

_MAX_PAUSE_MS = 2000
_MAX_SEGMENTS = 20

# Placeholder for escaped brackets during parsing
_ESC_OPEN = "\x00OPEN\x00"
_ESC_CLOSE = "\x00CLOSE\x00"

# ---------------------------------------------------------------------------
# Regex
# ---------------------------------------------------------------------------

# Matches [pause:N], [default], and [key:val ...] markers.
# Inner content is captured in group 1.
# "[" is excluded inside a marker: without that, text with many unclosed "[" made every
# attempt scan to the end of the text (quadratic time).
_MARKER_RE = re.compile(r"\[([^\[\]]+)\]")

# ---------------------------------------------------------------------------
# Marker parsing
# ---------------------------------------------------------------------------

def _parse_marker_content(
    raw: str,
) -> Union[Tuple[Optional[str], Dict[str, float], int], int]:
    """Parse the inner content of a marker bracket.

    Returns (mood, overrides, pause_ms) on success, or -1 if the marker
    content is invalid and should be treated as plain text.
    """
    raw = raw.strip()

    # --- [default] ---
    if raw == "default":
        return ("default", {}, 0)

    # --- [pause:N] ---
    if raw.startswith("pause:"):
        val_str = raw[len("pause:"):]
        # Must be a non-negative integer (reject floats and non-numeric)
        try:
            if "." in val_str:
                return -1
            pause_ms = int(val_str)
        except (ValueError, TypeError):
            return -1
        if pause_ms < 0:
            return -1
        pause_ms = min(pause_ms, _MAX_PAUSE_MS)
        return (None, {}, pause_ms)

    # --- key:value pairs (possibly multiple, space-separated) ---
    parts = raw.split()
    mood: Optional[str] = None
    overrides: Dict[str, float] = {}

    for part in parts:
        if ":" in part:
            key, val_str = part.split(":", 1)
            key = key.lower()

            # Route through numeric key map
            if key in _NUMERIC_KEY_MAP:
                mapped = _NUMERIC_KEY_MAP[key]
                try:
                    overrides[mapped] = float(val_str)
                except (ValueError, TypeError):
                    return -1
            else:
                # Unknown key:value — invalid marker
                return -1
        else:
            # Bare word = mood name
            if part.lower() in _RESERVED_KEYS:
                # Reserved words can't be mood names (except via exact
                # marker syntax like [default])
                return -1
            if mood is not None:
                # Multiple moods in one marker — invalid
                return -1
            mood = part.lower()

    # Mood + overrides combo is fine
    return (mood, overrides, 0)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def parse_prosody(text: str) -> List[ProsodySegment]:
    """Split *text* into prosody-annotated segments.

    Escaped brackets (``\\[`` / ``\\]``) are treated as literal characters.
    Consecutive markers with no intervening text are merged onto the next
    text segment.  Markers at the very end with no following text are
    discarded (no empty synthesis).  The result is capped at *_MAX_SEGMENTS*.
    """
    if not text:
        return []

    # 1. Replace escaped brackets with placeholders
    work = text.replace("\\[", _ESC_OPEN).replace("\\]", _ESC_CLOSE)

    # 2. Walk through the string splitting on markers
    segments: List[ProsodySegment] = []
    pending_mood: Optional[str] = None
    pending_overrides: Dict[str, float] = {}
    pending_pause: int = 0
    text_buf: str = ""  # accumulates text (plain + invalid markers)

    def _flush_segment() -> None:
        """Emit the buffered text as a segment, unless it is only whitespace.

        The space between two markers stays in the buffer for the next segment:
        as a segment of its own it would take the pending pause and mood and
        then produce no audio, so both would be lost.
        """
        nonlocal text_buf, pending_mood, pending_overrides, pending_pause
        if text_buf.strip():
            segments.append(ProsodySegment(
                text=text_buf,
                mood=pending_mood,
                overrides=pending_overrides,
                pause_before_ms=pending_pause,
            ))
            pending_mood = None
            pending_overrides = {}
            pending_pause = 0
            text_buf = ""

    pos = 0
    for m in _MARKER_RE.finditer(work):
        start, end = m.span()
        # Text before this marker
        before = _restore_brackets(work[pos:start])
        text_buf += before

        # Parse the marker
        result = _parse_marker_content(m.group(1))
        if result == -1:
            # Invalid marker — treat the whole bracket as literal text
            text_buf += _restore_brackets(m.group(0))
        else:
            # Valid marker — flush any accumulated text first
            _flush_segment()
            mood, overrides, pause = result
            if mood is not None:
                pending_mood = mood
            pending_overrides.update(overrides)
            if pause > 0:
                pending_pause = max(pending_pause, pause)

        pos = end

    # Remaining text after last marker
    text_buf += _restore_brackets(work[pos:])
    _flush_segment()
    # Any pending markers with no following text are discarded (text_buf empty)

    # Cap segments
    if len(segments) > _MAX_SEGMENTS:
        segments = segments[:_MAX_SEGMENTS]

    return segments


def resolve_prosody(
    baseline: Dict[str, Optional[float]],
    mood_presets: Dict[str, Dict[str, float]],
    segment: ProsodySegment,
    current_state: Dict[str, Optional[float]],
) -> Dict[str, Optional[float]]:
    """Apply a segment's mood/overrides to *current_state*, returning new state.

    Resolution order:
    1. Start from *current_state* (carries forward across segments).
    2. If mood is ``"default"`` → reset to *baseline*.
    3. Else if mood is set and found in *mood_presets* → replace state with preset.
    4. Apply segment overrides on top.
    5. Clamp values within allowed ranges (skip None values).

    Returns a **new** dict; *current_state* is not mutated.
    """
    state = dict(current_state)  # shallow copy so caller's dict is not mutated

    # --- mood handling ---
    if segment.mood == "default":
        # Replace, not update: a key that only the mood set (the baseline holds
        # just what the request passed) must not outlive the mood.
        state = dict(baseline)
    elif segment.mood is not None and segment.mood in mood_presets:
        state = dict(baseline)
        state.update(mood_presets[segment.mood])

    # --- overrides ---
    state.update(segment.overrides)

    # --- clamping ---
    for key, (lo, hi) in _CLAMP_RANGES.items():
        if key in state and state[key] is not None:
            state[key] = max(lo, min(hi, state[key]))

    return state


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _restore_brackets(text: str) -> str:
    """Replace placeholder tokens back to literal brackets."""
    return text.replace(_ESC_OPEN, "[").replace(_ESC_CLOSE, "]")
