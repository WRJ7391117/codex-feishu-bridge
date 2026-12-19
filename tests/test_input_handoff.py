import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.test_runtime import load_bridge


class InputHandoffTests(unittest.TestCase):
    def setUp(self):
        b = self.bridge = load_bridge()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        b.STATE_PATH = Path(directory.name) / "state.json"
        self.task = {"id": "task", "title": "Task", "project": "Bridge"}
        self.entry = {
            "task": self.task, "queue_id": "head", "user_id": "ou_admin",
            "chat_id": "oc_test", "source_message_id": "om_source",
            "content": "hello", "progress_message_id": "om_card", "ready": True,
            "queue_reason": "writer_conflict",
        }
        b.save_state({"pending_inputs": [self.entry]})
        for name in (
            "log", "write_runtime_status", "patch_card", "reply", "reply_or_queue",
            "schedule_queued_card_refresh", "schedule_user_task_identity_refresh",
            "update_current_status_card", "restore_pending_task_name",
            "record_task_exchange", "start_tracked_thread",
        ):
            setattr(b, name, mock.Mock())
        b.task_by_id = mock.Mock(return_value=self.task)
        b.latest_task_turn = mock.Mock(return_value={})
        b.follow_result_task = mock.Mock(return_value=False)
        b.result_roots_for_task = mock.Mock(return_value=[])
        b.codex_writer_locked = mock.Mock(return_value=False)
        self.legacy_desktop = b.run_codex_via_desktop
        b.run_codex_via_desktop = mock.Mock(return_value=("unavailable", "ipc-not-listening", []))
        b.cli_resume_preflight = mock.Mock(return_value=(True, ""))
        self.client = mock.MagicMock()
        self.client.__enter__.return_value = self.client
        b.codex_app_server_client = mock.Mock(return_value=self.client)
        self.client.request.side_effect = self.request

    def request(self, method, params, **kwargs):
        if method in ("thread/read", "thread/resume"):
            return {"thread": {"id": "task"}}
        self.fail(f"Unexpected request {method}")

    def claim(self, now=None):
        b = self.bridge
        self.assertTrue(b.start_next_queued_input("task", now))
        return b.start_tracked_thread.call_args.kwargs["args"]

    def restart(self):
        b = self.bridge
        b._active_runs.clear()
        b.recover_unready_inputs()
        b._handle_message_event_once = mock.Mock()
        b.handle_message_event({"message_id": "om_source"})
        b._handle_message_event_once.assert_not_called()

    def cancel(self, chat_id="oc_test"):
        self.bridge.handle_card_event({
            "type": "card.action.trigger", "event_id": "evt-" + chat_id,
            "operator_id": "ou_admin", "chat_id": chat_id, "message_id": "om_card",
            "action_tag": "button", "action_value": json.dumps({
                "action": "cancel_queued_input", "queue_id": "head",
            }),
        })

    def test_claim_survives_restart_in_fifo_order_with_attachments(self):
        b = self.bridge
        head = {**self.entry, "image_keys": ["photo"], "file_keys": ["file"]}
        tail = {**self.entry, "queue_id": "next", "source_message_id": "om_next"}
        b.save_state({"pending_inputs": [head, tail], "processed": ["om_source"]})
        self.claim()
        b.prepare_active_run_recovery()
        self.restart()
        self.assertEqual(b.load_state()["pending_inputs"], [head, tail])
        self.assertEqual(self.claim()[1:4], ("hello", ["photo"], ["file"]))

    def test_temporary_database_failures_keep_head_and_back_off(self):
        b = self.bridge
        b.task_by_id.side_effect = sqlite3.OperationalError("database is locked")
        b.run_codex = mock.Mock()
        for _ in range(2):
            args = self.claim(now=float("inf"))
            b.process_message_run(*args)
            self.assertIsNone(b.active_run_for_task("task"))
            self.assertFalse(b.start_next_queued_input("task"))
            self.assertEqual(b.load_state()["pending_inputs"][0]["queue_id"], "head")
        b.run_codex.assert_not_called()
        b.task_by_id.side_effect = None
        self.assertEqual(self.claim(now=float("inf"))[1], "hello")

    def test_cancel_after_claim_stops_worker_and_survives_restart(self):
        b = self.bridge
        args = self.claim()
        self.cancel("oc_other")
        self.assertFalse(args[0]["cancel_event"].is_set())
        self.cancel()
        self.assertTrue(args[0]["cancel_event"].is_set())
        b.process_message_run(*args)
        self.client.request.assert_not_called()
        self.assertIn("已取消", json.dumps(b.patch_card.call_args, ensure_ascii=False))
        self.restart()
        self.assertFalse(b.start_next_queued_input("task"))

    def test_cancel_during_busy_retry_cannot_resurrect_input(self):
        b = self.bridge

        def busy(*args, **kwargs):
            self.cancel()
            return False, "当前 task 正在运行，请稍后重试。", []

        b.run_codex = busy
        b.process_message_run(*self.claim())
        self.assertFalse(b.load_state()["pending_inputs"])

    def test_cancel_during_final_snapshot_prevents_start(self):
        b = self.bridge
        b.latest_task_turn.side_effect = lambda *_: self.cancel() or {}
        b.process_message_run(*self.claim())
        self.assertNotIn("turn/start", [c.args[0] for c in self.client.request.call_args_list])
        self.assertFalse(b.load_state().get("recoverable_runs"))

    def test_uncertain_start_is_only_reconciled_and_late_cancel_is_explained(self):
        b = self.bridge

        def request(method, params, **kwargs):
            if method == "turn/start":
                raise b.AppServerError("lost response", request_sent=True)
            return self.request(method, params)

        self.client.request.side_effect = request
        b.process_message_run(*self.claim())
        self.restart()
        self.assertFalse(b.start_next_queued_input("task"))
        self.assertEqual(len(b.load_state()["recoverable_runs"]), 1)
        self.cancel()
        self.assertIn("Codex", str(b.reply.call_args))
        self.assertEqual(len(b.load_state()["recoverable_runs"]), 1)

    def test_native_handoff_and_acknowledged_turn_are_not_replayed(self):
        b = self.bridge

        def request(method, params, **kwargs):
            if method == "thread/resume":
                raise b.AppServerError("conflict", request_sent=True, server_error={
                    "message": "already has an active writer",
                })
            if method == "thread/queue/add":
                return {"queuedSubmission": {"id": "q", "clientUserMessageId": params["clientUserMessageId"]}}
            return self.request(method, params)

        self.client.request.side_effect = request
        args = self.claim()
        b.process_message_run(*args)
        self.restart()
        self.assertFalse(b.load_state()["pending_inputs"])
        b.record_shared_submission_turn("task", {
            "id": "turn", "items": [{"type": "userMessage", "clientId": b.feishu_client_message_id(args[0])}],
        })
        self.restart()
        self.assertFalse(b.start_next_queued_input("task"))
        self.assertEqual(list(b.load_state()["recoverable_runs"]), ["turn"])
        self.assertEqual([c.args[0] for c in self.client.request.call_args_list].count("thread/queue/add"), 1)

    def test_startup_batches_receipts_and_skips_unchanged_state(self):
        b = self.bridge
        b.save_state({"pending_inputs": [
            {"source_message_id": f"om_{i}", "ready": False} for i in range(50)
        ]})
        with mock.patch.object(b, "load_state", wraps=b.load_state) as load, \
                mock.patch.object(b, "save_state", wraps=b.save_state) as save:
            b.recover_unready_inputs()
            self.assertEqual((load.call_count, save.call_count), (1, 1))
            b.recover_unready_inputs()
            self.assertEqual((load.call_count, save.call_count), (2, 1))
        self.assertEqual(len(b.load_state()["processed_events"]), 50)

    def stop(self, run):
        self.bridge.handle_card_event({
            "type": "card.action.trigger", "event_id": "evt-stop",
            "operator_id": "ou_admin", "chat_id": "oc_test", "message_id": "om_card",
            "action_tag": "button", "action_value": json.dumps({
                "action": "stop_run", "run_id": run["run_id"],
            }),
        })

    def test_stop_on_preparing_card_is_durable_before_worker_runs(self):
        b = self.bridge
        self.stop(self.claim()[0])
        self.restart()
        self.assertFalse(b.start_next_queued_input("task"))

    def test_worker_start_failure_releases_slot_and_keeps_head(self):
        b = self.bridge
        b.start_tracked_thread.side_effect = RuntimeError("cannot start worker")
        self.assertFalse(b.start_next_queued_input("task"))
        self.assertIsNone(b.active_run_for_task("task"))
        self.assertEqual(b.load_state()["pending_inputs"][0]["queue_id"], "head")
        self.assertFalse(b.start_next_queued_input("task"))

    def test_definitely_unsent_and_busy_start_return_to_head_then_cancel(self):
        b = self.bridge
        errors = iter([
            b.AppServerError("disconnected", request_sent=False),
            b.AppServerError("busy", request_sent=True, server_error={"message": "thread is busy"}),
        ])

        def request(method, params, **kwargs):
            if method == "turn/start":
                raise next(errors)
            return self.request(method, params)

        self.client.request.side_effect = request
        for _ in range(2):
            b.process_message_run(*self.claim(now=float("inf")))
            self.assertFalse(b.load_state()["recoverable_runs"])
            self.assertEqual(b.load_state()["pending_inputs"][0]["queue_id"], "head")
        self.cancel()
        self.restart()
        self.assertFalse(b.start_next_queued_input("task", now=float("inf")))

    def prepare_legacy_ipc(self):
        b = self.bridge
        b.run_codex_via_desktop = self.legacy_desktop
        b.DESKTOP_IPC_SOCKET = b.STATE_PATH.with_name("ipc.sock")
        b.DESKTOP_IPC_SOCKET.touch()
        b.rollout_path_for_task = mock.Mock(return_value=None)
        b.database_task_exists = mock.Mock(return_value=True)
        b.task_working_directory = mock.Mock(return_value="")
        b.initialize_desktop_connection = mock.Mock(return_value="client")
        b.send_ipc_message = mock.Mock(side_effect=ConnectionError)

    def test_legacy_ipc_stop_while_connecting_prevents_send(self):
        b = self.bridge
        self.prepare_legacy_ipc()
        args = self.claim()
        b.task_working_directory.side_effect = lambda *_: self.stop(args[0]) or ""
        with mock.patch.object(b.socket, "socket"):
            b.process_message_run(*args)
        b.send_ipc_message.assert_not_called()
        self.restart()
        self.assertFalse(b.load_state()["pending_inputs"])

    def test_legacy_ipc_connection_loss_after_send_is_not_replayed(self):
        b = self.bridge
        self.prepare_legacy_ipc()
        with mock.patch.object(b.socket, "socket"):
            b.process_message_run(*self.claim())
        self.restart()
        request = b.send_ipc_message.call_args.args[1]["params"]["turnStart"]["request"]
        self.assertIn("pending:" + request["clientUserMessageId"], b.load_state()["recoverable_runs"])
        self.assertFalse(b.start_next_queued_input("task"))
        self.client.request.assert_not_called()

    def test_transport_timeout_before_turn_start_preserves_queue_head(self):
        b = self.bridge
        for stage in ("initialize", "thread/read", "thread/resume"):
            with self.subTest(stage=stage):
                timeout = b.AppServerError("lost response", request_sent=True)

                def request(method, params, **kwargs):
                    if method == stage:
                        raise timeout
                    return self.request(method, params)

                b.save_state({"pending_inputs": [self.entry]})
                self.client.initialize.side_effect = timeout if stage == "initialize" else None
                self.client.request.side_effect = request
                b.process_message_run(*self.claim())
                self.restart()
                self.assertFalse(b.load_state().get("recoverable_runs"))
                self.assertEqual([item["queue_id"] for item in b.load_state()["pending_inputs"]], ["head"])
                self.assertFalse(b.start_next_queued_input("task"))
                self.assertNotIn("turn/start", [c.args[0] for c in self.client.request.call_args_list])

    def test_confirmed_legacy_turn_recovers_after_following_disconnect(self):
        b = self.bridge
        self.prepare_legacy_ipc()
        b.send_ipc_message.side_effect = None
        b.wait_for_ipc_response = mock.Mock(return_value={
            "resultType": "success", "result": {"result": {"turn": {"id": "turn-confirmed"}}},
        })
        for error in (ConnectionError, RuntimeError):
            with self.subTest(error=error):
                b.save_state({"pending_inputs": [self.entry]})
                b.send_ipc_message.reset_mock()
                b.begin_desktop_following = mock.Mock(side_effect=error)
                with mock.patch.object(b.socket, "socket"):
                    b.process_message_run(*self.claim())
                self.restart()
                self.assertEqual(list(b.load_state()["recoverable_runs"]), ["turn-confirmed"])
                self.assertFalse(b.start_next_queued_input("task"))
                b.advance_task_turn = mock.Mock(return_value={"status": "completed", "message": "done"})
                b.deliver_desktop_sync_result = mock.Mock()
                self.assertTrue(b.retry_recoverable_runs(force=True))
                self.assertFalse(b.retry_recoverable_runs(force=True))
                b.deliver_desktop_sync_result.assert_called_once()
                self.assertEqual(b.deliver_desktop_sync_result.call_args.kwargs["reply_message_id"], "om_source")
                b.send_ipc_message.assert_called_once()
                self.client.request.assert_not_called()
