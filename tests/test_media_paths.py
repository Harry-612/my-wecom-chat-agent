from __future__ import annotations

import unittest
from pathlib import Path

from agent.media_paths import relocate_media_path, relocate_media_records
from agent.netdisk_auth import resolve_credential_path


class RelocateMediaPathTests(unittest.TestCase):
    def test_finds_file_in_local_media_folder(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            media = Path(tmp) / "media"
            media.mkdir()
            (media / "14_133_0.pdf").write_bytes(b"%PDF-1.4 test")
            resolved = relocate_media_path(r"D:\ds\data\media\14_133_0.pdf", media)
            self.assertTrue(resolved.endswith("14_133_0.pdf"))
            self.assertTrue(Path(resolved).exists())

    def test_missing_file_returns_empty_string(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            resolved = relocate_media_path(r"D:\ds\data\media\nope.pdf", Path(tmp) / "media")
            self.assertEqual(resolved, "")

    def test_empty_input(self) -> None:
        self.assertEqual(relocate_media_path("", "/tmp"), "")

    def test_records_keep_original_path(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            media = Path(tmp) / "media"
            media.mkdir()
            (media / "a_1.jpg").write_bytes(b"x")
            records = [{"file_path": r"D:\ds\data\media\a_1.jpg"}, {"file_path": r"D:\ds\data\media\gone.jpg"}]
            resolved = relocate_media_records(records, media)
            self.assertEqual(resolved, 1)
            self.assertTrue(records[0]["file_path"].endswith("a_1.jpg"))
            self.assertEqual(records[0]["original_file_path"], r"D:\ds\data\media\a_1.jpg")
            self.assertEqual(records[1]["file_path"], "")


class ResolveCredentialPathTests(unittest.TestCase):
    def test_local_dpapi_file_wins_over_portable_bundle(self) -> None:
        import os
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            config = home / "config"
            config.mkdir()
            (config / "credentials.local.json").write_text(
                '{"netdisk": {"credential_path": "config/netdisk.credentials.enc"}}',
                encoding="utf-8",
            )
            (config / "netdisk.credentials.enc").write_text("{}", encoding="utf-8")
            (config / "netdisk.credentials.portable.json").write_text("{}", encoding="utf-8")
            old_home = os.environ.get("AGENT_HOME")
            old_env = os.environ.pop("NETDISK_CREDENTIALS", None)
            os.environ["AGENT_HOME"] = str(home)
            try:
                resolved = resolve_credential_path()
                # The machine-bound file must win, otherwise every run would
                # ask for the portable passphrase again.
                self.assertEqual(resolved.name, "netdisk.credentials.enc")
            finally:
                if old_home is None:
                    os.environ.pop("AGENT_HOME", None)
                else:
                    os.environ["AGENT_HOME"] = old_home
                if old_env is not None:
                    os.environ["NETDISK_CREDENTIALS"] = old_env

    def test_portable_bundle_used_when_no_local_file(self) -> None:
        import os
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            config = home / "config"
            config.mkdir()
            (config / "netdisk.credentials.portable.json").write_text("{}", encoding="utf-8")
            old_home = os.environ.get("AGENT_HOME")
            old_env = os.environ.pop("NETDISK_CREDENTIALS", None)
            os.environ["AGENT_HOME"] = str(home)
            try:
                resolved = resolve_credential_path()
                self.assertEqual(resolved.name, "netdisk.credentials.portable.json")
            finally:
                if old_home is None:
                    os.environ.pop("AGENT_HOME", None)
                else:
                    os.environ["AGENT_HOME"] = old_home
                if old_env is not None:
                    os.environ["NETDISK_CREDENTIALS"] = old_env


if __name__ == "__main__":
    unittest.main()
