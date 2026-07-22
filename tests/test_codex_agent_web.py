import base64
import contextlib
import http.client
import json
import socket
import threading
import time
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import codex_agent_web


def jwt_with_claims(claims):
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return "header." + payload + ".signature"


class JobManagerTests(unittest.TestCase):
    token = jwt_with_claims({"sub": "user-123"})
    private_key = "private-key-must-never-be-public"

    def wait_for_terminal(self, manager, job_id):
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            status = manager.status(job_id)
            if status and status["status"] not in {"queued", "running"}:
                return status
            time.sleep(0.005)
        self.fail("job did not reach a terminal state")

    def test_validate_access_token_requires_decodable_jwt_object(self):
        self.assertEqual(codex_agent_web.validate_access_token(self.token), self.token)
        for value in (None, "", "one.two", "a.b.c.d", jwt_with_claims(["not", "an", "object"])):
            with self.assertRaises(ValueError):
                codex_agent_web.validate_access_token(value)

    def test_status_has_five_steps_and_allowlisted_public_fields(self):
        def runner(token, **kwargs):
            self.assertEqual(token, self.token)
            self.assertIsNone(kwargs["output_path"])
            self.assertTrue(kwargs["verify_task"])
            self.assertFalse(kwargs["write_output"])
            callback = kwargs["progress_callback"]
            for number, title in enumerate((
                "Validate session", "Generate key pair", "Register agent", "Verify task", "Prepare auth.json",
            ), start=1):
                callback(number, "running", title, "untrusted " + self.token)
                callback(number, "succeeded", title, "untrusted " + self.private_key)
            return {"agent_identity": {"agent_private_key": self.private_key}}

        manager = codex_agent_web.JobManager(runner=runner)
        job_id = manager.start(self.token, verify_task=True)
        status = self.wait_for_terminal(manager, job_id)

        self.assertEqual(status["status"], "succeeded")
        self.assertEqual([step["state"] for step in status["steps"]], ["succeeded"] * 5)
        self.assertEqual(set(status), {
            "jobId", "status", "currentStep", "steps", "logs", "error", "downloadReady", "downloadUrl",
        })
        self.assertNotIn(self.token, json.dumps(status))
        self.assertNotIn(self.private_key, json.dumps(status))
        self.assertTrue(status["downloadReady"])
        self.assertEqual(status["downloadUrl"], f"/api/jobs/{job_id}/download")

    def test_logs_are_bounded_and_only_controlled_messages_are_exposed(self):
        def runner(token, **kwargs):
            callback = kwargs["progress_callback"]
            for _ in range(120):
                callback(1, "running", "arbitrary title", token)
            return {}

        manager = codex_agent_web.JobManager(runner=runner)
        status = self.wait_for_terminal(manager, manager.start(self.token, verify_task=False))

        self.assertLessEqual(len(status["logs"]), 100)
        self.assertNotIn(self.token, json.dumps(status))
        self.assertTrue(all(entry["message"] != self.token for entry in status["logs"]))

    def test_failure_uses_controlled_error_and_marks_active_step_failed(self):
        def runner(token, **kwargs):
            kwargs["progress_callback"](3, "running", "Register agent", "secret message")
            raise RuntimeError(token + self.private_key)

        manager = codex_agent_web.JobManager(runner=runner)
        status = self.wait_for_terminal(manager, manager.start(self.token, verify_task=True))

        self.assertEqual(status["status"], "failed")
        self.assertEqual(status["steps"][2]["state"], "failed")
        self.assertEqual(status["error"], "Registration failed. Check the session token and try again.")
        self.assertNotIn(self.token, json.dumps(status))
        self.assertNotIn(self.private_key, json.dumps(status))

    def test_failed_job_without_artifact_is_not_reported_as_expired(self):
        def runner(token, **kwargs):
            raise RuntimeError("upstream failure")

        manager = codex_agent_web.JobManager(runner=runner)
        job_id = manager.start(self.token, verify_task=False)
        status = self.wait_for_terminal(manager, job_id)

        self.assertEqual(status["status"], "failed")
        self.assertFalse(status["downloadReady"])
        self.assertEqual(manager.take_download(job_id), ("not_ready", None))

    def test_download_is_atomic_and_status_distinguishes_consumption_from_expiry(self):
        auth = {"agent_identity": {"agent_private_key": self.private_key}}
        manager = codex_agent_web.JobManager(runner=lambda token, **kwargs: auth)
        job_id = manager.start(self.token, verify_task=False)
        self.wait_for_terminal(manager, job_id)

        results = []
        threads = [threading.Thread(target=lambda: results.append(manager.take_download(job_id))) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(sum(result[0] == "ok" for result in results), 1)
        self.assertEqual(sum(result[0] == "consumed" for result in results), 1)
        body = next(result[1] for result in results if result[0] == "ok")
        self.assertEqual(json.loads(body), auth)
        self.assertEqual(manager.take_download(job_id), ("consumed", None))
        consumed = manager.status(job_id)
        self.assertEqual(consumed["status"], "succeeded")
        self.assertFalse(consumed["downloadReady"])

        expiring = codex_agent_web.JobManager(runner=lambda token, **kwargs: {}, ttl_seconds=0.01)
        expired_job_id = expiring.start(self.token, verify_task=False)
        self.wait_for_terminal(expiring, expired_job_id)
        time.sleep(0.02)
        expired = expiring.status(expired_job_id)

        self.assertEqual(expiring.take_download(expired_job_id), ("expired", None))
        self.assertEqual(expired["status"], "expired")
        self.assertFalse(expired["downloadReady"])

    def test_completed_artifact_expires(self):
        manager = codex_agent_web.JobManager(runner=lambda token, **kwargs: {}, ttl_seconds=0.01)
        job_id = manager.start(self.token, verify_task=False)
        self.wait_for_terminal(manager, job_id)
        time.sleep(0.02)

        status = manager.status(job_id)
        self.assertEqual(status["status"], "expired")
        self.assertFalse(status["downloadReady"])
        self.assertEqual(manager.take_download(job_id), ("expired", None))

    def test_unknown_and_incomplete_downloads_are_distinguished(self):
        started = threading.Event()
        release = threading.Event()

        def runner(token, **kwargs):
            started.set()
            release.wait(1)
            return {}

        manager = codex_agent_web.JobManager(runner=runner)
        self.assertEqual(manager.take_download("missing"), ("missing", None))
        job_id = manager.start(self.token, verify_task=False)
        self.assertTrue(started.wait(1))
        self.assertEqual(manager.take_download(job_id), ("not_ready", None))
        release.set()
        self.wait_for_terminal(manager, job_id)

    def test_consumed_artifact_stays_consumed_after_original_ttl(self):
        manager = codex_agent_web.JobManager(runner=lambda token, **kwargs: {}, ttl_seconds=0.01)
        job_id = manager.start(self.token, verify_task=False)
        self.wait_for_terminal(manager, job_id)

        self.assertEqual(manager.take_download(job_id)[0], "ok")
        time.sleep(0.02)

        status = manager.status(job_id)
        self.assertEqual(status["status"], "succeeded")
        self.assertFalse(status["downloadReady"])
        self.assertEqual(manager.take_download(job_id), ("consumed", None))

    def test_queued_and_running_states_are_observable_deterministically(self):
        started = threading.Event()
        release = threading.Event()
        scheduled = []

        class DeferredThread:
            def __init__(self, *, target, args, daemon):
                self.target = target
                self.args = args
                self.daemon = daemon

            def start(self):
                scheduled.append(self)

        def runner(token, **kwargs):
            self.assertFalse(kwargs["verify_task"])
            started.set()
            release.wait(1)
            return {}

        manager = codex_agent_web.JobManager(runner=runner)
        with patch.object(codex_agent_web.threading, "Thread", DeferredThread):
            job_id = manager.start(self.token, verify_task=False)

        self.assertEqual(manager.status(job_id)["status"], "queued")
        worker = threading.Thread(target=scheduled[0].target, args=scheduled[0].args, daemon=True)
        worker.start()
        self.assertTrue(started.wait(1))
        self.assertEqual(manager.status(job_id)["status"], "running")
        release.set()
        worker.join(1)
        self.assertEqual(self.wait_for_terminal(manager, job_id)["status"], "succeeded")


class HttpContractTests(unittest.TestCase):
    token = jwt_with_claims({"sub": "http-user"})

    def setUp(self):
        self.static_tempdir = tempfile.TemporaryDirectory()
        self.static_dir = Path(self.static_tempdir.name)
        (self.static_dir / "index.html").write_text("<main>identity</main>", encoding="utf-8")
        (self.static_dir / "styles.css").write_text("body {}", encoding="utf-8")
        (self.static_dir / "app.js").write_text("void 0;", encoding="utf-8")
        (self.static_dir / "community-qr.png").write_bytes(b"png-qr")
        self.manager = codex_agent_web.JobManager(runner=lambda token, **kwargs: {"auth": "private"})
        self.server = codex_agent_web.create_server(
            host="127.0.0.1", port=0, manager=self.manager, static_dir=self.static_dir,
        )
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(1)
        self.static_tempdir.cleanup()

    def request(self, method, path, body=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=2)
        connection.request(method, path, body=body, headers=headers or {})
        response = connection.getresponse()
        result = response.status, dict(response.getheaders()), response.read()
        connection.close()
        return result

    def raw_response(self, request_bytes):
        with socket.create_connection(("127.0.0.1", self.server.server_port), timeout=1) as connection:
            connection.settimeout(1)
            connection.sendall(request_bytes)
            chunks = []
            while True:
                chunk = connection.recv(4096)
                if not chunk:
                    return b"".join(chunks)
                chunks.append(chunk)

    def assert_private_headers(self, headers):
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(headers["Pragma"], "no-cache")
        self.assertEqual(headers["Expires"], "0")
        self.assertEqual(headers["Referrer-Policy"], "no-referrer")
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")

    def wait_for_ready(self, job_id):
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline:
            status, _, body = self.request("GET", f"/api/jobs/{job_id}")
            payload = json.loads(body)
            if status == 200 and payload["downloadReady"]:
                return payload
            time.sleep(0.005)
        self.fail("job did not become download-ready")

    def test_serves_only_known_static_routes_with_security_headers(self):
        expected = {
            "/": ("text/html; charset=utf-8", b"identity"),
            "/styles.css": ("text/css; charset=utf-8", b"body {}"),
            "/app.js": ("application/javascript; charset=utf-8", b"void 0;"),
            "/community-qr.png": ("image/png", b"png-qr"),
        }
        for path, (content_type, marker) in expected.items():
            status, headers, body = self.request("GET", path)
            self.assertEqual(status, 200)
            self.assertEqual(headers["Content-Type"], content_type)
            self.assertIn(marker, body)
            self.assert_private_headers(headers)
            if path == "/":
                self.assertIn("default-src 'self'", headers["Content-Security-Policy"])
        status, headers, _ = self.request("GET", "/../codex_agent.py")
        self.assertEqual(status, 404)
        self.assert_private_headers(headers)
        for path in ("/?unused=1", "/%2e%2e/codex_agent.py", "/..%2fcodex_agent.py"):
            status, headers, _ = self.request("GET", path)
            self.assertEqual(status, 404)
            self.assert_private_headers(headers)

    def test_server_rejects_every_non_literal_loopback_host(self):
        for host in ("localhost", "0.0.0.0", "::1", "192.168.1.1"):
            with self.assertRaises(ValueError):
                codex_agent_web.create_server(host=host, port=0)

    def test_job_creation_status_and_one_time_download_are_private_and_silent(self):
        body = json.dumps({"accessToken": self.token, "verifyTask": False})
        with contextlib.redirect_stderr(__import__("io").StringIO()) as stderr:
            status, headers, response = self.request(
                "POST", "/api/jobs", body, {"Content-Type": "application/json"},
            )
            self.assertEqual(status, 202)
            self.assert_private_headers(headers)
            created = json.loads(response)
            self.assertNotIn(self.token, response.decode())
            ready = self.wait_for_ready(created["jobId"])
            self.assertNotIn(self.token, json.dumps(ready))
            status, headers, document = self.request("GET", created["statusUrl"] + "/download")
        self.assertEqual(stderr.getvalue(), "")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "application/json; charset=utf-8")
        self.assertEqual(headers["Content-Disposition"], 'attachment; filename="auth.json"')
        self.assert_private_headers(headers)
        self.assertEqual(json.loads(document), {"auth": "private"})
        status, headers, recovery = self.request("GET", created["statusUrl"] + "/download")
        self.assertEqual(status, 410)
        self.assertEqual(headers["Content-Type"], "text/html; charset=utf-8")
        self.assertIn(
            b"The download is no longer available. Run again to generate another file.",
            recovery,
        )
        self.assert_private_headers(headers)
        self.assertIn("default-src 'self'", headers["Content-Security-Policy"])

    def test_rejects_invalid_routes_media_types_json_and_bounded_bodies(self):
        self.assertEqual(self.request("POST", "/api/jobs", "{}", {"Content-Type": "text/plain"})[0], 415)
        self.assertEqual(self.request("POST", "/api/jobs", b"{", {"Content-Type": "application/json"})[0], 400)
        invalid = json.dumps({"accessToken": self.token, "verifyTask": 1})
        self.assertEqual(self.request("POST", "/api/jobs", invalid, {"Content-Type": "application/json"})[0], 400)
        self.assertEqual(self.request("POST", "/api/jobs", b"", {
            "Content-Type": "application/json", "Content-Length": str(1024 * 1024 + 1),
        })[0], 413)
        self.assertEqual(self.request("GET", "/api/jobs/not-a-uuid")[0], 404)
        self.assertEqual(self.request("GET", "/api/jobs/missing/download")[0], 404)
        self.assertEqual(self.request("POST", "/api/jobs/anything", b"", {"Content-Type": "application/json"})[0], 404)

    def test_accepts_only_normalized_json_content_types(self):
        body = json.dumps({"accessToken": self.token})
        self.assertEqual(self.request("POST", "/api/jobs", body, {
            "Content-Type": "Application/JSON; Charset=UTF-8",
        })[0], 202)
        for content_type in ("application/json; charset=latin-1", "application/json; profile=x", "application/json; charset=utf-8; charset=utf-8"):
            self.assertEqual(self.request("POST", "/api/jobs", body, {
                "Content-Type": content_type,
            })[0], 415)

    def test_raw_framing_errors_are_controlled_and_close_the_connection(self):
        body = json.dumps({"accessToken": self.token}).encode()
        content_length = str(len(body)).encode()
        request_prefix = b"POST /api/jobs HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\n"
        malformed_requests = (
            request_prefix + b"\r\n" + body,
            request_prefix + b"Transfer-Encoding: chunked\r\nContent-Length: " + content_length + b"\r\n\r\n" + body,
            request_prefix + b"Content-Length: " + content_length + b"\r\nContent-Length: " + content_length + b"\r\n\r\n" + body,
            request_prefix + b"Content-Length: +" + content_length + b"\r\n\r\n" + body,
            request_prefix + b"Content-Length: -" + content_length + b"\r\n\r\n" + body,
            request_prefix + b"Content-Length: " + content_length + b"\xb2\r\n\r\n" + body,
        )
        for request_bytes in malformed_requests:
            response = self.raw_response(request_bytes)
            self.assertTrue(response.startswith(b"HTTP/1.0 400"), response)
            self.assertIn(b'Content-Type: application/json; charset=utf-8', response)
            self.assertIn(b"Cache-Control: no-store", response)

    def test_raw_double_slash_targets_are_not_normalized_into_valid_routes(self):
        job_id = self.manager.start(self.token, verify_task=False)
        self.wait_for_ready(job_id)
        for target in (b"//", f"//api/jobs/{job_id}".encode()):
            response = self.raw_response(b"GET " + target + b" HTTP/1.1\r\nHost: localhost\r\n\r\n")
            self.assertTrue(response.startswith(b"HTTP/1.0 404"), response)
            self.assertIn(b"Cache-Control: no-store", response)
            self.assertIn(b"X-Content-Type-Options: nosniff", response)

    def test_truncated_body_times_out_with_controlled_error_and_connection_close(self):
        request_bytes = (
            b"POST /api/jobs HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\n"
            b"Content-Length: 32\r\n\r\n{"
        )
        started_at = time.monotonic()
        response = self.raw_response(request_bytes)
        self.assertLess(time.monotonic() - started_at, 1)
        self.assertTrue(response.startswith(b"HTTP/1.0 400"), response)
        self.assertIn(b"Cache-Control: no-store", response)

    def test_inherited_unsupported_method_uses_controlled_json_headers(self):
        status, headers, body = self.request("OPTIONS", "/")
        self.assertEqual(status, 501)
        self.assertEqual(headers["Content-Type"], "application/json; charset=utf-8")
        self.assert_private_headers(headers)
        self.assertEqual(json.loads(body), {"error": "The local server rejected the request."})

    def test_serve_closes_server_when_browser_open_fails(self):
        server = Mock()
        server.server_port = 12345
        with patch.object(codex_agent_web, "create_server", return_value=server), patch.object(
            codex_agent_web.webbrowser, "open", side_effect=RuntimeError("browser failed"),
        ):
            with self.assertRaisesRegex(RuntimeError, "browser failed"):
                codex_agent_web.serve(open_browser=True)
        server.server_close.assert_called_once_with()

    def test_serve_opens_the_bound_loopback_url_before_serving(self):
        server = Mock()
        server.server_port = 49152
        with patch.object(codex_agent_web, "create_server", return_value=server), patch.object(
            codex_agent_web.webbrowser, "open"
        ) as open_browser:
            codex_agent_web.serve(host="127.0.0.1", port=8766)

        open_browser.assert_called_once_with("http://127.0.0.1:49152/")
        server.serve_forever.assert_called_once_with()
        server.server_close.assert_called_once_with()


class StaticAssetTests(unittest.TestCase):
    static_dir = Path(__file__).resolve().parents[1] / "codex_agent_static"

    def read_asset(self, name):
        return (self.static_dir / name).read_text(encoding="utf-8")

    def test_semantic_controls_and_status_regions_are_present(self):
        html = self.read_asset("index.html")
        self.assertIn('for="access-token"', html)
        self.assertIn('id="access-token"', html)
        self.assertIn('type="password"', html)
        self.assertIn('for="session-file"', html)
        self.assertIn('id="verify-task"', html)
        self.assertIn('aria-live="polite"', html)
        self.assertIn('role="alert"', html)
        self.assertIn('aria-pressed="false"', html)
        self.assertIn('aria-label="Show token"', html)

    def test_five_persistent_step_rows_are_declared(self):
        html = self.read_asset("index.html")
        for number, title in enumerate((
            "Validate session", "Generate key pair", "Register agent", "Verify task", "Prepare auth.json",
        ), start=1):
            self.assertIn(f'data-step="{number}"', html)
            self.assertIn(title, html)
        self.assertEqual(html.count('class="step-row"'), 5)

    def test_community_modal_declares_accessible_qr_content(self):
        html = self.read_asset("index.html")
        self.assertIn('id="community-modal"', html)
        self.assertIn('role="dialog"', html)
        self.assertIn('aria-modal="true"', html)
        self.assertIn('aria-labelledby="community-modal-title"', html)
        self.assertIn('id="community-modal-title"', html)
        self.assertIn('src="/community-qr.png"', html)
        self.assertIn('alt="小助手 GPT 技术交流群二维码"', html)
        self.assertIn('加入交流社群', html)
        self.assertIn('扫码二维码，加入群聊', html)
        self.assertIn('data-community-modal-close', html)
        self.assertTrue((self.static_dir / "community-qr.png").is_file())

    def test_community_modal_script_opens_initially_and_after_success_with_close_semantics(self):
        script = self.read_asset("app.js")
        self.assertIn("openCommunityModal();", script)
        self.assertIn('openCommunityModal("任务已完成")', script)
        self.assertIn('document.addEventListener("keydown"', script)
        self.assertIn('event.key === "Escape"', script)
        self.assertIn('event.target === communityModal', script)
        self.assertIn('closeCommunityModal', script)

    def test_community_modal_preserves_focus_locks_background_and_traps_tab(self):
        script = self.read_asset("app.js")
        css = self.read_asset("styles.css")
        self.assertIn("lastFocusedElement = document.activeElement", script)
        self.assertIn("backgroundSection.inert = true", script)
        self.assertIn("backgroundSection.inert = false", script)
        self.assertIn('document.body.classList.add("community-modal-open")', script)
        self.assertIn('document.body.classList.remove("community-modal-open")', script)
        self.assertIn('event.key === "Tab"', script)
        self.assertIn("event.shiftKey", script)
        self.assertIn("lastFocusedElement.isConnected", script)
        self.assertIn(".community-modal-open { overflow: hidden; }", css)

    def test_community_modal_hidden_attribute_removes_overlay(self):
        css = self.read_asset("styles.css")
        self.assertIn(".community-modal[hidden] { display: none; }", css)

    def test_script_handles_local_json_reveal_and_job_lifecycle_without_browser_storage_or_cache_apis(self):
        script = self.read_asset("app.js")
        self.assertIn("FileReader", script)
        self.assertIn("JSON.parse", script)
        self.assertIn("accessToken", script)
        self.assertIn("access_token", script)
        self.assertIn("tokenInput.type = isVisible ? \"password\" : \"text\"", script)
        self.assertIn("aria-pressed", script)
        self.assertIn("POST", script)
        self.assertIn("/api/jobs", script)
        self.assertIn("statusUrl", script)
        self.assertIn("downloadUrl", script)
        self.assertIn("window.location.assign", script)
        self.assertNotIn("localStorage", script)
        self.assertNotIn("sessionStorage", script)
        self.assertNotIn("indexedDB", script)
        self.assertNotIn("document.cookie", script)
        self.assertNotIn("caches", script)
        self.assertNotIn("CacheStorage", script)

    def test_responsive_css_has_desktop_columns_mobile_stack_and_unframed_workspace(self):
        css = self.read_asset("styles.css")
        self.assertIn("@media (min-width: 800px)", css)
        self.assertIn("grid-template-columns", css)
        self.assertIn("@media (max-width: 799px)", css)
        self.assertIn("overflow-x: hidden", css)
        self.assertIn("min-height: 44px", css)
        self.assertIn(":focus-visible", css)
        self.assertIn("prefers-reduced-motion: reduce", css)
        self.assertNotIn("gradient", css.lower())
        self.assertNotIn("box-shadow", css)
        self.assertNotRegex(
            css,
            r"\.credential-panel,\s*\.progress-panel\s*\{[^}]*\b(?:border|border-radius)\b",
        )

    def test_static_assets_use_no_emoji(self):
        static_text = "".join(self.read_asset(name) for name in ("index.html", "styles.css", "app.js"))
        self.assertNotRegex(static_text, r"[\U0001F300-\U0001FAFF]")


if __name__ == "__main__":
    unittest.main()

