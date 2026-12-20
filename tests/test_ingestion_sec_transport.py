"""SEC transport rules with fake responses and mocked HTTPS; no SEC access."""

from dataclasses import asdict
from io import BytesIO
import json
from pathlib import Path
import ssl
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from marketlens_ingest.sec_transport import (AttemptResponse, SecRequest, SecTransport, SecTransportError,
                                            TransportLimits, _network_lock, _process_attempt, _worker)


class Clock:
    def __init__(self):
        self.now, self.sleeps = 0.0, []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.request = SecRequest("IREN", "submissions")
        self.clock = Clock()
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.calls = []
        self.responses = []

    def client(self, **limits):
        def attempt(request, agent, byte_limit, timeout):
            self.calls.append((request.url(), byte_limit, timeout))
            response = self.responses.pop(0)
            if isinstance(response, Exception):
                raise response
            return response
        return SecTransport((self.request,), "MarketLens test test@example.invalid", self.root,
                            limits=TransportLimits(max_metadata_bytes=8, max_document_bytes=8,
                                                   max_response_bytes=100, **limits),
                            attempt=attempt, clock=self.clock, sleep=self.clock.sleep)

    def test_exact_endpoints_and_hostile_identifiers(self):
        self.assertEqual(self.request.url(), "https://data.sec.gov/submissions/CIK0001878848.json")
        for request in (SecRequest("IREN", "submissions", filename="x.json"),
                        SecRequest("IREN", "older_submissions", filename="CIK0001780312-submissions-001.json"),
                        SecRequest("IREN", "document", "0001878848-25-000063", "../x.htm"),
                        SecRequest("IREN", "document", "0001878848-25-000063", "https://evil.example/x.htm"),
                        SecRequest("IREN", "document", "0001878848-25-000063", "x.htm?x=1"),
                        SecRequest("IREN", "document", "0001878848-25-000063", "x%2ehtm"),
                        SecRequest("IREN", "unknown")):
            with self.subTest(request=request), self.assertRaises(ValueError):
                request.url()

    def test_only_listed_requests_are_sent_and_no_request_on_construction(self):
        client = self.client()
        self.assertEqual(self.calls, [])
        with self.assertRaises(SecTransportError):
            client.fetch(SecRequest("ASTS", "submissions"))
        self.assertEqual(self.calls, [])
        self.responses = [AttemptResponse(200, {"content-type": "application/json", "content-length": "2"}, b"{}")]
        result = client.fetch(self.request)
        self.assertEqual(result["raw"], b"{}")
        self.assertEqual(result["charged_body_bytes"], 2)
        self.assertEqual(self.clock.sleeps, [0.5])

    def test_retry_after_retries_only_the_same_url_and_counts_all_bodies(self):
        self.responses = [AttemptResponse(429, {"retry-after": "2"}, b"busy"),
                          AttemptResponse(200, {"content-type": "application/json"}, b"{}")]
        client = self.client()
        client.fetch(self.request)
        self.assertEqual(client.attempts, 2)
        self.assertEqual(client.charged_body_bytes, 6)
        self.assertEqual(self.calls[0][0], self.calls[1][0])
        self.assertEqual(self.clock.sleeps, [0.5, 2.0])

    def test_redirect_and_permanent_denial_do_not_retry(self):
        for status in (301, 302, 307, 308, 403):
            self.calls.clear()
            self.responses = [AttemptResponse(status, {"location": "https://evil.example"}, b"")]
            with self.subTest(status=status), self.assertRaises(SecTransportError):
                self.client().fetch(self.request)
            self.assertEqual(len(self.calls), 1)

    def test_byte_limit_and_uncertain_attempt_reservation(self):
        self.responses = [AttemptResponse(200, {"content-type": "application/json"}, b"x" * 9)]
        with self.assertRaisesRegex(SecTransportError, "byte limit"):
            self.client().fetch(self.request)
        self.calls.clear()
        self.responses = [SecTransportError("Synthetic timeout", retryable=True)] * 3
        client = self.client()
        client._limits = TransportLimits(max_metadata_bytes=8, max_document_bytes=8, max_response_bytes=18)
        with self.assertRaisesRegex(SecTransportError, "body-byte budget"):
            client.fetch(self.request)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(client.charged_body_bytes, 18)

    def test_attempt_and_url_budgets_persist_between_calls(self):
        self.responses = [AttemptResponse(403, {}, b"")] * 3
        client = self.client()
        for _ in range(3):
            with self.assertRaises(SecTransportError):
                client.fetch(self.request)
        with self.assertRaisesRegex(SecTransportError, "attempt budget"):
            client.fetch(self.request)
        self.assertEqual(len(self.calls), 3)

    def test_waits_and_late_responses_cannot_escape_deadlines(self):
        self.responses = [AttemptResponse(429, {"retry-after": "121"}, b"")]
        with self.assertRaisesRegex(SecTransportError, "deadline"):
            self.client().fetch(self.request)
        self.calls.clear()
        with self.assertRaisesRegex(SecTransportError, "deadline"):
            self.client(max_batch_seconds=0.1).fetch(self.request)
        self.assertEqual(self.calls, [])

        def late(*args):
            self.clock.now += 121
            return AttemptResponse(200, {"content-type": "application/json"}, b"{}")
        client = self.client()
        client._attempt = late
        with self.assertRaisesRegex(SecTransportError, "deadline"):
            client.fetch(self.request)

    def test_bad_encoding_length_and_content_type_fail_closed(self):
        for headers in ({"content-type": "application/json", "content-encoding": "gzip"},
                        {"content-type": "application/json", "content-length": "3"},
                        {"content-type": "text/html"}):
            self.responses = [AttemptResponse(200, headers, b"{}")]
            with self.subTest(headers=headers), self.assertRaises(SecTransportError):
                self.client().fetch(self.request)

    def test_network_writer_lock_and_private_agent_validation(self):
        with _network_lock(self.root):
            with self.assertRaisesRegex(SecTransportError, "writer"):
                self.client().fetch(self.request)
        for agent in ("anonymous", "Bad\r\nUser test@example.invalid"):
            with self.assertRaises(SecTransportError):
                SecTransport((self.request,), agent, self.root)


class WorkerTests(unittest.TestCase):
    def test_https_worker_uses_verified_tls_and_only_the_constructed_path(self):
        with tempfile.TemporaryDirectory() as directory:
            config = {"request": asdict(SecRequest("IREN", "submissions")), "user_agent": "test test@example.invalid",
                      "byte_limit": 8, "directory": directory}
            response = SimpleNamespace(status=200, getheaders=lambda: [("Content-Type", "application/json")])
            blocks = [b"{}", b""]
            response.read1 = lambda _: blocks.pop(0)
            with patch("marketlens_ingest.sec_transport.sys.stdin", SimpleNamespace(buffer=BytesIO(json.dumps(config).encode()))), \
                    patch("marketlens_ingest.sec_transport.http.client.HTTPSConnection") as constructor:
                connection = constructor.return_value
                connection.getresponse.return_value = response
                _worker()
            self.assertEqual(constructor.call_args.args[0], "data.sec.gov")
            context = constructor.call_args.kwargs["context"]
            self.assertTrue(context.check_hostname)
            self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
            self.assertEqual(connection.request.call_args.args, ("GET", "/submissions/CIK0001878848.json"))
            self.assertEqual((Path(directory) / "body.bin").read_bytes(), b"{}")

    def test_attempt_deadline_kills_only_the_owned_worker_group(self):
        with patch("marketlens_ingest.sec_transport.subprocess.Popen") as constructor, \
                patch("marketlens_ingest.sec_transport.os.killpg") as kill:
            process = constructor.return_value
            process.pid = 123456
            process.poll.return_value = None
            process.communicate.side_effect = [subprocess.TimeoutExpired("synthetic", 1), (None, None)]
            with self.assertRaisesRegex(SecTransportError, "deadline"):
                _process_attempt(SecRequest("IREN", "submissions"), "test test@example.invalid", 8, 1)
            self.assertEqual(kill.call_args.args[0], 123456)

    def test_interruption_also_cleans_up_the_owned_worker(self):
        with patch("marketlens_ingest.sec_transport.subprocess.Popen") as constructor, \
                patch("marketlens_ingest.sec_transport.os.killpg") as kill:
            process = constructor.return_value
            process.pid = 123456
            process.poll.return_value = None
            process.communicate.side_effect = [KeyboardInterrupt(), (None, None)]
            with self.assertRaises(KeyboardInterrupt):
                _process_attempt(SecRequest("IREN", "submissions"), "test test@example.invalid", 8, 1)
            self.assertEqual(kill.call_args.args[0], 123456)

    def test_worker_rejects_duplicate_length_headers_before_reading_body(self):
        with tempfile.TemporaryDirectory() as directory:
            config = {"request": asdict(SecRequest("IREN", "submissions")), "user_agent": "test test@example.invalid",
                      "byte_limit": 8, "directory": directory}
            with patch("marketlens_ingest.sec_transport.sys.stdin", SimpleNamespace(buffer=BytesIO(json.dumps(config).encode()))), \
                    patch("marketlens_ingest.sec_transport.http.client.HTTPSConnection") as constructor:
                response = constructor.return_value.getresponse.return_value
                response.getheaders.return_value = [("Content-Length", "2"), ("Content-Length", "3")]
                _worker()
                response.read1.assert_not_called()
            self.assertEqual(json.loads((Path(directory) / "result.json").read_bytes()), {"error": "headers"})
