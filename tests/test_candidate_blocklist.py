#!/usr/bin/env python3
"""Unit tests for the candidate-side block.cfg check.

The pre-check on the submitted text only understands one `set` statement per
line, so a blocked change expressed as text/xml, under `edit`, via an
apply-group, or on a combined `set ... class ... authentication ...` line
passes it (reported externally against v1.1.1). After the load the handlers
read the device's committed and candidate databases as
`| display inheritance | display set`, diff them, and check the resulting
statements, so the form of the submission no longer matters.

The device replies mirror an MX240 running Junos 23.4R2: a <configuration-set>
element whose text holds one set statement per line, with groups expanded.
"""

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import jmcp
from jnpr.junos.exception import RpcError, RpcTimeoutError
from tests.test_device_data import (
    COMMITTED_SET_CONFIG,
    get_device,
    mock_candidate_config,
    set_config_reply,
)

FAKE_HASH = '"$6$fake$hash"'

# What the device's candidate looks like after each bypass form is loaded:
# (config_format, submitted text, inherited candidate view, candidate groups).
ROOT_PASSWORD_CANDIDATE = COMMITTED_SET_CONFIG.replace(
    'encrypted-password "$6$committed"', f"encrypted-password {FAKE_HASH}"
)
SUPERUSER_CANDIDATE = COMMITTED_SET_CONFIG + (
    "set system login user bob class super-user\n"
    f"set system login user bob authentication encrypted-password {FAKE_HASH}\n"
)
ROOT_TEXT = "system { root-authentication { encrypted-password " + FAKE_HASH + "; } }"
ROOT_XML = (
    "<configuration><system><root-authentication><encrypted-password>"
    "$6$fake$hash</encrypted-password></root-authentication></system>"
    "</configuration>"
)
ROOT_EDIT = "edit system\nset root-authentication encrypted-password " + FAKE_HASH
ROOT_GROUPS = (
    "set groups g system root-authentication encrypted-password "
    + FAKE_HASH
    + "\nset apply-groups g"
)
COMBINED_USER = (
    "set system login user bob class super-user authentication "
    "encrypted-password " + FAKE_HASH
)

BYPASS_FORMS = {
    "text": ("text", ROOT_TEXT, ROOT_PASSWORD_CANDIDATE, ""),
    "xml": ("xml", ROOT_XML, ROOT_PASSWORD_CANDIDATE, ""),
    "edit": ("set", ROOT_EDIT, ROOT_PASSWORD_CANDIDATE, ""),
    # Nothing overrides the group here, so the inherited view shows it.
    "groups": (
        "set",
        ROOT_GROUPS,
        ROOT_PASSWORD_CANDIDATE,
        f"set groups g system root-authentication encrypted-password {FAKE_HASH}\n",
    ),
    # A directly configured root-authentication overrides the group: the
    # inherited view is unchanged and only the group body gives it away.
    "groups-dormant": (
        "set",
        ROOT_GROUPS,
        COMMITTED_SET_CONFIG,
        f"set groups g system root-authentication encrypted-password {FAKE_HASH}\n",
    ),
    "combined-user-line": ("set", COMBINED_USER, SUPERUSER_CANDIDATE, ""),
}


def _make_context():
    ctx = MagicMock()
    ctx.info = AsyncMock()
    ctx.debug = AsyncMock()
    ctx.warning = AsyncMock()
    ctx.error = AsyncMock()
    return ctx


def _write_block_file(tmpdir, *patterns):
    block_file = Path(tmpdir) / "block.cfg"
    block_file.write_text("# test\n" + "".join(p + "\n" for p in patterns))
    return str(block_file)


class CandidateChangeLinesTests(unittest.TestCase):
    def test_added_and_removed_statements(self):
        # A deactivated statement shows as its `set` line plus a `deactivate`
        # line in `display set` output; activating it drops the latter.
        dev = mock_candidate_config(
            MagicMock(),
            committed=(
                "set system host-name old\n"
                "set system services telnet\n"
                "set system services ftp\n"
                "deactivate system services ftp\n"
            ),
            candidate=("set system host-name new\n" "set system services ftp\n"),
        )
        self.assertEqual(
            jmcp._candidate_change_lines(dev),
            [
                "set system host-name new",
                "delete system host-name old",
                "delete system services telnet",
                "activate system services ftp",
            ],
        )

    def test_group_bodies_are_checked_with_prefix_stripped(self):
        dev = mock_candidate_config(
            MagicMock(),
            committed="set system host-name r1\n",
            candidate="set system host-name r1\n",
            committed_groups="set groups old system services telnet\n",
            candidate_groups=(
                "set groups g system root-authentication encrypted-password x\n"
                "set groups g interfaces <ge-*> mtu 9000\n"
            ),
        )
        self.assertEqual(
            jmcp._candidate_change_lines(dev),
            [
                "set system root-authentication encrypted-password x",
                "set interfaces <ge-*> mtu 9000",
                "delete system services telnet",
            ],
        )

    def test_applying_an_existing_group_shows_in_inherited_view(self):
        # The group body is unchanged; only `apply-groups` was added, so the
        # inherited diff is what reveals the statement taking effect.
        groups = "set groups g system root-authentication encrypted-password x\n"
        dev = mock_candidate_config(
            MagicMock(),
            committed="set system host-name r1\n",
            candidate=(
                "set system host-name r1\n"
                "set system root-authentication encrypted-password x\n"
            ),
            committed_groups=groups,
            candidate_groups=groups,
        )
        self.assertEqual(
            jmcp._candidate_change_lines(dev),
            ["set system root-authentication encrypted-password x"],
        )

    def test_normalizes_whitespace_and_skips_comments(self):
        dev = mock_candidate_config(
            MagicMock(),
            committed="",
            candidate="## comment\n  set   system  host-name   foo  \n\n",
        )
        self.assertEqual(
            jmcp._candidate_change_lines(dev), ["set system host-name foo"]
        )

    def test_unexpected_reply_raises(self):
        dev = MagicMock()
        dev.rpc.get_config.return_value = True
        with self.assertRaises(ValueError):
            jmcp._candidate_change_lines(dev)

    def test_nested_configuration_set_element_is_found(self):
        from lxml import etree

        def _reply(filter_xml=None, options=None, **kwargs):
            wrapper = etree.Element("rpc-reply")
            text = (
                "set system host-name foo\n"
                if options["database"] == "candidate"
                else ""
            )
            wrapper.append(set_config_reply(text))
            return wrapper

        dev = MagicMock()
        dev.rpc.get_config.side_effect = _reply
        self.assertEqual(
            jmcp._candidate_change_lines(dev), ["set system host-name foo"]
        )


class CheckCandidateBlocklistTests(unittest.TestCase):
    def test_blocks_resolved_statement_whatever_the_submitted_form(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            block_file = _write_block_file(
                tmpdir,
                "set system root-authentication",
                "set system login user ([^ ]+) authentication",
            )
            for name, (_fmt, submitted, candidate, groups) in BYPASS_FORMS.items():
                with self.subTest(form=name):
                    # The text pre-check misses every one of these forms...
                    pre_blocked, _ = jmcp.check_config_blocklist(
                        submitted, block_file=block_file
                    )
                    self.assertFalse(pre_blocked, name)
                    # ...and the candidate check catches them all.
                    dev = mock_candidate_config(
                        MagicMock(), candidate=candidate, candidate_groups=groups
                    )
                    blocked, message = jmcp.check_candidate_blocklist(
                        dev, block_file=block_file
                    )
                    self.assertTrue(blocked, name)
                    self.assertIn("Blocked configuration rejected", message)
                    self.assertIn("resulting candidate change", message)

    def test_allows_benign_change(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            block_file = _write_block_file(tmpdir, "set system root-authentication")
            dev = mock_candidate_config(MagicMock())
            self.assertEqual(
                jmcp.check_candidate_blocklist(dev, block_file=block_file),
                (False, None),
            )

    def test_unchanged_blocked_statement_is_not_a_change(self):
        # The committed config already holds root-authentication; keeping it
        # must not block an unrelated change.
        with tempfile.TemporaryDirectory() as tmpdir:
            block_file = _write_block_file(tmpdir, "set system root-authentication")
            dev = mock_candidate_config(
                MagicMock(),
                committed=COMMITTED_SET_CONFIG,
                candidate=COMMITTED_SET_CONFIG + "set system services netconf ssh\n",
            )
            blocked, _ = jmcp.check_candidate_blocklist(dev, block_file=block_file)
            self.assertFalse(blocked)

    def test_blocks_removal_when_pattern_names_delete(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            block_file = _write_block_file(tmpdir, "delete system root-authentication")
            dev = mock_candidate_config(
                MagicMock(),
                committed=COMMITTED_SET_CONFIG,
                candidate=COMMITTED_SET_CONFIG.replace(
                    'set system root-authentication encrypted-password "$6$committed"\n',
                    "",
                ),
            )
            blocked, message = jmcp.check_candidate_blocklist(
                dev, block_file=block_file
            )
            self.assertTrue(blocked)
            self.assertIn("'delete system root-authentication", message)

    def test_no_patterns_skips_device_query(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            block_file = _write_block_file(tmpdir)
            dev = MagicMock()
            self.assertEqual(
                jmcp.check_candidate_blocklist(dev, block_file=block_file),
                (False, None),
            )
            dev.rpc.get_config.assert_not_called()

    def test_missing_block_file_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            dev = MagicMock()
            blocked, message = jmcp.check_candidate_blocklist(
                dev, block_file=str(Path(tmpdir) / "missing.cfg")
            )
            self.assertTrue(blocked)
            self.assertIn("not found", message)
            dev.rpc.get_config.assert_not_called()

    def test_unreadable_candidate_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            block_file = _write_block_file(tmpdir, "set system root-authentication")
            dev = MagicMock()
            dev.rpc.get_config.side_effect = RpcError(rsp=None)
            blocked, message = jmcp.check_candidate_blocklist(
                dev, block_file=block_file
            )
            self.assertTrue(blocked)
            self.assertIn("Refusing to commit", message)

    def test_rpc_timeout_propagates(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            block_file = _write_block_file(tmpdir, "set system root-authentication")
            dev = MagicMock()
            dev.rpc.get_config.side_effect = RpcTimeoutError(dev, "get-config", 30)
            with self.assertRaises(RpcTimeoutError):
                jmcp.check_candidate_blocklist(dev, block_file=block_file)


class _DeviceTestCase(unittest.TestCase):
    """Handlers against a mocked device, using the repo's real block.cfg."""

    def setUp(self):
        self._orig_devices = jmcp.devices.copy()
        jmcp.devices = {"router1": get_device("router1")}
        jmcp.connection_pool.close_all(shutdown=False)

        device_patch = patch("jmcp.Device")
        config_patch = patch("jmcp.Config")
        mock_device_cls = device_patch.start()
        self.mock_config_cls = config_patch.start()
        self.addCleanup(device_patch.stop)
        self.addCleanup(config_patch.stop)

        self.device = MagicMock()
        self.device.connected = True
        self.device.rpc.get_commit_information.return_value = _no_pending_commit()
        mock_device_cls.return_value = self.device

        self.cu = MagicMock()
        self.cu.diff.return_value = "+ some change"
        self.cu.commit_check.return_value = True
        self.cu.__enter__.return_value = self.cu
        self.cu.__exit__.return_value = False
        self.mock_config_cls.return_value = self.cu

    def tearDown(self):
        jmcp.devices = self._orig_devices
        jmcp.connection_pool.close_all(shutdown=False)

    def assert_nothing_committed(self):
        self.cu.commit_check.assert_not_called()
        self.cu.commit.assert_not_called()
        self.cu.rollback.assert_called_once()


def _no_pending_commit():
    from lxml import etree

    return etree.XML(
        "<commit-information><commit-history><sequence-number>0"
        "</sequence-number></commit-history></commit-information>"
    )


class LoadAndCommitCandidateBlocklistTests(_DeviceTestCase):
    def _load(self, fmt, config_text, **overrides):
        args = {
            "router_name": "router1",
            "config_text": config_text,
            "config_format": fmt,
        }
        args.update(overrides)
        return asyncio.run(jmcp.handle_load_and_commit_config(args, _make_context()))

    def test_every_bypass_form_is_blocked_after_load(self):
        for name, (fmt, submitted, candidate, groups) in BYPASS_FORMS.items():
            with self.subTest(form=name):
                self.setUp()
                mock_candidate_config(
                    self.device, candidate=candidate, candidate_groups=groups
                )

                result = self._load(fmt, submitted)

                text = result[0].text
                self.assertIn("Blocked configuration rejected", text, name)
                self.assertIn("rolled back", text)
                self.assertTrue(jmcp._is_error_content(result))
                self.cu.load.assert_called_once()
                self.assert_nothing_committed()
                self.cu.unlock.assert_called_once()

    def test_dry_run_is_blocked_too(self):
        mock_candidate_config(self.device, candidate=ROOT_PASSWORD_CANDIDATE)
        fmt, submitted, _, _ = BYPASS_FORMS["text"]

        result = self._load(fmt, submitted, dry_run=True)

        self.assertIn("Blocked configuration rejected", result[0].text)
        self.assert_nothing_committed()

    def test_benign_change_still_commits(self):
        mock_candidate_config(self.device)

        result = self._load("set", "set system host-name foo")

        self.assertIn("successfully loaded and committed", result[0].text)
        self.cu.commit.assert_called_once()

    def test_unreadable_candidate_fails_closed(self):
        self.device.rpc.get_config.side_effect = RpcError(rsp=None)

        result = self._load("set", "set system host-name foo")

        self.assertIn("Refusing to commit", result[0].text)
        self.assert_nothing_committed()
        self.cu.unlock.assert_called_once()

    def test_candidate_fetch_timeout_evicts_session(self):
        self.device.rpc.get_config.side_effect = RpcTimeoutError(
            self.device, "get-config", 30
        )

        result = self._load("set", "set system host-name foo")

        self.assertIn("Failed to load/commit configuration", result[0].text)
        self.cu.commit.assert_not_called()
        self.device.close.assert_called()


class RenderAndApplyCandidateBlocklistTests(_DeviceTestCase):
    def _apply(self, template, fmt, **overrides):
        args = {
            "template_content": template,
            "vars_content": "a: 1",
            "router_name": "router1",
            "apply_config": True,
            "config_format": fmt,
        }
        args.update(overrides)
        return asyncio.run(
            jmcp.handle_render_and_apply_j2_template(args, _make_context())
        )

    def test_every_bypass_form_is_blocked_after_load(self):
        for name, (fmt, submitted, candidate, groups) in BYPASS_FORMS.items():
            with self.subTest(form=name):
                self.setUp()
                mock_candidate_config(
                    self.device, candidate=candidate, candidate_groups=groups
                )

                result = self._apply(submitted, fmt)

                text = result[0].text
                self.assertIn("❌ router1: Blocked configuration rejected", text, name)
                self.cu.load.assert_called_once()
                self.assert_nothing_committed()

    def test_dry_run_is_blocked_too(self):
        mock_candidate_config(self.device, candidate=ROOT_PASSWORD_CANDIDATE)
        fmt, submitted, _, _ = BYPASS_FORMS["xml"]

        result = self._apply(submitted, fmt, dry_run=True)

        self.assertIn("Blocked configuration rejected", result[0].text)
        self.assert_nothing_committed()

    def test_unreadable_candidate_fails_closed(self):
        self.device.rpc.get_config.side_effect = RpcError(rsp=None)

        result = self._apply("set system host-name foo", "set")

        self.assertIn("Refusing to commit", result[0].text)
        self.assert_nothing_committed()


if __name__ == "__main__":
    unittest.main()
