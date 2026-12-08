"""Download a verified GitHub release into the local update cache."""
import argparse
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import tempfile
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import build_opener, HTTPRedirectHandler, Request
import zipfile

from workflow import atomic_json, default_home


ASSET = "pingcode-workflow-mcp.zip"
DEFAULT_REPOSITORY = "Keye3Tuido/pingcode-workflow-mcp"
LIMIT = 16 * 1024 * 1024
DOWNLOAD_HOSTS = {"github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com"}


class GitHubRedirect(HTTPRedirectHandler):
    def __init__(self, allowed):
        self.allowed = allowed

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urlsplit(newurl)
        if (target.scheme != "https" or target.hostname not in self.allowed
                or target.username or target.password or target.port not in (None, 443)):
            raise ValueError("发布下载被重定向到非预期地址。")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch(url, allowed, limit):
    request = Request(url, headers={"User-Agent": "pingcode-workflow-mcp", "Accept": "application/vnd.github+json"})
    with build_opener(GitHubRedirect(allowed)).open(request, timeout=4) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError("发布包或发布元数据超过允许大小。")
    return data


def release_metadata(repository):
    endpoint = f"repos/{repository}/releases/latest"
    try:
        return json.loads(fetch(f"https://api.github.com/{endpoint}", {"api.github.com"}, 1024 * 1024))
    except HTTPError as error:
        if (error.code != 403 or error.headers.get("X-RateLimit-Remaining") != "0"
                or error.headers.get("Retry-After")):
            raise
        fallback = github_metadata(endpoint)
        if fallback is None:
            raise
        return fallback
    except (URLError, TimeoutError):
        fallback = github_metadata(endpoint)
        if fallback is None:
            raise
        return fallback


def github_metadata(endpoint):
    github_cli = shutil.which("gh")
    if github_cli is None:
        return None
    try:
        result = subprocess.run([github_cli, "api", "--hostname", "github.com", endpoint],
                                capture_output=True, timeout=8, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0 or len(result.stdout) > 1024 * 1024:
        return None
    return json.loads(result.stdout)


def version(value):
    match = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", value or "")
    if not match:
        raise ValueError("版本需要 X.Y.Z 格式。")
    return tuple(map(int, match.groups()))


def verify(data, tag, checksum):
    if hashlib.sha256(data).hexdigest() != checksum:
        raise ValueError("发布包 SHA-256 校验失败。")
    with zipfile.ZipFile(io.BytesIO(data)) as bundle:
        entries = bundle.infolist()
        names = set()
        if len(entries) > 512 or sum(entry.file_size for entry in entries) > 2 * LIMIT:
            raise ValueError("发布包解压大小超过限制。")
        for entry in entries:
            path = PurePosixPath(entry.filename)
            mode = stat.S_IFMT(entry.external_attr >> 16)
            if (not path.parts or path.parts[0] != "pingcode-workflow-mcp" or ".." in path.parts
                    or "\\" in entry.filename or path in names
                    or mode not in {0, stat.S_IFREG, stat.S_IFDIR}):
                raise ValueError("发布包含无效路径或文件类型。")
            names.add(path)
        for required in ("AGENTS.md", "README.md", "VERSION", "scripts/server.py", "scripts/hooks.py",
                         "scripts/workflow.py", "scripts/updates.py", "scripts/install_hooks.py",
                         "scripts/permissions.py", "docs/integration.md", "docs/permissions.md",
                         "examples/binding.json"):
            try:
                entry = bundle.getinfo("pingcode-workflow-mcp/" + required)
            except KeyError:
                raise ValueError(f"发布包缺少必需文件 {required}。") from None
            if entry.is_dir() or stat.S_IFMT(entry.external_attr >> 16) == stat.S_IFDIR:
                raise ValueError(f"发布包中的 {required} 应为文件。")
        if version(bundle.read("pingcode-workflow-mcp/VERSION").decode().strip()) != version(tag):
            raise ValueError("发布包内版本和发布标签不一致。")
        if bundle.testzip() is not None:
            raise ValueError("发布包文件校验失败。")


def check_updates(home=None):
    home = Path(home) if home else default_home()
    source = Path(__file__).resolve().parent
    current_path = source / "VERSION" if (source / "VERSION").is_file() else source.parent / "VERSION"
    current = None
    tag = None
    config_path = home / "updates.json"
    try:
        current = current_path.read_text().strip()
        configured = json.loads(config_path.read_text()) if config_path.is_file() else {}
        repository = configured.get("repository", DEFAULT_REPOSITORY)
        if repository is None:
            return {"status": "disabled", "current_version": current}
        if not re.fullmatch(r"[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+", repository):
            raise ValueError("更新源应填写 GitHub 的 owner/repository。")
        release = release_metadata(repository)
        tag = release["tag_name"]
        if version(tag) <= version(current):
            return {"status": "up_to_date", "current_version": current, "latest_version": tag}
        asset = next((item for item in release["assets"] if item.get("name") == ASSET), {})
        expected = f"https://github.com/{repository}/releases/download/{quote(tag, safe='')}/{ASSET}"
        checksum = asset.get("digest", "")
        if asset.get("browser_download_url") != expected or not re.fullmatch(r"sha256:[a-f0-9]{64}", checksum or ""):
            raise ValueError("发布缺少可信下载地址或资产 SHA-256。")
        directory = home / "downloads" / tag
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        package = directory / ASSET
        with (directory / ".download.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            cached = package.is_file() and package.stat().st_size <= LIMIT
            if cached:
                data = package.read_bytes()
                cached = hashlib.sha256(data).hexdigest() == checksum[7:]
            if not cached:
                data = fetch(expected, DOWNLOAD_HOSTS, LIMIT)
            verify(data, tag, checksum[7:])
            if not cached:
                with tempfile.NamedTemporaryFile(dir=directory, delete=False) as part:
                    temporary = Path(part.name)
                    try:
                        part.write(data)
                        part.flush()
                        os.fsync(part.fileno())
                        temporary.replace(package)
                    finally:
                        temporary.unlink(missing_ok=True)
            return {"status": "already_downloaded" if cached else "downloaded", "current_version": current,
                    "latest_version": tag, "package": str(package), "sha256": checksum}
    except BlockingIOError:
        return {"status": "in_progress", "current_version": current}
    except HTTPError as error:
        if error.code == 404 and tag is None:
            return {"status": "no_release", "current_version": current}
        if error.code == 404:
            return {"status": "error", "current_version": current, "latest_version": tag,
                    "error": "已找到新版，但发布包下载返回 HTTP 404。"}
        retry = error.headers.get("Retry-After", "")
        if error.code == 429 or (error.code == 403 and (retry or error.headers.get("X-RateLimit-Remaining") == "0")):
            reset = error.headers.get("X-RateLimit-Reset", "")
            return {"status": "error", "current_version": current,
                    "error": f"GitHub HTTP {error.code}，更新检查达到请求上限。可使用已登录的 gh 或稍后重试。",
                    **({"retry_after_seconds": int(retry)} if retry.isdecimal() else {}),
                    **({"retry_at": int(reset)} if reset.isdecimal() else {})}
        return {"status": "error", "current_version": current, "error": f"GitHub HTTP {error.code}。"}
    except (URLError, TimeoutError):
        return {"status": "error", "current_version": current, "error": "更新源连接失败或超时。"}
    except (KeyError, TypeError, ValueError, OSError, zipfile.BadZipFile) as error:
        detail = str(error) if type(error) is ValueError else type(error).__name__
        return {"status": "error", "current_version": current, "error": detail}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["check", "configure"])
    parser.add_argument("repository", nargs="?")
    args = parser.parse_args()
    if args.action == "configure":
        if not args.repository or not re.fullmatch(r"[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+", args.repository):
            parser.error("configure 需要 GitHub 的 owner/repository")
        home = default_home()
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
        atomic_json(home / "updates.json", {"repository": args.repository})
        result = {"status": "configured", "repository": args.repository}
    else:
        if args.repository:
            parser.error("请先用 configure 设置更新源")
        result = check_updates()
    print(json.dumps(result, ensure_ascii=False))
    return int(result["status"] == "error")


if __name__ == "__main__":
    raise SystemExit(main())
