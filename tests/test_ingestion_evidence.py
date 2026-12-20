"""Synthetic draft evidence and exact-citation checks; no answers or network."""

from copy import deepcopy
import hashlib
import unittest
from unittest.mock import patch

from marketlens_ingest.embeddings import _canonical
from marketlens_ingest.evidence import _scope_snapshot, draft_citation, pack_draft_hits, verify_draft_evidence
from marketlens_ingest.lexical import draft_lexical_search, resolve_draft_scope
from marketlens_ingest.release import draft_release
from test_ingestion_lexical import record
from test_ingestion_release import FakeEncoder


class DraftEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.records = [record("IREN", "1878848", "0001878848-25-000063", "iren.htm",
                               b"<p>Revenue increased in this synthetic IREN filing.</p>"),
                        record("ASTS", "1780312", "0000950170-25-031954", "asts.htm",
                               b"<p>Revenue increased in this synthetic ASTS filing.</p>")]
        self.encoder = FakeEncoder()
        self.draft = draft_release(self.records, self.encoder)
        self.scope = resolve_draft_scope(self.draft, self.records, self.encoder, "IREN")
        self.ranking = draft_lexical_search(self.draft, self.records, self.encoder, self.scope, "revenue")

    def test_pack_and_exact_citation_reconstruct_source_metadata(self):
        pack = pack_draft_hits(self.draft, self.records, self.encoder, self.scope, self.ranking)
        verify_draft_evidence(pack, self.draft, self.records, self.encoder, self.scope)
        self.assertFalse(pack["answer_permitted"])
        self.assertEqual(pack["table_context_status"], "not_verified")
        passage = pack["passages"][0]
        citation = draft_citation(pack, self.draft, self.records, self.encoder, self.scope,
                                  passage["chunk_id"], "Revenue increased")
        self.assertEqual(citation["ticker"], "IREN")
        self.assertEqual(citation["filing_date"], "2025-08-28")
        self.assertTrue(citation["sec_url"].endswith("/iren.htm"))
        with self.assertRaises(ValueError):
            draft_citation(pack, self.draft, self.records, self.encoder, self.scope,
                           passage["chunk_id"], "Revenue decreased")

    def test_tampered_metadata_is_rejected_even_with_a_new_hash(self):
        pack = pack_draft_hits(self.draft, self.records, self.encoder, self.scope, self.ranking)
        tampered = deepcopy(pack)
        source_id = tampered["passages"][0]["source_id"]
        tampered["sources"][source_id]["sec_url"] = "https://example.org/false"
        unsigned = {key: value for key, value in tampered.items() if key != "evidence_sha256"}
        tampered["evidence_sha256"] = hashlib.sha256(_canonical(unsigned)).hexdigest()
        with self.assertRaises(ValueError):
            verify_draft_evidence(tampered, self.draft, self.records, self.encoder, self.scope)

    def test_rejects_modified_hits_wrong_scope_and_tiny_budget(self):
        ranking = deepcopy(self.ranking)
        ranking["hits"][0]["text"] = "fabricated"
        with self.assertRaises(ValueError):
            pack_draft_hits(self.draft, self.records, self.encoder, self.scope, ranking)
        other_scope = resolve_draft_scope(self.draft, self.records, self.encoder, "ASTS")
        other = draft_lexical_search(self.draft, self.records, self.encoder, other_scope, "revenue")
        other["scope"] = self.scope
        with self.assertRaises(ValueError):
            pack_draft_hits(self.draft, self.records, self.encoder, self.scope, other)
        with self.assertRaises(ValueError):
            pack_draft_hits(self.draft, self.records, self.encoder, self.scope, self.ranking, max_bytes=1)

    def test_citation_uses_private_snapshot_if_original_changes_after_verification(self):
        pack = pack_draft_hits(self.draft, self.records, self.encoder, self.scope, self.ranking)
        passage = pack["passages"][0]
        source_id = passage["source_id"]

        def verify_then_mutate(copied, draft, records, encoder, scope):
            verified = verify_draft_evidence(copied, draft, records, encoder, scope)
            pack["sources"][source_id]["sec_url"] = "https://example.org/changed"
            return verified

        with patch("marketlens_ingest.evidence.verify_draft_evidence", side_effect=verify_then_mutate):
            citation = draft_citation(pack, self.draft, self.records, self.encoder, self.scope,
                                      passage["chunk_id"], "Revenue increased")
        self.assertTrue(citation["sec_url"].endswith("/iren.htm"))

    def test_oversized_input_is_rejected_before_copying(self):
        large = {**self.ranking, "extra": "x" * 300_000}
        with patch("marketlens_ingest.evidence.deepcopy", side_effect=AssertionError("unexpected copy")):
            with self.assertRaises(ValueError):
                pack_draft_hits(self.draft, self.records, self.encoder, self.scope, large)
            with self.assertRaises(ValueError):
                verify_draft_evidence({"extra": "x" * 100_000}, self.draft, self.records,
                                      self.encoder, self.scope)
            oversized = {**self.draft, "windows": [{}] * 5_001}
            with self.assertRaises(ValueError):
                _scope_snapshot(oversized, self.records, self.encoder, self.scope)
