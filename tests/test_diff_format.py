#!/usr/bin/env python3
"""Unit tests for the diff_format argument of load_and_commit_config.

The XML fixture mirrors the reply of a vSRX running Junos 20.4R3.8 to
<get-configuration compare="rollback" rollback="0" format="xml"/> with an
uncommitted candidate.
"""

import asyncio
import unittest
from unittest.mock import patch

import jmcp
from lxml import etree
from tests.test_commit_confirmed import (
    DIFF,
    _DeviceTestCase,
    _load_args,
    _make_context,
)
from tests.test_device_data import COMMITTED_SET_CONFIG, mock_candidate_config

XML_DIFF = """
<configuration>
  <protocols>
    <bgp>
      <group insert="after" key="[ name='EBGP' ]" operation="create">
        <name>PROBE</name>
        <type>external</type>
        <neighbor inactive="inactive">
          <name>192.0.2.99</name>
          <peer-as>65099</peer-as>
        </neighbor>
      </group>
    </bgp>
  </protocols>
</configuration>
"""

# What a device that ignores format="xml" for a comparison answers with.
TEXT_REPLY = """
<configuration-information>
  <configuration-output>
[edit protocols bgp]
+    group PROBE { }
  </configuration-output>
</configuration-information>
"""


class ParseDiffFormatTests(unittest.TestCase):
    def test_default_is_text(self):
        self.assertEqual(jmcp._parse_diff_format(None), "text")

    def test_accepts_known_formats_in_any_case(self):
        self.assertEqual(jmcp._parse_diff_format("xml"), "xml")
        self.assertEqual(jmcp._parse_diff_format("XML"), "xml")
        self.assertEqual(jmcp._parse_diff_format("text"), "text")

    def test_rejects_anything_else(self):
        for bad in ("set", "json", "", 1, True, ["xml"]):
            with self.assertRaises(ValueError):
                jmcp._parse_diff_format(bad)


class DiffFormatTests(_DeviceTestCase):
    def setUp(self):
        super().setUp()
        self.device.rpc.get_configuration.return_value = etree.XML(XML_DIFF.strip())

    def _call(self, **overrides):
        return asyncio.run(
            jmcp.handle_load_and_commit_config(_load_args(**overrides), _make_context())
        )

    def _run(self, **overrides):
        return self._call(**overrides)[0].text

    def test_text_is_the_default_and_asks_for_no_xml(self):
        text = self._run(dry_run=True)
        self.assertIn(DIFF, text)
        self.device.rpc.get_configuration.assert_not_called()

    def test_dry_run_returns_the_xml_diff(self):
        text = self._run(dry_run=True, diff_format="xml")
        self.assertIn("Dry run: commit check passed on router1", text)
        changes = text.split("Changes:\n", 1)[1]
        root = etree.XML(changes)
        self.assertEqual(root.tag, "configuration")
        self.assertEqual(root.find("protocols/bgp/group").get("operation"), "create")
        self.assertNotIn(DIFF, text)
        self.device.rpc.get_configuration.assert_called_once_with(
            {"compare": "rollback", "rollback": "0", "format": "xml"}
        )
        self.cu.commit.assert_not_called()
        self.cu.rollback.assert_called_once()

    def test_commit_returns_the_xml_diff_read_before_the_commit(self):
        order = []
        self.device.rpc.get_configuration.side_effect = lambda *a, **k: (
            order.append("diff") or etree.XML(XML_DIFF.strip())
        )
        self.cu.commit.side_effect = lambda *a, **k: order.append("commit")
        text = self._run(diff_format="xml", confirm_timeout_mins=5)
        self.assertIn("successfully loaded and committed", text)
        self.assertEqual(order, ["diff", "commit"])

    def test_commit_result_ends_in_parseable_xml(self):
        for confirm in (None, 5):
            with self.subTest(confirm_timeout_mins=confirm):
                text = self._run(diff_format="xml", confirm_timeout_mins=confirm)
                before, changes = text.split("Changes:\n", 1)
                root = etree.XML(changes)
                self.assertEqual(
                    root.find("protocols/bgp/group").get("operation"), "create"
                )
                self.assertIn("successfully loaded and committed", before)
                self.assertEqual("pending confirmation" in before, confirm is not None)

    def test_text_commit_keeps_the_note_after_the_changes(self):
        text = self._run(confirm_timeout_mins=5)
        changes = text.split("Changes:\n", 1)[1]
        self.assertTrue(changes.startswith(DIFF))
        self.assertIn("pending confirmation", changes)

    def test_xml_diff_is_read_between_the_blocklist_and_commit_checks(self):
        order = []

        def _step(name, result):
            return lambda *a, **k: order.append(name) or result

        self.cu.diff.side_effect = _step("text diff", DIFF)
        self.device.rpc.get_configuration.side_effect = _step(
            "xml diff", etree.XML(XML_DIFF.strip())
        )
        self.cu.commit_check.side_effect = _step("commit check", True)
        with patch(
            "jmcp.check_candidate_blocklist",
            side_effect=_step("blocklist check", (False, None)),
        ):
            self._run(dry_run=True, diff_format="xml")
        self.assertEqual(
            order, ["text diff", "blocklist check", "xml diff", "commit check"]
        )

    def test_blocked_candidate_is_refused_without_reading_the_xml_diff(self):
        mock_candidate_config(
            self.device,
            candidate=COMMITTED_SET_CONFIG.replace("$6$committed", "$6$fake$hash"),
        )
        # Would replace the blocklist message if it were read first.
        self.device.rpc.get_configuration.side_effect = RuntimeError("rpc failed")
        text = self._run(diff_format="xml")
        self.assertIn("resulting candidate change", text)
        self.assertIn("Nothing was committed", text)
        self.assertNotIn("could not read the XML diff", text)
        self.device.rpc.get_configuration.assert_not_called()
        self.cu.commit_check.assert_not_called()
        self.cu.commit.assert_not_called()
        self.cu.rollback.assert_called_once()

    def test_no_changes_does_not_ask_for_the_xml_diff(self):
        self.cu.diff.return_value = None
        text = self._run(diff_format="xml")
        self.assertEqual(text, "No configuration changes detected")
        self.device.rpc.get_configuration.assert_not_called()

    def test_device_without_an_xml_diff_commits_nothing(self):
        self.device.rpc.get_configuration.return_value = etree.XML(TEXT_REPLY.strip())
        result = self._call(diff_format="xml")
        self.assertIn("could not read the XML diff", result[0].text)
        self.assertTrue(jmcp._is_error_content(result))
        self.cu.commit_check.assert_not_called()
        self.cu.commit.assert_not_called()
        self.cu.rollback.assert_called_once()
        self.cu.unlock.assert_called_once()

    def test_rpc_error_on_the_xml_diff_commits_nothing(self):
        self.device.rpc.get_configuration.side_effect = RuntimeError("rpc failed")
        text = self._run(diff_format="xml")
        self.assertIn("could not read the XML diff (rpc failed)", text)
        self.cu.commit.assert_not_called()
        self.cu.rollback.assert_called_once()

    def test_invalid_diff_format_never_touches_device(self):
        result = self._call(diff_format="set")
        self.assertIn("diff_format must be one of text, xml", result[0].text)
        self.assertTrue(jmcp._is_error_content(result))
        self.mock_config_cls.assert_not_called()

    def test_schema_declares_diff_format(self):
        server = jmcp.create_mcp_server()
        handler = server.request_handlers[jmcp.types.ListToolsRequest]
        reply = asyncio.run(handler(jmcp.types.ListToolsRequest(method="tools/list")))
        tool = next(t for t in reply.root.tools if t.name == "load_and_commit_config")
        prop = tool.inputSchema["properties"]["diff_format"]
        self.assertEqual(prop["enum"], ["text", "xml"])
        self.assertEqual(prop["default"], "text")


if __name__ == "__main__":
    unittest.main()
