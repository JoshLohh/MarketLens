"""Offline passage provenance checks using synthetic HTML."""

import unittest

from marketlens_ingest.catalog import identify_document, observe_document
from marketlens_ingest.passages import derive_passages


class PassageTests(unittest.TestCase):
    def setUp(self):
        self.raw = (b"<html><head><title>Hidden title</title></head><body>"
                    b"<p>Company financial highlights</p><table><tr><td>Revenue</td>"
                    b"<td>123</td></tr></table><div style='display:none'>Secret text</div></body></html>")
        self.key = identify_document("1878848", "0001878848-25-000063", "iren-20250630.htm")
        self.observation = observe_document(self.key, self.raw, ticker="IREN", form="10-K",
                                            filing_date="2025-08-28", observed_at="2026-11-03T10:00:00Z")

    def test_passages_are_stable_and_bound_to_source_version(self):
        first = derive_passages(self.raw, self.observation)
        self.assertEqual(first, derive_passages(self.raw, self.observation))
        self.assertTrue(first)
        self.assertTrue(all(item["version_id"] == self.observation["version_id"] for item in first))
        self.assertTrue(all(len(item["text"]) <= 900 for item in first))
        text = " ".join(item["text"] for item in first)
        self.assertIn("Revenue", text)
        self.assertIn("123", text)
        self.assertNotIn("Secret text", text)

    def test_changed_bytes_change_passage_identity(self):
        changed = self.raw.replace(b"123", b"124")
        other = observe_document(self.key, changed, ticker="IREN", form="10-K",
                                 filing_date="2025-08-28", observed_at="2026-11-03T10:00:00Z")
        self.assertNotEqual(derive_passages(self.raw, self.observation)[0]["chunk_id"],
                            derive_passages(changed, other)[0]["chunk_id"])
        with self.assertRaises(ValueError):
            derive_passages(changed, self.observation)

    def test_rejects_forged_metadata_and_empty_visible_content(self):
        with self.assertRaises(ValueError):
            derive_passages(self.raw, {**self.observation, "ticker": "NBIS"})
        hidden = b"<html><head><title>Hidden title</title></head><body><script>secret</script></body></html>"
        observation = observe_document(self.key, hidden, ticker="IREN", form="10-K",
                                       filing_date="2025-08-28", observed_at="2026-11-03T10:00:00Z")
        with self.assertRaises(ValueError):
            derive_passages(hidden, observation)


if __name__ == "__main__":
    unittest.main()
