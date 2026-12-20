"""Offline draft-release checks using only synthetic filing bytes."""

import unittest
from copy import deepcopy
from unittest.mock import patch

from marketlens_ingest.catalog import identify_document, observe_document
from marketlens_ingest.embeddings import MODEL, REVISION
from marketlens_ingest.release import combine_drafts, draft_release, verify_combined_draft, verify_draft
from marketlens_ingest.passages import derive_passages


class FakeEncoder:
    passage_window_tokens = 128
    content_limit = 254
    identity = {"content_limit": 254, "policy": {"model": MODEL, "revision": REVISION, "device": "cpu",
                "dtype": "float32", "normalization": "L2", "passage_window_tokens": 128,
                "overlap_tokens": 64}, "artifact_manifest_sha256": "synthetic"}

    def tokens(self, text):
        return list(range(1, min(len(text), 100) + 1))


def observation(raw, *, observed_at="2026-11-03T10:00:00Z", report_date=None):
    key = identify_document("1878848", "0001878848-25-000063", "iren-20250630.htm")
    return observe_document(key, raw, ticker="IREN", form="10-K", filing_date="2025-08-28",
                            observed_at=observed_at, report_date=report_date)


class DraftReleaseTests(unittest.TestCase):
    def test_combined_batches_preserve_earlier_versions_and_deduplicate_observations(self):
        raws = [f"<p>Synthetic revision {number}</p>".encode() for number in range(4)]
        first_records = [(observation(raw), raw) for raw in raws[:3]]
        second_records = [(observation(raws[0]), raws[0]), (observation(raws[3]), raws[3])]
        encoder = FakeEncoder()
        batches = [(draft_release(first_records, encoder), first_records),
                   (draft_release(second_records, encoder), second_records)]
        combined = combine_drafts(batches, encoder)
        self.assertEqual(combined["manifest"]["document_versions"], 4)
        self.assertEqual(combined["manifest"]["passage_count"], 4)
        self.assertFalse(combined["manifest"]["activation_permitted"])
        self.assertEqual(combined["manifest_sha256"], combine_drafts(list(reversed(batches)), encoder)["manifest_sha256"])
        verify_combined_draft(combined, batches, encoder)

    def test_combined_batches_reject_tampered_sources_and_results(self):
        raw = b"<p>Synthetic filing text</p>"
        records = [(observation(raw), raw)]
        encoder = FakeEncoder()
        original = draft_release(records, encoder)
        batches = [(original, records)]
        combined = combine_drafts(batches, encoder)
        changed = deepcopy(combined)
        changed["manifest"]["activation_permitted"] = True
        with self.assertRaises(ValueError):
            verify_combined_draft(changed, batches, encoder)
        changed_batch = deepcopy(original)
        changed_batch["passages"][0]["text"] = "forged"
        with self.assertRaises(ValueError):
            combine_drafts([(changed_batch, records)], encoder)
        with self.assertRaises(ValueError):
            combine_drafts([(original, records * 4)], encoder)

    def test_combined_batches_keep_metadata_disagreement_visible(self):
        raw = b"<p>Synthetic filing text</p>"
        earlier = [(observation(raw), raw)]
        later = [(observation(raw, observed_at="2026-11-04T10:00:00Z", report_date="2025-06-30"), raw)]
        encoder = FakeEncoder()
        combined = combine_drafts([(draft_release(earlier, encoder), earlier),
                                   (draft_release(later, encoder), later)], encoder)
        document = combined["manifest"]["documents"][0]
        self.assertEqual(len(document["observations"]), 2)
        self.assertTrue(document["metadata_conflict"])

    def test_repeated_bytes_share_passages_and_keep_observations(self):
        raw = b"<html><body><p>Synthetic company filing text</p></body></html>"
        first = observation(raw)
        again = observation(raw, observed_at="2026-11-04T10:00:00Z")
        with patch("marketlens_ingest.release.derive_passages", wraps=derive_passages) as derive:
            draft = draft_release([(first, raw), (again, raw)], FakeEncoder())
        self.assertEqual(derive.call_count, 1)
        self.assertFalse(draft["manifest"]["activation_permitted"])
        self.assertEqual(draft["manifest"]["document_versions"], 1)
        self.assertEqual(len(draft["manifest"]["documents"][0]["observations"]), 2)
        self.assertFalse(draft["manifest"]["documents"][0]["metadata_conflict"])
        self.assertEqual(draft["manifest"]["passage_count"], 1)
        self.assertEqual(draft["manifest_sha256"],
                         draft_release([(again, raw), (first, raw)], FakeEncoder())["manifest_sha256"])
        once = draft_release([(first, raw)], FakeEncoder())
        repeated = draft_release([(first, raw), (first, raw)], FakeEncoder())
        self.assertEqual(once["manifest_sha256"], repeated["manifest_sha256"])
        self.assertEqual(len(repeated["manifest"]["documents"][0]["observations"]), 1)

    def test_metadata_conflict_is_retained_without_selecting_a_winner(self):
        raw = b"<p>Synthetic company filing text</p>"
        first = observation(raw)
        changed = observation(raw, observed_at="2026-11-04T10:00:00Z", report_date="2025-06-30")
        draft = draft_release([(first, raw), (changed, raw)], FakeEncoder())
        self.assertTrue(draft["manifest"]["documents"][0]["metadata_conflict"])
        self.assertFalse(draft["manifest"]["activation_permitted"])

    def test_revisions_are_separate_and_batch_limit_is_enforced(self):
        first = b"<p>Original synthetic filing text</p>"
        revised = b"<p>Revised synthetic filing text</p>"
        draft = draft_release([(observation(first), first), (observation(revised), revised)], FakeEncoder())
        self.assertEqual(draft["manifest"]["document_versions"], 2)
        with self.assertRaises(ValueError):
            draft_release([(observation(first), first)] * 4, FakeEncoder())
        with self.assertRaises(ValueError):
            draft_release([(observation(first), revised)], FakeEncoder())

    def test_draft_verification_rejects_modified_content_and_activation_flag(self):
        raw = b"<p>Synthetic company filing text</p>"
        records = [(observation(raw), raw)]
        draft = draft_release(records, FakeEncoder())
        verify_draft(draft, records, FakeEncoder())
        for change in ("passage", "window", "activation", "count_type", "token_type"):
            modified = deepcopy(draft)
            if change == "passage":
                modified["passages"][0]["text"] = "altered"
            elif change == "window":
                modified["windows"][0]["token_ids"][0] += 1
            elif change == "activation":
                modified["manifest"]["activation_permitted"] = True
            elif change == "count_type":
                modified["manifest"]["document_versions"] = True
            else:
                modified["windows"][0]["token_ids"][0] = True
            with self.subTest(change=change), self.assertRaises(ValueError):
                verify_draft(modified, records, FakeEncoder())


if __name__ == "__main__":
    unittest.main()
