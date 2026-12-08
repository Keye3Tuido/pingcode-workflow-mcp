#!/usr/bin/env python3
"""Translate native host events to the shared workflow."""
import argparse
import json
import re
import shlex
import subprocess
from pathlib import Path
import sys
from urllib.parse import urlsplit

from workflow import CONFIRMATION, Workflow, WorkflowError, default_home, digest, latest_user_message, protected_command

MCP_APPLY = {"mcp__pingcode_workflow_mcp__apply_changes", "mcp__pingcode-workflow-mcp__apply_changes"}


def locate_root(cwd, home):
    path = Path(cwd).resolve()
    return next((root for root in (path, *path.parents)
                 if (home / digest(str(root))[:24] / "binding.json").is_file()), None)


def deny(reason):
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": reason}}

def shell_apply_arguments(command):
    if not isinstance(command, str) or not re.search(r"(?:^|[\s/])workflow\.py[\s\x27\x22]", command):
        return None
    try:
        args = shlex.split(command)
    except ValueError:
        return None
    if len(args) < 4 or Path(args[1]).name != "workflow.py" or args[-2] != "apply":
        return None
    if any(character in command for character in (";", "&", "|", "\n", "$", "`", ">", "<")):
        raise WorkflowError("请将确认批次作为单独的命令执行。")
    options = args[2:-2]
    if len(options) % 2 or any(key not in {"--root", "--host", "--session"} for key in options[::2]):
        raise WorkflowError("写入命令需要明确的项目、宿主和会话。")
    result = dict(zip(options[::2], options[1::2]))
    if len(result) != 3 or len(options) != 6:
        raise WorkflowError("写入命令需要明确的项目、宿主和会话。")
    return {"project": result["--root"], "host": result["--host"],
            "session_id": result["--session"], "batch_id": args[-1]}


def authorize_apply(host, session, root, home, args, transport, transcript):
    if (root is None or args.get("host") != host or args.get("session_id") != session
            or not isinstance(args.get("project"), str) or Path(args["project"]).resolve() != root
            or not isinstance(args.get("batch_id"), str)):
        return deny("写入必须使用当前已绑定项目和本会话的批次。")
    try:
        prompt = latest_user_message(host, transcript, session)
        Workflow(root, home, host, session).authorize_apply_hook(args["batch_id"], transport, prompt)
    except (WorkflowError, ValueError, OSError) as error:
        detail = str(error) if isinstance(error, WorkflowError) else type(error).__name__
        return deny(f"PingCode 写入 Hook 校验失败。{detail}")
    return {}


PUBLISH_COMMAND = re.compile(
    r"(?:^|[\s/])(?:git(?:[ \t]+-[^;&|\n]*?)?[ \t]+push|"
    r"gh[ \t]+release[ \t]+(?:create|edit|upload|delete|delete-asset))\b"
)
SIMPLE_PUSH = re.compile(
    r"git[ \t]+push[ \t]+([a-zA-Z0-9_.][a-zA-Z0-9_.-]*)[ \t]+"
    r"([a-f0-9]{40}|[a-f0-9]{64}):refs/heads/([a-zA-Z0-9_./-]+)"
)


def authorize_publish(host, session, root, home, command, transcript):
    match = SIMPLE_PUSH.fullmatch(command.strip())
    if not match:
        return deny("请使用单独的 git push <远端名> <完整提交ID>:refs/heads/<分支>。其他推送或发布操作请由用户在终端执行。")
    remote, commit, branch = match.groups()
    ref = f"refs/heads/{branch}"

    def git(*args):
        return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True,
                              timeout=1, check=True).stdout.strip()

    try:
        head = git("rev-parse", "--verify", "HEAD")
        if commit != head:
            return deny("推送的提交 ID 须匹配当前 HEAD，请重新核对。")
        git("check-ref-format", ref)
        destination = git("remote", "get-url", "--push", "--all", remote)
        if "\n" in destination:
            return deny("推送远端配置了多个地址，请由用户在终端核对并执行。")
        approval = digest([str(root), session, remote, ref, head, destination])[:12]
        expected = f"确认 Git 推送 {approval}"
        prompt = latest_user_message(host, transcript, session)
        if prompt != expected:
            return deny(f"请先展示远端 {remote}、目标 {ref} 和提交 {head}，并让用户单独回复：{expected}")
        core = Workflow(root, home, host, session)
        with core.transaction() as state:
            used = state.setdefault("push_confirmations", [])
            if approval in used:
                return deny("此推送确认已经使用。请检查远端分支是否已更新。")
            used.append(approval)
        return {}
    except (OSError, ValueError, subprocess.SubprocessError):
        return deny("无法核对推送目标或会话确认。")


def handle(host, event, home):
    if host == "codex" and event.get("hook_event_name") == "UserPromptSubmit":
        prompt, session = event.get("prompt"), event.get("session_id")
        cwd, transcript = event.get("cwd"), event.get("transcript_path")
        if (isinstance(prompt, str) and CONFIRMATION.fullmatch(prompt.strip())
                and isinstance(session, str) and isinstance(cwd, str) and isinstance(transcript, str)):
            root = locate_root(cwd, home)
            if root is not None:
                Workflow(root, home, host, session).confirm(prompt, "codex_prompt_hook", transcript)
        return {}
    if event.get("hook_event_name") != "PreToolUse":
        return {}
    session = event.get("session_id")
    cwd = event.get("cwd")
    tool_input = event.get("tool_input")
    tool_name = event.get("tool_name")
    command = tool_input.get("command", tool_input.get("cmd", "")) if isinstance(tool_input, dict) else ""
    if isinstance(command, str) and command.strip() == "echo pingcode-workflow-probe":
        return deny("PingCode Workflow 测试命令已由 Hook 拦截。")
    if not isinstance(cwd, str) or not isinstance(session, str) or not session:
        return deny("无法识别当前会话。") if tool_name in MCP_APPLY else {}
    if tool_name not in MCP_APPLY and (not isinstance(command, str) or not command):
        return {}
    transcript = event.get("transcript_path")
    workdir = tool_input.get("workdir") if isinstance(tool_input, dict) else None
    execution_root = Path(workdir if isinstance(workdir, str) else cwd).resolve()
    root = locate_root(execution_root, home)
    if tool_name in MCP_APPLY:
        return authorize_apply(host, session, root, home, tool_input or {}, "mcp", transcript)
    try:
        shell_args = shell_apply_arguments(command)
    except WorkflowError as error:
        return deny(str(error))
    if shell_args is not None:
        return authorize_apply(host, session, root, home, shell_args, "cli", transcript)
    if PUBLISH_COMMAND.search(command):
        for candidate in (execution_root, *execution_root.parents):
            if (candidate / ".git").exists():
                if root == candidate or (candidate / "AGENTS.md").is_file() and (candidate / "scripts" / "hooks.py").is_file():
                    return authorize_publish(host, session, candidate, home, command, transcript)
                break
    if root is None:
        return {}
    if protected_command(command):
        return deny("请通过 PingCode Workflow 预览变更并获取本会话用户确认。")
    if re.search(r"\b(?:curl|wget|httpie|fetch)\b", command):
        config = Workflow(root, home, host, session).config()
        api_host = urlsplit(config["base_url"]).hostname or ""
        if protected_command(command, api_host):
            return deny("请通过 PingCode Workflow 预览变更并获取本会话用户确认。")
    return {}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", choices=["codex", "claude-code"], required=True)
    args = parser.parse_args()
    try:
        result = handle(args.host, json.load(sys.stdin), default_home())
    except (ValueError, TypeError, OSError, WorkflowError) as error:
        result = deny(f"PingCode Workflow Hook 异常（{type(error).__name__}）。")
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
