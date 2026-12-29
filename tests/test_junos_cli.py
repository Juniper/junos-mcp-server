#!/usr/bin/env python3
"""Unit tests for CLI helper functions used in Junos command testing."""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import mcp.types as types
from jnpr.junos import Device
from jnpr.junos.rpcmeta import _RpcMetaExec
from lxml import etree

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import jmcp
from tests.test_device_data import get_device


def load_devices(devices_file: str) -> bool:
    """Load devices configuration from JSON file."""
    try:
        with open(devices_file, "r", encoding="utf-8") as file_handle:
            jmcp.devices = json.load(file_handle)
            return True
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return False


class JunosCliHelperTests(unittest.TestCase):
    def setUp(self):
        self._original_devices = jmcp.devices.copy()

    def tearDown(self):
        jmcp.devices = self._original_devices

    def test_load_devices_success(self):
        devices = {"router1": get_device("router1")}
        with tempfile.TemporaryDirectory() as tmpdir:
            file_path = Path(tmpdir) / "devices.json"
            file_path.write_text(json.dumps(devices), encoding="utf-8")

            self.assertTrue(load_devices(str(file_path)))
            self.assertEqual(jmcp.devices, devices)

    def test_load_devices_missing_file(self):
        self.assertFalse(load_devices("/tmp/does-not-exist-devices.json"))

    def test_load_devices_invalid_json(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            file_path = Path(tmpdir) / "devices.json"
            file_path.write_text("{ invalid-json", encoding="utf-8")

            self.assertFalse(load_devices(str(file_path)))


class JunosFormattedCommandTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.app = jmcp.create_mcp_server()
        self.call = self.app.request_handlers[types.CallToolRequest]
        self.device = MagicMock()
        self.device.rpc = _RpcMetaExec(self.device)
        self.device.execute.return_value = etree.fromstring(
            b"<software-information><host-name>router1</host-name></software-information>"
        )
        self.devices_patch = patch.dict(jmcp.devices, {"router1": {}}, clear=True)
        self.devices_patch.start()
        self.addCleanup(self.devices_patch.stop)
        self.pool_patch = patch.object(jmcp.connection_pool, "get_connection")
        self.get_connection = self.pool_patch.start()
        self.addCleanup(self.pool_patch.stop)
        self.get_connection.return_value.__enter__.return_value = self.device

    async def call_formatted_tool(self, **arguments):
        request = types.CallToolRequest(
            method="tools/call",
            params=types.CallToolRequestParams(
                name="execute_junos_command_formatted", arguments=arguments
            ),
        )
        return (await self.call(request)).root

    async def test_returns_xml_and_removes_display_xml_suffix(self):
        result = await self.call_formatted_tool(
            router_name="router1",
            command="show system version | display xml",
            timeout=42,
        )

        self.assertFalse(result.isError)
        self.assertEqual(
            etree.fromstring(result.content[0].text.encode()).findtext("host-name"),
            "router1",
        )
        self.get_connection.assert_called_once_with("router1", 42)
        (rpc,) = self.device.execute.call_args.args
        self.assertEqual(rpc.tag, "command")
        self.assertEqual(rpc.text, "show system version")
        self.assertNotIn("format", rpc.attrib)

    async def test_preserves_multiple_response_elements(self):
        reply = etree.fromstring(
            b"<rpc-reply><output>first</output><output>second</output></rpc-reply>"
        )
        self.device.execute.return_value = reply[0]
        result = await self.call_formatted_tool(
            router_name="router1", command="show version"
        )
        root = etree.fromstring(result.content[0].text.encode())
        self.assertEqual([item.text for item in root], ["first", "second"])

    async def test_returns_native_json_and_removes_display_json_suffix(self):
        data = {"system-information": [{"host-name": [{"data": "router1"}]}]}
        self.device.execute.return_value = data
        result = await self.call_formatted_tool(
            router_name="router1",
            command="show system information | display json",
            format="json",
            timeout=42,
        )

        self.assertFalse(result.isError)
        self.assertEqual(json.loads(result.content[0].text), data)
        self.get_connection.assert_called_once_with("router1", 42)
        (rpc,) = self.device.execute.call_args.args
        self.assertEqual(rpc.text, "show system information")
        self.assertEqual(rpc.attrib["format"], "json")

    async def test_pyez_decodes_native_json_rpc_reply(self):
        device = Device(host="router1", gather_facts=False)
        device._connected = True
        device.facts = {"version_info": SimpleNamespace(major=(25, 4))}
        data = {"system-information": [{"os-version": [{"data": "25.4R1.13-EVO"}]}]}
        reply = etree.Element("rpc-reply")
        reply.text = json.dumps(data)
        self.get_connection.return_value.__enter__.return_value = device
        with patch.object(device, "_rpc_reply", return_value=reply) as rpc_reply:
            result = await self.call_formatted_tool(
                router_name="router1",
                command="show system information",
                format="json",
            )
        self.assertFalse(result.isError)
        self.assertEqual(json.loads(result.content[0].text), data)
        (rpc,) = rpc_reply.call_args.args
        self.assertEqual(rpc.get("format"), "json")

    async def test_returns_json_when_pyez_returns_output_element(self):
        self.device.execute.return_value = etree.fromstring(
            b'<output>{"host-name": "router1"}</output>'
        )
        result = await self.call_formatted_tool(
            router_name="router1", command="show version", format="json"
        )
        self.assertFalse(result.isError)
        self.assertEqual(json.loads(result.content[0].text), {"host-name": "router1"})

    async def test_rejects_non_json_device_responses(self):
        for response in (
            etree.fromstring(b"<output>syntax error</output>"),
            etree.fromstring(b"<software-information/>"),
            True,
        ):
            with self.subTest(response=response):
                self.device.execute.return_value = response
                result = await self.call_formatted_tool(
                    router_name="router1", command="show version", format="json"
                )
                self.assertTrue(result.isError)
                self.assertIn("JSON", result.content[0].text)

    async def test_rejects_mismatched_suffix_and_invalid_format(self):
        for arguments in (
            {"command": "show version | display json"},
            {"command": "show version | display xml", "format": "json"},
            {"command": "show version", "format": "csv"},
        ):
            with self.subTest(arguments=arguments):
                result = await self.call_formatted_tool(
                    router_name="router1", **arguments
                )
                self.assertTrue(result.isError)
        self.get_connection.assert_not_called()

    async def test_blocked_command_and_unsupported_pipe_do_not_connect(self):
        for command in (
            "request system reboot | display xml",
            "show version | match Junos",
            "  ",
        ):
            with self.subTest(command=command):
                result = await self.call_formatted_tool(
                    router_name="router1", command=command
                )
                self.assertTrue(result.isError)
        self.get_connection.assert_not_called()

    async def test_stripped_command_is_also_checked_against_blocklist(self):
        check_blocklist = jmcp.check_command_blocklist
        with tempfile.TemporaryDirectory() as tmpdir:
            block_file = Path(tmpdir) / "block.cmd"
            block_file.write_text("show version$\n", encoding="utf-8")
            with patch.object(
                jmcp,
                "check_command_blocklist",
                side_effect=lambda command: check_blocklist(command, str(block_file)),
            ):
                result = await self.call_formatted_tool(
                    router_name="router1", command="show version | display xml"
                )
        self.assertTrue(result.isError)
        self.assertIn("Blocked command", result.content[0].text)
        self.get_connection.assert_not_called()

    async def test_stripped_json_command_is_checked_against_blocklist(self):
        check_blocklist = jmcp.check_command_blocklist
        with tempfile.TemporaryDirectory() as tmpdir:
            block_file = Path(tmpdir) / "block.cmd"
            block_file.write_text("show version$\n", encoding="utf-8")
            with patch.object(
                jmcp,
                "check_command_blocklist",
                side_effect=lambda command: check_blocklist(command, str(block_file)),
            ):
                result = await self.call_formatted_tool(
                    router_name="router1",
                    command="show version | display json",
                    format="json",
                )
        self.assertTrue(result.isError)
        self.assertIn("Blocked command", result.content[0].text)
        self.get_connection.assert_not_called()

    async def test_unknown_router_and_empty_device_response_are_errors(self):
        result = await self.call_formatted_tool(
            router_name="missing", command="show version"
        )
        self.assertTrue(result.isError)
        self.get_connection.assert_not_called()

        self.device.execute.return_value = True
        result = await self.call_formatted_tool(
            router_name="router1", command="show version"
        )
        self.assertTrue(result.isError)
        self.assertIn("no XML response", result.content[0].text)

    async def test_rpc_failure_is_reported_as_tool_error(self):
        self.device.execute.side_effect = RuntimeError("device unavailable")
        result = await self.call_formatted_tool(
            router_name="router1", command="show version"
        )
        self.assertTrue(result.isError)
        self.assertIn("device unavailable", result.content[0].text)


if __name__ == "__main__":
    unittest.main()
