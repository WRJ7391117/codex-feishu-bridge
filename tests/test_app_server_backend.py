import fcntl
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.test_runtime import load_bridge


class AppServerBackendTests(unittest.TestCase):
    def setUp(self):
        self.bridge = load_bridge()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.bridge.STATE_PATH = Path(directory.name) / "state.json"
        self.bridge.log = mock.Mock()
        self.bridge.write_runtime_status = mock.Mock()
        self.bridge.latest_task_turn = mock.Mock(return_value={
            "turn_id": "turn-before", "status": "completed", "cursor_offset": 0,
            "message": "previous result", "images": [],
        })
        self.bridge.schedule_promlight_task_status = mock.Mock()
        self.bridge.cli_resume_preflight = mock.Mock(return_value=(True, ""))
        self.bridge.desktop_connection_status = mock.Mock(return_value={
            "available": False, "reason": "ipc-not-listening",
        })
        self.client = mock.MagicMock()
        self.client.__enter__.return_value = self.client
        self.bridge.codex_app_server_client = mock.Mock(return_value=self.client)
        self.resumed = {
            "thread": {"id": "task-original"}, "cwd": "/workspace",
            "model": "model-original", "reasoningEffort": "high",
            "serviceTier": "priority", "approvalPolicy": "on-request",
            "sandbox": {"type": "workspaceWrite", "writableRoots": ["/workspace"]},
        }
        self.client.request.side_effect = self.request
        self.client.next_event.side_effect = [self.terminal()]

    def request(self, method, params=None, **kwargs):
        if method == "thread/read":
            return {"thread": {"id": "task-original", "cliVersion": "0.171.0", "status": {"type": "idle"}}}
        if method == "thread/resume":
            return self.resumed
        if method == "turn/start":
            return {"turn": {"id": "turn-1", "status": "inProgress"}}
        return {}

    def terminal(self, status="completed", items=None):
        return {"method": "turn/completed", "params": {
            "threadId": "task-original", "turn": {
                "id": "turn-1", "status": status,
                "items": items if items is not None else [{
                    "id": "final", "type": "agentMessage", "phase": "final_answer", "text": "done",
                }],
            },
        }}

    def registered_run(self, message_id="om_source", task_id="task-original"):
        run = self.bridge.new_run(
            "ou_admin", "oc_test", message_id,
            {"id": task_id, "title": "Original Task", "project": "Bridge"},
            [], [], "om_progress",
        )
        self.bridge._active_runs[run["run_id"]] = run
        return run

    def pending_start(self, *, request_sent=True):
        run = self.registered_run()
        captured = {}
        journal_before_send = []

        def request(method, params=None, **kwargs):
            if method == "turn/start":
                captured.update(params)
                journal_before_send.extend(self.bridge.load_state().get("recoverable_runs", {}))
                raise self.bridge.AppServerError("start failed", request_sent=request_sent)
            return self.request(method, params, **kwargs)

        self.client.request.side_effect = request
        result = self.bridge.run_codex_via_app_server("task-original", "hello")
        pending_id = "pending:" + captured["clientUserMessageId"]
        self.assertEqual(journal_before_send, [pending_id])
        return run, pending_id, captured, result

    def recovery_fixture(self, run):
        self.bridge._active_runs.clear()
        self.bridge._shared_target_ids = {"task-original", "other-task"}
        self.bridge.task_by_id = mock.Mock(return_value=run["task"])
        self.bridge.deliver_desktop_sync_result = mock.Mock()

    def matching_terminal(self, captured, *, task_id="task-original"):
        event = self.terminal(items=[
            {
                "type": "userMessage", "id": "input-item",
                "clientId": captured["clientUserMessageId"],
                "content": [{"type": "text", "text": "hello", "text_elements": []}],
            },
            {"id": "final", "type": "agentMessage", "phase": "final_answer", "text": "recovered result"},
        ])
        event["params"]["threadId"] = task_id
        return event

    def test_resumes_exact_task_and_inherits_all_settings(self):
        started, turn_started = mock.Mock(), mock.Mock()
        result = self.bridge.run_codex_via_app_server(
            "task-original", "hello", on_started=started, on_turn_started=turn_started,
        )
        self.assertEqual(result, (True, "done", []))
        calls = self.client.request.call_args_list
        self.assertEqual(calls[1].args, ("thread/resume", {"threadId": "task-original", "excludeTurns": True}))
        self.assertEqual(calls[2].args, ("turn/start", {
            "threadId": "task-original", "input": [{"type": "text", "text": "hello", "text_elements": []}],
        }))
        started.assert_called_once()
        turn_started.assert_called_once_with("turn-1")

    def test_new_desktop_without_legacy_listener_uses_supported_backend(self):
        self.bridge.run_codex_via_desktop = mock.Mock(return_value=("unavailable", "ipc-not-listening", []))
        self.bridge.run_codex_via_app_server = mock.Mock(return_value=(True, "done", []))
        result = self.bridge.run_codex("task-original", "hello")
        self.assertEqual(result, (True, "done", []))
        self.bridge.run_codex_via_desktop.assert_called_once()
        self.bridge.run_codex_via_app_server.assert_called_once()

    def test_uncertain_legacy_submission_never_switches_backend(self):
        self.bridge.run_codex_via_desktop = mock.Mock(return_value=("failed", "不会再次提交", []))
        self.bridge.run_codex_via_app_server = mock.Mock()
        self.assertFalse(self.bridge.run_codex("task-original", "hello")[0])
        self.bridge.run_codex_via_app_server.assert_not_called()

    def test_inputs_use_public_image_audio_and_file_schema(self):
        self.bridge.run_codex_via_app_server(
            "task-original", "hello", input_images=["/tmp/image.png"],
            input_files=[{"kind": "audio", "path": "/tmp/a.ogg", "label": "audio"},
                         {"kind": "file", "path": "/tmp/a.pdf", "label": "document"}],
        )
        request = self.client.request.call_args_list[2].args[1]
        self.assertEqual(request["input"][1:], [
            {"type": "localImage", "path": "/private/tmp/image.png"},
            {"type": "localAudio", "path": "/private/tmp/a.ogg"},
            {"type": "mention", "name": "document", "path": "/private/tmp/a.pdf"},
        ] if Path('/tmp').resolve() == Path('/private/tmp') else [
            {"type": "localImage", "path": "/tmp/image.png"},
            {"type": "localAudio", "path": "/tmp/a.ogg"},
            {"type": "mention", "name": "document", "path": "/tmp/a.pdf"},
        ])

    def test_duplicate_final_item_is_delivered_once(self):
        item = {"id": "final", "type": "agentMessage", "phase": "final_answer", "text": "done"}
        self.client.next_event.side_effect = [
            {"method": "item/completed", "params": {"threadId": "task-original", "turnId": "turn-1", "item": item}},
            self.terminal(items=[item]),
        ]
        self.assertEqual(self.bridge.run_codex_via_app_server("task-original", "hello")[1], "done")

    def test_zero_approval_request_id_is_preserved(self):
        approval = mock.Mock()
        self.client.next_event.side_effect = [{
            "id": 0, "method": "item/commandExecution/requestApproval",
            "params": {"threadId": "task-original", "turnId": "turn-1", "command": "pwd"},
        }, self.terminal()]
        self.assertTrue(self.bridge.run_codex_via_app_server("task-original", "hello", on_approval=approval)[0])
        self.assertEqual(approval.call_args.args[0]["protocol_request_id"], 0)

    def test_unknown_server_request_is_rejected_without_hanging(self):
        self.client.next_event.side_effect = [{"id": "request-x", "method": "unsupported", "params": {}}, self.terminal()]
        self.assertTrue(self.bridge.run_codex_via_app_server("task-original", "hello")[0])
        self.client.respond_error.assert_called_once()
        self.client.respond.assert_not_called()

    def test_approval_is_one_time_and_preserves_numeric_or_string_id(self):
        run = {"app_server_client": self.client}
        for kind, request_id in (("command", 0), ("file", "abc"), ("permission", 7)):
            with self.subTest(kind=kind):
                approval = {"type": kind, "protocol_request_id": request_id, "params": {"permissions": {"network": {"enabled": True}}}}
                self.assertTrue(self.bridge.respond_desktop_approval(run, approval, True))
                response = self.client.respond.call_args.args
                self.assertEqual(response[0], request_id)
                self.assertEqual(response[1], {"permissions": approval["params"]["permissions"], "scope": "turn"} if kind == "permission" else {"decision": "accept"})

    def test_stop_targets_original_turn_without_killing_daemon(self):
        run = {"app_server_client": self.client, "task": {"id": "task-original"}, "turn_id": "turn-1"}
        self.assertTrue(self.bridge.interrupt_desktop_turn(run))
        self.client.request.assert_called_once_with("turn/interrupt", {"threadId": "task-original", "turnId": "turn-1"}, timeout=10)
        self.client.close.assert_not_called()

    def prepare_desktop_first(self):
        b = self.bridge
        run = self.registered_run()
        b.DESKTOP_FIRST_USERS = {"ou_admin"}
        b.task_by_id = mock.Mock(return_value=run["task"])
        b.desktop_app_running = mock.Mock(return_value=True)
        b.activate_desktop_task = mock.Mock(return_value=True)
        b.codex_writer_locked = mock.Mock(side_effect=[False, True])
        self.client.shared_daemon = True
        self.client.initialize.return_value = {"userAgent": "bridge/0.171.0-alpha.13.2 (Mac OS)"}
        return run

    def test_desktop_first_opens_once_and_queues_only_after_writer_refusal(self):
        b = self.bridge
        run = self.prepare_desktop_first()

        def request(method, params=None, **kwargs):
            if method == "thread/resume":
                b.activate_desktop_task.assert_called_once_with("task-original", background_only=True)
                raise b.AppServerError("refused", request_sent=True, server_error={
                    "code": -32600, "message": "thread already has a live local writer",
                })
            if method == "thread/queue/add":
                self.assertEqual(params["threadId"], "task-original")
                self.assertEqual(params["clientUserMessageId"], b.feishu_client_message_id(run))
                return {"queuedSubmission": {"id": "q", **params}}
            return self.request(method, params, **kwargs)
        self.client.request.side_effect = request
        b.run_codex_via_app_server("task-original", "hello")
        self.assertEqual(run.get("desktop_queue"), "desktop_queued")
        self.assertEqual([c.args[0] for c in self.client.request.call_args_list],
                         ["thread/read", "thread/resume", "thread/queue/add"])

    def test_desktop_first_ignores_other_users_attachments_overrides_and_existing_writers(self):
        b = self.bridge
        for case in ("off", "other", "images", "files", "attachments", "settings", "fallback",
                     "writer", "quit", "old_server", "unknown_server", "private_process", "retry"):
            with self.subTest(case=case):
                b._active_runs.clear()
                b.save_state({})
                run = self.prepare_desktop_first()
                kwargs = {}
                if case == "off":
                    b.DESKTOP_FIRST_USERS.clear()
                elif case == "other":
                    b.DESKTOP_FIRST_USERS = {"ou_other"}
                elif case == "images":
                    kwargs["input_images"] = ["/tmp/test.png"]
                elif case == "files":
                    kwargs["input_files"] = [{"kind": "file", "path": "/tmp/a.txt", "label": "a"}]
                elif case == "attachments":
                    run["attachment_count"] = 1
                elif case == "settings":
                    b.save_state({"pending_task_settings": {"task-original": {"effort": "high"}}})
                elif case == "fallback":
                    run["use_cli_fallback"] = True
                elif case == "writer":
                    b.codex_writer_locked.side_effect = [True]
                elif case == "quit":
                    b.desktop_app_running.return_value = False
                elif case == "old_server":
                    self.client.initialize.return_value = {"userAgent": "bridge/0.130.0"}
                elif case == "unknown_server":
                    self.client.initialize.return_value = {"userAgent": "bridge/unknown (Mac OS 26.7.3)"}
                elif case == "private_process":
                    self.client.shared_daemon = False
                elif case == "retry":
                    run["writer_retry"] = True
                self.client.next_event.side_effect = [self.terminal()]
                self.assertTrue(b.run_codex_via_app_server("task-original", "hello", **kwargs)[0])
                b.activate_desktop_task.assert_not_called()

    def test_desktop_first_falls_back_once_if_open_fails_or_no_writer_appears(self):
        b = self.bridge
        for opened in (False, True):
            with self.subTest(opened=opened):
                b._active_runs.clear()
                run = self.prepare_desktop_first()
                b.codex_writer_locked.side_effect = None
                b.codex_writer_locked.return_value = False
                b.activate_desktop_task.return_value = opened
                self.client.request.reset_mock()
                self.client.next_event.side_effect = [self.terminal()]
                with mock.patch.object(run["cancel_event"], "wait", return_value=False):
                    self.assertTrue(b.run_codex_via_app_server("task-original", "hello")[0])
                b.activate_desktop_task.assert_called_once()
                self.assertEqual([c.args[0] for c in self.client.request.call_args_list],
                                 ["thread/read", "thread/resume", "turn/start"])

    def test_desktop_first_stops_if_canceled_or_task_access_revoked(self):
        b = self.bridge
        for case in ("archived", "revoked", "revoked_on_timeout", "cancel"):
            with self.subTest(case=case):
                b._active_runs.clear()
                run = self.prepare_desktop_first()
                self.client.request.reset_mock()
                if case == "archived":
                    b.task_by_id.return_value = None
                elif case in {"revoked", "revoked_on_timeout"}:
                    b.activate_desktop_task.return_value = case == "revoked"
                    b.task_by_id.side_effect = [run["task"], None]
                else:
                    def cancel(*args, **kwargs):
                        run["cancel_event"].set()
                        return True
                    b.activate_desktop_task.side_effect = cancel
                self.assertFalse(b.run_codex_via_app_server("task-original", "hello")[0])
                self.assertEqual([c.args[0] for c in self.client.request.call_args_list], ["thread/read"])
                if case == "archived":
                    b.activate_desktop_task.assert_not_called()
                else:
                    b.activate_desktop_task.assert_called_once()

    def test_desktop_first_retry_does_not_open_the_window_twice(self):
        b = self.bridge
        run = self.prepare_desktop_first()
        b.patch_card = mock.Mock()
        b.run_codex_via_desktop = mock.Mock(side_effect=[
            ("unavailable", "no-client-found", []), ("unavailable", "ipc-not-listening", []),
        ])
        self.client.request.side_effect = [
            self.request("thread/read"),
            b.AppServerError("busy", request_sent=True, server_error={"message": "thread is busy"}),
        ]
        with mock.patch.object(b.time, "sleep"):
            self.assertFalse(b.run_codex("task-original", "hello")[0])
        b.activate_desktop_task.assert_called_once_with("task-original")
        self.assertTrue(b.queue_busy_run(run, "hello", [], [], "hello", "text"))
        queued = b.load_state()["pending_inputs"][0]
        b.save_state({"claimed_inputs": {queued["queue_id"]: queued}})
        retry = b.new_run(run["user_id"], run["chat_id"], run["source_message_id"], run["task"],
                          [], [], queue_entry=queued)
        b._active_runs.clear()
        b._active_runs[retry["run_id"]] = retry
        self.client.request.side_effect = self.request
        self.assertTrue(b.run_codex_via_app_server("task-original", "hello")[0])
        b.activate_desktop_task.assert_called_once()

    def test_desktop_first_only_opens_task_url_in_running_desktop(self):
        b = self.bridge
        task = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        with mock.patch.object(b.subprocess, "run") as command:
            command.return_value = mock.Mock(returncode=0, stdout="\n")
            self.assertFalse(b.desktop_app_running())
            command.return_value.stdout = "ASN:0x0-0x1-ChatGPT:"
            self.assertTrue(b.desktop_app_running())
            self.assertFalse(b.activate_desktop_task(task + "?prompt=text", background_only=True))
            self.assertTrue(b.activate_desktop_task(task, background_only=True))
            self.assertEqual([call.args[0] for call in command.call_args_list], [
                ["/usr/bin/lsappinfo", "find", "bundleID=com.openai.codex"],
                ["/usr/bin/lsappinfo", "find", "bundleID=com.openai.codex"],
                ["/usr/bin/open", "-g", "-b", "com.openai.codex", "codex://threads/" + task],
            ])

    def test_desktop_first_requires_explicit_boolean_per_authorized_user(self):
        b = self.bridge
        self.assertEqual(b.DESKTOP_FIRST_USERS, set())
        users = [{"open_id": "ou_admin", "allowed_projects": ["*"], "desktop_first": True},
                 {"open_id": "ou_other", "allowed_projects": ["*"]}]
        b.CONFIG = {"allowed_users": users}
        self.assertEqual(b.configured_desktop_first_users(), {"ou_admin"})
        for bad in (1, "true", None):
            users[0]["desktop_first"] = bad
            self.assertFalse(b.allowed_users_config_valid())
            self.assertEqual(b.configured_desktop_first_users(), set())
        b.CONFIG = {"allowed_sender_id": "ou_admin"}
        self.assertEqual(b.configured_desktop_first_users(), set())

    def desktop_queue_run(self, *, error=None):
        b = self.bridge
        b.save_state({"authorized_chats": {"ou_admin": ["oc_test"]}})
        run = self.registered_run()
        b.task_by_id = mock.Mock(return_value=run["task"])
        b.patch_card = mock.Mock(return_value=True)
        b.update_current_status_card = mock.Mock()
        b.reply_or_queue = mock.Mock(return_value=True)
        b.codex_writer_locked = mock.Mock(return_value=True)
        b.run_codex_via_desktop = mock.Mock(return_value=("unavailable", "ipc-not-listening", []))
        captured = {}

        def request(method, params=None, **kwargs):
            if method == "thread/resume":
                self.reject_writer()
            if method == "thread/queue/add":
                captured.update(params)
                journal = b.load_state()["recoverable_runs"]
                self.assertEqual(list(journal), ["pending:" + params["clientUserMessageId"]])
                if error:
                    raise error
                return {"queuedSubmission": {"id": "q1", **params}}
            return self.request(method, params, **kwargs)

        self.client.request.side_effect = request
        b.process_message_run(run, "hello", [], [], "", "text")
        self.assertEqual(captured.get("threadId"), "task-original")
        self.assertEqual(captured["input"][0]["text"], "hello")
        return run, captured

    def test_writer_routes_text_once_and_waits_for_exact_turn_before_reply(self):
        b = self.bridge
        run, captured = self.desktop_queue_run()
        self.assertFalse(b.load_state().get("pending_inputs"))
        self.assertNotIn("hello", json.dumps(b.load_state()["recoverable_runs"]))
        b.reply_or_queue.assert_not_called()
        card = json.dumps(b.patch_card.call_args.args[1], ensure_ascii=False)
        self.assertIn("等待执行", card)
        self.assertNotIn("stop_run", card)
        self.assertIn("排队：1", json.dumps(b.current_status_card_for_user("ou_admin", run["task"]), ensure_ascii=False))
        self.assertFalse(b.claim_active_run(b.new_run("ou_admin", "oc_test", "om_next", run["task"], [], [])))
        self.recovery_fixture(run)
        created = next(iter(b.load_state()["recoverable_runs"].values()))["created_at"]
        self.client.request.side_effect = None
        self.client.request.return_value = {"data": [{"id": "other", "items": [
            {"type": "userMessage", "clientId": "other-message"}
        ]}]}
        self.assertTrue(b.retry_recoverable_runs(now=created))
        b.deliver_desktop_sync_result.assert_not_called()
        self.client.request.return_value = {"data": [self.matching_terminal(captured)["params"]["turn"]]}
        b.advance_task_turn = mock.Mock(side_effect=[
            {"status": "running"}, {"status": "completed", "message": "done", "images": []},
        ])
        self.assertTrue(b.retry_recoverable_runs(now=created + 4))
        self.assertIn("运行中：1", json.dumps(b.current_status_card_for_user("ou_admin", run["task"]), ensure_ascii=False))
        self.assertTrue(b.retry_recoverable_runs(now=created + 6))
        self.assertFalse(b.retry_recoverable_runs(now=created + 7))
        b.deliver_desktop_sync_result.assert_called_once()
        call = b.deliver_desktop_sync_result.call_args
        self.assertEqual(call.args[:3], ("ou_admin", run["task"], "om_progress"))
        self.assertEqual(call.kwargs["reply_message_id"], "om_source")
        self.assertEqual(call.kwargs["result_label"], "已完成")
        self.assertTrue(b.claim_active_run(b.new_run("ou_admin", "oc_test", "om_next", run["task"], [], [])))
        methods = [call.args[0] for call in self.client.request.call_args_list]
        self.assertEqual(methods.count("thread/queue/add"), 1)
        self.assertNotIn("turn/start", methods)
        self.assertNotIn("thread/queue/start", methods)

    def test_queue_add_timeout_reconciles_without_resubmission(self):
        b = self.bridge
        run, captured = self.desktop_queue_run(error=b.AppServerError("timeout", request_sent=True))
        self.assertFalse(b.load_state().get("pending_inputs"))
        self.assertIn("确认", json.dumps(b.patch_card.call_args.args[1], ensure_ascii=False))
        self.recovery_fixture(run)
        b.handle_shared_codex_event(self.matching_terminal(captured))
        b.advance_task_turn = mock.Mock(return_value={"status": "completed", "message": "done"})
        self.assertTrue(b.retry_recoverable_runs())
        b.deliver_desktop_sync_result.assert_called_once()
        self.assertEqual([c.args[0] for c in self.client.request.call_args_list].count("thread/queue/add"), 1)

    def test_unsupported_native_queue_keeps_original_local_message(self):
        b = self.bridge
        self.desktop_queue_run(error=b.AppServerError("unsupported", request_sent=True,
                                                    server_error={"code": -32601}))
        self.assertFalse(b.load_state().get("recoverable_runs"))
        self.assertEqual(b.load_state()["pending_inputs"][0]["content"], "hello")

    def test_only_resume_a_matching_queue_after_writer_exits(self):
        b = self.bridge
        run, captured = self.desktop_queue_run()
        self.recovery_fixture(run)
        b.codex_writer_locked.return_value = False
        self.client.request.reset_mock()
        head = {"id": "q2", "clientUserMessageId": "different"}

        def request(method, params=None, **kwargs):
            if method == "thread/queue/list":
                return {"data": [head]}
            if method == "thread/turns/list":
                return {"data": []}
            self.assertEqual(method, "thread/resume")
            self.assertEqual(params["threadId"], run["task"]["id"])
            return self.resumed

        self.client.request.side_effect = request
        with mock.patch.object(b, "shared_codex_socket_available", return_value=True):
            b.retry_recoverable_runs(force=True)
            self.assertNotIn("thread/resume", [c.args[0] for c in self.client.request.call_args_list])
            head["clientUserMessageId"] = captured["clientUserMessageId"]
            b.retry_recoverable_runs(force=True)
        self.assertEqual([c.args[0] for c in self.client.request.call_args_list].count("thread/resume"), 1)
        b.deliver_desktop_sync_result.assert_not_called()
        self.assertTrue(b.load_state()["recoverable_runs"])

    def test_subscription_before_queue_match_defers_only_senders_delivery(self):
        b = self.bridge
        run, captured = self.desktop_queue_run()
        self.recovery_fixture(run)
        b.ALLOWED_USERS["ou_other"] = {"*"}
        b.recent_tasks = mock.Mock(return_value=[run["task"]])
        b.task_history_backend = mock.Mock(return_value="database")
        b.rollout_path_for_task = mock.Mock(return_value=None)
        b.scan_database_subscription = mock.Mock(side_effect=lambda _id, entry: {
            "available": True, "cursor_offset": 1, "history_backend": "database",
            "deliveries": [] if entry.get("cursor_offset") else [{"turn_id": "turn-1", "cursor_offset": 1}],
        })
        b.deliver_task_subscription_result = mock.Mock(return_value=True)
        state = b.load_state()
        state["task_subscriptions"] = {
            user: {"task-original": {"cursor_offset": 0, "history_backend": "database"}}
            for user in ("ou_admin", "ou_other")
        }
        b.save_state(state)
        b.poll_task_subscriptions()
        self.assertEqual(b.load_state()["task_subscriptions"]["ou_admin"]["task-original"]["cursor_offset"], 0)
        b.handle_shared_codex_event(self.matching_terminal(captured))
        b.poll_task_subscriptions()
        b.deliver_task_subscription_result.assert_called_once()
        self.assertEqual(b.deliver_task_subscription_result.call_args.args[0], "ou_other")
        self.assertEqual(b.load_state()["task_subscriptions"]["ou_admin"]["task-original"]["cursor_offset"], 1)

    def test_native_queue_restart_replay_does_not_follow_a_new_selection(self):
        b = self.bridge
        run, _ = self.desktop_queue_run()
        state = b.load_state()
        state["selected"] = {"ou_admin": "different-task"}
        state.pop("processed_events", None)
        state.pop("processed", None)
        b.save_state(state)
        b.recover_unready_inputs()
        b._handle_message_event_once = mock.Mock()
        b.handle_message_event({"message_id": run["source_message_id"]})
        b._handle_message_event_once.assert_not_called()
        self.assertFalse(b.load_state().get("pending_inputs"))

    def test_recovery_sends_text_without_waiting_for_missing_progress_card(self):
        b = self.bridge
        run, captured = self.desktop_queue_run()
        self.recovery_fixture(run)
        b.handle_shared_codex_event(self.matching_terminal(captured))
        state = b.load_state()
        state["recoverable_runs"]["turn-1"]["progress_message_id"] = ""
        b.save_state(state)
        b.advance_task_turn = mock.Mock(return_value={"status": "completed", "message": "answer"})
        b.reply_card_message = mock.Mock(return_value=(False, None))
        b.retry_recoverable_runs(force=True)
        b.deliver_desktop_sync_result.assert_called_once()
        self.assertEqual(b.deliver_desktop_sync_result.call_args.kwargs["reply_message_id"], "om_source")
        self.assertFalse(b.load_state()["recoverable_runs"])
        self.assertEqual(b.desktop_queue_slots(b.load_state()), 0)
        self.assertEqual(len(b.load_state()["pending_replies"]), 1)
        b.reply_card_message.assert_not_called()

    def test_pending_queue_detects_manual_sync_for_same_turn_only(self):
        b = self.bridge
        run, captured = self.desktop_queue_run()
        self.recovery_fixture(run)
        b.latest_task_turn.return_value = {"turn_id": "turn-1", "status": "running"}
        b.confirm_desktop_sync("ou_admin", run["task"], "event", "om_manual", "oc_test")
        b.advance_task_turn = mock.Mock(return_value={"status": "completed", "message": "done"})
        b.retry_desktop_result_subscriptions(force=True)
        b.deliver_desktop_sync_result.assert_not_called()
        b.handle_shared_codex_event(self.matching_terminal(captured))
        self.assertNotIn("ou_admin", b.load_state().get("desktop_result_subscriptions", {}))
        b.retry_recoverable_runs(force=True)
        b.deliver_desktop_sync_result.assert_called_once()
        self.assertEqual(b.deliver_desktop_sync_result.call_args.kwargs["reply_message_id"], "om_source")

    def test_manual_sync_of_previous_turn_still_works_during_queue_wait(self):
        b = self.bridge
        run, _ = self.desktop_queue_run()
        self.recovery_fixture(run)
        b.confirm_desktop_sync("ou_admin", run["task"], "event", "om_manual", "oc_test")
        b.deliver_desktop_sync_result.assert_called_once()
        self.assertEqual(b.deliver_desktop_sync_result.call_args.args[2], "om_manual")

    def test_completed_handoff_does_not_race_immediate_manual_sync(self):
        b = self.bridge
        run, captured = self.desktop_queue_run()
        self.recovery_fixture(run)
        b.latest_task_turn.return_value = {"turn_id": "turn-1", "status": "completed", "message": "done"}
        b.confirm_desktop_sync("ou_admin", run["task"], "event", "om_manual", "oc_test")
        b.deliver_desktop_sync_result.assert_not_called()
        b.handle_shared_codex_event(self.matching_terminal(captured))
        b.advance_task_turn = mock.Mock(return_value=b.latest_task_turn.return_value)
        b.retry_recoverable_runs(force=True)
        b.deliver_desktop_sync_result.assert_called_once()
        self.assertEqual(b.deliver_desktop_sync_result.call_args.kwargs["reply_message_id"], "om_source")

    def test_manual_card_patch_during_automatic_delivery_updates_both_cards_once(self):
        b = self.bridge
        run, captured = self.desktop_queue_run()
        self.recovery_fixture(run)
        b.latest_task_turn.return_value = {"turn_id": "turn-1", "status": "completed", "message": "done"}
        b.advance_task_turn = mock.Mock(return_value=b.latest_task_turn.return_value)

        def complete_during_patch(*args, **kwargs):
            b.patch_card.side_effect = None
            b.handle_shared_codex_event(self.matching_terminal(captured))
            b.retry_recoverable_runs(force=True)
            return True

        b.patch_card.side_effect = complete_during_patch
        b.confirm_desktop_sync("ou_admin", run["task"], "event", "om_manual", "oc_test")
        b.retry_desktop_result_subscriptions(force=True)
        b.deliver_desktop_sync_result.assert_called_once()
        self.assertFalse(b.load_state().get("desktop_result_subscriptions"))
        self.assertIn("已找到结果", json.dumps(b.patch_card.call_args.args[1], ensure_ascii=False))
        # A subsequent explicit request is allowed to fetch the same answer.
        b.confirm_desktop_sync("ou_admin", run["task"], "event2", "om_later", "oc_test")
        self.assertEqual(b.deliver_desktop_sync_result.call_count, 2)

    def test_completed_manual_snapshot_survives_different_queue_owner(self):
        b = self.bridge
        run, captured = self.desktop_queue_run()
        self.recovery_fixture(run)
        b.latest_task_turn.return_value = {
            "turn_id": "other", "status": "completed", "message": "other result", "cursor_offset": 90,
        }
        b.confirm_desktop_sync("ou_admin", run["task"], "event", "om_manual", "oc_test")
        b.handle_shared_codex_event(self.matching_terminal(captured))
        b.advance_task_turn = mock.Mock(return_value={"status": "running"})
        b.retry_desktop_result_subscriptions(force=True)
        b.deliver_desktop_sync_result.assert_called_once()
        self.assertEqual(b.deliver_desktop_sync_result.call_args.args[3]["message"], "other result")
        b.advance_task_turn.assert_not_called()

    def test_manual_sync_joins_confirmed_normal_recovery_without_second_reply(self):
        b = self.bridge
        b.save_state({"authorized_chats": {"ou_admin": ["oc_test"]}})
        run = self.registered_run()
        b.latest_task_turn.return_value = {"turn_id": "turn-1", "status": "completed", "message": "done"}
        b.set_run_turn_id(run, "turn-1")
        self.recovery_fixture(run)
        b.patch_card = mock.Mock(return_value=True)
        b.confirm_desktop_sync("ou_admin", run["task"], "event", "om_manual", "oc_test")
        b.retry_recoverable_runs(force=True)
        b.deliver_desktop_sync_result.assert_called_once()
        self.assertEqual(b.deliver_desktop_sync_result.call_args.kwargs["reply_message_id"], "om_source")
        self.assertEqual(b.patch_card.call_args.args[0], "om_manual")
        self.assertIn("已找到结果", json.dumps(b.patch_card.call_args.args[1], ensure_ascii=False))

    def test_pending_manual_sync_does_not_follow_a_task_to_another_project(self):
        b = self.bridge
        b.save_state({"authorized_chats": {"ou_admin": ["oc_test"]}})
        task = {"id": "task", "title": "Original", "project": "old"}
        b.latest_task_turn.return_value = {"turn_id": "turn-1", "status": "running"}
        b.patch_card = mock.Mock(return_value=True)
        b.task_by_id = mock.Mock(return_value=task)
        b.confirm_desktop_sync("ou_admin", task, "event", "om_manual", "oc_test")
        self.assertIn("ou_admin", b.load_state()["desktop_result_subscriptions"])
        b.task_by_id.return_value = {**task, "project": "new"}
        b.advance_task_turn = mock.Mock(return_value={"status": "completed", "message": "private"})
        b.reply_or_queue = mock.Mock(return_value=True)
        b.deliver_desktop_sync_result = mock.Mock()
        b.retry_desktop_result_subscriptions(force=True)
        b.deliver_desktop_sync_result.assert_not_called()
        self.assertFalse(b.load_state()["desktop_result_subscriptions"])

    def test_shared_pending_history_checked_once_even_on_transport_error(self):
        b = self.bridge
        run, _, _, _ = self.pending_start()
        self.recovery_fixture(run)
        b.poll_task_subscriptions = mock.Mock()
        b.poll_promlight_task_statuses = mock.Mock()
        b.reconcile_pending_submission = mock.Mock(side_effect=["", OSError("disconnected")])
        for count in (1, 2):
            b.reconcile_shared_codex_results()
            self.assertEqual(b.reconcile_pending_submission.call_count, count)
            self.assertEqual(b.poll_task_subscriptions.call_count, count)

    def test_malformed_jsonl_and_retry_time_do_not_hide_completed_turn(self):
        b = self.bridge
        run, captured = self.desktop_queue_run()
        self.recovery_fixture(run)
        b.handle_shared_codex_event(self.matching_terminal(captured))
        state = b.load_state()
        state["recoverable_runs"]["turn-1"]["next_check_at"] = "bad"
        b.save_state(state)
        path = b.STATE_PATH.parent / "events.jsonl"
        path.write_text('null\n{"payload":{"type":"task_started","turn_id":"turn-1"}}\n'
                        '[]\n{"payload":{"type":"task_complete","turn_id":"turn-1","last_agent_message":"ok"}}\nnull\n')
        b.rollout_path_for_task = lambda _: path
        b.task_history_backend = lambda _: "rollout"
        self.assertEqual(b.latest_rollout_turn(path)["message"], "ok")
        self.assertEqual(b.scan_task_subscription_rollout(path, 0)["deliveries"][0]["message"], "ok")
        self.assertTrue(b.start_pending_inputs())
        self.assertTrue(b.retry_recoverable_runs())
        self.assertEqual(b.deliver_desktop_sync_result.call_args.args[3]["message"], "ok")
        self.assertEqual(b.desktop_queue_slots(b.load_state()), 0)

    def test_damaged_recovery_is_deferred_without_blocking_healthy_result(self):
        b = self.bridge
        run, captured = self.desktop_queue_run()
        self.recovery_fixture(run)
        b.handle_shared_codex_event(self.matching_terminal(captured))
        state = b.load_state()
        first = state["recoverable_runs"]["turn-1"]
        state["recoverable_runs"]["turn-2"] = {
            **first, "turn_id": "turn-2", "task": {**run["task"], "id": "other-task"},
            "source_message_id": "om_other", "progress_message_id": "om_other_progress",
        }
        b.save_state(state)
        b.task_by_id.side_effect = lambda task_id, user: {**run["task"], "id": task_id}
        b.advance_task_turn = mock.Mock(side_effect=[ValueError("malformed item"), {"status": "completed"}])
        b.poll_task_subscriptions = mock.Mock()
        b.poll_promlight_task_statuses = mock.Mock()
        b.reconcile_shared_codex_results()
        b.deliver_desktop_sync_result.assert_called_once()
        self.assertEqual(b.deliver_desktop_sync_result.call_args.kwargs["reply_message_id"], "om_other")
        self.assertGreater(b.load_state()["recoverable_runs"]["turn-1"]["next_check_at"], first["created_at"])

    def test_update_drain_recovers_prior_submission_and_starts_waiting_input(self):
        b = self.bridge
        run, _, captured, _ = self.pending_start()
        self.recovery_fixture(run)
        state = b.load_state()
        state["pending_inputs"] = [{
            "queue_id": "queued", "user_id": "ou_admin", "chat_id": "oc_test",
            "task": run["task"], "source_message_id": "om_next", "content": "next",
            "progress_message_id": "om_queued", "ready": True,
        }]
        b.save_state(state)
        self.client.request.side_effect = None
        self.client.request.return_value = {"data": [self.matching_terminal(captured)["params"]["turn"]]}
        b.patch_card = mock.Mock(return_value=True)
        b.refresh_accepted_input_status = mock.Mock()
        b.refresh_queued_cards = mock.Mock()
        b.process_message_run = mock.Mock()
        b.advance_task_turn = mock.Mock(return_value={"status": "completed", "message": "ok"})
        b.request_update_quiesce(0, None)
        with mock.patch.object(b._shutdown_event, "wait", side_effect=lambda _: b._shutdown_event.set()):
            b.maintenance_loop(b.queue.Queue())
        b.deliver_desktop_sync_result.assert_called_once()
        self.assertFalse(b.load_state()["recoverable_runs"])
        worker_run, = b._active_runs.values()
        worker_run["worker"].join(2)
        b.process_message_run.assert_called_once()
        self.assertEqual(b.process_message_run.call_args.args[1], "next")
        self.assertEqual(b._tracked_operations, 0)

    def test_manual_sync_does_not_reauthorize_a_revoked_or_mismatched_chat(self):
        b = self.bridge
        run, _ = self.desktop_queue_run()
        self.recovery_fixture(run)
        b.patch_card.reset_mock()
        b.save_state({
            "card_contexts": {"om_manual": {"user_id": "ou_admin", "chat_id": "oc_test"}},
            "authorized_chats": {"ou_admin": ["oc_other"]},
        })
        for chat in ("oc_test", "oc_other", ""):
            b.confirm_desktop_sync("ou_admin", run["task"], "event", "om_manual", chat)
        b.patch_card.assert_not_called()
        b.deliver_desktop_sync_result.assert_not_called()
        self.assertEqual(b.load_state()["authorized_chats"]["ou_admin"], ["oc_other"])

    def test_writer_queue_blocks_update_and_finishes_during_drain(self):
        b = self.bridge
        run, captured = self.desktop_queue_run()
        self.recovery_fixture(run)
        events = b.queue.Queue()
        self.assertFalse(b.update_quiesce_ready(events))
        b.handle_shared_codex_event(self.matching_terminal(captured))
        self.assertFalse(b.update_quiesce_ready(events))
        b.advance_task_turn = mock.Mock(return_value={"status": "completed", "message": "ok"})
        b.request_update_quiesce(0, None)
        with mock.patch.object(b._shutdown_event, "wait", side_effect=lambda _: b._shutdown_event.set()):
            b.maintenance_loop(events)
        b.deliver_desktop_sync_result.assert_called_once()
        self.assertTrue(b.update_quiesce_ready(events))

    def test_queued_turn_ownership_uses_same_retention_as_regular_turns(self):
        b = self.bridge
        run, captured = self.desktop_queue_run()
        self.recovery_fixture(run)
        state = b.load_state()
        state["bridge_turns"] = [str(i) for i in range(200)]
        state["bridge_turn_owners"] = dict.fromkeys(state["bridge_turns"], "ou_admin")
        b.save_state(state)
        b.handle_shared_codex_event(self.matching_terminal(captured))
        state = b.load_state()
        self.assertEqual(set(state["bridge_turns"]), set(state["bridge_turn_owners"]))
        self.assertEqual(len(state["bridge_turn_owners"]), 200)

    def test_busy_recovery_does_not_starve_other_tasks(self):
        b = self.bridge
        run, captured = self.desktop_queue_run()
        self.recovery_fixture(run)
        b.handle_shared_codex_event(self.matching_terminal(captured))
        state = b.load_state()
        first = state["recoverable_runs"]["turn-1"]
        state["recoverable_runs"]["turn-2"] = {
            **first, "turn_id": "turn-2", "task": {**run["task"], "id": "other-task"},
            "source_message_id": "om_other", "progress_message_id": "om_other_progress",
        }
        b.save_state(state)
        b.task_by_id.side_effect = lambda task_id, user: {**run["task"], "id": task_id}
        b.advance_task_turn = mock.Mock(side_effect=lambda task, turn, *_: {
            "status": "running" if turn == "turn-1" else "completed", "message": "done",
        })
        b.retry_recoverable_runs(now=first["created_at"] + 2)
        b.retry_recoverable_runs(now=first["created_at"] + 3.1)
        b.deliver_desktop_sync_result.assert_called_once()
        self.assertEqual(b.deliver_desktop_sync_result.call_args.kwargs["reply_message_id"], "om_other")
        self.assertEqual(list(b.load_state()["recoverable_runs"]), ["turn-1"])

    def test_native_queue_respects_global_limit_and_revocation(self):
        b = self.bridge
        run, captured = self.desktop_queue_run()
        self.recovery_fixture(run)
        b.MAX_CONCURRENT_RUNS = 1
        other = b.new_run("ou_admin", "oc_test", "om_other", {**run["task"], "id": "other-task"}, [], [])
        self.assertFalse(b.claim_active_run(other))
        self.assertEqual(other["queue_reason"], "global_limit")
        b.task_by_id.return_value = None
        b.retry_recoverable_runs(force=True)
        b.deliver_desktop_sync_result.assert_not_called()
        self.assertFalse(b.load_state()["recoverable_runs"])
        self.assertTrue(b.claim_active_run(other))

    def test_writer_refusal_waits_quietly_for_release_then_submits_once(self):
        b = self.bridge
        run = self.registered_run()
        b.patch_card = mock.Mock(return_value=True)
        b.update_current_status_card = mock.Mock()
        b.task_by_id = mock.Mock(return_value=run["task"])
        b.codex_writer_locked = mock.Mock(return_value=True)
        b.run_codex_via_desktop = mock.Mock(return_value=("unavailable", "ipc-not-listening", []))
        b.start_tracked_thread = lambda target, args, name: target(*args)
        b.save_state({"pending_task_settings": {"task-original": {"effort": "high"}}})
        held = True

        def request(method, params=None, **kwargs):
            if method == "thread/resume" and held:
                self.reject_writer()
            return self.request(method, params, **kwargs)

        self.client.request.side_effect = request
        b.process_message_run(run, "test", [], [], "", "text")
        queued = b.load_state()["pending_inputs"][0]
        self.assertEqual(queued["queue_reason"], "writer_conflict")
        card = json.dumps(b.build_queued_card(queued, 1), ensure_ascii=False)
        self.assertIn("写入", card)
        self.assertNotIn("请重开一次", card)
        self.assertEqual(queued["source_message_id"], "om_source")
        b.patch_card.reset_mock()
        b.update_current_status_card.reset_mock()
        for elapsed in (2, 15, 30, 45):
            self.assertFalse(b.start_next_queued_input("task-original", queued["created_at"] + elapsed))
        self.assertEqual(self.client.request.call_count, 2)
        with mock.patch.object(b.time, "time", return_value=queued["created_at"] + 150):
            self.assertTrue(b.start_next_queued_input("task-original"))
        b.patch_card.assert_not_called()
        b.update_current_status_card.assert_not_called()
        self.assertEqual(b.load_state()["pending_inputs"][0]["queue_id"], queued["queue_id"])
        held = False
        b.codex_writer_locked.return_value = False
        b.reply_or_queue = mock.Mock(return_value=True)
        b.follow_result_task = mock.Mock(return_value=False)
        b.restore_pending_task_name = mock.Mock()
        b.schedule_user_task_identity_refresh = mock.Mock()
        b.result_roots_for_task = mock.Mock(return_value=[])
        self.assertTrue(b.start_next_queued_input("task-original", queued["created_at"] + 153))
        self.assertEqual(b.load_state()["pending_inputs"], [])
        self.assertEqual([x.args[0] for x in self.client.request.call_args_list].count("turn/start"), 1)

    def test_writer_retry_keeps_attachment_queue_card_and_reuses_recovered_card(self):
        b = self.bridge
        b.reply_card_message = mock.Mock(return_value=(True, "om_restored"))
        b.patch_card = mock.Mock(return_value=True)
        b.update_current_status_card = mock.Mock()
        b.download_input_image = mock.Mock(return_value=("local.png", ""))
        b.start_tracked_thread = lambda target, args, name: target(*args)
        b.task_by_id = mock.Mock(return_value=self.registered_run()["task"])
        b._active_runs.clear()
        b.codex_writer_locked = mock.Mock(return_value=None)
        b.run_codex_via_desktop = mock.Mock(return_value=("unavailable", "ipc-not-listening", []))
        self.client.request.side_effect = lambda method, *args, **kwargs: (
            self.request(method) if method == "thread/read" else self.reject_writer()
        )
        b.save_state({"pending_inputs": [{
            "queue_id": "pending", "task": b.task_by_id.return_value,
            "source_message_id": "om_source", "chat_id": "oc_test", "user_id": "ou_admin",
            "queue_reason": "writer_conflict", "image_keys": ["test_image"],
        }]})
        self.assertTrue(b.start_next_queued_input("task-original"))
        entry = b.load_state()["pending_inputs"][0]
        self.assertEqual(entry["progress_message_id"], "om_restored")
        self.assertIn("cancel_queued_input", json.dumps(b.patch_card.call_args.args[1]))
        b.patch_card.reset_mock()
        self.assertTrue(b.start_next_queued_input("task-original", entry["available_at"]))
        b.patch_card.assert_not_called()
        b.reply_card_message.assert_called_once()

    def reject_writer(self):
        raise self.bridge.AppServerError("refused", request_sent=True, server_error={
            "code": -32600, "message": "thread task-original already has an active writer",
        })

    def test_writer_metadata_is_not_a_write_conflict(self):
        run = self.registered_run()
        self.client.request.side_effect = self.bridge.AppServerError(
            "invalid", request_sent=True,
            server_error={"message": "invalid input", "data": {"field": "writer"}},
        )
        ok, text, _ = self.bridge.run_codex_via_app_server("task-original", "hello")
        self.assertFalse(ok)
        self.assertNotIn("正在运行", text)
        self.assertFalse(run.get("writer_conflict"))

    @unittest.skipUnless(sys.platform == "darwin", "Darwin F_GETLK layout")
    def test_darwin_lock_probe_is_read_only_and_ignores_stale_files(self):
        b = self.bridge
        b.HOME = b.STATE_PATH.parent
        folder = b.HOME / ".codex/thread-writer-locks"
        folder.mkdir(parents=True)
        task = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        path = folder / (task + ".lock")
        self.assertIsNone(b.codex_writer_locked(task))
        self.assertFalse(path.exists())
        with path.open("wb") as stream:
            self.assertFalse(b.codex_writer_locked(task))
            fcntl.flock(stream, fcntl.LOCK_EX)
            self.assertTrue(b.codex_writer_locked(task))
            self.assertTrue(b.codex_writer_locked(task))
            self.assertIsNone(b.codex_writer_locked("../" + task))
        self.assertFalse(b.codex_writer_locked(task))

    def test_running_task_is_not_resumed_or_started_again(self):
        self.client.request.side_effect = lambda *_args, **_kwargs: {"thread": {"id": "task-original", "status": {"type": "active"}}}
        result = self.bridge.run_codex_via_app_server("task-original", "hello")
        self.assertFalse(result[0])
        self.assertIn("正在运行", result[1])
        self.client.request.assert_called_once()

    def test_different_resume_task_is_rejected_before_submit(self):
        self.resumed["thread"]["id"] = "other-task"
        self.assertFalse(self.bridge.run_codex_via_app_server("task-original", "hello")[0])
        self.assertNotIn("turn/start", [call.args[0] for call in self.client.request.call_args_list])

    def test_start_timeout_is_never_retried(self):
        original = self.request
        def request(method, params=None, **kwargs):
            if method == "turn/start":
                raise self.bridge.AppServerError("timeout", request_sent=True)
            return original(method, params, **kwargs)
        self.client.request.side_effect = request
        result = self.bridge.run_codex_via_app_server("task-original", "hello")
        self.assertFalse(result[0])
        self.assertIn("不会再次提交", result[1])
        self.assertEqual([c.args[0] for c in self.client.request.call_args_list].count("turn/start"), 1)

    def test_start_timeout_keeps_pre_submit_journal_and_original_reply_route(self):
        run, pending_id, captured, result = self.pending_start()
        journal = self.bridge.load_state()["recoverable_runs"]
        self.assertFalse(result[0])
        self.assertTrue(run.get("submission_uncertain"))
        self.assertEqual(set(journal), {pending_id})
        self.assertEqual(journal[pending_id]["task"]["id"], "task-original")
        self.assertEqual(journal[pending_id]["source_message_id"], "om_source")
        self.assertEqual(journal[pending_id]["progress_message_id"], "om_progress")
        self.assertEqual(pending_id, "pending:" + captured["clientUserMessageId"])
        self.assertEqual([c.args[0] for c in self.client.request.call_args_list].count("turn/start"), 1)

    def test_definitely_unsent_start_failure_clears_journal_and_allows_next_message(self):
        run, _pending_id, _captured, result = self.pending_start(request_sent=False)
        self.assertFalse(result[0])
        self.assertFalse(run.get("submission_uncertain", False))
        self.assertEqual(self.bridge.load_state().get("recoverable_runs"), {})
        self.assertNotIn("不会再次提交", result[1])
        self.bridge._active_runs.clear()
        next_run = self.bridge.new_run(
            "ou_admin", "oc_test", "om_next", run["task"], [], [],
        )
        self.assertTrue(self.bridge.claim_active_run(next_run))

    def test_pending_journal_blocks_same_task_new_message_but_not_other_tasks(self):
        _run, pending_id, _captured, _result = self.pending_start()
        self.bridge._active_runs.clear()
        next_run = self.bridge.new_run(
            "ou_admin", "oc_test", "om_next", {"id": "task-original"}, [], [],
        )
        self.assertFalse(self.bridge.claim_active_run(next_run))
        self.assertEqual(next_run["queue_reason"], "unconfirmed_previous")
        other_run = self.bridge.new_run(
            "ou_admin", "oc_test", "om_other", {"id": "other-task"}, [], [],
        )
        self.assertTrue(self.bridge.claim_active_run(other_run))
        self.assertIn(pending_id, self.bridge.load_state()["recoverable_runs"])

    def test_pending_journal_does_not_dequeue_or_start_same_task_work(self):
        _run, pending_id, _captured, _result = self.pending_start()
        self.bridge._active_runs.clear()
        entry = {
            "queue_id": "queued-next", "user_id": "ou_admin", "chat_id": "oc_test",
            "source_message_id": "om_queued", "task": {"id": "task-original"},
            "content": "next", "ready": True, "available_at": 0,
        }
        state = self.bridge.load_state()
        state["pending_inputs"] = [entry]
        self.bridge.save_state(state)
        self.bridge.start_claimed_run = mock.Mock()
        self.assertFalse(self.bridge.start_next_queued_input("task-original"))
        self.assertEqual(self.bridge.load_state()["pending_inputs"], [entry])
        self.assertIn(pending_id, self.bridge.load_state()["recoverable_runs"])
        self.bridge.start_claimed_run.assert_not_called()

    def test_real_turn_client_id_recovers_original_message_only_once(self):
        run, pending_id, captured, _result = self.pending_start()
        self.recovery_fixture(run)
        event = self.matching_terminal(captured)
        self.bridge.handle_shared_codex_event(event)
        state = self.bridge.load_state()
        self.assertNotIn(pending_id, state["recoverable_runs"])
        self.assertEqual(state["recoverable_runs"]["turn-1"]["turn_id"], "turn-1")
        self.assertEqual(state["bridge_turn_owners"]["turn-1"], "ou_admin")
        self.bridge.advance_task_turn = mock.Mock(return_value={
            "status": "completed", "message": "recovered result", "images": [],
        })
        self.assertTrue(self.bridge.retry_recoverable_runs())
        self.bridge.handle_shared_codex_event(event)
        self.assertFalse(self.bridge.retry_recoverable_runs())
        delivered = self.bridge.deliver_desktop_sync_result.call_args
        self.assertEqual(delivered.args[:3], ("ou_admin", run["task"], "om_progress"))
        self.assertEqual(delivered.args[3]["message"], "recovered result")
        self.assertEqual(delivered.kwargs["reply_message_id"], "om_source")
        self.assertEqual(self.bridge.advance_task_turn.call_args.args[:2], ("task-original", "turn-1"))
        self.bridge.deliver_desktop_sync_result.assert_called_once()
        self.assertEqual(self.bridge.load_state().get("recoverable_runs"), {})
        self.assertEqual([c.args[0] for c in self.client.request.call_args_list].count("turn/start"), 1)

    def test_matching_client_id_in_another_task_cannot_resolve_pending_submission(self):
        run, pending_id, captured, _result = self.pending_start()
        self.recovery_fixture(run)
        original = self.bridge.load_state()["recoverable_runs"][pending_id]
        self.bridge.handle_shared_codex_event(self.matching_terminal(captured, task_id="other-task"))
        state = self.bridge.load_state()
        self.assertEqual(state["recoverable_runs"], {pending_id: original})
        self.assertNotIn("turn-1", state.get("bridge_turn_owners", {}))
        self.bridge.deliver_desktop_sync_result.assert_not_called()

    def test_other_client_message_id_does_not_resolve_original_submission(self):
        run, pending_id, _captured, _result = self.pending_start()
        self.recovery_fixture(run)
        self.bridge.handle_shared_codex_event(self.matching_terminal({"clientUserMessageId": "other-message"}))
        self.assertEqual(set(self.bridge.load_state()["recoverable_runs"]), {pending_id})
        self.bridge.deliver_desktop_sync_result.assert_not_called()

    def test_reconnect_reconciles_completed_submission_from_paginated_history_without_replay(self):
        run, pending_id, captured, _result = self.pending_start()
        self.recovery_fixture(run)
        created_at = self.bridge.load_state()["recoverable_runs"][pending_id]["created_at"]
        matched = self.matching_terminal(captured)["params"]["turn"]
        matched["startedAt"] = int(created_at)
        unrelated = {
            "id": "newer-turn", "status": "completed", "startedAt": int(created_at) + 10,
            "items": [{"type": "userMessage", "id": "new-input", "clientId": "other-message", "content": []}],
        }

        def history_request(method, params=None, **kwargs):
            if method == "turn/start":
                self.fail("reconciliation must never submit the original message again")
            if method == "thread/turns/list":
                if params.get("cursor") == "before-target":
                    return {"data": [matched], "nextCursor": None}
                return {"data": [unrelated], "nextCursor": "before-target"}
            return self.request(method, params, **kwargs)

        self.client.request.side_effect = history_request
        self.bridge.advance_task_turn = mock.Mock(side_effect=lambda _task, turn, *_args: {
            "status": "completed", "message": "recovered result", "images": [],
        } if turn == "turn-1" else {"status": "missing"})
        self.assertTrue(self.bridge.retry_recoverable_runs())
        self.bridge.deliver_desktop_sync_result.assert_called_once()
        self.assertEqual(self.bridge.deliver_desktop_sync_result.call_args.args[3]["message"], "recovered result")
        self.assertEqual(self.bridge.load_state().get("recoverable_runs"), {})
        history_calls = [call.args[1] for call in self.client.request.call_args_list if call.args[0] == "thread/turns/list"]
        self.assertEqual(len(history_calls), 2)
        self.assertTrue(all(params["itemsView"] == "full" for params in history_calls))
        self.assertEqual(history_calls[1]["cursor"], "before-target")
        self.assertFalse(self.bridge.retry_recoverable_runs())

    def test_unmatched_pending_submission_survives_sixty_second_missing_window(self):
        run, pending_id, _captured, _result = self.pending_start()
        self.recovery_fixture(run)
        created_at = self.bridge.load_state()["recoverable_runs"][pending_id]["created_at"]

        def no_match(method, params=None, **kwargs):
            if method == "turn/start":
                self.fail("an uncertain submission cannot be replayed")
            if method == "thread/turns/list":
                return {"data": [], "nextCursor": None}
            return self.request(method, params, **kwargs)

        self.client.request.side_effect = no_match
        self.bridge.advance_task_turn = mock.Mock(return_value={"status": "missing"})
        self.bridge.retry_recoverable_runs(now=created_at)
        self.bridge.retry_recoverable_runs(now=created_at + 61)
        self.assertIn(pending_id, self.bridge.load_state()["recoverable_runs"])
        self.bridge.deliver_desktop_sync_result.assert_not_called()

    def test_completion_event_before_start_ack_is_cleaned_after_normal_delivery(self):
        run = self.registered_run()
        self.bridge.ALLOWED_CHAT_IDS = {"oc_test"}
        self.bridge.task_by_id = mock.Mock(return_value=run["task"])
        self.bridge._shared_target_ids = {"task-original"}
        original = self.request

        def early_completion(method, params=None, **kwargs):
            if method == "turn/start":
                self.bridge.handle_shared_codex_event(self.matching_terminal(params))
            return original(method, params, **kwargs)

        self.client.request.side_effect = early_completion
        self.bridge.run_codex_via_desktop = mock.Mock(return_value=("unavailable", "ipc-not-listening", []))
        self.bridge.result_roots_for_task = mock.Mock(return_value=[])
        self.bridge.restore_pending_task_name = mock.Mock(return_value=True)
        self.bridge.update_current_status_card = mock.Mock()
        self.bridge.schedule_user_task_identity_refresh = mock.Mock()
        self.bridge.deliver_result_resources = mock.Mock(return_value=([], [], []))
        self.bridge.reply_or_queue = mock.Mock(return_value=True)
        self.bridge.record_task_exchange = mock.Mock()
        self.bridge.follow_result_task = mock.Mock(return_value=False)
        self.bridge.set_run_progress = mock.Mock()
        self.bridge.start_next_queued_input = mock.Mock()
        self.bridge.deliver_desktop_sync_result = mock.Mock()
        self.bridge.process_message_run(run, "hello", [], [], '{"text":"hello"}', "text")
        self.bridge.reply_or_queue.assert_called_once()
        self.assertEqual(self.bridge.load_state().get("recoverable_runs"), {})
        self.assertFalse(self.bridge.retry_recoverable_runs())
        self.bridge.deliver_desktop_sync_result.assert_not_called()

    def test_active_settings_are_saved_without_resuming_or_interrupting(self):
        run = self.registered_run()
        run.update({"app_server_client": self.client, "app_server_settings": self.resumed})
        self.assertEqual(self.bridge.app_server_task_operation("task-original"), self.resumed)
        self.bridge.update_desktop_task_settings("task-original", model="next", effort="medium")
        self.assertEqual(self.bridge.load_state()["pending_task_settings"], {
            "task-original": {"model": "next", "effort": "medium"},
        })
        self.assertEqual(run["app_server_settings"]["model"], "model-original")
        self.assertEqual(run["app_server_settings"]["reasoningEffort"], "high")
        self.client.request.assert_not_called()
        self.client.close.assert_not_called()
        self.bridge.codex_app_server_client.assert_not_called()

    def test_next_turn_applies_only_explicit_settings_and_clears_them_after_ack(self):
        self.bridge.update_desktop_task_settings("task-original", model="next", effort="medium")
        self.bridge.update_desktop_task_settings("other-task", effort="low")
        run = self.registered_run()
        pending_at_start = []

        def request(method, params=None, **kwargs):
            if method == "turn/start":
                pending_at_start.append(self.bridge.load_state()["pending_task_settings"]["task-original"])
            return self.request(method, params, **kwargs)

        self.client.request.side_effect = request
        self.assertTrue(self.bridge.run_codex_via_app_server("task-original", "hello")[0])
        submitted = self.client.request.call_args_list[2].args[1]
        self.assertEqual({key: value for key, value in submitted.items()
                          if key not in {"threadId", "input", "clientUserMessageId"}}, {
            "model": "next", "effort": "medium",
        })
        self.assertEqual(pending_at_start, [{"model": "next", "effort": "medium"}])
        self.assertEqual(self.bridge.load_state()["pending_task_settings"], {
            "other-task": {"effort": "low"},
        })
        self.assertEqual(run["app_server_settings"]["approvalPolicy"], "on-request")
        self.assertEqual(run["app_server_settings"]["sandbox"], {
            "type": "workspaceWrite", "writableRoots": ["/workspace"],
        })
        self.assertEqual(run["app_server_settings"]["cwd"], "/workspace")

    def test_ack_keeps_settings_changed_while_submission_is_in_flight(self):
        self.bridge.update_desktop_task_settings("task-original", model="next", effort="medium")

        def request(method, params=None, **kwargs):
            if method == "turn/start":
                self.bridge.update_desktop_task_settings("task-original", model="newer", service_tier="priority")
            return self.request(method, params, **kwargs)

        self.client.request.side_effect = request
        self.assertTrue(self.bridge.run_codex_via_app_server("task-original", "hello")[0])
        self.assertEqual(self.bridge.load_state()["pending_task_settings"], {
            "task-original": {"model": "newer", "serviceTier": "priority"},
        })

    def test_default_service_tier_is_explicit_null_in_next_turn(self):
        self.bridge.update_desktop_task_settings("task-original", service_tier="default")
        self.assertEqual(self.bridge.load_state()["pending_task_settings"], {
            "task-original": {"serviceTier": None},
        })
        self.assertTrue(self.bridge.run_codex_via_app_server("task-original", "hello")[0])
        submitted = self.client.request.call_args_list[2].args[1]
        self.assertIn("serviceTier", submitted)
        self.assertIsNone(submitted["serviceTier"])
        self.assertNotIn("model", submitted)
        self.assertNotIn("effort", submitted)
        self.assertEqual(self.bridge.load_state()["pending_task_settings"], {})

    def test_start_timeout_retains_pending_settings_and_submission_settings(self):
        settings = {"model": "next", "effort": "medium", "serviceTier": "priority"}
        self.bridge.update_desktop_task_settings(
            "task-original", model="next", effort="medium", service_tier="priority",
        )
        _run, pending_id, captured, result = self.pending_start()
        self.assertFalse(result[0])
        self.assertEqual({key: captured[key] for key in settings}, settings)
        state = self.bridge.load_state()
        self.assertEqual(state["pending_task_settings"], {"task-original": settings})
        self.assertEqual(state["recoverable_runs"][pending_id]["submitted_settings"], settings)

    def approval_fixture(self, protocol_id, *, subscriber=True, resolution=""):
        self.bridge._active_runs.clear()
        run = self.registered_run()
        run["app_server_client"] = self.client
        request_id = str(protocol_id)
        approval = {
            "type": "command", "request_id": request_id, "protocol_request_id": protocol_id,
            "message_id": "om_active_approval", "resolved": bool(resolution),
            "detail": "echo test", "params": {},
        }
        run["approvals"] = {request_id: approval}
        self.bridge._shared_target_ids = {"task-original"}
        self.bridge.task_by_id = mock.Mock(return_value=run["task"])
        self.bridge.patch_card = mock.Mock()
        self.bridge.update_card = mock.Mock()
        self.bridge.reply = mock.Mock()
        self.bridge.set_run_progress = mock.Mock()
        self.bridge.respond_subscription_approval = mock.Mock(return_value=True)
        state = self.bridge.load_state()
        state["task_subscriptions"] = {"ou_admin": {"task-original": {}}}
        state["subscription_approvals"] = {}
        if subscriber:
            state["subscription_approvals"]["task-original:" + request_id] = {
                "task": run["task"], "approval": dict(approval),
                "recipients": {"ou_admin": {"message_id": "om_subscriber_approval"}},
                "resolved": bool(resolution), "resolution": resolution,
            }
        self.bridge.save_state(state)
        return run, approval

    def test_server_resolved_updates_active_and_subscriber_cards_without_resending(self):
        for protocol_id in (0, "request-x"):
            with self.subTest(protocol_id=protocol_id):
                run, approval = self.approval_fixture(protocol_id)
                self.bridge.handle_shared_codex_event({
                    "method": "serverRequest/resolved",
                    "params": {"threadId": "task-original", "requestId": protocol_id},
                })
                self.assertTrue(approval["resolved"])
                self.assertEqual(self.bridge.subscription_approval_resolution(
                    "task-original", str(protocol_id)), "handled_elsewhere")
                self.assertEqual({call.args[0] for call in self.bridge.patch_card.call_args_list}, {
                    "om_active_approval", "om_subscriber_approval",
                })
                for call in self.bridge.patch_card.call_args_list:
                    self.assertNotIn("button", str(call.args[1]))
                self.bridge.handle_approval_action(run, approval, True, {"message_id": "om_active_approval"})
                self.bridge.handle_subscription_approval_action(
                    "ou_admin", "task-original", str(protocol_id), False,
                    {"message_id": "om_subscriber_approval"},
                )
                self.client.respond.assert_not_called()
                self.bridge.respond_subscription_approval.assert_not_called()

    def test_server_resolved_persists_active_approval_without_subscriber_entry(self):
        run, approval = self.approval_fixture(0, subscriber=False)
        self.bridge.handle_shared_codex_event({
            "method": "serverRequest/resolved",
            "params": {"threadId": "task-original", "requestId": 0},
        })
        self.assertTrue(approval["resolved"])
        self.assertEqual(self.bridge.subscription_approval_resolution("task-original", "0"), "handled_elsewhere")
        self.bridge.handle_approval_action(run, approval, False, {"message_id": "om_active_approval"})
        self.client.respond.assert_not_called()

    def test_server_resolved_does_not_overwrite_prior_approved_resolution(self):
        run, approval = self.approval_fixture("request-x", resolution="approved")
        self.bridge.handle_shared_codex_event({
            "method": "serverRequest/resolved",
            "params": {"threadId": "task-original", "requestId": "request-x"},
        })
        self.assertEqual(self.bridge.subscription_approval_resolution("task-original", "request-x"), "approved")
        self.bridge.handle_approval_action(run, approval, False, {"message_id": "om_active_approval"})
        self.client.respond.assert_not_called()
        card = self.bridge.patch_card.call_args.args[1]
        self.assertEqual(card["header"]["template"], "green")

    def test_compaction_waits_for_terminal_event(self):
        self.client.next_event.side_effect = [{"method": "thread/compacted", "params": {"threadId": "task-original"}}]
        self.bridge.app_server_task_operation("task-original", "thread/compact/start")
        self.assertEqual(self.client.request.call_args.args, ("thread/compact/start", {"threadId": "task-original"}))
        self.client.next_event.assert_called_once()


if __name__ == "__main__":
    unittest.main()
