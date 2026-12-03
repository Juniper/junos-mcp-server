#!/usr/bin/env python3
"""Unit tests for --read-only mode.

In read-only mode the tools in WRITE_TOOLS must be neither advertised by
tools/list nor callable via tools/call, and their handlers must never run.
The default (read_only=False) must keep every tool.
"""

import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import mcp.types as types

import jmcp

EXPECTED_WRITE_TOOLS = {
    "load_and_commit_config",
    "render_and_apply_j2_template",
    "confirm_commit",
    "execute_junos_pfe_command",
}


async def list_advertised_tool_names(read_only: bool) -> set[str]:
    app = jmcp.create_mcp_server(read_only=read_only)
    handler = app.request_handlers[types.ListToolsRequest]
    result = await handler(types.ListToolsRequest(method="tools/list"))
    return {tool.name for tool in result.root.tools}


async def call_tool(read_only: bool, name: str, arguments: dict):
    app = jmcp.create_mcp_server(read_only=read_only)
    handler = app.request_handlers[types.CallToolRequest]
    request = types.CallToolRequest(
        method="tools/call",
        params=types.CallToolRequestParams(name=name, arguments=arguments),
    )
    return (await handler(request)).root


class ReadOnlyModeTests(unittest.IsolatedAsyncioTestCase):
    def test_write_tools_set(self):
        self.assertEqual(set(jmcp.WRITE_TOOLS), EXPECTED_WRITE_TOOLS)
        self.assertTrue(set(jmcp.WRITE_TOOLS) <= set(jmcp.TOOL_HANDLERS))

    async def test_default_advertises_all_tools(self):
        advertised = await list_advertised_tool_names(read_only=False)
        self.assertEqual(advertised, set(jmcp.TOOL_HANDLERS))

    async def test_read_only_hides_write_tools(self):
        advertised = await list_advertised_tool_names(read_only=True)
        self.assertEqual(advertised, set(jmcp.TOOL_HANDLERS) - EXPECTED_WRITE_TOOLS)

    async def test_read_only_refuses_write_tool_calls(self):
        for name in sorted(EXPECTED_WRITE_TOOLS):
            with self.subTest(tool=name):
                handler = mock.AsyncMock()
                with mock.patch.dict(jmcp.TOOL_HANDLERS, {name: handler}):
                    result = await call_tool(True, name, {"router_name": "r1"})
                handler.assert_not_awaited()
                self.assertEqual(len(result.content), 1)
                self.assertIn("read-only mode", result.content[0].text)

    async def test_read_only_allows_read_tool_calls(self):
        handler = mock.AsyncMock(
            return_value=[types.TextContent(type="text", text="ok")]
        )
        with mock.patch.dict(jmcp.TOOL_HANDLERS, {"get_junos_config": handler}):
            result = await call_tool(True, "get_junos_config", {"router_name": "r1"})
        handler.assert_awaited_once()
        self.assertEqual(result.content[0].text, "ok")

    async def test_default_allows_write_tool_calls(self):
        handler = mock.AsyncMock(
            return_value=[types.TextContent(type="text", text="committed")]
        )
        with mock.patch.dict(jmcp.TOOL_HANDLERS, {"load_and_commit_config": handler}):
            result = await call_tool(
                False,
                "load_and_commit_config",
                {"router_name": "r1", "config_text": "set system host-name x"},
            )
        handler.assert_awaited_once()
        self.assertEqual(result.content[0].text, "committed")

    def test_cli_flag_passes_read_only(self):
        for argv, expected in (
            (["--read-only"], True),
            ([], False),
        ):
            with self.subTest(argv=argv):
                with (
                    mock.patch.object(sys, "argv", ["jmcp.py", "-t", "stdio", *argv]),
                    mock.patch.object(jmcp, "validate_all_devices"),
                    mock.patch("builtins.open", mock.mock_open(read_data="{}")),
                    mock.patch.object(
                        jmcp, "create_mcp_server", side_effect=SystemExit(0)
                    ) as create,
                ):
                    with self.assertRaises(SystemExit):
                        jmcp.main()
                create.assert_called_once_with(read_only=expected)


if __name__ == "__main__":
    unittest.main()
