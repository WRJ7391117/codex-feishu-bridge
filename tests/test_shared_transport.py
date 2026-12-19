import unittest
from unittest import mock

from tests.test_runtime import load_bridge


class SharedTransportTests(unittest.TestCase):
    def setUp(self):
        b = self.bridge = load_bridge()
        b.codex_cli_executable = mock.Mock(return_value="/test/codex")
        b.shared_codex_socket_available = mock.Mock(side_effect=[True, False, False])
        b.AppServerClient = mock.MagicMock()
        self.client = b.AppServerClient.return_value
        self.client.__enter__.return_value = self.client

    def test_temporary_client_may_check_history_but_cannot_resume_a_queue(self):
        b = self.bridge
        b.codex_writer_locked = mock.Mock(return_value=False)
        self.client.shared_daemon = False
        self.client.request.side_effect = [
            {"data": []}, {"data": [{"clientUserMessageId": "msg"}]}, {},
        ]
        recovery = {"task": {"id": "task"}, "backend": "desktop-queue"}
        self.assertEqual(b.reconcile_pending_submission("pending:msg", recovery), "")
        self.assertEqual([c.args[0] for c in self.client.request.call_args_list], ["thread/turns/list"])
        b.shared_codex_socket_available.assert_called_once()

    def test_setup_cannot_report_a_temporary_server_as_shared(self):
        b = self.bridge
        b.executable_version = mock.Mock(return_value="0.171.0")
        self.client.initialize.side_effect = b.AppServerError("disconnected")
        with mock.patch.object(b.subprocess, "run", return_value=mock.Mock(returncode=0)):
            with self.assertRaises(b.AppServerError):
                b.prepare_shared_codex_connection()
        b.AppServerClient.assert_called_once_with("/test/codex", shared_daemon=True)

    def test_diagnostic_never_falls_back_to_a_temporary_server(self):
        b = self.bridge
        b.load_state = mock.Mock(return_value={})
        b.desktop_connection_status = mock.Mock(return_value={"available": False})
        self.client.initialize.side_effect = b.AppServerError("disconnected")
        self.assertFalse(b.diagnostic_report(check_desktop=True)["codex_connection"]["available"])
        b.AppServerClient.assert_called_once_with("/test/codex", shared_daemon=True)

    def test_observer_reconnects_only_to_the_shared_daemon(self):
        b = self.bridge
        b.SharedEventObserver = mock.Mock()
        b.observe_codex_events()
        factory = b.SharedEventObserver.call_args.args[0]
        factory()
        factory()
        self.assertEqual(b.AppServerClient.call_args_list, [
            mock.call("/test/codex", shared_daemon=True),
            mock.call("/test/codex", shared_daemon=True),
        ])


if __name__ == "__main__":
    unittest.main()
