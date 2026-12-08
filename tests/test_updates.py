import hashlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
import zipfile

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
import server
import updates


class UpdateTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        (self.home / "updates.json").write_text('{"repository":"team/project"}')
        self.tag = "v99.0.0"
        self.url = f"https://github.com/team/project/releases/download/{self.tag}/{updates.ASSET}"

    def package(self, extra=None, version="99.0.0"):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("pingcode-workflow-mcp/AGENTS.md", "# Workflow")
            archive.writestr("pingcode-workflow-mcp/README.md", "workflow")
            archive.writestr("pingcode-workflow-mcp/VERSION", version)
            for name in ("server.py", "workflow.py", "hooks.py", "updates.py", "install_hooks.py", "permissions.py"):
                archive.writestr("pingcode-workflow-mcp/scripts/" + name, "# test module")
            if extra:
                archive.writestr(extra, "unexpected")
        return buffer.getvalue()

    def release(self, data, digest=None):
        checksum = digest or hashlib.sha256(data).hexdigest()
        return json.dumps({"tag_name": self.tag, "assets": [
            {"name": updates.ASSET, "browser_download_url": self.url, "digest": "sha256:" + checksum}
        ]}).encode()

    def test_session_start_downloads_and_manual_check_reuses_artifact(self):
        data = self.package()
        with (patch.object(updates, "default_home", return_value=self.home),
              patch.object(updates, "fetch", side_effect=[self.release(data), data, self.release(data)]) as fetch):
            result = server.session_update(str(self.home), "first-session")
            self.assertEqual(result["status"], "downloaded")
            self.assertEqual(Path(result["package"]).read_bytes(), data)
            self.assertEqual(server.session_update(str(self.home), "first-session"), result)
            self.assertEqual(updates.check_updates(self.home)["status"], "already_downloaded")
            self.assertEqual(fetch.call_count, 3)

    def test_rejects_checksum_path_and_version_errors_without_staging(self):
        for data, checksum in ((self.package(), "0" * 64),
                               (self.package("pingcode-workflow-mcp/../outside"), None),
                               (self.package(version="99.1.0"), None)):
            with self.subTest(checksum=checksum):
                with patch.object(updates, "fetch", side_effect=[self.release(data, checksum), data]):
                    result = updates.check_updates(self.home)
                self.assertEqual(result["status"], "error")
                self.assertEqual(list(self.home.rglob(updates.ASSET)), [])

    def test_rate_limit_is_reported_and_does_not_touch_package_cache(self):
        error = HTTPError("https://api.github.com", 403, "rate limited", {}, None)
        with patch.object(updates, "fetch", side_effect=error):
            result = updates.check_updates(self.home)
        self.assertEqual(result["status"], "error")
        self.assertIn("403", result["error"])
        self.assertFalse((self.home / "downloads").exists())
