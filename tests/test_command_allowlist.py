#!/usr/bin/env python3
"""Unit tests for the read-only operational command allowlist (allow.cmd)."""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import mcp.types as types

import jmcp
from jmcp import check_command_allowlist


class CommandAllowlistTests(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.allow_file = Path(self._tmpdir.name) / "allow.cmd"
        self.allow_file.write_text(
            "# comment\nshow\nping [0-9.]+ count [0-9]{1,2}\n", encoding="utf-8"
        )

    def check(self, command: str) -> tuple[bool, str | None]:
        return check_command_allowlist(command, allow_file=str(self.allow_file))

    def assertAllowed(self, command: str):
        rejected, message = self.check(command)
        self.assertFalse(rejected, f"{command!r} rejected: {message}")

    def assertRejected(self, command: str, reason: str):
        rejected, message = self.check(command)
        self.assertTrue(rejected, f"{command!r} was allowed")
        self.assertIn(reason, message)

    def test_allows_listed_prefix(self):
        self.assertAllowed("show interfaces terse")
        self.assertAllowed("  show   bgp summary ")

    def test_allows_regex_pattern(self):
        self.assertAllowed("ping 192.0.2.1 count 5")

    def test_rejects_regex_pattern_mismatch(self):
        self.assertRejected("ping 192.0.2.1 count 100000", "matches no pattern")
        self.assertRejected("ping 192.0.2.1 rapid", "matches no pattern")

    def test_rejects_unlisted_commands(self):
        for command in (
            "clear bgp neighbor all",
            "restart routing",
            "request system reboot",
            "file copy /config/juniper.conf.gz scp://host/",
            "start shell",
            "monitor traffic interface ge-0/0/0",
        ):
            with self.subTest(command=command):
                self.assertRejected(command, "matches no pattern")

    def test_rejects_abbreviations(self):
        for command in ("sh interfaces", "s version", "SHOW version"):
            with self.subTest(command=command):
                self.assertRejected(command, "full keywords")

    def test_rejects_keyword_with_extra_suffix(self):
        self.assertRejected("showx version", "matches no pattern")

    def test_end_marker_requires_exact_command(self):
        self.allow_file.write_text(
            "show version $\nping [0-9.]+ count [1-9] $\n", encoding="utf-8"
        )
        self.assertAllowed("show version")
        self.assertAllowed("show version | display xml")
        self.assertAllowed("ping 192.0.2.1 count 5")
        self.assertRejected("show version detail", "matches no pattern")
        self.assertRejected("show", "matches no pattern")
        self.assertRejected("show interfaces", "matches no pattern")
        self.assertRejected(
            "ping 192.0.2.1 count 5 rapid size 65000", "matches no pattern"
        )

    def test_dollar_inside_regex_token_is_not_end_marker(self):
        self.allow_file.write_text("show [a-z]+$\n", encoding="utf-8")
        self.assertAllowed("show version detail")

    def test_allows_read_only_pipe_stages(self):
        self.assertAllowed("show configuration | display set")
        self.assertAllowed("show configuration | display inheritance | display set")
        self.assertAllowed("show configuration | compare rollback 1")

    def test_rejects_text_filter_pipe_stages(self):
        """Junos ignores these over NETCONF, so they would return everything."""
        for stage in (
            "match ge-",
            "except ge-",
            "count",
            "find ge-",
            "last 50",
            "trim 5",
            "resolve",
            "no-more",
        ):
            with self.subTest(stage=stage):
                self.assertRejected(f"show interfaces | {stage}", "ignored by")

    def test_allows_pipe_inside_quotes(self):
        self.assertAllowed('show interfaces terse "ge-|xe-"')
        self.assertRejected('show interfaces terse | match "ge-|xe-"', "match")

    def test_rejects_file_writing_pipe_stages(self):
        for stage in ("save /var/tmp/x", "tee /var/tmp/x", "append /var/tmp/x"):
            with self.subTest(stage=stage):
                self.assertRejected(f"show configuration | {stage}", "is not allowed")

    def test_rejects_unlisted_and_abbreviated_pipe_stages(self):
        for stage in ("refresh 1", "sa /var/tmp/x", "m ge-", ""):
            with self.subTest(stage=stage):
                self.assertRejected(f"show interfaces | {stage}", "is not allowed")

    def test_rejects_unbalanced_quote(self):
        self.assertRejected('show interfaces | match "ge-', "unbalanced")

    def test_rejects_empty_command(self):
        self.assertRejected("", "empty command")
        self.assertRejected("   ", "empty command")
        self.assertRejected("| match x", "empty command")

    def test_missing_allowlist_rejects_everything(self):
        rejected, message = check_command_allowlist(
            "show version", allow_file=str(Path(self._tmpdir.name) / "missing")
        )
        self.assertTrue(rejected)
        self.assertIn("not found", message)

    def test_empty_allowlist_rejects_everything(self):
        self.allow_file.write_text("# nothing allowed\n", encoding="utf-8")
        self.assertRejected("show version", "matches no pattern")

    def test_invalid_regex_rejects(self):
        self.allow_file.write_text("show (unclosed\n", encoding="utf-8")
        self.assertRejected("show version", "invalid regex")

    def test_shipped_allowlist(self):
        """The repository's allow.cmd permits show and nothing else."""
        self.assertFalse(check_command_allowlist("show version")[0])
        self.assertTrue(check_command_allowlist("ping 192.0.2.1")[0])
        self.assertTrue(check_command_allowlist("clear arp")[0])


async def call_tool(read_only: bool, name: str, arguments: dict):
    app = jmcp.create_mcp_server(read_only=read_only)
    handler = app.request_handlers[types.CallToolRequest]
    request = types.CallToolRequest(
        method="tools/call",
        params=types.CallToolRequestParams(name=name, arguments=arguments),
    )
    return (await handler(request)).root


class ReadOnlyDispatcherAllowlistTests(unittest.IsolatedAsyncioTestCase):
    CASES = (
        ("execute_junos_command", {"router_name": "r1"}),
        ("execute_junos_command_batch", {"router_names": ["r1", "r2"]}),
    )

    def test_command_tools_set(self):
        self.assertEqual(
            set(jmcp.READ_ONLY_COMMAND_TOOLS),
            {name for name, _ in self.CASES},
        )

    async def run_case(self, read_only: bool, name: str, arguments: dict):
        handler = mock.AsyncMock(
            return_value=[types.TextContent(type="text", text="ran")]
        )
        with mock.patch.dict(jmcp.TOOL_HANDLERS, {name: handler}):
            result = await call_tool(read_only, name, arguments)
        return handler, result.content[0].text

    async def test_read_only_rejects_unlisted_command(self):
        for name, arguments in self.CASES:
            with self.subTest(tool=name):
                handler, text = await self.run_case(
                    True, name, {**arguments, "command": "clear bgp neighbor all"}
                )
                handler.assert_not_awaited()
                self.assertIn("read-only mode", text)

    async def test_read_only_rejects_save_pipe(self):
        for name, arguments in self.CASES:
            with self.subTest(tool=name):
                handler, text = await self.run_case(
                    True,
                    name,
                    {**arguments, "command": "show configuration | save /var/tmp/x"},
                )
                handler.assert_not_awaited()
                self.assertIn("is not allowed", text)

    async def test_read_only_allows_listed_command(self):
        for name, arguments in self.CASES:
            with self.subTest(tool=name):
                handler, text = await self.run_case(
                    True, name, {**arguments, "command": "show version"}
                )
                handler.assert_awaited_once()
                self.assertEqual(text, "ran")

    async def test_default_mode_skips_allowlist(self):
        for name, arguments in self.CASES:
            with self.subTest(tool=name):
                handler, text = await self.run_case(
                    False, name, {**arguments, "command": "clear arp"}
                )
                handler.assert_awaited_once()
                self.assertEqual(text, "ran")


if __name__ == "__main__":
    unittest.main()
