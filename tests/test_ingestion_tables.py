"""Synthetic visible-table extraction; candidates are not checked facts."""

import unittest

from marketlens_ingest.catalog import identify_document, observe_document
from marketlens_ingest.tables import extract_table_candidates


def observation(raw):
    key = identify_document("1878848", "0001878848-25-000063", "iren-20250630.htm")
    return observe_document(key, raw, ticker="IREN", form="10-K", filing_date="2025-08-28",
                            observed_at="2026-11-03T10:00:00Z")


class TableCandidateTests(unittest.TestCase):
    def test_retains_rows_cells_and_visible_tag_as_unverified_candidate(self):
        raw = (b"<html><body><table><tr><td>Year ended 2025</td></tr><tr><td>Revenue</td>"
               b"<td><ix:nonFraction name='us-gaap:Revenues' contextRef='c1' unitRef='usd' scale='3'>"
               b"123</ix:nonFraction></td></tr></table></body></html>")
        table = extract_table_candidates(raw, observation(raw))[0]
        self.assertFalse(table["header_context_verified"])
        self.assertFalse(table["visibility_verified"])
        self.assertEqual(table["fact_validation"], "not_performed")
        self.assertEqual(table["rows"][0]["cells"][0]["text"], "Year ended 2025")
        cell = table["rows"][1]["cells"][1]
        self.assertEqual(cell["text"], "123")
        self.assertEqual(cell["facts"][0]["attributes"]["contextref"], "c1")
        self.assertEqual(cell["facts"][0]["candidate_text"], "123")

    def test_hidden_facts_are_not_candidates_and_complex_tables_are_flagged(self):
        raw = (b"<table><tr><td>Visible <span style='display:none'>"
               b"<ix:nonFraction contextRef='secret'>42</ix:nonFraction></span></td>"
               b"<td colspan='2'>Other</td></tr></table>")
        table = extract_table_candidates(raw, observation(raw))[0]
        self.assertTrue(table["ambiguous_structure"])
        self.assertEqual(table["rows"][0]["cells"][0]["facts"], [])
        self.assertNotIn("42", table["rows"][0]["cells"][0]["text"])

    def test_nested_or_incomplete_tables_fail_closed(self):
        raw = b"<table><tr><td>Outer<table><tr><td>Inner</td></tr></table></td></tr></table>"
        self.assertTrue(extract_table_candidates(raw, observation(raw))[0]["ambiguous_structure"])
        broken = b"<table><tr><td>Unclosed"
        with self.assertRaises(ValueError):
            extract_table_candidates(broken, observation(broken))
        with self.assertRaises(ValueError):
            extract_table_candidates(raw + b"changed", observation(raw))

    def test_common_hidden_styles_and_cells_without_rows(self):
        raw = (b"<table><td>Missing row</td><tr><td aria-hidden><span style='visibility:hidden'>"
               b"Hidden</span>Visible</td></tr></table>")
        table = extract_table_candidates(raw, observation(raw))[0]
        self.assertTrue(table["ambiguous_structure"])
        self.assertEqual(table["rows"][0]["cells"][0]["text"], "Visible")

    def test_css_visibility_and_duplicate_attributes_are_never_trusted(self):
        raw = (b"<style>.hide{display:none}</style><table><tr><td><span class='hide'>"
               b"Hidden by stylesheet</span></td><td><ix:nonFraction contextRef='a' "
               b"contextRef='b'>42</ix:nonFraction></td></tr></table>")
        table = extract_table_candidates(raw, observation(raw))[0]
        self.assertFalse(table["visibility_verified"])
        self.assertFalse(table["header_context_verified"])
        self.assertTrue(table["ambiguous_structure"])
        self.assertEqual(table["fact_validation"], "not_performed")


if __name__ == "__main__":
    unittest.main()
