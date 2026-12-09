# /// script
# requires-python = ">=3.10"
# dependencies = ["mcp==1.26.0", "pydantic-settings==2.13.1"]
# ///
"""Local MCP tools for the shared PingCode workflow."""
import asyncio
from collections import OrderedDict
import json
import logging
from pathlib import Path
import re
from shlex import join
import subprocess
from threading import Lock
import time
from typing import Any, Literal
from urllib.parse import urlsplit
from uuid import uuid4
from weakref import WeakKeyDictionary

from mcp import McpError
from mcp.server.fastmcp import Context, FastMCP
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from workflow import CONTEXT_READ_TIMEOUT, RESOURCES, Workflow, WorkflowError, bound_root, default_home, git_root
from updates import check_updates
from permissions import authorization


server = FastMCP("pingcode_workflow_mcp", instructions=(
    "Follow project AGENTS.md. Use bootstrap before work. If unbound, use explicit PingCode references "
    "or discover candidate projects using read_resource. Verify actual IDs and project ownership with "
    "read_context. Use bootstrap hints, the current task, local project files and PingCode evidence "
    "to investigate the scope independently. If evidence is missing after investigation, ask for the "
    "specific missing information. If the scope is inferred, briefly show the evidence and ask the user "
    "to confirm it before relying on that scope, even if the inference is strong. "
    "When a watch list, named context or write needs a binding, use the setup instructions to create "
    "a local binding from verified scope. Keep PingCode writes in MCP; a missing binding "
    "or a permission error never authorizes a CLI or browser write. "
    "Read the current task's work items, requirements, releases, "
    "Wiki and test records with read_context. At review, acceptance, release or a material change, "
    "assess all linked resources. For writes, use prepare_changes and show the batch changes in chat. "
    "Use the batch ID as the only reference shown to the user. Call review_changes once for the whole batch "
    "in a standard MCP form with no input fields. The client decides how to approve it. Do not ask for the client's permission mode "
    "or ask the user to enter a confirmation code. If approval fails, report the diagnostic and stop. "
    "Use probe_approval only when diagnosing form delivery. Report individual receipts and reconcile "
    "uncertain outcomes without retrying writes. "
    "For setup or authorization errors use authorization_guide and show its clickable settings link "
    "and required scopes together. Set open_page=true when the user asks to open authorization. "
    "Have the user save the token through pc login in their terminal."
))
log = logging.getLogger("pingcode-workflow-mcp")
WORKITEM_REF = re.compile(r"(?<![A-Za-z0-9])[A-Z][A-Z0-9]{1,20}-[0-9]+(?![A-Za-z0-9])")
READ = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True)
LOCAL = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=True)


class Ref(BaseModel):
    kind: str
    id: str


class Change(BaseModel):
    kind: str
    action: Literal["create", "update", "comment", "delete", "delete_created"]
    id: str | None = None
    data: dict[str, Any]


class PermissionChange(BaseModel):
    kind: str
    action: Literal["create", "update", "comment", "delete", "delete_created"]
    data: dict[str, Any] = Field(default_factory=dict)


approval_results = WeakKeyDictionary()
approval_messages = {
    "unsupported": "客户端未声明支持 MCP 审批表单。",
    "not_checked": "客户端已声明表单能力，当前连接与会话尚无实际回包。",
    "verified": "客户端已接受审批表单。",
    "decline": "客户端拒绝了审批表单。",
    "cancel": "客户端取消了审批表单。",
    "host_error": "客户端未能完成 MCP 审批表单请求。",
    "invalid_response": "审批表单返回了未请求的输入字段。",
    "timed_out": "等待审批探测回包超时。请检查客户端是否显示了表单。",
    "expired": "等待表单确认时批次已过期。请重新预览。",
}


def approval_dialog(ctx, session_id):
    client = ctx.session.client_params
    capability = client.capabilities.elicitation if client is not None else None
    # An empty elicitation capability was how older clients advertised form support.
    advertised = capability is not None and (capability.form is not None or capability.url is None)
    status = (approval_results.get(ctx.session, {}).get(session_id, "not_checked")
              if advertised else "unsupported")
    return {"form_advertised": advertised, "status": status, "message": approval_messages[status]}


def record_approval(ctx, session_id, status):
    results = approval_results.setdefault(ctx.session, OrderedDict())
    results[session_id] = status
    results.move_to_end(session_id)
    if len(results) > 64:
        results.popitem(last=False)
    return approval_dialog(ctx, session_id)


async def request_confirmation(ctx, message, timeout, timeout_status):
    schema = {"type": "object", "properties": {}}
    try:
        response = await asyncio.wait_for(ctx.session.elicit_form(message, schema, ctx.request_id), timeout=timeout)
    except asyncio.TimeoutError:
        return timeout_status
    except McpError:
        return "host_error"
    if response.action != "accept":
        return response.action
    return "verified" if response.content in (None, {}) else "invalid_response"


update_lock = Lock()
session_updates = OrderedDict()


def session_update(project, session_id):
    key = (project, session_id)
    with update_lock:
        cached = session_updates.get(key)
        if cached is None or time.time() >= cached[1]:
            session_updates[key] = checked_update()
            if len(session_updates) > 64:
                session_updates.popitem(last=False)
        session_updates.move_to_end(key)
        return session_updates[key][0]


def checked_update():
    result = check_updates()
    now = time.time()
    if result["status"] == "in_progress":
        return result, now
    if result["status"] == "error":
        return result, max(now + result.get("retry_after_seconds", 60), result.get("retry_at", 0))
    return result, float("inf")


def invoke(operation, project, session_id, callback, *, allow_unbound=False, read_only=False):
    try:
        if not Path(project).is_absolute() or not 1 <= len(session_id) <= 256:
            raise WorkflowError("请使用本地项目绝对路径及有效的会话标识。")
        home = default_home()
        root = bound_root(project, home)
        unbound_read = read_only and root is None
        if root is None and allow_unbound:
            root = git_root(project)
        engine = Workflow(root or project, home, unbound_read=unbound_read)
        if not allow_unbound and not unbound_read:
            engine.config()
        return callback(engine)
    except WorkflowError as error:
        log.warning("%s: %s", operation, error)
        raise
    except (OSError, ValueError, TypeError, KeyError) as error:
        log.error("%s: %s", operation, type(error).__name__)
        raise WorkflowError("工作流本机状态不可用，请核对绑定和状态目录。") from None


def discovery_hints(root):
    hints = {"directory": root.name}
    if root.is_dir():
        for key, arguments in (("branch", ["symbolic-ref", "--quiet", "--short", "HEAD"]),
                               ("repository", ["config", "--get", "remote.origin.url"])):
            try:
                result = subprocess.run(["git", "-C", str(root), *arguments], capture_output=True,
                                        text=True, timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                continue
            value = result.stdout.strip()
            if result.returncode != 0 or not value:
                continue
            if key == "repository":
                # Emit the path's last component only. An origin can include credentials.
                value = remote_repository_name(value)
            if value:
                hints[key] = value[:160]
    hints["workitem_refs"] = list(dict.fromkeys(
        ref for value in hints.values() for ref in WORKITEM_REF.findall(value)
    ))
    return hints


def remote_repository_name(origin):
    if "://" in origin:
        try:
            path = urlsplit(origin).path
        except ValueError:
            return ""
    else:
        path = origin.rpartition(":")[2]
    return path.rstrip("/").rsplit("/", 1)[-1].removesuffix(".git")


@server.tool(annotations=LOCAL)
def bootstrap(ctx: Context, project: str, session_id: str, context: str | None = None) -> dict[str, Any]:
    """Check for updates on the first call in a session, then refresh watched resources and recover batches."""
    def run(engine):
        result = {"project": str(engine.root), "session_id": session_id,
                  "update": session_update(engine.root, session_id),
                  "approval_dialog": approval_dialog(ctx, session_id)}
        if not engine.binding.is_file():
            source = Path(__file__).resolve().parents[1]
            return {**result, "status": "unbound", "discovery": discovery_hints(engine.root), "binding": {
                "message": "可直接按项目名、对象类型和 ID 查询。需要自动跟踪或写入时，按示例在 Git 工作区根目录绑定已核实的资源。",
                "example": str(source / "examples" / "binding.json"),
                "command": join(["python3", str(source / "scripts" / "workflow.py"), "--root",
                                 str(engine.root), "bind", "<绑定配置文件>"]),
            }}
        refresh = engine.refresh(reuse=True)
        return {**result, **refresh, "context": engine.context(context)}

    return invoke("bootstrap", project, session_id, run, allow_unbound=True)


@server.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False))
async def probe_approval(ctx: Context, session_id: str = Field(min_length=1, max_length=256)) -> dict[str, Any]:
    """Test the client's response to the same MCP approval form used for writes, without accessing PingCode."""
    dialog = approval_dialog(ctx, session_id)
    if not dialog["form_advertised"]:
        return dialog
    message = "这是 PingCode 审批表单测试，不会读取或修改 PingCode。"
    status = await request_confirmation(ctx, message, timeout=120, timeout_status="timed_out")
    return record_approval(ctx, session_id, status)


@server.tool(annotations=READ)
def read_context(project: str, session_id: str, context: str | None = None,
                 refs: list[Ref] = Field(default_factory=list), follow: bool = True,
                 relations: bool = False) -> dict[str, Any]:
    """Read a bound named group or explicit work items, ideas, releases, Wiki pages and tests without binding."""
    return invoke("read_context", project, session_id,
                  lambda engine: engine.context(context, [item.model_dump() for item in refs], follow, relations),
                  read_only=True)


@server.tool(annotations=READ)
def read_resource(project: str, session_id: str, kind: str, id: str | None = None,
                  action: Literal["get", "list", "comments", "attachments", "attachment"] = "get",
                  page: int = 0, attachment_id: str | None = None, comment_id: str | None = None,
                  keywords: str | None = None) -> dict[str, Any]:
    """Read without binding. List projects without an id, optionally filtered by keywords. Other reads require an id."""
    def run(engine):
        if kind not in RESOURCES:
            raise WorkflowError("请使用支持的 PingCode 资源类型。")
        if action not in {"attachments", "attachment"} and (attachment_id is not None or comment_id is not None):
            raise WorkflowError("附件和附件所属评论的 ID 仅用于附件查询。")
        if action == "list" and kind == "project" and id is None:
            return {"data": engine.list_projects(page, keywords)}
        if keywords is not None:
            raise WorkflowError("关键词仅用于项目列表查询。")
        if id is None:
            raise WorkflowError("此读取操作需要指定对象或父范围 ID。")
        if action in {"attachments", "attachment"}:
            if (action == "attachment") != (attachment_id is not None):
                raise WorkflowError("读取单个附件时请提供 attachment_id，查列表时请省略此参数。")
            return {"data": engine.read_attachments(kind, id, page, attachment_id, comment_id)}
        readers = {"get": lambda: engine.read(kind, id, timeout=CONTEXT_READ_TIMEOUT),
                   "list": lambda: engine.list(kind, id, page, timeout=CONTEXT_READ_TIMEOUT),
                   "comments": lambda: engine.list_comments(kind, id, page, timeout=CONTEXT_READ_TIMEOUT)}
        return {"data": readers[action]()}

    return invoke("read_resource", project, session_id, run, read_only=True)


@server.tool(annotations=LOCAL)
def prepare_changes(project: str, session_id: str, changes: list[Change],
                    context: str | None = None) -> dict[str, Any]:
    """Prepare a shared batch and return its ID and planned changes for review."""
    return invoke("prepare_changes", project, session_id,
                  lambda engine: engine.prepare([change.model_dump() for change in changes], context))


@server.tool(annotations=WRITE)
async def review_changes(ctx: Context, project: str, session_id: str, batch_id: str) -> dict[str, Any]:
    """Submit the whole batch for MCP approval and apply it only after the client accepts."""
    dialog = approval_dialog(ctx, session_id)
    if not dialog["form_advertised"]:
        return {"id": batch_id, "approval": "unavailable", "approval_dialog": dialog}
    preview = invoke("review_changes", project, session_id, lambda engine: engine.review_preview(batch_id))
    confirmation = preview.pop("confirmation")
    message = ("核对并批准本批 PingCode 变更。\n"
               + json.dumps({"id": batch_id, **preview}, ensure_ascii=False, indent=2))
    status = await request_confirmation(ctx, message,
                                        timeout=max(0, preview["expires"] - time.time()), timeout_status="expired")
    dialog = record_approval(ctx, session_id, status)
    if status != "verified":
        return {"id": batch_id, "approval": status, "approval_dialog": dialog}
    return await asyncio.to_thread(invoke, "review_changes", project, session_id,
                                   lambda engine: engine.apply_dialog_confirmation(batch_id, confirmation,
                                                                                   len(preview.get("verified_receipts", []))))


@server.tool(annotations=READ)
def batch_status(project: str, session_id: str, batch_id: str | None = None) -> dict[str, Any]:
    """Read batch status and per-operation receipts, including the result of each write hook."""
    return invoke("batch_status", project, session_id, lambda engine: engine.status(batch_id))


@server.tool(annotations=LOCAL)
def check_for_updates() -> dict[str, Any]:
    """Check the configured release source and download a verified package when a newer version exists."""
    with update_lock:
        checked = checked_update()
        for session in session_updates:
            session_updates[session] = checked
        return checked[0]


@server.tool(annotations=READ)
async def authorization_guide(ctx: Context, site: str | None = None, read_kinds: list[str] | None = None,
                              changes: list[PermissionChange] | None = None,
                              granted_scopes: list[str] | None = None,
                              open_page: bool = False) -> dict[str, Any]:
    """Show the scope checklist and settings link. Optionally ask the host to open the page. Accept scope names only."""
    guide = authorization(read_kinds, [entry.model_dump() for entry in changes] if changes is not None else None,
                          granted_scopes, site)
    if not open_page:
        return guide
    url = guide["settings_url"]
    if not url:
        return {**guide, "authorization_page": "needs_site"}
    client = ctx.session.client_params
    capability = client.capabilities.elicitation if client is not None else None
    if capability is None or capability.url is None:
        return {**guide, "authorization_page": "link_only"}
    lines = ["在 PingCode 选择「新建」并勾选以下权限。生成后，在你的终端运行 pc login。"]
    for group in guide["permission_groups"]:
        scopes = [row["scope"] for row in group["scopes"] if row["selected"] is not True]
        if scopes:
            lines.extend([group["module"], *scopes])
    try:
        response = await asyncio.wait_for(ctx.elicit_url("\n".join(lines), url, uuid4().hex), timeout=60)
        return {**guide, "authorization_page": response.action}
    except (McpError, TimeoutError):
        return {**guide, "authorization_page": "link_only"}


@server.tool(annotations=LOCAL)
def reconcile_batch(project: str, session_id: str, batch_id: str) -> dict[str, Any]:
    """Read back uncertain results and update local receipts. Does not repeat any PingCode write."""
    return invoke("reconcile_batch", project, session_id, lambda engine: engine.reconcile(batch_id))


if __name__ == "__main__":
    server.run()
