"""Offline source-identity and revision contracts; no SEC requests."""

import unittest

from marketlens_ingest.catalog import classify_revision, identify_document, observe_document


class CatalogTests(unittest.TestCase):
    def setUp(self):
        self.key = identify_document("1878848", "0001878848-25-000063", "iren-20250630.htm")

    def observe(self, raw=b"first version", **overrides):
        options = {"ticker": "IREN", "form": "10-K", "filing_date": "2025-08-28",
                   "observed_at": "2026-11-03T10:00:00+00:00", "report_date": "2025-06-30"}
        options.update(overrides)
        return observe_document(self.key, raw, **options)

    def test_identity_normalizes_cik_and_constructs_official_url(self):
        self.assertEqual(self.key, identify_document("0001878848", "0001878848-25-000063", "iren-20250630.htm"))
        self.assertEqual(self.key["sec_url"],
                         "https://www.sec.gov/Archives/edgar/data/1878848/000187884825000063/iren-20250630.htm")

    def test_repeated_bytes_and_changed_bytes_have_distinct_versions(self):
        first = self.observe()
        again = self.observe(observed_at="2026-11-04T10:00:00+00:00")
        changed = self.observe(b"second version")
        self.assertEqual(classify_revision(first, again), "same_version")
        self.assertEqual(classify_revision(first, changed), "changed_bytes")
        self.assertNotEqual(first["version_id"], changed["version_id"])

    def test_same_bytes_in_different_documents_keep_provenance(self):
        first = self.observe()
        other_key = identify_document("1878848", "0001878848-25-000064", "iren-20250630.htm")
        other = observe_document(other_key, b"first version", ticker="IREN", form="10-K/A",
                                 filing_date="2025-09-01", observed_at="2026-11-03T10:00:00Z",
                                 amends_accession=self.key["accession"])
        self.assertEqual(classify_revision(first, other), "different_document")
        self.assertEqual(other["amends_accession"], self.key["accession"])
        self.assertNotEqual(first["version_id"], other["version_id"])

    def test_rejects_untrusted_filenames_and_inconsistent_identity(self):
        for filename in ("../secret.htm", "x%2fsecret.htm", "//evil.htm", "x..html", "x.htm?x=1"):
            with self.subTest(filename=filename), self.assertRaises(ValueError):
                identify_document("1878848", "0001878848-25-000063", filename)
        bad = {**self.key, "sec_url": "https://example.org/filing.htm"}
        with self.assertRaises(ValueError):
            observe_document(bad, b"text", ticker="IREN", form="10-K", filing_date="2025-08-28",
                             observed_at="2026-11-03T10:00:00Z")

    def test_company_time_date_and_identity_are_checked(self):
        for overrides in ({"ticker": "NBIS"}, {"observed_at": "2026-11-03T10:00:00"},
                          {"filing_date": "20250828"}, {"form": "10-K/A/A"}):
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                self.observe(**overrides)
        forged = {**self.observe(), "version_id": "0" * 64}
        with self.assertRaises(ValueError):
            classify_revision(self.observe(), forged)
        wrong_company = {**self.observe(), "ticker": "NBIS", "company": "Nebius Group"}
        with self.assertRaises(ValueError):
            classify_revision(self.observe(), wrong_company)

    def test_report_date_does_not_imply_the_financial_reporting_period(self):
        observation = self.observe()
        self.assertEqual(observation["report_date"], "2025-06-30")
        self.assertIsNone(observation["reporting_period"])
        with self.assertRaises(ValueError):
            self.observe(reporting_period="FY 2025")
        supported = self.observe(reporting_period="FY 2025", period_locator="table 1 header")
        self.assertEqual(supported["period_locator"], "table 1 header")

    def test_acceptance_time_preserves_raw_and_only_normalizes_known_timezones(self):
        observation = self.observe(acceptance_raw="2025-08-28T16:11:57.123-04:00")
        self.assertEqual(observation["acceptance_raw"], "2025-08-28T16:11:57.123-04:00")
        self.assertEqual(observation["acceptance_utc"], "2025-08-28T20:11:57.123000Z")
        self.assertEqual(observation["acceptance_precision"], "fractional:3")
        unknown = self.observe(acceptance_raw="20250828201157")
        self.assertIsNone(unknown["acceptance_utc"])
        self.assertIsNone(unknown["acceptance_precision"])


if __name__ == "__main__":
    unittest.main()
