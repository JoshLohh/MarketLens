"""Scoped draft keyword retrieval with synthetic filing text."""

from copy import deepcopy
import sys
import unittest
from unittest.mock import patch

from marketlens_ingest.catalog import identify_document, observe_document
from marketlens_ingest.lexical import DraftScope, draft_lexical_search, resolve_draft_scope
from marketlens_ingest.release import draft_release
from test_ingestion_release import FakeEncoder


def record(ticker, cik, accession, filename, raw):
    key = identify_document(cik, accession, filename)
    observation = observe_document(key, raw, ticker=ticker, form="10-K", filing_date="2025-08-28",
                                   observed_at="2026-11-03T10:00:00Z")
    return observation, raw


class DraftLexicalTests(unittest.TestCase):
    def setUp(self):
        self.records = [record("IREN", "1878848", "0001878848-25-000063", "iren.htm",
                               b"<p>Revenue increased in this synthetic IREN filing.</p>"),
                        record("ASTS", "1780312", "0000950170-25-031954", "asts.htm",
                               b"<p>Revenue increased in this synthetic ASTS filing.</p>")]
        self.encoder = FakeEncoder()
        self.draft = draft_release(self.records, self.encoder)

    def test_keyword_search_uses_only_selected_company_and_includes_source_metadata(self):
        scope = resolve_draft_scope(self.draft, self.records, self.encoder, "IREN")
        original_path = list(sys.path)
        original_corpus = sys.modules.get("corpus")
        original_lexical = sys.modules.get("qa_baseline")
        result = draft_lexical_search(self.draft, self.records, self.encoder, scope, "revenue")
        self.assertEqual(sys.path, original_path)
        self.assertIs(sys.modules.get("corpus"), original_corpus)
        self.assertIs(sys.modules.get("qa_baseline"), original_lexical)
        self.assertFalse(result["answer_permitted"])
        self.assertEqual(len(result["hits"]), 1)
        source = result["hits"][0]["source"]
        self.assertEqual(source["ticker"], "IREN")
        self.assertEqual(source["filing_date"], "2025-08-28")
        self.assertIsNone(source["reporting_period"])
        self.assertTrue(source["sec_url"].endswith("/iren.htm"))

    def test_wrong_company_scope_or_tampered_draft_is_rejected(self):
        scope = resolve_draft_scope(self.draft, self.records, self.encoder, "IREN")
        other = self.records[1][0]["version_id"]
        forged = DraftScope(scope.draft_sha256, "IREN", (other,), None)
        with self.assertRaises(ValueError):
            draft_lexical_search(self.draft, self.records, self.encoder, forged, "revenue")
        changed = deepcopy(self.draft)
        changed["passages"][0]["text"] = "altered"
        with self.assertRaises(ValueError):
            draft_lexical_search(changed, self.records, self.encoder, scope, "revenue")

    def test_period_filter_fails_closed_until_fact_periods_can_be_checked(self):
        with self.assertRaises(ValueError):
            resolve_draft_scope(self.draft, self.records, self.encoder, "IREN", period="2025")
        with self.assertRaises(ValueError):
            resolve_draft_scope(self.draft, self.records, self.encoder, "IREN", accession="invalid")
        oversized = DraftScope("a" * 64, "IREN", tuple(f"{value:064x}" for value in range(4)), None)
        with patch("marketlens_ingest.lexical.verify_draft", side_effect=AssertionError("unexpected verification")):
            with self.assertRaises(ValueError):
                draft_lexical_search(self.draft, self.records, self.encoder, oversized, "revenue")

    def test_search_uses_private_snapshot_after_scope_verification(self):
        scope = resolve_draft_scope(self.draft, self.records, self.encoder, "IREN")

        class MutatingIndex:
            def __init__(index_self, chunks):
                index_self.chunks = chunks

            def search(index_self, ticker, question, limit):
                for chunk in self.draft["passages"]:
                    if chunk["ticker"] == "IREN":
                        chunk["text"] = "forged after verification"
                return [{**index_self.chunks[0], "score": 1.0}]

        with patch("marketlens_ingest.lexical._lexical_index", side_effect=MutatingIndex):
            result = draft_lexical_search(self.draft, self.records, self.encoder, scope, "revenue")
        self.assertIn("Revenue increased", result["hits"][0]["text"])
        self.assertNotIn("forged", result["hits"][0]["text"])
