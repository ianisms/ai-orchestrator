"""tools_server/mcp_proxy.py must not import third-party names through the mcp package.

mcp_proxy.py took aconnect_sse from mcp.client.streamable_http, which only had it because that
module imported it from httpx_sse for its own use. mcp 1.30.0 stopped importing it there, so
on 1.30.0 the tools server fails at import and the container cannot start.
"""
from __future__ import annotations

import ast
import importlib
import unittest
from pathlib import Path

PROXY = Path(__file__).resolve().parents[1] / "tools_server" / "mcp_proxy.py"


class ProxyImportTests(unittest.TestCase):
    def test_names_imported_from_mcp_are_defined_by_mcp(self) -> None:
        tree = ast.parse(PROXY.read_text(encoding="utf-8"))
        foreign: list[str] = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom) or not (node.module or "").startswith("mcp"):
                continue
            module = importlib.import_module(node.module)
            for alias in node.names:
                obj = getattr(module, alias.name)
                home = getattr(obj, "__module__", None)
                if home is not None and not home.startswith("mcp"):
                    foreign.append(f"{alias.name} (defined in {home}) imported from {node.module}")
        self.assertEqual(foreign, [])


if __name__ == "__main__":
    unittest.main()
