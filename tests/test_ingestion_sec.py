"""Offline URL and discovery-plan checks; this module makes no SEC calls."""

import unittest
from contextlib import redirect_stdout
from io import StringIO
import json

from marketlens_ingest.__main__ import main
from marketlens_ingest.sec import (accession_index_url, discovery_plan, document_url,
                                   older_submissions_url, parse_recent_submissions, submissions_url)


class SecPlanTests(unittest.TestCase):
    def test_parse_recent_submissions_filters_and_retains_source_dates(self):
        recent = {"accessionNumber": ["0001878848-25-000063", "0001878848-24-000001"],
                  "filingDate": ["2025-08-28", "2024-08-28"], "reportDate": ["2025-06-30", ""],
                  "primaryDocument": ["iren.htm", "older.htm"], "form": ["10-K", "10-K"],
                  "acceptanceDateTime": ["2025-08-28T12:34:56.000Z", "2024-08-28T12:00:00.000Z"]}
        raw = json.dumps({"cik": 1878848, "filings": {"recent": recent}}).encode()
        result = parse_recent_submissions(raw, "IREN", ["10-K"], "2025-01-01", "2025-12-31")
        self.assertEqual(len(result["candidates"]), 1)
        candidate = result["candidates"][0]
        self.assertEqual(candidate["report_date"], "2025-06-30")
        self.assertIsNone(candidate["reporting_period"])
        self.assertEqual(candidate["acceptance_raw"], "2025-08-28T12:34:56.000Z")
        self.assertTrue(candidate["sec_url"].endswith("/iren.htm"))
        self.assertIn("not guaranteed", result["coverage"])
        self.assertEqual(result["network_requests"], 0)

    def test_parse_recent_submissions_rejects_bad_identity_and_structure(self):
        recent = {"accessionNumber": ["0001878848-25-000063"], "filingDate": ["2025-08-28"],
                  "reportDate": ["2025-06-30"], "primaryDocument": ["iren.htm"], "form": ["10-K"]}
        for raw in (json.dumps({"cik": 1780312, "filings": {"recent": recent}}).encode(),
                    b'{"cik":1878848,"cik":1878848}',
                    json.dumps({"cik": 1878848, "filings": {"recent": {**recent, "form": []}}}).encode(),
                    json.dumps({"cik": 1878848, "filings": {"recent": {**recent, "primaryDocument": ["../x.htm"]}}}).encode()):
            with self.subTest(raw=raw[:80]), self.assertRaises(ValueError):
                parse_recent_submissions(raw, "IREN", ["10-K"], "2025-01-01", "2025-12-31")

    def test_urls_are_constructed_from_the_covered_company(self):
        self.assertEqual(submissions_url("IREN"), "https://data.sec.gov/submissions/CIK0001878848.json")
        self.assertEqual(older_submissions_url("IREN", "CIK0001878848-submissions-001.json"),
                         "https://data.sec.gov/submissions/CIK0001878848-submissions-001.json")
        self.assertEqual(accession_index_url("IREN", "0001878848-25-000063"),
                         "https://www.sec.gov/Archives/edgar/data/1878848/000187884825000063/index.json")
        self.assertEqual(document_url("IREN", "0001878848-25-000063", "iren-20250630.htm"),
                         "https://www.sec.gov/Archives/edgar/data/1878848/000187884825000063/iren-20250630.htm")

    def test_rejects_foreign_or_hostile_identifiers(self):
        for filename in ("CIK0001513845-submissions-001.json", "../CIK0001878848-submissions-001.json",
                         "CIK0001878848-submissions-001.json?x=1"):
            with self.subTest(filename=filename), self.assertRaises(ValueError):
                older_submissions_url("IREN", filename)
        with self.assertRaises(ValueError):
            document_url("IREN", "0001878848-25-000063", "x.htm#fragment")
        with self.assertRaises(ValueError):
            submissions_url("OTHER")

    def test_discovery_plan_discloses_limits_and_does_not_authorize_requests(self):
        plan = discovery_plan("IREN", ["10-K", "10-Q"], "2025-01-01", "2025-12-31")
        self.assertEqual(plan["max_attempts"], 30)
        self.assertEqual(plan["max_response_bytes"], 40_000_000)
        self.assertEqual(plan["inclusive_date_span_days"], 365)
        self.assertIn("not guaranteed", plan["coverage"])
        self.assertEqual(plan["authorization"], "not granted")
        self.assertTrue(plan["transport_available"])
        self.assertFalse(plan["execution_wired"])
        with self.assertRaises(ValueError):
            discovery_plan("IREN", ["10-K"], "2025-12-31", "2025-01-01")

    def test_offline_cli_prints_plan_without_authorizing_transport(self):
        output = StringIO()
        with redirect_stdout(output):
            result = main(["plan-discovery", "--ticker", "IREN", "--form", "10-K",
                           "--from-date", "2025-01-01", "--to-date", "2025-12-31"])
        plan = json.loads(output.getvalue())
        self.assertEqual(result, 0)
        self.assertEqual(plan["authorization"], "not granted")
        self.assertTrue(plan["transport_available"])
        self.assertFalse(plan["execution_wired"])
        self.assertFalse(plan["filing_bodies_downloaded"])


if __name__ == "__main__":
    unittest.main()
