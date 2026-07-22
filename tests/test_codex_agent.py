import contextlib
import builtins
import io
import json
import os
import sys
import tempfile
import types
import unittest
from unittest.mock import MagicMock, mock_open, patch

import codex_agent


class CodexAgentIdentityTests(unittest.TestCase):
    access_token = "header.payload.signature"
    session = {
        "accountId": "account-123",
        "userId": "user-123",
        "email": "person@example.com",
        "planType": "plus",
    }
    private_key = "private-key-prefix-must-not-appear"

    def registration_mocks(self):
        return (
            patch.object(codex_agent, "get_session_from_access_token", return_value=self.session),
            patch.object(codex_agent, "generate_ed25519_keypair", return_value=(self.private_key, "ssh-ed25519 public-key")),
            patch.object(codex_agent, "register_agent", return_value="agent-123"),
            patch.object(codex_agent, "register_task", return_value="task-123"),
        )

    def test_legacy_cli_writes_auth_json(self):
        with tempfile.TemporaryDirectory() as directory:
            previous_directory = os.getcwd()
            os.chdir(directory)
            try:
                with contextlib.ExitStack() as stack:
                    for mock in self.registration_mocks():
                        stack.enter_context(mock)
                    exit_code = codex_agent.main(["--token", self.access_token, "--no-verify"])
            finally:
                os.chdir(previous_directory)

            with open(os.path.join(directory, "auth.json"), encoding="utf-8") as output_file:
                auth_json = json.load(output_file)

        self.assertEqual(exit_code, 0)
        self.assertEqual(auth_json["agent_identity"]["agent_runtime_id"], "agent-123")

    def test_write_output_false_keeps_auth_json_in_memory(self):
        with tempfile.TemporaryDirectory() as directory:
            output_path = os.path.join(directory, "auth.json")
            with contextlib.ExitStack() as stack:
                for mock in self.registration_mocks():
                    stack.enter_context(mock)
                auth_json = codex_agent.create_codex_agent_identity(
                    self.access_token,
                    output_path=output_path,
                    verify_task=False,
                    write_output=False,
                )

            self.assertFalse(os.path.exists(output_path))

        self.assertEqual(auth_json["agent_identity"]["agent_private_key"], self.private_key)

    def test_progress_events_cover_all_five_steps(self):
        events = []
        with contextlib.ExitStack() as stack:
            for mock in self.registration_mocks():
                stack.enter_context(mock)
            codex_agent.create_codex_agent_identity(
                self.access_token,
                verify_task=False,
                write_output=False,
                progress_callback=lambda *event: events.append(event),
            )

        self.assertEqual({event[0] for event in events}, {1, 2, 3, 4, 5})
        self.assertEqual({event[1] for event in events if event[0] == 4}, {"skipped"})
        self.assertTrue(all(event[1] in {"running", "succeeded", "skipped", "failed"} for event in events))
        self.assertEqual(
            [(event[0], event[1]) for event in events],
            [
                (1, "running"), (1, "succeeded"),
                (2, "running"), (2, "succeeded"),
                (3, "running"), (3, "succeeded"),
                (4, "skipped"),
                (5, "running"), (5, "succeeded"),
            ],
        )

    def test_step_five_output_failure_emits_terminal_failed_event(self):
        events = []
        with contextlib.ExitStack() as stack:
            for mock in self.registration_mocks():
                stack.enter_context(mock)
            stack.enter_context(patch("builtins.open", mock_open()))
            with patch("json.dump", side_effect=OSError("write failed")):
                with self.assertRaises(OSError):
                    codex_agent.create_codex_agent_identity(
                        self.access_token,
                        output_path="auth.json",
                        verify_task=False,
                        progress_callback=lambda *event: events.append(event),
                    )

        self.assertEqual([(event[0], event[1]) for event in events[-2:]], [(5, "running"), (5, "failed")])

    def test_file_input_failures_return_a_safe_error(self):
        for path in ("missing-session.json",):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(codex_agent.main(["--file", path]), 1)
            self.assertIn("错误：无法读取 session 文件", output.getvalue())
            self.assertNotIn("Traceback", output.getvalue())

        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8") as malformed_file:
            malformed_file.write("not-json")
            malformed_file.flush()
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(codex_agent.main(["--file", malformed_file.name]), 1)
            self.assertIn("错误：无法读取 session 文件", output.getvalue())
            self.assertNotIn("Traceback", output.getvalue())

    def test_interactive_eof_returns_missing_token_error(self):
        output = io.StringIO()
        with patch("builtins.input", side_effect=EOFError), contextlib.redirect_stdout(output):
            self.assertEqual(codex_agent.main([]), 1)

        self.assertIn("错误：未提供 access_token", output.getvalue())
        self.assertNotIn("Traceback", output.getvalue())

    def test_remote_errors_do_not_include_response_content(self):
        class Response:
            status_code = 503
            text = "secret-token-and-private-key"

        with patch.object(codex_agent.requests, "post", return_value=Response()):
            with self.assertRaises(RuntimeError) as error:
                codex_agent.register_agent(self.access_token, "ssh-ed25519 public-key")

        self.assertEqual(str(error.exception), "Agent registration failed: 503")

    def test_logs_never_include_a_private_key_prefix(self):
        log_output = io.StringIO()
        with contextlib.ExitStack() as stack:
            for mock in self.registration_mocks():
                stack.enter_context(mock)
            with contextlib.redirect_stdout(log_output):
                codex_agent.create_codex_agent_identity(
                    self.access_token,
                    verify_task=False,
                    write_output=False,
                )

        self.assertNotIn(self.private_key[:16], log_output.getvalue())


class CliTests(unittest.TestCase):
    def test_legacy_cli_never_imports_web_module(self):
        original_import = builtins.__import__

        def reject_web_import(name, *args, **kwargs):
            if name == "codex_agent_web":
                raise AssertionError("legacy CLI imported codex_agent_web")
            return original_import(name, *args, **kwargs)

        with tempfile.TemporaryDirectory() as directory, contextlib.ExitStack() as stack:
            stack.enter_context(patch("builtins.__import__", side_effect=reject_web_import))
            stack.enter_context(patch.object(
                codex_agent, "get_session_from_access_token", return_value={
                    "accountId": "account-123",
                    "userId": "user-123",
                    "email": "person@example.com",
                    "planType": "plus",
                },
            ))
            stack.enter_context(patch.object(
                codex_agent, "generate_ed25519_keypair", return_value=("private-key", "ssh-ed25519 public-key"),
            ))
            stack.enter_context(patch.object(codex_agent, "register_agent", return_value="agent-123"))
            exit_code = codex_agent.main([
                "--token", "header.payload.signature", "--no-verify",
                "--output", os.path.join(directory, "auth.json"),
            ])

        self.assertEqual(exit_code, 0)

    def test_web_uses_loopback_default_port_and_lazy_server_dispatch(self):
        serve = MagicMock()
        web_module = types.SimpleNamespace(serve=serve)

        with patch.dict(sys.modules, {"codex_agent_web": web_module}):
            exit_code = codex_agent.main(["--web"])

        self.assertEqual(exit_code, 0)
        serve.assert_called_once_with(host="127.0.0.1", port=8766)

    def test_web_passes_custom_port_to_server(self):
        serve = MagicMock()
        web_module = types.SimpleNamespace(serve=serve)

        with patch.dict(sys.modules, {"codex_agent_web": web_module}):
            exit_code = codex_agent.main(["--web", "--port", "9123"])

        self.assertEqual(exit_code, 0)
        serve.assert_called_once_with(host="127.0.0.1", port=9123)

    def test_web_rejects_non_loopback_hosts(self):
        stderr = io.StringIO()
        with self.assertRaises(SystemExit) as error, contextlib.redirect_stderr(stderr):
            codex_agent.main(["--web", "--host", "0.0.0.0"])

        self.assertEqual(error.exception.code, 2)
        self.assertIn("host must be 127.0.0.1", stderr.getvalue())

    def test_web_rejects_ports_outside_tcp_range(self):
        for port in ("0", "65536", "not-a-port"):
            with self.subTest(port=port):
                stderr = io.StringIO()
                with self.assertRaises(SystemExit) as error, contextlib.redirect_stderr(stderr):
                    codex_agent.main(["--web", "--port", port])

                self.assertEqual(error.exception.code, 2)
                self.assertIn("port must be between 1 and 65535", stderr.getvalue())

    def test_web_mode_does_not_consume_credential_flags(self):
        serve = MagicMock()
        web_module = types.SimpleNamespace(serve=serve)

        with patch.dict(sys.modules, {"codex_agent_web": web_module}), patch.object(
            codex_agent, "create_codex_agent_identity"
        ) as create_identity:
            exit_code = codex_agent.main(["--web", "--token", "not-a-jwt"])

        self.assertEqual(exit_code, 0)
        serve.assert_called_once_with(host="127.0.0.1", port=8766)
        create_identity.assert_not_called()


if __name__ == "__main__":
    unittest.main()

