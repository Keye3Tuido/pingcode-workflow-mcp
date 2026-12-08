import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
import hooks
import install_hooks
import workflow


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.engine = workflow.Workflow(self.root, self.root / "state", "test", "session")
        self.engine.bind({
            "base_url": "https://open.pingcode.com",
            "watch": {"wiki-page": ["page1"], "workitem": ["item1"]},
            "targets": {"workitem": ["item1"], "wiki-page": ["page1"]},
            "parents": {}
        })
        self.remote = {"id": "item1", "title": "old"}
        remote = patch.object(self.engine, "pc", side_effect=self.pc)
        self.mock_pc = remote.start()
        self.addCleanup(remote.stop)

    def pc(self, args, payload=None, timeout=12, base_url=None):
        if "update" in args:
            self.remote.update(payload)
        return self.remote.copy()

    def plan(self):
        return self.engine.prepare({"kind": "workitem", "action": "update",
                                    "id": "item1", "data": {"title": "new"}})

    def test_refresh_reports_changes(self):
        self.assertEqual(len(self.engine.refresh()["changes"]), 2)
        self.assertEqual(self.engine.refresh()["changes"], [])
        self.remote["title"] = "changed"
        self.assertEqual(len(self.engine.refresh()["changes"]), 2)

    def test_context_reads_allow_a_slow_work_item(self):
        def read(args, payload=None, timeout=12):
            if timeout < 9:
                raise workflow.WorkflowError("simulated timeout")
            return {"id": "item1", "title": "old"}

        with patch.object(self.engine, "pc", side_effect=read):
            self.assertEqual(self.engine.refresh()["errors"], [])
            context = self.engine.context(refs=[{"kind": "workitem", "id": "item1"}])
            self.assertEqual(context["objects"][0]["title"], "old")

    def test_exact_confirmation_is_required_and_consumed(self):
        plan = self.plan()
        batch = plan["id"]
        with self.assertRaises(workflow.WorkflowError):
            self.engine.apply(batch)
        self.assertFalse(self.engine.confirm("prefix " + plan["confirmation"]))
        self.assertTrue(self.engine.confirm(plan["confirmation"]))
        self.assertEqual(self.engine.apply(batch)["status"], "verified")
        with self.assertRaises(workflow.WorkflowError):
            self.engine.apply(batch)
        self.assertEqual(self.remote["title"], "new")

    def test_conflict_does_not_write(self):
        plan = self.plan()
        self.engine.confirm(plan["confirmation"])
        self.remote["title"] = "human"
        self.assertEqual(self.engine.apply(plan["id"])["status"], "conflict")
        self.assertEqual(self.remote["title"], "human")

    def test_create_and_delete_uses_only_verified_created_id(self):
        config = self.engine.config()
        config["parents"]["workitem"] = ["project1"]
        self.engine.bind(config)
        fields = {"project_id": "project1", "type_id": "task", "title": "[流程演练] 临时任务"}
        changes = [
            {"kind": "workitem", "action": "create", "data": fields},
            {"kind": "workitem", "action": "delete_created", "data": {}},
        ]
        remote = {"id": "created1", **fields, "is_deleted": 0}
        calls = []

        def pc(args, payload=None, **kwargs):
            if args[:3] == ["pjm", "project", "get"]:
                return {"id": "project1"}
            if args[2] == "create":
                calls.append("create")
            if args[2] == "delete":
                self.assertEqual(args[3], "created1")
                self.assertIsNone(payload)
                calls.append("delete")
                remote["is_deleted"] = 1
            return remote.copy()

        with patch.object(self.engine, "pc", side_effect=pc):
            with self.assertRaises(workflow.WorkflowError):
                self.engine.prepare([changes[1]])
            with self.assertRaises(workflow.WorkflowError):
                self.engine.prepare([changes[0], {**changes[1], "id": "item1"}])
            preview = self.engine.prepare(changes)
            with self.assertRaises(workflow.WorkflowError):
                self.engine.apply(preview["id"])
            self.assertEqual(calls, [])
            self.engine.confirm(preview["confirmation"])
            result = self.engine.apply(preview["id"])
            self.assertEqual(result["status"], "verified")
            self.assertEqual([row["id"] for row in result["receipts"]], ["created1", "created1"])
            self.assertTrue(all(row["write_hook"] == "passed" for row in result["receipts"]))
            self.assertEqual(calls, ["create", "delete"])

            remote.update(id="unexpected", is_deleted=0)
            draft = self.engine.prepare(changes)
            self.engine.confirm(draft["confirmation"])
            with patch.object(self.engine, "verify", side_effect=workflow.WorkflowError("could not verify creation")):
                skipped = self.engine.apply(draft["id"])
            self.assertEqual(skipped["status"], "sent")
            self.assertEqual(skipped["unattempted"][0]["action"], "delete_created")
            self.assertEqual(calls, ["create", "delete", "create"])

    def test_test_run_validates_status_and_reads_back_latest_history(self):
        config = self.engine.config()
        config["targets"]["testrun"] = ["run1"]
        self.engine.bind(config)
        run = {"id": "run1", "library": {"id": "library1"}, "latest_executed_status": {"id": "failed"}}
        history = [{"executed_at": 100, "remark": "previous", "executed_status": {"id": "failed"}}]

        def pc(args, payload=None, **kwargs):
            if args[1:3] == ["testrun-status", "list-for-library"]:
                self.assertEqual(args[3:5], ["--library-id", "library1"])
                return {"values": [{"id": "passed"}]}
            if args[2] == "histories":
                return {"values": history}
            if args[2] == "update":
                run["latest_executed_status"] = {"id": payload["status_id"]}
                history.append({"executed_at": 200, "remark": payload["remark"],
                                "executed_status": {"id": payload["status_id"]}})
            return run

        change = {"kind": "testrun", "action": "update", "id": "run1",
                  "data": {"status_id": "passed", "remark": "retested"}}
        with patch.object(self.engine, "pc", side_effect=pc):
            with self.assertRaisesRegex(workflow.WorkflowError, "没有对应的执行结果状态"):
                self.engine.prepare({**change, "data": {"status_id": "foreign"}})
            preview = self.engine.prepare(change)
            self.assertEqual(preview["operations"][0]["before"], {"status_id": "failed", "remark": "previous"})
            self.engine.confirm(preview["confirmation"])
            self.assertEqual(self.engine.apply(preview["id"])["status"], "verified")

    def test_raw_native_write_is_blocked_but_read_is_allowed(self):
        self.assertTrue(workflow.protected_command("pc pjm workitem update A --data @-"))
        self.assertTrue(workflow.protected_command("command /usr/local/bin/pc ship ticket create --data @-"))
        self.assertTrue(workflow.protected_command("curl -X PATCH https://pc.example.org/v2/pjm/workitems/A",
                                                   "pc.example.org"))
        self.assertTrue(workflow.protected_command("python3 /tmp/workflow.py --session s review batch"))
        self.assertFalse(workflow.protected_command("pc pjm workitem get A"))
        self.assertFalse(workflow.protected_command("pc pjm workitem get A | jq .id"))
        self.assertTrue(workflow.protected_command("pc pjm workitem get A; pc pjm workitem update A"))
        self.assertFalse(workflow.protected_command("curl https://open.pingcode.com/v2/pjm/projects"))
        self.assertFalse(workflow.protected_command("curl https://example.org"))

    def test_non_write_events_have_no_side_effects(self):
        for name in ("SessionStart", "UserPromptSubmit"):
            event = {"hook_event_name": name, "cwd": str(self.root), "session_id": "new-session"}
            self.assertEqual(hooks.handle("codex", event, self.engine.home), {})
        self.mock_pc.assert_not_called()

    def test_comments_change_without_resource_edit(self):
        config = self.engine.config()
        config["comments"] = {"workitem": ["item1"]}
        self.engine.bind(config)
        comments = []

        def read(args, **kwargs):
            return {"values": list(comments)} if args[:2] == ["comments", "list"] else self.pc(args, **kwargs)

        with patch.object(self.engine, "pc", side_effect=read):
            self.engine.refresh()
            comments.append({"id": "note1"})
            self.assertEqual(self.engine.refresh()["changes"], [
                {"action": "comments", "kind": "workitem", "id": "item1", "change": "updated"}
            ])

    def test_confirmation_requires_latest_real_user_message(self):
        session = "b23b8038-ef14-4c2e-8d35-1bb684938bc1"
        transcript = self.root / f"{session}.jsonl"
        engine = workflow.Workflow(self.root, self.engine.home, "claude-code", session)
        with patch.object(workflow.Workflow, "pc", side_effect=self.pc):
            plan = engine.prepare({"kind": "workitem", "action": "update", "id": "item1",
                                   "data": {"title": "confirmed by user"}})
            event = {"hook_event_name": "PreToolUse", "cwd": str(self.root), "session_id": session,
                     "transcript_path": str(transcript), "tool_name": "mcp__pingcode_workflow_mcp__apply_changes",
                     "tool_input": {"project": str(self.root), "host": "claude-code", "session_id": session,
                                    "batch_id": plan["id"]}}
            user = {"type": "user", "sessionId": session, "message": {"role": "user", "content": plan["confirmation"]}}
            transcript.write_text(json.dumps({**user, "isMeta": True}) + "\n")
            self.assertEqual(hooks.handle("claude-code", event, engine.home)["hookSpecificOutput"]["permissionDecision"], "deny")
            newer = {**user, "message": {"role": "user", "content": "取消"}}
            transcript.write_text(json.dumps(user) + "\n" + json.dumps(newer) + "\n")
            self.assertEqual(hooks.handle("claude-code", event, engine.home)["hookSpecificOutput"]["permissionDecision"], "deny")
            transcript.write_text(json.dumps(user) + "\n")
            self.assertEqual(hooks.handle("claude-code", event, engine.home), {})
            with self.assertRaisesRegex(workflow.WorkflowError, "PreToolUse"):
                engine.apply(plan["id"], "cli")
            result = engine.apply(plan["id"], "mcp")
            self.assertEqual(result["status"], "verified")
            self.assertEqual(result["receipts"][0]["write_hook"], "passed")

    def test_push_requires_exact_commit_destination_confirmation(self):
        host = "codex"
        session = "b23b8038-ef14-4c2e-8d35-1bb684938bc1"
        head = "a" * 40
        transcript = self.root / f"{session}.jsonl"
        event = {"hook_event_name": "PreToolUse", "cwd": str(self.root), "session_id": session,
                 "transcript_path": str(transcript), "tool_name": "Bash",
                 "tool_input": {"command": f"git push origin {head}:refs/heads/main"}}
        (self.root / ".git").mkdir()
        transcript.touch()

        def git(command, **kwargs):
            values = {"rev-parse": head, "check-ref-format": "", "remote": "https://example.invalid/repo"}
            return subprocess.CompletedProcess(command, 0, values[command[3]], "")

        with patch.object(hooks.subprocess, "run", side_effect=git):
            blocked = hooks.handle(host, event, self.engine.home)
            reason = blocked["hookSpecificOutput"]["permissionDecisionReason"]
            confirmation = "确认 Git 推送 " + reason.rsplit(" ", 1)[1]
            row = {"type": "response_item", "payload": {"type": "message", "role": "user",
                   "content": [{"type": "input_text", "text": confirmation}]}}
            transcript.write_text(json.dumps(row) + "\n")
            self.assertEqual(hooks.handle(host, event, self.engine.home), {})
            self.assertEqual(hooks.handle(host, event, self.engine.home)["hookSpecificOutput"]["permissionDecision"], "deny")
            combined = {**event, "tool_input": {"command": event["tool_input"]["command"] + " | cat"}}
            self.assertEqual(hooks.handle(host, combined, self.engine.home)["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_per_write_hook_can_stop_remaining_batch(self):
        plan = self.engine.prepare([
            {"kind": "workitem", "action": "update", "id": "item1", "data": {"title": "new"}},
            {"kind": "workitem", "action": "comment", "id": "item1", "data": {"content": "comment"}},
        ])
        self.assertIn(plan["confirmation"], plan["confirmation_markdown"])
        self.engine.confirm(plan["confirmation"])
        gate = self.engine.before_write_hook

        def check(batch, index, operation, receipt):
            if index == 1:
                raise workflow.WorkflowError("simulated write hook failure")
            return gate(batch, index, operation, receipt)

        with patch.object(self.engine, "before_write_hook", side_effect=check) as hook:
            result = self.engine.apply(plan["id"])
        self.assertEqual(hook.call_count, 2)
        self.assertEqual([row["status"] for row in result["receipts"]], ["verified", "hook_blocked"])
        self.assertFalse(any(call.args[0][:2] == ["comments", "create"] for call in self.mock_pc.call_args_list))

    def test_reconcile_recovers_readback_without_repeating_write(self):
        plan = self.plan()
        self.engine.confirm(plan["confirmation"])
        pending = workflow.WorkflowError("readback unavailable")
        with patch.object(self.engine, "verify", side_effect=pending):
            self.assertEqual(self.engine.apply(plan["id"])["status"], "sent")
        result = self.engine.reconcile(plan["id"])
        self.assertEqual(result["batches"][0]["status"], "verified")
        writes = [call for call in self.mock_pc.call_args_list if "update" in call.args[0]]
        self.assertEqual(len(writes), 1)

    def test_project_lock_prevents_a_second_executor(self):
        plan = self.plan()
        self.engine.confirm(plan["confirmation"])
        with self.engine.lock("execution", blocking=False):
            with self.assertRaises(workflow.WorkflowError):
                self.engine.apply(plan["id"])
        self.assertEqual(self.engine.apply(plan["id"])["status"], "verified")

    def test_generic_review_requires_terminal_and_exact_confirmation(self):
        engine = workflow.Workflow(self.root, self.engine.home, "generic", "portable")
        with patch.object(workflow.Workflow, "pc", side_effect=self.pc):
            plan = engine.prepare({"kind": "workitem", "action": "update", "id": "item1",
                                   "data": {"title": "confirmed in terminal"}})
            with patch.object(sys.stdin, "isatty", return_value=False):
                with self.assertRaises(workflow.WorkflowError):
                    engine.review(plan["id"])
            with (patch.object(sys.stdin, "isatty", return_value=True),
                  patch.object(sys.stdout, "isatty", return_value=True),
                  patch("builtins.print") as preview):
                with patch("builtins.input", return_value="confirm"):
                    with self.assertRaises(workflow.WorkflowError):
                        engine.review(plan["id"])
                self.assertEqual(self.remote["title"], "old")
                rendered = json.loads(preview.call_args.args[0])
                self.assertEqual(rendered["operations"][0]["before"], {"title": "old"})
                with patch("builtins.input", return_value=plan["confirmation"]):
                    self.assertEqual(engine.review(plan["id"])["status"], "verified")

    def test_installer_preserves_hooks_and_executes_both_host_adapters(self):
        previous_group = {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo existing"}]}
        for host in ("codex", "claude-code"):
            with self.subTest(host=host):
                path = self.root / (host + ".json")
                path.write_text(json.dumps({"hooks": {"PreToolUse": [previous_group],
                    "UserPromptSubmit": [{"hooks": [{"type": "command",
                        "command": f"{self.engine.home}/hooks/old runpy.run_path"}]}],
                    "SessionStart": [previous_group]}, "existing": True}))
                self.assertTrue(install_hooks.register(host, path, self.engine.home)["changed"])
                self.assertFalse(install_hooks.register(host, path, self.engine.home)["changed"])
                config = json.loads(path.read_text())
                self.assertTrue(config["existing"])
                self.assertEqual(config["hooks"]["SessionStart"], [previous_group])
                if host == "codex":
                    self.assertEqual(len(config["hooks"]["UserPromptSubmit"]), 1)
                    self.assertEqual(config["hooks"]["UserPromptSubmit"][0]["hooks"][0]["statusMessage"],
                                     install_hooks.HOOK_ID)
                else:
                    self.assertNotIn("UserPromptSubmit", config["hooks"])
                self.assertEqual(config["hooks"]["PreToolUse"][0], previous_group)
                command = config["hooks"]["PreToolUse"][1]["hooks"][0]["command"]
                field = "cmd" if host == "codex" else "command"
                event = {"hook_event_name": "PreToolUse", "tool_input": {field: "echo pingcode-workflow-probe"}}
                result = subprocess.run(command, shell=True, input=json.dumps(event),
                                        capture_output=True, text=True, check=True)
                self.assertEqual(json.loads(result.stdout)["hookSpecificOutput"]["permissionDecision"], "deny")
