import hashlib
import io
import json
from pathlib import Path
import subprocess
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
        self.current = (Path(updates.__file__).resolve().parents[1] / "VERSION").read_text().strip()
        major, minor, patch_version = updates.version(self.current)
        self.next_version = f"{major}.{minor}.{patch_version + 1}"
        self.tag = "v" + self.next_version
        self.url = f"https://github.com/team/project/releases/download/{self.tag}/{updates.ASSET}"

    def package(self, extra=None, version=None, missing=None):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("pingcode-workflow-mcp/AGENTS.md", "# Workflow")
            archive.writestr("pingcode-workflow-mcp/README.md", "workflow")
            archive.writestr("pingcode-workflow-mcp/VERSION", version or self.next_version)
            for name in ("server.py", "workflow.py", "hooks.py", "updates.py", "install_hooks.py", "permissions.py"):
                archive.writestr("pingcode-workflow-mcp/scripts/" + name, "# test module")
            for name in ("docs/integration.md", "docs/permissions.md", "examples/binding.json"):
                if name != missing:
                    archive.writestr("pingcode-workflow-mcp/" + name, "fixture")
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
                               (self.package(version=self.current), None)):
            with self.subTest(checksum=checksum):
                with patch.object(updates, "fetch", side_effect=[self.release(data, checksum), data]):
                    result = updates.check_updates(self.home)
                self.assertEqual(result["status"], "error")
                self.assertEqual(list(self.home.rglob(updates.ASSET)), [])

    def test_rejects_package_without_installation_files(self):
        for missing in ("docs/integration.md", "docs/permissions.md", "examples/binding.json"):
            with self.subTest(missing=missing):
                data = self.package(missing=missing)
                with patch.object(updates, "fetch", side_effect=[self.release(data), data]):
                    result = updates.check_updates(self.home)
                self.assertEqual(result["status"], "error")
                self.assertIn(missing, result["error"])
                self.assertEqual(list(self.home.rglob(updates.ASSET)), [])

    def test_manual_check_replaces_stale_session_result(self):
        fail = {"status": "error"}
        success = {"status": "downloaded"}
        with patch.object(server, "check_updates", side_effect=[fail, success, success]) as check:
            self.assertEqual(server.session_update("codex", "stale-session"), fail)
            self.assertEqual(server.check_for_updates(), success)
            self.assertEqual(server.session_update("codex", "stale-session"), success)
            self.assertEqual(check.call_count, 2)
            self.assertEqual(server.session_update("codex", "new-session"), success)
            self.assertEqual(check.call_count, 3)

    def test_bootstrap_rechecks_when_another_process_is_downloading(self):
        busy = {"status": "in_progress"}
        ready = {"status": "already_downloaded"}
        with patch.object(server, "check_updates", side_effect=[busy, ready]) as check:
            self.assertEqual(server.session_update("codex", "concurrent-download"), busy)
            self.assertEqual(server.session_update("codex", "concurrent-download"), ready)
            self.assertEqual(server.session_update("codex", "concurrent-download"), ready)
            self.assertEqual(check.call_count, 2)

    def test_bootstrap_recovers_after_update_retry_window(self):
        failed = {"status": "error", "retry_after_seconds": 90, "retry_at": 1100}
        success = {"status": "up_to_date"}
        with (patch.object(server, "check_updates", side_effect=[failed, success]) as check,
              patch.object(server.time, "time", return_value=1000) as now):
            self.assertEqual(server.session_update("codex", "update-retry-window"), failed)
            now.return_value = 1099
            self.assertEqual(server.session_update("codex", "update-retry-window"), failed)
            self.assertEqual(check.call_count, 1)
            now.return_value = 1100
            self.assertEqual(server.session_update("codex", "update-retry-window"), success)
            self.assertEqual(check.call_count, 2)

    def test_rate_limit_is_reported_and_does_not_touch_package_cache(self):
        error = HTTPError("https://api.github.com", 403, "rate limited",
                          {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1796736000"}, None)
        with (patch.object(updates, "fetch", side_effect=error),
              patch.object(updates.shutil, "which", return_value=None)):
            result = updates.check_updates(self.home)
        self.assertEqual(result["status"], "error")
        self.assertIn("403", result["error"])
        self.assertEqual(result["retry_at"], 1796736000)
        self.assertFalse((self.home / "downloads").exists())

    def test_rate_limit_uses_github_login_for_metadata_and_verifies_asset(self):
        data = self.package()
        error = HTTPError("https://api.github.com", 403, "rate limited", {"X-RateLimit-Remaining": "0"}, None)
        completed = subprocess.CompletedProcess([], 0, stdout=self.release(data))
        with (patch.object(updates, "fetch", side_effect=[error, data]),
              patch.object(updates.shutil, "which", return_value="/usr/bin/gh"),
              patch.object(updates.subprocess, "run", return_value=completed)):
            result = updates.check_updates(self.home)
        self.assertEqual(result["status"], "downloaded")
        self.assertEqual(Path(result["package"]).read_bytes(), data)

    def test_rate_limit_with_retry_after_reports_wait_without_fallback(self):
        for status in (403, 429):
            with self.subTest(status=status):
                error = HTTPError("https://api.github.com", status, "rate limited",
                                  {"Retry-After": "60"}, None)
                with (patch.object(updates, "fetch", side_effect=error),
                      patch.object(updates, "github_metadata") as fallback):
                    result = updates.check_updates(self.home)
                fallback.assert_not_called()
                self.assertEqual(result["status"], "error")
                self.assertEqual(result.get("retry_after_seconds"), 60)

    def test_missing_release_asset_is_distinct_from_no_release(self):
        error = HTTPError(self.url, 404, "not found", {}, None)
        with patch.object(updates, "fetch", side_effect=error):
            self.assertEqual(updates.check_updates(self.home)["status"], "no_release")
        data = self.package()
        with patch.object(updates, "fetch", side_effect=[self.release(data), error]):
            result = updates.check_updates(self.home)
        self.assertEqual(result["status"], "error")
        self.assertIn("404", result["error"])
        self.assertFalse(list(self.home.rglob(updates.ASSET)))

    def test_metadata_timeout_uses_github_login(self):
        completed = subprocess.CompletedProcess([], 0, stdout=json.dumps({"tag_name": self.current}).encode())
        with (patch.object(updates, "fetch", side_effect=TimeoutError),
              patch.object(updates.shutil, "which", return_value="/usr/bin/gh"),
              patch.object(updates.subprocess, "run", return_value=completed)):
            result = updates.check_updates(self.home)
        self.assertEqual(result["status"], "up_to_date")
