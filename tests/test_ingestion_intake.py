"""Offline metadata-to-evidence checks using synthetic filings only."""

import json
import hashlib
from pathlib import Path
import tempfile
import unittest

from marketlens_ingest.catalog import identify_document
from marketlens_ingest.collection import prepare_collection
from marketlens_ingest.combined_search import search_staged_combined, search_staged_combined_hybrid
from marketlens_ingest.encoding import encode_draft_windows
from marketlens_ingest.intake import load_recent_batch, prepare_recent_batch, stage_recent_batch
from marketlens_ingest.release import _canonical
from marketlens_ingest.sec_transport import AttemptResponse, SecRequest, SecTransport
from marketlens_ingest.staging import stage_combined_draft
from test_ingestion_release import FakeEncoder
from test_ingestion_encoding import CountingEncoder
from test_ingestion_collection import schema_for


class IntakeTests(unittest.TestCase):
    def setUp(self):
        self.raw = b"<p>Synthetic revenue increased during the period.</p>"
        self.document_id = identify_document("1878848", "0001878848-25-000063", "iren.htm")["document_id"]
        self.metadata = json.dumps({"cik": 1878848, "filings": {"recent": {
            "accessionNumber": ["0001878848-25-000063"], "filingDate": ["2025-08-28"],
            "reportDate": ["2025-06-30"], "primaryDocument": ["iren.htm"], "form": ["10-K"],
            "acceptanceDateTime": ["2025-08-28T12:34:56Z"]}}}).encode()
        self.arguments = (self.metadata, "IREN", ["10-K"], "2025-01-01", "2025-12-31",
                          [(self.document_id, self.raw)], "2026-11-15T12:00:00Z", FakeEncoder())

    def test_metadata_to_staged_sources_to_keyword_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            request = SecRequest("IREN", "submissions")
            client = SecTransport((request,), "test test@example.invalid", root, sleep=lambda _: None,
                                  attempt=lambda *_: AttemptResponse(200, {"content-type": "application/json"},
                                                                     self.metadata))
            fetched = client.fetch(request)
            arguments = (fetched["raw"], *self.arguments[1:])
            summary = stage_recent_batch(root, *arguments, max_draft_bytes=100_000)
            loaded = load_recent_batch(root, summary["intake_sha256"], FakeEncoder(), max_draft_bytes=100_000)
            self.assertEqual(loaded["metadata_raw"], self.metadata)
            source = loaded["records"][0][0]
            self.assertEqual(source["filing_date"], "2025-08-28")
            self.assertEqual(source["report_date"], "2025-06-30")
            self.assertEqual(source["acceptance_raw"], "2025-08-28T12:34:56Z")
            self.assertIsNone(source["reporting_period"])
            self.assertFalse(summary["activation_permitted"])
            parent = stage_combined_draft(root, [(loaded["draft"], loaded["records"])], FakeEncoder(),
                                          max_draft_bytes=100_000)
            evidence = search_staged_combined(root, parent, FakeEncoder(), "IREN", tuple(summary["version_ids"]),
                                               "revenue", max_draft_bytes=100_000)["evidence"]
            self.assertEqual(len(evidence["passages"]), 1)
            self.assertIn("Synthetic revenue", evidence["passages"][0]["text"])
            self.assertTrue(next(iter(evidence["sources"].values()))["sec_url"].endswith("/iren.htm"))
            cache = root / "cache"
            cache.mkdir(mode=0o700)
            encoder = CountingEncoder()
            encoded = encode_draft_windows(loaded["draft"], loaded["records"], encoder, cache,
                                            max_new_windows=10, max_cache_bytes=100_000)
            self.assertGreater(encoded["stored_windows"], 0)
            plan = prepare_collection(loaded["draft"], loaded["records"], encoder, cache)
            snapshot = [{key: item[key] for key in ("id", "properties", "vector")} for item in plan["objects"]]
            hybrid = search_staged_combined_hybrid(root, parent, encoder, "IREN", tuple(summary["version_ids"]),
                                                   "revenue", [1.0] + [0.0] * 383, cache, schema_for(plan),
                                                   snapshot, max_draft_bytes=100_000)
            self.assertEqual(hybrid["evidence"]["version_ids"], evidence["version_ids"])
            self.assertFalse(hybrid["answer_permitted"])

    def test_idempotent_retry_and_incomplete_receipt_recovery(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = stage_recent_batch(root, *self.arguments, max_draft_bytes=100_000)
            receipt = root / ("intake-" + first["intake_sha256"]) / "receipt.json"
            receipt.unlink()
            with self.assertRaises(FileNotFoundError):
                load_recent_batch(root, first["intake_sha256"], FakeEncoder(), max_draft_bytes=100_000)
            second = stage_recent_batch(root, *self.arguments, max_draft_bytes=100_000)
            self.assertEqual(first, second)
            load_recent_batch(root, second["intake_sha256"], FakeEncoder(), max_draft_bytes=100_000)

    def test_changed_metadata_is_rejected_without_overwriting(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            summary = stage_recent_batch(root, *self.arguments, max_draft_bytes=100_000)
            metadata_file = root / ("intake-" + summary["intake_sha256"]) / "submissions.json"
            metadata_file.write_bytes(b"changed")
            with self.assertRaises(ValueError):
                load_recent_batch(root, summary["intake_sha256"], FakeEncoder(), max_draft_bytes=100_000)
            with self.assertRaises(ValueError):
                stage_recent_batch(root, *self.arguments, max_draft_bytes=100_000)
            self.assertEqual(metadata_file.read_bytes(), b"changed")

    def test_selection_must_match_metadata_and_keep_distinct_versions(self):
        arguments = list(self.arguments)
        arguments[5] = [("0" * 64, self.raw)]
        with self.assertRaises(ValueError):
            prepare_recent_batch(*arguments)
        arguments[5] = [(self.document_id, self.raw)] * 2
        with self.assertRaises(ValueError):
            prepare_recent_batch(*arguments)
        first = prepare_recent_batch(*self.arguments)
        arguments[5] = [(self.document_id, b"<p>Revised synthetic revenue.</p>")]
        revised = prepare_recent_batch(*arguments)
        self.assertNotEqual(first["records"][0][0]["version_id"], revised["records"][0][0]["version_id"])
        self.assertEqual(first["records"][0][0]["document_id"], revised["records"][0][0]["document_id"])

    def test_budget_stops_before_tokenization(self):
        class NoTokens(FakeEncoder):
            def tokens(self, text):
                raise AssertionError("Unexpected tokenization")
        arguments = list(self.arguments)
        arguments[-1] = NoTokens()
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(ValueError):
                stage_recent_batch(Path(directory), *arguments, max_draft_bytes=1)

    def test_rehashed_receipt_cannot_bind_draft_to_inconsistent_metadata(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = stage_recent_batch(root, *self.arguments, max_draft_bytes=100_000)
            other_metadata = json.loads(self.metadata)
            other_metadata["filings"]["recent"]["filingDate"] = ["2025-08-29"]
            arguments = list(self.arguments)
            arguments[0] = json.dumps(other_metadata).encode()
            other = stage_recent_batch(root, *arguments, max_draft_bytes=100_000)
            original = root / ("intake-" + first["intake_sha256"])
            receipt = json.loads((original / "receipt.json").read_bytes())
            receipt["draft_sha256"] = other["draft_sha256"]
            encoded = _canonical(receipt)
            forged_hash = hashlib.sha256(encoded).hexdigest()
            forged = root / ("intake-" + forged_hash)
            forged.mkdir(mode=0o700)
            (forged / "raw").mkdir(mode=0o700)
            (forged / "receipt.json").write_bytes(encoded)
            (forged / "submissions.json").write_bytes(self.metadata)
            with self.assertRaises(ValueError):
                load_recent_batch(root, forged_hash, FakeEncoder(), max_draft_bytes=100_000)
