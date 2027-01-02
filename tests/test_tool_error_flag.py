#!/usr/bin/env python3
"""Regression tests for the isError flag on failed MCP tool calls."""

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import mcp.types as types

import jmcp


class ToolErrorFlagTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        app = jmcp.create_mcp_server()
        self.call = app.request_handlers[types.CallToolRequest]
        info_patch = patch.object(jmcp.Context, "info", new_callable=AsyncMock)
        info_patch.start()
        self.addCleanup(info_patch.stop)

    async def call_tool(self, name, **arguments):
        request = types.CallToolRequest(
            method="tools/call",
            params=types.CallToolRequestParams(name=name, arguments=arguments),
        )
        return (await self.call(request)).root

    async def test_reported_failures_set_is_error(self):
        cases = (
            (
                "execute_junos_command",
                {"router_name": "r1", "command": "request system reboot"},
                "Blocked command rejected",
            ),
            (
                "execute_junos_command",
                {"router_name": "unknown", "command": "show version"},
                "not found in the device mapping",
            ),
            ("no_such_tool", {}, "Unknown tool: no_such_tool"),
        )
        with patch.dict(jmcp.devices, {"r1": {}}, clear=True):
            for name, arguments, expected in cases:
                with self.subTest(name=name, arguments=arguments):
                    result = await self.call_tool(name, **arguments)
                    self.assertTrue(result.isError)
                    self.assertIn(expected, result.content[0].text)

    async def test_other_tool_failures_set_is_error(self):
        with patch.dict(jmcp.devices, {"r1": {}}, clear=True):
            cases = (
                ("get_junos_config", {"router_name": "missing"}),
                ("junos_config_diff", {"router_name": "missing"}),
                ("gather_device_facts", {"router_name": "missing"}),
                (
                    "load_and_commit_config",
                    {"router_name": "missing", "config_text": "set system host-name x"},
                ),
                ("confirm_commit", {"router_name": "missing"}),
                ("get_cgnat_status", {"router_name": "missing"}),
                (
                    "execute_junos_command_batch",
                    {"router_names": [], "command": "show version"},
                ),
                (
                    "execute_junos_pfe_command",
                    {"router_name": "r1", "command": "request system reboot"},
                ),
                (
                    "render_and_apply_j2_template",
                    {"template_content": "", "vars_content": "{}"},
                ),
            )
            for name, arguments in cases:
                with self.subTest(name=name):
                    result = await self.call_tool(name, **arguments)
                    self.assertTrue(result.isError, result.content[0].text)

    async def test_successful_call_keeps_is_error_false(self):
        device = MagicMock()
        device.cli.return_value = "Junos: 25.4\n"
        with (
            patch.dict(jmcp.devices, {"r1": {}}, clear=True),
            patch.object(jmcp.connection_pool, "get_connection") as get_connection,
        ):
            get_connection.return_value.__enter__.return_value = device
            result = await self.call_tool(
                "execute_junos_command", router_name="r1", command="show version"
            )
        self.assertFalse(result.isError)
        self.assertEqual(result.content[0].text, "Junos: 25.4\n")

    async def test_batch_marks_device_permission_failure(self):
        with (
            patch.dict(jmcp.devices, {"r1": {}}, clear=True),
            patch("jmcp._run_junos_cli_command", return_value="Permission denied"),
        ):
            result = await self.call_tool(
                "execute_junos_command_batch",
                router_names=["r1"],
                command="show version",
            )
        self.assertTrue(result.isError)
        payload = json.loads(result.content[0].text)
        self.assertEqual(payload["results"][0]["status"], "failed")
        self.assertEqual(payload["summary"]["failed"], 1)


if __name__ == "__main__":
    unittest.main()
