#!/usr/bin/env python3
"""Session context and confirmed writes over the official PingCode CLI."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit


class WorkflowError(Exception):
    pass


class PingCodeHTTPError(WorkflowError):
    def __init__(self, status, code=None, message=None, request_id=None):
        self.status = status
        self.code = code
        self.api_message = message
        self.request_id = request_id
        hint = {
            400: "请核对请求字段及服务端诊断。",
            401: "请用 authorization_guide 核对令牌授权并重新登录。",
            403: "请核对令牌权限和当前账号在目标项目或空间的角色。不要改用 CLI 或网页重试同一写入。",
        }.get(status, "请核对对象及权限。")
        super().__init__(f"PingCode CLI 调用失败，HTTP {status}。{hint}")

    @classmethod
    def from_stderr(cls, stderr):
        match = re.search(r"(?:HTTP\s+|status[ =:]+)([45]\d\d)\b", stderr, re.I)
        if not match:
            return None
        status = int(match[1])
        tail = stderr[match.end():].lstrip(": \t\r\n")
        payload = {}
        if tail.startswith("{"):
            try:
                parsed, _ = json.JSONDecoder().raw_decode(tail)
                payload = parsed if isinstance(parsed, dict) else {}
            except ValueError:
                pass
        code = payload.get("code")
        code = str(code) if isinstance(code, (str, int)) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", str(code)) else None
        request_id = payload.get("request_id") or payload.get("requestId")
        if not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", request_id):
            request_id = None
        message = payload.get("message")
        if isinstance(message, str):
            message = " ".join(message.split())
            if not message or re.search(r"authorization|bearer|token|password|secret|api[_ -]?key|cookie|https?://",
                                        message, re.I):
                message = None
            else:
                message = message[:500]
        else:
            message = None
        return cls(status, code, message, request_id)

    def diagnostics(self):
        values = {"api_code": self.code, "api_message": self.api_message, "request_id": self.request_id}
        return {"http_status": self.status, **{key: value for key, value in values.items() if value is not None}}


@dataclass(frozen=True)
class Resource:
    command: str
    update: str = ""
    create: str = ""
    parent: str = ""
    comment: str = ""
    read: str = "get"
    write: str = "update"


RESOURCES = {
    "project": Resource("pjm project"),
    "workitem": Resource(
        "pjm workitem", "title description state_id assignee_id priority_id release_ids",
        "project_id type_id title description parent_id", "project_id", "workitem"
    ),
    "sprint": Resource("pjm sprint", "name description status"),
    "release": Resource("pjm release", "name stage_id stage_operated_at"),
    "product": Resource("ship product"),
    "idea": Resource(
        "ship idea", "title description state_id", "product_id title description",
        "product_id", "idea"
    ),
    "ticket": Resource(
        "ship ticket", "title description state_id", "product_id type_id title description",
        "product_id", "ticket"
    ),
    "wiki-space": Resource("wiki space", create="name identifier scope_type visibility"),
    "wiki-page": Resource(
        "wiki page", "name", "space_id name parent_id content format_type", "space_id", "page"
    ),
    "wiki-content": Resource("wiki page", "content format_type", read="get-content", write="update-content"),
    "test-library": Resource("testhub library"),
    "testcase": Resource(
        "testhub testcase", "title description precondition steps",
        "library_id title description precondition steps", "library_id", "testcase"
    ),
    "testplan": Resource("testhub testplan"),
    "testrun": Resource("testhub testrun", "status_id remark", comment="testrun"),
}
ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,127}\Z")
TTL = 30 * 60
WATCH_LIMIT = 12
WATCH_READ_TIMEOUT = 12
CONTEXT_READ_TIMEOUT = 30
ATTACHMENT_READ_TIMEOUT = 60
# Verified PingCode system welcome page in Markdown with LF line endings.
WIKI_WELCOME_DIGEST = "ba7d1c2201ca0fee3974810c56bd0a94295185fbd59851d06460a8abe3c549e7"
LIST_FILTERS = {"workitem": "--project-id", "sprint": "--project-id", "release": "--project-id",
                "idea": "--product-id", "ticket": "--product-id", "wiki-page": "--space-id",
                "testcase": "--library-id", "testplan": "--library-id", "testrun": "--testplan-id"}
CREATE_REQUIRED = {"workitem": {"type_id", "title"}, "idea": {"title"},
                   "ticket": {"type_id", "title"}, "wiki-page": {"name"}, "testcase": {"title"}}
CREATE_PARENTS = {"workitem": "project", "idea": "product", "ticket": "product",
                  "wiki-page": "wiki-space", "testcase": "test-library"}
STATE_MODULES = {"workitem": ("pjm", "workitem", True),
                 "idea": ("ship", "idea", False), "ticket": ("ship", "ticket", False)}
NATIVE_HOSTS = {"codex", "claude-code"}
APPROVAL_VERSION = 4
HOOK_TTL = 30
CONFIRMATION = re.compile(r"确认 PingCode ([0-9a-f]{16}) ([0-9a-f]{12})")
CONTEXT_LIMIT = 24
CONTEXT_LINKS = {
    "workitem": {"project": "project", "sprint": "sprint", "parent": "workitem"},
    "idea": {"product": "product"}, "ticket": {"product": "product"},
    "wiki-content": {}, "wiki-page": {"space": "wiki-space", "parent": "wiki-page"},
    "release": {"project": "project"}, "sprint": {"project": "project"},
    "testcase": {"library": "test-library"}, "testplan": {"library": "test-library"},
    "testrun": {"testcase": "testcase", "testplan": "testplan", "library": "test-library"},
}
RELATION_KINDS = {
    "workitem": {"idea": "idea", "page": "wiki-page", "testcase": "testcase"},
    "idea": {"workitem": "workitem", "ticket": "ticket"},
    "ticket": {"idea": "idea"},
    "wiki-page": {"workitem": "workitem"},
    "testcase": {"workitem": "workitem"},
}


def valid_id(value):
    return isinstance(value, str) and ID.fullmatch(value) is not None


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def atomic_json(path, value):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as fd:
        try:
            fd.write(canonical(value))
            fd.flush()
            os.fsync(fd.fileno())
            os.replace(fd.name, path)
        finally:
            Path(fd.name).unlink(missing_ok=True)


def old_value(record, key):
    if key in record:
        return record[key]
    ref = record.get(key[:-3]) if key.endswith("_id") else None
    return ref.get("id") if isinstance(ref, dict) else None


def testcase_steps(steps):
    if not isinstance(steps, list):
        return steps
    normalized = []
    for step in steps:
        if isinstance(step, dict):
            step = {key: value for key, value in step.items()
                    if key not in {"group_id", "expected_value"} or value is not None}
        normalized.append(step)
    return normalized


def testcase_payload(data):
    for field in ("title", "description", "precondition"):
        if field in data and (not isinstance(data[field], str) or (field == "title" and not data[field].strip())):
            raise WorkflowError(f"测试用例 {field} 需要有效文本。")
    if "steps" not in data:
        return data
    steps = data["steps"]
    if not isinstance(steps, list):
        raise WorkflowError("测试用例 steps 必须是数组。")
    seen = set()
    groups = set()
    allowed_fields = {"step_id", "description", "expected_value", "is_group", "group_id"}
    for index, step in enumerate(steps):
        prefix = f"steps[{index}]"
        if not isinstance(step, dict):
            raise WorkflowError(f"测试用例 {prefix} 必须是对象。")
        for field in sorted(step.keys() - allowed_fields):
            raise WorkflowError(f"测试用例 {prefix}.{field} 是未开放的写入字段。")
        if "step_id" in step:
            step_id = step["step_id"]
            if not isinstance(step_id, str) or not step_id.strip() or step_id in seen:
                raise WorkflowError(f"测试用例 {prefix}.step_id 需要非空且唯一的字符串。")
            seen.add(step_id)
            if step.get("is_group") is True:
                groups.add(step_id)
        if "is_group" in step and type(step["is_group"]) is not bool:
            raise WorkflowError(f"测试用例 {prefix}.is_group 必须是布尔值。")
        if "description" in step and not isinstance(step["description"], str):
            raise WorkflowError(f"测试用例 {prefix}.description 必须是字符串。")
        if step.get("expected_value") is not None and not isinstance(step["expected_value"], str):
            raise WorkflowError(f"测试用例 {prefix}.expected_value 必须是字符串。")
    for index, step in enumerate(steps):
        group = step.get("group_id")
        if group is not None and (not isinstance(group, str) or group not in groups or step.get("is_group") is True):
            raise WorkflowError(f"测试用例 steps[{index}].group_id 必须指向本次步骤数组中的分组。")
    return {**data, "steps": testcase_steps(steps)}


def comparable_fields(kind, fields):
    if kind == "testcase" and "steps" in fields:
        return {**fields, "steps": testcase_steps(fields["steps"])}
    return fields


def bound_root(path, home):
    path = Path(path).resolve()
    return next((root for root in (path, *path.parents)
                 if (home / digest(str(root))[:24] / "binding.json").is_file()), None)


def git_root(path):
    path = Path(path).resolve()
    if not path.is_dir():
        return path
    try:
        result = subprocess.run(["git", "-C", str(path), "rev-parse", "--show-toplevel"],
                                capture_output=True, text=True, timeout=5)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return path
    return Path(result.stdout.rstrip("\n")).resolve() if result.returncode == 0 else path


def codex_transcript(path, session):
    rollout = re.compile(rf"rollout-(\d{{4}}-\d\d-\d\dT\d\d-\d\d-\d\d)-{session}"
                         r"(?:_[0-9a-fA-F-]{36})?\.jsonl")
    match = rollout.fullmatch(path.name)
    if match is None:
        return path if not path.name.startswith("rollout-") and path.stem.endswith(session) else None

    def belongs_to_session(candidate):
        try:
            with candidate.open("rb") as log:
                row = json.loads(log.readline(2 * 1024 * 1024))
        except (ValueError, OSError):
            return False
        if not isinstance(row, dict) or row.get("type") != "session_meta":
            return False
        meta = row.get("payload")
        return (isinstance(meta, dict) and meta.get("id") == session
                and meta.get("session_id", session) == session)

    if not belongs_to_session(path):
        return None
    # Codex stores rollouts under YYYY/MM/DD. A confirmation can outlive its original date directory.
    name_glob = f"rollout-*-{session}*.jsonl"
    date_parts = match[1].split("T")[0].split("-")
    if list(path.parent.parts[-3:]) == date_parts:
        candidates = path.parents[3].glob(f"*/*/*/{name_glob}")
    else:
        candidates = path.parent.glob(name_glob)

    latest, timestamp, ambiguous = path, match[1], False
    for candidate in candidates:
        segment = rollout.fullmatch(candidate.name)
        if segment is None or candidate == path:
            continue
        if segment[1] > timestamp:
            latest, timestamp, ambiguous = candidate, segment[1], False
        elif segment[1] == timestamp:
            ambiguous = True
    if ambiguous or (latest != path and not belongs_to_session(latest)):
        return None
    return latest


def latest_user_message(host, transcript, session):
    if not isinstance(transcript, str):
        return None
    path = Path(transcript)
    if not path.is_absolute() or not re.fullmatch(r"[0-9a-fA-F-]{36}", session):
        return None
    if host == "codex":
        path = codex_transcript(path, session)
        if path is None:
            return None
    elif not path.stem.endswith(session):
        return None
    with path.open("rb") as log:
        end = log.seek(0, 2)
        start = max(0, end - 2 * 1024 * 1024)
        log.seek(start)
        if start:
            log.readline()
        for line in reversed(log.read(end - log.tell()).splitlines()):
            try:
                row = json.loads(line)
            except ValueError:
                if host == "codex":
                    return None
                continue
            if not isinstance(row, dict):
                continue
            if host == "codex":
                message = row.get("payload", {})
                if (row.get("type") != "response_item" or not isinstance(message, dict)
                        or message.get("type") != "message" or message.get("role") != "user"):
                    continue
                text_type = "input_text"
            else:
                if (row.get("type") != "user" or row.get("isMeta") or row.get("isSidechain")
                        or row.get("isSynthetic") or row.get("sourceToolAssistantUUID")
                        or row.get("sessionId") != session):
                    continue
                message = row.get("message", {})
                if not isinstance(message, dict) or message.get("role") != "user":
                    continue
                text_type = "text"
            content = message.get("content")
            if host == "claude-code" and isinstance(content, str):
                return content.strip()
            if isinstance(content, list):
                if host == "claude-code" and content and all(
                    isinstance(part, dict) and part.get("type") == "tool_result" for part in content
                ):
                    continue
                if len(content) == 1 and isinstance(content[0], dict) and content[0].get("type") == text_type:
                    text = content[0].get("text")
                    return text.strip() if isinstance(text, str) else None
            return None
    return None


class Workflow:
    def __init__(self, root, home, host, session, *, unbound_read=False, project_approval=False):
        self.root = Path(root).resolve()
        self.home = Path(home).expanduser()
        self.host = host
        self.session = session
        self.unbound_read = unbound_read
        self.project_approval = project_approval
        self.project_dir = self.home / digest(str(self.root))[:24]
        self.state = self.project_dir / ("approvals.json" if project_approval else digest([host, session])[:24] + ".json")
        self.binding = self.project_dir / "binding.json"

    def project_review(self):
        return Workflow(self.root, self.home, "generic", None, project_approval=True)

    def batch_workflow(self, batch_id):
        review = self.project_review()
        with review.transaction(save=False) as state:
            return review if batch_id in state.get("batches", {}) else self

    @contextmanager
    def lock(self, name, blocking=True):
        self.project_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(self.project_dir / name, os.O_RDWR | os.O_CREAT, 0o600)
        with os.fdopen(fd, "w") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
            except BlockingIOError as error:
                raise WorkflowError("当前项目已有批次正在执行或回查。") from error
            yield

    @contextmanager
    def transaction(self, save=True):
        with self.lock("lock"):
            state = json.loads(self.state.read_text()) if self.state.exists() else {}
            yield state
            if save:
                atomic_json(self.state, state)

    def config(self):
        if not self.binding.is_file():
            raise WorkflowError("当前目录尚未绑定 PingCode。先按项目配置示例绑定。")
        return json.loads(self.binding.read_text())

    def bind(self, config):
        if not isinstance(config, dict) or not isinstance(config.get("base_url"), str):
            raise WorkflowError("项目绑定需要 JSON 对象和有效的 base_url。")
        url = urlsplit(config["base_url"])
        if (url.scheme != "https" or not url.hostname or url.username or url.password
                or url.query or url.fragment):
            raise WorkflowError("base_url 必须为 HTTPS API 地址，且不能含凭据、查询参数或片段。")
        for section in ("watch", "targets", "parents", "lists", "comments"):
            groups = config.get(section, {})
            if not isinstance(groups, dict) or any(
                key not in RESOURCES or not isinstance(values, list) or not all(map(valid_id, values))
                for key, values in groups.items()
            ):
                raise WorkflowError(f"{section} 必须按资源类型填写 ID 数组。")
        if set(config.get("lists", {})) - set(LIST_FILTERS):
            raise WorkflowError("lists 含没有父范围查询的资源类型。")
        if any(not RESOURCES[kind].comment for kind in config.get("comments", {})):
            raise WorkflowError("comments 含不支持评论的资源类型。")
        if sum(len(ids) for section in ("watch", "lists", "comments")
               for ids in config.get(section, {}).values()) > WATCH_LIMIT:
            raise WorkflowError(f"自动刷新最多跟踪 {WATCH_LIMIT} 个对象或范围。")
        if set(config) - {"base_url", "watch", "targets", "parents", "lists", "comments", "state_plans", "contexts"}:
            raise WorkflowError("配置含未知字段。")
        contexts = config.get("contexts", {})
        if not isinstance(contexts, dict) or any(
            not valid_id(name) or not isinstance(refs, dict) or not refs
            or any(kind not in RESOURCES or not isinstance(ids, list) or not all(map(valid_id, ids))
                   for kind, ids in refs.items())
            or not 1 <= sum(map(len, refs.values())) <= CONTEXT_LIMIT
            for name, refs in contexts.items()
        ):
            raise WorkflowError(f"contexts 中每组需要名称及 1 到 {CONTEXT_LIMIT} 个明确对象。")
        if not isinstance(config.get("state_plans", {}), dict) or not all(
            isinstance(key, str) and valid_id(value) for key, value in config.get("state_plans", {}).items()
        ):
            raise WorkflowError("state_plans 必须是项目与类型映射。")
        with self.lock("execution", blocking=False), self.lock("lock"):
            atomic_json(self.binding, config)
        return {"bound": str(self.root)}

    def pc(self, args, payload=None, timeout=12, base_url=None):
        executable = shutil.which("pc") or shutil.which("pc", path=os.defpath + ":/opt/homebrew/bin:/usr/local/bin")
        if not executable:
            raise WorkflowError("找不到 pc。请按官方 use-pingcode-cli 的鉴权资料安装。")
        command = [executable, *args, "--retries", "0"]
        selected_url = base_url if self.unbound_read else base_url or self.config()["base_url"]
        if selected_url:
            command += ["--base-url", selected_url]
        if payload is not None:
            command += ["--data", "@-"]
        try:
            result = subprocess.run(command, input=canonical(payload) if payload is not None else "",
                                    capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired as error:
            raise WorkflowError("PingCode 调用超时。") from error
        if result.returncode:
            if "No saved login" in result.stderr:
                raise WorkflowError("当前 API 地址尚未登录。请打开 MCP authorization_guide，按清单授权后在终端运行 pc login。")
            error = PingCodeHTTPError.from_stderr(result.stderr)
            if error:
                raise error
            raise WorkflowError("PingCode CLI 调用失败。请核对登录和权限，可调用 MCP authorization_guide 查看勾选清单。")
        if args[:3] in (["pjm", "workitem", "delete"], ["wiki", "space", "delete"]) and not result.stdout.strip():
            return None
        try:
            return json.loads(result.stdout)
        except ValueError as error:
            raise WorkflowError("PingCode CLI 未返回可验证的 JSON。") from error

    def read(self, kind, ident, timeout=12, content_format="markdown"):
        resource = RESOURCES.get(kind)
        if resource is None or not valid_id(ident):
            raise WorkflowError("请提供有效的资源类型和 ID。")
        args = [*resource.command.split(), resource.read, ident]
        if kind == "wiki-content":
            args += ["--format-type", content_format]
        record = self.pc(args, timeout=timeout)
        if kind == "testrun" and isinstance(record, dict) and "latest_executed_status" in record:
            return {**record, "status_id": old_value(record, "latest_executed_status_id")}
        return record

    def list(self, kind, parent, page=0, timeout=12):
        resource = RESOURCES.get(kind)
        if kind not in LIST_FILTERS or not valid_id(parent) or not isinstance(page, int) or page < 0:
            raise WorkflowError("此查询需要资源支持的父范围 ID 和非负页码。")
        return self.pc([*resource.command.split(), "list", LIST_FILTERS[kind], parent,
                        "--page-index", str(page), "--page-size", "25"], timeout=timeout)

    def list_projects(self, page=0, keywords=None):
        if page < 0 or (keywords is not None and not 1 <= len(keywords.strip()) <= 120):
            raise WorkflowError("项目查询需要非负页码，关键词需为 1 到 120 个字符。")
        command = ["pjm", "project", "list", "--include-archived",
                   "--page-index", str(page), "--page-size", "25"]
        if keywords is not None:
            command.append("--keywords=" + keywords.strip())
        return self.pc(command, timeout=CONTEXT_READ_TIMEOUT)

    def list_comments(self, kind, ident, page=0, timeout=12):
        resource = RESOURCES.get(kind)
        if not resource or not resource.comment or not valid_id(ident) or page < 0:
            raise WorkflowError("评论查询需要支持评论的资源类型、内部 ID 和非负页码。")
        return self.pc(["comments", "list", "--principal-type", resource.comment, "--principal-id", ident,
                        "--page-index", str(page), "--page-size", "25"], timeout=timeout)

    def read_attachments(self, kind, ident, page=0, attachment_id=None, comment_id=None):
        resource = RESOURCES.get(kind)
        if (not resource or not resource.comment or not valid_id(ident) or page < 0
                or any(value is not None and not valid_id(value) for value in (attachment_id, comment_id))):
            raise WorkflowError("请提供支持附件的资源类型、有效的内部 ID 和非负页码。")
        command = ["attachments", "get", attachment_id] if attachment_id else ["attachments", "list"]
        command += ["--principal-type", resource.comment, "--principal-id", ident]
        if comment_id:
            command += ["--comment-id", comment_id]
        if not attachment_id:
            command += ["--page-index", str(page), "--page-size", "25"]
        return self.pc(command, timeout=ATTACHMENT_READ_TIMEOUT)

    def latest_test_result(self, ident, current):
        if "remark" in current:
            return current
        result = self.pc(["testhub", "testrun", "histories", ident, "--page-index", "0", "--page-size", "100"])
        entries = result.get("values") if isinstance(result, dict) else None
        if not isinstance(entries, list):
            raise WorkflowError("无法确认测试执行的最近备注。")
        if not entries:
            return {**current, "remark": None}
        if any(not isinstance(entry, dict) or type(entry.get("executed_at")) not in (int, float)
               for entry in entries):
            raise WorkflowError("无法确认测试执行记录的时间。")
        newest = max(entry["executed_at"] for entry in entries)
        notes = [entry.get("remark") for entry in entries if entry["executed_at"] == newest
                 and old_value(entry, "executed_status_id") == old_value(current, "status_id")]
        if len(notes) != 1:
            raise WorkflowError("无法唯一确认该状态的最近执行备注。")
        return {**current, "remark": notes[0]}

    def context(self, name=None, refs=(), follow=True, relations=False):
        if self.unbound_read and name is not None:
            raise WorkflowError("命名对象组需要项目绑定。可以直接提供要查询的对象类型和 ID。")
        config = {} if self.unbound_read else self.config()
        configured = config.get("contexts", {})
        if name is None and not refs:
            return {"contexts": {key: list(group) for key, group in configured.items()}, "objects": []}
        if name is not None and name not in configured:
            raise WorkflowError("找不到此开发任务的 PingCode 对象组。")
        group = configured.get(name, {})
        requested = [(kind, ident) for kind, ids in group.items() for ident in ids]
        requested.extend((entry["kind"], entry["id"]) for entry in refs)
        if any(kind not in RESOURCES or not valid_id(ident) for kind, ident in requested):
            raise WorkflowError("上下文查询含无效资源或 ID。")
        requested = list(dict.fromkeys(requested))
        if len(requested) > CONTEXT_LIMIT:
            raise WorkflowError(f"每次上下文最多读取 {CONTEXT_LIMIT} 个对象。")

        def fetch(ref):
            kind, ident = ref
            try:
                record = self.read(kind, ident, timeout=CONTEXT_READ_TIMEOUT)
                if not isinstance(record, dict):
                    raise WorkflowError("PingCode 返回的对象格式不可用。")
                return record, None
            except WorkflowError as error:
                return {}, str(error)

        result = []
        seen = set(requested)
        omitted = set()
        with ThreadPoolExecutor(max_workers=6) as pool:
            frontier = []
            relation_jobs = []
            for ref, (record, error) in zip(requested, pool.map(fetch, requested)):
                result.append(self.context_item(ref, record, error))
                if not follow or error:
                    continue
                kind, ident = ref
                links = [(target, old_value(record, field + "_id"))
                         for field, target in CONTEXT_LINKS.get(kind, {}).items()]
                if kind == "workitem":
                    links.extend(("release", release) for release in release_ids(record))
                if kind == "wiki-page":
                    links.append(("wiki-content", record.get("id", ident)))
                if relations:
                    relation_jobs.extend((kind, record.get("id", ident), target, related_kind)
                                         for target, related_kind in RELATION_KINDS.get(kind, {}).items())
                for target in links:
                    if valid_id(target[1]) and target not in seen:
                        seen.add(target)
                        if len(requested) + len(frontier) < CONTEXT_LIMIT:
                            frontier.append(target)
                        else:
                            omitted.add(target)
            relation_errors = []
            if len(relation_jobs) > CONTEXT_LIMIT:
                relation_jobs = relation_jobs[:CONTEXT_LIMIT]
                relation_errors.append({"error": "关联查询达到 24 个范围上限。"})
            for job, (linked, error) in zip(relation_jobs, pool.map(self.read_relations, relation_jobs)):
                if error:
                    kind, ident, target, _ = job
                    relation_errors.append({"kind": kind, "id": ident, "target": target, "error": error})
                for target in linked:
                    if target not in seen:
                        seen.add(target)
                        if len(requested) + len(frontier) < CONTEXT_LIMIT:
                            frontier.append(target)
                        else:
                            omitted.add(target)
            for ref, (record, error) in zip(frontier, pool.map(fetch, frontier)):
                result.append(self.context_item(ref, record, error))
        if not self.unbound_read and digest(self.config()) != digest(config):
            raise WorkflowError("查询期间项目绑定已变化，请重新查询。")
        return {"context": name, "objects": result,
                "relation_errors": relation_errors,
                "omitted": [{"kind": kind, "id": ident} for kind, ident in sorted(omitted)]}

    def read_relations(self, job):
        kind, ident, target, related_kind = job
        try:
            result = self.pc(["relations", "list", "--principal-type", RESOURCES[kind].comment,
                              "--principal-id", ident, "--target-type", target, "--page-index", "0",
                              "--page-size", "25"], timeout=CONTEXT_READ_TIMEOUT)
            if not isinstance(result, dict) or not isinstance(result.get("values"), list):
                raise WorkflowError("关联列表格式无法识别。")
            links = []
            for relation in result["values"]:
                target_id = old_value(relation, "target_id") if isinstance(relation, dict) else None
                if valid_id(target_id):
                    links.append((related_kind, target_id))
            note = "关联仅加载首屏。" if len(result["values"]) >= 25 else None
            return links, note
        except WorkflowError as error:
            return [], str(error)

    @staticmethod
    def context_item(ref, record, error):
        kind, ident = ref
        item = {"kind": kind, "id": record.get("id") or ident, "requested_id": ident}
        if error:
            return {**item, "error": error}
        for field in ("identifier", "name", "title", "state", "status", "latest_executed_status", "stage",
                      "updated_at", "html_url"):
            if field in record:
                item[field] = record[field]
        for field in CONTEXT_LINKS.get(kind, {}):
            key = field + "_id"
            value = old_value(record, key)
            if valid_id(value):
                item[key] = value
        if kind == "workitem":
            releases = release_ids(record)
            if releases:
                item["release_ids"] = releases
        for field in ("description", "content"):
            if isinstance(record.get(field), str):
                item[field + "_excerpt"] = record[field][:600]
        return item

    def refresh(self, reuse=False):
        config = self.config()
        config_hash = digest(config)
        started = time.time_ns()
        if reuse:
            with self.transaction(save=False) as state:
                recent = state.get("last_refresh", {})
                if recent.get("config") == config_hash and 0 <= started - recent["time"] < 5_000_000_000:
                    result = recent["result"]
                    return {**result, "pending": self.pending_batches(state, config_hash), "cached": True}
        jobs = [("get", kind, ident) for kind, ids in config.get("watch", {}).items() for ident in ids]
        jobs += [("list", kind, ident) for kind, ids in config.get("lists", {}).items() for ident in ids]
        jobs += [("comments", kind, ident) for kind, ids in config.get("comments", {}).items() for ident in ids]
        readers = {"get": self.read, "list": self.list, "comments": self.list_comments}

        def fetch(job):
            action, kind, ident = job
            try:
                value = readers[action](kind, ident, timeout=WATCH_READ_TIMEOUT)
                return job, digest(value), None
            except WorkflowError as error:
                return job, None, str(error)

        with ThreadPoolExecutor(max_workers=6) as pool:
            fetched = list(pool.map(fetch, jobs))
        changes, errors = [], []
        with self.transaction() as state:
            if digest(self.config()) != config_hash:
                raise WorkflowError("刷新期间项目绑定已变化，请重新刷新。")
            snapshot_path = self.project_dir / "snapshot.json"
            snapshot = json.loads(snapshot_path.read_text()) if snapshot_path.exists() else {}
            shared = snapshot.get("values", {}) if snapshot.get("config") == config_hash else {}
            local = state.setdefault("snapshots", {})
            if state.get("snapshot_config") != config_hash:
                local.clear()
                state["snapshot_config"] = config_hash
            for job, version, error in fetched:
                key = "|".join(job)
                if error:
                    errors.append({"resource": key, "error": error})
                    continue
                seen = shared.get(key, {})
                previous = local.get(key, seen.get("version"))
                if seen.get("started", 0) > started:
                    version = seen["version"]
                else:
                    shared[key] = {"version": version, "started": started}
                if previous != version:
                    changes.append({"action": job[0], "kind": job[1], "id": job[2],
                                    "change": "new" if previous is None else "updated"})
                local[key] = version
            atomic_json(snapshot_path, {"config": config_hash, "values": shared})
            result = {"changes": changes, "errors": errors, "pending": self.pending_batches(state, config_hash),
                      "checked": len(jobs), "cached": False,
                      "watched": [{"action": action, "kind": kind, "id": ident} for action, kind, ident in jobs]}
            if not errors and state.get("last_refresh", {}).get("time", 0) <= started:
                state["last_refresh"] = {"config": config_hash, "time": time.time_ns(), "result": result}
            return result

    @staticmethod
    def pending_batches(state, config_hash):
        active = {"pending", "approved", "running", "checking", "sending", "unknown", "sent",
                  "partial", "interrupted"}
        batches = sorted(state.get("batches", {}).items(), key=lambda entry: entry[1].get("created_at", 0))
        pending = []
        for key, item in batches:
            status = Workflow.batch_state(item)
            if status not in active:
                continue
            if status in {"pending", "approved"} and (
                item["body"]["config"] != config_hash or item["body"].get("version") != APPROVAL_VERSION
                or item["body"]["expires"] < time.time()
            ):
                continue
            pending.append({"id": key, "status": status})
        return pending[-12:]

    def validate_transition(self, kind, current, desired, config):
        module, resource, supports_source_filter = STATE_MODULES[kind]
        parent = old_value(current, "project_id" if kind == "workitem" else "product_id")
        kind_id = old_value(current, "type_id") if kind != "idea" else "default"
        source = old_value(current, "state_id")
        plan = config.get("state_plans", {}).get(f"{kind}:{parent}:{kind_id}")
        if not (valid_id(plan) and valid_id(source) and valid_id(desired)):
            raise WorkflowError("先通过官方 CLI 核对并绑定此项目或产品及类型的状态方案。")
        if source == desired:
            return
        parent_flag = "--for-project-id" if kind == "workitem" else "--for-product-id"
        plans = [module, resource + "-state-plan", "list", parent_flag, parent]
        self.require_list_match(plans, lambda item: item.get("id") == plan and (
            kind != "workitem" or old_value(item, "workitem_type_id") == kind_id
        ), "此状态方案未出现在当前项目或产品的适用方案中。")
        command = [module, resource + "-state-plan", "list-flows", plan]
        if supports_source_filter:
            command += ["--from-state-id", source]
        self.require_list_match(command, lambda item: old_value(item, "from_state_id") == source
                                and old_value(item, "to_state_id") == desired,
                                "当前资源没有查到允许的目标状态流转。")

    def require_list_match(self, command, predicate, error):
        for page in range(10):
            response = self.pc([*command, "--page-index", str(page), "--page-size", "100"])
            values = response.get("values", []) if isinstance(response, dict) else []
            if any(isinstance(item, dict) and predicate(item) for item in values):
                return
            if len(values) < 100:
                break
        raise WorkflowError(error)

    def wiki_space_snapshot(self, ident):
        space = self.read("wiki-space", ident)
        owner = space.get("scope_id") if isinstance(space, dict) else None
        if (not valid_id(owner) or space.get("id") != ident or space.get("scope_type") != "user"
                or space.get("visibility") != "private" or space.get("is_deleted") or space.get("is_archived")):
            raise WorkflowError("只能清理可回读的个人私有空间。")
        members = space.get("members")
        if (not isinstance(members, list) or len(members) != 1 or not isinstance(members[0], dict)
                or members[0].get("type") != "user" or members[0].get("id") != owner):
            raise WorkflowError("只能清理仅属主可访问的个人空间。")
        listing = self.list("wiki-page", ident)
        pages = listing.get("values") if isinstance(listing, dict) else None
        if not isinstance(pages, list) or len(pages) > 1 or listing.get("total") != len(pages):
            raise WorkflowError("空间包含其他页面或页面列表无法核实，暂停清理。")
        snapshot = {key: space.get(key) for key in ("name", "identifier", "scope_type", "visibility", "description",
                                                    "created_at", "updated_at", "scope_id")}
        if pages:
            page = pages[0]
            if (not isinstance(page, dict) or not valid_id(page.get("id")) or page.get("name") not in {"主页", "Home"}
                    or "parent" not in page or page["parent"] is not None or page.get("created_at") is None
                    or page.get("created_at") != page.get("updated_at")):
                raise WorkflowError("空间含非默认首页或首页已有编辑，暂停清理。")
            content = self.read("wiki-content", page["id"])
            if (not isinstance(content, dict) or content.get("id") != page["id"]
                    or not isinstance(content.get("content"), str)):
                raise WorkflowError("无法核实首页正文，暂停清理。")
            markdown = content["content"]
            if digest(markdown.replace("\r\n", "\n")) != WIKI_WELCOME_DIGEST:
                raise WorkflowError("正文与已核实的默认首页正文不一致，暂停清理。")
            snapshot["homepage"] = {"id": page["id"], "name": page["name"],
                                    "updated_at": page["updated_at"], "content_digest": digest(markdown)}
        return snapshot

    def inspect(self, proposed, config):
        if not isinstance(proposed, dict) or set(proposed) - {"kind", "action", "id", "data"}:
            raise WorkflowError("变更只接受 kind、action、id 和 data。")
        kind, action = proposed.get("kind"), proposed.get("action")
        resource = RESOURCES.get(kind)
        data = proposed.get("data")
        ident = proposed.get("id")
        if kind == "wiki-space" and action == "delete":
            if data != {} or not valid_id(ident) or ident not in config.get("targets", {}).get(kind, []):
                raise WorkflowError("清理个人空间需要已绑定的内部 ID 和空 data。")
            return {"kind": kind, "action": action, "id": ident, "data": data,
                    "before": self.wiki_space_snapshot(ident)}
        if not resource or action not in {"create", "update", "comment"} or not isinstance(data, dict) or not data:
            raise WorkflowError("请选择受支持的资源和变更，并提供非空 data。")
        allowed = {"create": resource.create, "update": resource.update,
                   "comment": "content" if resource.comment else ""}[action]
        if not set(data) <= set(allowed.split()) or len(canonical(data).encode()) > 256_000:
            raise WorkflowError("请求包含未开放字段或数据超过 256 KB。")
        if kind == "testcase" and action in {"create", "update"}:
            data = testcase_payload(data)
        if kind == "wiki-space" and action == "create":
            name, identifier = data.get("name"), data.get("identifier")
            if (ident is not None or data.get("scope_type") != "user" or data.get("visibility") != "private"
                    or not isinstance(name, str) or not name.strip() or len(name) > 32
                    or not isinstance(identifier, str) or not re.fullmatch(r"[A-Z0-9_-]{1,15}", identifier)):
                raise WorkflowError("仅支持创建个人私有空间，请提供有效名称和标识。")
            return {"kind": kind, "action": action, "id": None, "data": data, "before": {}}
        if any(key.endswith("_id") and not valid_id(value) for key, value in data.items()):
            raise WorkflowError("变更字段需要有效的 PingCode ID。")
        if kind == "sprint" and "status" in data and data["status"] not in ("pending", "in_progress", "completed"):
            raise WorkflowError("请提供有效的迭代状态。")
        if kind == "release" and {"stage_id", "stage_operated_at"} & data.keys():
            if ("stage_id" not in data or type(data.get("stage_operated_at")) is not int
                    or data["stage_operated_at"] <= 0):
                raise WorkflowError("更新发布阶段需要同时提供阶段 ID 和正整数时间戳。")
        if kind == "testrun" and action == "update" and "status_id" not in data:
            raise WorkflowError("记录测试执行时需要同时指定结果状态 ID。")
        if kind == "wiki-page" and ("content" in data) != ("format_type" in data):
            raise WorkflowError("创建 Wiki 正文时必须同时提供 content 和 format_type。")
        format_type = data.get("format_type", "markdown")
        if kind == "wiki-content" or (kind == "wiki-page" and "content" in data):
            if "format_type" not in data or format_type not in ("text", "markdown", "html", "block"):
                raise WorkflowError("Wiki 正文需要有效的 format_type。")
            expected = list if format_type == "block" else str
            if not isinstance(data.get("content"), expected):
                raise WorkflowError("Wiki 正文与 format_type 不匹配。")
        if action == "create":
            if ident is not None or data.get(resource.parent) not in config.get("parents", {}).get(kind, []):
                raise WorkflowError("创建需要绑定的父范围，且 ID 应由 PingCode 分配。")
            before = {}
            if any(not isinstance(data.get(key), str) or not data[key].strip()
                   for key in CREATE_REQUIRED[kind]):
                raise WorkflowError("创建缺少必填字段。")
            scope_id = data[resource.parent]
            scope = self.read(CREATE_PARENTS[kind], scope_id)
            if not isinstance(scope, dict) or scope.get("id") != scope_id:
                raise WorkflowError("无法通过只读查询核实创建范围。")
            if kind == "ticket":
                self.require_list_match(["ship", "ticket-type", "list-for-product", "--product-id", scope_id],
                                        lambda entry: entry.get("id") == data["type_id"],
                                        "此产品没有对应的工单类型。")
            if kind in {"workitem", "wiki-page"} and data.get("parent_id"):
                parent = self.read(kind, data["parent_id"])
                if not isinstance(parent, dict) or old_value(parent, resource.parent) != data[resource.parent]:
                    raise WorkflowError("父对象不属于此次创建的项目或空间。")
        else:
            if not valid_id(ident) or ident not in config.get("targets", {}).get(kind, []):
                raise WorkflowError("请先绑定允许写入的资源 ID。")
            if action == "comment" and (not resource.comment or not isinstance(data.get("content"), str)
                                        or not data["content"].strip()):
                raise WorkflowError("此资源需要合法且非空的评论正文。")
            current = self.read(kind, ident, content_format=format_type)
            if not isinstance(current, dict):
                raise WorkflowError("无法确认 PingCode 当前对象。")
            if kind != "wiki-content":
                verified_id = current.get("id")
                if not valid_id(verified_id) or verified_id != ident:
                    raise WorkflowError("写入请使用经只读查询核实的 PingCode 内部 ID。")
            if kind == "testrun" and "remark" in data:
                current = self.latest_test_result(ident, current)
            before = ({key: old_value(current, key) for key in data} if action == "update" else {})
            if kind == "workitem" and "release_ids" in data:
                releases = data["release_ids"]
                if (not isinstance(releases, list) or len(releases) > 12
                        or not all(map(valid_id, releases)) or len(set(releases)) != len(releases)):
                    raise WorkflowError("发布关联需要最多 12 个彼此不同的发布 ID。")
                project = old_value(current, "project_id")
                if not valid_id(project):
                    raise WorkflowError("无法确认工作项所属项目。")
                before["release_ids"] = sorted(release_ids(current))
                data = {**data, "release_ids": sorted(releases)}
                with ThreadPoolExecutor(max_workers=6) as pool:
                    linked = pool.map(lambda release: self.read("release", release, timeout=4), releases)
                    if any(not isinstance(value, dict) or old_value(value, "project_id") != project
                           for value in linked):
                        raise WorkflowError("发布不属于该工作项的项目。")
            if kind == "release" and "stage_id" in data:
                project = old_value(current, "project_id")
                if not valid_id(project):
                    raise WorkflowError("无法确认发布所属项目。")
                self.require_list_match(["pjm", "release-stage", "list-for-project", "--project-id", project],
                                        lambda entry: entry.get("id") == data["stage_id"],
                                        "此项目没有对应的发布阶段。")
            if kind == "testrun" and "status_id" in data:
                library = old_value(current, "library_id")
                if not valid_id(library):
                    raise WorkflowError("无法确认执行用例所属测试库。")
                self.require_list_match(["testhub", "testrun-status", "list-for-library", "--library-id", library],
                                        lambda entry: entry.get("id") == data["status_id"],
                                        "此测试库没有对应的执行结果状态。")
            if kind == "wiki-content":
                if set(data) != {"content", "format_type"} or "content" not in current:
                    raise WorkflowError("Wiki 正文更新需要 content 和 format_type，并须读到当前正文。")
                before["format_type"] = format_type
            if "state_id" in data and kind in STATE_MODULES:
                self.validate_transition(kind, current, data["state_id"], config)
        if action == "update" and comparable_fields(kind, before) == data:
            return None
        return {"kind": kind, "action": action, "id": ident, "data": data, "before": before}

    def prepare(self, proposed, context=None):
        config = self.config()
        if context is not None and context not in config.get("contexts", {}):
            raise WorkflowError("找不到此开发任务的 PingCode 对象组。")
        requests = proposed if isinstance(proposed, list) else [proposed]
        if not 1 <= len(requests) <= 12:
            raise WorkflowError("每批次接受 1 到 12 个动作。")
        cleanup = any(isinstance(req, dict) and req.get("action") == "delete_created" for req in requests)
        if cleanup:
            create = requests[-2] if len(requests) >= 2 and isinstance(requests[-2], dict) else {}
            kind = create.get("kind")
            cleanup_request = {"kind": kind, "action": "delete_created", "data": {}}
            old_wiki_space = (len(requests) == 3 and kind == "wiki-space" and isinstance(requests[0], dict)
                              and requests[0].get("kind") == kind and requests[0].get("action") == "delete")
            if (kind not in ("workitem", "wiki-space") or create.get("action") != "create"
                    or requests[-1] not in (cleanup_request, {**cleanup_request, "id": None})
                    or (len(requests) != 2 and not old_wiki_space)):
                raise WorkflowError("清理只能紧跟同批次的创建。可先删除一处已绑定的临时个人空间。")
            operations = [self.inspect(req, config) for req in requests[:-1]]
            operations.append({**cleanup_request, "id": None, "before": operations[-1]["data"],
                               "from_operation": len(operations)})
        else:
            with ThreadPoolExecutor(max_workers=6) as pool:
                operations = [item for item in pool.map(lambda req: self.inspect(req, config), requests)
                              if item is not None]
        if not operations:
            return {"status": "no_change", "context": context, "operations": []}
        targets = [(item["kind"], item["id"]) for item in operations if item["action"] in {"update", "delete"}]
        if len(set(targets)) != len(targets):
            raise WorkflowError("同一目标的更新字段请合并为一个动作。")
        batch_id = secrets.token_hex(8)
        scope = {"approval_scope": "project"} if self.project_approval else {"host": self.host, "session": self.session}
        body = {**scope, "operations": operations, "config": digest(config), "root": str(self.root),
                "expires": int(time.time()) + TTL,
                "version": APPROVAL_VERSION, "context": context}
        signature = digest(body)
        with self.transaction() as state:
            if digest(self.config()) != body["config"]:
                raise WorkflowError("准备预览期间项目绑定已变化，请重新准备。")
            state.setdefault("batches", {})[batch_id] = {
                "status": "pending", "body": body, "digest": signature, "created_at": time.time_ns(),
            }
        confirmation = f"确认 PingCode {batch_id} {signature[:12]}"
        return {"id": batch_id, "confirmation": confirmation,
                "confirmation_markdown": f"```text\n{confirmation}\n```",
                "expires": body["expires"], "base_url": config["base_url"], "context": context,
                "operations": operations}

    def confirm(self, prompt, source="user_prompt", transcript=None):
        if self.project_approval or not isinstance(prompt, str):
            return False
        match = CONFIRMATION.fullmatch(prompt.strip())
        if match is None:
            return False
        batch_id, short_hash = match.groups()
        with self.transaction() as state:
            plan = state.get("batches", {}).get(batch_id)
            if not self.valid_plan(plan, "pending") or not plan["digest"].startswith(short_hash):
                return False
            plan["status"] = "approved"
            plan["approval_source"] = source
            if transcript is not None:
                plan["confirmation_transcript"] = transcript
        return True

    def authorize_apply_hook(self, batch_id, transport, prompt):
        with self.transaction() as state:
            plan = state.get("batches", {}).get(batch_id)
            resumable = self.can_resume_cleanup(plan)
            awaiting_apply = ((self.valid_plan(plan, "approved") or resumable)
                              and plan.get("approval_source") in {"transcript", "codex_prompt_hook"})
            if (not (self.valid_plan(plan, "pending") or awaiting_apply)
                    or prompt != f"确认 PingCode {batch_id} {plan['digest'][:12]}"):
                raise WorkflowError("请先在同一会话发送完整的批次确认行。")
            if not resumable:
                plan["status"] = "approved"
            plan["approval_source"] = "transcript"
            plan["apply_hook"] = {"transport": transport, "until": time.time() + HOOK_TTL}

    def review(self, batch_id):
        if self.project_approval:
            raise WorkflowError("请用 review_changes 在对话内审核该批次。")
        if self.host != "generic" or not (sys.stdin.isatty() and sys.stdout.isatty()):
            raise WorkflowError("请从用户自己的交互式终端审核此批次。")
        preview = self.review_preview(batch_id)
        print(json.dumps(preview, ensure_ascii=False, indent=2))
        prompt = input("请核对以上变更。如同意，请输入上面完整的确认行。\n> ")
        if not self.confirm(prompt, source="terminal"):
            raise WorkflowError("没有收到匹配本批次的确认。")
        return self.apply(batch_id)

    def review_preview(self, batch_id):
        with self.transaction(save=False) as state:
            plan = state.get("batches", {}).get(batch_id)
            resume = self.project_approval and self.can_resume_cleanup(plan)
            if not (resume or self.valid_plan(plan, "pending")):
                raise WorkflowError("没有可审核的、在有效期内的批次。请先查看批次状态。")
            start = len(plan["receipts"]) if resume else 0
            return {"project": str(self.root), "base_url": self.config()["base_url"],
                    "operations": plan["body"]["operations"][start:],
                    **({"verified_receipts": plan["receipts"]} if resume else {}),
                    "expires": plan["body"]["expires"],
                    "confirmation": f"确认 PingCode {batch_id} {plan['digest'][:12]}"}

    def apply_dialog_confirmation(self, batch_id, prompt):
        match = CONFIRMATION.fullmatch(prompt.strip())
        if not self.project_approval or match is None or match[1] != batch_id:
            raise WorkflowError("没有收到匹配本批次的对话确认。")
        with self.lock("execution", blocking=False):
            return self.apply_approved(batch_id, "mcp_dialog", confirmation_digest=match[2])

    def valid_plan(self, plan, status):
        return (plan is not None and plan["status"] == status and digest(plan["body"]) == plan["digest"]
                and plan["body"].get("version") == APPROVAL_VERSION
                and (plan["body"].get("approval_scope") == "project" if self.project_approval else
                     plan["body"].get("host") == self.host and plan["body"].get("session") == self.session)
                and plan["body"]["root"] == str(self.root)
                and plan["body"]["config"] == digest(self.config())
                and plan["body"]["expires"] >= time.time())

    def apply(self, batch_id, transport="cli"):
        with self.lock("execution", blocking=False):
            return self.apply_approved(batch_id, transport)

    def can_resume_cleanup(self, plan):
        if (not plan or self.batch_state(plan) not in {"partial", "interrupted"}
                or not self.valid_plan(plan, plan["status"])):
            return False
        operations = plan["body"]["operations"]
        receipts = plan.get("receipts", [])
        if not receipts or len(receipts) >= len(operations) or operations[-1]["action"] != "delete_created":
            return False
        for entry, operation in zip(receipts, operations):
            if (entry.get("kind") != operation["kind"] or entry.get("action") != operation["action"]
                    or entry.get("status") != "verified" or entry.get("write_hook") != "passed"):
                return False
            if operation["action"] == "create" and not valid_id(entry.get("id")):
                return False
            if operation["action"] == "delete" and entry.get("id") != operation["id"]:
                return False
        return True

    def apply_approved(self, batch_id, transport, confirmation_digest=None):
        with self.transaction() as state:
            plan = state.get("batches", {}).get(batch_id)
            resume = self.can_resume_cleanup(plan)
            if self.project_approval:
                if (transport != "mcp_dialog" or not (resume or self.valid_plan(plan, "pending"))
                        or confirmation_digest != plan["digest"][:12]):
                    raise WorkflowError("批次确认不匹配、已处理或已过期。请先查看批次状态。")
                plan["approval_source"] = "mcp_dialog"
            elif not (resume or self.valid_plan(plan, "approved")):
                raise WorkflowError("当前会话没有可执行的、在有效期内的确认。")
            elif self.host in NATIVE_HOSTS:
                permit = plan.get("apply_hook", {})
                if self.host == "codex" and transport == "mcp" and plan.get("approval_source") == "codex_prompt_hook":
                    expected = f"确认 PingCode {batch_id} {plan['digest'][:12]}"
                    if latest_user_message(self.host, plan.get("confirmation_transcript"), self.session) != expected:
                        raise WorkflowError("当前 Codex 会话最新消息与批次确认行不匹配。")
                else:
                    if (plan.get("approval_source") != "transcript" or permit.get("transport") != transport
                            or permit.get("until", 0) < time.time()):
                        raise WorkflowError("写入工具的 PreToolUse Hook 未生效。请检查宿主的 Hook 注册和信任。")
                    del plan["apply_hook"]
            elif self.host == "generic" and plan.get("approval_source") != "terminal":
                raise WorkflowError("此批次需要用户在交互式终端确认。")
            plan["status"] = "running"
            if not resume:
                plan["receipts"] = []
            start = len(plan["receipts"])
        for index, item in enumerate(plan["body"]["operations"][start:], start=start):
            receipt = {key: item[key] for key in ("kind", "action", "id")}
            if time.time() > plan["body"]["expires"]:
                self.record(batch_id, {**receipt, "status": "expired"}, replace=False)
                break
            self.record(batch_id, {**receipt, "status": "checking"}, replace=False)
            result = self.execute(batch_id, index, item, plan["body"])
            self.record(batch_id, result)
            if result["status"] not in {"verified", "no_change"}:
                break
        with self.transaction() as state:
            saved = state["batches"][batch_id]
            saved["status"] = saved["receipts"][-1]["status"]
            return {"id": batch_id, "status": saved["status"], "receipts": saved["receipts"],
                    "unattempted": self.unattempted(saved)}

    def record(self, batch_id, result, replace=True):
        with self.transaction() as state:
            plan = state["batches"][batch_id]
            if replace:
                plan["receipts"][-1] = result
            else:
                plan["receipts"].append(result)
            plan["status"] = result["status"]

    def before_write_hook(self, batch_id, index, operation, receipt):
        with self.transaction() as state:
            plan = state.get("batches", {}).get(batch_id)
            if (not self.valid_plan(plan, "checking")
                    or (self.project_approval and plan.get("approval_source") != "mcp_dialog")):
                raise WorkflowError("写前 Hook 无法核实已确认批次或其有效期。")
            body = plan["body"]
            if (index != len(plan["receipts"]) - 1 or body["operations"][index] != operation
                    or plan["receipts"][index]["status"] != "checking"
                    or any(row["status"] not in {"verified", "no_change"} for row in plan["receipts"][:index])):
                raise WorkflowError("写前 Hook 发现动作或执行顺序与确认批次不一致。")
            plan["receipts"][index] = {**receipt, "status": "sending", "write_hook": "passed"}
            plan["status"] = "sending"

    @staticmethod
    def write_failure(receipt, error):
        if isinstance(error, PingCodeHTTPError):
            status = "rejected" if error.status in {400, 401, 403} else "unknown"
            return {**receipt, "status": status, **error.diagnostics(), "reason": str(error)}
        return {**receipt, "status": "unknown", "reason": str(error)}

    def execute(self, batch_id, index, item, body):
        kind, action, ident, data = (item[key] for key in ("kind", "action", "id", "data"))
        config = self.config()
        receipt = {"kind": kind, "action": action, "id": ident}
        if digest(config) != body["config"]:
            return {**receipt, "status": "conflict", "reason": "项目绑定已修改。"}
        try:
            if action == "delete_created":
                ident = self.resolve_created(batch_id, index, item)
                receipt["id"] = ident
                prepared = item
            else:
                prepared = self.inspect({key: item[key] for key in ("kind", "action", "id", "data")}, config)
        except WorkflowError as error:
            return {**receipt, "status": "conflict", "reason": str(error)}
        if prepared is None:
            return {**receipt, "status": "no_change"}
        if prepared["data"] != data:
            return {**receipt, "status": "conflict", "reason": "请求字段与原确认批次不同，请重新预览和确认。"}
        if comparable_fields(kind, prepared["before"]) != comparable_fields(kind, item["before"]):
            return {**receipt, "status": "conflict", "reason": "远端字段已修改。"}
        resource = RESOURCES[kind]
        if action == "comment":
            command = ["comments", "create"]
            data = {"principal_type": resource.comment, "principal_id": ident, **data}
        elif action in {"delete", "delete_created"}:
            command = [*resource.command.split(), "delete", ident]
            data = None
        else:
            command = [*resource.command.split(), "create" if action == "create" else resource.write]
            if ident:
                command.append(ident)
        try:
            if time.time() > body["expires"]:
                return {**receipt, "status": "expired"}
            self.before_write_hook(batch_id, index, item, receipt)
        except (WorkflowError, OSError, ValueError) as error:
            reason = str(error) if isinstance(error, WorkflowError) else type(error).__name__
            return {**receipt, "status": "hook_blocked", "reason": reason}
        receipt["write_hook"] = "passed"
        try:
            response = self.pc(command, data, base_url=config["base_url"])
            if action in {"create", "comment"}:
                ident = response.get("id") if isinstance(response, dict) else None
            if not valid_id(ident):
                return {**receipt, "status": "unknown", "reason": "写入缺少可回查的对象 ID。"}
            receipt["id"] = ident
        except WorkflowError as error:
            return self.write_failure(receipt, error)
        sent = {**receipt, "status": "sent"}
        self.record(batch_id, sent)
        try:
            response = self.verify(item, ident)
            link = response.get("html_url")
            return {**receipt, "status": "verified", **({"url": link} if isinstance(link, str) else {})}
        except WorkflowError as error:
            diagnostics = error.diagnostics() if isinstance(error, PingCodeHTTPError) else {}
            return {**sent, **diagnostics, "reason": str(error)}

    def resolve_created(self, batch_id, index, item):
        source = item.get("from_operation")
        if type(source) is not int or source != index:
            raise WorkflowError("清理动作缺少紧邻的创建记录。")
        with self.transaction(save=False) as state:
            created = state["batches"][batch_id]["receipts"][source - 1]
        ident = created.get("id")
        if (created["kind"] != item["kind"] or created["action"] != "create"
                or created["status"] != "verified" or not valid_id(ident)):
            raise WorkflowError("未取得已核验的新对象 ID。")
        self.verify({"kind": item["kind"], "action": "create", "data": item["before"]}, ident)
        if item["kind"] == "wiki-space":
            self.wiki_space_snapshot(ident)
        return ident

    def verify(self, item, ident):
        kind, action, data = (item[key] for key in ("kind", "action", "data"))
        resource = RESOURCES[kind]
        if kind == "wiki-space" and action in {"delete", "delete_created"}:
            try:
                response = self.pc([*resource.command.split(), "get", ident, "--include-deleted"],
                                   timeout=CONTEXT_READ_TIMEOUT)
            except PingCodeHTTPError as error:
                if error.status != 404 and (error.status, error.code) != (400, "100901"):
                    raise
                name = item["before"].get("name")
                command = ["wiki", "space", "list", "--scope-type", "user", "--include-deleted"]
                if isinstance(name, str) and name and not name.startswith("-"):
                    command += ["--keywords", name]
                self.require_list_match(command, lambda entry: entry.get("id") == ident and entry.get("is_deleted") == 1,
                                        "已删除空间列表尚未核实此 ID。")
                return {}
            if isinstance(response, dict) and response.get("id") == ident and response.get("is_deleted") == 1:
                return response
            raise WorkflowError("读回尚未确认 Wiki 空间已删除。")
        if action == "delete_created":
            try:
                response = self.pc(["pjm", "workitem", "get", ident, "--include-deleted"],
                                   timeout=CONTEXT_READ_TIMEOUT)
            except PingCodeHTTPError as error:
                if error.status != 404 and (error.status, error.code) != (400, "100317"):
                    raise
                return {}
            if isinstance(response, dict) and response.get("id") == ident and response.get("is_deleted") == 1:
                return response
            raise WorkflowError("读回尚未确认工作项已删除。")
        if action == "comment":
            response = self.pc(["comments", "get", ident, "--principal-type", resource.comment,
                                "--principal-id", item["id"]])
            fields = {"content": data["content"]}
        else:
            response = (self.read(kind, ident, content_format=data["format_type"])
                        if kind == "wiki-content" else self.read(kind, ident))
            fields = dict(data)
            if kind == "wiki-content" or (kind == "wiki-page" and action == "create"):
                fields.pop("format_type", None)
            if kind == "wiki-page" and action == "create":
                fields.pop("content", None)
            if kind == "release":
                fields.pop("stage_operated_at", None)
            if kind == "testrun" and "remark" in fields and isinstance(response, dict):
                response = self.latest_test_result(ident, response)
        if "release_ids" in fields and isinstance(response, dict):
            response = {**response, "release_ids": sorted(release_ids(response))}
        if kind == "testcase" and "steps" in fields and isinstance(response, dict):
            fields = comparable_fields(kind, fields)
            response = comparable_fields(kind, response)
        if not isinstance(response, dict) or not all(old_value(response, key) == value
                                                    for key, value in fields.items()):
            raise WorkflowError("远端回读未匹配预期值。")
        if kind != "wiki-content" and response.get("id") != ident:
            raise WorkflowError("远端回读对象 ID 不匹配。")
        if kind == "wiki-page" and action == "create" and "content" in data:
            content = self.read("wiki-content", ident, content_format=data.get("format_type", "markdown"))
            if not isinstance(content, dict) or content.get("content") != data["content"]:
                raise WorkflowError("Wiki 回读正文未匹配预期值。")
        return response

    def reconcile(self, batch_id):
        with self.lock("execution", blocking=False):
            return self.reconcile_receipts(batch_id)

    def reconcile_receipts(self, batch_id):
        with self.transaction() as state:
            batch = state.get("batches", {}).get(batch_id)
            if not batch or batch["body"]["config"] != digest(self.config()):
                raise WorkflowError("未找到此批次或项目绑定已变化。")
            # The execution lock proves no writer is still active. A checking receipt
            # precedes the durable sending marker, so no request could have been sent.
            if batch["status"] == "checking":
                batch["receipts"].pop()
                batch["status"] = "interrupted"
            elif batch["status"] == "running":
                batch["status"] = "interrupted"
            receipts = batch.get("receipts", [])
            if receipts and batch["status"] in {"sending", "unknown"}:
                last = receipts[-1]
                if last["action"] in {"create", "comment"}:
                    detail = last.get("reason")
                    hint = "缺少远端回执 ID，无法自动回查。请先核对远端是否已创建该记录；核实前不要重发。"
                    if not detail or hint not in detail:
                        last["reason"] = f"{detail} {hint}" if detail else hint
                    last["status"] = batch["status"] = "unknown"
            pending = [(index, entry, batch["body"]["operations"][index])
                       for index, entry in enumerate(receipts)
                       if entry["status"] == "sent" or
                       (entry["status"] in {"unknown", "sending"}
                        and entry.get("action") in {"update", "delete", "delete_created"})]
        for index, entry, operation in pending:
            try:
                self.verify(operation, entry["id"])
            except WorkflowError:
                continue
            with self.transaction() as state:
                saved = state["batches"][batch_id]
                if saved["receipts"][index] == entry:
                    verified = {**entry, "status": "verified"}
                    for key in ("reason", "http_status", "api_code", "api_message", "request_id"):
                        verified.pop(key, None)
                    saved["receipts"][index] = verified
                    if index == len(saved["receipts"]) - 1:
                        saved["status"] = "partial" if self.unattempted(saved) else "verified"
        return self.status(batch_id)

    @staticmethod
    def unattempted(plan):
        receipts = plan.get("receipts", [])
        attempted = len(receipts)
        if receipts and receipts[-1]["status"] == "expired":
            attempted -= 1
        return [{"kind": item["kind"], "action": item["action"], "id": item["id"]}
                for item in plan["body"]["operations"][attempted:]]

    @staticmethod
    def batch_state(plan):
        status = plan["status"]
        if status in {"verified", "no_change"} and len(plan.get("receipts", [])) < len(plan["body"]["operations"]):
            return "partial"
        return status

    def status(self, batch_id=None):
        with self.transaction(save=False) as state:
            batches = state.get("batches", {})
            if batch_id is not None and batch_id not in batches:
                raise WorkflowError("未找到当前会话中的批次。")
            keys = [batch_id] if batch_id else sorted(batches, key=lambda key: batches[key].get("created_at", 0))[-20:]
            rows = []
            for key in keys:
                plan = batches[key]
                rows.append({"id": key, "status": self.batch_state(plan), "receipts": plan.get("receipts", []),
                             "unattempted": self.unattempted(plan)})
            return {"batches": rows}


READ_ACTIONS = {"get", "list", "search", "get-content", "list-versions", "get-version",
                "list-for-project", "list-for-library", "list-for-product", "list-states",
                "list-flows", "progress", "histories", "get-history"}


def protected_command(command, api_host=""):
    if not isinstance(command, str):
        return False
    if re.search(r"(?:^|[\s/])workflow\.py[\s\x27\x22].*\breview\b", command):
        return True
    network_command = re.search(r"\b(?:curl|wget|httpie|fetch)\b", command)
    pingcode_network = network_command and ("pingcode" in command.lower() or (api_host and api_host in command.lower()))
    if not pingcode_network and not re.search(r'(?<![\w.-])pc(?:["\x27]?\s|["\x27]?$)', command):
        return False
    try:
        lexer = shlex.shlex(command.replace("\n", ";"), posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        words = list(lexer)
    except ValueError:
        return True
    for position, word in enumerate(words):
        executable = Path(word).name
        if executable != "pc" and (not pingcode_network or executable not in {"curl", "wget", "httpie", "fetch"}):
            continue
        args = []
        for value in words[position + 1:]:
            if value and set(value) <= set(";&|()<>"):
                break
            args.append(value)
        if executable != "pc":
            if (executable == "curl" and len(args) == 1 and args[0].startswith("https://")):
                continue
            return True
        if args and (args[0] in {"--version", "-V", "doctor", "whoami", "login"}
                     or (len(args) <= 4 and args[-1] in {"--help", "-h"})):
            continue
        if len(args) >= 2 and args[0:2] == ["config", "get"]:
            continue
        if len(args) >= 2 and args[0] in {"comments", "attachments", "relations", "activities", "reviews",
                                          "participants", "workload", "permission", "sections", "categories"}:
            if args[1] in READ_ACTIONS:
                continue
        elif len(args) >= 3 and args[2] in READ_ACTIONS and not args[0].startswith("-"):
            continue
        return True
    return False


def default_home():
    return Path(os.environ.get("PINGCODE_WORKFLOW_STATE_DIR", Path.home() / ".local/state/pingcode-workflow")).expanduser()


def release_ids(record):
    values = record.get("release_ids")
    if isinstance(values, list):
        return [value for value in values if valid_id(value)]
    releases = record.get("releases")
    return [value["id"] for value in releases if isinstance(value, dict) and valid_id(value.get("id"))] \
        if isinstance(releases, list) else []


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path)
    parser.add_argument("--session", required=True)
    parser.add_argument("--host", default="generic")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("bind").add_argument("file", type=Path)
    commands.add_parser("prepare").add_argument("file", type=Path)
    commands.add_parser("apply").add_argument("batch")
    commands.add_parser("reconcile").add_argument("batch")
    commands.add_parser("review").add_argument("batch")
    commands.add_parser("refresh")
    commands.add_parser("status")
    entry = commands.add_parser("get")
    entry.add_argument("kind")
    entry.add_argument("id")
    listing = commands.add_parser("list")
    listing.add_argument("kind")
    listing.add_argument("parent")
    listing.add_argument("--page", type=int, default=0)
    comments = commands.add_parser("comments")
    comments.add_argument("kind")
    comments.add_argument("id")
    comments.add_argument("--page", type=int, default=0)
    args = parser.parse_args()
    home = default_home()
    directory = args.root or Path.cwd()
    if args.command == "bind" and args.root is not None:
        root = args.root
    else:
        root = bound_root(directory, home) or (git_root(directory) if args.command == "bind" else directory)
    core = Workflow(root, home, args.host, args.session)
    try:
        if args.command in {"bind", "prepare"}:
            body = json.loads(args.file.read_text())
            result = core.bind(body) if args.command == "bind" else core.prepare(body)
        elif args.command in {"apply", "reconcile", "review"}:
            result = getattr(core, args.command)(args.batch)
        elif args.command == "get":
            result = core.read(args.kind, args.id)
        elif args.command == "list":
            result = core.list(args.kind, args.parent, args.page)
        elif args.command == "comments":
            result = core.list_comments(args.kind, args.id, args.page)
        else:
            result = getattr(core, args.command)()
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (WorkflowError, OSError, ValueError, TypeError, EOFError) as error:
        print(json.dumps({"error": str(error)}, ensure_ascii=False), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
