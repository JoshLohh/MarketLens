"""Strict synthetic XML context/unit checks; no financial fact validation."""

import unittest

from marketlens_ingest.catalog import identify_document, observe_document
from marketlens_ingest.resource_validation import validate_xml_resources


PREFIX = (b'<root xmlns:xbrli="http://www.xbrl.org/2003/instance" '
          b'xmlns:xbrldi="http://xbrl.org/2006/xbrldi" '
          b'xmlns:iso4217="http://www.xbrl.org/2003/iso4217" '
          b'xmlns:ex="https://example.org/taxonomy">')
SUFFIX = b"</root>"


def observation(raw):
    key = identify_document("1878848", "0001878848-25-000063", "iren-20250630.htm")
    return observe_document(key, raw, ticker="IREN", form="10-K", filing_date="2025-08-28",
                            observed_at="2026-11-03T10:00:00Z")


def context(identifier=b"0001878848", extra=b""):
    return (b'<xbrli:context id="c1"><xbrli:entity><xbrli:identifier scheme="http://www.sec.gov/CIK">' +
            identifier + b'</xbrli:identifier>' + extra + b'</xbrli:entity><xbrli:period>'
            b'<xbrli:startDate>2024-07-01</xbrli:startDate><xbrli:endDate>2025-06-30</xbrli:endDate>'
            b'</xbrli:period></xbrli:context>')


class StrictResourceTests(unittest.TestCase):
    def test_same_date_duration_is_one_inclusive_day(self):
        raw = PREFIX + context().replace(b"2024-07-01", b"2025-06-30") + SUFFIX
        resource = validate_xml_resources(raw, observation(raw))["contexts"][0]
        self.assertEqual(resource["status"], "structurally_checked")
        self.assertEqual(resource["period"],
                         {"kind": "duration", "start": "2025-06-30", "end": "2025-06-30"})

    def test_validates_context_company_period_dimension_and_simple_unit_only(self):
        dimension = (b'<xbrli:segment><xbrldi:explicitMember dimension="ex:Region">ex:All'
                     b'</xbrldi:explicitMember></xbrli:segment>')
        raw = PREFIX + context(extra=dimension) + (b'<xbrli:unit id="u1"><xbrli:measure>iso4217:USD'
                                                   b'</xbrli:measure></xbrli:unit>') + SUFFIX
        result = validate_xml_resources(raw, observation(raw))
        self.assertEqual(result["fact_validation"], "not_performed")
        self.assertEqual(result["contexts"][0]["status"], "structurally_checked")
        self.assertEqual(result["contexts"][0]["period"],
                         {"kind": "duration", "start": "2024-07-01", "end": "2025-06-30"})
        self.assertEqual(result["contexts"][0]["dimensions"],
                         [(("https://example.org/taxonomy", "Region"), ("https://example.org/taxonomy", "All"))])
        self.assertEqual(result["units"][0]["unit"], {"kind": "currency", "code": "USD"})
        self.assertEqual(result["units"][0]["status"], "structurally_checked")

    def test_wrong_company_unknown_dimension_and_unit_are_unsupported(self):
        dimension = (b'<xbrli:segment><xbrldi:explicitMember dimension="missing:Axis">missing:Member'
                     b'</xbrldi:explicitMember></xbrli:segment>')
        raw = PREFIX + context(identifier=b"0001513845", extra=dimension) + (
            b'<xbrli:unit id="u1"><xbrli:measure>missing:USD</xbrli:measure></xbrli:unit>') + SUFFIX
        result = validate_xml_resources(raw, observation(raw))
        self.assertEqual(result["contexts"][0]["status"], "unsupported")
        self.assertIn("company_identity", result["contexts"][0]["reasons"])
        self.assertIn("dimensions", result["contexts"][0]["reasons"])
        self.assertEqual(result["units"][0]["status"], "unsupported")
        unknown = PREFIX + (b'<xbrli:unit id="u1"><xbrli:measure>iso4217:ZZZ'
                            b'</xbrli:measure></xbrli:unit>') + SUFFIX
        self.assertEqual(validate_xml_resources(unknown, observation(unknown))["units"][0]["status"],
                         "unsupported")

    def test_invalid_context_structure_and_spoofed_namespace_are_not_validated(self):
        bad = (b'<xbrli:context id="c1"><xbrli:entity><xbrli:identifier scheme="http://www.sec.gov/CIK">'
               b'0001878848</xbrli:identifier></xbrli:entity><xbrli:period><xbrli:instant>2025-06-30'
               b'</xbrli:instant></xbrli:period><xbrli:segment><xbrldi:explicitMember dimension="ex:A">'
               b'ex:B</xbrldi:explicitMember></xbrli:segment></xbrli:context>')
        raw = PREFIX + bad + SUFFIX
        result = validate_xml_resources(raw, observation(raw))
        self.assertEqual(result["contexts"][0]["status"], "unsupported")
        self.assertIn("unsupported_structure", result["contexts"][0]["reasons"])
        spoofed = b'<root xmlns:xbrli="https://evil.example"><xbrli:context id="c1"/></root>'
        self.assertEqual(validate_xml_resources(spoofed, observation(spoofed))["contexts"], [])

    def test_dtd_duplicate_id_and_invalid_xml_fail_closed(self):
        examples = [b'<!DOCTYPE root [<!ENTITY x "hello">]><root>&x;</root>',
                    PREFIX + context() + context() + SUFFIX,
                    PREFIX + b'<xbrli:context id="c1">' + SUFFIX,
                    PREFIX + b'<xbrli:context id="1:c"/>' + SUFFIX,
                    PREFIX + b'<xbrli:unit id="c:1"/>' + SUFFIX]
        for raw in examples:
            with self.subTest(raw=raw[:40]), self.assertRaises(ValueError):
                validate_xml_resources(raw, observation(raw))
