import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
import workflow


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.engine = workflow.Workflow(self.root, self.root / "state")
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

    def test_cli_validation_error_retains_api_diagnostics_in_receipt(self):
        result = subprocess.CompletedProcess([], 1, "", 'Error: API returned error status 400: '
            '{"code":123456,"message":"steps[2].step_id has invalid format",'
            '"request_id":"req-123","access_token":"secret-token-1234"}')
        with patch.object(workflow.subprocess, "run", return_value=result):
            with self.assertRaises(workflow.PingCodeHTTPError) as failure:
                workflow.Workflow.pc(self.engine, ["testhub", "testcase", "update", "case1"])
        receipt = self.engine.write_failure({}, failure.exception)
        self.assertEqual(receipt["http_status"], 400)
        self.assertEqual(receipt["api_code"], "123456")
        self.assertEqual(receipt["api_message"], "steps[2].step_id has invalid format")
        self.assertEqual(receipt["request_id"], "req-123")
        self.assertNotIn("secret-token-1234", json.dumps(receipt))

    def test_cli_diagnostics_does_not_keep_unstructured_body_or_echoed_credentials(self):
        for body in ("<html>private proxy body</html>",
                     '{"message":"Authorization: Bearer secret-token-1234"}'):
            result = subprocess.CompletedProcess([], 1, "", "Error: API returned error status 400: " + body)
            with patch.object(workflow.subprocess, "run", return_value=result):
                with self.assertRaises(workflow.PingCodeHTTPError) as failure:
                    workflow.Workflow.pc(self.engine, ["testhub", "testcase", "update", "case1"])
            receipt = self.engine.write_failure({}, failure.exception)
            self.assertEqual(receipt["http_status"], 400)
            self.assertNotIn("api_message", receipt)
            self.assertNotIn("secret-token-1234", json.dumps(receipt))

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
        for invalid in ("", "prefix " + plan["confirmation"], plan["confirmation"][:-12] + "0" * 12):
            with self.assertRaises(workflow.WorkflowError):
                self.engine.apply_dialog_confirmation(batch, invalid)
        self.assertEqual(self.remote["title"], "old")
        self.assertEqual(self.engine.apply_dialog_confirmation(batch, plan["confirmation"])["status"], "verified")
        with self.assertRaises(workflow.WorkflowError):
            self.engine.apply_dialog_confirmation(batch, plan["confirmation"])
        self.assertEqual(self.remote["title"], "new")

    def test_previous_approval_format_requires_a_new_preview(self):
        with patch.object(workflow, "APPROVAL_VERSION", workflow.APPROVAL_VERSION - 1):
            previous = self.plan()
        self.assertNotIn({"id": previous["id"], "status": "pending"}, self.engine.refresh()["pending"])
        with self.assertRaises(workflow.WorkflowError):
            self.engine.apply_dialog_confirmation(previous["id"], previous["confirmation"])
        current = self.plan()
        self.assertEqual(self.engine.review_preview(current["id"])["confirmation"], current["confirmation"])

    def test_binding_changes_remove_stale_pending_previews(self):
        preview = self.plan()
        self.assertIn({"id": preview["id"], "status": "pending"}, self.engine.refresh(reuse=True)["pending"])
        config = self.engine.config()
        config["watch"].pop("wiki-page")
        self.engine.bind(config)
        self.assertNotIn({"id": preview["id"], "status": "pending"}, self.engine.refresh(reuse=True)["pending"])
        with self.assertRaises(workflow.WorkflowError):
            self.engine.apply_dialog_confirmation(preview["id"], preview["confirmation"])

    def test_conflict_does_not_write(self):
        plan = self.plan()

        self.remote["title"] = "human"
        self.assertEqual(self.engine.apply_dialog_confirmation(plan["id"], plan["confirmation"])["status"], "conflict")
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
                self.assertEqual(args[3], remote["id"])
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
                self.engine.apply_dialog_confirmation(preview["id"], "")
            self.assertEqual(calls, [])

            result = self.engine.apply_dialog_confirmation(preview["id"], preview["confirmation"])
            self.assertEqual(result["status"], "verified")
            self.assertEqual([row["id"] for row in result["receipts"]], ["created1", "created1"])
            self.assertTrue(all(row["write_hook"] == "passed" for row in result["receipts"]))
            self.assertEqual(calls, ["create", "delete"])

            remote.update(id="created2", is_deleted=0)
            draft = self.engine.prepare(changes)

            with patch.object(self.engine, "verify", side_effect=workflow.WorkflowError("could not verify creation")):
                skipped = self.engine.apply_dialog_confirmation(draft["id"], draft["confirmation"])
            self.assertEqual(skipped["status"], "sent")
            self.assertEqual(skipped["unattempted"][0]["action"], "delete_created")
            self.assertEqual(calls, ["create", "delete", "create"])
            reconciled = self.engine.reconcile(draft["id"])["batches"][0]
            self.assertEqual(reconciled["status"], "partial")
            self.assertEqual(reconciled["receipts"][0]["status"], "verified")
            self.assertEqual(reconciled["unattempted"][0]["action"], "delete_created")
            self.assertEqual(calls, ["create", "delete", "create"])
            with self.engine.transaction() as state:
                state["batches"][draft["id"]]["status"] = "verified"
            self.assertEqual(self.engine.status(draft["id"])["batches"][0]["status"], "partial")
            recovered = self.engine.apply_dialog_confirmation(draft["id"], draft["confirmation"])
            self.assertEqual(recovered["status"], "verified")
            self.assertEqual([row["id"] for row in recovered["receipts"]], ["created2", "created2"])
            self.assertEqual(calls, ["create", "delete", "create", "delete"])

    def test_personal_wiki_space_cleanup_and_retest(self):
        config = self.engine.config()
        config["targets"]["wiki-space"] = ["old-space"]
        self.engine.bind(config)
        fields = {"name": "临时空间", "identifier": "MCP_TEST", "scope_type": "user", "visibility": "private"}
        spaces = {"old-space": {**fields, "id": "old-space", "identifier": "OLD_TEST",
                                "scope_id": "owner", "members": [{"id": "owner", "type": "user"}]}}
        homepage = {"id": "home", "name": "主页", "parent": None, "created_at": 1, "updated_at": 1}
        welcome = ("欢迎进入空间，您可以通过以下方式快速开始：\r\n\r\n"
                   "- 点击右上角的  `编辑`  图标按钮，开始定义自己的主页\r\n"
                   "- 点击左上角的  `新建`  图标按钮，创建新的页面\r\n\r\n\r\n\r\n\r\n"
                   "![image.png](./static/wiki/assets/images/space/page/wiki-scene.png)\r\n\r\n\r\n\r\n"
                   "为了您更好的使用空间，这里有几个小tips:\r\n\r\n"
                   "1. 每个空间都有一个  `主页`  \u200b页面，您可以修改主页内容，但不能删除它\r\n"
                   "1. 为了使您的文档更有层次，建议使用左侧的页面树，定义好目录结构\r\n\r\n\r\n")
        self.assertEqual(workflow.digest(welcome), "da7a536f4b0a62aac7927254636bc5bcbcc41bebca0212225752e0203fd30d07")
        content = welcome
        writes = []
        deny_create = False
        expose_deleted = False
        deleted = {}

        def pc(args, payload=None, **kwargs):
            if args[:3] == ["wiki", "space", "list"]:
                records = list(deleted.values()) if expose_deleted else []
                return {"total": len(records), "values": records}
            if args[:3] == ["wiki", "page", "list"]:
                values = [homepage] if args[4] == "old-space" else []
                return {"total": len(values), "values": values}
            if args[:3] == ["wiki", "page", "get-content"]:
                return {"id": "home", "content": content}
            if args[2] == "get":
                if args[3] not in spaces:
                    raise workflow.PingCodeHTTPError(400, "100901")
                return spaces[args[3]].copy()
            if args[2] == "create":
                writes.append(("create", payload))
                if deny_create:
                    raise workflow.PingCodeHTTPError(403)
                spaces["new-space"] = {**payload, "id": "new-space", "scope_id": "owner",
                                       "members": [{"id": "owner", "type": "user"}]}
                return {"id": "new-space"}
            if args[2] == "delete":
                writes.append(("delete", args[3]))
                self.assertIsNone(payload)
                deleted[args[3]] = {**spaces.pop(args[3]), "is_deleted": 1}
                return None
            self.fail(f"unexpected call: {args}")

        delete = {"kind": "wiki-space", "action": "delete", "id": "old-space", "data": {}}
        create = {"kind": "wiki-space", "action": "create", "data": fields}
        cleanup = {"kind": "wiki-space", "action": "delete_created", "data": {}}
        with patch.object(self.engine, "pc", side_effect=pc):
            with self.assertRaisesRegex(workflow.WorkflowError, "个人私有空间"):
                self.engine.prepare({**create, "data": {**fields, "scope_type": "organization"}})
            with self.assertRaisesRegex(workflow.WorkflowError, "绑定"):
                self.engine.prepare({**delete, "id": "unbound-space"})
            content = welcome + "# 项目交付资料"
            with self.assertRaisesRegex(workflow.WorkflowError, "默认首页正文"):
                self.engine.prepare([delete, create, cleanup])
            content = welcome.replace("\r\n", "\n")
            plan = self.engine.prepare([delete, create, cleanup])
            self.assertEqual(writes, [])
            self.assertEqual(plan["operations"][0]["before"]["homepage"]["id"], "home")
            self.assertEqual(plan["operations"][2]["from_operation"], 2)
            content += "# 项目交付资料"

            self.assertEqual(self.engine.apply_dialog_confirmation(plan["id"], plan["confirmation"])["status"], "conflict")
            self.assertEqual(writes, [])
            content = welcome
            plan = self.engine.prepare([delete, create, cleanup])

            result = self.engine.apply_dialog_confirmation(plan["id"], plan["confirmation"])
            self.assertEqual(result["status"], "sent")
            self.assertEqual(writes, [("delete", "old-space")])
            with self.assertRaises(workflow.WorkflowError):
                self.engine.apply_dialog_confirmation(plan["id"], plan["confirmation"])
            expose_deleted = True
            self.assertEqual(self.engine.reconcile(plan["id"])["batches"][0]["status"], "partial")
            result = self.engine.apply_dialog_confirmation(plan["id"], plan["confirmation"])
            self.assertEqual(result["status"], "verified")
            self.assertTrue(all(row["write_hook"] == "passed" for row in result["receipts"]))
            self.assertEqual(writes, [("delete", "old-space"), ("create", fields), ("delete", "new-space")])
            deny_create = True
            plan = self.engine.prepare([create, cleanup])

            result = self.engine.apply_dialog_confirmation(plan["id"], plan["confirmation"])
            self.assertEqual(result["status"], "rejected")
            self.assertEqual(result["receipts"][0]["http_status"], 403)
            self.assertEqual(result["unattempted"][0]["action"], "delete_created")
            self.assertEqual(writes[-1], ("create", fields))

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

            self.assertEqual(self.engine.apply_dialog_confirmation(preview["id"], preview["confirmation"])["status"], "verified")

    def test_testcase_steps_round_trip_with_ungrouped_step(self):
        config = self.engine.config()
        config["parents"]["testcase"] = ["library1"]
        config["targets"]["testcase"] = ["case1"]
        self.engine.bind(config)
        steps = [
            {"step_id": "step1", "description": "Open the game", "is_group": False,
             "expected_value": "The game opens", "group_id": None},
            {"step_id": "group1", "description": "Regression checks", "is_group": True, "expected_value": None},
            {"step_id": "step2", "description": "Start a run", "is_group": False,
             "expected_value": "The level starts", "group_id": "group1"},
        ]
        records = {"case1": {"id": "case1", "title": "Original", "steps": []}}

        def pc(args, payload=None, **kwargs):
            if args[:3] == ["testhub", "library", "get"]:
                return {"id": "library1"}
            action = args[2]
            if action == "get":
                return records[args[3]].copy()
            self.assertNotIn("group_id", payload["steps"][0])
            self.assertNotIn("expected_value", payload["steps"][1])
            self.assertEqual(payload["steps"][2]["group_id"], "group1")
            ident = "case2" if action == "create" else args[3]
            record = records.setdefault(ident, {"id": ident, "library": {"id": "library1"}})
            record.update(payload)
            record["steps"] = [{"group_id": None, **step} for step in payload["steps"]]
            record["steps"][1]["expected_value"] = None
            return record.copy()

        changes = [
            {"kind": "testcase", "action": "update", "id": "case1", "data": {"steps": steps}},
            {"kind": "testcase", "action": "create", "data": {
                "library_id": "library1", "title": "New case", "steps": steps}},
        ]
        with patch.object(self.engine, "pc", side_effect=pc):
            preview = self.engine.prepare(changes)
            self.assertNotIn("group_id", preview["operations"][0]["data"]["steps"][0])

            self.assertEqual(self.engine.apply_dialog_confirmation(preview["id"], preview["confirmation"])["status"], "verified")

            self.assertEqual(self.engine.prepare(changes[:1])["status"], "no_change")

            records["case1"]["steps"][2]["group_id"] = "another-group"
            with self.assertRaisesRegex(workflow.WorkflowError, "远端回读未匹配预期值"):
                self.engine.verify(preview["operations"][0], "case1")

    def test_testcase_rejects_invalid_requests_before_calling_cli(self):
        group = {"step_id": "group1", "is_group": True, "description": "Checks"}
        step = {"step_id": "step1", "is_group": False, "description": "Start"}
        bad_fields = [
            ({"steps": None}, "steps"),
            ({"steps": [42]}, "steps[0]"),
            ({"steps": [{**step, "expectedValue": "Start"}]}, "steps[0].expectedValue"),
            ({"steps": [{**step, "step_id": 42}]}, "step_id"),
            ({"steps": [{**step, "is_group": "false"}]}, "is_group"),
            ({"steps": [{**step, "description": ["Start"]}]}, "description"),
            ({"steps": [{**step, "expected_value": 42}]}, "expected_value"),
            ({"steps": [{**step, "group_id": 42}]}, "group_id"),
            ({"steps": [step, step]}, "step_id"),
            ({"steps": [step, {**group, "group_id": "step1"}]}, "group_id"),
            ({"steps": [{**step, "group_id": "missing"}]}, "group_id"),
            ({"steps": [group, {**step, "group_id": ""}]}, "group_id"),
            ({"title": "   "}, "title"),
            ({"precondition": {}}, "precondition"),
        ]
        for data, field in bad_fields:
            with self.subTest(data=data):
                with self.assertRaises(workflow.WorkflowError) as error:
                    self.engine.prepare({"kind": "testcase", "action": "update", "id": "case1",
                                         "data": data})
                self.assertIn(field, str(error.exception))
        self.mock_pc.assert_not_called()

    def test_testcase_explicit_empty_steps_replace_the_whole_list(self):
        config = self.engine.config()
        config["targets"]["testcase"] = ["case1"]
        self.engine.bind(config)
        record = {"id": "case1", "steps": [
            {"step_id": "5cdca524cade3a112b063072", "description": "Start", "is_group": False},
        ]}

        def pc(args, payload=None, **kwargs):
            if args[2] == "update":
                self.assertEqual(payload, {"steps": []})
                record.update(payload)
            return record.copy()

        with patch.object(self.engine, "pc", side_effect=pc):
            plan = self.engine.prepare({"kind": "testcase", "action": "update", "id": "case1",
                                        "data": {"steps": []}})
            self.assertEqual(len(plan["operations"][0]["before"]["steps"]), 1)

            self.assertEqual(self.engine.apply_dialog_confirmation(plan["id"], plan["confirmation"])["status"], "verified")
            self.assertEqual(record["steps"], [])

    def test_testcase_write_ignores_only_optional_null_representation_changes(self):
        config = self.engine.config()
        config["targets"]["testcase"] = ["case1"]
        self.engine.bind(config)
        for changed_description, expected_status in ((False, "verified"), (True, "conflict")):
            with self.subTest(changed_description=changed_description):
                old_step = {"step_id": "step1", "description": "Before", "is_group": False}
                record = {"id": "case1", "steps": [{**old_step, "group_id": None, "expected_value": None}]}

                def pc(args, payload=None, **kwargs):
                    if payload is not None:
                        record.update(payload)
                    return record.copy()

                with patch.object(self.engine, "pc", side_effect=pc) as mock_pc:
                    plan = self.engine.prepare({"kind": "testcase", "action": "update", "id": "case1",
                                                "data": {"steps": [{**old_step, "description": "After"}]}})

                    record["steps"] = [{**old_step, "description": "Concurrent edit"}] if changed_description else [old_step]
                    result = self.engine.apply_dialog_confirmation(plan["id"], plan["confirmation"])
                    self.assertEqual(result["status"], expected_status)
                    self.assertEqual(sum(call.args[0][2] == "update" for call in mock_pc.call_args_list),
                                     0 if changed_description else 1)

    def test_testcase_preview_with_legacy_step_payload_requires_new_confirmation(self):
        config = self.engine.config()
        config["targets"]["testcase"] = ["case1"]
        self.engine.bind(config)
        changes = {"kind": "testcase", "action": "update", "id": "case1",
                   "data": {"steps": [{"step_id": "step1", "is_group": False, "group_id": None}]}}
        with patch.object(self.engine, "pc", return_value={"id": "case1", "steps": []}) as pc:
            with patch.object(workflow, "testcase_steps", side_effect=lambda steps: steps):
                preview = self.engine.prepare(changes)

            batch = self.engine.apply_dialog_confirmation(preview["id"], preview["confirmation"])
            self.assertEqual(batch["status"], "conflict")
            self.assertIn("重新预览", batch["receipts"][0]["reason"])
            self.assertTrue(all(call.args[0][2] == "get" for call in pc.call_args_list))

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

    def test_per_write_hook_can_stop_remaining_batch(self):
        plan = self.engine.prepare([
            {"kind": "workitem", "action": "update", "id": "item1", "data": {"title": "new"}},
            {"kind": "workitem", "action": "comment", "id": "item1", "data": {"content": "comment"}},
        ])
        self.assertIn(plan["confirmation"], plan["confirmation_markdown"])

        gate = self.engine.before_write_hook

        def check(batch, index, operation, receipt):
            if index == 1:
                raise workflow.WorkflowError("simulated write hook failure")
            return gate(batch, index, operation, receipt)

        with patch.object(self.engine, "before_write_hook", side_effect=check) as hook:
            result = self.engine.apply_dialog_confirmation(plan["id"], plan["confirmation"])
        self.assertEqual(hook.call_count, 2)
        self.assertEqual([row["status"] for row in result["receipts"]], ["verified", "hook_blocked"])
        self.assertFalse(any(call.args[0][:2] == ["comments", "create"] for call in self.mock_pc.call_args_list))

    def test_reconcile_recovers_readback_without_repeating_write(self):
        plan = self.plan()

        pending = workflow.PingCodeHTTPError(503, "123456", "Readback unavailable", "req-123")
        with patch.object(self.engine, "verify", side_effect=pending):
            sent = self.engine.apply_dialog_confirmation(plan["id"], plan["confirmation"])
            self.assertEqual(sent["status"], "sent")
            receipt = sent["receipts"][0]
            self.assertEqual(receipt["http_status"], 503)
            self.assertEqual(receipt["api_code"], "123456")
            self.assertEqual(receipt["api_message"], "Readback unavailable")
            self.assertEqual(receipt["request_id"], "req-123")
        result = self.engine.reconcile(plan["id"])
        self.assertEqual(result["batches"][0]["status"], "verified")
        self.assertNotIn("reason", result["batches"][0]["receipts"][0])
        self.assertNotIn("http_status", result["batches"][0]["receipts"][0])
        writes = [call for call in self.mock_pc.call_args_list if "update" in call.args[0]]
        self.assertEqual(len(writes), 1)

    def test_reconcile_recovers_interruption_before_dispatch(self):
        for checkpoint in ("running", "checking", "between_operations"):
            with self.subTest(checkpoint=checkpoint):
                self.remote["title"] = "old"
                self.mock_pc.reset_mock()
                plan = self.engine.prepare([
                    {"kind": "workitem", "action": "update", "id": "item1", "data": {"title": "new"}},
                    {"kind": "workitem", "action": "comment", "id": "item1", "data": {"content": "next"}},
                ])

                if checkpoint == "running":
                    with patch.object(self.engine, "record", side_effect=KeyboardInterrupt):
                        with self.assertRaises(KeyboardInterrupt):
                            self.engine.apply_dialog_confirmation(plan["id"], plan["confirmation"])
                else:
                    execute = self.engine.execute
                    stop_at = int(checkpoint == "between_operations")

                    def stop(batch_id, index, operation, body):
                        if index == stop_at:
                            raise KeyboardInterrupt
                        return execute(batch_id, index, operation, body)

                    with patch.object(self.engine, "execute", side_effect=stop):
                        with self.assertRaises(KeyboardInterrupt):
                            self.engine.apply_dialog_confirmation(plan["id"], plan["confirmation"])
                before = self.mock_pc.call_count
                restarted = workflow.Workflow(self.root, self.engine.home)
                row = restarted.reconcile(plan["id"])["batches"][0]
                self.assertEqual(row["status"], "interrupted")
                applied = int(checkpoint == "between_operations")
                self.assertEqual([entry["status"] for entry in row["receipts"]], ["verified"] * applied)
                self.assertEqual([entry["action"] for entry in row["unattempted"]],
                                 ["update", "comment"][applied:])
                self.assertIn({"id": plan["id"], "status": "interrupted"}, restarted.refresh()["pending"])
                self.assertEqual(restarted.reconcile(plan["id"])["batches"][0], row)
                with self.assertRaises(workflow.WorkflowError):
                    restarted.apply_dialog_confirmation(plan["id"], plan["confirmation"])
                self.assertEqual(self.mock_pc.call_count, before)

    def test_reconcile_explains_interrupted_comment_without_an_id(self):
        plan = self.engine.prepare(
            {"kind": "workitem", "action": "comment", "id": "item1", "data": {"content": "reviewed"}}
        )

        def interrupt(args, payload=None, **kwargs):
            if args[:2] == ["comments", "create"]:
                raise KeyboardInterrupt
            return self.pc(args, payload, **kwargs)

        with patch.object(self.engine, "pc", side_effect=interrupt) as remote:
            with self.assertRaises(KeyboardInterrupt):
                self.engine.apply_dialog_confirmation(plan["id"], plan["confirmation"])
        self.assertEqual([call.args[0][:2] for call in remote.call_args_list],
                         [["pjm", "workitem"], ["comments", "create"]])
        row = self.engine.reconcile(plan["id"])["batches"][0]
        self.assertEqual(row["status"], "unknown")
        self.assertIn("无法自动回查", row["receipts"][0]["reason"])
        self.assertEqual(row["unattempted"], [])
        self.assertFalse(any(call.args[0][:2] == ["comments", "create"] for call in self.mock_pc.call_args_list))

    def test_apply_reports_expired_action_as_unattempted(self):
        plan = self.engine.prepare([
            {"kind": "workitem", "action": "update", "id": "item1", "data": {"title": "new"}},
            {"kind": "workitem", "action": "comment", "id": "item1", "data": {"content": "next"}},
        ])

        execute = self.engine.execute
        expiry = plan["expires"]

        def apply_then_expire(batch_id, index, operation, body):
            result = execute(batch_id, index, operation, body)
            now.return_value = expiry + 1
            return result

        with (patch.object(workflow.time, "time", return_value=expiry - 1) as now,
              patch.object(self.engine, "execute", side_effect=apply_then_expire) as dispatch):
            result = self.engine.apply_dialog_confirmation(plan["id"], plan["confirmation"])
        self.assertEqual(dispatch.call_count, 1)
        self.assertEqual(result["status"], "expired")
        self.assertEqual(result["unattempted"], [{"kind": "workitem", "action": "comment", "id": "item1"}])
        self.assertEqual(self.engine.status(plan["id"])["batches"][0], result)

    def test_confirmed_write_permission_denial_is_reported_and_stops_batch(self):
        plan = self.engine.prepare([
            {"kind": "workitem", "action": "update", "id": "item1", "data": {"title": "new"}},
            {"kind": "workitem", "action": "comment", "id": "item1", "data": {"content": "next"}},
        ])


        def remote(args, payload=None, **kwargs):
            if args[2] == "update":
                raise workflow.PingCodeHTTPError(403)
            return self.remote.copy()

        with patch.object(self.engine, "pc", side_effect=remote) as cli:
            result = self.engine.apply_dialog_confirmation(plan["id"], plan["confirmation"])
            self.assertEqual(self.engine.reconcile(plan["id"])["batches"][0]["status"], "rejected")
        self.assertEqual(result["receipts"][0]["http_status"], 403)
        self.assertEqual(result["status"], "rejected")
        self.assertEqual(len(result["unattempted"]), 1)
        self.assertEqual([call.args[0][2] for call in cli.call_args_list], ["get", "update"])

    def test_project_lock_prevents_a_second_executor(self):
        plan = self.plan()

        with self.engine.lock("execution", blocking=False):
            with self.assertRaises(workflow.WorkflowError):
                self.engine.apply_dialog_confirmation(plan["id"], plan["confirmation"])
        self.assertEqual(self.engine.apply_dialog_confirmation(plan["id"], plan["confirmation"])["status"], "verified")
