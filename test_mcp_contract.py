# -*- coding: utf-8 -*-
"""Contract test: the 11 original MCP tools must keep identical names and inputSchemas.

Run with:  python -m unittest -v test_mcp_contract
"""
from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path

_TMP_DIR = tempfile.mkdtemp(prefix="adscloud-mcp-contract-")
os.environ["META_ADS_SQLITE"] = os.path.join(_TMP_DIR, "test.sqlite")
os.environ["DATABASE_URL"] = ""
os.environ["DB_CACHE_TTL"] = "0"

import mcp_server  # noqa: E402

CONTRACT_PATH = Path(__file__).resolve().parent / "tests_data" / "mcp_contract_v1.json"


class McpContractTest(unittest.TestCase):
    def test_existing_11_tools_unchanged(self):
        expected = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))
        self.assertEqual(len(expected), 11)
        tools = asyncio.run(mcp_server.mcp.list_tools())
        actual = {t.name: t.model_dump(by_alias=True)["inputSchema"] for t in tools}
        for name, schema in expected.items():
            self.assertIn(name, actual, f"Missing original MCP tool: {name}")
            self.assertEqual(
                actual[name],
                schema,
                f"inputSchema changed for existing MCP tool: {name}",
            )


if __name__ == "__main__":
    unittest.main()
