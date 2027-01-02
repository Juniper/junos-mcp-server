#!/usr/bin/env python3
"""Whether a failed tool call reaches the MCP client as isError=true."""

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import jmcp
import mcp.types as types
from jnpr.junos import Device
from jnpr.junos.exception import ConnectError, RpcError
from lxml import etree

COMMAND = {"router_name": "router1", "command": "show version"}
BATCH = {"router_names": ["router1", "router2"], "command": "show version"}


class ToolErrorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.call = jmcp.create_mcp_server().request_handlers[types.CallToolRequest]
        # The real PyEZ, so that the tests cover what it makes of a reply.
        self.device = Device(host="router1", gather_facts=False)
        self.device._connected = True
        self.device._rpc_reply = MagicMock()
        for patcher in (
            patch.dict(jmcp.devices, {"router1": {}, "router2": {}}, clear=True),
            patch.object(jmcp.connection_pool, "get_connection", self.connect),
            patch.object(jmcp.Context, "info", new_callable=AsyncMock),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.unreachable = set()

    def set_reply(self, content):
        self.device._rpc_reply.side_effect = lambda *args, **kwargs: etree.XML(
            f"<rpc-reply>{content}</rpc-reply>"
        )

    def connect(self, router_name, timeout):
        if router_name in self.unreachable:
            raise ConnectError(MagicMock(hostname=router_name))
        connection = MagicMock()
        connection.__enter__.return_value = self.device
        connection.__exit__.return_value = False
        return connection

    async def call_tool(self, name, arguments):
        params = types.CallToolRequestParams(name=name, arguments=arguments)
        request = types.CallToolRequest(method="tools/call", params=params)
        result = (await self.call(request)).root
        return result.isError, result.content[0].text

    async def test_refused_calls(self):
        unknown = {"router_name": "nope"}
        for name, arguments, expected in (
            ("no_such_tool", {}, "Unknown tool: no_such_tool"),
            (
                "execute_junos_command",
                {**COMMAND, "command": "request system reboot"},
                "Blocked command rejected",
            ),
            ("execute_junos_command", {**COMMAND, **unknown}, "Router nope not found"),
            ("get_junos_config", unknown, "Router nope not found"),
            ("junos_config_diff", unknown, "Router nope not found"),
            ("gather_device_facts", unknown, "Router nope not found"),
            ("confirm_commit", unknown, "Router nope not found"),
            (
                "load_and_commit_config",
                {**unknown, "config_text": "set system host-name x"},
                "Router nope not found",
            ),
        ):
            with self.subTest(name=name, arguments=arguments):
                is_error, text = await self.call_tool(name, arguments)
                self.assertTrue(is_error)
                self.assertIn(expected, text)

    async def test_device_failure(self):
        self.device._rpc_reply.side_effect = RpcError()
        is_error, text = await self.call_tool("execute_junos_command", COMMAND)
        self.assertTrue(is_error)
        self.assertTrue(text.startswith("An error occurred"))

    async def test_output_that_looks_like_an_error_is_not_one(self):
        for line in ("error: a line from a log file", "Error: another line"):
            self.set_reply(f"<output>{line}</output>")
            with self.subTest(line=line):
                result = await self.call_tool("execute_junos_command", COMMAND)
                self.assertEqual(result, (False, line))

                is_error, text = await self.call_tool(
                    "execute_junos_command_batch", BATCH
                )
                self.assertFalse(is_error)
                self.assertEqual(json.loads(text)["summary"]["successful"], 2)

    async def test_text_replies(self):
        """Replies of vJunos-router 26.2R1.7."""
        for reply, expected in (
            (
                "\nprotocol: operation-failed\n"
                "error: could not open '/config/juniper.conf.gz': Permission denied\n",
                (
                    True,
                    "protocol: operation-failed\n"
                    "error: could not open '/config/juniper.conf.gz': Permission denied",
                ),
            ),
            (
                "\n\nerror: device xe-9/9/9 not found\n",
                (True, "error: device xe-9/9/9 not found"),
            ),
            # Not errors, although they are not in an element either.
            (
                "\n## Last changed: 2026-12-25 09:16:35 UTC\nversion 26.2R1.7;\n",
                (
                    False,
                    "\n## Last changed: 2026-12-25 09:16:35 UTC\nversion 26.2R1.7;\n",
                ),
            ),
            (
                "\nwarning: vrrp subsystem not running - not needed by configuration.\n",
                (
                    False,
                    "\nwarning: vrrp subsystem not running - not needed by configuration.\n",
                ),
            ),
            ("<output>\nHostname: mcp-mx\n</output>", (False, "\nHostname: mcp-mx\n")),
            (
                "<configuration-information><configuration-output>\nset system host-name "
                "mcp-mx\n</configuration-output></configuration-information>",
                (False, "\nset system host-name mcp-mx\n"),
            ),
            ("", (False, "")),
        ):
            with self.subTest(reply=reply):
                self.set_reply(reply)
                result = await self.call_tool("execute_junos_command", COMMAND)
                self.assertEqual(result, expected)

    async def test_batch_with_one_failed_router_keeps_the_other_results(self):
        self.set_reply("<output>Junos: 25.4\n</output>")
        self.unreachable = {"router2"}

        is_error, text = await self.call_tool("execute_junos_command_batch", BATCH)

        self.assertTrue(is_error)
        first, second = json.loads(text)["results"]
        self.assertEqual(
            (first["status"], first["output"]), ("success", "Junos: 25.4\n")
        )
        self.assertEqual(second["status"], "failed")
        self.assertIn("Connection error to router2", second["output"])

    async def test_cgnat_status_lists_errors_returned_as_text(self):
        self.set_reply(
            "\nprotocol: operation-failed\nerror: the nat subsystem is not running\n"
        )

        is_error, text = await self.call_tool(
            "get_cgnat_status", {"router_name": "router1", "sections": ["nat_summary"]}
        )

        self.assertFalse(is_error)
        status = json.loads(text)
        self.assertEqual(status["sections"], {})
        self.assertIn(
            "the nat subsystem is not running",
            status["errors"]["nat_summary"]["summary"],
        )


if __name__ == "__main__":
    unittest.main()
