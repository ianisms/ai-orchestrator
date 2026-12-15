"""The LLM client must never send response_format (json_object garbles qwen3_xml tool output).

Each of the three request builders in modules/llm/llm_client.py is called with tools and with
the old switch LLM_RESPONSE_FORMAT_JSON forced on. No request may carry response_format.
"""
from __future__ import annotations

import asyncio
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

# modules/ must come before modules/orchestrator: both contain a package named "tools".
MODULES_ROOT = Path(__file__).resolve().parents[1] / "modules"
for _p in (MODULES_ROOT / "orchestrator", MODULES_ROOT):
    while str(_p) in sys.path:
        sys.path.remove(str(_p))
    sys.path.insert(0, str(_p))

from llm import llm_client  # noqa: E402

TOOLS = [
    {
        "type": "function",
        "function": {"name": "current_time", "description": "time", "parameters": {"type": "object", "properties": {}}},
    }
]


class _ForcedOn:
    """Real settings, with the old json switch forced on."""

    def __init__(self, real) -> None:
        self.__dict__["_real"] = real

    def __getattr__(self, name):
        if name == "LLM_RESPONSE_FORMAT_JSON":
            return True
        return getattr(self._real, name)


class _Response:
    status_code = 200
    content = b""

    def json(self):
        return {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]}


class _Stream:
    status_code = 200

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def aiter_lines(self):
        yield "data: " + json.dumps({"choices": [{"delta": {"content": "ok"}, "finish_reason": None}]})
        yield "data: [DONE]"


class _Client:
    def __init__(self) -> None:
        self.payloads: list[dict] = []

    async def post(self, _url, *, json=None, **_kwargs):
        self.payloads.append(json)
        return _Response()

    def stream(self, _method, _url, *, json=None, **_kwargs):
        self.payloads.append(json)
        return _Stream()


class NoJsonObjectTests(unittest.TestCase):
    def setUp(self) -> None:
        self.client = _Client()

        async def _same_model(_base_url, model):
            return model or "test-model"

        for patcher in (
            mock.patch.object(llm_client, "settings", _ForcedOn(llm_client.settings)),
            mock.patch.object(llm_client, "_get_http_client", lambda: self.client),
            mock.patch.object(llm_client, "_resolve_model", _same_model),
            mock.patch.object(llm_client, "_load_system_prompt", lambda: ""),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _assert_clean(self) -> None:
        self.assertTrue(self.client.payloads, "no request was captured")
        for payload in self.client.payloads:
            self.assertIn("tools", payload)
            self.assertNotIn("response_format", payload)

    def test_stream_chat_completions(self) -> None:
        async def run() -> None:
            async for _ in llm_client.stream_chat_completions(
                "http://llm", "test-model", "hi", None, tools=TOOLS, tool_choice="auto"
            ):
                pass

        asyncio.run(run())
        self._assert_clean()

    def test_chat_completion(self) -> None:
        asyncio.run(llm_client.chat_completion("http://llm", "test-model", "hi", tools=TOOLS, tool_choice="auto"))
        self._assert_clean()

    def test_chat_completion_raw(self) -> None:
        asyncio.run(
            llm_client.chat_completion_raw(
                "http://llm", "test-model", [{"role": "user", "content": "hi"}], tools=TOOLS, tool_choice="auto"
            )
        )
        self._assert_clean()

    def test_source_has_no_json_object(self) -> None:
        source = Path(llm_client.__file__).read_text(encoding="utf-8")
        self.assertNotIn("json_object", source)
        self.assertNotIn("response_format", source)


if __name__ == "__main__":
    unittest.main()
