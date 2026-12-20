"""Synthetic reference-link checks; none of the candidates are verified facts."""

import unittest

from marketlens_ingest.catalog import identify_document, observe_document
from marketlens_ingest.facts import link_fact_candidates


def observation(raw):
    key = identify_document("1878848", "0001878848-25-000063", "iren-20250630.htm")
    return observe_document(key, raw, ticker="IREN", form="10-K", filing_date="2025-08-28",
                            observed_at="2026-11-03T10:00:00Z")


class CandidateLinkTests(unittest.TestCase):
    def test_links_same_document_context_and_unit_without_validating_fact(self):
        raw = (b"<ix:resources><xbrli:context id='c1'><xbrli:period><xbrli:instant>2025-06-30"
               b"</xbrli:instant></xbrli:period></xbrli:context><xbrli:unit id='u1'>"
               b"<xbrli:measure>iso4217:USD</xbrli:measure></xbrli:unit></ix:resources>"
               b"<table><tr><td>Revenue</td><td><ix:nonFraction name='us:Revenue' contextRef='c1' "
               b"unitRef='u1'>123</ix:nonFraction></td></tr></table>")
        result = link_fact_candidates(raw, observation(raw))
        self.assertEqual(len(result["links"]), 1)
        link = result["links"][0]
        self.assertEqual((link["context_reference"], link["unit_reference"]), ("found", "found"))
        self.assertEqual(link["fact_validation"], "not_performed")
        self.assertFalse(result["tables"][0]["visibility_verified"])
        self.assertFalse(result["tables"][0]["header_context_verified"])

    def test_missing_wrong_kind_and_unsupported_attributes_are_not_promoted(self):
        raw = (b"<xbrli:unit id='u1'><xbrli:measure>iso4217:USD</xbrli:measure></xbrli:unit>"
               b"<table><tr><td><ix:nonFraction contextRef='u1' unitRef='missing' format='ixt:num-dot-decimal' "
               b"continuedAt='later'>123</ix:nonFraction></td></tr></table>")
        link = link_fact_candidates(raw, observation(raw))["links"][0]
        self.assertEqual((link["context_reference"], link["unit_reference"]), ("missing", "missing"))
        self.assertEqual((link["transformation"], link["continuation"]), ("unsupported", "unsupported"))
        self.assertEqual(link["fact_validation"], "not_performed")

    def test_duplicate_resources_and_wrong_bytes_fail_closed(self):
        raw = b"<xbrli:unit id='x'></xbrli:unit><xbrli:context id='x'></xbrli:context>"
        with self.assertRaises(ValueError):
            link_fact_candidates(raw, observation(raw))
        valid = b"<table><tr><td>Value</td></tr></table>"
        with self.assertRaises(ValueError):
            link_fact_candidates(valid + b"changed", observation(valid))


if __name__ == "__main__":
    unittest.main()
