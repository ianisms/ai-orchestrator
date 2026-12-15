"""Speaker model warm-up and load lock (tools_server/tools/get_person_id/get_person_id.py).

The first identify_speaker or get_person_id call after a tools server start used to import
torch and NeMo and load the model inside the call (3.9 s measured), on the server's event loop.
register() must start that work in the background and return at once, and the model must be
loaded once even when the warm-up and a first call overlap.

torch and NeMo are replaced by small fakes, so this runs anywhere in about two seconds.
"""
from __future__ import annotations

import importlib.util
import logging
import sys
import threading
import time
import types
import unittest
from pathlib import Path

TOOLS_SERVER = Path(__file__).resolve().parents[1] / "tools_server"
MODULE_PATH = TOOLS_SERVER / "tools" / "get_person_id" / "get_person_id.py"
FAKE_LOAD_S = 0.6


class _FakeModel:
    def to(self, _target):
        return self

    def eval(self):
        return self


class _FakeServer:
    def tool(self, **_kwargs):
        return lambda fn: fn


def _load_module(calls: list[float]):
    """Import get_person_id.py by path with torch and NeMo replaced by fakes."""
    fake_torch = types.ModuleType("torch")
    fake_torch.cuda = types.SimpleNamespace(is_available=lambda: False)

    class EncDecSpeakerLabelModel:
        @staticmethod
        def from_pretrained(model_name: str):
            calls.append(time.monotonic())
            time.sleep(FAKE_LOAD_S)
            return _FakeModel()

    fake_models = types.ModuleType("nemo.collections.asr.models")
    fake_models.EncDecSpeakerLabelModel = EncDecSpeakerLabelModel
    fakes = {
        "torch": fake_torch,
        "nemo": types.ModuleType("nemo"),
        "nemo.collections": types.ModuleType("nemo.collections"),
        "nemo.collections.asr": types.ModuleType("nemo.collections.asr"),
        "nemo.collections.asr.models": fake_models,
    }
    saved = {name: sys.modules.get(name) for name in fakes}
    sys.modules.update(fakes)
    if str(TOOLS_SERVER) not in sys.path:
        sys.path.insert(0, str(TOOLS_SERVER))
    spec = importlib.util.spec_from_file_location("get_person_id_under_test", MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    def restore() -> None:
        for name, old in saved.items():
            if old is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = old

    return module, restore


class SpeakerModelWarmupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.calls: list[float] = []
        self.module, restore = _load_module(self.calls)
        self.addCleanup(restore)
        logging.getLogger("tools.get_person_id").setLevel(logging.CRITICAL)

    def _wait_for_model(self, timeout_s: float) -> bool:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if self.module._MODEL_CACHE:
                return True
            time.sleep(0.02)
        return False

    def test_register_returns_at_once_and_model_loads_in_background(self) -> None:
        started = time.monotonic()
        names = self.module.register(_FakeServer())
        took = time.monotonic() - started
        self.assertEqual(names, ["get_person_id", "identify_speaker", "enrollment_sample"])
        self.assertLess(took, FAKE_LOAD_S / 2, "register() waited for the model load")
        self.assertTrue(
            self._wait_for_model(5.0),
            "speaker model was not loaded within 5 s of register(): the first call still pays for it",
        )
        # The first real call now finds the model in the cache.
        before = time.monotonic()
        self.module._get_nemo_model(self.module._load_config())
        self.assertLess(time.monotonic() - before, 0.1)
        self.assertEqual(len(self.calls), 1)

    def test_warm_up_can_be_switched_off_in_config(self) -> None:
        self.module._load_config = lambda: {"warm_up": False}
        self.module.register(_FakeServer())
        time.sleep(FAKE_LOAD_S / 2)
        self.assertEqual(self.calls, [])

    def test_overlapping_first_calls_load_the_model_once(self) -> None:
        config = {"warm_up": False}
        results: list[object] = []
        threads = [
            threading.Thread(target=lambda: results.append(self.module._get_nemo_model(config)))
            for _ in range(4)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        self.assertEqual(len(results), 4)
        self.assertEqual(len(self.calls), 1, f"model loaded {len(self.calls)} times")
        self.assertEqual(len({id(r[0]) for r in results}), 1)


if __name__ == "__main__":
    unittest.main()
