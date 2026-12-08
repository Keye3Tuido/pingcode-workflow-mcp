"""Exercise the stdio server and native event adapters with an isolated PingCode fixture."""
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from uuid import uuid4

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import ElicitResult


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
FAKE_PC = r"""
import json, os, sys
from pathlib import Path

directory = Path(os.environ["PINGCODE_WORKFLOW_STATE_DIR"])
args = sys.argv[1:]
module, resource, action = args[:3]
if module == "attachments":
    flags = dict(zip(args[3 if resource == "get" else 2::2], args[4 if resource == "get" else 3::2]))
    assert flags["--principal-type"] == "workitem" and flags["--principal-id"] == "w1"
    attachment = {"id": "a1", "type": "file", "title": "report.pdf", "size": 9000}
    if resource == "get":
        assert action == "a1"
        print(json.dumps(attachment))
    else:
        assert flags["--page-index"] == "2" and flags["--comment-id"] == "c1"
        print(json.dumps({"values": [attachment]}))
    sys.exit(0)
if resource == "page" and action.endswith("-content"):
    resource = "content"
ident = args[3]
path = directory / (resource + "-" + ident + ".json")
if not path.exists():
    print("HTTP 404 simulated", file=sys.stderr)
    sys.exit(1)
record = json.loads(path.read_text())
if action in {"update", "update-content"}:
    payload = json.load(sys.stdin)
    with (directory / "writes.log").open("a") as writes:
        writes.write(resource + "\n")
    record.update(payload)
    path.write_text(json.dumps(record))
    if (directory / "response-loss").exists():
        print("HTTP 503 simulated", file=sys.stderr)
        sys.exit(1)
print(json.dumps(record))
"""


class MCPTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.project = self.directory / "repo"
        self.project.mkdir()
        self.store = self.directory / "state"
        self.store.mkdir()
        (self.store / "updates.json").write_text('{"repository":null}')
        self.env = {**os.environ, "PINGCODE_WORKFLOW_STATE_DIR": str(self.store),
                    "PATH": str(self.directory) + os.pathsep + os.environ["PATH"]}
        executable = self.directory / "pc"
        executable.write_text("#!" + sys.executable + "\n" + FAKE_PC)
        executable.chmod(0o700)
        for resource, ident, fields in (
            ("workitem", "w1", {"title": "Before", "project": {"id": "p1"}}),
            ("project", "p1", {"name": "Project"}),
            ("idea", "i1", {"title": "Idea"}),
            ("release", "r1", {"name": "Release"}),
            ("page", "k1", {"name": "Runbook"}),
            ("content", "k1", {"content": "Before"}),
        ):
            (self.store / f"{resource}-{ident}.json").write_text(json.dumps({"id": ident, **fields}))
        config = self.directory / "binding.json"
        config.write_text(json.dumps({
            "base_url": "https://example.invalid",
            "watch": {"workitem": ["w1", "missing"]},
            "targets": {"workitem": ["w1"], "idea": ["i1"], "release": ["r1"], "wiki-content": ["k1"]},
            "contexts": {"feature": {"workitem": ["w1"], "idea": ["i1"], "release": ["r1"], "wiki-page": ["k1"]}},
        }))
        subprocess.run([sys.executable, str(SCRIPTS / "workflow.py"), "--root", str(self.project),
                        "--session", "setup", "bind", str(config)], env=self.env, check=True,
                       capture_output=True)

    def event(self, host, name, session, **fields):
        event = {"cwd": str(self.project), "session_id": session, "hook_event_name": name, **fields}
        result = subprocess.run([sys.executable, str(SCRIPTS / "hooks.py"), "--host", host],
                                input=json.dumps(event), capture_output=True, text=True, env=self.env,
                                check=True, timeout=15)
        return json.loads(result.stdout)

    def confirmation(self, host, session, transcript, text):
        if host == "codex":
            event = {"type": "response_item", "payload": {"type": "message", "role": "user",
                     "content": [{"type": "input_text", "text": text}]}}
        else:
            event = {"type": "user", "sessionId": session,
                     "message": {"role": "user", "content": [{"type": "text", "text": text}]}}
        transcript.write_text(json.dumps(event) + "\n")

    async def test_discovery_confirmation_write_guard_and_recovery(self):
        params = StdioServerParameters(command=sys.executable, args=[str(SCRIPTS / "server.py")], env=self.env)
        async with stdio_client(params) as (read, write), ClientSession(read, write) as client:
            await client.initialize()
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
            self.assertEqual(len(tools), 9)
            self.assertTrue(tools["read_context"].annotations.readOnlyHint)
            self.assertFalse(tools["apply_changes"].annotations.readOnlyHint)
            updates = await client.call_tool("check_for_updates", {})
            self.assertEqual(updates.structuredContent["status"], "disabled")
            started = await client.call_tool("bootstrap", {
                "project": str(self.project), "session_id": "generic-start", "host": "generic", "new_session": True,
            })
            self.assertEqual(started.structuredContent["update"]["status"], "disabled")
            permissions = await client.call_tool("authorization_guide", {
                "site": "https://tenant.pingcode.com/pjm", "read_kinds": ["wiki-page"],
                "changes": [{"kind": "workitem", "action": "update", "data": {"state_id": "review"}}],
                "granted_scopes": ["pcp:read:wiki:page"],
            })
            self.assertEqual(permissions.structuredContent["settings_url"], "https://tenant.pingcode.com/account/access-token")
            self.assertIn("[打开 PingCode 授权页面](https://tenant.pingcode.com/account/access-token)",
                          permissions.structuredContent["markdown"])
            self.assertEqual(permissions.structuredContent["login_command"], "pc login")
            self.assertEqual(set(permissions.structuredContent["missing"]), {
                "pcp:read:pjm:workitem", "pcp:read:pjm:configuration", "pcp:write:pjm:workitem",
            })
            for site in ("https://user:secret@tenant.pingcode.com/", "https://tenant.pingcode.com:bad/"):
                rejected = await client.call_tool("authorization_guide", {"site": site})
                self.assertTrue(rejected.isError)
                self.assertNotIn("secret", rejected.content[0].text)
            fallback = await client.call_tool("authorization_guide", {
                "site": "https://tenant.pingcode.com", "open_page": True,
            })
            self.assertEqual(fallback.structuredContent["authorization_page"], "link_only")
            for host in ("codex", "claude-code"):
                with self.subTest(host=host):
                    session = str(uuid4())
                    transcript = self.directory / f"{session}.jsonl"
                    base = {"project": str(self.project), "session_id": session, "host": host}

                    async def call(tool, **args):
                        return await asyncio.wait_for(client.call_tool(tool, {**base, **args}), 20)

                    listing = await call("read_resource", kind="workitem", id="w1", action="attachments",
                                         page=2, comment_id="c1")
                    self.assertEqual(listing.structuredContent["data"]["values"][0]["title"], "report.pdf")
                    detail = await call("read_resource", kind="workitem", id="w1", action="attachment",
                                        attachment_id="a1")
                    self.assertEqual(detail.structuredContent["data"]["size"], 9000)
                    missing = await call("read_resource", kind="workitem", id="w1", action="attachment")
                    self.assertTrue(missing.isError)

                    context = (await call("bootstrap", new_session=True)).structuredContent
                    self.assertEqual(len(context["errors"]), 1)
                    data = (await call("read_context", context="feature")).structuredContent
                    self.assertEqual({row["kind"] for row in data["objects"]},
                                     {"workitem", "project", "idea", "release", "wiki-page", "wiki-content"})
                    changes = [
                        {"kind": "workitem", "action": "update", "id": "w1", "data": {"title": "Work " + host}},
                        {"kind": "idea", "action": "update", "id": "i1", "data": {"title": "Idea " + host}},
                        {"kind": "release", "action": "update", "id": "r1", "data": {"name": "Release " + host}},
                        {"kind": "wiki-content", "action": "update", "id": "k1",
                         "data": {"content": "Wiki " + host, "format_type": "markdown"}},
                    ]
                    preview = (await call("prepare_changes", context="feature", changes=changes)).structuredContent
                    self.assertEqual(len(preview["operations"]), 4)
                    self.assertEqual(preview["confirmation_markdown"], "```text\n" + preview["confirmation"] + "\n```")
                    batch = preview["id"]
                    tool_input = {**base, "batch_id": batch}
                    name = "mcp__pingcode_workflow_mcp__apply_changes"
                    blocked = self.event(host, "PreToolUse", session, tool_name=name, tool_input=tool_input)
                    self.assertEqual(blocked["hookSpecificOutput"]["permissionDecision"], "deny")
                    self.assertTrue((await call("apply_changes", batch_id=batch)).isError)
                    self.confirmation(host, session, transcript, preview["confirmation"])
                    self.assertTrue((await call("apply_changes", batch_id=batch)).isError)
                    wrong = self.event(host, "PreToolUse", "other", tool_name=name, tool_input=tool_input)
                    self.assertEqual(wrong["hookSpecificOutput"]["permissionDecision"], "deny")
                    self.assertEqual(self.event(host, "PreToolUse", session, tool_name=name,
                                                tool_input=tool_input, transcript_path=str(transcript)), {})
                    result = (await call("apply_changes", batch_id=batch)).structuredContent
                    self.assertEqual(result["status"], "verified")
                    self.assertTrue(all(row["write_hook"] == "passed" for row in result["receipts"]))
                    self.assertTrue((await call("apply_changes", batch_id=batch)).isError)

                    changes[0]["data"]["title"] += " lost response"
                    preview = (await call("prepare_changes", changes=changes[:1])).structuredContent
                    batch = preview["id"]
                    self.confirmation(host, session, transcript, preview["confirmation"])
                    self.event(host, "PreToolUse", session, tool_name=name, tool_input={**base, "batch_id": batch}, transcript_path=str(transcript))
                    (self.store / "response-loss").touch()
                    result = (await call("apply_changes", batch_id=batch)).structuredContent
                    self.assertEqual(result["status"], "unknown")
                    (self.store / "response-loss").unlink()
                    result = (await call("reconcile_batch", batch_id=batch)).structuredContent
                    self.assertEqual(result["batches"][0]["status"], "verified")
            self.assertEqual((self.store / "writes.log").read_text().splitlines(),
                             ["workitem", "idea", "release", "content", "workitem"] * 2)

    async def test_wrapped_codex_mcp_uses_native_prompt_and_latest_message(self):
        session = str(uuid4())
        transcript = self.directory / f"{session}.jsonl"
        base = {"project": str(self.project), "session_id": session, "host": "codex"}
        params = StdioServerParameters(command=sys.executable, args=[str(SCRIPTS / "server.py")], env=self.env)
        async with stdio_client(params) as (read, write), ClientSession(read, write) as client:
            await client.initialize()
            plan = (await client.call_tool("prepare_changes", {**base, "changes": [
                {"kind": "workitem", "action": "update", "id": "w1", "data": {"title": "After"}},
            ]})).structuredContent
            args = {**base, "batch_id": plan["id"]}
            self.confirmation("codex", session, transcript, plan["confirmation"])
            self.assertTrue((await client.call_tool("apply_changes", args)).isError)
            self.event("codex", "UserPromptSubmit", session, prompt=plan["confirmation"],
                       transcript_path=str(transcript))
            self.confirmation("codex", session, transcript, "Cancel the write")
            self.assertTrue((await client.call_tool("apply_changes", args)).isError)
            self.assertFalse((self.store / "writes.log").exists())
            self.event("codex", "UserPromptSubmit", session, prompt=plan["confirmation"],
                       transcript_path=str(transcript))
            self.confirmation("codex", session, transcript, plan["confirmation"])
            response = await client.call_tool("apply_changes", args)
            self.assertFalse(response.isError, response.content)
            self.assertEqual(response.structuredContent["receipts"][0]["write_hook"], "passed")
            self.assertTrue((await client.call_tool("apply_changes", args)).isError)
            self.assertEqual((self.store / "writes.log").read_text().splitlines(), ["workitem"])

    async def test_authorization_popup_when_supported(self):
        prompts = []

        async def show_url(context, request):
            prompts.append(request)
            return ElicitResult(action="accept")

        params = StdioServerParameters(command=sys.executable, args=[str(SCRIPTS / "server.py")], env=self.env)
        async with stdio_client(params) as (read, write), ClientSession(
            read, write, elicitation_callback=show_url
        ) as client:
            await client.initialize()
            response = await client.call_tool("authorization_guide", {
                "site": "https://tenant.pingcode.com", "read_kinds": ["wiki-page"], "open_page": True,
            })
        self.assertEqual(response.structuredContent["authorization_page"], "accept")
        self.assertEqual(len(prompts), 1)
        self.assertEqual(prompts[0].url, "https://tenant.pingcode.com/account/access-token")
        self.assertIn("pcp:read:wiki:page", prompts[0].message)
        self.assertNotIn("pcp:write:wiki:page", prompts[0].message)
