"""Synthetic context/unit extraction; outputs are unverified candidates."""

import unittest

from marketlens_ingest.catalog import identify_document, observe_document
from marketlens_ingest.xbrl import extract_resource_candidates


def observation(raw):
    key = identify_document("1878848", "0001878848-25-000063", "iren-20250630.htm")
    return observe_document(key, raw, ticker="IREN", form="10-K", filing_date="2025-08-28",
                            observed_at="2026-11-03T10:00:00Z")


class ResourceCandidateTests(unittest.TestCase):
    def test_collects_context_period_dimension_and_unit_without_asserting_validity(self):
        raw = (b"<html><body><ix:resources><xbrli:context id='c1'><xbrli:entity>"
               b"<xbrli:identifier scheme='http://www.sec.gov/CIK'>0001878848</xbrli:identifier>"
               b"<xbrli:segment><xbrldi:explicitMember dimension='us:Region'>us:All</xbrldi:explicitMember>"
               b"</xbrli:segment></xbrli:entity><xbrli:period><xbrli:startDate>2024-07-01</xbrli:startDate>"
               b"<xbrli:endDate>2025-06-30</xbrli:endDate></xbrli:period></xbrli:context>"
               b"<xbrli:unit id='u1'><xbrli:measure>iso4217:USD</xbrli:measure></xbrli:unit>"
               b"</ix:resources></body></html>")
        resources = extract_resource_candidates(raw, observation(raw))
        self.assertEqual([(item["kind"], item["id"]) for item in resources], [("context", "c1"), ("unit", "u1")])
        self.assertTrue(all(item["validation_status"] == "not_performed" for item in resources))
        context_text = [element["text"] for element in resources[0]["elements"]]
        self.assertIn("2025-06-30", context_text)
        self.assertIn("us:All", context_text)
        self.assertEqual(resources[1]["elements"][0]["text"], "iso4217:USD")

    def test_duplicate_ids_attributes_and_malformed_resources_fail_closed(self):
        examples = [b"<xbrli:context id='x'></xbrli:context><xbrli:unit id='x'></xbrli:unit>",
                    b"<xbrli:context id='x' id='y'></xbrli:context>",
                    b"<xbrli:context id='x'><xbrli:period></xbrli:context>",
                    b"<xbrli:context id='x'><xbrli:period>"]
        for raw in examples:
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                extract_resource_candidates(raw, observation(raw))

    def test_rejects_wrong_source_bytes_and_ignores_non_resource_tags(self):
        raw = b"<p>Filing text without inline resources</p>"
        self.assertEqual(extract_resource_candidates(raw, observation(raw)), [])
        with self.assertRaises(ValueError):
            extract_resource_candidates(raw + b"changed", observation(raw))


if __name__ == "__main__":
    unittest.main()
