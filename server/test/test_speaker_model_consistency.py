"""speaker_identity and get_person_id share one profile file, so they must embed with one model.

speaker_identity/config.yaml said "medium" (ecapa_tdnn) while get_person_id has no model_name and
falls back to titanet_large. Both give 192 numbers per clip, so nothing fails: a voice enrolled
through speaker_identity just never matches in get_person_id or identify_speaker (cosine 0.046
for the same clip, measured 2026-12-14).
"""
from __future__ import annotations

import unittest
from pathlib import Path

import yaml

TOOLS = Path(__file__).resolve().parents[1] / "tools_server" / "tools"
ALIASES = {"small": "titanet_small", "medium": "ecapa_tdnn", "large": "titanet_large"}


def _model_key(tool: str) -> str:
    config = yaml.safe_load((TOOLS / tool / "config.yaml").read_text(encoding="utf-8")) or {}
    raw = str(config.get("model_name") or "titanet_large").strip()
    device = str(config.get("device") or "auto").strip().lower()
    return f"{ALIASES.get(raw.lower(), raw)}::{device}"


class SpeakerModelConsistencyTests(unittest.TestCase):
    def test_both_tools_use_the_same_model(self) -> None:
        self.assertEqual(_model_key("speaker_identity"), _model_key("get_person_id"))


if __name__ == "__main__":
    unittest.main()
