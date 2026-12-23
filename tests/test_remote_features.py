import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock


BRIDGE_PATH = (
    Path(__file__).resolve().parents[1]
    / "Resources/bridge/feishu_codex_bridge.py"
)


def load_bridge():
    temporary = tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False)
    temporary.write(
        '{"allowed_users": [{"open_id": "ou_admin", "name": "Admin", '
        '"allowed_projects": ["*"]}]}'
    )
    temporary.close()
    previous = os.environ.get("CODEX_FEISHU_BRIDGE_CONFIG")
    os.environ["CODEX_FEISHU_BRIDGE_CONFIG"] = temporary.name
    try:
        spec = importlib.util.spec_from_file_location("bridge_remote_test", BRIDGE_PATH)
        module = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(module)
        return module
    finally:
        Path(temporary.name).unlink()
        if previous is None:
            os.environ.pop("CODEX_FEISHU_BRIDGE_CONFIG", None)
        else:
            os.environ["CODEX_FEISHU_BRIDGE_CONFIG"] = previous


class RemoteFeatureTests(unittest.TestCase):
    def setUp(self):
        self.bridge = load_bridge()
        self.temporary = tempfile.TemporaryDirectory()
        self.bridge.STATE_PATH = Path(self.temporary.name) / "state.json"
        self.bridge.LOG_PATH = Path(self.temporary.name) / "bridge.log"
        self.bridge.desktop_connection_status = mock.Mock(return_value={"available": True, "reason": ""})
        self.bridge.send_card = mock.Mock(
            return_value=(True, "oc_test", "om_current_status")
        )

    def tearDown(self):
        self.temporary.cleanup()

    def test_save_state_restricts_state_file_permissions(self):
        self.bridge.STATE_PATH.write_text("{}\n", encoding="utf-8")
        self.bridge.STATE_PATH.chmod(0o644)

        self.bridge.save_state({"queued_turns": []})

        self.assertEqual(self.bridge.STATE_PATH.stat().st_mode & 0o777, 0o600)

    def test_global_run_limit_queues_different_tasks(self):
        self.bridge.MAX_CONCURRENT_RUNS = 2
        runs = [
            self.bridge.new_run(
                "ou_admin",
                "oc_test",
                f"om_{index}",
                {"id": f"task-{index}", "title": f"Task {index}", "project": "deepori"},
                [],
                [],
            )
            for index in range(3)
        ]

        self.assertTrue(self.bridge.claim_active_run(runs[0]))
        self.assertTrue(self.bridge.claim_active_run(runs[1]))
        self.assertFalse(self.bridge.claim_active_run(runs[2]))

    def test_same_task_never_runs_twice_even_below_global_limit(self):
        self.bridge.MAX_CONCURRENT_RUNS = 3
        task = {"id": "task-a", "title": "Home", "project": "deepori"}
        first = self.bridge.new_run("ou_admin", "oc_test", "om_1", task, [], [])
        second = self.bridge.new_run("ou_admin", "oc_test", "om_2", task, [], [])

        self.assertTrue(self.bridge.claim_active_run(first))
        self.assertFalse(self.bridge.claim_active_run(second))
        self.assertEqual(second["queue_reason"], "same_task")

    def test_different_tasks_in_same_project_run_in_parallel_until_global_limit(self):
        self.bridge.MAX_CONCURRENT_RUNS = 2
        first = self.bridge.new_run(
            "ou_admin", "oc_test", "om_1", self.tasks()[0], [], []
        )
        second = self.bridge.new_run(
            "ou_admin", "oc_test", "om_2", self.tasks()[1], [], []
        )
        third = self.bridge.new_run(
            "ou_admin",
            "oc_test",
            "om_3",
            {"id": "task-d", "title": "API", "project": "deepori"},
            [],
            [],
        )

        self.assertTrue(self.bridge.claim_active_run(first))
        self.assertTrue(self.bridge.claim_active_run(second))
        self.assertFalse(self.bridge.claim_active_run(third))
        self.assertEqual(third["queue_reason"], "global_limit")
        self.assertEqual(third["active_run_count"], 2)

    def tasks(self):
        return [
            {"id": "task-a", "title": "Home", "project": "deepori"},
            {"id": "task-b", "title": "Site", "project": "deepori"},
            {"id": "task-c", "title": "Paper", "project": "thesis"},
        ]

    def assert_task_title_visible_in_body(self, card, title):
        markdown = "\n".join(
            str(element.get("content") or "")
            for element in card.get("body", {}).get("elements", [])
            if isinstance(element, dict) and element.get("tag") == "markdown"
        )
        self.assertIn(title, markdown)

    def test_every_task_scoped_card_shows_the_complete_task_title_in_its_body(self):
        title = "这是一个用于核对飞书手机卡片完整显示的很长的 Codex Task 名称"
        task = {"id": "task-long", "title": title, "project": "Evolution"}
        run = {
            "run_id": "run-long",
            "task": task,
            "status": "正在处理",
            "outcome": "running",
            "started_at": time.time(),
            "timeline": [],
            "is_current_task": True,
        }
        queued = {
            "queue_id": "queue-long",
            "task": task,
            "queue_reason": "same_task",
            "image_keys": [],
            "file_keys": [],
            "is_current_task": True,
        }
        approval = {
            "request_id": "approval-long",
            "type": "permission",
            "detail": "需要用户确认",
        }
        usage = {
            "title": "当日 Task 用量分析",
            "subtitle": "今天",
            "scope": "daily",
            "total_tokens": 100,
            "tasks": [
                {
                    "task": task,
                    "model_calls": 1,
                    "total_tokens": 100,
                    "share_percent": 100,
                    "assessment": "正常",
                    "reason": "常规交互",
                }
            ],
        }
        workflow = {
            "workflow_id": "workflow-long",
            "event_id": "event-long",
            "decision_token": "token-long",
            "task_id": "自动化工作流",
            "status": "user_action_required",
            "summary": "请选择下一步",
            "workbench_url": "https://example.com",
            "actions": [],
        }
        cards = {
            "desktop_sync": self.bridge.build_desktop_sync_card(task, "running"),
            "desktop_sync_confirmation": self.bridge.build_desktop_sync_confirmation_card(
                task, "running"
            ),
            "desktop_sync_canceled": self.bridge.build_desktop_sync_canceled_card(task),
            "task_settings": self.bridge.build_task_settings_card(task, {}),
            "context_compaction": self.bridge.build_compact_task_context_card(task),
            "run": self.bridge.build_run_card(run),
            "queued": self.bridge.build_queued_card(queued, 1),
            "approval": self.bridge.build_approval_card(run, approval),
            "approval_completed": self.bridge.completed_approval_card(
                run, approval, True
            ),
            "task_switch": self.bridge.build_task_card(
                [task], task["id"], task["project"]
            ),
            "task_subscription": self.bridge.build_task_subscriptions_card(
                [task], {}, task["id"], task["project"]
            ),
            "task_subscription_result": self.bridge.build_task_subscription_result_card(
                task, "completed"
            ),
            "task_switch_canceled": self.bridge.build_task_switch_canceled_card(task),
            "archive": self.bridge.build_archive_task_card(task),
            "current_status": self.bridge.build_current_status_card(task, "空闲", 0, 0),
            "task_usage": self.bridge.build_task_usage_analysis_card(usage),
        }
        with mock.patch.object(
            self.bridge,
            "workflow_task_route",
            return_value=(task, task),
        ):
            cards["workflow"] = self.bridge.build_workflow_card(
                workflow,
                user_id="ou_admin",
            )

        for name, card in cards.items():
            with self.subTest(card=name):
                self.assert_task_title_visible_in_body(card, title)

    def test_task_identity_text_is_consistent_across_plain_replies(self):
        task = self.tasks()[0]

        self.assertEqual(
            self.bridge.current_task_text(task),
            "🟢 当前 Task\n项目：deepori\nTask：Home",
        )
        self.assertEqual(
            self.bridge.current_task_changed_text(task),
            "✅ 当前 Task 已切换\n项目：deepori\nTask：Home",
        )
        self.assertEqual(
            self.bridge.task_status_prefix(task, "已完成"),
            "🟢 当前 Task\n项目：deepori\nTask：Home\n状态：已完成\n\n",
        )
        self.assertEqual(
            self.bridge.task_status_prefix(task, "已完成", False),
            "🔵 结果所属 Task\n项目：deepori\nTask：Home\n状态：已完成\n\n",
        )

    def test_help_uses_current_bot_menu_structure(self):
        help_text = self.bridge.help_text()
        for label in (
            "Task 管理",
            "桌面task",
            "订阅桌面 Task",
            "接续当前 Task",
            "接续其他 Task",
            "Codex 额度用量",
        ):
            self.assertIn(label, help_text)

    def test_running_queued_and_approval_cards_show_current_task_identity(self):
        task = self.tasks()[0]
        run = {
            "run_id": "run-1",
            "task": task,
            "status": "运行中",
            "outcome": "running",
            "started_at": time.time(),
            "attachment_count": 0,
        }
        entry = {
            "queue_id": "queue-1",
            "task": task,
            "image_keys": [],
            "file_keys": [],
        }
        approval = {
            "type": "command",
            "request_id": "request-1",
            "detail": "运行测试",
        }

        cards = [
            (self.bridge.build_run_card(run), "运行中"),
            (self.bridge.build_queued_card(entry, 1), "已排队"),
            (self.bridge.build_approval_card(run, approval), "待处理"),
        ]
        for card, status in cards:
            with self.subTest(status=status):
                self.assertEqual(card["header"]["title"]["content"], "Task：Home")
                self.assertEqual(card["header"]["subtitle"]["content"], "项目：deepori")
                self.assertEqual(
                    [tag["text"]["content"] for tag in card["header"]["text_tag_list"]],
                    ["当前 Task", status],
                )

        self.assertIn(
            "Codex 请求运行命令",
            self.bridge.build_approval_card(run, approval)["body"]["elements"][0]["content"],
        )

    def test_old_task_cards_stop_claiming_to_be_current_after_switch(self):
        task = self.tasks()[0]
        run = {
            "run_id": "run-1",
            "task": task,
            "status": "运行中",
            "outcome": "running",
            "started_at": time.time(),
            "attachment_count": 0,
            "is_current_task": False,
        }
        queued = {
            "queue_id": "queue-1",
            "task": task,
            "image_keys": [],
            "file_keys": [],
            "is_current_task": False,
        }

        self.assertEqual(
            self.bridge.build_run_card(run)["header"]["text_tag_list"][0]["text"]["content"],
            "运行 Task",
        )
        self.assertEqual(
            self.bridge.build_queued_card(queued, 1)["header"]["text_tag_list"][0]["text"]["content"],
            "排队 Task",
        )

    def test_queue_card_explains_global_capacity_and_same_task_reasons(self):
        base = {
            "queue_id": "queue-1",
            "task": self.tasks()[0],
            "image_keys": [],
            "file_keys": [],
        }
        same_task = self.bridge.build_queued_card(
            {**base, "queue_reason": "same_task"},
            2,
        )
        global_limit = self.bridge.build_queued_card(
            {
                **base,
                "queue_reason": "global_limit",
                "active_run_count": 2,
                "max_concurrent_runs": 2,
            },
            1,
        )

        self.assertIn("同一 Task 正在运行", same_task["body"]["elements"][0]["content"])
        self.assertIn("本 Task 队列：第 2 条", same_task["body"]["elements"][0]["content"])
        self.assertIn("全局并发已满（2/2）", global_limit["body"]["elements"][0]["content"])

    def test_task_card_filters_by_project_without_truncating_project_tasks(self):
        card = self.bridge.build_task_card(self.tasks(), "task-a", "deepori")
        selectors = {
            item.get("name"): item
            for item in card["body"]["elements"]
            if item.get("tag") == "select_static"
        }

        self.assertEqual(selectors["project_selector"]["initial_option"], "deepori")
        self.assertEqual(
            [option["value"] for option in selectors["project_selector"]["options"]],
            ["deepori", "thesis"],
        )
        self.assertEqual(
            [option["value"] for option in selectors["task_selector"]["options"]],
            ["task-a", "task-b"],
        )

    def test_task_selectors_put_the_distinguishing_title_before_the_project(self):
        tasks = [
            {
                "id": "task-mac",
                "title": "codex_feishu_bridge-for macOS",
                "project": "Codex-Feishu-Bridge",
            },
            {
                "id": "task-win",
                "title": "codex_feishu_bridge-for win11",
                "project": "Codex-Feishu-Bridge",
            },
        ]

        cards = (
            self.bridge.build_task_card(tasks, "task-mac", "Codex-Feishu-Bridge"),
            self.bridge.build_task_card(
                tasks,
                "task-mac",
                "Codex-Feishu-Bridge",
                archived=True,
            ),
            self.bridge.build_task_subscriptions_card(
                tasks,
                {},
                "task-mac",
                "Codex-Feishu-Bridge",
            ),
        )
        selector_names = (
            "task_selector",
            "archived_task_selector",
            "subscription_task_selector",
        )

        for card, selector_name in zip(cards, selector_names):
            with self.subTest(selector=selector_name):
                selector = next(
                    item
                    for item in card["body"]["elements"]
                    if item.get("name") == selector_name
                )
                self.assertEqual(
                    [option["text"]["content"] for option in selector["options"]],
                    [
                        "codex_feishu_bridge-for macOS · Codex-Feishu-Bridge",
                        "codex_feishu_bridge-for win11 · Codex-Feishu-Bridge",
                    ],
                )

    def test_task_card_defaults_to_first_project_without_an_all_projects_option(self):
        card = self.bridge.build_task_card(self.tasks(), None, "__all__")
        selectors = {
            item.get("name"): item
            for item in card["body"]["elements"]
            if item.get("tag") == "select_static"
        }

        self.assertEqual(selectors["project_selector"]["initial_option"], "deepori")
        self.assertEqual(
            [option["value"] for option in selectors["task_selector"]["options"]],
            ["task-a", "task-b"],
        )

    def test_task_card_paginates_large_project_without_ten_item_truncation(self):
        tasks = [
            {"id": f"task-{index}", "title": f"Task {index}", "project": "deepori"}
            for index in range(55)
        ]

        first = self.bridge.build_task_card(tasks, None, "deepori", page=0)
        first_selector = next(
            item for item in first["body"]["elements"]
            if item.get("name") == "task_selector"
        )
        self.assertEqual(len(first_selector["options"]), 50)
        self.assertTrue(any(
            item.get("tag") == "button"
            and item.get("text", {}).get("content") == "下一页"
            for item in first["body"]["elements"]
        ))

        second = self.bridge.build_task_card(tasks, None, "deepori", page=1)
        second_selector = next(
            item for item in second["body"]["elements"]
            if item.get("name") == "task_selector"
        )
        self.assertEqual(len(second_selector["options"]), 5)

    def test_task_card_search_filters_title_and_can_be_cleared(self):
        card = self.bridge.build_task_card(
            self.tasks(),
            "task-a",
            "deepori",
            search_query="site",
        )
        selector = next(
            item for item in card["body"]["elements"]
            if item.get("name") == "task_selector"
        )
        self.assertEqual([item["value"] for item in selector["options"]], ["task-b"])
        self.assertTrue(any(
            item.get("tag") == "button"
            and item.get("text", {}).get("content") == "清除搜索"
            for item in card["body"]["elements"]
        ))

    def test_task_card_only_contains_task_selection_controls(self):
        card = self.bridge.build_task_card(self.tasks(), "task-a", "deepori")
        button_labels = {
            item.get("text", {}).get("content")
            for item in card["body"]["elements"]
            if item.get("tag") == "button"
        }

        self.assertNotIn("新建 Task", button_labels)
        self.assertNotIn("归档当前 Task…", button_labels)
        self.assertIn("查看已归档 Task", button_labels)
        self.assertIn("刷新 Task 列表", button_labels)
        self.assertIn("取消切换", button_labels)

        cancel = next(
            item
            for item in card["body"]["elements"]
            if item.get("text", {}).get("content") == "取消切换"
        )
        self.assertEqual(
            cancel["behaviors"][0]["value"],
            {"action": "cancel_task_switch", "task_id": "task-a"},
        )

    def test_task_card_without_current_task_has_no_cancel_switch_button(self):
        card = self.bridge.build_task_card(self.tasks(), None, "deepori")

        self.assertEqual(card["header"]["title"]["content"], "切换 Codex Task")
        self.assertFalse(
            any(
                item.get("text", {}).get("content") == "取消切换"
                for item in card["body"]["elements"]
            )
        )

    def test_task_card_separates_current_project_and_title(self):
        card = self.bridge.build_task_card(self.tasks(), "task-a", "deepori")

        self.assertEqual(card["header"]["title"]["content"], "Task：Home")
        self.assertEqual(card["header"]["subtitle"]["content"], "项目：deepori")
        self.assertEqual(
            card["header"]["text_tag_list"][0]["text"]["content"],
            "当前 Task",
        )

    def test_task_card_marks_a_new_selection_as_changed(self):
        card = self.bridge.build_task_card(
            self.tasks(),
            "task-b",
            "deepori",
            selection_changed=True,
        )

        self.assertIn("当前 Task 已切换", card["body"]["elements"][0]["content"])

    def test_current_status_card_is_reused_per_user(self):
        self.bridge.save_state({"selected": {"ou_admin": "task-a"}})
        self.bridge.task_by_id = mock.Mock(return_value=self.tasks()[0])
        self.bridge.recent_tasks = lambda user_id: self.tasks()
        self.bridge.patch_card = mock.Mock(return_value=True)

        self.assertTrue(
            self.bridge.update_current_status_card(
                "ou_admin",
                "当前 Task 已切换",
                task=self.tasks()[0],
                ensure=True,
            )
        )
        self.assertTrue(self.bridge.update_current_status_card("ou_admin"))

        self.bridge.send_card.assert_called_once()
        self.bridge.patch_card.assert_called_once()
        status_card = self.bridge.patch_card.call_args.args[1]
        self.assertEqual(status_card["header"]["title"]["content"], "Task：Home")
        self.assertEqual(
            status_card["header"]["text_tag_list"][0]["text"]["content"],
            "当前 Task",
        )

    def test_forced_current_status_card_is_sent_as_the_latest_message(self):
        task = self.tasks()[0]
        self.bridge.task_by_id = mock.Mock(return_value=task)
        self.bridge.save_state(
            {
                "selected": {"ou_admin": task["id"]},
                "current_status_cards": {
                    "ou_admin": {
                        "message_id": "om_old_status",
                        "chat_id": "oc_test",
                    }
                },
            }
        )
        self.bridge.patch_card = mock.Mock(return_value=True)

        self.assertTrue(
            self.bridge.update_current_status_card(
                "ou_admin", task=task, ensure=True, force_new=True
            )
        )

        self.bridge.patch_card.assert_not_called()
        self.bridge.send_card.assert_called_once()

    def test_current_status_card_shows_recent_exchange_and_favorite(self):
        card = self.bridge.build_current_status_card(
            self.tasks()[0],
            "空闲",
            0,
            0,
            recent_exchange={"question": "请生成报告", "answer": "报告已经生成"},
            is_favorite=True,
        )

        content = card["body"]["elements"][0]["content"]
        self.assertIn("最近提问", content)
        self.assertIn("请生成报告", content)
        self.assertIn("最近回复", content)
        self.assertIn("报告已经生成", content)
        self.assertEqual(
            [tag["text"]["content"] for tag in card["header"]["text_tag_list"]],
            ["当前 Task", "已收藏", "空闲"],
        )

    def test_codex_usage_uses_live_rate_limit_buckets_and_remaining_percent(self):
        usage = self.bridge.normalize_codex_usage(
            {
                "rateLimitsByLimitId": {
                    "codex_bengalfox": {
                        "limitId": "codex_bengalfox",
                        "limitName": "GPT-5.3-Codex-Spark",
                        "primary": {
                            "usedPercent": 4,
                            "windowDurationMins": 300,
                            "resetsAt": 2_000,
                        },
                    },
                    "codex": {
                        "limitId": "codex",
                        "limitName": None,
                        "primary": {
                            "usedPercent": 63,
                            "windowDurationMins": 10_080,
                            "resetsAt": 3_000,
                        },
                    },
                }
            },
            now=1_000,
        )

        self.assertEqual(usage["updated_at"], 1_000)
        self.assertEqual([bucket["id"] for bucket in usage["buckets"]], ["codex", "codex_bengalfox"])
        self.assertEqual(usage["buckets"][0]["name"], "Codex")
        self.assertEqual(usage["buckets"][0]["windows"][0]["remaining_percent"], 37)
        self.assertEqual(usage["buckets"][1]["windows"][0]["remaining_percent"], 96)

    def test_codex_usage_has_a_compact_card_and_is_absent_from_task_status(self):
        usage = {
            "buckets": [
                {
                    "id": "codex",
                    "name": "Codex",
                    "windows": [
                        {
                            "remaining_percent": 37,
                            "window_minutes": 10_080,
                            "resets_at": 3_000,
                        }
                    ],
                }
            ],
            "updated_at": 1_000,
        }
        with self.bridge._codex_usage_lock:
            self.bridge._codex_usage = usage

        status_card = self.bridge.current_status_card_for_user("ou_admin", self.tasks()[0])
        usage_card = self.bridge.build_codex_usage_card(usage)
        status_content = status_card["body"]["elements"][0]["content"]
        usage_content = usage_card["body"]["elements"][0]["content"]
        usage_buttons = [
            element.get("text", {}).get("content")
            for element in usage_card["body"]["elements"]
            if element.get("tag") == "button"
        ]
        self.assertNotIn("Codex 用量", status_content)
        self.assertIn("剩余 37%", usage_content)
        self.assertEqual(
            usage_buttons,
            ["当日 Task 用量分析", "当期 Task 用量分析", "刷新用量"],
        )

    def test_task_usage_parser_deduplicates_token_events_and_counts_causes(self):
        rollout = Path(self.temporary.name) / "rollout.jsonl"
        fields = {
            "input_tokens": 100,
            "cached_input_tokens": 60,
            "cache_write_input_tokens": 0,
            "output_tokens": 40,
            "reasoning_output_tokens": 20,
            "total_tokens": 140,
        }

        def token_event(timestamp, total, last):
            return {
                "timestamp": timestamp,
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "total_token_usage": total,
                        "last_token_usage": last,
                    },
                },
            }

        second = {key: value * 2 for key, value in fields.items()}
        records = [
            {
                "timestamp": "2026-08-24T23:00:00Z",
                "type": "event_msg",
                "payload": {"type": "agent_reasoning", "text": "x" * 200},
            }
            for _ in range(40)
        ] + [
            token_event("2026-08-25T00:10:00Z", fields, fields),
            token_event("2026-08-25T00:10:01Z", fields, fields),
            {
                "timestamp": "2026-08-25T00:11:00Z",
                "type": "response_item",
                "payload": {"type": "custom_tool_call"},
            },
            {
                "timestamp": "2026-08-25T00:12:00Z",
                "type": "event_msg",
                "payload": {"type": "context_compacted"},
            },
            token_event("2026-08-25T00:13:00Z", second, fields),
        ]
        rollout.write_text(
            "\n".join(json.dumps(record) for record in records) + "\n",
            encoding="utf-8",
        )

        metrics = self.bridge.task_usage_from_rollout(
            rollout,
            1_787_616_000,
            1_787_619_600,
        )

        self.assertEqual(metrics["total_tokens"], 280)
        self.assertEqual(metrics["model_calls"], 2)
        self.assertEqual(metrics["tool_calls"], 1)
        self.assertEqual(metrics["compactions"], 1)

    def test_daily_and_period_task_usage_cards_explain_rank_and_normality(self):
        usage = {
            "buckets": [
                {
                    "id": "codex",
                    "name": "Codex",
                    "windows": [
                        {
                            "remaining_percent": 37,
                            "window_minutes": 10_080,
                            "resets_at": 700_000,
                        }
                    ],
                }
            ],
            "updated_at": 100_000,
        }
        daily_range = self.bridge.task_usage_time_range("daily", usage, now=100_000)
        period_range = self.bridge.task_usage_time_range("period", usage, now=100_000)
        item = {
            "task": {"project": "deepori", "title": "Architecture"},
            "total_tokens": 200_000,
            "model_calls": 4,
            "turns": 1,
            "tool_calls": 8,
            "share_percent": 80,
            "assessment": "偏高，需要关注",
            "reason": "长上下文/缓存输入 90%；工具调用 8 次",
        }
        daily = self.bridge.build_task_usage_analysis_card(
            {**daily_range, "tasks": [item], "total_tokens": 200_000}
        )
        period = self.bridge.build_task_usage_analysis_card(
            {**period_range, "tasks": [item], "total_tokens": 200_000}
        )

        self.assertEqual(daily["header"]["title"]["content"], "当日 Task 用量分析")
        self.assertEqual(period["header"]["title"]["content"], "当期 Task 用量分析")
        for card in (daily, period):
            content = card["body"]["elements"][0]["content"]
            self.assertIn("deepori · Architecture", content)
            self.assertIn("偏高，需要关注", content)
            self.assertIn("长上下文", content)
            self.assertIn("不等同于官方额度", content)
            buttons = [
                element.get("text", {}).get("content")
                for element in card["body"]["elements"]
                if element.get("tag") == "button"
            ]
            self.assertIn("返回实时用量", buttons)

    def test_task_usage_analysis_buttons_start_background_analysis(self):
        self.bridge.patch_card = mock.Mock(return_value=True)
        analysis_thread = mock.Mock()
        thread_factory = mock.Mock(return_value=analysis_thread)
        with self.bridge._codex_usage_lock:
            self.bridge._codex_usage = {
                "buckets": [],
                "updated_at": 1_000,
            }

        with mock.patch.object(self.bridge.threading, "Thread", thread_factory):
            for index, action in enumerate(
                (
                    "show_daily_task_usage_analysis",
                    "show_period_task_usage_analysis",
                    "show_codex_usage",
                )
            ):
                with self.subTest(action=action):
                    self.bridge.handle_card_event(
                        {
                            "event_id": f"evt-usage-view-{index}",
                            "message_id": "om_status",
                            "chat_id": "oc_test",
                            "operator_id": "ou_admin",
                            "action_tag": "button",
                            "action_value": json.dumps({"action": action}),
                        }
                    )

        titles = [
            call.args[1]["header"]["title"]["content"]
            for call in self.bridge.patch_card.call_args_list
        ]
        self.assertEqual(
            titles,
            ["当日 Task 用量分析", "当期 Task 用量分析", "Codex 用量"],
        )
        self.assertEqual(thread_factory.call_count, 2)
        self.assertIs(
            thread_factory.call_args_list[0].kwargs["target"],
            self.bridge.run_registered_operation,
        )
        first_target, first_args, _first_kwargs = (
            thread_factory.call_args_list[0].kwargs["args"]
        )
        self.assertIs(first_target, self.bridge.refresh_task_usage_analysis_card)
        self.assertEqual(
            first_args,
            ("ou_admin", "om_status", "daily"),
        )
        second_target, second_args, _second_kwargs = (
            thread_factory.call_args_list[1].kwargs["args"]
        )
        self.assertIs(second_target, self.bridge.refresh_task_usage_analysis_card)
        self.assertEqual(
            second_args,
            ("ou_admin", "om_status", "period"),
        )

    def test_usage_menu_sends_refreshable_card_to_all_authorized_users(self):
        self.bridge.ALLOWED_USERS["ou_miller"] = {"*"}
        sent = []
        self.bridge.send_card = lambda user_id, card, kind: (
            sent.append((user_id, card, kind)) or True,
            "oc_test",
            "om_usage_card",
        )

        for index, user_id in enumerate(("ou_admin", "ou_miller")):
            self.bridge.handle_menu_event(
                {
                    "event_id": f"evt-usage-menu-{index}",
                    "event_key": "codex_usage",
                    "operator_id": user_id,
                }
            )

        self.assertEqual(len(sent), 2)
        for _user_id, card, _kind in sent:
            self.assertEqual(card["header"]["title"]["content"], "Codex 用量")
            self.assertIn("刷新用量", [
                element.get("text", {}).get("content")
                for element in card["body"]["elements"]
                if element.get("tag") == "button"
            ])

    def test_current_task_menu_opens_current_status_card_directly(self):
        task = self.tasks()[0]
        self.bridge.selected_task = mock.Mock(return_value=task)
        self.bridge.update_current_status_card = mock.Mock(return_value=True)

        self.bridge.handle_menu_event(
            {
                "event_id": "evt-current-task-menu",
                "event_key": "current_task",
                "operator_id": "ou_admin",
            }
        )

        self.bridge.update_current_status_card.assert_called_once_with(
            "ou_admin", task=task, ensure=True, force_new=True
        )
        self.bridge.send_card.assert_not_called()

    def test_current_task_menu_opens_selector_only_when_no_task_is_selected(self):
        self.bridge.selected_task = mock.Mock(return_value=None)
        self.bridge.send_task_card = mock.Mock()

        self.bridge.handle_menu_event(
            {
                "event_id": "evt-current-task-menu-empty",
                "event_key": "current_task",
                "operator_id": "ou_admin",
            }
        )

        self.bridge.send_task_card.assert_called_once()

    def test_menu_event_keys_have_twelve_distinct_defaults(self):
        event_keys = (
            self.bridge.CURRENT_TASK_MENU_EVENT_KEY,
            self.bridge.TASK_MENU_EVENT_KEY,
            self.bridge.NEW_TASK_MENU_EVENT_KEY,
            self.bridge.ARCHIVE_TASK_MENU_EVENT_KEY,
            self.bridge.USAGE_MENU_EVENT_KEY,
            self.bridge.DESKTOP_SYNC_MENU_EVENT_KEY,
            self.bridge.DESKTOP_SYNC_SWITCH_MENU_EVENT_KEY,
            self.bridge.TASK_SUBSCRIPTIONS_MENU_EVENT_KEY,
            self.bridge.TASK_SETTINGS_MENU_EVENT_KEY,
            self.bridge.COMPACT_CONTEXT_MENU_EVENT_KEY,
            self.bridge.PROMLIGHT_MENU_EVENT_KEY,
            self.bridge.PROMLIGHT_LEGEND_MENU_EVENT_KEY,
        )

        self.assertEqual(
            event_keys,
            (
                "current_task",
                "select_task",
                "new_task",
                "archive_task",
                "codex_usage",
                "sync_desktop",
                "sync_desktop_switch",
                "task_subscriptions",
                "task_settings",
                "compact_task_context",
                "promlight",
                "promlight_legend",
            ),
        )
        self.assertEqual(len(set(event_keys)), 12)

    def test_codex_task_settings_normalizes_visible_models_and_efforts(self):
        self.bridge.codex_app_server_requests = mock.Mock(
            return_value=[
                {
                    "data": [
                        {
                            "model": "gpt-5.6-sol",
                            "displayName": "GPT-5.6 Sol",
                            "defaultReasoningEffort": "medium",
                            "supportedReasoningEfforts": [
                                {"reasoningEffort": "low"},
                                {"reasoningEffort": "high"},
                            ],
                            "serviceTiers": [
                                {
                                    "id": "priority",
                                    "name": "Fast",
                                    "description": "1.5x speed, increased usage",
                                }
                            ],
                        },
                        {"model": "hidden-model", "hidden": True},
                    ]
                }
            ]
        )
        self.bridge.desktop_task_state = mock.Mock(
            return_value={
                "latestModel": "gpt-5.6-sol",
                "latestReasoningEffort": "high",
                "latestThreadSettings": {"serviceTier": "priority"},
            }
        )

        settings = self.bridge.codex_task_settings("task-a")

        self.assertEqual(settings["model"], "gpt-5.6-sol")
        self.assertEqual(settings["effort"], "high")
        self.assertEqual(settings["service_tier"], "priority")
        self.assertEqual([item["model"] for item in settings["models"]], ["gpt-5.6-sol"])
        self.assertEqual(settings["models"][0]["efforts"], ["low", "high"])
        self.assertEqual(
            settings["models"][0]["service_tiers"],
            [
                {
                    "id": "priority",
                    "name": "Fast",
                    "description": "1.5x speed, increased usage",
                }
            ],
        )
        self.bridge.codex_app_server_requests.assert_called_once_with(
            [("model/list", {"includeHidden": False, "limit": 100})],
            timeout=10,
        )
        self.bridge.desktop_task_state.assert_called_once_with("task-a")

    def test_wait_for_ipc_response_rejects_client_discovery_without_delay(self):
        client, server = self.bridge.socket.socketpair()
        result = []

        def wait_for_response():
            result.append(self.bridge.wait_for_ipc_response(client, "request-1"))

        waiter = threading.Thread(target=wait_for_response)
        waiter.start()
        try:
            self.bridge.send_ipc_message(
                server,
                {
                    "type": "client-discovery-request",
                    "requestId": "discovery-1",
                },
            )
            discovery = self.bridge.receive_ipc_message(server)
            self.assertEqual(
                discovery,
                {
                    "type": "client-discovery-response",
                    "requestId": "discovery-1",
                    "response": {"canHandle": False},
                },
            )
            self.bridge.send_ipc_message(
                server,
                {
                    "type": "response",
                    "requestId": "request-1",
                    "resultType": "success",
                },
            )
        finally:
            waiter.join(timeout=2)
            client.close()
            server.close()

        self.assertEqual(result[0]["resultType"], "success")

    def test_task_settings_card_binds_task_and_shows_model_effort_and_speed(self):
        task = self.tasks()[0]
        card = self.bridge.build_task_settings_card(
            task,
            {
                "model": "gpt-5.6-sol",
                "effort": "high",
                "service_tier": "priority",
                "models": [
                    {
                        "model": "gpt-5.6-sol",
                        "display_name": "GPT-5.6 Sol",
                        "efforts": ["low", "high"],
                        "service_tiers": [
                            {"id": "priority", "name": "Fast", "description": ""}
                        ],
                    }
                ],
            },
        )

        self.assertEqual(self.bridge.card_context_type(card), "task_settings")
        self.assertEqual(self.bridge.task_settings_card_task_id(card), "task-a")
        selectors = {
            item["name"]: item
            for item in card["body"]["elements"]
            if item.get("tag") == "select_static"
        }
        self.assertEqual(selectors["task_model_selector"]["initial_option"], "gpt-5.6-sol")
        self.assertEqual(selectors["task_effort_selector"]["initial_option"], "high")
        self.assertEqual(selectors["task_speed_selector"]["initial_option"], "priority")
        self.assertNotIn("压缩当前 Task 上下文", json.dumps(card, ensure_ascii=False))

    def test_compact_task_context_card_is_separate_and_requires_confirmation(self):
        card = self.bridge.build_compact_task_context_card(self.tasks()[0])

        button = next(
            item for item in card["body"]["elements"] if item.get("tag") == "button"
        )
        self.assertEqual(button["behaviors"][0]["value"]["action"], "compact_current_task")
        self.assertEqual(button["behaviors"][0]["value"]["task_id"], "task-a")
        self.assertIn("confirm", button)

    def test_task_settings_menu_replies_immediately_then_reads_in_background(self):
        task = self.tasks()[0]
        self.bridge.selected_task = mock.Mock(return_value=task)
        with mock.patch.object(self.bridge.threading, "Thread") as thread_factory:
            self.bridge.handle_menu_event(
                {
                    "event_id": "evt-task-settings",
                    "event_key": "task_settings",
                    "operator_id": "ou_admin",
                }
            )

        card = self.bridge.send_card.call_args.args[1]
        self.assertIn("正在读取", card["body"]["elements"][0]["content"])
        self.assertIs(
            thread_factory.call_args.kwargs["target"],
            self.bridge.run_registered_operation,
        )
        target, args, _kwargs = thread_factory.call_args.kwargs["args"]
        self.assertIs(target, self.bridge.refresh_task_settings_card)
        self.assertEqual(
            args,
            ("ou_admin", "om_current_status", "task-a"),
        )

    def test_compact_context_menu_opens_a_separate_confirmation_card(self):
        task = self.tasks()[0]
        self.bridge.selected_task = mock.Mock(return_value=task)

        self.bridge.handle_menu_event(
            {
                "event_id": "evt-compact-context",
                "event_key": "compact_task_context",
                "operator_id": "ou_admin",
            }
        )

        card = self.bridge.send_card.call_args.args[1]
        self.assertIn("压缩当前 Task 上下文", card["config"]["summary"]["content"])
        self.assertNotIn("task_model_selector", json.dumps(card, ensure_ascii=False))

    def test_old_task_settings_card_cannot_modify_new_current_task(self):
        old_task, new_task = self.tasks()[:2]
        card = self.bridge.build_task_settings_card(
            old_task,
            {
                "model": "gpt-5.6-sol",
                "effort": "high",
                "models": [
                    {
                        "model": "gpt-5.6-sol",
                        "display_name": "GPT-5.6 Sol",
                        "efforts": ["high"],
                    }
                ],
            },
        )
        self.bridge.selected_task = mock.Mock(return_value=new_task)
        self.bridge.task_by_id = mock.Mock(return_value=old_task)
        self.bridge.patch_card = mock.Mock(return_value=True)
        with mock.patch.object(self.bridge.threading, "Thread") as thread_factory:
            self.bridge.handle_card_event(
                {
                    "event_id": "evt-stale-task-settings",
                    "operator_id": "ou_admin",
                    "chat_id": "oc_test",
                    "message_id": "om_settings",
                    "action_tag": "select_static",
                    "action_name": "task_model_selector",
                    "option": "gpt-5.6-sol",
                    "card_content": json.dumps(card),
                }
            )

        thread_factory.assert_not_called()
        patched = self.bridge.patch_card.call_args.args[1]
        self.assertIn("当前 Task 已变化", patched["body"]["elements"][0]["content"])

    def test_task_setting_desktop_protocol_methods_are_versioned(self):
        self.bridge.desktop_task_request = mock.Mock(return_value={"resultType": "success"})

        self.bridge.update_desktop_task_settings(
            "task-a",
            model="gpt-5.6-sol",
            service_tier="priority",
        )
        self.bridge.compact_desktop_task("task-a")

        self.assertEqual(
            self.bridge.desktop_task_request.call_args_list[0],
            mock.call(
                "task-a",
                "thread-follower-update-thread-settings",
                {
                    "threadSettings": {
                        "model": "gpt-5.6-sol",
                        "serviceTier": "priority",
                    }
                },
                version=1,
            ),
        )
        self.assertEqual(
            self.bridge.desktop_task_request.call_args_list[1],
            mock.call(
                "task-a",
                "thread-follower-compact-thread",
                {},
                version=1,
                timeout_ms=60000,
            ),
        )

    def test_running_task_accepts_settings_for_the_next_unstarted_message(self):
        task = self.tasks()[0]
        run = self.bridge.new_run("ou_admin", "oc_test", "om_run", task, [], [])
        self.assertTrue(self.bridge.claim_active_run(run))
        self.bridge.selected_task = mock.Mock(return_value=task)
        self.bridge.codex_task_settings = mock.Mock(
            return_value={
                "model": "gpt-5.6-sol",
                "effort": "high",
                "service_tier": "default",
                "models": [
                    {
                        "model": "gpt-5.6-sol",
                        "efforts": ["high"],
                        "service_tiers": [{"id": "priority", "name": "Fast"}],
                    }
                ],
            }
        )
        self.bridge.update_desktop_task_settings = mock.Mock()
        self.bridge.refresh_task_settings_card = mock.Mock()

        self.bridge.complete_task_settings_operation(
            "ou_admin",
            "om_settings",
            "task-a",
            service_tier="priority",
        )

        self.bridge.update_desktop_task_settings.assert_called_once_with(
            "task-a",
            model=None,
            effort=None,
            service_tier="priority",
        )
        status = self.bridge.refresh_task_settings_card.call_args.args[3]
        self.assertIn("下一条尚未开始的消息生效", status)

    def test_running_task_speed_selector_starts_a_settings_update(self):
        task = self.tasks()[0]
        run = self.bridge.new_run("ou_admin", "oc_test", "om_run", task, [], [])
        self.assertTrue(self.bridge.claim_active_run(run))
        self.bridge.selected_task = mock.Mock(return_value=task)
        card = self.bridge.build_task_settings_card(
            task,
            {
                "model": "gpt-5.6-sol",
                "effort": "high",
                "service_tier": "default",
                "models": [
                    {
                        "model": "gpt-5.6-sol",
                        "display_name": "GPT-5.6 Sol",
                        "efforts": ["high"],
                        "service_tiers": [{"id": "priority", "name": "Fast"}],
                    }
                ],
            },
        )

        with mock.patch.object(self.bridge.threading, "Thread") as thread_factory:
            self.bridge.handle_card_event(
                {
                    "event_id": "evt-running-speed",
                    "operator_id": "ou_admin",
                    "chat_id": "oc_test",
                    "message_id": "om_settings",
                    "action_tag": "select_static",
                    "action_name": "task_speed_selector",
                    "option": "priority",
                    "card_content": json.dumps(card),
                }
            )

        self.assertIs(
            thread_factory.call_args.kwargs["target"],
            self.bridge.run_registered_operation,
        )
        target, _args, kwargs = thread_factory.call_args.kwargs["args"]
        self.assertIs(target, self.bridge.complete_task_settings_operation)
        self.assertEqual(
            kwargs,
            {"service_tier": "priority"},
        )

    def test_running_task_rejects_context_compaction(self):
        task = self.tasks()[0]
        run = self.bridge.new_run("ou_admin", "oc_test", "om_run", task, [], [])
        self.assertTrue(self.bridge.claim_active_run(run))
        self.bridge.selected_task = mock.Mock(return_value=task)
        self.bridge.task_by_id = mock.Mock(return_value=task)
        self.bridge.patch_card = mock.Mock(return_value=True)
        self.bridge.compact_desktop_task = mock.Mock()

        self.bridge.complete_task_context_compaction(
            "ou_admin",
            "om_compact",
            "task-a",
        )

        self.bridge.compact_desktop_task.assert_not_called()
        card = self.bridge.patch_card.call_args.args[1]
        self.assertIn("完成或停止后才能压缩上下文", card["body"]["elements"][0]["content"])

    def test_run_timeline_deduplicates_and_renders_safe_stage_names(self):
        run = self.bridge.new_run(
            "ou_admin", "oc_test", "om_source", self.tasks()[0], [], []
        )

        self.bridge.set_run_progress(run, "正在分析任务")
        self.bridge.set_run_progress(run, "正在使用工具")
        self.bridge.set_run_progress(run, "正在使用工具")
        self.bridge.set_run_progress(run, "正在协调 Agent")
        self.bridge.set_run_progress(run, "正在整理回复")
        self.bridge.set_run_progress(run, "正在发送结果", "completed")

        self.assertEqual(
            [item["kind"] for item in run["timeline"]],
            ["preparing", "reasoning", "tool", "agent", "response", "completed"],
        )
        self.assertTrue(all(item["state"] == "done" for item in run["timeline"]))
        content = self.bridge.build_run_card(run)["body"]["elements"][0]["content"]
        self.assertIn("执行进度", content)
        self.assertIn("执行工具", content)
        self.assertNotIn("/Users/", content)
        self.assertNotIn("exec --dangerous", content)

    def test_recoverable_run_persists_timeline(self):
        run = self.bridge.new_run(
            "ou_admin", "oc_test", "om_source", self.tasks()[0], [], []
        )
        run["turn_id"] = "turn-1"
        self.bridge.append_run_timeline(run, "tool", "执行工具")
        self.bridge.rollout_path_for_task = mock.Mock(return_value=None)
        self.bridge.latest_rollout_turn = mock.Mock(return_value={})

        self.assertTrue(self.bridge.persist_recoverable_run(run))

        stored = self.bridge.load_state()["recoverable_runs"]["turn-1"]
        self.assertEqual(stored["timeline"][-1]["kind"], "tool")
        self.assertEqual(stored["timeline"][-1]["label"], "执行工具")

    def test_user_can_subscribe_to_three_home_tasks_without_changing_current_task(self):
        tasks = [
            {"id": f"home-{index}", "title": title, "project": "Home"}
            for index, title in enumerate(("总控与集成", "目标平台验证", "产品开发主线"), 1)
        ]
        self.bridge.recent_tasks = lambda user_id: tasks
        self.bridge.latest_rollout_turn = lambda path: {
            "status": "completed",
            "turn_id": "old-turn",
            "message": "old",
            "images": [],
            "cursor_offset": 123,
        }
        self.bridge.rollout_path_for_task = lambda task_id: None
        state = {"selected": {"ou_admin": "home-1"}}
        self.bridge.save_state(state)

        for task in tasks:
            subscribed, _message = self.bridge.toggle_task_subscription(
                "ou_admin", task
            )
            self.assertTrue(subscribed)

        state = self.bridge.load_state()
        self.assertEqual(state["selected"]["ou_admin"], "home-1")
        self.assertEqual(
            set(state["task_subscriptions"]["ou_admin"]),
            {"home-1", "home-2", "home-3"},
        )

    def test_task_subscriptions_are_isolated_per_user(self):
        self.bridge.ALLOWED_USERS["ou_miller"] = {"*"}
        self.bridge.latest_rollout_turn = lambda path: {
            "status": "none",
            "turn_id": "",
            "message": "",
            "images": [],
            "cursor_offset": 0,
        }
        self.bridge.rollout_path_for_task = lambda task_id: None

        self.bridge.toggle_task_subscription("ou_admin", self.tasks()[0])
        self.bridge.toggle_task_subscription("ou_miller", self.tasks()[1])

        subscriptions = self.bridge.load_state()["task_subscriptions"]
        self.assertEqual(set(subscriptions["ou_admin"]), {"task-a"})
        self.assertEqual(set(subscriptions["ou_miller"]), {"task-b"})

    def test_subscription_card_removes_only_from_the_subscribed_task_list(self):
        subscriptions = {
            "task-a": {"task_id": "task-a"},
            "task-c": {"task_id": "task-c"},
        }

        card = self.bridge.build_task_subscriptions_card(
            self.tasks(),
            subscriptions,
            "task-b",
            "deepori",
            subscription_revision=4,
        )

        form = next(
            element
            for element in card["body"]["elements"]
            if element.get("tag") == "form"
        )
        selector = next(
            element
            for element in form["elements"]
            if element.get("tag") == "multi_select_static"
        )
        self.assertEqual(
            [option["value"] for option in selector["options"]],
            ["task-a", "task-c"],
        )
        rendered = json.dumps(card, ensure_ascii=False)
        self.assertIn("取消选中的订阅", rendered)
        self.assertIn("取消全部订阅", rendered)
        self.assertNotIn("取消订阅这个 Task", rendered)
        clear_button = next(
            element
            for element in card["body"]["elements"]
            if element.get("tag") == "button"
            and element.get("text", {}).get("content") == "取消全部订阅"
        )
        self.assertEqual(
            clear_button["behaviors"][0]["value"]["subscription_revision"],
            4,
        )

    def test_remove_selected_task_subscriptions_updates_once(self):
        self.bridge.latest_rollout_turn = lambda path: {
            "status": "none",
            "turn_id": "",
            "message": "",
            "images": [],
            "cursor_offset": 0,
        }
        self.bridge.rollout_path_for_task = lambda task_id: None
        self.bridge.toggle_task_subscription("ou_admin", self.tasks()[0])
        self.bridge.toggle_task_subscription("ou_admin", self.tasks()[1])
        state = self.bridge.load_state()
        revision = self.bridge.task_subscription_revision(state, "ou_admin")

        with mock.patch.object(
            self.bridge,
            "save_state",
            wraps=self.bridge.save_state,
        ) as save:
            removed = self.bridge.remove_task_subscriptions(
                "ou_admin",
                ["task-a", "not-subscribed"],
                revision,
            )

        self.assertEqual(removed, 1)
        self.assertEqual(save.call_count, 1)
        subscriptions = self.bridge.load_state()["task_subscriptions"]["ou_admin"]
        self.assertEqual(set(subscriptions), {"task-b"})

    def test_subscription_form_removes_multiple_tasks_and_disables_while_processing(self):
        tasks = self.tasks()
        self.bridge.recent_tasks = lambda user_id: tasks
        self.bridge.task_by_id = lambda task_id, user_id: next(
            (task for task in tasks if task["id"] == task_id),
            None,
        )
        self.bridge.latest_rollout_turn = lambda path: {
            "status": "none",
            "turn_id": "",
            "message": "",
            "images": [],
            "cursor_offset": 0,
        }
        self.bridge.rollout_path_for_task = lambda task_id: None
        self.bridge.toggle_task_subscription("ou_admin", tasks[0])
        self.bridge.toggle_task_subscription("ou_admin", tasks[1])
        with self.bridge._state_lock:
            state = self.bridge.load_state()
            card = self.bridge.task_subscriptions_card_for_state("ou_admin", state)
            self.bridge.remember_card_context(
                state,
                "ou_admin",
                "om_remove_subscriptions",
                card,
                "task_subscriptions",
            )
        self.bridge.update_card = mock.Mock(return_value=False)
        self.bridge.patch_card = mock.Mock(return_value=True)

        self.bridge._handle_card_event_once(
            {
                "operator_id": "ou_admin",
                "event_id": "evt_remove_subscriptions",
                "message_id": "om_remove_subscriptions",
                "action_tag": "button",
                "action_name": "remove_selected_task_subscriptions",
                "form_value": json.dumps(
                    {"remove_task_subscription_ids": ["task-a", "task-b"]}
                ),
            }
        )

        self.assertEqual(
            self.bridge.load_state()["task_subscriptions"]["ou_admin"],
            {},
        )
        self.assertEqual(self.bridge.patch_card.call_count, 2)
        processing = self.bridge.patch_card.call_args_list[0].args[1]
        processing_form = next(
            element
            for element in processing["body"]["elements"]
            if element.get("tag") == "form"
        )
        submit = next(
            element
            for element in processing_form["elements"]
            if element.get("tag") == "button"
        )
        self.assertEqual(submit["text"]["content"], "正在处理…")
        self.assertTrue(submit["disabled"])
        final = json.dumps(
            self.bridge.patch_card.call_args_list[-1].args[1],
            ensure_ascii=False,
        )
        self.assertIn("已取消订阅 2 个 Task", final)

    def test_stale_subscription_clear_card_does_not_remove_new_subscription(self):
        tasks = self.tasks()
        self.bridge.recent_tasks = lambda user_id: tasks
        self.bridge.task_by_id = lambda task_id, user_id: next(
            (task for task in tasks if task["id"] == task_id),
            None,
        )
        self.bridge.latest_rollout_turn = lambda path: {
            "status": "none",
            "turn_id": "",
            "message": "",
            "images": [],
            "cursor_offset": 0,
        }
        self.bridge.rollout_path_for_task = lambda task_id: None
        self.bridge.toggle_task_subscription("ou_admin", tasks[0])
        card = self.bridge.task_subscriptions_card_for_state(
            "ou_admin",
            self.bridge.load_state(),
        )
        old_payload = next(
            element
            for element in card["body"]["elements"]
            if element.get("tag") == "button"
            and element.get("text", {}).get("content") == "取消全部订阅"
        )["behaviors"][0]["value"]
        self.bridge.toggle_task_subscription("ou_admin", tasks[1])
        self.bridge.update_card = mock.Mock(return_value=False)
        self.bridge.patch_card = mock.Mock(return_value=True)

        self.bridge._handle_card_event_once(
            {
                "operator_id": "ou_admin",
                "event_id": "evt_stale_clear_subscriptions",
                "message_id": "om_stale_clear_subscriptions",
                "action_tag": "button",
                "action_value": json.dumps(old_payload),
            }
        )

        subscriptions = self.bridge.load_state()["task_subscriptions"]["ou_admin"]
        self.assertEqual(set(subscriptions), {"task-a", "task-b"})
        rendered = json.dumps(self.bridge.patch_card.call_args.args[1], ensure_ascii=False)
        self.assertIn("订阅列表已变化，请重新选择", rendered)

    def test_subscription_clear_removes_all_in_one_action(self):
        tasks = self.tasks()
        self.bridge.recent_tasks = lambda user_id: tasks
        self.bridge.task_by_id = lambda task_id, user_id: next(
            (task for task in tasks if task["id"] == task_id),
            None,
        )
        self.bridge.latest_rollout_turn = lambda path: {
            "status": "none",
            "turn_id": "",
            "message": "",
            "images": [],
            "cursor_offset": 0,
        }
        self.bridge.rollout_path_for_task = lambda task_id: None
        self.bridge.toggle_task_subscription("ou_admin", tasks[0])
        self.bridge.toggle_task_subscription("ou_admin", tasks[1])
        card = self.bridge.task_subscriptions_card_for_state(
            "ou_admin",
            self.bridge.load_state(),
        )
        payload = next(
            element
            for element in card["body"]["elements"]
            if element.get("tag") == "button"
            and element.get("text", {}).get("content") == "取消全部订阅"
        )["behaviors"][0]["value"]
        self.bridge.update_card = mock.Mock(return_value=False)
        self.bridge.patch_card = mock.Mock(return_value=True)

        self.bridge._handle_card_event_once(
            {
                "operator_id": "ou_admin",
                "event_id": "evt_clear_subscriptions",
                "message_id": "om_clear_subscriptions",
                "action_tag": "button",
                "action_value": json.dumps(payload),
            }
        )

        self.assertEqual(
            self.bridge.load_state()["task_subscriptions"]["ou_admin"],
            {},
        )
        final = json.dumps(self.bridge.patch_card.call_args.args[1], ensure_ascii=False)
        self.assertIn("已取消订阅 2 个 Task", final)

    def test_subscription_form_without_owned_card_context_fails_closed(self):
        task = self.tasks()[0]
        self.bridge.latest_rollout_turn = lambda path: {
            "status": "none",
            "turn_id": "",
            "message": "",
            "images": [],
            "cursor_offset": 0,
        }
        self.bridge.rollout_path_for_task = lambda task_id: None
        self.bridge.recent_tasks = lambda user_id: self.tasks()
        self.bridge.task_by_id = lambda task_id, user_id: task
        self.bridge.toggle_task_subscription("ou_admin", task)
        self.bridge.update_card = mock.Mock(return_value=False)
        self.bridge.patch_card = mock.Mock(return_value=True)

        self.bridge._handle_card_event_once(
            {
                "operator_id": "ou_admin",
                "event_id": "evt_missing_subscription_context",
                "message_id": "om_missing_subscription_context",
                "action_tag": "button",
                "action_name": "remove_selected_task_subscriptions",
                "form_value": json.dumps(
                    {"remove_task_subscription_ids": ["task-a"]}
                ),
            }
        )

        self.assertIn(
            "task-a",
            self.bridge.load_state()["task_subscriptions"]["ou_admin"],
        )
        rendered = json.dumps(self.bridge.patch_card.call_args.args[1], ensure_ascii=False)
        self.assertIn("订阅列表已变化，请重新选择", rendered)

    def test_old_subscription_toggle_card_cannot_cancel_an_existing_subscription(self):
        task = self.tasks()[0]
        self.bridge.recent_tasks = lambda user_id: self.tasks()
        self.bridge.task_by_id = lambda task_id, user_id: task
        self.bridge.latest_rollout_turn = lambda path: {
            "status": "none",
            "turn_id": "",
            "message": "",
            "images": [],
            "cursor_offset": 0,
        }
        self.bridge.rollout_path_for_task = lambda task_id: None
        self.bridge.toggle_task_subscription("ou_admin", task)
        self.bridge.update_card = mock.Mock(return_value=False)
        self.bridge.patch_card = mock.Mock(return_value=True)

        self.bridge._handle_card_event_once(
            {
                "operator_id": "ou_admin",
                "event_id": "evt_old_toggle_subscription",
                "message_id": "om_old_toggle_subscription",
                "action_tag": "button",
                "action_value": json.dumps(
                    {"action": "toggle_task_subscription", "task_id": "task-a"}
                ),
            }
        )

        subscriptions = self.bridge.load_state()["task_subscriptions"]["ou_admin"]
        self.assertIn("task-a", subscriptions)
        rendered = json.dumps(self.bridge.patch_card.call_args.args[1], ensure_ascii=False)
        self.assertIn("请在已订阅列表中取消", rendered)

    def test_subscription_card_retains_valid_task_missing_from_recent_catalog(self):
        task = self.tasks()[0]
        state = {
            "task_subscriptions": {
                "ou_admin": {
                    "task-a": {
                        "task_id": "task-a",
                        "cursor_offset": 0,
                        "active_turn_id": "",
                        "images": [],
                    }
                }
            }
        }
        self.bridge.save_state(state)
        self.bridge.recent_tasks = mock.Mock(
            side_effect=sqlite3.OperationalError("catalog busy")
        )
        self.bridge.task_by_id = mock.Mock(return_value=task)

        card = self.bridge.task_subscriptions_card_for_state(
            "ou_admin",
            self.bridge.load_state(),
        )

        subscriptions = self.bridge.load_state()["task_subscriptions"]["ou_admin"]
        self.assertIn("task-a", subscriptions)
        rendered = json.dumps(card, ensure_ascii=False)
        self.assertIn("deepori · Home", rendered)
        self.assertIn("暂时无法读取 Task 列表", rendered)
        self.assertIn("刷新订阅列表", rendered)
        self.assertNotIn("subscription_task_selector", rendered)
        self.assertNotIn("取消全部订阅", rendered)

        self.bridge.task_by_id.side_effect = sqlite3.OperationalError("catalog busy")
        retry_card = self.bridge.task_subscriptions_card_for_state("ou_admin", self.bridge.load_state())
        rendered = json.dumps(retry_card, ensure_ascii=False)
        self.assertNotIn("尚未订阅任何 Task", rendered)
        self.assertIn("task-a", self.bridge.load_state()["task_subscriptions"]["ou_admin"])

    def test_subscription_poll_falls_back_to_task_lookup_when_catalog_read_fails(self):
        task = self.tasks()[0]
        rollout = Path(self.temporary.name) / "catalog-retry-subscription.jsonl"
        started = {
            "type": "event_msg",
            "payload": {"type": "task_started", "turn_id": "catalog-turn"},
        }
        rollout.write_text(json.dumps(started) + "\n", encoding="utf-8")
        cursor = rollout.stat().st_size
        self.bridge.save_state(
            {
                "task_subscriptions": {
                    "ou_admin": {
                        "task-a": {
                            "task_id": "task-a",
                            "cursor_offset": cursor,
                            "active_turn_id": "catalog-turn",
                            "images": [],
                        }
                    }
                }
            }
        )
        completed = {
            "type": "event_msg",
            "payload": {
                "type": "task_complete",
                "turn_id": "catalog-turn",
                "last_agent_message": "最终结果",
            },
        }
        with rollout.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(completed, ensure_ascii=False) + "\n")
        self.bridge.recent_tasks = mock.Mock(
            side_effect=sqlite3.OperationalError("catalog busy")
        )
        self.bridge.task_by_id = mock.Mock(return_value=task)
        self.bridge.rollout_path_for_task = mock.Mock(return_value=rollout)
        self.bridge.deliver_task_subscription_result = mock.Mock(return_value=True)

        self.assertTrue(self.bridge.poll_task_subscriptions())

        self.bridge.deliver_task_subscription_result.assert_called_once_with(
            "ou_admin",
            task,
            mock.ANY,
        )
        entry = self.bridge.load_state()["task_subscriptions"]["ou_admin"]["task-a"]
        self.assertEqual(entry["cursor_offset"], rollout.stat().st_size)

    def test_new_subscription_starts_after_existing_result_and_survives_reload(self):
        task = self.tasks()[0]
        rollout = Path(self.temporary.name) / "subscription-rollout.jsonl"
        old_records = [
            {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "old"}},
            {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "old", "last_agent_message": "旧结果"}},
        ]
        rollout.write_text(
            "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in old_records),
            encoding="utf-8",
        )
        self.bridge.rollout_path_for_task = mock.Mock(return_value=rollout)

        subscribed, _message = self.bridge.toggle_task_subscription("ou_admin", task)

        self.assertTrue(subscribed)
        entry = self.bridge.load_state()["task_subscriptions"]["ou_admin"]["task-a"]
        self.assertEqual(entry["cursor_offset"], rollout.stat().st_size)
        self.assertEqual(
            self.bridge.scan_task_subscription_rollout(
                rollout,
                entry["cursor_offset"],
                entry["active_turn_id"],
                entry["images"],
            )["deliveries"],
            [],
        )

        new_records = [
            {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "new"}},
            {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "new", "last_agent_message": "新结果"}},
        ]
        with rollout.open("a", encoding="utf-8") as handle:
            for record in new_records:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")

        reloaded = self.bridge.load_state()["task_subscriptions"]["ou_admin"]["task-a"]
        scan = self.bridge.scan_task_subscription_rollout(
            rollout,
            reloaded["cursor_offset"],
            reloaded["active_turn_id"],
            reloaded["images"],
        )
        self.assertEqual([item["message"] for item in scan["deliveries"]], ["新结果"])

    def test_desktop_result_pushes_to_other_subscriber_but_not_originating_user_twice(self):
        task = self.tasks()[0]
        self.bridge.ALLOWED_USERS["ou_miller"] = {"*"}
        rollout = Path(self.temporary.name) / "shared-subscription.jsonl"
        started = {
            "type": "event_msg",
            "payload": {"type": "task_started", "turn_id": "turn-owned"},
        }
        rollout.write_text(json.dumps(started) + "\n", encoding="utf-8")
        cursor = rollout.stat().st_size
        self.bridge.recent_tasks = lambda user_id: [task]
        self.bridge.rollout_path_for_task = mock.Mock(return_value=rollout)
        self.bridge.deliver_task_subscription_result = mock.Mock(return_value=True)
        state = {
            "task_subscriptions": {
                "ou_admin": {
                    "task-a": {
                        "task_id": "task-a",
                        "cursor_offset": cursor,
                        "active_turn_id": "turn-owned",
                        "images": [],
                    }
                },
                "ou_miller": {
                    "task-a": {
                        "task_id": "task-a",
                        "cursor_offset": cursor,
                        "active_turn_id": "turn-owned",
                        "images": [],
                    }
                },
            },
            "bridge_turn_owners": {"turn-owned": "ou_admin"},
        }
        self.bridge.save_state(state)
        completed = {
            "type": "event_msg",
            "payload": {
                "type": "task_complete",
                "turn_id": "turn-owned",
                "last_agent_message": "完成",
            },
        }
        with rollout.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(completed, ensure_ascii=False) + "\n")

        self.assertTrue(self.bridge.poll_task_subscriptions())

        self.bridge.deliver_task_subscription_result.assert_called_once()
        self.bridge.rollout_path_for_task.assert_called_once_with("task-a")
        self.assertEqual(
            self.bridge.deliver_task_subscription_result.call_args.args[0],
            "ou_miller",
        )
        subscriptions = self.bridge.load_state()["task_subscriptions"]
        self.assertEqual(
            subscriptions["ou_admin"]["task-a"]["cursor_offset"],
            rollout.stat().st_size,
        )
        self.assertEqual(
            subscriptions["ou_miller"]["task-a"]["cursor_offset"],
            rollout.stat().st_size,
        )

    def test_failed_subscription_send_keeps_cursor_and_reuses_idempotency_kind(self):
        task = self.tasks()[0]
        self.bridge.task_by_id = mock.Mock(return_value=task)
        rollout = Path(self.temporary.name) / "retry-subscription.jsonl"
        records = [
            {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "retry-turn"}},
            {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "retry-turn", "last_agent_message": "结果"}},
        ]
        rollout.write_text(
            "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records),
            encoding="utf-8",
        )
        first_record_size = len((json.dumps(records[0], ensure_ascii=False) + "\n").encode("utf-8"))
        self.bridge.recent_tasks = lambda user_id: [task]
        self.bridge.rollout_path_for_task = lambda task_id: rollout
        self.bridge.send_card = mock.Mock(
            side_effect=[
                (False, None, None),
                (True, "oc_test", "om_subscription"),
            ]
        )
        self.bridge.prepare_result_images = lambda message, images, roots: (message, [])
        self.bridge.prepare_result_files = lambda message, roots: (message, [])
        self.bridge.record_task_exchange = mock.Mock()
        self.bridge.follow_result_task = mock.Mock(return_value=False)
        self.bridge.reply_complete_result = mock.Mock(return_value=True)
        self.bridge.update_current_status_card = mock.Mock(return_value=True)
        state = {
            "task_subscriptions": {
                "ou_admin": {
                    "task-a": {
                        "task_id": "task-a",
                        "cursor_offset": first_record_size,
                        "active_turn_id": "retry-turn",
                        "images": [],
                    }
                }
            }
        }
        self.bridge.save_state(state)

        self.assertFalse(self.bridge.poll_task_subscriptions())
        after_failure = self.bridge.load_state()["task_subscriptions"]["ou_admin"]["task-a"]
        self.assertEqual(after_failure["cursor_offset"], first_record_size)
        self.assertTrue(self.bridge.poll_task_subscriptions())

        kinds = [call.args[2] for call in self.bridge.send_card.call_args_list]
        self.assertEqual(kinds[0], kinds[1])
        after_success = self.bridge.load_state()["task_subscriptions"]["ou_admin"]["task-a"]
        self.assertEqual(after_success["cursor_offset"], rollout.stat().st_size)

    def test_subscription_delivery_reuses_durable_image_audio_and_file_paths(self):
        task = self.tasks()[0]
        self.bridge.task_by_id = mock.Mock(return_value=task)
        self.bridge.save_state({"task_subscriptions": {"ou_admin": {task["id"]: {"task_id": task["id"]}}}})
        self.bridge.send_card = mock.Mock(
            return_value=(True, "oc_test", "om_subscription")
        )
        self.bridge.prepare_result_images = mock.Mock(
            return_value=("完成", ["/tmp/result.png"])
        )
        self.bridge.prepare_result_audio = mock.Mock(
            return_value=("完成", ["/tmp/result.opus"])
        )
        self.bridge.prepare_result_files = mock.Mock(
            return_value=("完成", [Path("/tmp/result.pdf")])
        )
        self.bridge.reply_complete_result = mock.Mock(return_value=True)
        self.bridge.deliver_result_resources = mock.Mock(return_value=(0, 0, 0))
        self.bridge.record_task_exchange = mock.Mock()
        self.bridge.follow_result_task = mock.Mock(return_value=False)
        self.bridge.update_current_status_card = mock.Mock(return_value=True)

        delivered = self.bridge.deliver_task_subscription_result(
            "ou_admin",
            task,
            {
                "status": "completed",
                "turn_id": "asset-turn",
                "message": "完成",
                "images": ["/tmp/result.png"],
            },
        )

        self.assertTrue(delivered)
        self.bridge.deliver_result_resources.assert_called_once_with(
            "om_subscription",
            ["/tmp/result.png"],
            ["/tmp/result.opus"],
            [Path("/tmp/result.pdf")],
        )

    def test_subscription_result_card_is_compact_and_does_not_repeat_result(self):
        task = self.tasks()[0]
        result = "这段完整结果只应出现在卡片下方的回复里。" * 20

        card = self.bridge.build_task_subscription_result_card(task, "completed")

        self.assertEqual(
            card["body"]["elements"],
            [
                {
                    "tag": "markdown",
                    "content": (
                        "**项目**：deepori\n**Task**：Home\n\n"
                        "<font color='grey'>完整结果见下方，可直接继续对话。</font>"
                    ),
                }
            ],
        )
        self.assertNotIn(result, json.dumps(card, ensure_ascii=False))
        self.assertNotIn("管理 Task 订阅", json.dumps(card, ensure_ascii=False))

    def test_complete_subscription_result_is_split_without_truncation(self):
        task = self.tasks()[0]
        self.bridge.task_by_id = mock.Mock(return_value=task)
        self.bridge.save_state({"task_subscriptions": {"ou_admin": {task["id"]: {"task_id": task["id"]}}}})
        result = "第一段结果。\n" + ("完整内容" * 40) + "\n最后一段。"
        self.bridge.MAX_REPLY_CHARS = 60
        self.bridge.reply = mock.Mock(return_value=True)
        self.bridge.record_task_exchange = mock.Mock()
        self.bridge.follow_result_task = mock.Mock(return_value=True)
        self.bridge.update_current_status_card = mock.Mock(return_value=True)

        delivered = self.bridge.deliver_task_subscription_result(
            "ou_admin",
            task,
            {
                "status": "completed",
                "turn_id": "long-turn",
                "message": result,
                "images": [],
            },
        )

        self.assertTrue(delivered)
        chunks = [call.args[1] for call in self.bridge.reply.call_args_list]
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(chunk) <= 60 for chunk in chunks))
        self.assertTrue("".join(chunks).endswith(result))
        self.assertEqual(
            [call.args[2] for call in self.bridge.reply.call_args_list],
            [
                f"final-task-subscription-long-turn-{index}"
                for index in range(1, len(chunks) + 1)
            ],
        )

    def test_failed_complete_result_chunk_is_kept_for_retry(self):
        self.bridge.MAX_REPLY_CHARS = 20
        self.bridge.reply = mock.Mock(side_effect=[True, False, True, True])
        self.bridge.set_reply_failure_reason("网络超时")

        task = self.tasks()[0]
        self.bridge.task_by_id = mock.Mock(return_value=task)
        self.bridge.save_state({"task_subscriptions": {"ou_admin": {task["id"]: {"task_id": task["id"]}}}})
        self.bridge.ALLOWED_CHAT_IDS = {"oc_test"}
        with self.bridge.result_delivery_scope("ou_admin", task, "oc_test", subscription=True):
            self.assertFalse(
                self.bridge.reply_complete_result(
                    "om_subscription",
                    "A" * 45,
                    "final-task-subscription-turn",
                )
            )

        pending = self.bridge.load_state()["pending_replies"]
        self.assertEqual(self.bridge.reply.call_count, 2)
        self.assertEqual([item["kind"] for item in pending], [
            "final-task-subscription-turn-2", "final-task-subscription-turn-3",
        ])
        for _ in pending:
            self.assertTrue(self.bridge.retry_pending_replies(now=time.time() + 10_000))
        self.assertEqual(self.bridge.load_state()["pending_replies"], [])
        self.assertEqual([call.args[2] for call in self.bridge.reply.call_args_list], [
            f"final-task-subscription-turn-{n}" for n in (1, 2, 2, 3)
        ])

    def test_revoked_user_or_archived_task_removes_subscription(self):
        task = self.tasks()[0]
        self.bridge.ALLOWED_USERS["ou_miller"] = {"*"}
        state = {
            "task_subscriptions": {
                "ou_admin": {"archived": {"task_id": "archived"}},
                "ou_miller": {"task-a": {"task_id": "task-a"}},
            }
        }
        self.bridge.save_state(state)
        self.bridge.ALLOWED_USERS.pop("ou_miller")
        self.bridge.recent_tasks = lambda user_id: []
        self.bridge.task_by_id = mock.Mock(return_value=None)
        self.bridge.rollout_path_for_task = lambda task_id: None

        self.assertTrue(self.bridge.poll_task_subscriptions())

        subscriptions = self.bridge.load_state()["task_subscriptions"]
        self.assertNotIn("ou_miller", subscriptions)
        self.assertEqual(subscriptions["ou_admin"], {})

    def test_latest_rollout_turn_reads_completed_desktop_result(self):
        rollout = Path(self.temporary.name) / "rollout.jsonl"
        records = [
            {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "turn-1"}},
            {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "turn-1", "last_agent_message": "桌面结果"}},
        ]
        rollout.write_text(
            "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records),
            encoding="utf-8",
        )

        snapshot = self.bridge.latest_rollout_turn(rollout)

        self.assertEqual(snapshot["status"], "completed")
        self.assertEqual(snapshot["turn_id"], "turn-1")
        self.assertEqual(snapshot["message"], "桌面结果")
        self.assertEqual(snapshot["cursor_offset"], rollout.stat().st_size)

    def test_latest_rollout_turn_stops_before_large_old_history(self):
        rollout = Path(self.temporary.name) / "large-rollout.jsonl"
        old = {
            "type": "event_msg",
            "payload": {"type": "old_history", "blob": "x" * (2 * 1024 * 1024)},
        }
        current = [
            {
                "type": "event_msg",
                "payload": {"type": "task_started", "turn_id": "turn-latest"},
            },
            {
                "type": "event_msg",
                "payload": {
                    "type": "task_complete",
                    "turn_id": "turn-latest",
                    "last_agent_message": "最新结果",
                },
            },
        ]
        rollout.write_text(
            json.dumps(old) + "\n"
            + "".join(json.dumps(record) + "\n" for record in current),
            encoding="utf-8",
        )
        original_loads = self.bridge.json.loads

        def guarded_loads(value):
            if b'"old_history"' in value:
                raise AssertionError("old history should not be parsed")
            return original_loads(value)

        with mock.patch.object(self.bridge.json, "loads", side_effect=guarded_loads):
            snapshot = self.bridge.latest_rollout_turn(rollout)

        self.assertEqual(snapshot["status"], "completed")
        self.assertEqual(snapshot["message"], "最新结果")

    def test_latest_rollout_turn_ignores_incomplete_trailing_record(self):
        rollout = Path(self.temporary.name) / "incomplete-rollout.jsonl"
        complete = (
            json.dumps(
                {
                    "type": "event_msg",
                    "payload": {"type": "task_started", "turn_id": "turn-running"},
                }
            )
            + "\n"
        )
        rollout.write_text(complete + '{"type":"event_msg"', encoding="utf-8")

        snapshot = self.bridge.latest_rollout_turn(rollout)

        self.assertEqual(snapshot["status"], "running")
        self.assertEqual(snapshot["cursor_offset"], len(complete.encode("utf-8")))

    def test_desktop_sync_menu_requires_confirmation_for_selected_current_task(self):
        task = self.tasks()[0]
        rollout = Path(self.temporary.name) / "rollout.jsonl"
        rollout.write_text(
            json.dumps({"type": "event_msg", "payload": {"type": "task_started", "turn_id": "turn-running"}}) + "\n",
            encoding="utf-8",
        )
        self.bridge.selected_task = lambda user_id, state: task
        self.bridge.rollout_path_for_task = lambda task_id: rollout

        self.bridge.handle_menu_event(
            {
                "event_id": "evt-desktop-sync",
                "event_key": "sync_desktop",
                "operator_id": "ou_admin",
            }
        )

        self.assertNotIn(
            "ou_admin",
            self.bridge.load_state().get("desktop_result_subscriptions", {}),
        )
        card = self.bridge.send_card.call_args.args[1]
        self.assertEqual(
            card["header"]["title"]["content"],
            "从 Codex Desktop 回到飞书",
        )
        self.assertEqual(card["header"]["subtitle"]["content"], "deepori · Home")
        self.assertIn(
            "这是你在桥接中选择的当前 Task",
            card["body"]["elements"][0]["content"],
        )
        self.assertIn(
            "查看桌面端的最新结果，并在飞书继续沟通",
            card["body"]["elements"][0]["content"],
        )
        self.assertEqual(
            [tag["text"]["content"] for tag in card["header"]["text_tag_list"]],
            ["当前 Task", "运行中"],
        )
        buttons = {
            element.get("text", {}).get("content"): element
            for element in card["body"]["elements"]
            if element.get("tag") == "button"
        }
        self.assertEqual(
            buttons["接续当前 Task"]["behaviors"][0]["value"],
            {"action": "confirm_desktop_sync", "task_id": "task-a"},
        )
        self.assertEqual(
            buttons["接续其他 Task"]["behaviors"][0]["value"],
            {"action": "show_desktop_sync_task_selector"},
        )
        self.assertIn("暂不接续", buttons)

    def test_desktop_sync_switch_menu_opens_selector_in_sync_context(self):
        self.bridge.recent_tasks = lambda user_id: self.tasks()

        self.bridge.handle_menu_event(
            {
                "event_id": "evt-desktop-sync-switch",
                "event_key": "sync_desktop_switch",
                "operator_id": "ou_admin",
            }
        )

        card = self.bridge.send_card.call_args.args[1]
        self.assertEqual(card["header"]["title"]["content"], "切换 Codex Task")
        state = self.bridge.load_state()
        self.assertEqual(
            state["card_contexts"]["om_current_status"]["type"],
            "desktop_sync_selection",
        )

    def open_sync_list(self, state, tasks, *, from_button=False, menu="sync_desktop_switch"):
        self.bridge.save_state(state)
        self.bridge.recent_tasks = lambda user_id: tasks
        self.bridge.task_by_id = lambda task_id, user_id: next(
            (task for task in tasks if task["id"] == task_id), None
        )
        self.bridge.latest_task_turn = mock.Mock(return_value={"status": "completed"})
        self.bridge.update_card = mock.Mock(return_value=True)
        if from_button:
            return self.sync_list_action(action="show_desktop_sync_task_selector")
        self.bridge.handle_menu_event({
            "event_id": "evt-open-sync",
            "event_key": menu,
            "operator_id": "ou_admin",
        })
        return self.bridge.send_card.call_args.args[1]

    def sync_list_action(self, option=None, **payload):
        event = {
            "event_id": f"evt-sync-{self.bridge.update_card.call_count}",
            "operator_id": "ou_admin", "message_id": "om_current_status",
            "chat_id": "oc_test", "token": "token-test",
            "action_tag": "select_static" if option else "button",
            "option": option, "action_value": json.dumps(payload),
        }
        before = self.bridge.update_card.call_count
        self.bridge.handle_card_event(event)
        self.assertEqual(self.bridge.update_card.call_count, before + 1)
        return self.bridge.update_card.call_args.args[1]

    def sync_task_ids(self, card):
        return [
            option["value"]
            for element in card["body"]["elements"]
            if element["tag"] == "select_static" and element.get("name") == "task_selector"
            for option in element["options"]
        ]

    def test_both_task_menus_use_native_dropdown_before_optional_filter(self):
        title = "两个同名 Task 的完整标题 <test>" * 8
        tasks = [dict(task, title=title) for task in self.tasks()[:2]]
        for menu in ("select_task", "sync_desktop_switch"):
            with self.subTest(menu=menu):
                card = self.open_sync_list({
                    "selected": {"ou_admin": "task-a"},
                    "last_projects": {"ou_admin": "removed"},
                    "task_queries": {"ou_admin": "not found"},
                    "task_pages": {"ou_admin": 5},
                    "task_scopes": {"ou_admin": "recent"},
                    "recent_task_ids": {"ou_admin": ["task-a"]},
                }, tasks, menu=menu)
                elements = card["body"]["elements"]
                self.assertFalse(any(e["tag"] == "interactive_container" for e in elements))
                fields = [e for e in elements if e["tag"] == "select_static"]
                self.assertEqual([e["name"] for e in fields], [
                    "project_selector", "task_selector", "task_scope_selector",
                ])
                self.assertNotIn("initial_option", fields[1])
                self.assertEqual(fields[2]["initial_option"], "all")
                self.assertEqual(self.sync_task_ids(card), ["task-a", "task-b"])
                for option in fields[1]["options"]:
                    self.assertIn(title, option["text"]["content"])
                result = self.sync_list_action("task-b")
                self.assertEqual(self.bridge.load_state()["selected"]["ou_admin"], "task-b")
                expected = "当前 Task 已切换" if menu == "select_task" else "接续选定的 Task"
                self.assertIn(expected, json.dumps(result, ensure_ascii=False))

    def test_task_dropdown_rejects_wrong_user_chat_and_late_confirmation_events(self):
        self.bridge.ALLOWED_USERS["ou_other"] = {"*"}
        self.open_sync_list({}, self.tasks())
        event = {
            "message_id": "om_current_status", "operator_id": "ou_admin",
            "chat_id": "oc_test", "token": "token-test", "action_tag": "select_static",
            "action_name": "task_selector", "option": "task-a",
        }
        for key, value in (("operator_id", "ou_other"), ("chat_id", "oc_other")):
            self.bridge.handle_card_event({**event, "event_id": key, key: value})
        self.assertFalse(self.bridge.load_state().get("selected"))
        self.bridge.update_card.assert_not_called()
        self.sync_list_action("task-b")
        self.bridge.handle_card_event({**event, "event_id": "late-choice"})
        saved = self.bridge.load_state()
        self.assertEqual(saved["selected"]["ou_admin"], "task-b")
        self.assertEqual(saved["card_contexts"]["om_current_status"]["type"], "desktop_sync_confirmation")
        self.bridge.latest_task_turn.assert_called_once_with("task-b")

    def test_both_dropdowns_paginate_and_block_stale_choices(self):
        tasks = [{"id": f"t{i}", "title": f"Task {i}", "project": "work"} for i in range(51)]
        def next_page(card):
            button = next(e for e in card["body"]["elements"] if e.get("text", {}).get("content") == "下一页")
            return self.sync_list_action(**button["behaviors"][0]["value"])
        for menu in ("select_task", "sync_desktop_switch"):
            with self.subTest(menu=menu):
                first = self.open_sync_list({"selected": {"ou_admin": "t50"}}, tasks, menu=menu)
                self.assertEqual(self.sync_task_ids(first), [t["id"] for t in tasks[:50]])
                self.assertEqual(self.sync_task_ids(next_page(first)), ["t50"])
                reset = self.sync_list_action("t0")
                self.assertIn("请重新选择", json.dumps(reset, ensure_ascii=False))
                self.assertEqual(self.bridge.load_state()["selected"]["ou_admin"], "t50")
                self.assertEqual(self.sync_task_ids(next_page(reset)), ["t50"])
                result = self.sync_list_action("t50")
                expected = "当前 Task 已切换" if menu == "select_task" else "接续选定的 Task"
                self.assertIn(expected, json.dumps(result, ensure_ascii=False))

    def test_switch_project_clears_empty_filter_and_refresh_uses_own_project(self):
        self.open_sync_list({}, self.tasks(), menu="select_task")
        empty = self.sync_list_action("favorites")
        self.assertEqual(self.sync_task_ids(empty), [])
        self.assertIn("全部 Task", json.dumps(empty, ensure_ascii=False))
        self.assertEqual(self.sync_task_ids(self.sync_list_action("thesis")), ["task-c"])
        saved = self.bridge.load_state()
        saved["last_projects"]["ou_admin"] = "deepori"
        saved["task_scopes"]["ou_admin"] = "recent"
        self.bridge.save_state(saved)
        self.assertEqual(self.sync_task_ids(self.sync_list_action(action="refresh_task_list")), ["task-c"])
        self.sync_list_action("task-c")
        self.assertEqual(self.bridge.load_state()["selected"]["ou_admin"], "task-c")

    def test_text_search_and_list_support_unnamed_dropdown_actions(self):
        self.bridge.recent_tasks = lambda user_id: self.tasks()
        self.bridge.reply_card_message = mock.Mock(return_value=(True, "om_current_status"))
        self.bridge.update_card = mock.Mock(return_value=True)
        for text, expected in (("搜索 Site", ["task-b"]), ("/list", ["task-a", "task-b"])):
            self.bridge.handle_message_event({
                "sender_type": "user", "sender_id": "ou_admin", "message_type": "text",
                "chat_type": "p2p", "chat_id": "oc_test", "message_id": "om_input_" + text,
                "content": text,
            })
            card = self.bridge.reply_card_message.call_args.args[1]
            self.assertEqual(self.sync_task_ids(card), expected)
            self.assertEqual(self.sync_task_ids(self.sync_list_action("thesis")), ["task-c"])
            self.sync_list_action("deepori")
        self.sync_list_action("task-b")
        self.assertEqual(self.bridge.load_state()["selected"]["ou_admin"], "task-b")

    def test_missing_task_on_unnamed_callback_refreshes_without_switching(self):
        tasks = self.tasks()
        self.open_sync_list({"selected": {"ou_admin": "task-a"}}, tasks)
        tasks.pop(1)
        card = self.sync_list_action("task-b")
        self.assertIn("重新选择", json.dumps(card, ensure_ascii=False))
        self.assertEqual(self.sync_task_ids(card), ["task-a"])
        self.assertEqual(self.bridge.load_state()["selected"]["ou_admin"], "task-a")
        self.sync_list_action("task-a")
        self.bridge.latest_task_turn.assert_called_once_with("task-a")

    def test_late_second_pick_does_not_suppress_handoff_confirmation(self):
        self.open_sync_list({}, self.tasks())
        event = {
            "type": "card.action.trigger", "event_id": "first",
            "message_id": "om_current_status", "operator_id": "ou_admin",
            "chat_id": "oc_test", "token": "token-test", "action_tag": "select_static",
            "action_name": "task_selector", "option": "task-b",
        }
        second = {**event, "event_id": "second", "option": "task-a"}
        self.bridge.register_ui_intent(event)
        def queue_second_pick(task_id):
            self.bridge.register_ui_intent(second)
            return {"status": "completed"}
        self.bridge.latest_task_turn.side_effect = queue_second_pick
        self.bridge.handle_card_event(event)
        self.bridge.handle_card_event(second)
        self.bridge.update_card.assert_called_once()
        result = self.bridge.update_card.call_args.args[1]
        self.assertIn("接续选定的 Task", json.dumps(result, ensure_ascii=False))
        self.assertEqual(self.bridge.load_state()["selected"]["ou_admin"], "task-b")

    def test_old_clickable_card_can_confirm_once_but_not_replay(self):
        self.open_sync_list({}, self.tasks())
        event = {
            "event_id": "old-pick", "operator_id": "ou_admin", "chat_id": "oc_test",
            "message_id": "om_current_status", "token": "token-test",
            "action_tag": "interactive_container",
            "action_value": json.dumps({"action": "select_desktop_sync_task", "task_id": "task-b"}),
        }
        self.bridge.handle_card_event(event)
        self.bridge.handle_card_event({**event, "event_id": "replay"})
        self.assertEqual(self.bridge.load_state()["selected"]["ou_admin"], "task-b")
        self.bridge.latest_task_turn.assert_called_once_with("task-b")
        self.bridge.update_card.assert_called_once()

    def test_old_confirm_and_cancel_cannot_overwrite_an_open_handoff_picker(self):
        self.open_sync_list({"selected": {"ou_admin": "task-a"}}, self.tasks())
        self.bridge.confirm_desktop_sync = mock.Mock()
        self.bridge.patch_card = mock.Mock()
        for action in ("confirm_desktop_sync", "cancel_desktop_sync"):
            self.bridge.handle_card_event({
                "event_id": action, "operator_id": "ou_admin", "chat_id": "oc_test",
                "message_id": "om_current_status", "action_tag": "button",
                "action_value": json.dumps({"action": action, "task_id": "task-a"}),
            })
        self.bridge.confirm_desktop_sync.assert_not_called()
        self.bridge.patch_card.assert_not_called()
        self.assertIn("接续选定的 Task", json.dumps(self.sync_list_action("task-b"), ensure_ascii=False))

    def test_handoff_confirmation_with_removed_current_reopens_handoff_picker(self):
        self.bridge.save_state({"authorized_chats": {"ou_admin": ["oc_test"]}})
        self.bridge.recent_tasks = lambda user_id: self.tasks()
        self.bridge.latest_task_turn = mock.Mock(return_value={"status": "completed"})
        self.bridge.patch_card = mock.Mock(return_value=True)
        self.bridge.update_card = mock.Mock(return_value=True)
        self.bridge.handle_card_event({
            "event_id": "no-current", "operator_id": "ou_admin", "chat_id": "oc_test",
            "message_id": "om_current_status", "action_tag": "button",
            "action_value": json.dumps({"action": "confirm_desktop_sync", "task_id": "removed"}),
        })
        self.assertEqual(self.sync_task_ids(self.bridge.patch_card.call_args.args[1]), ["task-a", "task-b"])
        self.assertIn("接续选定的 Task", json.dumps(self.sync_list_action("task-a"), ensure_ascii=False))

    def test_sync_menu_ignores_switch_filters_and_preserves_them(self):
        tasks = self.tasks()
        self.bridge.TASKS_PER_PAGE = 1
        switch_state = {
            "task_scopes": {"ou_admin": "recent"},
            "task_queries": {"ou_admin": "not in this project"},
            "task_pages": {"ou_admin": 1},
            "recent_task_ids": {"ou_admin": ["task-b"]},
            "last_projects": {"ou_admin": "deepori"},
            "selected": {"ou_admin": "task-a"},
        }
        card = self.open_sync_list(switch_state, tasks)
        self.assertEqual(self.sync_task_ids(card), ["task-a"])
        self.assertEqual(self.sync_task_ids(self.sync_list_action("recent")), ["task-b"])
        self.assertEqual(self.sync_task_ids(self.sync_list_action("thesis")), ["task-c"])
        saved = self.bridge.load_state()
        for key, value in switch_state.items():
            self.assertEqual(saved[key], value)

    def test_sync_button_and_project_change_show_all_until_explicitly_filtered(self):
        tasks = self.tasks()
        card = self.open_sync_list({
            "task_scopes": {"ou_admin": "favorites"},
            "recent_task_ids": {"ou_admin": ["task-b"]},
            "favorite_task_ids": {"ou_admin": ["task-a"]},
        }, tasks, from_button=True)
        self.assertEqual(self.sync_task_ids(card), ["task-a", "task-b"])
        self.assertEqual(self.sync_task_ids(self.sync_list_action("favorites")), ["task-a"])
        filtered = self.sync_list_action("recent")
        self.assertEqual(self.sync_task_ids(filtered), ["task-b"])
        self.assertIn("1/2 个 Task", json.dumps(filtered, ensure_ascii=False))
        self.assertEqual(self.sync_task_ids(self.sync_list_action("thesis")), ["task-c"])
        self.assertEqual(self.sync_task_ids(self.sync_list_action("deepori")), ["task-a", "task-b"])
        self.assertEqual(self.bridge.load_state()["task_scopes"]["ou_admin"], "favorites")

    def test_sync_refresh_page_and_favorite_still_lead_to_confirmation(self):
        tasks = self.tasks()
        self.bridge.TASKS_PER_PAGE = 1
        card = self.open_sync_list({"selected": {"ou_admin": "task-a"}}, tasks)
        for label in ("下一页", "刷新 Task 列表", "收藏当前 Task"):
            button = next(e for e in card["body"]["elements"] if e.get("text", {}).get("content") == label)
            card = self.sync_list_action(**button["behaviors"][0]["value"])
            self.assertEqual(self.sync_task_ids(card), ["task-b"])
            state = self.bridge.load_state()
            self.assertEqual(state["card_contexts"]["om_current_status"]["type"], "desktop_sync_selection")
            self.assertEqual(state["selected"]["ou_admin"], "task-a")
        confirmation = self.sync_list_action("task-b")
        self.assertIn("接续选定的 Task", json.dumps(confirmation, ensure_ascii=False))
        self.bridge.latest_task_turn.assert_called_once_with("task-b")

    def test_sync_uses_rendered_project_and_rejects_stale_selection(self):
        tasks = self.tasks()
        card = self.open_sync_list({"last_projects": {"ou_admin": "removed"}}, tasks)
        self.assertEqual(self.sync_task_ids(card), ["task-a", "task-b"])
        self.assertEqual(self.sync_task_ids(self.sync_list_action("thesis")), ["task-c"])
        stale = self.sync_list_action("task-b")
        self.assertEqual(self.sync_task_ids(stale), ["task-c"])
        self.assertNotIn("ou_admin", self.bridge.load_state().get("selected", {}))
        self.assertIn("接续选定的 Task", json.dumps(self.sync_list_action("task-c"), ensure_ascii=False))

    def test_sync_rejects_an_old_option_after_filtering_the_same_project(self):
        self.open_sync_list({
            "selected": {"ou_admin": "task-a"},
            "recent_task_ids": {"ou_admin": ["task-a"]},
        }, self.tasks())
        card = self.sync_list_action("recent")
        refresh = next(e for e in card["body"]["elements"] if e.get("text", {}).get("content") == "刷新 Task 列表")
        card = self.sync_list_action(**refresh["behaviors"][0]["value"])
        self.assertEqual(self.sync_task_ids(card), ["task-a"])
        stale = self.sync_list_action("task-b")
        self.assertIn("请重新选择", json.dumps(stale, ensure_ascii=False))
        self.bridge.latest_task_turn.assert_not_called()
        self.assertEqual(self.bridge.load_state()["selected"]["ou_admin"], "task-a")

    def test_cancel_sync_keeps_switch_project_search_and_page(self):
        switch_state = {
            "selected": {"ou_admin": "task-a"},
            "last_projects": {"ou_admin": "thesis"},
            "task_queries": {"ou_admin": "paper"},
            "task_pages": {"ou_admin": 2},
        }
        self.open_sync_list(switch_state, self.tasks())
        self.sync_list_action(action="cancel_task_switch", task_id="task-a")
        saved = self.bridge.load_state()
        for key, value in switch_state.items():
            self.assertEqual(saved[key], value)

    def test_sync_can_select_from_fallback_when_saved_project_disappears(self):
        self.open_sync_list({"last_projects": {"ou_admin": "removed"}}, self.tasks())
        confirmation = self.sync_list_action("task-b")
        self.assertIn("接续选定的 Task", json.dumps(confirmation, ensure_ascii=False))
        self.assertEqual(self.bridge.load_state()["selected"]["ou_admin"], "task-b")

    def test_desktop_sync_task_selection_returns_to_confirmation(self):
        tasks = self.tasks()
        self.bridge.recent_tasks = lambda user_id: tasks
        self.bridge.rollout_path_for_task = (
            lambda task_id: Path(self.temporary.name) / f"{task_id}.missing"
        )
        self.bridge.patch_card = mock.Mock(return_value=True)
        self.bridge.update_card = mock.Mock(return_value=True)

        self.bridge.handle_card_event(
            {
                "event_id": "evt-show-desktop-sync-selector",
                "message_id": "om_sync",
                "chat_id": "oc_test",
                "operator_id": "ou_admin",
                "action_tag": "button",
                "action_value": json.dumps(
                    {"action": "show_desktop_sync_task_selector"}
                ),
            }
        )

        state = self.bridge.load_state()
        self.assertEqual(state["card_contexts"]["om_sync"]["user_id"], "ou_admin")
        self.assertEqual(state["card_contexts"]["om_sync"]["type"], "desktop_sync_selection")
        selector_card = self.bridge.patch_card.call_args.args[1]

        self.bridge.handle_card_event(
            {
                "event_id": "evt-filter-desktop-sync-project",
                "message_id": "om_sync",
                "chat_id": "oc_test",
                "operator_id": "ou_admin",
                "action_tag": "select_static",
                "action_name": "project_selector",
                "option": "deepori",
                "token": "token-project",
                "card_content": json.dumps(selector_card),
            }
        )

        state = self.bridge.load_state()
        self.assertEqual(state["card_contexts"]["om_sync"]["user_id"], "ou_admin")
        self.assertEqual(state["card_contexts"]["om_sync"]["type"], "desktop_sync_selection")
        selector_card = self.bridge.update_card.call_args.args[1]

        self.bridge.handle_card_event(
            {
                "event_id": "evt-select-desktop-sync-task",
                "message_id": "om_sync",
                "chat_id": "oc_test",
                "operator_id": "ou_admin",
                "action_tag": "select_static",
                "action_name": "task_selector",
                "option": "task-b",
                "token": "token-test",
                "card_content": json.dumps(selector_card),
            }
        )

        state = self.bridge.load_state()
        self.assertEqual(state["selected"]["ou_admin"], "task-b")
        self.assertNotIn(
            "ou_admin",
            state.get("desktop_result_subscriptions", {}),
        )
        confirmation = self.bridge.update_card.call_args.args[1]
        self.assertEqual(
            confirmation["header"]["title"]["content"],
            "从 Codex Desktop 回到飞书",
        )
        self.assertEqual(confirmation["header"]["subtitle"]["content"], "deepori · Site")
        buttons = {
            element.get("text", {}).get("content"): element
            for element in confirmation["body"]["elements"]
            if element.get("tag") == "button"
        }
        self.assertEqual(
            buttons["接续选定的 Task"]["behaviors"][0]["value"],
            {"action": "confirm_desktop_sync", "task_id": "task-b"},
        )
        self.assertNotIn("接续当前 Task", buttons)
        self.assertEqual(state["card_contexts"]["om_sync"]["user_id"], "ou_admin")
        self.assertEqual(state["card_contexts"]["om_sync"]["type"], "desktop_sync_confirmation")

    def test_desktop_sync_task_selection_context_is_isolated_per_user(self):
        tasks = self.tasks()
        self.bridge.ALLOWED_USERS["ou_miller"] = {"*"}
        self.bridge.recent_tasks = lambda user_id: tasks
        state = {
            "selected": {"ou_admin": "task-a", "ou_miller": "task-c"},
            "card_contexts": {
                "om_sync_admin": {
                    "user_id": "ou_admin",
                    "type": "desktop_sync_selection",
                },
                "om_task_miller": {"user_id": "ou_miller", "type": "tasks"},
            },
        }
        self.bridge.save_state(state)
        self.bridge.update_card = mock.Mock(return_value=True)
        self.bridge.rollout_path_for_task = (
            lambda task_id: Path(self.temporary.name) / f"{task_id}.missing"
        )

        self.bridge.handle_card_event(
            {
                "event_id": "evt-select-desktop-sync-isolated",
                "message_id": "om_sync_admin",
                "chat_id": "oc_test",
                "operator_id": "ou_admin",
                "action_tag": "select_static",
                "action_name": "task_selector",
                "option": "task-b",
                "token": "token-test",
            }
        )

        state = self.bridge.load_state()
        self.assertEqual(state["selected"]["ou_admin"], "task-b")
        self.assertEqual(state["selected"]["ou_miller"], "task-c")
        self.assertEqual(state["card_contexts"]["om_task_miller"]["user_id"], "ou_miller")
        self.assertEqual(state["card_contexts"]["om_task_miller"]["type"], "tasks")

    def test_confirm_desktop_sync_subscribes_to_selected_running_task(self):
        self.bridge.save_state({"authorized_chats": {"ou_admin": ["oc_test"]}})
        task = self.tasks()[0]
        self.bridge.task_by_id = mock.Mock(return_value=task)
        rollout = Path(self.temporary.name) / "rollout.jsonl"
        rollout.write_text(
            json.dumps({"type": "event_msg", "payload": {"type": "task_started", "turn_id": "turn-running"}}) + "\n",
            encoding="utf-8",
        )
        self.bridge.selected_task = lambda user_id, state: task
        self.bridge.rollout_path_for_task = lambda task_id: rollout
        self.bridge.patch_card = mock.Mock(return_value=True)

        self.bridge.handle_card_event(
            {
                "event_id": "evt-confirm-desktop-sync",
                "message_id": "om_sync",
                "chat_id": "oc_test",
                "operator_id": "ou_admin",
                "action_tag": "button",
                "action_value": json.dumps(
                    {"action": "confirm_desktop_sync", "task_id": "task-a"}
                ),
            }
        )

        subscription = self.bridge.load_state()["desktop_result_subscriptions"]["ou_admin"]
        self.assertEqual(subscription["task_id"], "task-a")
        self.assertEqual(subscription["turn_id"], "turn-running")
        card = self.bridge.patch_card.call_args.args[1]
        self.assertEqual(card["header"]["text_tag_list"][1]["text"]["content"], "运行中")
        self.assertEqual(card["header"]["title"]["content"], "等待桌面端完成")
        self.assertIn("完成后结果会自动推送到这里", card["body"]["elements"][0]["content"])

    def test_confirm_desktop_sync_rejects_stale_task_after_current_task_changes(self):
        self.bridge.save_state({"authorized_chats": {"ou_admin": ["oc_test"]}})
        current = self.tasks()[1]
        self.bridge.selected_task = lambda user_id, state: current
        self.bridge.rollout_path_for_task = lambda task_id: Path(self.temporary.name) / "missing"
        self.bridge.patch_card = mock.Mock(return_value=True)

        self.bridge.handle_card_event(
            {
                "event_id": "evt-stale-desktop-sync",
                "message_id": "om_sync",
                "chat_id": "oc_test",
                "operator_id": "ou_admin",
                "action_tag": "button",
                "action_value": json.dumps(
                    {"action": "confirm_desktop_sync", "task_id": "task-a"}
                ),
            }
        )

        card = self.bridge.patch_card.call_args.args[1]
        self.assertEqual(
            card["header"]["title"]["content"],
            "从 Codex Desktop 回到飞书",
        )
        self.assertIn("当前 Task 已变化", card["body"]["elements"][0]["content"])
        self.assertNotIn(
            "ou_admin",
            self.bridge.load_state().get("desktop_result_subscriptions", {}),
        )

    def test_desktop_sync_subscription_pushes_result_when_turn_completes(self):
        task = self.tasks()[0]
        self.bridge.ALLOWED_CHAT_IDS = {"oc_test"}
        rollout = Path(self.temporary.name) / "rollout.jsonl"
        started = {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "turn-running"}}
        rollout.write_text(json.dumps(started) + "\n", encoding="utf-8")
        cursor = rollout.stat().st_size
        self.bridge.task_by_id = lambda task_id, user_id: task
        self.bridge.rollout_path_for_task = lambda task_id: rollout
        self.bridge.patch_card = mock.Mock(return_value=True)
        self.bridge.reply_or_queue = mock.Mock(return_value=True)
        self.bridge.update_current_status_card = mock.Mock(return_value=True)
        self.bridge.schedule_user_task_identity_refresh = mock.Mock()
        self.bridge.record_task_exchange = mock.Mock()
        self.bridge.follow_result_task = mock.Mock(return_value=True)
        state = self.bridge.load_state()
        state["desktop_result_subscriptions"] = {
            "ou_admin": {
                "task_id": "task-a",
                "turn_id": "turn-running",
                "message_id": "om_sync",
                "chat_id": "oc_test",
                "cursor_offset": cursor,
                "images": [],
                "created_at": time.time(),
                "next_check_at": 0,
            }
        }
        self.bridge.save_state(state)
        completed = {
            "type": "event_msg",
            "payload": {
                "type": "task_complete",
                "turn_id": "turn-running",
                "last_agent_message": "最终结果",
            },
        }
        with rollout.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(completed, ensure_ascii=False) + "\n")

        self.assertTrue(self.bridge.retry_desktop_result_subscriptions())

        self.assertNotIn(
            "ou_admin",
            self.bridge.load_state().get("desktop_result_subscriptions", {}),
        )
        self.assertIn("最终结果", self.bridge.reply_or_queue.call_args.args[1])
        self.bridge.follow_result_task.assert_called_once_with("ou_admin", task)

    def test_bridge_run_persists_restart_recovery_after_desktop_accepts(self):
        task = self.tasks()[0]
        rollout = Path(self.temporary.name) / "rollout.jsonl"
        rollout.write_text(
            json.dumps(
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "task_started",
                        "turn_id": "turn-running",
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )
        self.bridge.rollout_path_for_task = lambda task_id: rollout
        self.bridge.request_run_interrupt = mock.Mock()
        run = self.bridge.new_run(
            "ou_admin",
            "oc_test",
            "om_source",
            task,
            [],
            [],
            "om_progress",
        )

        self.bridge.set_run_turn_id(run, "turn-running")

        recovery = self.bridge.load_state()["recoverable_runs"]["turn-running"]
        self.assertEqual(recovery["user_id"], "ou_admin")
        self.assertEqual(recovery["source_message_id"], "om_source")
        self.assertEqual(recovery["progress_message_id"], "om_progress")
        self.assertEqual(recovery["task"], task)
        self.assertGreater(recovery["cursor_offset"], 0)
        self.assertNotIn("cancel_event", recovery)

    def test_restart_recovery_delivers_original_run_result_once(self):
        task = self.tasks()[0]
        rollout = Path(self.temporary.name) / "rollout.jsonl"
        started = {
            "type": "event_msg",
            "payload": {"type": "task_started", "turn_id": "turn-running"},
        }
        rollout.write_text(json.dumps(started) + "\n", encoding="utf-8")
        cursor = rollout.stat().st_size
        completed = {
            "type": "event_msg",
            "payload": {
                "type": "task_complete",
                "turn_id": "turn-running",
                "last_agent_message": "重启后完整结果",
            },
        }
        with rollout.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(completed, ensure_ascii=False) + "\n")
        self.bridge.task_by_id = lambda task_id, user_id: task
        self.bridge.rollout_path_for_task = lambda task_id: rollout
        self.bridge.deliver_desktop_sync_result = mock.Mock()
        self.bridge.save_state(
            {
                "recoverable_runs": {
                    "turn-running": {
                        "run_id": "run-1",
                        "turn_id": "turn-running",
                        "user_id": "ou_admin",
                        "chat_id": "oc_test",
                        "source_message_id": "om_source",
                        "progress_message_id": "om_progress",
                        "task": task,
                        "cursor_offset": cursor,
                        "images": [],
                        "created_at": time.time(),
                        "started_at": time.time(),
                        "attachment_count": 0,
                        "next_check_at": 0,
                    }
                }
            }
        )

        self.assertTrue(self.bridge.retry_recoverable_runs())

        delivered = self.bridge.deliver_desktop_sync_result.call_args
        self.assertEqual(delivered.args[:3], ("ou_admin", task, "om_progress"))
        self.assertEqual(delivered.args[3]["message"], "重启后完整结果")
        self.assertEqual(delivered.kwargs["result_label"], "重启后结果已恢复")
        self.assertEqual(delivered.kwargs["reply_message_id"], "om_source")
        self.assertEqual(self.bridge.load_state().get("recoverable_runs"), {})
        self.assertFalse(self.bridge.retry_recoverable_runs())

    def test_restart_recovery_keeps_record_when_result_delivery_raises(self):
        task = self.tasks()[0]
        self.bridge.task_by_id = lambda task_id, user_id: task
        self.bridge.rollout_path_for_task = lambda task_id: None
        self.bridge.advance_rollout_turn = mock.Mock(
            return_value={
                "status": "completed",
                "message": "重启后完整结果",
                "images": [],
            }
        )
        self.bridge.deliver_desktop_sync_result = mock.Mock(
            side_effect=RuntimeError("temporary delivery failure")
        )
        self.bridge.save_state(
            {
                "recoverable_runs": {
                    "turn-running": {
                        "run_id": "run-1",
                        "turn_id": "turn-running",
                        "user_id": "ou_admin",
                        "source_message_id": "om_source",
                        "progress_message_id": "om_progress",
                        "task": task,
                        "cursor_offset": 0,
                        "images": [],
                        "created_at": time.time(),
                        "next_check_at": 0,
                    }
                }
            }
        )

        with self.assertRaisesRegex(RuntimeError, "temporary delivery failure"):
            self.bridge.retry_recoverable_runs()

        self.assertIn(
            "turn-running",
            self.bridge.load_state().get("recoverable_runs", {}),
        )

    def test_restart_recovery_does_not_race_a_live_bridge_worker(self):
        task = self.tasks()[0]
        run = self.bridge.new_run(
            "ou_admin",
            "oc_test",
            "om_source",
            task,
            [],
            [],
            "om_progress",
        )
        run["turn_id"] = "turn-running"
        self.bridge.register_active_run(run)
        self.bridge.deliver_desktop_sync_result = mock.Mock()
        self.bridge.save_state(
            {
                "recoverable_runs": {
                    "turn-running": {
                        "run_id": str(run["run_id"]),
                        "turn_id": "turn-running",
                        "user_id": "ou_admin",
                        "source_message_id": "om_source",
                        "progress_message_id": "om_progress",
                        "task": task,
                        "cursor_offset": 0,
                        "images": [],
                        "created_at": time.time(),
                        "next_check_at": 0,
                    }
                }
            }
        )

        self.assertFalse(self.bridge.retry_recoverable_runs())
        self.bridge.deliver_desktop_sync_result.assert_not_called()

    def test_shutdown_marks_running_card_as_recovering(self):
        task = self.tasks()[0]
        run = self.bridge.new_run(
            "ou_admin",
            "oc_test",
            "om_source",
            task,
            [],
            [],
            "om_progress",
        )
        run["turn_id"] = "turn-running"
        self.bridge.register_active_run(run)
        self.bridge.rollout_path_for_task = lambda task_id: None
        self.bridge.patch_card = mock.Mock(return_value=True)

        self.bridge.prepare_active_run_recovery()

        card = self.bridge.patch_card.call_args.args[1]
        tags = [item["text"]["content"] for item in card["header"]["text_tag_list"]]
        self.assertEqual(tags[-1], "恢复中")
        self.assertNotIn(
            "停止运行…",
            [
                item.get("text", {}).get("content")
                for item in card["body"]["elements"]
                if item.get("tag") == "button"
            ],
        )
        self.assertIn(
            "turn-running",
            self.bridge.load_state().get("recoverable_runs", {}),
        )

    def test_desktop_sync_menu_never_guesses_a_task_when_none_is_selected(self):
        task = self.tasks()[0]
        self.bridge.recent_tasks = lambda user_id: [task]
        self.bridge.selected_task = lambda user_id, state: None

        self.bridge.handle_menu_event(
            {
                "event_id": "evt-desktop-completed",
                "event_key": "sync_desktop",
                "operator_id": "ou_admin",
            }
        )

        card = self.bridge.send_card.call_args.args[1]
        self.assertEqual(card["header"]["title"]["content"], "切换 Codex Task")
        state = self.bridge.load_state()
        self.assertEqual(
            state["card_contexts"]["om_current_status"]["type"],
            "desktop_sync_selection",
        )
        self.assertNotIn("ou_admin", state.get("selected", {}))
        self.assertNotIn(
            "ou_admin",
            state.get("desktop_result_subscriptions", {}),
        )

    def test_desktop_sync_confirmation_uses_each_users_independent_current_task(self):
        tasks_by_user = {
            "ou_admin": self.tasks()[0],
            "ou_miller": self.tasks()[1],
        }
        self.bridge.ALLOWED_USERS["ou_miller"] = {"*"}
        self.bridge.selected_task = lambda user_id, state: tasks_by_user[user_id]
        self.bridge.rollout_path_for_task = (
            lambda task_id: Path(self.temporary.name) / f"{task_id}.missing"
        )

        for index, user_id in enumerate(tasks_by_user):
            self.bridge.handle_menu_event(
                {
                    "event_id": f"evt-desktop-user-{index}",
                    "event_key": "sync_desktop",
                    "operator_id": user_id,
                }
            )

        sent = [call.args for call in self.bridge.send_card.call_args_list]
        self.assertEqual(sent[0][0], "ou_admin")
        self.assertEqual(
            sent[0][1]["header"]["subtitle"]["content"],
            "deepori · Home",
        )
        self.assertEqual(sent[1][0], "ou_miller")
        self.assertEqual(
            sent[1][1]["header"]["subtitle"]["content"],
            "deepori · Site",
        )

    def test_confirm_desktop_sync_immediately_pushes_selected_completed_result(self):
        self.bridge.save_state({"authorized_chats": {"ou_admin": ["oc_test"]}})
        task = self.tasks()[0]
        self.bridge.task_by_id = mock.Mock(return_value=task)
        rollout = Path(self.temporary.name) / "rollout.jsonl"
        audio = Path(self.temporary.name) / "desktop.opus"
        audio.write_bytes(b"OggS\x00OpusHead\x01")
        records = [
            {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "turn-complete"}},
            {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "turn-complete", "last_agent_message": f"已经完成 [语音](<{audio}>)"}},
        ]
        rollout.write_text(
            "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records),
            encoding="utf-8",
        )
        self.bridge.selected_task = lambda user_id, state: task
        self.bridge.task_working_directory = lambda task_id: self.temporary.name
        self.bridge.rollout_path_for_task = lambda task_id: rollout
        self.bridge.patch_card = mock.Mock(return_value=True)
        self.bridge.reply_or_queue = mock.Mock(return_value=True)
        self.bridge.update_current_status_card = mock.Mock(return_value=True)
        self.bridge.schedule_user_task_identity_refresh = mock.Mock()
        self.bridge.record_task_exchange = mock.Mock()
        self.bridge.follow_result_task = mock.Mock(return_value=False)
        self.bridge.deliver_result_resources = mock.Mock(return_value=(0, 0, 0))

        self.bridge.handle_card_event(
            {
                "event_id": "evt-desktop-completed",
                "message_id": "om_sync",
                "chat_id": "oc_test",
                "operator_id": "ou_admin",
                "action_tag": "button",
                "action_value": json.dumps(
                    {"action": "confirm_desktop_sync", "task_id": "task-a"}
                ),
            }
        )

        self.assertIn("已经完成", self.bridge.reply_or_queue.call_args.args[1])
        self.bridge.deliver_result_resources.assert_called_once_with(
            "om_sync",
            [],
            [str(audio.resolve())],
            [],
        )
        self.assertNotIn(
            "ou_admin",
            self.bridge.load_state().get("desktop_result_subscriptions", {}),
        )

    def test_desktop_sync_does_not_duplicate_a_run_already_owned_by_same_user(self):
        self.bridge.save_state({"authorized_chats": {"ou_admin": ["oc_test"]}})
        task = self.tasks()[0]
        self.bridge.task_by_id = mock.Mock(return_value=task)
        rollout = Path(self.temporary.name) / "rollout.jsonl"
        rollout.write_text(
            json.dumps({"type": "event_msg", "payload": {"type": "task_started", "turn_id": "turn-owned"}}) + "\n",
            encoding="utf-8",
        )
        self.bridge.selected_task = lambda user_id, state: task
        self.bridge.rollout_path_for_task = lambda task_id: rollout
        self.bridge.active_run_for_task = lambda task_id: {"user_id": "ou_admin"}
        self.bridge.patch_card = mock.Mock(return_value=True)

        self.bridge.handle_card_event(
            {
                "event_id": "evt-desktop-owned",
                "message_id": "om_sync",
                "chat_id": "oc_test",
                "operator_id": "ou_admin",
                "action_tag": "button",
                "action_value": json.dumps(
                    {"action": "confirm_desktop_sync", "task_id": "task-a"}
                ),
            }
        )

        self.assertNotIn(
            "ou_admin",
            self.bridge.load_state().get("desktop_result_subscriptions", {}),
        )

    def test_cancel_desktop_sync_keeps_current_task_and_creates_no_subscription(self):
        task = self.tasks()[0]
        self.bridge.selected_task = lambda user_id, state: task
        self.bridge.patch_card = mock.Mock(return_value=True)

        self.bridge.handle_card_event(
            {
                "event_id": "evt-cancel-desktop-sync",
                "message_id": "om_sync",
                "chat_id": "oc_test",
                "operator_id": "ou_admin",
                "action_tag": "button",
                "action_value": json.dumps(
                    {"action": "cancel_desktop_sync", "task_id": "task-a"}
                ),
            }
        )

        card = self.bridge.patch_card.call_args.args[1]
        self.assertEqual(card["header"]["text_tag_list"][0]["text"]["content"], "已取消")
        self.assertEqual(card["header"]["title"]["content"], "已取消从桌面接续")
        self.assertIn("当前 Task 保持不变", card["body"]["elements"][0]["content"])
        self.assertNotIn(
            "ou_admin",
            self.bridge.load_state().get("desktop_result_subscriptions", {}),
        )

    def test_authorized_user_usage_button_starts_live_refresh_with_visible_feedback(self):
        self.bridge.ALLOWED_USERS["ou_miller"] = {"*"}
        self.bridge.patch_card = mock.Mock(return_value=True)
        refresh_thread = mock.Mock()
        thread_factory = mock.Mock(return_value=refresh_thread)

        with mock.patch.object(self.bridge.threading, "Thread", thread_factory):
            self.bridge.handle_card_event(
                {
                    "event_id": "evt-refresh-usage",
                    "message_id": "om_status",
                    "chat_id": "oc_test",
                    "operator_id": "ou_miller",
                    "action_tag": "button",
                    "action_value": json.dumps({"action": "refresh_codex_usage"}),
                }
            )

        progress_card = self.bridge.patch_card.call_args.args[1]
        self.assertIn("正在刷新用量", progress_card["body"]["elements"][0]["content"])
        self.assertIs(
            thread_factory.call_args.kwargs["target"],
            self.bridge.run_registered_operation,
        )
        target, args, _kwargs = thread_factory.call_args.kwargs["args"]
        self.assertIs(target, self.bridge.refresh_codex_usage_card)
        self.assertEqual(args, ("om_status",))
        refresh_thread.start.assert_called_once_with()

    def test_task_card_filters_favorites_and_recent_use(self):
        favorites = self.bridge.build_task_card(
            self.tasks(),
            "task-a",
            "deepori",
            favorite_ids={"task-b"},
            task_scope="favorites",
        )
        recent = self.bridge.build_task_card(
            self.tasks(),
            "task-a",
            "deepori",
            recent_ids=["task-b", "task-a"],
            task_scope="recent",
        )

        favorite_selector = next(
            item
            for item in favorites["body"]["elements"]
            if item.get("name") == "task_selector"
        )
        recent_selector = next(
            item
            for item in recent["body"]["elements"]
            if item.get("name") == "task_selector"
        )
        self.assertEqual(
            [option["value"] for option in favorite_selector["options"]],
            ["task-b"],
        )
        self.assertEqual(
            [option["value"] for option in recent_selector["options"]],
            ["task-b", "task-a"],
        )
        scope_selector = next(
            item
            for item in recent["body"]["elements"]
            if item.get("name") == "task_scope_selector"
        )
        self.assertEqual(scope_selector["initial_option"], "recent")

    def test_record_task_exchange_is_private_per_user_and_task(self):
        self.bridge.record_task_exchange("ou_admin", "task-a", question="第一问")
        self.bridge.record_task_exchange("ou_admin", "task-a", answer="第一答")
        self.bridge.record_task_exchange("ou_other", "task-b", question="第二问")

        state = self.bridge.load_state()
        self.assertEqual(
            state["task_summaries"]["ou_admin"]["task-a"]["answer"],
            "第一答",
        )
        self.assertNotIn("task-b", state["task_summaries"]["ou_admin"])
        self.assertEqual(state["recent_task_ids"]["ou_admin"], ["task-a"])

    def test_archived_task_card_requires_selection_before_restore(self):
        initial = self.bridge.build_task_card(
            self.tasks(),
            None,
            "deepori",
            archived=True,
        )
        selected = self.bridge.build_task_card(
            self.tasks(),
            "task-a",
            "deepori",
            archived=True,
        )

        initial_buttons = [
            item["text"]["content"]
            for item in initial["body"]["elements"]
            if item.get("tag") == "button"
        ]
        selected_buttons = [
            item["text"]["content"]
            for item in selected["body"]["elements"]
            if item.get("tag") == "button"
        ]
        self.assertEqual(initial_buttons, ["刷新 Task 列表", "返回当前 Task"])
        self.assertEqual(
            selected_buttons,
            ["刷新 Task 列表", "恢复这个 Task", "返回当前 Task"],
        )
        restore = next(
            item
            for item in selected["body"]["elements"]
            if item.get("text", {}).get("content") == "恢复这个 Task"
        )
        self.assertEqual(
            restore["behaviors"][0]["value"],
            {"action": "restore_task", "task_id": "task-a"},
        )
        self.assertIn("confirm", restore)

    def test_new_task_menu_card_only_lists_authorized_desktop_projects(self):
        self.bridge.ALLOWED_USERS["ou_admin"] = {"deepori"}
        self.bridge.desktop_projects = lambda: [
            {"id": "project-1", "name": "deepori", "root": "/tmp/deepori"},
            {"id": "project-2", "name": "thesis", "root": "/tmp/thesis"},
        ]
        sent = []
        self.bridge.send_card = lambda user_id, card, kind: (
            sent.append((user_id, card, kind)) or True,
            "oc_test",
            "om_new_task_card",
        )

        self.bridge.handle_menu_event(
            {
                "event_id": "evt-new-task-menu",
                "event_key": "new_task",
                "operator_id": "ou_admin",
            }
        )

        self.assertEqual(len(sent), 1)
        selector = next(
            item
            for item in sent[0][1]["body"]["elements"]
            if item.get("name") == "new_task_project_selector"
        )
        self.assertEqual(
            [option["value"] for option in selector["options"]],
            ["deepori"],
        )
        self.assertTrue(
            any(
                item.get("text", {}).get("content") == "取消新建"
                for item in sent[0][1]["body"]["elements"]
            )
        )

    def test_new_task_card_project_selection_updates_creation_target(self):
        self.bridge.ALLOWED_USERS["ou_admin"] = {"deepori", "thesis"}
        self.bridge.desktop_projects = lambda: [
            {"id": "project-1", "name": "deepori", "root": "/tmp/deepori"},
            {"id": "project-2", "name": "thesis", "root": "/tmp/thesis"},
        ]
        original = self.bridge.build_new_task_card(
            ["deepori", "thesis"],
            "deepori",
        )
        self.bridge.update_card = mock.Mock(return_value=True)

        self.bridge.handle_card_event(
            {
                "event_id": "evt-new-task-project",
                "operator_id": "ou_admin",
                "chat_id": "oc_test",
                "action_tag": "select_static",
                "action_name": "new_task_project_selector",
                "option": "thesis",
                "token": "token-test",
                "card_content": json.dumps(original),
            }
        )

        updated = self.bridge.update_card.call_args.args[1]
        button = next(
            item
            for item in updated["body"]["elements"]
            if item.get("tag") == "button"
        )
        payload = button["behaviors"][0]["value"]
        self.assertEqual(payload, {"action": "new_task", "project": "thesis"})

    def test_new_task_project_is_inferred_from_persisted_card_context(self):
        self.bridge.ALLOWED_USERS["ou_admin"] = {"deepori", "Evolution"}
        self.bridge.desktop_projects = lambda: [
            {"id": "project-1", "name": "deepori", "root": "/tmp/deepori"},
            {"id": "project-2", "name": "Evolution", "root": "/tmp/evolution"},
        ]
        self.bridge.save_state(
            {
                "card_contexts": {
                    "om_new_task_card": {
                        "user_id": "ou_admin",
                        "type": "new_task",
                    }
                }
            }
        )
        self.bridge.update_card = mock.Mock(return_value=True)

        self.bridge.handle_card_event(
            {
                "event_id": "evt-new-task-project-without-card",
                "operator_id": "ou_admin",
                "chat_id": "oc_test",
                "message_id": "om_new_task_card",
                "action_tag": "select_static",
                "option": "Evolution",
                "token": "token-test",
            }
        )

        state = self.bridge.load_state()
        self.assertEqual(state["last_projects"]["ou_admin"], "Evolution")
        updated = self.bridge.update_card.call_args.args[1]
        self.assertEqual(
            updated["header"]["subtitle"]["content"],
            "当前项目：Evolution",
        )
        create = next(
            item
            for item in updated["body"]["elements"]
            if item.get("text", {}).get("content") == "在此项目新建"
        )
        self.assertEqual(
            create["behaviors"][0]["value"]["project"],
            "Evolution",
        )

    def test_new_task_button_prefers_latest_selected_project(self):
        self.bridge.ALLOWED_USERS["ou_admin"] = {"deepori", "Evolution"}
        self.bridge.desktop_projects = lambda: [
            {"id": "project-1", "name": "deepori", "root": "/tmp/deepori"},
            {"id": "project-2", "name": "Evolution", "root": "/tmp/evolution"},
        ]
        self.bridge.save_state({"last_projects": {"ou_admin": "Evolution"}})
        self.bridge.reply = mock.Mock(return_value=True)

        self.bridge.handle_card_event(
            {
                "event_id": "evt-new-task-stale-button",
                "operator_id": "ou_admin",
                "chat_id": "oc_test",
                "message_id": "om_new_task_card",
                "action_tag": "button",
                "action_value": json.dumps(
                    {"action": "new_task", "project": "deepori"}
                ),
            }
        )

        self.assertEqual(
            self.bridge.load_state()["pending_task_creations"]["ou_admin"],
            "Evolution",
        )
        self.assertIn("Evolution", self.bridge.reply.call_args.args[1])

    def test_cancel_new_task_button_clears_pending_creation(self):
        self.bridge.save_state(
            {"pending_task_creations": {"ou_admin": "Evolution"}}
        )
        self.bridge.update_card = mock.Mock(return_value=True)

        self.bridge.handle_card_event(
            {
                "event_id": "evt-cancel-new-task",
                "operator_id": "ou_admin",
                "chat_id": "oc_test",
                "message_id": "om_new_task_card",
                "token": "token-test",
                "action_tag": "button",
                "action_value": json.dumps({"action": "cancel_new_task"}),
            }
        )

        state = self.bridge.load_state()
        self.assertNotIn(
            "ou_admin",
            state.get("pending_task_creations", {}),
        )
        canceled = self.bridge.update_card.call_args.args[1]
        self.assertEqual(canceled["header"]["subtitle"]["content"], "已取消")
        self.assertIn(
            "不会再等待 Task 标题",
            canceled["body"]["elements"][0]["content"],
        )

    def test_new_task_card_confirmation_waits_for_title(self):
        self.bridge.ALLOWED_USERS["ou_admin"] = {"deepori"}
        self.bridge.desktop_projects = lambda: [
            {"id": "project-1", "name": "deepori", "root": "/tmp/deepori"},
        ]
        self.bridge.reply = mock.Mock(return_value=True)

        self.bridge.handle_card_event(
            {
                "event_id": "evt-new-task-confirm",
                "operator_id": "ou_admin",
                "chat_id": "oc_test",
                "message_id": "om_new_task_card",
                "action_tag": "button",
                "action_value": json.dumps(
                    {"action": "new_task", "project": "deepori"}
                ),
            }
        )

        self.assertEqual(
            self.bridge.load_state()["pending_task_creations"]["ou_admin"],
            "deepori",
        )
        self.assertIn("请发送 Task 标题", self.bridge.reply.call_args.args[1])

    def test_archive_task_menu_sends_confirmation_for_current_task(self):
        task = self.tasks()[0]
        self.bridge.selected_task = lambda user_id, state: task
        self.bridge.active_run_for_task = lambda task_id: None
        sent = []
        self.bridge.send_card = lambda user_id, card, kind: (
            sent.append((user_id, card, kind)) or True,
            "oc_test",
            "om_archive_task_card",
        )

        self.bridge.handle_menu_event(
            {
                "event_id": "evt-archive-task-menu",
                "event_key": "archive_task",
                "operator_id": "ou_admin",
            }
        )

        self.assertEqual(len(sent), 1)
        card = sent[0][1]
        self.assertEqual(card["header"]["title"]["content"], "Task：Home")
        self.assertEqual(card["header"]["subtitle"]["content"], "项目：deepori")
        self.assertEqual(
            [tag["text"]["content"] for tag in card["header"]["text_tag_list"]],
            ["当前 Task"],
        )
        buttons = [
            item for item in card["body"]["elements"]
            if item.get("tag") == "button"
        ]
        self.assertEqual(
            [button["text"]["content"] for button in buttons],
            ["归档这个 Task…", "取消，不归档"],
        )
        button = buttons[0]
        self.assertEqual(
            button["behaviors"][0]["value"],
            {"action": "archive_task", "task_id": "task-a"},
        )
        self.assertIn("confirm", button)
        self.assertEqual(
            buttons[1]["behaviors"][0]["value"],
            {"action": "cancel_archive", "task_id": "task-a"},
        )
        self.assertNotIn("confirm", buttons[1])

    def test_cancel_archive_keeps_current_task_selected(self):
        task = self.tasks()[0]
        self.bridge.save_state({"selected": {"ou_admin": "task-a"}})
        self.bridge.selected_task = lambda user_id, state: task
        self.bridge.archive_codex_task = mock.Mock()
        self.bridge.update_card = mock.Mock(return_value=True)

        self.bridge.handle_card_event(
            {
                "event_id": "evt-archive-cancel",
                "operator_id": "ou_admin",
                "chat_id": "oc_test",
                "message_id": "om_archive_card",
                "token": "token-test",
                "action_tag": "button",
                "action_value": json.dumps(
                    {"action": "cancel_archive", "task_id": "task-a"}
                ),
            }
        )

        self.bridge.archive_codex_task.assert_not_called()
        self.assertEqual(
            self.bridge.load_state()["selected"]["ou_admin"],
            "task-a",
        )
        canceled = self.bridge.update_card.call_args.args[1]
        self.assertIn("已取消归档", canceled["body"]["elements"][0]["content"])
        self.assertEqual(
            [tag["text"]["content"] for tag in canceled["header"]["text_tag_list"]],
            ["当前 Task", "已取消"],
        )

    def test_archive_callback_clears_selection_only_after_success(self):
        task = self.tasks()[0]
        self.bridge.save_state({"selected": {"ou_admin": "task-a"}})
        self.bridge.selected_task = lambda user_id, state: task
        self.bridge.active_run_for_task = lambda task_id: None
        self.bridge.archive_codex_task = mock.Mock()
        self.bridge.reply = mock.Mock(return_value=True)
        self.bridge.update_card = mock.Mock(return_value=True)
        self.bridge.patch_card = mock.Mock(return_value=True)

        self.bridge.handle_card_event(
            {
                "event_id": "evt-archive-confirm",
                "operator_id": "ou_admin",
                "chat_id": "oc_test",
                "message_id": "om_archive_card",
                "token": "token-test",
                "action_tag": "button",
                "action_value": json.dumps(
                    {"action": "archive_task", "task_id": "task-a"}
                ),
            }
        )

        self.bridge.archive_codex_task.assert_called_once_with("ou_admin", task)
        self.assertNotIn(
            "ou_admin",
            self.bridge.load_state().get("selected", {}),
        )
        completed = self.bridge.patch_card.call_args.args[1]
        self.assertEqual(
            [tag["text"]["content"] for tag in completed["header"]["text_tag_list"]],
            ["已归档"],
        )
        self.assertEqual(
            [
                item["text"]["content"]
                for item in completed["body"]["elements"]
                if item.get("tag") == "button"
            ],
            ["撤销归档", "切换到其他 Task", "新建 Task"],
        )

    def test_slow_archive_does_not_hold_global_state_lock(self):
        task = self.tasks()[0]
        self.bridge.save_state({"selected": {"ou_admin": "task-a"}})
        self.bridge.selected_task = lambda user_id, state: task
        self.bridge.active_run_for_task = lambda task_id: None
        self.bridge.reply = mock.Mock(return_value=True)
        self.bridge.update_card = mock.Mock(return_value=True)
        self.bridge.patch_card = mock.Mock(return_value=True)
        entered = threading.Event()
        release = threading.Event()

        def slow_archive(*args):
            entered.set()
            release.wait(1)

        self.bridge.archive_codex_task = slow_archive
        event = {
            "event_id": "evt-slow-archive",
            "operator_id": "ou_admin",
            "chat_id": "oc_test",
            "message_id": "om_archive_card",
            "token": "token-test",
            "action_tag": "button",
            "action_value": json.dumps(
                {"action": "archive_task", "task_id": "task-a"}
            ),
        }
        worker = threading.Thread(target=self.bridge.handle_card_event, args=(event,))
        worker.start()
        self.assertTrue(entered.wait(0.5))
        self.assertTrue(self.bridge._state_lock.acquire(timeout=0.2))
        self.bridge._state_lock.release()
        release.set()
        worker.join(1)

        self.assertFalse(worker.is_alive())

    def test_restore_callback_restores_and_selects_archived_task(self):
        task = self.tasks()[0]
        self.bridge.save_state({})
        self.bridge.archived_tasks = lambda user_id: [task]
        self.bridge.restore_codex_task = mock.Mock()
        self.bridge.reply = mock.Mock(return_value=True)
        self.bridge.update_card = mock.Mock(return_value=True)
        self.bridge.patch_card = mock.Mock(return_value=True)

        self.bridge.handle_card_event(
            {
                "event_id": "evt-restore-confirm",
                "operator_id": "ou_admin",
                "chat_id": "oc_test",
                "message_id": "om_archive_card",
                "token": "token-test",
                "action_tag": "button",
                "action_value": json.dumps(
                    {"action": "restore_task", "task_id": "task-a"}
                ),
            }
        )

        self.bridge.restore_codex_task.assert_called_once_with("ou_admin", task)
        state = self.bridge.load_state()
        self.assertEqual(state["selected"]["ou_admin"], "task-a")
        self.assertEqual(state["last_projects"]["ou_admin"], "deepori")
        restored = self.bridge.patch_card.call_args.args[1]
        self.assertEqual(
            [tag["text"]["content"] for tag in restored["header"]["text_tag_list"]],
            ["当前 Task", "已恢复"],
        )
        self.assertIn(
            "✅ 当前 Task 已恢复\n项目：deepori\nTask：Home",
            self.bridge.reply.call_args.args[1],
        )

    def test_restore_codex_task_uses_desktop_unarchive_protocol(self):
        task = self.tasks()[0]
        self.bridge.codex_app_server_requests = mock.Mock(return_value=[{}])

        self.bridge.restore_codex_task("ou_admin", task)

        self.bridge.codex_app_server_requests.assert_called_once_with(
            [("thread/unarchive", {"threadId": "task-a"})]
        )

    def test_show_archived_tasks_opens_restore_selector(self):
        self.bridge.save_state({})
        self.bridge.archived_tasks = lambda user_id: self.tasks()
        self.bridge.update_card = mock.Mock(return_value=True)

        self.bridge.handle_card_event(
            {
                "event_id": "evt-show-archived",
                "operator_id": "ou_admin",
                "chat_id": "oc_test",
                "message_id": "om_task_card",
                "token": "token-test",
                "action_tag": "button",
                "action_value": json.dumps({"action": "show_archived_tasks"}),
            }
        )

        card = self.bridge.update_card.call_args.args[1]
        selector_names = {
            item.get("name")
            for item in card["body"]["elements"]
            if item.get("tag") == "select_static"
        }
        self.assertEqual(
            selector_names,
            {"archived_project_selector", "archived_task_selector"},
        )

    def test_archived_task_selection_adds_restore_button(self):
        tasks = self.tasks()
        original = self.bridge.build_task_card(
            tasks,
            None,
            "deepori",
            archived=True,
        )
        self.bridge.archived_tasks = lambda user_id: tasks
        self.bridge.update_card = mock.Mock(return_value=True)

        self.bridge.handle_card_event(
            {
                "event_id": "evt-select-archived",
                "operator_id": "ou_admin",
                "chat_id": "oc_test",
                "action_tag": "select_static",
                "action_name": "archived_task_selector",
                "option": "task-a",
                "token": "token-test",
                "card_content": json.dumps(original),
            }
        )

        card = self.bridge.update_card.call_args.args[1]
        self.assertTrue(
            any(
                item.get("text", {}).get("content") == "恢复这个 Task"
                for item in card["body"]["elements"]
            )
        )

    def test_archive_callback_blocks_an_active_task(self):
        task = self.tasks()[0]
        self.bridge.selected_task = lambda user_id, state: task
        self.bridge.active_run_for_task = lambda task_id: {"run_id": "run-1"}
        self.bridge.archive_codex_task = mock.Mock()
        self.bridge.reply = mock.Mock(return_value=True)

        self.bridge.handle_card_event(
            {
                "event_id": "evt-archive-busy",
                "operator_id": "ou_admin",
                "chat_id": "oc_test",
                "message_id": "om_archive_card",
                "action_tag": "button",
                "action_value": json.dumps(
                    {"action": "archive_task", "task_id": "task-a"}
                ),
            }
        )

        self.bridge.archive_codex_task.assert_not_called()
        self.assertIn("正在运行", self.bridge.reply.call_args.args[1])

    def test_task_management_menus_ignore_unauthorized_users(self):
        self.bridge.send_card = mock.Mock(
            return_value=(True, "oc_test", "om_task_card")
        )

        for index, event_key in enumerate(
            ("current_task", "select_task", "new_task", "archive_task", "codex_usage")
        ):
            self.bridge.handle_menu_event(
                {
                    "event_id": f"evt-unauthorized-{index}",
                    "event_key": event_key,
                    "operator_id": "ou_unknown",
                }
            )

        self.bridge.send_card.assert_not_called()

    def test_create_task_uses_authorized_desktop_project_and_names_thread(self):
        self.bridge.ALLOWED_USERS["ou_admin"] = {"deepori"}
        self.bridge.desktop_projects = lambda: [
            {"id": "project-1", "name": "deepori", "root": "/tmp/deepori"}
        ]
        task_id = "019ff634-60a0-7c22-a011-111111111111"
        self.bridge.codex_app_server_requests = mock.Mock(
            return_value=[{"thread": {"id": task_id}}, {}]
        )

        task = self.bridge.create_codex_task("ou_admin", "deepori", " Ori Home ")

        self.assertEqual(
            task,
            {"id": task_id, "title": "Ori Home", "project": "deepori"},
        )
        self.bridge.codex_app_server_requests.assert_called_once()
        first_request = self.bridge.codex_app_server_requests.call_args.args[0]
        self.assertEqual(first_request[0][0], "thread/start")
        self.assertEqual(first_request[0][1]["cwd"], "/tmp/deepori")
        self.assertNotIn("projectId", first_request[0][1])
        second_request = first_request[1]
        self.assertEqual(
            second_request[0],
            "thread/name/set",
        )
        self.assertEqual(
            second_request[1]([{"thread": {"id": task_id}}]),
            {"threadId": task_id, "name": "Ori Home"},
        )

    def test_create_task_rejects_project_outside_user_scope(self):
        self.bridge.ALLOWED_USERS["ou_admin"] = {"deepori"}
        with self.assertRaisesRegex(RuntimeError, "没有.*权限"):
            self.bridge.create_codex_task("ou_admin", "thesis", "Paper")

    def test_completed_task_creation_announces_the_new_current_task(self):
        task = self.tasks()[0]
        self.bridge.create_codex_task = mock.Mock(return_value=task)
        self.bridge.reply = mock.Mock(return_value=True)

        self.bridge.complete_task_creation(
            "om_new_task",
            "ou_admin",
            "deepori",
            "Home",
        )

        self.assertEqual(
            self.bridge.load_state()["selected"]["ou_admin"],
            "task-a",
        )
        self.assertIn(
            "✅ 当前 Task 已新建\n项目：deepori\nTask：Home",
            self.bridge.reply.call_args.args[1],
        )

    def test_first_completed_turn_restores_requested_task_name_once(self):
        self.bridge.save_state(
            {
                "pending_task_names": {
                    "ou_admin": {
                        "task_id": "task-a",
                        "title": "飞书桥接验收-临时",
                    }
                }
            }
        )
        self.bridge.codex_app_server_requests = mock.Mock(return_value=[{}])

        restored = self.bridge.restore_pending_task_name("ou_admin", "task-a")

        self.assertTrue(restored)
        self.bridge.codex_app_server_requests.assert_called_once_with(
            [
                (
                    "thread/name/set",
                    {"threadId": "task-a", "name": "飞书桥接验收-临时"},
                )
            ]
        )
        self.assertNotIn(
            "ou_admin",
            self.bridge.load_state().get("pending_task_names", {}),
        )

    def test_project_selector_updates_same_card_and_persists_filter(self):
        tasks = self.tasks()
        original = self.bridge.build_task_card(tasks, "task-a")
        self.bridge.recent_tasks = lambda user_id: tasks
        self.bridge.update_card = mock.Mock(return_value=True)

        self.bridge.handle_card_event(
            {
                "event_id": "evt-project",
                "operator_id": "ou_admin",
                "chat_id": "oc_test",
                "action_tag": "select_static",
                "action_name": "project_selector",
                "option": "thesis",
                "token": "token-test",
                "card_content": json.dumps(original),
            }
        )

        state = self.bridge.load_state()
        self.assertEqual(state["last_projects"]["ou_admin"], "thesis")
        updated = self.bridge.update_card.call_args.args[1]
        selector = next(
            item
            for item in updated["body"]["elements"]
            if item.get("name") == "task_selector"
        )
        self.assertEqual([option["value"] for option in selector["options"]], ["task-c"])

    def test_project_selector_is_inferred_when_feishu_omits_action_name(self):
        tasks = self.tasks()
        original = self.bridge.build_task_card(tasks, "task-a")
        self.bridge.recent_tasks = lambda user_id: tasks
        self.bridge.update_card = mock.Mock(return_value=True)

        self.bridge.handle_card_event(
            {
                "event_id": "evt-project-without-name",
                "operator_id": "ou_admin",
                "chat_id": "oc_test",
                "action_tag": "select_static",
                "option": "thesis",
                "token": "token-test",
                "card_content": json.dumps(original),
            }
        )

        state = self.bridge.load_state()
        self.assertEqual(state["last_projects"]["ou_admin"], "thesis")
        updated = self.bridge.update_card.call_args.args[1]
        selector = next(
            item
            for item in updated["body"]["elements"]
            if item.get("name") == "task_selector"
        )
        self.assertEqual([option["value"] for option in selector["options"]], ["task-c"])

    def test_task_selector_marks_the_new_current_task(self):
        tasks = self.tasks()
        original = self.bridge.build_task_card(tasks, "task-a", "deepori")
        self.bridge.recent_tasks = lambda user_id: tasks
        self.bridge.update_card = mock.Mock(return_value=True)

        self.bridge.handle_card_event(
            {
                "event_id": "evt-task",
                "operator_id": "ou_admin",
                "chat_id": "oc_test",
                "action_tag": "select_static",
                "action_name": "task_selector",
                "option": "task-b",
                "token": "token-test",
                "card_content": json.dumps(original),
            }
        )

        state = self.bridge.load_state()
        self.assertEqual(state["selected"]["ou_admin"], "task-b")
        updated = self.bridge.update_card.call_args.args[1]
        self.assertEqual(updated["header"]["title"]["content"], "Task：Site")
        self.assertEqual(updated["header"]["subtitle"]["content"], "项目：deepori")
        self.assertIn("当前 Task 已切换", updated["body"]["elements"][0]["content"])

    def test_cancel_task_switch_keeps_current_task_and_restores_its_project(self):
        tasks = self.tasks()
        task = tasks[0]
        self.bridge.recent_tasks = lambda user_id: tasks
        self.bridge.task_by_id = lambda task_id, user_id: next(
            (candidate for candidate in tasks if candidate["id"] == task_id),
            None,
        )
        self.bridge.update_card = mock.Mock(return_value=True)
        state = {
            "selected": {"ou_admin": task["id"]},
            "last_projects": {"ou_admin": "thesis"},
            "task_queries": {"ou_admin": "paper"},
        }
        self.bridge.remember_card_context(
            state,
            "ou_admin",
            "om_switch",
            self.bridge.build_task_card(tasks, task["id"], "thesis"),
        )

        self.bridge.handle_card_event(
            {
                "event_id": "evt-cancel-switch",
                "operator_id": "ou_admin",
                "chat_id": "oc_test",
                "message_id": "om_switch",
                "token": "token-test",
                "action_tag": "button",
                "action_value": json.dumps(
                    {"action": "cancel_task_switch", "task_id": task["id"]}
                ),
            }
        )

        saved = self.bridge.load_state()
        self.assertEqual(saved["selected"]["ou_admin"], task["id"])
        self.assertEqual(saved["last_projects"]["ou_admin"], task["project"])
        self.assertNotIn("ou_admin", saved.get("task_queries", {}))
        self.assertNotIn("om_switch", saved.get("card_contexts", {}))
        card = self.bridge.update_card.call_args.args[1]
        self.assertIn("已取消切换", card["body"]["elements"][0]["content"])
        self.assertEqual(card["header"]["title"]["content"], "Task：Home")

    def test_cancel_desktop_task_switch_returns_to_sync_confirmation(self):
        tasks = self.tasks()
        task = tasks[0]
        self.bridge.recent_tasks = lambda user_id: tasks
        self.bridge.task_by_id = lambda task_id, user_id: next(
            (candidate for candidate in tasks if candidate["id"] == task_id),
            None,
        )
        self.bridge.rollout_path_for_task = lambda task_id: None
        self.bridge.update_card = mock.Mock(return_value=True)
        state = {"selected": {"ou_admin": task["id"]}}
        self.bridge.remember_card_context(
            state,
            "ou_admin",
            "om_sync_switch",
            self.bridge.build_task_card(tasks, task["id"], task["project"]),
            "desktop_sync_selection",
        )

        self.bridge.handle_card_event(
            {
                "event_id": "evt-cancel-sync-switch",
                "operator_id": "ou_admin",
                "chat_id": "oc_test",
                "message_id": "om_sync_switch",
                "token": "token-test",
                "action_tag": "button",
                "action_value": json.dumps(
                    {"action": "cancel_task_switch", "task_id": task["id"]}
                ),
            }
        )

        card = self.bridge.update_card.call_args.args[1]
        buttons = {
            element.get("text", {}).get("content"): element
            for element in card["body"]["elements"]
            if element.get("tag") == "button"
        }
        self.assertIn("接续当前 Task", buttons)
        self.assertEqual(
            self.bridge.load_state()["card_contexts"]["om_sync_switch"]["type"],
            "desktop_sync_confirmation",
        )

    def test_old_task_list_cannot_override_a_new_project_selection(self):
        tasks = self.tasks()
        old_card = self.bridge.build_task_card(tasks, "task-a", "deepori")
        new_card = self.bridge.build_task_card(tasks, "task-c", "thesis")
        self.bridge.recent_tasks = lambda user_id: tasks
        self.bridge.task_by_id = lambda task_id, user_id: next(
            (task for task in tasks if task["id"] == task_id),
            None,
        )
        self.bridge.update_card = mock.Mock(return_value=True)
        state = {
            "selected": {"ou_admin": "task-c"},
            "last_projects": {"ou_admin": "thesis"},
        }
        self.bridge.remember_card_context(
            state,
            "ou_admin",
            "om_task_card",
            new_card,
        )

        self.bridge.handle_card_event(
            {
                "event_id": "evt-old-project-task",
                "operator_id": "ou_admin",
                "chat_id": "oc_test",
                "message_id": "om_task_card",
                "action_tag": "select_static",
                "action_name": "task_selector",
                "option": "task-b",
                "token": "token-test",
                "card_content": json.dumps(old_card),
            }
        )

        saved = self.bridge.load_state()
        self.assertEqual(saved["selected"]["ou_admin"], "task-c")
        self.assertEqual(saved["last_projects"]["ou_admin"], "thesis")
        updated = self.bridge.update_card.call_args.args[1]
        self.assertIn("项目已经切换", updated["body"]["elements"][0]["content"])
        selector = next(
            element
            for element in updated["body"]["elements"]
            if element.get("name") == "task_selector"
        )
        self.assertEqual([option["value"] for option in selector["options"]], ["task-c"])

    def test_identity_refresh_scheduler_coalesces_latest_state_per_user(self):
        first, second = self.tasks()[:2]

        self.bridge.schedule_user_task_identity_refresh("ou_admin", "第一次", first)
        self.bridge.schedule_user_task_identity_refresh("ou_admin", "第二次", second)

        pending = self.bridge._identity_refresh_pending["ou_admin"]
        self.assertEqual(pending[0], "第二次")
        self.assertEqual(pending[1], second)

    def test_task_scope_selector_switches_to_recent_use(self):
        tasks = self.tasks()
        original = self.bridge.build_task_card(tasks, "task-a", "deepori")
        self.bridge.recent_tasks = lambda user_id: tasks
        self.bridge.task_by_id = lambda task_id, user_id: next(
            (task for task in tasks if task["id"] == task_id),
            None,
        )
        self.bridge.save_state(
            {
                "selected": {"ou_admin": "task-a"},
                "recent_task_ids": {"ou_admin": ["task-b", "task-a"]},
            }
        )
        self.bridge.update_card = mock.Mock(return_value=True)

        self.bridge.handle_card_event(
            {
                "event_id": "evt-scope",
                "operator_id": "ou_admin",
                "chat_id": "oc_test",
                "action_tag": "select_static",
                "action_name": "task_scope_selector",
                "option": "recent",
                "token": "token-test",
                "card_content": json.dumps(original),
            }
        )

        self.assertEqual(
            self.bridge.load_state()["task_scopes"]["ou_admin"],
            "recent",
        )
        card = self.bridge.update_card.call_args.args[1]
        selector = next(
            item
            for item in card["body"]["elements"]
            if item.get("name") == "task_selector"
        )
        self.assertEqual(
            [option["value"] for option in selector["options"]],
            ["task-b", "task-a"],
        )

    def test_favorite_button_toggles_current_task(self):
        task = self.tasks()[0]
        self.bridge.recent_tasks = lambda user_id: self.tasks()
        self.bridge.selected_task = lambda user_id, state: task
        self.bridge.update_card = mock.Mock(return_value=True)
        self.bridge.schedule_user_task_identity_refresh = mock.Mock()

        self.bridge.handle_card_event(
            {
                "event_id": "evt-favorite",
                "operator_id": "ou_admin",
                "chat_id": "oc_test",
                "message_id": "om_card",
                "token": "token-test",
                "action_tag": "button",
                "action_value": json.dumps(
                    {"action": "toggle_task_favorite", "task_id": "task-a"}
                ),
            }
        )

        self.assertEqual(
            self.bridge.load_state()["favorite_task_ids"]["ou_admin"],
            ["task-a"],
        )
        card = self.bridge.update_card.call_args.args[1]
        self.assertIn(
            "已收藏",
            [tag["text"]["content"] for tag in card["header"]["text_tag_list"]],
        )

    def test_file_and_audio_are_native_desktop_inputs(self):
        with tempfile.TemporaryDirectory() as directory:
            document = Path(directory) / "report.pdf"
            audio = Path(directory) / "note.m4a"
            document.write_bytes(b"pdf")
            audio.write_bytes(b"audio")
            attachments = [
                {"path": str(document), "label": "report.pdf", "kind": "file"},
                {"path": str(audio), "label": "note.m4a", "kind": "audio"},
            ]

            items = self.bridge.codex_turn_input("分析", [], attachments)
            context = self.bridge.codex_attachments(attachments)

        self.assertEqual(
            items[1],
            {"type": "mention", "name": "report.pdf", "path": str(document.resolve())},
        )
        self.assertEqual(items[2], {"type": "localAudio", "path": str(audio.resolve())})
        self.assertEqual(context[0]["fsPath"], str(document.resolve()))

    def test_downloaded_file_is_confined_and_normalized(self):
        root = Path(self.temporary.name)
        downloaded = root / "downloaded"
        downloaded.write_bytes(b"content")
        attachment, error = self.bridge.downloaded_file_path(
            json.dumps({"ok": True, "data": {"saved_path": str(downloaded)}}),
            root,
            1,
            "报告.pdf",
            "file",
        )

        self.assertEqual(error, "")
        self.assertEqual(attachment["kind"], "file")
        self.assertTrue(Path(attachment["path"]).is_file())
        self.assertEqual(Path(attachment["path"]).suffix, ".pdf")

    def test_file_resource_is_downloaded_as_bot_without_forcing_extension_loss(self):
        root = Path(self.temporary.name)

        def complete(command, **kwargs):
            downloaded = root / "原始报告.pdf"
            downloaded.write_bytes(b"content")
            return subprocess.CompletedProcess(
                command,
                0,
                json.dumps({"ok": True, "data": {"saved_path": str(downloaded)}}),
                "",
            )

        with mock.patch.object(self.bridge.subprocess, "run", side_effect=complete) as run:
            attachment, error = self.bridge.download_input_file(
                "om_test",
                "file_v3_test",
                root,
                1,
                "原始报告.pdf",
                "file",
            )

        self.assertEqual(error, "")
        command = run.call_args.args[0]
        self.assertNotIn("--output", command)
        self.assertEqual(command[command.index("--file-key") + 1], "file_v3_test")
        self.assertEqual(command[command.index("--as") + 1], "bot")
        self.assertEqual(attachment["kind"], "file")

    def test_catalog_error_before_acceptance_replies_and_after_acceptance_deduplicates(self):
        b = self.bridge
        b.reply = mock.Mock(return_value=True)
        b.reply_card_message = mock.Mock(return_value=(True, "om_progress"))
        b.start_tracked_thread = mock.Mock()
        b.selected_task = mock.Mock(side_effect=sqlite3.OperationalError("unavailable"))
        event = dict(chat_id="oc_test", chat_type="p2p", sender_id="ou_admin",
                     sender_type="user", message_type="text", message_id="om_first", content="test")
        b.handle_message_event(event)
        self.assertIn("未提交", b.reply.call_args.args[1])
        b.start_tracked_thread.assert_not_called()
        b.selected_task = mock.Mock(return_value=self.tasks()[0])
        b.update_current_status_card = mock.Mock(side_effect=sqlite3.OperationalError("unavailable"))
        event["message_id"] = "om_second"
        b.handle_message_event(event)
        b.handle_message_event(event)
        b.start_tracked_thread.assert_called_once()
        self.assertTrue(b.processed_event_seen(b.load_state(), "om_second"))

    def test_message_handler_returns_while_task_runs(self):
        gate = threading.Event()
        self.bridge.selected_task = lambda user_id, state: self.tasks()[0]
        self.bridge.task_by_id = lambda task_id, user_id: self.tasks()[0]
        self.bridge.reply_card_message = lambda *args, **kwargs: (True, "om_progress")
        self.bridge.patch_card = lambda *args, **kwargs: True
        self.bridge.reply = lambda *args, **kwargs: True
        self.bridge.reply_or_queue = lambda *args, **kwargs: True

        def run(*args, **kwargs):
            gate.wait(2)
            return True, "完成", []

        self.bridge.run_codex = run
        started = time.monotonic()
        self.bridge.handle_message_event(
            {
                "chat_id": "oc_test",
                "chat_type": "p2p",
                "sender_id": "ou_admin",
                "sender_type": "user",
                "message_id": "om_test",
                "message_type": "text",
                "content": "继续",
            }
        )
        elapsed = time.monotonic() - started

        self.assertLess(elapsed, 0.5)
        self.assertIsNotNone(self.bridge.active_run_for_task("task-a"))
        gate.set()
        for _ in range(200):
            if self.bridge.active_run_for_task("task-a") is None:
                break
            time.sleep(0.01)
        self.assertIsNone(self.bridge.active_run_for_task("task-a"))

    def test_completed_result_becomes_current_before_its_reply_is_sent(self):
        task_a, task_b = self.tasks()[:2]
        self.bridge.ALLOWED_CHAT_IDS = {"oc_test"}
        state = self.bridge.load_state()
        state.setdefault("selected", {})["ou_admin"] = task_b["id"]
        self.bridge.save_state(state)
        run = self.bridge.new_run(
            "ou_admin",
            "oc_test",
            "om_task_a",
            task_a,
            [],
            [],
        )
        observed = {}
        self.bridge.task_by_id = lambda task_id, user_id: (
            task_a if task_id == task_a["id"] else task_b
        )
        audio = Path(self.temporary.name) / "result.opus"
        audio.write_bytes(b"OggS\x00OpusHead\x01")
        self.bridge.task_working_directory = lambda task_id: self.temporary.name
        self.bridge.run_codex = lambda *args, **kwargs: (
            True,
            f"A 的最终结果 [语音](<{audio}>)",
            [],
        )
        self.bridge.restore_pending_task_name = lambda *args: False
        self.bridge.set_run_progress = mock.Mock()
        self.bridge.schedule_user_task_identity_refresh = mock.Mock()
        self.bridge.update_current_status_card = lambda *args, **kwargs: True
        self.bridge.start_next_queued_input = lambda *args: None
        self.bridge.remove_active_run = lambda *args: None
        self.bridge.deliver_result_resources = mock.Mock(return_value=(0, 0, 0))

        def deliver(message_id, content, kind):
            observed["selected"] = self.bridge.load_state()["selected"]["ou_admin"]
            observed["content"] = content
            return True

        self.bridge.reply_or_queue = deliver
        self.bridge.process_message_run(run, "执行 A", [], [], "", "text")

        self.assertEqual(observed["selected"], task_a["id"])
        self.assertTrue(observed["content"].startswith("🟢 当前 Task\n"))
        self.assertIn("Task：Home", observed["content"])
        self.bridge.deliver_result_resources.assert_called_once_with(
            "om_task_a",
            [],
            [str(audio.resolve())],
            [],
            notify_failures=True,
        )
        self.bridge.schedule_user_task_identity_refresh.assert_called_once_with(
            "ou_admin",
            "当前 Task 已跟随最新结果",
            task_a,
        )

    def test_latest_completed_result_wins_across_parallel_tasks(self):
        task_a, task_b = self.tasks()[:2]
        state = self.bridge.load_state()
        state.setdefault("selected", {})["ou_admin"] = task_b["id"]
        self.bridge.save_state(state)
        self.bridge.task_by_id = lambda task_id, user_id: next(
            task for task in (task_a, task_b) if task["id"] == task_id
        )

        self.assertTrue(self.bridge.follow_result_task("ou_admin", task_a))
        self.assertTrue(self.bridge.follow_result_task("ou_admin", task_b))
        self.assertEqual(
            self.bridge.load_state()["selected"]["ou_admin"],
            task_b["id"],
        )

    def test_busy_task_queues_message_and_runs_it_next(self):
        gate = threading.Event()
        calls = []
        cards = []
        card_ids = iter(("om_progress_1", "om_progress_2"))
        self.bridge.selected_task = lambda user_id, state: self.tasks()[0]
        self.bridge.task_by_id = lambda task_id, user_id: self.tasks()[0]
        self.bridge.reply_card_message = lambda message_id, card, kind: (
            cards.append(card) or True,
            next(card_ids),
        )
        self.bridge.patch_card = lambda *args, **kwargs: True
        self.bridge.reply = lambda *args, **kwargs: True
        self.bridge.reply_or_queue = lambda *args, **kwargs: True

        def refresh_status(*args, **kwargs):
            if kwargs.get("task") is not None:
                raise RuntimeError("status unavailable")
            return True

        self.bridge.update_current_status_card = mock.Mock(side_effect=refresh_status)

        def run(task_id, prompt, **kwargs):
            calls.append(prompt)
            if len(calls) == 1:
                gate.wait(2)
            return True, f"完成：{prompt}", []

        self.bridge.run_codex = run
        base_event = {
            "chat_id": "oc_test",
            "chat_type": "p2p",
            "sender_id": "ou_admin",
            "sender_type": "user",
            "message_type": "text",
        }
        self.bridge.handle_message_event(
            {**base_event, "message_id": "om_first", "content": "第一条"}
        )
        self.bridge.handle_message_event(
            {**base_event, "message_id": "om_second", "content": "第二条"}
        )

        state = self.bridge.load_state()
        self.assertEqual(len(state["pending_inputs"]), 1)
        self.assertEqual(calls, ["第一条"])
        self.assertEqual(
            [tag["text"]["content"] for tag in cards[1]["header"]["text_tag_list"]],
            ["当前 Task", "已排队"],
        )
        gate.set()
        for _ in range(200):
            if calls == ["第一条", "第二条"] and not self.bridge.active_run_for_task("task-a"):
                break
            time.sleep(0.01)

        self.assertEqual(calls, ["第一条", "第二条"])
        self.assertEqual(self.bridge.load_state().get("pending_inputs"), [])
        self.assertGreaterEqual(self.bridge.update_current_status_card.call_count, 2)

    def test_new_input_cannot_bypass_a_pending_input_for_the_same_task(self):
        first, other = self.tasks()[:2]
        self.bridge.save_state({"pending_inputs": [
            {"task": first, "ready": True, "available_at": time.time() + 15}
        ]})
        new = self.bridge.new_run("ou_admin", "oc_test", "om_new", first, [], [])
        independent = self.bridge.new_run("ou_admin", "oc_test", "om_other", other, [], [])

        self.assertFalse(self.bridge.claim_active_run(new))
        self.assertEqual(new["queue_reason"], "same_task")
        self.assertTrue(self.bridge.claim_active_run(independent))

    def test_only_the_first_queued_input_per_task_can_be_started(self):
        first, other = self.tasks()[:2]
        base = {"user_id": "ou_admin", "chat_id": "oc_test", "task": first}
        self.bridge.save_state({"pending_inputs": [
            {**base, "queue_id": "head", "source_message_id": "om_first", "ready": False},
            {**base, "queue_id": "tail", "source_message_id": "om_second", "ready": True},
            {**base, "queue_id": "other", "source_message_id": "om_other", "task": other},
        ]})
        self.bridge.start_claimed_run = mock.Mock()
        self.bridge.MAX_CONCURRENT_RUNS = 2

        self.assertFalse(self.bridge.start_next_queued_input(first["id"], now=100))
        self.bridge.update_pending_input("head", ready=True, available_at=115)
        self.assertFalse(self.bridge.start_next_queued_input(first["id"], now=114))
        self.assertTrue(self.bridge.start_next_queued_input(other["id"], now=114))
        self.assertTrue(self.bridge.start_next_queued_input(first["id"], now=115))
        started = [call.args[0]["source_message_id"]
                   for call in self.bridge.start_claimed_run.call_args_list]
        self.assertEqual(started, ["om_other", "om_first"])
        self.assertEqual([q["queue_id"] for q in self.bridge.load_state()["pending_inputs"]], ["tail"])

    def test_queued_message_can_be_canceled_from_its_card(self):
        entry = {
            "queue_id": "queue-1",
            "user_id": "ou_admin",
            "chat_id": "oc_test",
            "source_message_id": "om_source",
            "task": self.tasks()[0],
            "content": "稍后执行",
            "image_keys": [],
            "file_keys": [],
            "raw_content": '{"text":"稍后执行"}',
            "message_type": "text",
            "created_at": time.time(),
            "available_at": 0,
            "ready": True,
            "progress_message_id": "om_queue_card",
        }
        self.assertTrue(self.bridge.enqueue_pending_input(entry)[0])
        patched = []
        self.bridge.patch_card = lambda message_id, card: patched.append(card) or True

        self.bridge.handle_card_event(
            {
                "type": "card.action.trigger",
                "event_id": "evt-cancel-queue",
                "operator_id": "ou_admin",
                "chat_id": "oc_test",
                "message_id": "om_queue_card",
                "action_tag": "button",
                "action_value": json.dumps(
                    {"action": "cancel_queued_input", "queue_id": "queue-1"}
                ),
            }
        )

        self.assertEqual(self.bridge.load_state().get("pending_inputs"), [])
        self.assertEqual(
            [tag["text"]["content"] for tag in patched[0]["header"]["text_tag_list"]],
            ["当前 Task", "已取消"],
        )

    def test_desktop_busy_response_converts_direct_message_to_queue(self):
        self.bridge.selected_task = lambda user_id, state: self.tasks()[0]
        self.bridge.reply_card_message = lambda *args, **kwargs: (True, "om_progress")
        patched = []
        self.bridge.patch_card = lambda message_id, card: patched.append(card) or True
        self.bridge.reply = lambda *args, **kwargs: True
        self.bridge.reply_or_queue = lambda *args, **kwargs: True
        self.bridge.run_codex = lambda *args, **kwargs: (
            False,
            "当前 task 正在运行，请稍后重试。",
            [],
        )

        self.bridge.handle_message_event(
            {
                "chat_id": "oc_test",
                "chat_type": "p2p",
                "sender_id": "ou_admin",
                "sender_type": "user",
                "message_type": "text",
                "message_id": "om_busy",
                "content": "排队执行",
            }
        )
        for _ in range(100):
            if self.bridge.load_state().get("pending_inputs"):
                break
            time.sleep(0.01)
        for _ in range(100):
            if not self.bridge.active_run_for_task("task-a"):
                break
            time.sleep(0.01)

        queued = self.bridge.load_state()["pending_inputs"]
        self.assertIsNone(self.bridge.active_run_for_task("task-a"))
        self.assertEqual(len(queued), 1)
        self.assertEqual(queued[0]["content"], "排队执行")
        self.assertEqual(
            [tag["text"]["content"] for tag in patched[-1]["header"]["text_tag_list"]],
            ["当前 Task", "已排队"],
        )

    def test_desktop_unavailable_message_waits_for_user_choice(self):
        self.bridge.selected_task = lambda user_id, state: self.tasks()[0]
        self.bridge.reply_card_message = lambda *args, **kwargs: (True, "om_progress")
        patched = []
        self.bridge.patch_card = lambda message_id, card: patched.append(card) or True
        self.bridge.reply = lambda *args, **kwargs: True
        self.bridge.reply_or_queue = mock.Mock(return_value=True)

        def unavailable(*args, **kwargs):
            raise self.bridge.DesktopUnavailableError("no-client-found")

        self.bridge.run_codex = unavailable
        self.bridge.handle_message_event(
            {
                "chat_id": "oc_test",
                "chat_type": "p2p",
                "sender_id": "ou_admin",
                "sender_type": "user",
                "message_type": "text",
                "message_id": "om_desktop_unavailable",
                "content": "等待 Desktop",
            }
        )
        for _ in range(100):
            if not self.bridge.active_run_for_task("task-a"):
                break
            time.sleep(0.01)

        pending = self.bridge.load_state().get("pending_cli_fallbacks", {})
        self.assertEqual(len(pending), 1)
        self.assertEqual(next(iter(pending.values()))["content"], "等待 Desktop")
        self.assertEqual(
            [tag["text"]["content"] for tag in patched[-1]["header"]["text_tag_list"]],
            ["当前 Task", "等待选择"],
        )
        self.assertIn(
            "Codex Desktop 当前没有打开或接管这个 Task",
            patched[-1]["body"]["elements"][0]["content"],
        )
        self.bridge.reply_or_queue.assert_not_called()

    def test_progress_card_patch_moves_transient_failure_to_background(self):
        failure = subprocess.CompletedProcess(
            ["lark-cli"],
            4,
            json.dumps(
                {
                    "ok": False,
                    "error": {"type": "network", "subtype": "temporary"},
                }
            ),
            "",
        )
        success = subprocess.CompletedProcess(
            ["lark-cli"], 0, json.dumps({"ok": True}), ""
        )
        with mock.patch.object(
            self.bridge.subprocess,
            "run",
            side_effect=(failure, failure),
        ) as first_run:
            patched = self.bridge.patch_card(
                "om_progress",
                self.bridge.build_task_card(self.tasks(), "task-a", "deepori"),
            )

        self.assertFalse(patched)
        self.assertEqual(first_run.call_count, 2)
        pending = self.bridge.load_state()["pending_replies"]
        self.assertEqual(len(pending), 1)
        with mock.patch.object(
            self.bridge.subprocess,
            "run",
            return_value=success,
        ) as background_run:
            self.assertTrue(
                self.bridge.retry_pending_replies(
                    now=float(pending[0]["next_attempt_at"]),
                )
            )

        background_run.assert_called_once()
        self.assertEqual(self.bridge.load_state()["pending_replies"], [])

    def test_stop_button_uses_confirmed_desktop_interrupt_protocol(self):
        run = {
            "run_id": "run-1",
            "user_id": "ou_admin",
            "chat_id": "oc_test",
            "source_message_id": "om_source",
            "task": self.tasks()[0],
            "turn_id": "turn-1",
            "status": "运行中",
            "outcome": "running",
            "started_at": time.time(),
            "attachment_count": 0,
            "cancel_event": threading.Event(),
            "cancel_confirmed": threading.Event(),
            "ipc_connection": object(),
            "ipc_send_lock": threading.Lock(),
            "ipc_pending_lock": threading.RLock(),
            "ipc_pending": {},
        }
        self.bridge.register_active_run(run)
        self.bridge.patch_card = lambda *args, **kwargs: True
        called = []

        def interrupt(run):
            called.append((run["task"]["id"], run["turn_id"]))
            return True

        self.bridge.interrupt_desktop_turn = interrupt
        self.bridge.handle_card_event(
            {
                "type": "card.action.trigger",
                "event_id": "evt-stop",
                "operator_id": "ou_admin",
                "chat_id": "oc_test",
                "action_tag": "button",
                "action_value": json.dumps({"action": "stop_run", "run_id": "run-1"}),
            }
        )
        for _ in range(100):
            if called:
                break
            time.sleep(0.01)

        self.assertTrue(run["cancel_event"].is_set())
        self.assertTrue(run["cancel_confirmed"].is_set())
        self.assertEqual(called, [("task-a", "turn-1")])

    def test_stop_button_is_secondary_and_requires_confirmation(self):
        card = self.bridge.build_run_card(
            {
                "run_id": "run-1",
                "task": self.tasks()[0],
                "status": "运行中",
                "outcome": "running",
                "started_at": time.time(),
                "attachment_count": 0,
            }
        )
        button = next(
            item for item in card["body"]["elements"] if item.get("tag") == "button"
        )

        self.assertEqual(button["text"]["content"], "停止运行…")
        self.assertEqual(button["type"], "default")
        self.assertNotIn("width", button)
        self.assertIn("confirm", button)
        self.assertEqual(button["confirm"]["title"]["content"], "确认停止当前运行？")

    def test_desktop_unavailable_card_requires_explicit_cli_choice(self):
        card = self.bridge.build_run_card(
            {
                "run_id": "run-1",
                "fallback_id": "fallback-1",
                "task": self.tasks()[0],
                "status": "等待你选择执行方式",
                "outcome": "desktop_unavailable",
                "started_at": time.time(),
                "attachment_count": 0,
            }
        )
        buttons = {
            item["text"]["content"]: item
            for item in card["body"]["elements"]
            if item.get("tag") == "button"
        }

        self.assertEqual(
            list(buttons),
            ["重试 Desktop", "使用备用 CLI…", "取消本条消息"],
        )
        self.assertEqual(
            buttons["重试 Desktop"]["behaviors"][0]["value"]["action"],
            "retry_desktop",
        )
        self.assertIn("confirm", buttons["使用备用 CLI…"])

    def test_retry_desktop_immediately_disables_the_retry_button(self):
        task = self.tasks()[0]
        self.bridge.save_state(
            {
                "pending_cli_fallbacks": {
                    "fallback-1": {
                        "fallback_id": "fallback-1",
                        "user_id": "ou_admin",
                        "chat_id": "oc_test",
                        "source_message_id": "om_source",
                        "progress_message_id": "om_progress",
                        "task": task,
                        "content": "继续处理",
                        "image_keys": [],
                        "file_keys": [],
                        "raw_content": "继续处理",
                        "message_type": "text",
                        "reason": "no-client-found",
                        "created_at": time.time(),
                    }
                }
            }
        )
        self.bridge.task_by_id = lambda task_id, user_id: task
        self.bridge.patch_card = mock.Mock(return_value=True)
        self.bridge.update_current_status_card = mock.Mock()
        worker = mock.Mock()

        with mock.patch.object(
            self.bridge.threading,
            "Thread",
            return_value=worker,
        ):
            self.bridge.handle_card_event(
                {
                    "type": "card.action.trigger",
                    "event_id": "evt-retry-desktop",
                    "operator_id": "ou_admin",
                    "chat_id": "oc_test",
                    "message_id": "om_progress",
                    "action_tag": "button",
                    "action_value": json.dumps(
                        {
                            "action": "retry_desktop",
                            "fallback_id": "fallback-1",
                        }
                    ),
                }
            )

        run = next(iter(self.bridge._active_runs.values()))
        self.assertEqual(run["outcome"], "desktop_retrying")
        card = self.bridge.patch_card.call_args.args[1]
        retry_button = next(
            item
            for item in card["body"]["elements"]
            if item.get("tag") == "button"
        )
        self.assertEqual(retry_button["text"]["content"], "正在重试 Desktop…")
        self.assertTrue(retry_button["disabled"])
        self.assertNotIn("behaviors", retry_button)
        worker.start.assert_called_once()
        self.bridge.remove_active_run(str(run["run_id"]))

    def test_retry_desktop_becomes_running_after_desktop_accepts(self):
        run = self.bridge.new_run(
            "ou_admin",
            "oc_test",
            "om_source",
            self.tasks()[0],
            [],
            [],
            "om_progress",
        )
        run["outcome"] = "desktop_retrying"
        self.bridge.patch_card = mock.Mock(return_value=True)

        self.bridge.message_run_started(run, "Codex Desktop 已接收，正在运行")

        self.assertEqual(run["outcome"], "running")
        card = self.bridge.patch_card.call_args.args[1]
        button = next(
            item
            for item in card["body"]["elements"]
            if item.get("tag") == "button"
        )
        self.assertEqual(button["text"]["content"], "停止运行…")

    def test_cli_fallback_button_starts_only_after_explicit_confirmation(self):
        task = self.tasks()[0]
        self.bridge.save_state(
            {
                "pending_cli_fallbacks": {
                    "fallback-1": {
                        "fallback_id": "fallback-1",
                        "user_id": "ou_admin",
                        "chat_id": "oc_test",
                        "source_message_id": "om_source",
                        "progress_message_id": "om_progress",
                        "task": task,
                        "content": "继续处理",
                        "image_keys": [],
                        "file_keys": [],
                        "raw_content": "继续处理",
                        "message_type": "text",
                        "reason": "no-client-found",
                        "created_at": time.time(),
                    }
                }
            }
        )
        self.bridge.task_by_id = lambda task_id, user_id: task
        started = []
        self.bridge.start_claimed_run = lambda run, *args: started.append((run, args))

        self.bridge.handle_card_event(
            {
                "type": "card.action.trigger",
                "event_id": "evt-use-cli",
                "operator_id": "ou_admin",
                "chat_id": "oc_test",
                "message_id": "om_progress",
                "action_tag": "button",
                "action_value": json.dumps(
                    {
                        "action": "use_cli_fallback",
                        "fallback_id": "fallback-1",
                    }
                ),
            }
        )

        self.assertEqual(len(started), 1)
        self.assertTrue(started[0][0]["use_cli_fallback"])
        self.assertEqual(started[0][1][0], "继续处理")
        self.assertEqual(
            self.bridge.load_state().get("pending_cli_fallbacks"),
            {},
        )
        self.bridge.remove_active_run(str(started[0][0]["run_id"]))

    def test_approval_decisions_use_desktop_protocol(self):
        calls = []
        self.bridge.send_run_ipc_request = lambda run, method, version, params: calls.append(
            (method, version, params)
        ) or {"resultType": "success"}
        run = {"task": self.tasks()[0]}

        self.assertTrue(
            self.bridge.respond_desktop_approval(
                run,
                {"type": "command", "request_id": "req-1"},
                True,
            )
        )
        self.assertEqual(calls[0][0], "thread-follower-command-approval-decision")
        self.assertEqual(calls[0][1], 1)
        self.assertEqual(calls[0][2]["decision"], "accept")

    def test_numeric_desktop_approval_id_keeps_its_protocol_type(self):
        approval = self.bridge.approval_from_request(
            {
                "id": 11914,
                "method": "item/commandExecution/requestApproval",
                "params": {"command": "echo test"},
            }
        )

        self.assertIsNotNone(approval)
        self.assertEqual(approval["request_id"], "11914")
        self.assertEqual(approval["protocol_request_id"], 11914)
        _method, params = self.bridge.approval_response_request(
            "task-a",
            approval,
            True,
        )
        self.assertEqual(params["requestId"], 11914)

    def test_interrupt_uses_expected_turn_guard(self):
        calls = []
        self.bridge.send_run_ipc_request = lambda run, method, version, params: calls.append(
            (method, version, params)
        ) or {"resultType": "success"}
        run = {"task": self.tasks()[0], "turn_id": "turn-1"}

        self.assertTrue(self.bridge.interrupt_desktop_turn(run))
        self.assertEqual(calls[0][0], "thread-follower-interrupt-turn")
        self.assertEqual(calls[0][1], 4)
        self.assertEqual(calls[0][2]["mode"], "user-stop")
        self.assertEqual(calls[0][2]["expectedTurnId"], "turn-1")

    def test_state_updates_from_workers_do_not_overwrite_each_other(self):
        barrier = threading.Barrier(3)

        def queue_reply():
            barrier.wait()
            self.bridge.queue_pending_reply("om_test", "结果", "final", "网络失败")

        def remember_turn():
            barrier.wait()
            self.bridge.remember_bridge_turn("turn-1")

        workers = [
            threading.Thread(target=queue_reply),
            threading.Thread(target=remember_turn),
        ]
        for worker in workers:
            worker.start()
        barrier.wait()
        for worker in workers:
            worker.join()

        state = self.bridge.load_state()
        self.assertEqual(state["bridge_turns"], ["turn-1"])
        self.assertEqual(state["pending_replies"][0]["message_id"], "om_test")

    def test_progress_card_patch_uses_message_patch_api(self):
        completed = subprocess.CompletedProcess([], 0, '{"ok":true}', "")
        with mock.patch.object(self.bridge.subprocess, "run", return_value=completed) as run:
            self.assertTrue(self.bridge.patch_card("om_progress", {"schema": "2.0"}))

        command = run.call_args.args[0]
        self.assertEqual(command[command.index("--message-id") + 1], "om_progress")
        payload = json.loads(command[command.index("--data") + 1])
        self.assertEqual(json.loads(payload["content"])["schema"], "2.0")

    def test_follower_actions_share_the_turn_owner_connection(self):
        client, server = self.bridge.socket.socketpair()
        rollout = Path(self.temporary.name) / "rollout.jsonl"
        rollout.write_text("", encoding="utf-8")
        run = {
            "task": self.tasks()[0],
            "ipc_connection": client,
            "ipc_client_id": "owner-client",
            "ipc_send_lock": threading.Lock(),
            "ipc_pending_lock": threading.RLock(),
            "ipc_pending": {},
        }
        result = []
        errors = []
        desktop_ready = threading.Event()

        def request():
            try:
                result.append(
                    self.bridge.send_run_ipc_request(
                        run,
                        "thread-follower-interrupt-turn",
                        4,
                        {
                            "conversationId": "task-a",
                            "mode": "user-stop",
                            "expectedTurnId": "turn-1",
                        },
                        2000,
                    )
                )
            except Exception as exc:
                errors.append(exc)

        def desktop():
            request_frame = self.bridge.receive_ipc_message(server)
            self.bridge.send_ipc_message(
                server,
                {
                    "type": "response",
                    "requestId": request_frame["requestId"],
                    "resultType": "success",
                },
            )
            with rollout.open("a", encoding="utf-8") as handle:
                handle.write(
                    json.dumps(
                        {
                            "type": "event_msg",
                            "payload": {
                                "type": "task_complete",
                                "turn_id": "turn-1",
                                "last_agent_message": "完成",
                            },
                        }
                    )
                    + "\n"
                )
            desktop_ready.set()

        requester = threading.Thread(target=request)
        desktop_side = threading.Thread(target=desktop)
        requester.start()
        desktop_side.start()
        self.assertTrue(desktop_ready.wait(1))
        real_select = self.bridge.select.select
        select_calls = 0

        def miss_first_ipc_poll(readers, writers, error_fds, timeout=0):
            nonlocal select_calls
            select_calls += 1
            if select_calls == 1:
                return [], [], []
            return real_select(readers, writers, error_fds, timeout)

        try:
            with mock.patch.object(
                self.bridge.select,
                "select",
                side_effect=miss_first_ipc_poll,
            ):
                success, message, _ = self.bridge.wait_for_desktop_turn(
                    rollout,
                    0,
                    "turn-1",
                    ipc_connection=client,
                    on_ipc_response=lambda response: self.bridge.complete_run_ipc_response(
                        run,
                        response,
                    ),
                )
        finally:
            requester.join()
            desktop_side.join()
            client.close()
            server.close()

        self.assertTrue(success)
        self.assertEqual(message, "完成")
        self.assertEqual(errors, [])
        self.assertEqual(result[0]["resultType"], "success")

    def test_following_subscribes_without_replaying_complete_history(self):
        client, server = self.bridge.socket.socketpair()
        server.settimeout(0.05)
        try:
            self.bridge.begin_desktop_following(client, "bridge-client", "task-a")

            following = self.bridge.receive_ipc_message(server)
            with self.assertRaises(self.bridge.socket.timeout):
                self.bridge.receive_ipc_message(server)
        finally:
            client.close()
            server.close()

        self.assertEqual(following["method"], "thread-stream-following-changed")
        self.assertTrue(following["params"]["following"])

    def test_approval_request_is_read_directly_from_stream_patch(self):
        change = {
            "type": "patches",
            "patches": [
                {
                    "op": "add",
                    "path": ["requests", "req-1"],
                    "value": {
                        "id": "req-1",
                        "method": "item/commandExecution/requestApproval",
                        "params": {"command": "echo test"},
                    },
                }
            ],
        }

        approvals = self.bridge.approval_requests_from_stream_change(change)

        self.assertEqual(len(approvals), 1)
        self.assertEqual(approvals[0]["request_id"], "req-1")
        self.assertEqual(approvals[0]["type"], "command")

    def test_subscription_card_explains_results_and_human_gates(self):
        card = self.bridge.build_task_subscriptions_card(
            self.tasks(),
            {},
            "task-a",
            "deepori",
        )

        content = json.dumps(card, ensure_ascii=False)
        self.assertIn("新运行结果和需要你处理的人工门", content)
        self.assertIn("订阅不会改变当前 Task", content)

    def test_subscription_stream_sends_all_three_approval_types_to_each_subscriber(self):
        task = self.tasks()[0]
        self.bridge.ALLOWED_USERS["ou_miller"] = {"*"}
        self.bridge.send_card = mock.Mock(
            side_effect=lambda user_id, _card, kind: (
                True,
                f"oc_{user_id}",
                f"om_{kind}",
            )
        )
        targets = {
            "task-a": {"task": task, "users": {"ou_admin", "ou_miller"}}
        }
        methods = {
            "req-command": "item/commandExecution/requestApproval",
            "req-file": "item/fileChange/requestApproval",
            "req-permission": "item/permissions/requestApproval",
        }

        for request_id, method in methods.items():
            handled = self.bridge.handle_subscription_approval_frame(
                {
                    "type": "broadcast",
                    "method": "thread-stream-state-changed",
                    "params": {
                        "conversationId": "task-a",
                        "change": {
                            "type": "patches",
                            "patches": [
                                {
                                    "op": "add",
                                    "path": ["requests", request_id],
                                    "value": {
                                        "id": request_id,
                                        "method": method,
                                        "params": {"reason": request_id},
                                    },
                                }
                            ],
                        },
                    },
                },
                targets,
            )
            self.assertTrue(handled)

        self.assertEqual(self.bridge.send_card.call_count, 6)
        entries = self.bridge.load_state()["subscription_approvals"]
        self.assertEqual(len(entries), 3)
        self.assertTrue(
            all(set(entry["recipients"]) == {"ou_admin", "ou_miller"} for entry in entries.values())
        )

    def test_bridge_run_owner_does_not_receive_a_duplicate_subscription_card(self):
        task = self.tasks()[0]
        self.bridge.ALLOWED_USERS["ou_miller"] = {"*"}
        self.bridge.active_run_for_task = mock.Mock(
            return_value={"user_id": "ou_admin"}
        )
        self.bridge.send_card = mock.Mock(
            return_value=(True, "oc_miller", "om_miller")
        )

        self.bridge.publish_subscription_approval(
            task,
            {"type": "command", "request_id": "req-owner", "detail": "test"},
            {"ou_admin", "ou_miller"},
        )

        self.bridge.send_card.assert_called_once()
        self.assertEqual(self.bridge.send_card.call_args.args[0], "ou_miller")

    def test_duplicate_subscription_snapshot_does_not_send_duplicate_cards(self):
        task = self.tasks()[0]
        self.bridge.send_card = mock.Mock(
            return_value=(True, "oc_admin", "om_approval")
        )
        targets = {"task-a": {"task": task, "users": {"ou_admin"}}}
        frame = {
            "type": "broadcast",
            "method": "thread-stream-state-changed",
            "params": {
                "conversationId": "task-a",
                "change": {
                    "type": "snapshot",
                    "conversationState": {
                        "requests": {
                            "req-snapshot": {
                                "id": "req-snapshot",
                                "method": "item/commandExecution/requestApproval",
                                "params": {"command": "echo test"},
                            }
                        }
                    },
                },
            },
        }

        self.bridge.handle_subscription_approval_frame(frame, targets)
        self.bridge.handle_subscription_approval_frame(frame, targets)

        self.bridge.send_card.assert_called_once()

    def test_failed_subscription_card_delivery_retries_without_duplication(self):
        task = self.tasks()[0]
        approval = {
            "type": "permission",
            "request_id": "req-retry",
            "detail": "test",
        }
        self.bridge.send_card = mock.Mock(
            side_effect=[
                (False, None, None),
                (True, "oc_admin", "om_approval"),
            ]
        )

        self.bridge.publish_subscription_approval(task, approval, {"ou_admin"})
        self.bridge.publish_subscription_approval(task, approval, {"ou_admin"})
        self.bridge.publish_subscription_approval(task, approval, {"ou_admin"})

        self.assertEqual(self.bridge.send_card.call_count, 2)
        entry = self.bridge.load_state()["subscription_approvals"][
            "task-a:req-retry"
        ]
        self.assertEqual(entry["recipients"]["ou_admin"]["message_id"], "om_approval")

    def test_first_subscription_approval_action_wins_for_all_subscribers(self):
        task = self.tasks()[0]
        approval = {
            "type": "command",
            "request_id": "req-first",
            "detail": "test",
        }
        self.bridge.ALLOWED_USERS["ou_miller"] = {"*"}
        self.bridge.save_state(
            {
                "task_subscriptions": {
                    "ou_admin": {"task-a": {"task_id": "task-a"}},
                    "ou_miller": {"task-a": {"task_id": "task-a"}},
                },
                "subscription_approvals": {
                    "task-a:req-first": {
                        "task": task,
                        "approval": approval,
                        "recipients": {
                            "ou_admin": {"message_id": "om_admin"},
                            "ou_miller": {"message_id": "om_miller"},
                        },
                        "resolved": False,
                    }
                },
            }
        )
        self.bridge.task_by_id = mock.Mock(return_value=task)
        self.bridge.desktop_task_request = mock.Mock(
            return_value={"resultType": "success"}
        )
        self.bridge.patch_card = mock.Mock(return_value=True)

        workers = [
            threading.Thread(
                target=self.bridge.handle_subscription_approval_action,
                args=(
                    user_id,
                    "task-a",
                    "req-first",
                    approved,
                    {"message_id": message_id},
                ),
            )
            for user_id, approved, message_id in (
                ("ou_admin", True, "om_admin"),
                ("ou_miller", False, "om_miller"),
            )
        ]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()

        self.bridge.desktop_task_request.assert_called_once()
        entry = self.bridge.load_state()["subscription_approvals"][
            "task-a:req-first"
        ]
        self.assertTrue(entry["resolved"])
        decision = self.bridge.desktop_task_request.call_args.args[2]["decision"]
        self.assertEqual(
            entry["resolution"],
            "approved" if decision == "accept" else "declined",
        )
        patched = [json.dumps(call.args[1], ensure_ascii=False) for call in self.bridge.patch_card.call_args_list]
        self.assertTrue(
            any(
                ("已允许" if decision == "accept" else "已拒绝") in card
                for card in patched
            )
        )

    def test_subscription_action_settles_the_bridge_owned_approval_card(self):
        task = self.tasks()[0]
        approval = {
            "type": "command",
            "request_id": "req-shared",
            "detail": "test",
            "message_id": "om_bridge_approval",
        }
        self.bridge.ALLOWED_USERS["ou_miller"] = {"*"}
        self.bridge.save_state(
            {
                "task_subscriptions": {
                    "ou_miller": {"task-a": {"task_id": "task-a"}}
                },
                "subscription_approvals": {
                    "task-a:req-shared": {
                        "task": task,
                        "approval": approval,
                        "recipients": {
                            "ou_miller": {"message_id": "om_miller"}
                        },
                        "resolved": False,
                    }
                },
            }
        )
        run = self.bridge.new_run(
            "ou_admin",
            "oc_admin",
            "om_source",
            task,
            [],
            [],
        )
        run["approvals"] = {"req-shared": approval}
        self.assertTrue(self.bridge.claim_active_run(run))
        self.bridge.task_by_id = mock.Mock(return_value=task)
        self.bridge.desktop_task_request = mock.Mock(
            return_value={"resultType": "success"}
        )
        self.bridge.patch_card = mock.Mock(return_value=True)

        self.bridge.handle_subscription_approval_action(
            "ou_miller",
            "task-a",
            "req-shared",
            True,
            {"message_id": "om_miller"},
        )

        self.assertTrue(run["approvals"]["req-shared"]["resolved"])
        self.assertEqual(run["outcome"], "running")
        patched_message_ids = {
            call.args[0] for call in self.bridge.patch_card.call_args_list
        }
        self.assertEqual(
            patched_message_ids,
            {"om_miller", "om_bridge_approval"},
        )

    def test_unsubscribed_user_cannot_use_an_old_approval_card(self):
        task = self.tasks()[0]
        approval = {
            "type": "permission",
            "request_id": "req-old",
            "detail": "test",
        }
        self.bridge.save_state(
            {
                "task_subscriptions": {"ou_admin": {}},
                "subscription_approvals": {
                    "task-a:req-old": {
                        "task": task,
                        "approval": approval,
                        "recipients": {"ou_admin": {"message_id": "om_old"}},
                        "resolved": False,
                    }
                },
            }
        )
        self.bridge.desktop_task_request = mock.Mock()
        self.bridge.patch_card = mock.Mock(return_value=True)

        self.bridge.handle_subscription_approval_action(
            "ou_admin",
            "task-a",
            "req-old",
            True,
            {"message_id": "om_old"},
        )

        self.bridge.desktop_task_request.assert_not_called()
        self.assertIn(
            "订阅已失效",
            json.dumps(self.bridge.patch_card.call_args.args[1], ensure_ascii=False),
        )

    def test_desktop_request_removal_closes_subscription_approval_card(self):
        task = self.tasks()[0]
        approval = {
            "type": "file",
            "request_id": "req-removed",
            "detail": "test",
        }
        self.bridge.save_state(
            {
                "subscription_approvals": {
                    "task-a:req-removed": {
                        "task": task,
                        "approval": approval,
                        "recipients": {"ou_admin": {"message_id": "om_removed"}},
                        "resolved": False,
                    }
                }
            }
        )
        self.bridge.patch_card = mock.Mock(return_value=True)

        self.bridge.handle_subscription_approval_frame(
            {
                "type": "broadcast",
                "method": "thread-stream-state-changed",
                "params": {
                    "conversationId": "task-a",
                    "change": {
                        "type": "patches",
                        "patches": [
                            {
                                "op": "remove",
                                "path": ["requests", "req-removed"],
                            }
                        ],
                    },
                },
            },
            {"task-a": {"task": task, "users": {"ou_admin"}}},
        )

        entry = self.bridge.load_state()["subscription_approvals"][
            "task-a:req-removed"
        ]
        self.assertEqual(entry["resolution"], "handled_elsewhere")
        self.assertIn(
            "已在桌面处理",
            json.dumps(self.bridge.patch_card.call_args.args[1], ensure_ascii=False),
        )

    def test_resolved_subscription_approval_tombstones_are_bounded(self):
        self.bridge.save_state(
            {
                "subscription_approvals": {
                    "task-a:bad-time": {
                        "resolved": True,
                        "resolved_at": "not-a-time",
                    },
                    "task-a:recent": {
                        "resolved": True,
                        "resolved_at": time.time(),
                    },
                }
            }
        )

        self.bridge.reconcile_subscription_approval_recipients({})

        entries = self.bridge.load_state()["subscription_approvals"]
        self.assertNotIn("task-a:bad-time", entries)
        self.assertIn("task-a:recent", entries)


if __name__ == "__main__":
    unittest.main()
