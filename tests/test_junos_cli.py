#!/usr/bin/env python3
"""Unit tests for CLI helper functions used in Junos command testing."""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import mcp.types as types
from jnpr.junos import Device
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


class JunosCommandFormatTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        app = jmcp.create_mcp_server()
        self.call = app.request_handlers[types.CallToolRequest]
        self.device = MagicMock()
        devices_patch = patch.dict(
            jmcp.devices, {"router1": {}, "router2": {}}, clear=True
        )
        devices_patch.start()
        self.addCleanup(devices_patch.stop)
        pool_patch = patch.object(jmcp.connection_pool, "get_connection")
        self.get_connection = pool_patch.start()
        self.addCleanup(pool_patch.stop)
        self.get_connection.return_value.__enter__.return_value = self.device
        info_patch = patch.object(jmcp.Context, "info", new_callable=AsyncMock)
        info_patch.start()
        self.addCleanup(info_patch.stop)

    async def call_tool(self, name, **arguments):
        request = types.CallToolRequest(
            method="tools/call",
            params=types.CallToolRequestParams(name=name, arguments=arguments),
        )
        return (await self.call(request)).root

    async def test_default_text_preserves_command_and_timeout(self):
        self.device.cli.return_value = "Junos: 25.4\n"
        result = await self.call_tool(
            "execute_junos_command",
            router_name="router1",
            command="show version | match Junos",
            timeout=42,
        )
        self.assertEqual(result.content[0].text, "Junos: 25.4\n")
        self.get_connection.assert_called_once_with("router1", 42)
        self.device.cli.assert_called_once_with(
            "show version | match Junos", format="text", warning=False
        )

    async def test_xml_and_json_single_router(self):
        for output_format, response in (
            (
                "xml",
                etree.fromstring(
                    b"<system-information><host-name>router1</host-name></system-information>"
                ),
            ),
            ("json", {"system-information": [{"host-name": [{"data": "router1"}]}]}),
        ):
            with self.subTest(format=output_format):
                self.device.cli.return_value = response
                result = await self.call_tool(
                    "execute_junos_command",
                    router_name="router1",
                    command="show system information",
                    format=output_format,
                )
                self.assertFalse(result.isError)
                if output_format == "xml":
                    root = etree.fromstring(result.content[0].text.encode())
                    self.assertEqual(root.findtext("host-name"), "router1")
                else:
                    self.assertEqual(json.loads(result.content[0].text), response)
                self.device.cli.assert_called_with(
                    "show system information", format=output_format, warning=False
                )

    async def test_real_pyez_cli_xml_and_json(self):
        device = Device(host="router1", gather_facts=False)
        device._connected = True
        device.facts = {"version_info": SimpleNamespace(major=(25, 4))}
        self.get_connection.return_value.__enter__.return_value = device
        data = {"system-information": [{"os-version": [{"data": "25.4"}]}]}
        xml_reply = etree.fromstring(
            b"<rpc-reply><system-information><os-version>25.4</os-version></system-information></rpc-reply>"
        )
        json_reply = etree.Element("rpc-reply")
        json_reply.text = json.dumps(data)
        for output_format, reply in (("xml", xml_reply), ("json", json_reply)):
            with self.subTest(format=output_format):
                with patch.object(
                    device, "_rpc_reply", return_value=reply
                ) as rpc_reply:
                    result = await self.call_tool(
                        "execute_junos_command",
                        router_name="router1",
                        command="show system information",
                        format=output_format,
                    )
                self.assertFalse(result.isError)
                (rpc,) = rpc_reply.call_args.args
                self.assertEqual(rpc.text, "show system information")
                if output_format == "xml":
                    self.assertEqual(
                        etree.fromstring(result.content[0].text.encode()).findtext(
                            "os-version"
                        ),
                        "25.4",
                    )
                    self.assertNotIn("format", rpc.attrib)
                else:
                    self.assertEqual(json.loads(result.content[0].text), data)
                    self.assertEqual(rpc.get("format"), "json")

    async def test_xml_preserves_multiple_response_elements(self):
        reply = etree.fromstring(
            b"<rpc-reply><system-information>first</system-information>"
            b"<system-information>second</system-information></rpc-reply>"
        )
        self.device.cli.return_value = reply[0]
        result = await self.call_tool(
            "execute_junos_command",
            router_name="router1",
            command="show version",
            format="xml",
        )
        root = etree.fromstring(result.content[0].text.encode())
        self.assertEqual([item.text for item in root], ["first", "second"])

    async def test_batch_formats_and_default(self):
        for output_format, response in (
            (None, "Junos: 25.4\n"),
            (
                "xml",
                etree.fromstring(
                    b"<system-information><host-name>router1</host-name></system-information>"
                ),
            ),
            ("json", {"host-name": "router1"}),
        ):
            with self.subTest(format=output_format):
                self.device.cli.reset_mock()
                self.device.cli.return_value = response
                arguments = {
                    "router_names": ["router1", "router2"],
                    "command": "show system information",
                    "timeout": 42,
                }
                if output_format is not None:
                    arguments["format"] = output_format
                result = await self.call_tool(
                    "execute_junos_command_batch", **arguments
                )
                payload = json.loads(result.content[0].text)
                self.assertEqual(payload["summary"]["successful"], 2)
                for item in payload["results"]:
                    if output_format == "xml":
                        self.assertEqual(
                            etree.fromstring(item["output"].encode()).findtext(
                                "host-name"
                            ),
                            "router1",
                        )
                    elif output_format == "json":
                        self.assertEqual(json.loads(item["output"]), response)
                    else:
                        self.assertEqual(item["output"], response)
                self.assertEqual(self.device.cli.call_count, 2)
                self.device.cli.assert_called_with(
                    "show system information",
                    format=output_format or "text",
                    warning=False,
                )

    async def test_guardrails_and_invalid_format_prevent_execution(self):
        for tool, arguments in (
            (
                "execute_junos_command",
                {
                    "router_name": "router1",
                    "command": "request system reboot",
                    "format": "json",
                },
            ),
            (
                "execute_junos_command_batch",
                {
                    "router_names": ["router1"],
                    "command": "request system reboot",
                    "format": "xml",
                },
            ),
            (
                "execute_junos_command",
                {"router_name": "router1", "command": "show version", "format": "csv"},
            ),
            (
                "execute_junos_command_batch",
                {
                    "router_names": ["router1"],
                    "command": "show version",
                    "format": "csv",
                },
            ),
        ):
            with self.subTest(tool=tool, arguments=arguments):
                result = await self.call_tool(tool, **arguments)
                self.assertTrue(
                    result.isError or "Blocked command" in result.content[0].text
                )
        self.get_connection.assert_not_called()

    async def test_unexpected_structured_response_reports_failure(self):
        self.device.cli.return_value = "unstructured output"
        for output_format in ("xml", "json"):
            with self.subTest(format=output_format):
                single = await self.call_tool(
                    "execute_junos_command",
                    router_name="router1",
                    command="show version",
                    format=output_format,
                )
                self.assertTrue(single.isError)
                self.assertIn("Error: Device did not return", single.content[0].text)
                batch = await self.call_tool(
                    "execute_junos_command_batch",
                    router_names=["router1"],
                    command="show version",
                    format=output_format,
                )
                payload = json.loads(batch.content[0].text)
                self.assertEqual(payload["results"][0]["status"], "failed")
                self.assertIn(
                    "Error: Device did not return", payload["results"][0]["output"]
                )


if __name__ == "__main__":
    unittest.main()
