"""Bounded SEC HTTPS transport, separate from discovery and source activation.

Constructing a client makes no requests. A caller must disclose and obtain user
authorization for its exact structured request list before invoking fetch().
This module is exercised only through fake responses in software tests.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import fcntl
import hashlib
import http.client
import json
import math
import os
from pathlib import Path
import signal
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit

from .embeddings import _cache_root
from .sec import accession_index_url, document_url, older_submissions_url, submissions_url


class SecTransportError(ValueError):
    def __init__(self, message: str, *, retryable: bool = False):
        super().__init__(message)
        self.retryable = retryable


@dataclass(frozen=True)
class SecRequest:
    ticker: str
    kind: str
    accession: str | None = None
    filename: str | None = None

    def url(self) -> str:
        """Construct exactly one allowlisted endpoint from structured fields."""
        if self.kind == "submissions" and self.accession is None and self.filename is None:
            return submissions_url(self.ticker)
        if self.kind == "older_submissions" and self.accession is None:
            return older_submissions_url(self.ticker, self.filename)
        if self.kind == "accession_index" and self.filename is None:
            return accession_index_url(self.ticker, self.accession)
        if self.kind == "document":
            return document_url(self.ticker, self.accession, self.filename)
        raise SecTransportError("Unsupported SEC request shape")


@dataclass(frozen=True)
class TransportLimits:
    max_attempts: int = 30
    max_retries_per_url: int = 2
    max_response_bytes: int = 40_000_000
    max_metadata_bytes: int = 5_000_000
    max_document_bytes: int = 6_000_000
    max_seconds_per_url: float = 120
    max_batch_seconds: float = 600

    def validate(self):
        for key, upper in (("max_attempts", 30), ("max_retries_per_url", 2),
                           ("max_response_bytes", 40_000_000), ("max_metadata_bytes", 5_000_000),
                           ("max_document_bytes", 6_000_000)):
            value = getattr(self, key)
            if type(value) is not int or not (0 if key == "max_retries_per_url" else 1) <= value <= upper:
                raise SecTransportError("Invalid transport limit")
        for key, upper in (("max_seconds_per_url", 120), ("max_batch_seconds", 600)):
            value = getattr(self, key)
            if type(value) not in (int, float) or not math.isfinite(value) or not 0 < value <= upper:
                raise SecTransportError("Invalid transport time limit")


@dataclass(frozen=True)
class AttemptResponse:
    status: int
    headers: dict[str, str]
    body: bytes


@contextmanager
def _network_lock(directory: Path):
    root = _cache_root(Path(directory))  # Also rejects the pilot and non-private roots.
    descriptor = os.open(root / ".sec-network.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "r+b") as lock:
        if not stat.S_ISREG(os.fstat(lock.fileno()).st_mode):
            raise SecTransportError("Invalid network writer lock")
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SecTransportError("Another SEC request writer is active") from None
        yield


def _process_attempt(request: SecRequest, user_agent: str, byte_limit: int, timeout: float) -> AttemptResponse:
    """Bound DNS/connect/header/body time with an owned worker process deadline."""
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="marketlens-sec-") as temporary:
        directory = Path(temporary)
        payload = json.dumps({"request": asdict(request), "user_agent": user_agent,
                              "byte_limit": byte_limit, "directory": str(directory)})
        command = [sys.executable, "-m", "marketlens_ingest.sec_transport", "--worker"]
        process = subprocess.Popen(command, cwd=Path(__file__).resolve().parent.parent,
                                   stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}, start_new_session=True)
        try:
            remaining = max(0.001, timeout - (time.monotonic() - started))
            process.communicate(input=payload.encode("utf-8"), timeout=remaining)
        except subprocess.TimeoutExpired:
            raise SecTransportError("SEC attempt exceeded its deadline", retryable=True) from None
        finally:
            # Also clean up on interruption or an unexpected parent-side error.
            if process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.communicate(timeout=5)
        if process.returncode != 0:
            raise SecTransportError("SEC worker failed", retryable=True)
        try:
            result_path = directory / "result.json"
            if result_path.stat().st_size > 10_000:
                raise ValueError("Oversized result")
            result = json.loads(result_path.read_bytes())
            if not isinstance(result, dict):
                raise SecTransportError("Invalid SEC worker result")
            if result.get("error"):
                if result["error"] not in ("network", "tls", "headers"):
                    raise SecTransportError("Invalid SEC worker error")
                raise SecTransportError("SEC transport failed: " + result["error"],
                                         retryable=result["error"] == "network")
            with (directory / "body.bin").open("rb") as body:
                raw = body.read(byte_limit + 2)
            return AttemptResponse(result["status"], result["headers"], raw)
        except (OSError, ValueError, TypeError, KeyError) as exc:
            if isinstance(exc, SecTransportError):
                raise
            raise SecTransportError("Invalid SEC worker result") from None


def _worker() -> None:
    config = json.loads(sys.stdin.buffer.read(10_001))
    request = SecRequest(**config["request"])
    url = urlsplit(request.url())
    if url.scheme != "https" or url.netloc not in ("www.sec.gov", "data.sec.gov"):
        raise SecTransportError("Noncanonical SEC endpoint")
    byte_limit = config["byte_limit"]
    if type(byte_limit) is not int or not 1 <= byte_limit <= 6_000_000:
        raise SecTransportError("Invalid worker byte limit")
    directory = Path(config["directory"])
    result = {}
    connection = http.client.HTTPSConnection(url.netloc, timeout=30, context=ssl.create_default_context())
    try:
        # Direct HTTPSConnection does not consult proxy environment variables or
        # follow Location headers. TLS certificate/hostname verification stays on.
        connection.request("GET", url.path, headers={"User-Agent": config["user_agent"],
                           "Accept-Encoding": "identity", "Connection": "close"})
        response = connection.getresponse()
        headers = response.getheaders()
        selected = {}
        for key in ("content-type", "content-length", "content-encoding", "retry-after"):
            values = [value for name, value in headers if name.lower() == key]
            if len(values) > 1 or any(len(value) > 512 for value in values):
                raise SecTransportError("Invalid response headers")
            if values:
                selected[key] = values[0]
        total = 0
        with (directory / "body.bin").open("wb") as body:
            while total <= byte_limit:
                block = response.read1(min(16_384, byte_limit + 1 - total))
                if not block:
                    break
                body.write(block)
                total += len(block)
        result = {"status": response.status, "headers": selected}
    except ssl.SSLError:
        result = {"error": "tls"}
    except (OSError, socket.timeout, http.client.HTTPException):
        result = {"error": "network"}
    except SecTransportError:
        result = {"error": "headers"}
    finally:
        connection.close()
    (directory / "result.json").write_text(json.dumps(result))


class SecTransport:
    """Fetch only an explicitly supplied request list with cumulative budgets.

    Callers must secure approval first. Use one shared private lock directory
    for all manual SEC work. Creating the object performs no network operation.
    Failed/uncertain attempts charge the full per-response allowance plus the
    one-byte oversize probe; complete attempts charge their delivered body size.
    These are body-byte limits, not total TLS/HTTP wire-byte limits.
    """

    def __init__(self, requests: tuple[SecRequest, ...], user_agent: str, lock_directory: Path, *,
                 limits: TransportLimits = TransportLimits(), attempt=_process_attempt,
                 clock=time.monotonic, sleep=time.sleep, wall_clock=time.time):
        limits.validate()
        if (not isinstance(requests, tuple) or not 1 <= len(requests) <= 30
                or any(not isinstance(item, SecRequest) for item in requests)):
            raise SecTransportError("An explicit SEC request list is required")
        urls = [item.url() for item in requests]
        if len(set(urls)) != len(urls) or sum(item.kind == "document" for item in requests) > 3:
            raise SecTransportError("Duplicate requests or more than three selected documents")
        if (not isinstance(user_agent, str) or not 5 <= len(user_agent) <= 256 or "@" not in user_agent
                or any(not 32 <= ord(char) <= 126 for char in user_agent)):
            raise SecTransportError("Configure an identifying SEC_USER_AGENT with contact information")
        self._requests, self._agent, self._lock = requests, user_agent, Path(lock_directory)
        self._limits, self._attempt, self._clock, self._sleep = limits, attempt, clock, sleep
        self._wall_clock = wall_clock
        self._started, self._last_attempt = clock(), None
        self._url_started, self._url_attempts = {}, {}
        self.attempts, self.charged_body_bytes = 0, 0

    def _remaining(self, url):
        now = self._clock()
        return min(self._started + self._limits.max_batch_seconds - now,
                   self._url_started[url] + self._limits.max_seconds_per_url - now)

    def _wait(self, url, delay):
        if delay >= self._remaining(url):
            raise SecTransportError("SEC deadline cannot accommodate the required wait")
        if delay > 0:
            self._sleep(delay)

    def _retry_after(self, value: str | None, retry: int) -> float:
        if value is None:
            return float(2 ** retry)
        if value.isascii() and value.isdigit() and len(value) <= 9:
            return float(value)
        try:
            parsed = parsedate_to_datetime(value)
            if parsed.tzinfo is None:
                raise ValueError("Timezone is required")
            return max(0.0, parsed.timestamp() - self._wall_clock())
        except (ValueError, TypeError, OverflowError):
            raise SecTransportError("Invalid Retry-After header") from None

    def fetch(self, request: SecRequest) -> dict:
        """Fetch one listed endpoint; return bytes with URL/hash/collector time."""
        if request not in self._requests:
            raise SecTransportError("SEC request is outside the supplied request list")
        url = request.url()  # Reconstruct/validate before every fetch and attempt.
        byte_limit = (self._limits.max_document_bytes if request.kind == "document"
                      else self._limits.max_metadata_bytes)
        self._url_started.setdefault(url, self._clock())
        with _network_lock(self._lock):
            for retry in range(self._limits.max_retries_per_url + 1):
                interval = 0.5 if self._last_attempt is None else max(0.0, 0.5 - (self._clock() - self._last_attempt))
                self._wait(url, interval)
                if (self.attempts >= self._limits.max_attempts
                        or self._url_attempts.get(url, 0) >= self._limits.max_retries_per_url + 1):
                    raise SecTransportError("SEC attempt budget exhausted")
                if self.charged_body_bytes + byte_limit + 1 > self._limits.max_response_bytes:
                    raise SecTransportError("SEC cumulative body-byte budget exhausted")
                self.charged_body_bytes += byte_limit + 1
                self.attempts += 1
                self._url_attempts[url] = self._url_attempts.get(url, 0) + 1
                self._last_attempt = self._clock()
                remaining = self._remaining(url)
                if remaining <= 0:
                    raise SecTransportError("SEC request deadline exhausted")
                response, retry_delay = None, None
                try:
                    request.url()
                    response = self._attempt(request, self._agent, byte_limit, remaining)
                except SecTransportError as exc:
                    if not exc.retryable or retry == self._limits.max_retries_per_url:
                        raise
                else:
                    if (not isinstance(response, AttemptResponse) or type(response.status) is not int
                            or not 100 <= response.status <= 599 or not isinstance(response.body, bytes)
                            or len(response.body) > byte_limit + 1 or not isinstance(response.headers, dict)
                            or any(not isinstance(key, str) or not isinstance(value, str) or len(value) > 512
                                   for key, value in response.headers.items())):
                        raise SecTransportError("Invalid SEC response shape")
                    self.charged_body_bytes -= byte_limit + 1 - len(response.body)
                    if self._remaining(url) <= 0:
                        raise SecTransportError("SEC response arrived after its deadline")
                    if len(response.body) > byte_limit:
                        raise SecTransportError("SEC response body exceeds its byte limit")
                    if response.status in (408, 429, 500, 502, 503, 504):
                        if retry == self._limits.max_retries_per_url:
                            raise SecTransportError("SEC retry budget exhausted")
                        retry_delay = self._retry_after(response.headers.get("retry-after"), retry)
                    elif response.status != 200:
                        raise SecTransportError("SEC returned a non-success status; redirects are forbidden")
                    else:
                        headers = response.headers
                        if headers.get("content-encoding", "identity").strip().lower() != "identity":
                            raise SecTransportError("Compressed SEC responses are unsupported")
                        length = headers.get("content-length")
                        if length is not None and (not length.isascii() or not length.isdigit()
                                                   or int(length) != len(response.body)):
                            raise SecTransportError("SEC response length mismatch")
                        content_type = headers.get("content-type", "").split(";", 1)[0].strip().lower()
                        allowed = ("text/html", "application/xhtml+xml") if request.kind == "document" else ("application/json",)
                        if content_type not in allowed:
                            raise SecTransportError("Unexpected SEC response content type")
                        return {"request": request, "url": url, "raw": response.body,
                                "sha256": hashlib.sha256(response.body).hexdigest(),
                                "fetched_at_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                                "attempts": self.attempts, "charged_body_bytes": self.charged_body_bytes}
                self._wait(url, retry_delay if retry_delay is not None else float(2 ** retry))
        raise SecTransportError("SEC request did not complete")


if __name__ == "__main__":
    if sys.argv[1:] != ["--worker"]:
        raise SystemExit("SEC transport is called only by an explicitly authorized request workflow")
    _worker()
