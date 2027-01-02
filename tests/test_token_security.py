import json
import os
import secrets
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import jmcp
import jmcp_token_manager


class TokenFileSecurityTests(unittest.TestCase):
    def test_save_tokens_creates_owner_only_file_under_common_umask(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            token_file = Path(tmpdir) / ".tokens"
            previous_umask = os.umask(0o022)
            try:
                with patch.object(jmcp_token_manager, "TOKENS_FILE", str(token_file)):
                    jmcp_token_manager.save_tokens({"test": {"token": "dummy"}})
            finally:
                os.umask(previous_umask)

            self.assertEqual(stat.S_IMODE(token_file.stat().st_mode), 0o600)

    def test_default_token_file_is_independent_of_working_directory(self):
        expected_path = Path(jmcp_token_manager.__file__).resolve().with_name(".tokens")

        self.assertEqual(jmcp_token_manager.TOKENS_FILE, expected_path)

    def test_validation_uses_explicit_path_and_constant_time_comparison(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            token_file = Path(tmpdir) / ".tokens"
            token_file.write_text(
                json.dumps({"test": {"token": "jmcp_expected"}}), encoding="utf-8"
            )
            other_directory = Path(tmpdir) / "other"
            other_directory.mkdir()
            original_cwd = Path.cwd()
            try:
                os.chdir(other_directory)
                with patch(
                    "jmcp.secrets.compare_digest", wraps=secrets.compare_digest
                ) as compare_digest:
                    valid = jmcp.validate_token_from_file(
                        "jmcp_expected", token_file=token_file
                    )
            finally:
                os.chdir(original_cwd)

            self.assertTrue(valid)
            compare_digest.assert_called_once_with(b"jmcp_expected", b"jmcp_expected")

    def test_validation_rejects_non_ascii_token_without_error(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            token_file = Path(tmpdir) / ".tokens"
            token_file.write_text(
                json.dumps({"test": {"token": "jmcp_expected"}}), encoding="utf-8"
            )

            self.assertFalse(
                jmcp.validate_token_from_file("jmcp_é", token_file=token_file)
            )

    def test_token_manager_uses_constant_time_comparison(self):
        with (
            patch.object(
                jmcp_token_manager,
                "load_tokens",
                return_value={"test": {"token": "jmcp_expected"}},
            ),
            patch(
                "jmcp_token_manager.secrets.compare_digest",
                wraps=secrets.compare_digest,
            ) as compare_digest,
        ):
            valid = jmcp_token_manager.validate_token("jmcp_expected")

        self.assertTrue(valid)
        compare_digest.assert_called_once_with(b"jmcp_expected", b"jmcp_expected")

    def test_save_tokens_repairs_existing_permissive_file(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            token_file = Path(tmpdir) / ".tokens"
            token_file.write_text("{}", encoding="utf-8")
            token_file.chmod(0o644)

            with patch.object(jmcp_token_manager, "TOKENS_FILE", str(token_file)):
                jmcp_token_manager.save_tokens({"test": {"token": "dummy"}})

            self.assertEqual(stat.S_IMODE(token_file.stat().st_mode), 0o600)


class TokenFileDataLossTests(unittest.TestCase):
    """Saving a token must not cost the tokens that are already in the file."""

    EXISTING = '{"a": {"token": "keep-me", "description": "a longer description"}}'

    def setUp(self):
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        self.token_file = Path(tmpdir.name) / ".tokens"
        self.token_file.write_text(self.EXISTING, encoding="utf-8")

        tokens_file = patch.object(jmcp_token_manager, "TOKENS_FILE", self.token_file)
        tokens_file.start()
        self.addCleanup(tokens_file.stop)

    def saved_tokens(self):
        return json.loads(self.token_file.read_text(encoding="utf-8"))

    def test_generate_refuses_a_file_that_is_not_valid_json(self):
        broken = {
            "stray comma": b'{"a": {"token": "keep-me"},}',
            "UTF-16": self.EXISTING.encode("utf-16"),
        }
        for name, content in broken.items():
            with self.subTest(name):
                self.token_file.write_bytes(content)

                with self.assertRaisesRegex(ValueError, "not valid JSON"):
                    jmcp_token_manager.generate_token_command("b")

                self.assertEqual(self.token_file.read_bytes(), content)

    def test_validation_rejects_tokens_when_the_file_is_not_valid_json(self):
        self.token_file.write_text('{"a": {"token": "keep-me"},}', encoding="utf-8")

        self.assertFalse(jmcp_token_manager.validate_token("keep-me"))

    def test_empty_file_has_no_tokens(self):
        self.token_file.write_text("\n", encoding="utf-8")

        self.assertEqual(jmcp_token_manager.load_tokens(), {})

    def test_failed_save_keeps_the_existing_tokens(self):
        with patch.object(os, "fchmod", create=True, side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                jmcp_token_manager.save_tokens({"b": {"token": "new"}})

        self.assertEqual(self.token_file.read_text(encoding="utf-8"), self.EXISTING)

    def test_save_works_without_fchmod(self):
        if hasattr(os, "fchmod"):
            self.addCleanup(setattr, os, "fchmod", os.fchmod)
            del os.fchmod

        jmcp_token_manager.save_tokens({"b": {"token": "new"}})

        self.assertEqual(self.saved_tokens(), {"b": {"token": "new"}})

    def test_save_keeps_the_same_file_for_containers_that_mount_it(self):
        inode = self.token_file.stat().st_ino

        jmcp_token_manager.save_tokens({})

        self.assertEqual(self.token_file.stat().st_ino, inode)
        self.assertEqual(self.saved_tokens(), {})


if __name__ == "__main__":
    unittest.main()
