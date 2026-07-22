from __future__ import annotations

import json
import threading
import time
import uuid
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
import webbrowser

from codex_agent import create_codex_agent_identity, decode_jwt_claims


STEP_TITLES = (
    "Validate session",
    "Generate key pair",
    "Register agent",
    "Verify task",
    "Prepare auth.json",
)
PUBLIC_ERROR = "Registration failed. Check the session token and try again."
DOWNLOAD_RECOVERY_MESSAGE = "The download is no longer available. Run again to generate another file."
LOG_LIMIT = 100
MAX_REQUEST_BYTES = 1024 * 1024
BODY_READ_TIMEOUT_SECONDS = 0.25
STATIC_DIR = Path(__file__).with_name("codex_agent_static")
SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
    "Expires": "0",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}


@dataclass
class JobRecord:
    job_id: str
    status: str = "queued"
    current_step: int = 0
    steps: list[dict[str, object]] = field(default_factory=list)
    logs: list[dict[str, object]] = field(default_factory=list)
    error: str | None = None
    download_bytes: bytes | None = None
    artifact_state: str = "none"
    completed_at: float | None = None


def validate_access_token(value: object) -> str:
    if not isinstance(value, str) or not value or value.count(".") != 2:
        raise ValueError("Enter a valid ChatGPT session JWT.")
    try:
        claims = decode_jwt_claims(value)
    except (TypeError, ValueError, json.JSONDecodeError):
        raise ValueError("Enter a valid ChatGPT session JWT.") from None
    if not isinstance(claims, dict):
        raise ValueError("Enter a valid ChatGPT session JWT.")
    return value


def public_job(job: JobRecord) -> dict[str, object]:
    download_ready = job.status == "succeeded" and job.artifact_state == "ready"
    return {
        "jobId": job.job_id,
        "status": job.status,
        "currentStep": job.current_step,
        "steps": [dict(step) for step in job.steps],
        "logs": [dict(log) for log in job.logs],
        "error": job.error,
        "downloadReady": download_ready,
        "downloadUrl": f"/api/jobs/{job.job_id}/download" if download_ready else None,
    }


class JobManager:
    def __init__(
        self,
        runner: Callable[..., dict[str, Any]] = create_codex_agent_identity,
        ttl_seconds: float = 900.0,
    ) -> None:
        self._runner = runner
        self._ttl_seconds = ttl_seconds
        self._jobs: dict[str, JobRecord] = {}
        self._lock = threading.Lock()

    def start(self, access_token: str, verify_task: bool) -> str:
        job_id = uuid.uuid4().hex
        job = JobRecord(
            job_id=job_id,
            steps=[
                {"number": number, "title": title, "state": "pending"}
                for number, title in enumerate(STEP_TITLES, start=1)
            ],
        )
        with self._lock:
            self._jobs[job_id] = job

        # The token is intentionally only captured by this daemon worker.
        thread = threading.Thread(
            target=self._run_job,
            args=(job_id, access_token, verify_task),
            daemon=True,
        )
        thread.start()
        return job_id

    def status(self, job_id: str) -> dict[str, object] | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            self._expire_if_needed(job)
            return public_job(job)

    def take_download(self, job_id: str) -> tuple[str, bytes | None]:
        """Atomically consume a completed artifact with private consumed/expired outcomes."""
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return "missing", None
            self._expire_if_needed(job)
            if job.status in {"queued", "running"}:
                return "not_ready", None
            if job.artifact_state == "none":
                return "not_ready", None
            if job.artifact_state == "consumed":
                return "consumed", None
            if job.artifact_state == "expired":
                return "expired", None
            if job.status != "succeeded" or job.artifact_state != "ready" or job.download_bytes is None:
                return "expired", None
            download_bytes = job.download_bytes
            job.download_bytes = None
            job.artifact_state = "consumed"
            return "ok", download_bytes

    def _run_job(self, job_id: str, access_token: str, verify_task: bool) -> None:
        def callback(step: int, state: str, _title: str, _message: str) -> None:
            self._record_progress(job_id, step, state)

        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return
            job.status = "running"
        try:
            result = self._runner(
                access_token,
                output_path=None,
                verify_task=verify_task,
                write_output=False,
                progress_callback=callback,
            )
            download_bytes = json.dumps(result, ensure_ascii=False).encode("utf-8")
        except Exception:
            with self._lock:
                job = self._jobs.get(job_id)
                if job is not None:
                    self._mark_failed(job)
            return

        with self._lock:
            job = self._jobs.get(job_id)
            if job is not None:
                job.status = "succeeded"
                job.download_bytes = download_bytes
                job.artifact_state = "ready"
                job.completed_at = time.monotonic()

    def _record_progress(self, job_id: str, step: int, state: str) -> None:
        if step not in range(1, len(STEP_TITLES) + 1) or state not in {
            "running", "succeeded", "skipped", "failed",
        }:
            return
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.status in {"failed", "expired"}:
                return
            job.current_step = step
            job.steps[step - 1]["state"] = state
            if state == "running":
                job.status = "running"
            job.logs.append({"step": step, "level": self._log_level(state), "message": self._message(step, state)})
            del job.logs[:-LOG_LIMIT]

    @staticmethod
    def _log_level(state: str) -> str:
        return {"running": "info", "succeeded": "success", "skipped": "info", "failed": "error"}[state]

    @staticmethod
    def _message(step: int, state: str) -> str:
        return f"{STEP_TITLES[step - 1]}: {state}."

    @staticmethod
    def _mark_failed(job: JobRecord) -> None:
        job.status = "failed"
        job.download_bytes = None
        job.artifact_state = "none"
        job.error = PUBLIC_ERROR
        step = job.current_step or 1
        job.steps[step - 1]["state"] = "failed"
        job.logs.append({"step": step, "level": "error", "message": f"{STEP_TITLES[step - 1]}: failed."})
        del job.logs[:-LOG_LIMIT]

    def _expire_if_needed(self, job: JobRecord) -> None:
        if (
            job.artifact_state == "ready"
            and job.completed_at is not None
            and time.monotonic() - job.completed_at >= self._ttl_seconds
        ):
            job.status = "expired"
            job.download_bytes = None
            job.artifact_state = "expired"


def make_handler(manager: JobManager, static_dir: Path = STATIC_DIR) -> type[BaseHTTPRequestHandler]:
    static_files = {
        "/": ("index.html", "text/html; charset=utf-8"),
        "/styles.css": ("styles.css", "text/css; charset=utf-8"),
        "/app.js": ("app.js", "application/javascript; charset=utf-8"),
        "/community-qr.png": ("community-qr.png", "image/png"),
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return

        def parse_request(self) -> bool:
            try:
                request_line = self.raw_requestline.decode("iso-8859-1")
                request_parts = request_line.rstrip("\r\n").split()
                self._raw_target = request_parts[1] if len(request_parts) >= 2 else ""
            except UnicodeDecodeError:
                self._raw_target = ""
            return super().parse_request()

        def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
            self._send_error(code)

        def do_GET(self) -> None:
            if self._raw_target.startswith("//"):
                self._send_error(HTTPStatus.NOT_FOUND)
                return
            static_file = static_files.get(self.path)
            if static_file is not None:
                filename, content_type = static_file
                try:
                    body = (static_dir / filename).read_bytes()
                except OSError:
                    self._send_error(HTTPStatus.NOT_FOUND)
                    return
                self._send_bytes(HTTPStatus.OK, content_type, body, html=filename == "index.html")
                return

            parts = self.path.split("/")
            if len(parts) == 4 and parts[:3] == ["", "api", "jobs"] and _valid_job_id(parts[3]):
                job = manager.status(parts[3])
                if job is None:
                    self._send_error(HTTPStatus.NOT_FOUND)
                else:
                    self._send_json(HTTPStatus.OK, job)
                return
            if len(parts) == 5 and parts[:3] == ["", "api", "jobs"] and parts[4] == "download" and _valid_job_id(parts[3]):
                outcome, document = manager.take_download(parts[3])
                if outcome == "ok" and document is not None:
                    self._send_bytes(
                        HTTPStatus.OK,
                        "application/json; charset=utf-8",
                        document,
                        extra_headers={"Content-Disposition": 'attachment; filename="auth.json"'},
                    )
                elif outcome == "missing":
                    self._send_error(HTTPStatus.NOT_FOUND)
                elif outcome == "not_ready":
                    self._send_error(HTTPStatus.CONFLICT)
                elif outcome in {"consumed", "expired"}:
                    self._send_download_recovery()
                else:
                    self._send_error(HTTPStatus.GONE)
                return
            self._send_error(HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:
            if self._raw_target.startswith("//"):
                self._send_error(HTTPStatus.NOT_FOUND)
                return
            if self.path != "/api/jobs":
                self._send_error(HTTPStatus.NOT_FOUND)
                return
            if not _is_json_content_type(self.headers.get("Content-Type")):
                self._send_error(HTTPStatus.UNSUPPORTED_MEDIA_TYPE)
                return
            if self.headers.get("Transfer-Encoding") is not None:
                self._framing_error()
                return
            content_lengths = self.headers.get_all("Content-Length", [])
            if len(content_lengths) != 1:
                self._framing_error()
                return
            content_length_value = content_lengths[0]
            if not content_length_value.isascii() or not content_length_value.isdecimal():
                self._framing_error()
                return
            content_length = int(content_length_value)
            if content_length > MAX_REQUEST_BYTES:
                self._send_error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
                return
            try:
                previous_timeout = self.connection.gettimeout()
                self.connection.settimeout(BODY_READ_TIMEOUT_SECONDS)
                body = self.rfile.read(content_length)
            except (OSError, TimeoutError):
                self._framing_error()
                return
            finally:
                self.connection.settimeout(previous_timeout)
            if len(body) != content_length:
                self._framing_error()
                return
            try:
                payload = json.loads(body.decode("utf-8"))
                if not isinstance(payload, dict):
                    raise ValueError
                access_token = validate_access_token(payload.get("accessToken"))
                verify_task = payload.get("verifyTask", True)
                if not isinstance(verify_task, bool):
                    raise ValueError
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
                self._send_error(HTTPStatus.BAD_REQUEST)
                return
            job_id = manager.start(access_token, verify_task)
            self._send_json(HTTPStatus.ACCEPTED, {
                "jobId": job_id,
                "statusUrl": f"/api/jobs/{job_id}",
            })

        def _framing_error(self) -> None:
            self.close_connection = True
            self._send_error(HTTPStatus.BAD_REQUEST)

        def _send_error(self, status: int) -> None:
            self._send_json(status, {"error": "The local server rejected the request."})

        def _send_download_recovery(self) -> None:
            body = (
                "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\"><title>Download unavailable</title></head>"
                f"<body><p>{DOWNLOAD_RECOVERY_MESSAGE}</p></body></html>"
            ).encode("utf-8")
            self._send_bytes(
                HTTPStatus.GONE,
                "text/html; charset=utf-8",
                body,
                html=True,
            )

        def _send_json(self, status: int, payload: dict[str, object]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._send_bytes(status, "application/json; charset=utf-8", body)

        def _send_bytes(
            self,
            status: int,
            content_type: str,
            body: bytes,
            *,
            html: bool = False,
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            self.send_response(status)
            for name, value in SECURITY_HEADERS.items():
                self.send_header(name, value)
            if html:
                self.send_header(
                    "Content-Security-Policy",
                    "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; form-action 'self'; base-uri 'none'",
                )
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            if extra_headers:
                for name, value in extra_headers.items():
                    self.send_header(name, value)
            if self.close_connection:
                self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

    return Handler


def _valid_job_id(job_id: str) -> bool:
    return len(job_id) == 32 and all(character in "0123456789abcdef" for character in job_id)


def _is_json_content_type(value: str | None) -> bool:
    if not isinstance(value, str):
        return False
    parts = value.split(";")
    if parts[0].strip().lower() != "application/json":
        return False
    if len(parts) == 1:
        return True
    if len(parts) != 2:
        return False
    name, separator, charset = parts[1].partition("=")
    return separator == "=" and name.strip().lower() == "charset" and charset.strip().lower() == "utf-8"


def _validate_host(host: str) -> None:
    if host != "127.0.0.1":
        raise ValueError("The local server must bind to 127.0.0.1.")


def create_server(
    host: str = "127.0.0.1",
    port: int = 8766,
    *,
    manager: JobManager | None = None,
    static_dir: Path = STATIC_DIR,
) -> ThreadingHTTPServer:
    _validate_host(host)
    return ThreadingHTTPServer((host, port), make_handler(manager or JobManager(), static_dir))


def serve(host: str = "127.0.0.1", port: int = 8766, *, open_browser: bool = True) -> None:
    server = create_server(host, port)
    try:
        if open_browser:
            webbrowser.open(f"http://127.0.0.1:{server.server_port}/")
        server.serve_forever()
    finally:
        server.server_close()

