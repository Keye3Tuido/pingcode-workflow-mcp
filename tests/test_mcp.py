"""Exercise the stdio server and its approval forms with an isolated PingCode fixture."""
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
from mcp.types import ElicitResult, ErrorData, Implementation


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
if resource == "space" and action == "get" and ident == "new-space":
    if (directory / "space-create-readback-error").exists():
        print("HTTP 503 simulated", file=sys.stderr)
        sys.exit(1)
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
                        "bind", str(config)], env=self.env, check=True,
                       capture_output=True)

    def approval_server(self):
        return StdioServerParameters(command=sys.executable, args=[str(SCRIPTS / "server.py")],
                                     env=self.env)

    async def accept_review(self, context, request):
        self.assertIn(f'"id": "{self.review_batch_id}"', request.message)
        return ElicitResult(action="accept")

    async def approve(self, client, base, plan):
        self.review_batch_id = plan["id"]
        result = await client.call_tool("review_changes", {**base, "batch_id": plan["id"]})
        self.assertFalse(result.isError, result.content)
        return result.structuredContent

    async def test_invalid_testcase_steps_stop_at_mcp_preview(self):
        params = StdioServerParameters(command=sys.executable, args=[str(SCRIPTS / "server.py")], env=self.env)
        async with stdio_client(params) as (incoming, outgoing):
            async with ClientSession(incoming, outgoing) as client:
                await client.initialize()
                result = await client.call_tool("prepare_changes", {
                    "project": str(self.project), "session_id": "invalid-steps",
                    "changes": [{"kind": "testcase", "action": "update", "id": "case1",
                                 "data": {"steps": [{"step_id": "step1", "is_group": "false"}]}}],
                })
                self.assertTrue(result.isError)
                self.assertIn("steps[0].is_group", result.content[0].text)
                self.assertFalse((self.store / "writes.log").exists())

    async def test_unbound_read_resolves_explicit_scope(self):
        params = StdioServerParameters(command=sys.executable, args=[str(SCRIPTS / "server.py")], env=self.env)
        base = {"project": str(self.directory / "unbound"), "session_id": "discovery"}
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
        async with stdio_client(self.approval_server()) as (read, write), ClientSession(
            read, write, elicitation_callback=self.accept_review
        ) as client:
            await client.initialize()
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
            self.assertTrue(tools["read_context"].annotations.readOnlyHint)
            self.assertNotIn("apply_changes", tools)
            self.assertTrue(tools["review_changes"].annotations.destructiveHint)
            self.assertEqual(set(tools["review_changes"].inputSchema["properties"]),
                             {"project", "session_id", "batch_id"})
            for tool in tools.values():
                self.assertNotIn("host", tool.inputSchema.get("properties", {}))
            self.assertNotIn("approval", tools["prepare_changes"].inputSchema["properties"])
            updates = await client.call_tool("check_for_updates", {})
            self.assertEqual(updates.structuredContent["status"], "disabled")
            unbound = (await client.call_tool("bootstrap", {
                "project": str(self.directory / "unbound"), "session_id": "unbound-start",
            })).structuredContent
            self.assertEqual(unbound["status"], "unbound")
            self.assertEqual(unbound["approval_dialog"]["status"], "not_checked")
            self.assertIn("bind", unbound["binding"]["command"])
            self.assertEqual(unbound["update"]["status"], "disabled")
            new_repo = self.directory / "new checkout"
            repo_child = new_repo / "src"
            repo_child.mkdir(parents=True)
            subprocess.run(["git", "init", "-q", str(new_repo)], check=True, capture_output=True)
            unbound = (await client.call_tool("bootstrap", {
                "project": str(repo_child), "session_id": "first-bind",
            })).structuredContent
            command = shlex.split(unbound["binding"]["command"])
            self.assertEqual(unbound["project"], str(new_repo.resolve()))
            subprocess.run([*command[:-1], str(self.directory / "binding.json")],
                           env=self.env, check=True, capture_output=True)
            for directory in (new_repo, repo_child):
                started = (await client.call_tool("bootstrap", {
                    "project": str(directory), "session_id": "first-bind",
                })).structuredContent
                self.assertEqual(started["project"], str(new_repo.resolve()))
                self.assertNotIn("binding", started)
            child = self.project / "src"
            child.mkdir()
            started = await client.call_tool("bootstrap", {
                "project": str(child), "session_id": "generic-start",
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
            base = {"project": str(child), "session_id": str(uuid4())}

            async def call(tool, **args):
                return await asyncio.wait_for(client.call_tool(tool, {**base, **args}), 20)

            listing = await call("read_resource", kind="workitem", id="w1", action="attachments",
                                 page=2, comment_id="c1")
            self.assertEqual(listing.structuredContent["data"]["values"][0]["title"], "report.pdf")
            detail = await call("read_resource", kind="workitem", id="w1", action="attachment", attachment_id="a1")
            self.assertEqual(detail.structuredContent["data"]["size"], 9000)
            self.assertTrue((await call("read_resource", kind="workitem", id="w1", action="attachment")).isError)

            context = (await call("bootstrap")).structuredContent
            self.assertEqual(len(context["errors"]), 1)
            data = (await call("read_context", context="feature")).structuredContent
            self.assertEqual({row["kind"] for row in data["objects"]},
                             {"workitem", "project", "idea", "release", "wiki-page", "wiki-content"})
            changes = [
                {"kind": "workitem", "action": "update", "id": "w1", "data": {"title": "Work reviewed"}},
                {"kind": "idea", "action": "update", "id": "i1", "data": {"title": "Idea reviewed"}},
                {"kind": "release", "action": "update", "id": "r1", "data": {"name": "Release reviewed"}},
                {"kind": "wiki-content", "action": "update", "id": "k1",
                 "data": {"content": "Wiki reviewed", "format_type": "markdown"}},
            ]
            preview = (await call("prepare_changes", context="feature", changes=changes)).structuredContent
            self.assertEqual(len(preview["operations"]), 4)
            self.assertEqual(preview["confirmation_markdown"], "```text\n" + preview["confirmation"] + "\n```")
            wrong_project = await client.call_tool("review_changes", {
                "project": str(new_repo), "session_id": base["session_id"], "batch_id": preview["id"],
            })
            self.assertTrue(wrong_project.isError)
            self.assertFalse((self.store / "writes.log").exists())
            result = await self.approve(client, base, preview)
            self.assertEqual(result["status"], "verified")
            self.assertTrue(all(row["write_hook"] == "passed" for row in result["receipts"]))
            self.assertTrue((await call("review_changes", batch_id=preview["id"])).isError)

            changes[0]["data"]["title"] += " lost response"
            changes[1]["data"]["title"] += " never sent"
            preview = (await call("prepare_changes", changes=changes[:2])).structuredContent
            (self.store / "response-loss").touch()
            result = await self.approve(client, base, preview)
            self.assertEqual(result["status"], "unknown")
            (self.store / "response-loss").unlink()
            result = (await call("reconcile_batch", batch_id=preview["id"])).structuredContent
            self.assertEqual(result["batches"][0]["status"], "partial")
            self.assertEqual(result["batches"][0]["unattempted"],
                             [{"kind": "idea", "action": "update", "id": "i1"}])
            started = (await call("bootstrap")).structuredContent
            self.assertIn({"id": preview["id"], "status": "partial"}, started["pending"])
            self.assertTrue((await call("review_changes", batch_id=preview["id"])).isError)
            self.assertEqual((self.store / "writes.log").read_text().splitlines(),
                             ["workitem", "idea", "release", "content", "workitem"])

    async def test_project_approval_executes_once_from_the_conversation(self):
        creator = {"project": str(self.project), "session_id": str(uuid4())}
        params = self.approval_server()
        responses = iter((
            ElicitResult(action="decline"), ElicitResult(action="cancel"),
            ElicitResult(action="accept", content={"confirmation": "incomplete"}),
        ))
        prompts = []

        async def present_to_user(context, request):
            self.assertFalse((self.store / "writes.log").exists())
            self.assertEqual(request.requestedSchema, {"type": "object", "properties": {}})
            prompts.append(request.message)
            return next(responses, ElicitResult(action="accept", content={},
                                               _meta={"approvals_reviewer": "auto_review"}))

        async with stdio_client(params) as (read, write), ClientSession(
            read, write, elicitation_callback=present_to_user,
            client_info=Implementation(name="independent-mcp-client", version="1.0"),
        ) as client:
            await client.initialize()
            resource = await client.call_tool("read_resource", {**creator, "kind": "workitem", "id": "w1"})
            self.assertFalse(resource.isError, resource.content)
            self.assertEqual(resource.structuredContent["data"]["title"], "Before")
            context = await client.call_tool("read_context", {**creator, "refs": [{"kind": "workitem", "id": "w1"}]})
            self.assertFalse(context.isError, context.content)
            self.assertEqual(context.structuredContent["objects"][0]["id"], "w1")
            changes = [
                {"kind": "workitem", "action": "update", "id": "w1", "data": {"title": "Reviewed"}},
                {"kind": "idea", "action": "update", "id": "i1", "data": {"title": "Reviewed idea"}},
            ]
            draft = await client.call_tool("prepare_changes", {**creator, "changes": changes})
            self.assertFalse(draft.isError, draft.content)
            plan = draft.structuredContent
            self.assertNotIn("review_command", plan)
            session = str(uuid4())
            args = {**creator, "session_id": session, "batch_id": plan["id"]}
            refreshed = await client.call_tool("bootstrap", {key: args[key] for key in creator})
            self.assertEqual(refreshed.structuredContent["approval_dialog"]["status"], "not_checked")
            self.assertIn({"id": plan["id"], "status": "pending"}, refreshed.structuredContent["pending"])

            for expected in ("decline", "cancel", "invalid_response"):
                response = await client.call_tool("review_changes", args)
                self.assertFalse(response.isError, response.content)
                self.assertEqual(response.structuredContent["approval"], expected)
                self.assertEqual(response.structuredContent["approval_dialog"]["status"], expected)
                self.assertFalse((self.store / "writes.log").exists())
            applied = await client.call_tool("review_changes", args)
            self.assertFalse(applied.isError, applied.content)
            self.assertEqual(applied.structuredContent["status"], "verified")
            after_review = (await client.call_tool("bootstrap", {key: args[key] for key in creator})).structuredContent
            self.assertEqual(after_review["approval_dialog"]["status"], "verified")
            self.assertEqual(len(prompts), 4)
            for message in prompts:
                self.assertNotIn(plan["confirmation"], message)
                self.assertNotIn("复制", message)
                self.assertIn(f'"id": "{plan["id"]}"', message)
                self.assertIn('"title": "Before"', message)
                self.assertIn('"title": "Reviewed idea"', message)
            result = await client.call_tool("batch_status", args)
            self.assertFalse(result.isError, result.content)
            status = result.structuredContent["batches"][0]
            self.assertEqual([row["write_hook"] for row in status["receipts"]], ["passed", "passed"])
            reconciled = (await client.call_tool("reconcile_batch", args)).structuredContent["batches"][0]
            self.assertEqual(reconciled, status)
            self.assertTrue((await client.call_tool("review_changes", args)).isError)
            self.assertEqual((self.store / "writes.log").read_text().splitlines(), ["workitem", "idea"])

    async def test_client_without_form_support_cannot_write(self):
        base = {"project": str(self.project), "session_id": str(uuid4())}
        params = self.approval_server()
        params.env = {**self.env, "PINGCODE_WORKFLOW_APPROVAL_MODE": "host"}
        async with stdio_client(params) as (read, write), ClientSession(read, write) as client:
            await client.initialize()
            probe = await client.call_tool("probe_approval", {"session_id": base["session_id"]})
            self.assertEqual(probe.structuredContent["status"], "unsupported")
            self.assertFalse(probe.structuredContent["form_advertised"])
            draft = await client.call_tool("prepare_changes", {**base, "changes": [
                {"kind": "workitem", "action": "update", "id": "w1", "data": {"title": "Reviewed"}},
            ]})
            args = {**base, "batch_id": draft.structuredContent["id"]}
            result = await client.call_tool("review_changes", args)
            self.assertEqual(result.structuredContent["approval"], "unavailable")
            self.assertEqual(result.structuredContent["approval_dialog"], probe.structuredContent)
            self.assertFalse((self.store / "writes.log").exists())
            fallback = await client.call_tool("authorization_guide", {
                "site": "https://tenant.pingcode.com", "open_page": True,
            })
            self.assertEqual(fallback.structuredContent["authorization_page"], "link_only")

    async def test_cleanup_resumes_after_a_new_approval_without_repeating_creation(self):
        base = {"project": str(self.project), "session_id": str(uuid4())}
        changes = [
            {"kind": "wiki-space", "action": "create", "data": {"name": "Temporary", "identifier": "MCP_RESUME",
                                                                 "scope_type": "user", "visibility": "private"}},
            {"kind": "wiki-space", "action": "delete_created", "data": {}},
        ]
        prompts = []

        async def present_form(context, request):
            self.assertEqual(request.requestedSchema, {"type": "object", "properties": {}})
            prompts.append(json.loads(request.message.split("\n", 1)[1]))
            return ElicitResult(action="decline" if len(prompts) == 2 else "accept")

        async with stdio_client(self.approval_server()) as (read, write), ClientSession(
            read, write, elicitation_callback=present_form
        ) as client:
            await client.initialize()
            draft = await client.call_tool("prepare_changes", {**base, "changes": changes})
            self.assertFalse(draft.isError, draft.content)
            batch = {**base, "batch_id": draft.structuredContent["id"]}
            fault = self.store / "space-create-readback-error"
            fault.touch()
            paused = await client.call_tool("review_changes", batch)
            self.assertEqual(paused.structuredContent["status"], "sent")
            fault.unlink()

            waiting_for_readback = await client.call_tool("review_changes", batch)
            self.assertTrue(waiting_for_readback.isError, waiting_for_readback.content)
            checked = await client.call_tool("reconcile_batch", batch)
            report = checked.structuredContent["batches"][0]
            self.assertEqual(report["status"], "partial")
            self.assertEqual(report["receipts"][0]["id"], "new-space")
            self.assertEqual([op["action"] for op in report["unattempted"]], ["delete_created"])

            declined = await client.call_tool("review_changes", batch)
            self.assertEqual(declined.structuredContent["approval"], "decline")
            self.assertEqual((self.store / "writes.log").read_text().splitlines(), ["space-create"])
            cleaned = await client.call_tool("review_changes", batch)
            self.assertFalse(cleaned.isError, cleaned.content)
            report = cleaned.structuredContent
            self.assertEqual(report["status"], "verified")
            self.assertEqual([row["id"] for row in report["receipts"]], ["new-space", "new-space"])
            self.assertEqual([row["write_hook"] for row in report["receipts"]], ["passed", "passed"])
            self.assertTrue((await client.call_tool("review_changes", batch)).isError)
        self.assertEqual((self.store / "writes.log").read_text().splitlines(), ["space-create", "space-delete new-space"])
        self.assertEqual([[op["action"] for op in form["operations"]] for form in prompts],
                         [["create", "delete_created"], ["delete_created"], ["delete_created"]])
        self.assertEqual([form["operations"][0]["id"] for form in prompts[1:]], ["new-space", "new-space"])

    async def test_approval_probe_reports_actual_round_trip_without_touching_pingcode(self):
        base = {"project": str(self.directory / "unbound"), "session_id": str(uuid4())}
        replies = iter(("decline", "cancel", "host_error", "invalid_response", "verified"))

        async def present_form(context, request):
            self.assertEqual(request.requestedSchema, {"type": "object", "properties": {}})
            self.assertIn("不会读取或修改 PingCode", request.message)
            self.assertNotIn("w1", request.message)
            reply = next(replies)
            if reply in {"decline", "cancel"}:
                return ElicitResult(action=reply)
            if reply == "host_error":
                return ErrorData(code=-32601, message="method not routed")
            return ElicitResult(action="accept", content={"unexpected": True} if reply == "invalid_response" else {})

        before = sorted(path.relative_to(self.store) for path in self.store.rglob("*"))
        params = self.approval_server()
        for round_number in (1, 2):
            async with stdio_client(params) as (read, write), ClientSession(
                read, write, elicitation_callback=present_form
            ) as client:
                await client.initialize()
                start = (await client.call_tool("bootstrap", base)).structuredContent["approval_dialog"]
                self.assertEqual(start["status"], "not_checked")
                self.assertTrue(start["form_advertised"])
                if round_number == 2:
                    break
                for expected in ("decline", "cancel", "host_error", "invalid_response", "verified"):
                    with self.subTest(expected=expected):
                        result = await client.call_tool("probe_approval", {"session_id": base["session_id"]})
                        self.assertFalse(result.isError, result.content)
                        self.assertEqual(result.structuredContent["status"], expected)
                        refreshed = (await client.call_tool("bootstrap", base)).structuredContent["approval_dialog"]
                        self.assertEqual(refreshed, result.structuredContent)
                another = (await client.call_tool("bootstrap", {**base, "session_id": str(uuid4())})).structuredContent
                self.assertEqual(another["approval_dialog"]["status"], "not_checked")
        self.assertEqual(sorted(path.relative_to(self.store) for path in self.store.rglob("*")), before)
        self.assertFalse((self.store / "writes.log").exists())

    async def test_testcase_write_and_failed_readback_recovery_through_mcp(self):
        session = str(uuid4())
        base = {"project": str(self.project), "session_id": session}

        async with stdio_client(self.approval_server()) as (read, write), ClientSession(
            read, write, elicitation_callback=self.accept_review
        ) as client:
            await client.initialize()
            step = {"step_id": "5cdca524cade3a112b063072", "description": "Open the game",
                    "is_group": False}
            plan = (await client.call_tool("prepare_changes", {**base, "changes": [{
                "kind": "testcase", "action": "update", "id": "case1",
                "data": {"steps": [{**step, "group_id": None, "expected_value": None}]},
            }]})).structuredContent
            self.assertEqual(plan["operations"][0]["data"]["steps"], [step])
            fault = self.store / "testcase-readback-error"
            fault.touch()
            args = {**base, "batch_id": plan["id"]}
            result = await self.approve(client, base, plan)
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
        ctx = {"project": str(self.project), "session_id": session}
        async with stdio_client(self.approval_server()) as (read, write), ClientSession(
            read, write, elicitation_callback=self.accept_review
        ) as client:
            await client.initialize()
            draft = (await client.call_tool("prepare_changes", {**ctx, "changes": [
                {"kind": "wiki-page", "action": "create", "data": {
                    "name": "CardLoop release notes", "space_id": "s1",
                    "format_type": "markdown", "content": "# Release notes",
                }},
            ]})).structuredContent
            self.assertFalse((self.store / "writes.log").exists())
            verified = await self.approve(client, ctx, draft)
            self.assertEqual(verified["status"], "verified")
            self.assertEqual(verified["receipts"][0]["id"], "new-page")
            self.assertEqual(verified["receipts"][0]["write_hook"], "passed")
            self.assertEqual((self.store / "writes.log").read_text().splitlines(), ["page"])

    async def test_personal_wiki_space_retest_through_mcp(self):
        session = str(uuid4())
        base = {"project": str(self.project), "session_id": session}
        changes = [
            {"kind": "wiki-space", "action": "delete", "id": "old-space", "data": {}},
            {"kind": "wiki-space", "action": "create", "data": {"name": "Temporary", "identifier": "MCP_TEMP",
                                                                 "scope_type": "user", "visibility": "private"}},
            {"kind": "wiki-space", "action": "delete_created", "data": {}},
        ]
        async with stdio_client(self.approval_server()) as (read, write), ClientSession(
            read, write, elicitation_callback=self.accept_review
        ) as client:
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
                    self.assertFalse((self.store / "writes.log").exists())
                    hide = self.store / "hide-deleted-spaces"
                    hide.touch()
                    paused = await self.approve(client, base, plan)
                    self.assertEqual(paused["status"], "sent")
                    self.assertEqual((self.store / "writes.log").read_text(), "space-delete old-space\n")
                    hide.unlink()
                    checked = await client.call_tool("reconcile_batch", args)
                    self.assertEqual(checked.structuredContent["batches"][0]["status"], "partial")
                else:
                    (self.store / "deny-space-create").touch()
                result = await self.approve(client, base, plan)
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
