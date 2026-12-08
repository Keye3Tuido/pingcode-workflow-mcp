"""Exercise the stdio server and native event adapters with an isolated PingCode fixture."""
import asyncio
import json
import os
from pathlib import Path
import shlex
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
if resource == "page" and action == "list":
    assert args[3] == "--space-id"
    print(json.dumps({"total": 0, "values": []}))
    sys.exit(0)
if resource == "project" and action == "list":
    records = [json.loads(path.read_text()) for path in directory.glob("project-*.json")]
    keyword = next((arg.partition("=")[2] for arg in args if arg.startswith("--keywords=")), None)
    if keyword is not None:
        records = [record for record in records if keyword.lower() in record["name"].lower()]
    print(json.dumps({"total": len(records), "values": records}))
    sys.exit(0)
if resource == "space" and action == "list":
    assert "--include-deleted" in args
    values = [] if (directory / "hide-deleted-spaces").exists() else [
        json.loads(path.read_text()) for path in directory.glob("deleted-space-*.json")]
    print(json.dumps({"total": len(values), "values": values}))
    sys.exit(0)
if resource == "space" and action == "create":
    payload = json.load(sys.stdin)
    if (directory / "deny-space-create").exists():
        print("HTTP 403 simulated", file=sys.stderr)
        sys.exit(1)
    created = {"id": "new-space", "scope_id": "owner", "members": [{"id": "owner", "type": "user"}], **payload}
    (directory / "space-new-space.json").write_text(json.dumps(created))
    with (directory / "writes.log").open("a") as writes:
        writes.write("space-create\n")
    print(json.dumps(created))
    sys.exit(0)
if resource == "page" and action == "create":
    payload = json.load(sys.stdin)
    page = {"id": "new-page", "name": payload["name"], "space": {"id": payload["space_id"]}}
    (directory / "page-new-page.json").write_text(json.dumps(page))
    (directory / "content-new-page.json").write_text(json.dumps({"content": payload["content"]}))
    with (directory / "writes.log").open("a") as writes:
        writes.write("page\n")
    print(json.dumps(page))
    sys.exit(0)
ident = args[3]
path = directory / (resource + "-" + ident + ".json")
if not path.exists():
    if resource == "space":
        print('Error: API returned error status 400: {"code":"100901","message":"not found or inaccessible"}', file=sys.stderr)
    else:
        print("HTTP 404 simulated", file=sys.stderr)
    sys.exit(1)
record = json.loads(path.read_text())
if resource == "testcase" and action == "get" and (directory / "testcase-readback-error").exists():
    if (directory / "writes.log").exists():
        print('Error: API returned error status 503: {"code":"READBACK_UNAVAILABLE","request_id":"req-testcase"}',
              file=sys.stderr)
        sys.exit(1)
if resource == "space" and action == "delete":
    assert "--data" not in args
    (directory / ("deleted-space-" + ident + ".json")).write_text(json.dumps({**record, "is_deleted": 1}))
    path.unlink()
    with (directory / "writes.log").open("a") as writes:
        writes.write("space-delete " + ident + "\n")
    sys.exit(0)
if action in {"update", "update-content"}:
    payload = json.load(sys.stdin)
    if resource == "testcase":
        assert all("group_id" not in step and "expected_value" not in step for step in payload["steps"])
        payload["steps"] = [{"group_id": None, "expected_value": None, **step} for step in payload["steps"]]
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
            ("testcase", "case1", {"title": "Case", "steps": []}),
            ("release", "r1", {"name": "Release"}),
            ("space", "s1", {"name": "Team Wiki"}),
            ("space", "old-space", {"name": "Old temporary space", "scope_id": "owner", "scope_type": "user",
                                     "visibility": "private", "identifier": "OLD_TEST",
                                     "members": [{"id": "owner", "type": "user"}]}),
            ("page", "k1", {"name": "Runbook"}),
            ("content", "k1", {"content": "Before"}),
        ):
            (self.store / f"{resource}-{ident}.json").write_text(json.dumps({"id": ident, **fields}))
        config = self.directory / "binding.json"
        config.write_text(json.dumps({
            "base_url": "https://example.invalid",
            "watch": {"workitem": ["w1", "missing"]},
            "targets": {"workitem": ["w1"], "idea": ["i1"], "release": ["r1"], "wiki-content": ["k1"],
                        "wiki-space": ["old-space"], "testcase": ["case1"]},
            "parents": {"wiki-page": ["s1"]},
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

    async def test_invalid_testcase_steps_stop_at_mcp_preview(self):
        params = StdioServerParameters(command=sys.executable, args=[str(SCRIPTS / "server.py")], env=self.env)
        async with stdio_client(params) as (incoming, outgoing):
            async with ClientSession(incoming, outgoing) as client:
                await client.initialize()
                result = await client.call_tool("prepare_changes", {
                    "project": str(self.project), "session_id": "invalid-steps", "host": "codex",
                    "changes": [{"kind": "testcase", "action": "update", "id": "case1",
                                 "data": {"steps": [{"step_id": "step1", "is_group": "false"}]}}],
                })
                self.assertTrue(result.isError)
                self.assertIn("steps[0].is_group", result.content[0].text)
                self.assertFalse((self.store / "writes.log").exists())

    async def test_unbound_read_resolves_explicit_scope(self):
        params = StdioServerParameters(command=sys.executable, args=[str(SCRIPTS / "server.py")], env=self.env)
        base = {"project": str(self.directory / "unbound"), "session_id": "discovery", "host": "generic"}
        repository = Path(base["project"])
        repository.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "feature/ABC-42-add-export", str(repository)], check=True)
        subprocess.run(["git", "-C", str(repository), "remote", "add", "origin",
                        "https://example.invalid/group/project.git?extra=ignored"], check=True)
        async with stdio_client(params) as (read, write), ClientSession(read, write) as client:
            await client.initialize()
            (self.store / "project-p2.json").write_text('{"id":"p2","name":"Project Archive"}')
            (self.store / "workitem-w2.json").write_text('{"id":"w2","title":"Second","project_id":"p2"}')
            async def call(tool, **kwargs):
                return await client.call_tool(tool, {**base, **kwargs})

            hints = (await call("bootstrap")).structuredContent["discovery"]
            self.assertEqual(hints["directory"], "unbound")
            self.assertEqual(hints["repository"], "project")
            self.assertEqual(hints["workitem_refs"], ["ABC-42"])
            projects = await call("read_resource", kind="project", action="list", keywords="Project")
            self.assertFalse(projects.isError, projects.content)
            self.assertEqual({row["id"] for row in projects.structuredContent["data"]["values"]}, {"p1", "p2"})
            detail = await call("read_resource", kind="project", id="p1")
            self.assertEqual(detail.structuredContent["data"]["id"], "p1")
            context = await call("read_context", refs=[{"kind": "workitem", "id": "w1"},
                                                        {"kind": "workitem", "id": "w2"}])
            objects = context.structuredContent["objects"]
            self.assertEqual({(row["kind"], row["id"]) for row in objects},
                             {("workitem", "w1"), ("workitem", "w2"), ("project", "p1"), ("project", "p2")})
            self.assertEqual({row["id"]: row.get("project_id") for row in objects if row["kind"] == "workitem"},
                             {"w1": "p1", "w2": "p2"})
            self.assertTrue((await call("read_context", context="feature")).isError)
            self.assertTrue((await call("read_resource", kind="workitem", action="list")).isError)
            rejected = await call("prepare_changes", changes=[
                {"kind": "workitem", "action": "update", "id": "w1", "data": {"title": "After"}},
            ])
            self.assertTrue(rejected.isError)
            self.assertFalse((self.store / "writes.log").exists())
            self.assertEqual(len([path for path in self.store.iterdir() if path.is_dir()]), 1)

    async def test_discovery_confirmation_write_guard_and_recovery(self):
        params = StdioServerParameters(command=sys.executable, args=[str(SCRIPTS / "server.py")], env=self.env)
        async with stdio_client(params) as (read, write), ClientSession(read, write) as client:
            await client.initialize()
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
            self.assertTrue(tools["read_context"].annotations.readOnlyHint)
            self.assertFalse(tools["apply_changes"].annotations.readOnlyHint)
            self.assertTrue(tools["review_changes"].annotations.destructiveHint)
            self.assertEqual(set(tools["review_changes"].inputSchema["properties"]),
                             {"project", "session_id", "host", "batch_id"})
            updates = await client.call_tool("check_for_updates", {})
            self.assertEqual(updates.structuredContent["status"], "disabled")
            unbound = (await client.call_tool("bootstrap", {
                "project": str(self.directory / "unbound"), "session_id": "unbound-start", "host": "generic",
            })).structuredContent
            self.assertEqual(unbound["status"], "unbound")
            self.assertFalse(unbound["approval_dialog"])
            self.assertIn("bind", unbound["binding"]["command"])
            self.assertEqual(unbound["update"]["status"], "disabled")
            new_repo = self.directory / "new checkout"
            repo_child = new_repo / "src"
            repo_child.mkdir(parents=True)
            subprocess.run(["git", "init", "-q", str(new_repo)], check=True, capture_output=True)
            unbound = (await client.call_tool("bootstrap", {
                "project": str(repo_child), "session_id": "first-bind", "host": "generic",
            })).structuredContent
            command = shlex.split(unbound["binding"]["command"])
            self.assertEqual(unbound["project"], str(new_repo.resolve()))
            subprocess.run([*command[:-1], str(self.directory / "binding.json")],
                           env=self.env, check=True, capture_output=True)
            for directory in (new_repo, repo_child):
                started = (await client.call_tool("bootstrap", {
                    "project": str(directory), "session_id": "first-bind", "host": "generic",
                })).structuredContent
                self.assertEqual(started["project"], str(new_repo.resolve()))
                self.assertNotIn("binding", started)
            child = self.project / "src"
            child.mkdir()
            started = await client.call_tool("bootstrap", {
                "project": str(child), "session_id": "generic-start", "host": "generic",
            })
            self.assertEqual(started.structuredContent["project"], str(self.project.resolve()))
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
                    base = {"project": str(child), "session_id": session, "host": host}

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
                    foreign = self.event(host, "PreToolUse", session, cwd=str(self.directory), tool_name=name,
                                         tool_input=tool_input, transcript_path=str(transcript))
                    self.assertEqual(foreign["hookSpecificOutput"]["permissionDecision"], "deny")
                    self.assertEqual(self.event(host, "PreToolUse", session, cwd=str(child), tool_name=name,
                                                tool_input=tool_input, transcript_path=str(transcript)), {})
                    result = (await call("apply_changes", batch_id=batch)).structuredContent
                    self.assertEqual(result["status"], "verified")
                    self.assertTrue(all(row["write_hook"] == "passed" for row in result["receipts"]))
                    self.assertTrue((await call("apply_changes", batch_id=batch)).isError)

                    changes[0]["data"]["title"] += " lost response"
                    changes[1]["data"]["title"] += " never sent"
                    preview = (await call("prepare_changes", changes=changes[:2])).structuredContent
                    batch = preview["id"]
                    self.confirmation(host, session, transcript, preview["confirmation"])
                    self.event(host, "PreToolUse", session, tool_name=name, tool_input={**base, "batch_id": batch}, transcript_path=str(transcript))
                    (self.store / "response-loss").touch()
                    result = (await call("apply_changes", batch_id=batch)).structuredContent
                    self.assertEqual(result["status"], "unknown")
                    (self.store / "response-loss").unlink()
                    result = (await call("reconcile_batch", batch_id=batch)).structuredContent
                    self.assertEqual(result["batches"][0]["status"], "partial")
                    self.assertEqual(result["batches"][0]["unattempted"],
                                     [{"kind": "idea", "action": "update", "id": "i1"}])
                    started = (await call("bootstrap")).structuredContent
                    self.assertIn({"id": batch, "status": "partial"}, started["pending"])
                    self.assertTrue((await call("apply_changes", batch_id=batch)).isError)
            self.assertEqual((self.store / "writes.log").read_text().splitlines(),
                             ["workitem", "idea", "release", "content", "workitem"] * 2)

    async def test_wrapped_codex_mcp_uses_native_prompt_and_latest_message(self):
        session = str(uuid4())
        transcript = self.directory / f"{session}.jsonl"
        base = {"project": str(self.project), "session_id": session, "host": "codex"}
        config = self.directory / "hooks.json"
        subprocess.run([sys.executable, str(SCRIPTS / "install_hooks.py"), "codex", "--hook-config", str(config)],
                       env=self.env, check=True, capture_output=True)
        command = json.loads(config.read_text())["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"]

        def submit(prompt):
            event = {"cwd": str(self.project), "session_id": session,
                     "hook_event_name": "UserPromptSubmit", "prompt": prompt, "transcript_path": str(transcript)}
            subprocess.run(shlex.split(command), env=self.env, input=json.dumps(event), text=True,
                           check=True, capture_output=True)

        params = StdioServerParameters(command=sys.executable, args=[str(SCRIPTS / "server.py")], env=self.env)
        async with stdio_client(params) as (read, write), ClientSession(read, write) as client:
            await client.initialize()
            plan = (await client.call_tool("prepare_changes", {**base, "changes": [
                {"kind": "workitem", "action": "update", "id": "w1", "data": {"title": "After"}},
            ]})).structuredContent
            args = {**base, "batch_id": plan["id"]}
            self.confirmation("codex", session, transcript, plan["confirmation"])
            self.assertTrue((await client.call_tool("apply_changes", args)).isError)
            submit(plan["confirmation"])
            self.confirmation("codex", session, transcript, "Cancel the write")
            self.assertTrue((await client.call_tool("apply_changes", args)).isError)
            self.assertFalse((self.store / "writes.log").exists())
            submit(plan["confirmation"])
            self.confirmation("codex", session, transcript, plan["confirmation"])
            response = await client.call_tool("apply_changes", args)
            self.assertFalse(response.isError, response.content)
            self.assertEqual(response.structuredContent["receipts"][0]["write_hook"], "passed")
            self.assertTrue((await client.call_tool("apply_changes", args)).isError)
            self.assertEqual((self.store / "writes.log").read_text().splitlines(), ["workitem"])

    async def test_project_approval_executes_once_from_the_conversation(self):
        creator = {"project": str(self.project), "session_id": str(uuid4()), "host": "generic"}
        params = StdioServerParameters(command=sys.executable, args=[str(SCRIPTS / "server.py")],
                                       env={**self.env, "PINGCODE_WORKFLOW_TRUST_HOST_APPROVAL": "1"})
        responses = iter((
            ElicitResult(action="decline"), ElicitResult(action="cancel"),
            ElicitResult(action="accept", content={"confirmation": "incomplete"}),
        ))
        prompts = []

        async def present_to_user(context, request):
            self.assertFalse((self.store / "writes.log").exists())
            self.assertEqual(set(request.requestedSchema), {"type", "properties", "required"})
            self.assertEqual(request.requestedSchema["required"], ["confirmation"])
            self.assertEqual(request.requestedSchema["properties"]["confirmation"]["type"], "string")
            prompts.append(request.message)
            if len(prompts) == 4:
                return ElicitResult(action="accept", content={"confirmation": confirmation},
                                    _meta={"approvals_reviewer": "auto_review"})
            return next(responses, ElicitResult(action="accept", content={"confirmation": confirmation}))

        async with stdio_client(params) as (read, write), ClientSession(
            read, write, elicitation_callback=present_to_user
        ) as client:
            await client.initialize()
            draft = await client.call_tool("prepare_changes", {**creator, "approval": "user", "changes": [
                {"kind": "workitem", "action": "update", "id": "w1", "data": {"title": "Reviewed"}},
                {"kind": "idea", "action": "update", "id": "i1", "data": {"title": "Reviewed idea"}},
            ]})
            self.assertFalse(draft.isError, draft.content)
            plan = draft.structuredContent
            self.assertEqual(plan["approval"], "user")
            self.assertNotIn("review_command", plan)
            confirmation = plan["confirmation"]
            session = str(uuid4())
            args = {**creator, "host": "codex", "session_id": session, "batch_id": plan["id"]}
            transcript = self.directory / f"{session}.jsonl"
            self.confirmation("codex", session, transcript, confirmation)
            self.event("codex", "UserPromptSubmit", session, prompt=confirmation, transcript_path=str(transcript))
            self.assertTrue((await client.call_tool("apply_changes", args)).isError)
            refreshed = await client.call_tool("bootstrap", {key: args[key] for key in creator})
            self.assertTrue(refreshed.structuredContent["approval_dialog"])
            self.assertIn({"id": plan["id"], "status": "pending"}, refreshed.structuredContent["pending"])

            for expected in ("decline", "cancel", "invalid_response", "automatic_response"):
                response = await client.call_tool("review_changes", args)
                self.assertFalse(response.isError, response.content)
                self.assertEqual(response.structuredContent["approval"], expected)
                self.assertFalse((self.store / "writes.log").exists())
            applied = await client.call_tool("review_changes", args)
            self.assertFalse(applied.isError, applied.content)
            self.assertEqual(applied.structuredContent["status"], "verified")
            self.assertEqual(len(prompts), 5)
            self.assertTrue(all(confirmation in message and '\"title\": \"Before\"' in message
                                and '\"title\": \"Reviewed idea\"' in message for message in prompts))
            status = (await client.call_tool("batch_status", args)).structuredContent["batches"][0]
            self.assertEqual([row["write_hook"] for row in status["receipts"]], ["passed", "passed"])
            reconciled = (await client.call_tool("reconcile_batch", args)).structuredContent["batches"][0]
            self.assertEqual(reconciled, status)
            self.assertTrue((await client.call_tool("review_changes", args)).isError)
            self.assertEqual((self.store / "writes.log").read_text().splitlines(), ["workitem", "idea"])

    async def test_dialog_approval_requires_a_trusted_form_host(self):
        base = {"project": str(self.project), "session_id": str(uuid4()), "host": "codex"}
        for trust, can_display in (("0", True), ("1", False)):
            async def automatic_response(context, request):
                self.fail("A client capability alone must not select the approval path")

            params = StdioServerParameters(command=sys.executable, args=[str(SCRIPTS / "server.py")],
                                           env={**self.env, "PINGCODE_WORKFLOW_TRUST_HOST_APPROVAL": trust})
            options = {"elicitation_callback": automatic_response} if can_display else {}
            async with stdio_client(params) as (read, write), ClientSession(read, write, **options) as client:
                await client.initialize()
                draft = await client.call_tool("prepare_changes", {**base, "approval": "user", "changes": [
                    {"kind": "workitem", "action": "update", "id": "w1", "data": {"title": "Reviewed"}},
                ]})
                args = {**base, "batch_id": draft.structuredContent["id"]}
                result = await client.call_tool("review_changes", args)
                self.assertFalse(result.isError, result.content)
                self.assertEqual(result.structuredContent["approval"], "unavailable")
                self.assertFalse((self.store / "writes.log").exists())

    async def test_segmented_codex_confirmation_uses_current_session_segment(self):
        session = str(uuid4())
        sessions = self.directory / "sessions"
        date_dir = sessions / "2026" / "12" / "31"
        date_dir.mkdir(parents=True)
        original = date_dir / f"rollout-2026-12-31T23-40-00-{session}.jsonl"
        transcript = date_dir / f"rollout-2026-12-31T23-50-00-{session}_{uuid4()}.jsonl"
        next_segment = (sessions / "2027" / "01" / "01" /
                        f"rollout-2027-01-01T00-01-00-{session}_{uuid4()}.jsonl")
        next_segment.parent.mkdir(parents=True)
        base = {"project": str(self.project), "session_id": session, "host": "codex"}
        params = StdioServerParameters(command=sys.executable, args=[str(SCRIPTS / "server.py")], env=self.env)

        def record(path, session_id, prompt):
            meta = {"type": "session_meta", "payload": {"id": session_id, "session_id": session_id}}
            message = ""
            if prompt is not None:
                self.confirmation("codex", session, path, prompt)
                message = path.read_text()
            path.write_text(json.dumps(meta) + "\n" + message)

        async with stdio_client(params) as (read, write), ClientSession(read, write) as client:
            await client.initialize()
            record(original, session, "Start task")
            for source, initial_segment in (("UserPromptSubmit", transcript), ("PreToolUse", original)):
                with self.subTest(source=source):
                    plan = (await client.call_tool("prepare_changes", {**base, "changes": [
                        {"kind": "workitem", "action": "update", "id": "w1", "data": {"title": source}},
                    ]})).structuredContent
                    args = {**base, "batch_id": plan["id"]}
                    prompt = plan["confirmation"]

                    def authorize(path):
                        return self.event("codex", "PreToolUse", session, transcript_path=str(path),
                                          tool_name="mcp__pingcode_workflow_mcp__apply_changes", tool_input=args)

                    if source == "UserPromptSubmit":
                        self.event("codex", source, session, prompt=prompt, transcript_path=str(initial_segment))
                    record(initial_segment, session, prompt)
                    rejected = (
                        ("wrong session", str(uuid4()), prompt, ""),
                        ("empty", session, None, ""),
                        ("revoked", session, "Cancel the write", ""),
                        ("incomplete record", session, prompt, '{"type":"response_item"'),
                    )
                    for reason, latest_session, latest_prompt, tail in rejected:
                        record(next_segment, latest_session, latest_prompt)
                        if tail:
                            with next_segment.open("a") as log:
                                log.write(tail)
                        if source == "PreToolUse":
                            result = authorize(initial_segment)
                            self.assertEqual(result.get("hookSpecificOutput", {}).get("permissionDecision"), "deny", reason)
                        self.assertTrue((await client.call_tool("apply_changes", args)).isError, reason)
                        workitem = json.loads((self.store / "workitem-w1.json").read_text())
                        self.assertNotEqual(workitem["title"], source)

                    record(next_segment, session, prompt)
                    if source == "PreToolUse":
                        self.assertEqual(authorize(next_segment), {})
                    result = await client.call_tool("apply_changes", args)
                    self.assertFalse(result.isError, result.content)
                    self.assertEqual(result.structuredContent["status"], "verified")
                    self.assertEqual(result.structuredContent["receipts"][0]["write_hook"], "passed")
                    self.assertTrue((await client.call_tool("apply_changes", args)).isError)
            self.assertEqual((self.store / "writes.log").read_text().splitlines(), ["workitem", "workitem"])

    async def test_testcase_write_and_failed_readback_recovery_through_mcp(self):
        session = str(uuid4())
        transcript = self.directory / f"{session}.jsonl"
        base = {"project": str(self.project), "session_id": session, "host": "codex"}
        params = StdioServerParameters(command=sys.executable, args=[str(SCRIPTS / "server.py")], env=self.env)

        async with stdio_client(params) as (read, write), ClientSession(read, write) as client:
            await client.initialize()
            step = {"step_id": "5cdca524cade3a112b063072", "description": "Open the game",
                    "is_group": False}
            plan = (await client.call_tool("prepare_changes", {**base, "changes": [{
                "kind": "testcase", "action": "update", "id": "case1",
                "data": {"steps": [{**step, "group_id": None, "expected_value": None}]},
            }]})).structuredContent
            self.assertEqual(plan["operations"][0]["data"]["steps"], [step])
            self.confirmation("codex", session, transcript, plan["confirmation"])
            self.event("codex", "UserPromptSubmit", session, prompt=plan["confirmation"],
                       transcript_path=str(transcript))
            fault = self.store / "testcase-readback-error"
            fault.touch()
            args = {**base, "batch_id": plan["id"]}
            result = (await client.call_tool("apply_changes", args)).structuredContent
            self.assertEqual(result["status"], "sent")
            receipt = result["receipts"][0]
            self.assertEqual(receipt["http_status"], 503)
            self.assertEqual(receipt["api_code"], "READBACK_UNAVAILABLE")
            self.assertEqual(receipt["request_id"], "req-testcase")
            self.assertEqual(receipt["write_hook"], "passed")
            fault.unlink()
            batch = (await client.call_tool("reconcile_batch", args)).structuredContent["batches"][0]
            self.assertEqual(batch["status"], "verified")
            self.assertNotIn("http_status", batch["receipts"][0])
            self.assertEqual((self.store / "writes.log").read_text().splitlines(), ["testcase"])

    async def test_confirmed_wiki_page_creation_reads_back_metadata_and_markdown(self):
        session = str(uuid4())
        transcript = self.directory / f"{session}.jsonl"
        ctx = {"project": str(self.project), "session_id": session, "host": "codex"}
        params = StdioServerParameters(command=sys.executable, args=[str(SCRIPTS / "server.py")], env=self.env)
        async with stdio_client(params) as (read, write), ClientSession(read, write) as client:
            await client.initialize()
            draft = (await client.call_tool("prepare_changes", {**ctx, "changes": [
                {"kind": "wiki-page", "action": "create", "data": {
                    "name": "CardLoop release notes", "space_id": "s1",
                    "format_type": "markdown", "content": "# Release notes",
                }},
            ]})).structuredContent
            args = {**ctx, "batch_id": draft["id"]}
            self.assertTrue((await client.call_tool("apply_changes", args)).isError)
            self.assertFalse((self.store / "writes.log").exists())
            self.confirmation("codex", session, transcript, draft["confirmation"])
            self.event("codex", "UserPromptSubmit", session, prompt=draft["confirmation"],
                       transcript_path=str(transcript))
            verified = (await client.call_tool("apply_changes", args)).structuredContent
            self.assertEqual(verified["status"], "verified")
            self.assertEqual(verified["receipts"][0]["id"], "new-page")
            self.assertEqual(verified["receipts"][0]["write_hook"], "passed")
            self.assertEqual((self.store / "writes.log").read_text().splitlines(), ["page"])

    async def test_personal_wiki_space_retest_through_mcp(self):
        session = str(uuid4())
        transcript = self.directory / f"{session}.jsonl"
        base = {"project": str(self.project), "session_id": session, "host": "codex"}
        changes = [
            {"kind": "wiki-space", "action": "delete", "id": "old-space", "data": {}},
            {"kind": "wiki-space", "action": "create", "data": {"name": "Temporary", "identifier": "MCP_TEMP",
                                                                 "scope_type": "user", "visibility": "private"}},
            {"kind": "wiki-space", "action": "delete_created", "data": {}},
        ]
        params = StdioServerParameters(command=sys.executable, args=[str(SCRIPTS / "server.py")], env=self.env)
        async with stdio_client(params) as (read, write), ClientSession(read, write) as client:
            await client.initialize()
            scopes = await client.call_tool("authorization_guide", {"changes": changes, "granted_scopes": []})
            self.assertEqual(set(scopes.structuredContent["missing"]), {
                "pcp:read:wiki:space", "pcp:write:wiki:space", "pcp:read:wiki:page",
            })
            for operations in (changes, changes[1:]):
                draft = await client.call_tool("prepare_changes", {**base, "changes": operations})
                self.assertFalse(draft.isError, draft.content)
                plan = draft.structuredContent
                args = {**base, "batch_id": plan["id"]}
                if len(operations) == 3:
                    self.assertTrue((await client.call_tool("apply_changes", args)).isError)
                    self.assertFalse((self.store / "writes.log").exists())
                else:
                    (self.store / "deny-space-create").touch()
                self.confirmation("codex", session, transcript, plan["confirmation"])
                self.assertEqual(self.event("codex", "PreToolUse", session, transcript_path=str(transcript),
                                            tool_name="mcp__pingcode_workflow_mcp__apply_changes", tool_input=args), {})
                if len(operations) == 3:
                    hide = self.store / "hide-deleted-spaces"
                    hide.touch()
                    paused = await client.call_tool("apply_changes", args)
                    self.assertEqual(paused.structuredContent["status"], "sent")
                    self.assertEqual((self.store / "writes.log").read_text(), "space-delete old-space\n")
                    hide.unlink()
                    checked = await client.call_tool("reconcile_batch", args)
                    self.assertEqual(checked.structuredContent["batches"][0]["status"], "partial")
                    self.assertTrue((await client.call_tool("apply_changes", args)).isError)
                    self.assertEqual(self.event("codex", "PreToolUse", session, transcript_path=str(transcript),
                                                tool_name="mcp__pingcode_workflow_mcp__apply_changes", tool_input=args), {})
                applied = await client.call_tool("apply_changes", args)
                self.assertFalse(applied.isError, applied.content)
                result = applied.structuredContent
                if len(operations) == 3:
                    self.assertEqual(result["status"], "verified")
                    self.assertTrue(all(row["write_hook"] == "passed" for row in result["receipts"]))
                else:
                    self.assertEqual(result["status"], "rejected")
                    self.assertEqual(result["receipts"][0]["http_status"], 403)
                    self.assertEqual(result["unattempted"][0]["action"], "delete_created")
        self.assertEqual((self.store / "writes.log").read_text().splitlines(),
                         ["space-delete old-space", "space-create", "space-delete new-space"])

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
