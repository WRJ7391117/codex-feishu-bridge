from pathlib import Path
import sqlite3
import subprocess
import tempfile
import time
import unittest
from unittest import mock

from tests.test_runtime import load_bridge


class ResultPermissionsTests(unittest.TestCase):
    task = {"id": "task-a", "title": "Home", "project": "private"}
    snapshot = {"status": "completed", "turn_id": "turn-a", "message": "private answer"}

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.bridge = self.reloaded()
        self.bridge.save_state({
            "authorized_chats": {"ou_admin": ["oc_test"]},
            "task_subscriptions": {"ou_admin": {"task-a": {"task_id": "task-a"}}},
        })
        sender = mock.patch.object(subprocess, "run", return_value=self.failed())
        self.addCleanup(sender.stop)
        self.sender = sender.start()

    def reloaded(self):
        b = load_bridge()
        b.STATE_PATH = self.root / "state.json"
        b.log = mock.Mock()
        b.lark_environment = lambda: {}
        b.task_by_id = mock.Mock(return_value=self.task)
        b.result_roots_for_task = mock.Mock(return_value=(self.root,))
        b.follow_result_task = mock.Mock(return_value=False)
        b.original_status = b.update_current_status_card
        b.update_current_status_card = mock.Mock()
        b.REPLY_RETRY_DELAYS = b.CARD_PATCH_RETRY_DELAYS = ()
        return b

    def failed(self):
        return subprocess.CompletedProcess([], 4, "", "EOF")

    def deliver(self, **kwargs):
        self.bridge.deliver_desktop_sync_result(
            "ou_admin", self.task, "om_progress", self.snapshot,
            chat_id="oc_test", reply_message_id="om_source", **kwargs,
        )

    def test_revoked_user_cannot_receive_queued_text_card_or_spooled_attachments(self):
        b = self.bridge
        files = []
        for suffix in ("png", "opus", "pdf"):
            path = self.root / f"result.{suffix}"
            path.write_bytes(b"result")
            files.append(str(path))
        b.prepare_result_images = lambda *args: ("answer", files[:1])
        b.prepare_result_audio = lambda *args: ("answer", files[1:2])
        b.prepare_result_files = lambda *args: ("answer", files[2:])
        self.deliver()
        b = self.reloaded()
        pending = b.load_state()["pending_replies"]
        self.assertCountEqual(
            [entry.get("operation", "text_reply") for entry in pending],
            ["text_reply", "card_patch", "image_reply", "audio_reply", "file_reply"],
        )
        spooled = [Path(entry.get("image") or entry["file"]) for entry in pending
                   if "file" in entry or "image" in entry]
        self.assertTrue(all(path.is_file() for path in spooled))
        b.ALLOWED_USERS.clear()
        self.sender.reset_mock()
        for _ in pending:
            self.assertTrue(b.retry_pending_replies(now=time.time() + 100))
        self.sender.assert_not_called()
        self.assertFalse(b.load_state()["pending_replies"])
        self.assertFalse(any(path.exists() for path in spooled))

    def test_permissions_rechecked_for_each_reply_and_retry(self):
        b = self.bridge
        b.REPLY_RETRY_DELAYS = (0,)

        def revoke(*args, **kwargs):
            b.ALLOWED_USERS["ou_admin"] = {"another"}
            return self.failed()

        self.sender.side_effect = revoke
        b.deliver_desktop_sync_result(
            "ou_admin", self.task, "", self.snapshot,
            chat_id="oc_test", reply_message_id="om_source",
        )
        self.sender.assert_called_once()
        self.assertIn("--text", self.sender.call_args.args[0])

    def test_archived_or_moved_task_and_revoked_chat_block_delivery(self):
        b = self.bridge
        b.task_by_id.return_value = None
        self.deliver()
        b.task_by_id.return_value = dict(self.task, project="another")
        self.deliver()
        b.task_by_id.return_value = self.task
        b.save_state({"authorized_chats": {"ou_other": ["oc_test"]}})
        self.deliver()
        self.sender.assert_not_called()
        self.assertFalse(b.load_state().get("pending_replies"))

    def test_temporary_database_failure_preserves_pending_result(self):
        b = self.bridge
        b.task_by_id.side_effect = sqlite3.OperationalError("locked")
        b.deliver_desktop_sync_result(
            "ou_admin", self.task, "", self.snapshot,
            chat_id="oc_test", reply_message_id="om_source",
        )
        self.assertTrue(b.retry_pending_replies(now=time.time() + 100))
        self.sender.assert_not_called()
        item, = b.load_state()["pending_replies"]
        b.task_by_id.side_effect = None
        b.reply = mock.Mock(return_value=True)
        self.assertTrue(b.retry_pending_replies(now=item["next_attempt_at"]))
        self.assertIn("private answer", b.reply.call_args_list[0].args[1])
        self.assertFalse(b.load_state()["pending_replies"])

    def test_cancelled_subscription_stops_queued_and_new_delivery(self):
        b = self.bridge
        b.send_card = mock.Mock(return_value=(True, "oc_test", "om_card"))
        self.assertTrue(b.deliver_task_subscription_result("ou_admin", self.task, self.snapshot))
        state = b.load_state()
        state["task_subscriptions"].clear()
        b.save_state(state)
        self.sender.reset_mock()
        self.assertTrue(b.retry_pending_replies(now=time.time() + 100))
        b.deliver_task_subscription_result("ou_admin", self.task, self.snapshot)
        b.send_card.assert_called_once()
        self.sender.assert_not_called()

    def test_full_chunks_keep_whitespace_order_and_retry_keys_across_restart(self):
        b = self.bridge
        b.MAX_REPLY_CHARS = 64
        prefix = b.task_status_prefix(self.task, "桌面结果已同步")
        result = "A" * (63 - len(prefix)) + "\n\n" + "B" * 90 + "末尾"
        b.deliver_desktop_sync_result(
            "ou_admin", self.task, "", dict(self.snapshot, message=result),
            chat_id="oc_test", reply_message_id="om_source",
        )
        first = self.sender.call_args_list[0].args[0]
        self.assertIn("--text", first)
        self.sender.assert_called_once()
        attempt = time.time() + 20
        self.assertTrue(b.retry_pending_replies(now=attempt))
        self.assertFalse(b.retry_pending_replies(now=attempt + 1))
        self.sender.reset_mock()
        b = self.reloaded()
        b.MAX_REPLY_CHARS = 64
        self.sender.return_value = subprocess.CompletedProcess([], 0, '{"ok":true}', "")
        for _ in range(3):
            self.assertTrue(b.retry_pending_replies(now=time.time() + 100))
        commands = [call.args[0] for call in self.sender.call_args_list]
        self.assertEqual(commands[0], first)
        self.assertEqual("".join(cmd[cmd.index("--text") + 1] for cmd in commands), prefix + result)
        self.assertEqual(len({cmd[cmd.index("--idempotency-key") + 1] for cmd in commands}), 3)

    def test_new_result_card_is_lower_priority_and_bounded(self):
        b = self.bridge
        with b.result_delivery_scope("ou_admin", self.task, "oc_test"):
            b.queue_pending_result_card("om_source", {"schema": "2.0"}, "restart-turn")
            b.queue_pending_reply("om_source", "answer", "final", "network")
        b.reply_card_message = mock.Mock(return_value=(False, None))
        b.reply = mock.Mock(return_value=True)
        self.assertTrue(b.retry_pending_replies(now=time.time() + 100))
        b.reply_card_message.assert_not_called()
        for index in range(b.MAX_PENDING_CARD_PATCH_ATTEMPTS + 1):
            b.retry_pending_replies(now=time.time() + 10000 * (index + 1))
        self.assertEqual(b.reply_card_message.call_count, b.MAX_PENDING_CARD_PATCH_ATTEMPTS)
        self.assertFalse(b.load_state()["pending_replies"])

    def test_legacy_final_without_owner_is_retained_off_the_active_queue(self):
        b = self.bridge
        item = {"message_id": "om_old", "text": "private answer", "kind": "final"}
        b.save_state({"pending_replies": [item]})
        self.assertTrue(b.retry_pending_replies())
        self.sender.assert_not_called()
        state = b.load_state()
        self.assertFalse(state["pending_replies"])
        self.assertIn(item, state["unverified_result_replies"])

    def test_card_without_chat_requires_the_same_user_and_bound_message(self):
        b = self.bridge
        b.send_card = mock.Mock(return_value=(True, "oc_test", "om_sync"))
        b.send_menu_card("ou_admin", {}, {}, "desktop-sync-confirm-test")
        self.assertEqual(b.result_chat_id("ou_admin", "om_sync", ""), "oc_test")
        self.assertEqual(b.result_chat_id("ou_admin", "om_unknown", ""), "")
        self.assertEqual(b.result_chat_id("ou_other", "om_sync", "oc_test"), "")
        self.assertEqual(b.result_chat_id("ou_admin", "om_sync", "oc_other"), "")

    def test_original_run_revoked_before_completion_never_sends_a_result(self):
        b = self.bridge
        run = b.new_run("ou_admin", "oc_test", "om_source", self.task, [], [], "om_progress")
        b.run_codex = mock.Mock(return_value=(True, "private answer", []))
        b.restore_pending_task_name = mock.Mock()
        b.start_next_queued_input = mock.Mock()
        b.remove_active_run = mock.Mock()
        b.task_by_id.return_value = None
        b.process_message_run(run, "prompt", [], [], "", "text")
        self.sender.assert_not_called()
        b.update_current_status_card.assert_not_called()
        self.assertFalse(b.load_state().get("pending_replies"))

    def test_status_card_rechecks_its_own_chat_before_retry(self):
        b = self.bridge
        state = b.load_state()
        state["current_status_cards"] = {"ou_admin": {"message_id": "om_status", "chat_id": "oc_status"}}
        state["authorized_chats"]["ou_admin"].append("oc_status")
        b.save_state(state)
        b.record_task_exchange("ou_admin", "task-a", answer="private answer")
        b.update_current_status_card = b.original_status
        with b.result_delivery_scope("ou_admin", self.task, "oc_test"):
            b.update_current_status_card("ou_admin", task=self.task)
        state = b.load_state()
        self.assertTrue(state["pending_replies"])
        state["authorized_chats"]["ou_admin"].remove("oc_status")
        b.save_state(state)
        self.sender.reset_mock()
        self.assertTrue(b.retry_pending_replies(now=time.time() + 100))
        b.update_current_status_card("ou_admin", task=self.task)
        self.sender.assert_not_called()

    def test_legacy_exact_recovery_binding_preserves_the_full_long_result(self):
        b = self.bridge
        b.MAX_REPLY_CHARS = 20
        result = "a" * 45
        state = b.load_state()
        state["pending_replies"] = [{"message_id": "om_source", "text": result, "kind": "final"}]
        state["recoverable_runs"] = {"turn": {
            "user_id": "ou_admin", "chat_id": "oc_test", "task": self.task,
            "source_message_id": "om_source",
        }}
        b.save_state(state)
        self.sender.return_value = subprocess.CompletedProcess([], 0, '{"ok":true}', "")
        for _ in range(4):
            b.retry_pending_replies(now=time.time() + 100)
        commands = [call.args[0] for call in self.sender.call_args_list]
        self.assertEqual("".join(cmd[cmd.index("--text") + 1] for cmd in commands), result)
        self.assertFalse(b.load_state()["pending_replies"])

    def replace_subscription(self, created_at, cursor=0):
        b = self.bridge
        state = b.load_state()
        values = state["task_subscriptions"]["ou_admin"]
        if created_at is None:
            values.pop("task-a")
        else:
            values["task-a"] = {"task_id": "task-a", "created_at": created_at, "cursor_offset": cursor}
        b.save_state(state)

    def test_resubscription_does_not_revive_text_file_or_status_retry(self):
        b = self.bridge
        self.replace_subscription(1)
        document = self.root / "result.pdf"
        document.write_bytes(b"private")
        b.prepare_result_files = lambda text, roots: (text, [str(document)])
        b.update_current_status_card = b.original_status
        b.send_card = mock.Mock(side_effect=[(True, "oc_test", "om_card"), (False, None, None)])
        self.assertTrue(b.deliver_task_subscription_result("ou_admin", self.task, self.snapshot))
        b.update_current_status_card("ou_admin", task=self.task, ensure=True)
        pending = b.load_state()["pending_replies"]
        self.assertCountEqual([p.get("operation", "text_reply") for p in pending],
                              ["text_reply", "file_reply", "menu_card"])
        self.replace_subscription(2)
        b = self.reloaded()
        self.sender.reset_mock()
        for _ in pending:
            self.assertTrue(b.retry_pending_replies(now=time.time() + 100))
        self.sender.assert_not_called()
        self.assertFalse(b.load_state()["pending_replies"])
        self.assertNotIn("private answer", str(b.current_status_card_for_user("ou_admin", self.task)))

    def test_cancelled_subscription_blocks_status_patch_and_scheduled_summary(self):
        b = self.bridge
        self.replace_subscription(1)
        state = b.load_state()
        state["current_status_cards"] = {"ou_admin": {"message_id": "om_status", "chat_id": "oc_test"}}
        b.save_state(state)
        b.update_current_status_card = b.original_status
        b.follow_result_task.return_value = True
        b.send_card = mock.Mock(side_effect=[(True, "oc_test", "om_card"), (False, None, None)])
        b.reply = mock.Mock(return_value=True)
        self.assertTrue(b.deliver_task_subscription_result("ou_admin", self.task, self.snapshot))
        self.assertIn("private answer", str(b.load_state()["pending_replies"]))
        self.assertIn("ou_admin", b._identity_refresh_pending)
        self.replace_subscription(None)
        self.sender.reset_mock()
        self.assertTrue(b.retry_pending_replies(now=time.time() + 100))
        b.tracked_operation_started = mock.Mock(return_value=True)
        b.tracked_operation_finished = b._shutdown_event.set
        b.identity_refresh_loop()
        self.sender.assert_not_called()
        self.assertEqual(b.send_card.call_count, 2)
        self.assertNotIn("private answer", str(b.current_status_card_for_user("ou_admin", self.task)))

    def test_replaced_subscription_ignores_old_scan_and_checkpoint(self):
        b = self.bridge
        self.replace_subscription(1)
        b.recent_tasks = mock.Mock(return_value=[self.task])
        b.rollout_path_for_task = mock.Mock(return_value=None)
        b.task_history_backend = mock.Mock(return_value="database")
        b.scan_database_subscription = mock.Mock(return_value={
            "available": True, "history_backend": "database", "cursor_offset": 90,
            "deliveries": [dict(self.snapshot, cursor_offset=50), dict(self.snapshot, turn_id="turn-b")],
        })

        def replace(*args):
            self.replace_subscription(2, cursor=100)
            return True, "oc_test", "om_card"

        b.send_card = mock.Mock(side_effect=replace)
        b.poll_task_subscriptions()
        b.send_card.assert_called_once()
        self.sender.assert_not_called()
        entry = b.load_state()["task_subscriptions"]["ou_admin"]["task-a"]
        self.assertEqual(entry["cursor_offset"], 100)

    def test_old_poll_cannot_overwrite_either_checkpoint_after_resubscription(self):
        b = self.bridge
        self.replace_subscription(1)
        b.recent_tasks = mock.Mock(return_value=[self.task])
        b.rollout_path_for_task = mock.Mock(return_value=None)
        b.task_history_backend = mock.Mock(return_value="database")
        b.scan_database_subscription = mock.Mock(return_value={
            "available": True, "history_backend": "database", "cursor_offset": 90,
            "deliveries": [dict(self.snapshot, cursor_offset=50)],
        })

        def delivered(*args):
            self.replace_subscription(2, cursor=100)
            return True

        b.deliver_task_subscription_result = mock.Mock(side_effect=delivered)
        b.poll_task_subscriptions()
        b.deliver_task_subscription_result.assert_called_once()
        entry = b.load_state()["task_subscriptions"]["ou_admin"]["task-a"]
        self.assertEqual(entry, {"task_id": "task-a", "created_at": 2, "cursor_offset": 100})
