import importlib.util
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import tempfile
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
        spec = importlib.util.spec_from_file_location("bridge_under_test", BRIDGE_PATH)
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


class MultiUserTests(unittest.TestCase):
    def setUp(self):
        self.bridge = load_bridge()
        self.bridge.ALLOWED_USERS.clear()
        self.bridge.ALLOWED_USERS.update(
            {
                "ou_admin": {"*"},
                "ou_member": {"deepori"},
            }
        )
        self.bridge.PRIMARY_ALLOWED_USER = "ou_admin"

    def test_legacy_sender_keeps_all_projects(self):
        self.bridge.CONFIG = {"allowed_sender_id": "ou_legacy"}
        self.assertEqual(self.bridge.configured_allowed_users(), {"ou_legacy": {"*"}})

    def test_project_rules_filter_tasks_exactly(self):
        deepori = {"id": "task-a", "title": "A", "project": "deepori"}
        other = {"id": "task-b", "title": "B", "project": "other"}
        self.assertTrue(self.bridge.user_can_access_task("ou_admin", other))
        self.assertTrue(self.bridge.user_can_access_task("ou_member", deepori))
        self.assertFalse(self.bridge.user_can_access_task("ou_member", other))

    def test_each_user_keeps_an_independent_selection(self):
        tasks = {
            "ou_admin": [{"id": "task-a", "title": "A", "project": "other"}],
            "ou_member": [{"id": "task-b", "title": "B", "project": "deepori"}],
        }
        self.bridge.recent_tasks = lambda user_id: tasks[user_id]
        self.bridge.task_by_id = lambda thread_id, user_id: next(
            (task for task in tasks[user_id] if task["id"] == thread_id),
            None,
        )
        self.bridge.save_state = lambda state: None
        state = {}

        self.bridge.select_task("ou_admin", "1", state)
        self.bridge.select_task("ou_member", "1", state)

        self.assertEqual(
            state["selected"],
            {"ou_admin": "task-a", "ou_member": "task-b"},
        )

    def test_revoked_project_clears_previous_selection(self):
        state = {"selected": {"ou_member": "task-b"}}
        self.bridge.task_by_id = lambda thread_id, user_id: None
        self.bridge.save_state = lambda state: None

        self.assertIsNone(self.bridge.selected_task("ou_member", state))
        self.assertNotIn("ou_member", state["selected"])

    def test_subscription_card_reads_current_desktop_catalog_and_project_assignments(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.bridge.STATE_PATH = root / "bridge-state.json"
            self.bridge.log = mock.Mock()
            self.bridge.DESKTOP_STATE_PATH = root / ".codex-global-state.json"
            self.bridge.DESKTOP_CATALOG_DB = root / "codex-dev.db"
            state_db = root / "state_5.sqlite"
            self.bridge.state_db_path = lambda: state_db
            project = {"id": "project-1", "name": "旧项目", "rootPaths": [str(root)]}
            legacy_state = {
                "local-projects": {"project-1": project},
                "thread-project-assignments": {
                    "old": {"projectKind": "local", "projectId": "project-1"},
                },
            }
            self.bridge.DESKTOP_STATE_PATH.write_text(json.dumps(legacy_state))
            with closing(sqlite3.connect(state_db)) as connection, connection:
                connection.execute(
                    "CREATE TABLE threads (id TEXT, name TEXT, title TEXT, project_id TEXT, "
                    "cwd TEXT, archived INTEGER, preview TEXT, rollout_path TEXT, recency_at INTEGER)"
                )
                connection.executemany(
                    "INSERT INTO threads VALUES (?, ?, '', NULL, NULL, ?, '', NULL, ?)",
                    [("old", "旧 Task", 0, 1), ("current", "当前 Task", 0, 2),
                     ("uncataloged", "刚创建的 Task", 0, 3), ("missing", "已消失 Task", 0, 4),
                     ("archived", "已归档 Task", 1, 5)],
                )
            for name, rows in (
                ("codex-dev.db", [("old", "旧 Task", 0, 1)]),
                ("codex.db", [("current", "当前 Task", 0, 2), ("missing", "已消失 Task", 1, 4),
                              ("archived", "已归档 Task", 0, 5)]),
            ):
                with closing(sqlite3.connect(root / name)) as connection, connection:
                    connection.execute(
                        "CREATE TABLE local_thread_catalog (thread_id TEXT, display_title TEXT, "
                        "project_id TEXT, cwd TEXT, host_id TEXT, missing_candidate INTEGER, "
                        "source_recency_at INTEGER)"
                    )
                    connection.executemany(
                        "INSERT INTO local_thread_catalog VALUES (?, ?, NULL, NULL, 'local', ?, ?)", rows,
                    )
                if name == "codex-dev.db":
                    self.assertEqual([task["id"] for task in self.bridge.recent_tasks("ou_admin")], ["old"])

            current_state = {
                "local-projects": {"project-1": {**project, "name": "当前项目"}},
                "thread-project-assignments": {
                    task_id: {"projectKind": "local", "projectId": "project-1"}
                    for task_id in ("current", "uncataloged", "missing", "archived")
                },
            }
            with closing(sqlite3.connect(self.bridge.DESKTOP_STATE_PATH.with_suffix(".sqlite"))) as connection, connection:
                connection.execute("CREATE TABLE settings (scope TEXT, key TEXT, value TEXT)")
                connection.executemany(
                    "INSERT INTO settings VALUES ('global', ?, ?)",
                    [(key, json.dumps(value)) for key, value in current_state.items()],
                )

            self.bridge.ALLOWED_USERS["ou_member"] = {"当前项目"}
            state = {"selected": {"ou_member": "current"}}
            card = self.bridge.task_subscriptions_card_for_state("ou_member", state)
            selectors = {e["name"]: e for e in card["body"]["elements"] if e["tag"] == "select_static"}
            self.assertEqual(selectors["subscription_project_selector"]["initial_option"], "当前项目")
            self.assertEqual([o["value"] for o in selectors["subscription_task_selector"]["options"]],
                             ["uncataloged", "current"])
            self.assertEqual(state["selected"], {"ou_member": "current"})
            self.assertEqual(self.bridge.task_by_id("current", "ou_member")["project"], "当前项目")
            self.assertIsNone(self.bridge.task_by_id("missing", "ou_member"))
            self.assertIsNone(self.bridge.task_by_id("archived", "ou_member"))

            self.bridge.patch_card = mock.Mock(return_value=True)
            self.bridge._handle_card_event_once({
                "operator_id": "ou_member", "event_id": "evt_refresh",
                "message_id": "om_subscription", "action_tag": "button",
                "action_value": json.dumps({"action": "show_task_subscriptions"}),
            })
            refreshed = self.bridge.patch_card.call_args.args[1]
            self.assertEqual(refreshed, card)

            self.bridge.patch_card.reset_mock()
            self.bridge._handle_card_event_once({
                "operator_id": "ou_member", "event_id": "evt_stale_selector",
                "message_id": "om_subscription", "action_tag": "select_static",
                "option": "old",
            })
            refreshed = self.bridge.patch_card.call_args.args[1]
            self.assertIn("请在新列表中重新选择", json.dumps(refreshed, ensure_ascii=False))
            self.assertEqual(self.bridge.load_state()["selected"], {"ou_member": "current"})

    def test_new_empty_task_is_resolved_from_state_before_catalog_refresh(self):
        with tempfile.TemporaryDirectory() as directory:
            catalog = Path(directory) / "catalog.db"
            state_db = Path(directory) / "state.db"
            project_root = Path(directory) / "evolution"
            project_root.mkdir()
            resolved_project_root = str(project_root.resolve())
            with sqlite3.connect(catalog) as connection:
                connection.execute(
                    """
                    CREATE TABLE local_thread_catalog (
                        thread_id TEXT,
                        display_title TEXT,
                        project_id TEXT,
                        cwd TEXT,
                        host_id TEXT,
                        missing_candidate INTEGER
                    )
                    """
                )
            with sqlite3.connect(state_db) as connection:
                connection.execute(
                    """
                    CREATE TABLE threads (
                        id TEXT,
                        name TEXT,
                        title TEXT,
                        project_id TEXT,
                        cwd TEXT,
                        archived INTEGER,
                        preview TEXT,
                        rollout_path TEXT
                    )
                    """
                )
                connection.execute(
                    "INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        "task-new",
                        None,
                        "飞书新建 Task",
                        None,
                        resolved_project_root,
                        0,
                        "",
                        None,
                    ),
                )
            self.bridge.DESKTOP_CATALOG_DB = catalog
            self.bridge.state_db_path = lambda: state_db
            self.bridge.desktop_project_names = lambda: {}
            self.bridge.desktop_projects = lambda: [
                {
                    "id": "project-1",
                    "name": "Evolution",
                    "root": resolved_project_root,
                }
            ]

            task = self.bridge.task_by_id("task-new", "ou_admin")

        self.assertEqual(
            task,
            {
                "id": "task-new",
                "title": "飞书新建 Task",
                "project": "Evolution",
            },
        )

    def test_task_working_directory_uses_active_thread_cwd(self):
        with tempfile.TemporaryDirectory() as directory:
            state_db = Path(directory) / "state.db"
            project_root = Path(directory) / "evolution"
            project_root.mkdir()
            with sqlite3.connect(state_db) as connection:
                connection.execute(
                    "CREATE TABLE threads (id TEXT, cwd TEXT, archived INTEGER)"
                )
                connection.execute(
                    "INSERT INTO threads VALUES (?, ?, ?)",
                    ("task-new", str(project_root), 0),
                )
            self.bridge.state_db_path = lambda: state_db

            working_directory = self.bridge.task_working_directory("task-new")

        self.assertEqual(working_directory, str(project_root.resolve()))

    def test_task_lists_separate_active_and_archived_threads(self):
        with tempfile.TemporaryDirectory() as directory:
            catalog = Path(directory) / "catalog.db"
            state_db = Path(directory) / "state.db"
            project_root = Path(directory) / "evolution"
            project_root.mkdir()
            with sqlite3.connect(catalog) as connection:
                connection.execute(
                    """
                    CREATE TABLE local_thread_catalog (
                        thread_id TEXT,
                        display_title TEXT,
                        project_id TEXT,
                        cwd TEXT,
                        host_id TEXT,
                        missing_candidate INTEGER,
                        source_recency_at INTEGER
                    )
                    """
                )
                connection.executemany(
                    "INSERT INTO local_thread_catalog VALUES (?, ?, ?, ?, ?, ?, ?)",
                    [
                        ("task-active", "Active", "project-1", str(project_root), "local", 0, 2),
                        ("task-archived", "Archived", "project-1", str(project_root), "local", 0, 1),
                    ],
                )
            with sqlite3.connect(state_db) as connection:
                connection.execute(
                    "CREATE TABLE threads (id TEXT, archived INTEGER, preview TEXT, rollout_path TEXT)"
                )
                connection.executemany(
                    "INSERT INTO threads VALUES (?, ?, ?, ?)",
                    [
                        ("task-active", 0, "", None),
                        ("task-archived", 1, "", None),
                    ],
                )
            self.bridge.DESKTOP_CATALOG_DB = catalog
            self.bridge.state_db_path = lambda: state_db
            self.bridge.desktop_project_names = lambda: {}
            self.bridge.desktop_projects = lambda: [
                {
                    "id": "project-1",
                    "name": "Evolution",
                    "root": str(project_root.resolve()),
                }
            ]

            active = self.bridge.recent_tasks("ou_admin")
            archived = self.bridge.archived_tasks("ou_admin")

        self.assertEqual([task["id"] for task in active], ["task-active"])
        self.assertEqual([task["id"] for task in archived], ["task-archived"])

    def test_named_sidebar_task_is_listed_before_its_first_message(self):
        with tempfile.TemporaryDirectory() as directory:
            catalog = Path(directory) / "catalog.db"
            state_db = Path(directory) / "state.db"
            project_root = Path(directory) / "evolution"
            project_root.mkdir()
            with sqlite3.connect(catalog) as connection:
                connection.execute(
                    """
                    CREATE TABLE local_thread_catalog (
                        thread_id TEXT,
                        display_title TEXT,
                        project_id TEXT,
                        cwd TEXT,
                        host_id TEXT,
                        missing_candidate INTEGER,
                        source_recency_at INTEGER
                    )
                    """
                )
                connection.execute(
                    "INSERT INTO local_thread_catalog VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        "task-empty",
                        "Bridge 运行诊断与可靠性",
                        "project-1",
                        str(project_root),
                        "local",
                        0,
                        1,
                    ),
                )
            with sqlite3.connect(state_db) as connection:
                connection.execute(
                    "CREATE TABLE threads (id TEXT, archived INTEGER, preview TEXT, rollout_path TEXT)"
                )
                connection.execute(
                    "INSERT INTO threads VALUES (?, ?, ?, ?)",
                    ("task-empty", 0, "", None),
                )
            self.bridge.DESKTOP_CATALOG_DB = catalog
            self.bridge.state_db_path = lambda: state_db
            self.bridge.desktop_project_names = lambda: {}
            self.bridge.desktop_projects = lambda: [
                {
                    "id": "project-1",
                    "name": "Evolution",
                    "root": str(project_root.resolve()),
                }
            ]

            tasks = self.bridge.recent_tasks("ou_admin")

        self.assertEqual(
            tasks,
            [
                {
                    "id": "task-empty",
                    "title": "Bridge 运行诊断与可靠性",
                    "project": "Evolution",
                }
            ],
        )

    def test_task_with_history_but_missing_rollout_is_not_listed(self):
        with tempfile.TemporaryDirectory() as directory:
            catalog = Path(directory) / "catalog.db"
            state_db = Path(directory) / "state.db"
            project_root = Path(directory) / "evolution"
            project_root.mkdir()
            missing_rollout = Path(directory) / "missing.jsonl"
            with sqlite3.connect(catalog) as connection:
                connection.execute(
                    """
                    CREATE TABLE local_thread_catalog (
                        thread_id TEXT,
                        display_title TEXT,
                        project_id TEXT,
                        cwd TEXT,
                        host_id TEXT,
                        missing_candidate INTEGER,
                        source_recency_at INTEGER
                    )
                    """
                )
                connection.execute(
                    "INSERT INTO local_thread_catalog VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        "task-missing",
                        "历史记录已丢失",
                        "project-1",
                        str(project_root),
                        "local",
                        0,
                        1,
                    ),
                )
            with sqlite3.connect(state_db) as connection:
                connection.execute(
                    """
                    CREATE TABLE threads (
                        id TEXT,
                        archived INTEGER,
                        preview TEXT,
                        rollout_path TEXT
                    )
                    """
                )
                connection.execute(
                    "INSERT INTO threads VALUES (?, ?, ?, ?)",
                    (
                        "task-missing",
                        0,
                        "已经有过对话",
                        str(missing_rollout),
                    ),
                )
            self.bridge.DESKTOP_CATALOG_DB = catalog
            self.bridge.state_db_path = lambda: state_db
            self.bridge.desktop_project_names = lambda: {}
            self.bridge.desktop_projects = lambda: [
                {
                    "id": "project-1",
                    "name": "Evolution",
                    "root": str(project_root.resolve()),
                }
            ]

            tasks = self.bridge.recent_tasks("ou_admin")
            task = self.bridge.task_by_id("task-missing", "ou_admin")

        self.assertEqual(tasks, [])
        self.assertIsNone(task)

    def test_project_assignment_supplements_new_tasks_without_reviving_missing_candidates(self):
        with tempfile.TemporaryDirectory() as directory:
            catalog = Path(directory) / "catalog.db"
            state_db = Path(directory) / "state.db"
            project_root = Path(directory) / "3dmaker"
            project_root.mkdir()
            rollout = Path(directory) / "assigned.jsonl"
            rollout.write_text("{}\n", encoding="utf-8")
            with sqlite3.connect(catalog) as connection:
                connection.execute(
                    """
                    CREATE TABLE local_thread_catalog (
                        thread_id TEXT,
                        display_title TEXT,
                        project_id TEXT,
                        cwd TEXT,
                        host_id TEXT,
                        missing_candidate INTEGER,
                        source_recency_at INTEGER
                    )
                    """
                )
                connection.execute(
                    "INSERT INTO local_thread_catalog VALUES (?, ?, ?, ?, ?, ?, ?)",
                    ("task-removed", "旧目录条目", "project-1", str(project_root), "local", 1, 200),
                )
            with sqlite3.connect(state_db) as connection:
                connection.execute(
                    """
                    CREATE TABLE threads (
                        id TEXT,
                        name TEXT,
                        title TEXT,
                        project_id TEXT,
                        cwd TEXT,
                        archived INTEGER,
                        preview TEXT,
                        rollout_path TEXT,
                        recency_at INTEGER
                    )
                    """
                )
                connection.execute(
                    "INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        "task-assigned",
                        "设计 WRJ 方形印章 Logo",
                        "",
                        None,
                        str(project_root),
                        0,
                        "已有对话",
                        str(rollout),
                        100,
                    ),
                )
                connection.execute(
                    "INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        "task-removed", "旧目录条目", "", None,
                        str(project_root), 0, "", str(rollout), 200,
                    ),
                )
            self.bridge.DESKTOP_CATALOG_DB = catalog
            self.bridge.state_db_path = lambda: state_db
            self.bridge.desktop_project_names = lambda: {
                "task-assigned": "三维造物 3DMaker",
                "task-removed": "三维造物 3DMaker",
            }
            self.bridge.desktop_projects = lambda: [
                {
                    "id": "project-1",
                    "name": "三维造物 3DMaker",
                    "root": str(project_root.resolve()),
                }
            ]

            tasks = self.bridge.recent_tasks("ou_admin")
            removed_task = self.bridge.task_by_id("task-removed", "ou_admin")
            new_task = self.bridge.task_by_id("task-assigned", "ou_admin")

        self.assertEqual(
            tasks,
            [
                {
                    "id": "task-assigned",
                    "title": "设计 WRJ 方形印章 Logo",
                    "project": "三维造物 3DMaker",
                }
            ],
        )
        self.assertIsNone(removed_task)
        self.assertEqual(new_task, tasks[0])

    def test_unauthorized_user_events_are_ignored(self):
        self.bridge.load_state = lambda: self.fail("unauthorized event read state")
        self.bridge.handle_message_event(
            {
                "sender_id": "ou_intruder",
                "sender_type": "user",
                "message_type": "text",
            }
        )
        self.bridge.handle_card_event(
            {
                "operator_id": "ou_intruder",
                "action_tag": "select_static",
            }
        )
        self.bridge.handle_menu_event(
            {
                "operator_id": "ou_intruder",
                "event_key": self.bridge.TASK_MENU_EVENT_KEY,
            }
        )

    def test_unauthorized_p2p_user_creates_request_without_access(self):
        with tempfile.TemporaryDirectory() as directory:
            self.bridge.STATE_PATH = Path(directory) / "state.json"
            self.bridge.LOG_PATH = Path(directory) / "bridge.log"
            with mock.patch.object(self.bridge, "reply_card", return_value=True) as reply:
                self.bridge.handle_message_event(
                    {
                        "sender_id": "ou_requester",
                        "sender_name": "Miller",
                        "sender_type": "user",
                        "chat_type": "p2p",
                        "chat_id": "oc_private",
                        "message_id": "om_request",
                        "message_type": "text",
                        "content": "你好",
                    }
                )

            request = self.bridge.load_state()["access_requests"][0]
            self.assertEqual(request["open_id"], "ou_requester")
            self.assertEqual(request["name"], "Miller")
            self.assertFalse(self.bridge.authorized_user("ou_requester"))
            reply.assert_called_once()

    def test_repeat_access_request_updates_one_pending_record(self):
        with tempfile.TemporaryDirectory() as directory:
            self.bridge.STATE_PATH = Path(directory) / "state.json"
            self.bridge.LOG_PATH = Path(directory) / "bridge.log"
            with mock.patch.object(self.bridge, "reply_card", return_value=True):
                event = {
                    "sender_id": "ou_requester",
                    "sender_type": "user",
                    "chat_type": "p2p",
                    "message_id": "om_request",
                    "message_type": "text",
                    "content": "你好",
                }
                self.bridge.handle_message_event(event)
                event["message_id"] = "om_request_again"
                self.bridge.handle_message_event(event)

            self.assertEqual(
                len(self.bridge.load_state()["access_requests"]),
                1,
            )


if __name__ == "__main__":
    unittest.main()
