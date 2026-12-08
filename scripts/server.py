# /// script
# requires-python = ">=3.10"
# dependencies = ["mcp==1.26.0", "pydantic-settings==2.13.1"]
# ///
"""Local MCP tools for the shared PingCode workflow."""
import asyncio
from functools import lru_cache
import logging
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from mcp import McpError
from mcp.server.fastmcp import Context, FastMCP
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from workflow import CONTEXT_READ_TIMEOUT, RESOURCES, Workflow, WorkflowError, default_home
from updates import check_updates
from permissions import authorization


server = FastMCP("pingcode_workflow_mcp", instructions=(
    "Follow project AGENTS.md. Use bootstrap before work and pass new_session=true on the first turn. "
    "Read the current task's work items, requirements, releases, "
    "Wiki and test records with read_context. At review, acceptance, release or a material change, "
    "assess all linked resources and prepare one batch with observed updates. Display the full "
    "preview and confirmation_markdown once. Apply after the user sends their exact "
    "confirmation. Report individual receipts and reconcile uncertain outcomes without retrying writes. "
    "For setup or authorization errors use authorization_guide and show its clickable settings link "
    "and required scopes together. Set open_page=true when the user asks to open authorization. "
    "Have the user save the token through pc login in their terminal."
))
log = logging.getLogger("pingcode-workflow-mcp")
Host = Literal["codex", "claude-code", "generic"]
READ = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True)
LOCAL = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=True)


class Ref(BaseModel):
    kind: str
    id: str


class Change(BaseModel):
    kind: str
    action: Literal["create", "update", "comment", "delete_created"]
    id: str | None = None
    data: dict[str, Any]


class PermissionChange(BaseModel):
    kind: str
    action: Literal["create", "update", "comment", "delete_created"]
    data: dict[str, Any] = Field(default_factory=dict)


@lru_cache(maxsize=64)
def session_update(project, session_id):
    return check_updates()


def invoke(operation, project, session_id, host, callback):
    try:
        if not Path(project).is_absolute() or not 1 <= len(session_id) <= 256:
            raise WorkflowError("请使用绑定的项目绝对路径及有效的宿主会话 ID。")
        engine = Workflow(project, default_home(), host, session_id)
        engine.config()
        return callback(engine)
    except WorkflowError as error:
        log.warning("%s: %s", operation, error)
        raise
    except (OSError, ValueError, TypeError, KeyError) as error:
        log.error("%s: %s", operation, type(error).__name__)
        raise WorkflowError("工作流本机状态不可用，请核对绑定和状态目录。") from None


@server.tool(annotations=LOCAL)
def bootstrap(project: str, session_id: str, host: Host, context: str | None = None,
              new_session: bool = False) -> dict[str, Any]:
    """Refresh watched resources and recover pending batches. Pass new_session on the first turn to check updates."""
    def run(engine):
        result = {"project": str(engine.root), "session_id": session_id, "host": host,
                  **engine.refresh(reuse=True), "context": engine.context(context)}
        if new_session:
            result["update"] = session_update(str(engine.root), session_id)
        return result

    return invoke("bootstrap", project, session_id, host, run)


@server.tool(annotations=READ)
def read_context(project: str, session_id: str, host: Host, context: str | None = None,
                 refs: list[Ref] = Field(default_factory=list), follow: bool = True,
                 relations: bool = False) -> dict[str, Any]:
    """Read a named group or explicit work items, ideas, releases, Wiki pages and test records in parallel."""
    return invoke("read_context", project, session_id, host,
                  lambda engine: engine.context(context, [item.model_dump() for item in refs], follow, relations))


@server.tool(annotations=READ)
def read_resource(project: str, session_id: str, host: Host, kind: str, id: str,
                  action: Literal["get", "list", "comments", "attachments", "attachment"] = "get",
                  page: int = 0, attachment_id: str | None = None, comment_id: str | None = None) -> dict[str, Any]:
    """Read object detail, lists, comments, or attachment metadata. An attachment lookup requires attachment_id."""
    def run(engine):
        if kind not in RESOURCES:
            raise WorkflowError("请使用支持的 PingCode 资源类型。")
        if action in {"attachments", "attachment"}:
            if (action == "attachment") != (attachment_id is not None):
                raise WorkflowError("读取单个附件时请提供 attachment_id，查列表时请省略此参数。")
            return {"data": engine.read_attachments(kind, id, page, attachment_id, comment_id)}
        if attachment_id is not None or comment_id is not None:
            raise WorkflowError("附件和附件所属评论的 ID 仅用于附件查询。")
        readers = {"get": lambda: engine.read(kind, id, timeout=CONTEXT_READ_TIMEOUT),
                   "list": lambda: engine.list(kind, id, page, timeout=CONTEXT_READ_TIMEOUT),
                   "comments": lambda: engine.list_comments(kind, id, page, timeout=CONTEXT_READ_TIMEOUT)}
        return {"data": readers[action]()}

    return invoke("read_resource", project, session_id, host, run)


@server.tool(annotations=LOCAL)
def prepare_changes(project: str, session_id: str, host: Host, changes: list[Change],
                    context: str | None = None) -> dict[str, Any]:
    """Prepare one preview and confirmation line. A test batch can create one work item and then delete that same item."""
    return invoke("prepare_changes", project, session_id, host,
                  lambda engine: engine.prepare([change.model_dump() for change in changes], context))


@server.tool(annotations=WRITE)
def apply_changes(project: str, session_id: str, host: Host, batch_id: str) -> dict[str, Any]:
    """Apply a batch once after the native host records the user's exact confirmation."""
    if host == "generic":
        raise WorkflowError("请让用户在自己的终端审核与执行此批次。")
    return invoke("apply_changes", project, session_id, host, lambda engine: engine.apply(batch_id, "mcp"))


@server.tool(annotations=READ)
def batch_status(project: str, session_id: str, host: Host, batch_id: str | None = None) -> dict[str, Any]:
    """Read batch status and per-operation receipts, including the result of each write hook."""
    return invoke("batch_status", project, session_id, host, lambda engine: engine.status(batch_id))


@server.tool(annotations=LOCAL)
def check_for_updates() -> dict[str, Any]:
    """Check the configured release source and download a verified package when a newer version exists."""
    return check_updates()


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
def reconcile_batch(project: str, session_id: str, host: Host, batch_id: str) -> dict[str, Any]:
    """Read back uncertain results and update local receipts. Does not repeat any PingCode write."""
    return invoke("reconcile_batch", project, session_id, host, lambda engine: engine.reconcile(batch_id))


if __name__ == "__main__":
    server.run()
