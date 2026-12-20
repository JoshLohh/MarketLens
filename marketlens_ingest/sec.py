"""Construct bounded SEC request plans without making network requests.

The separate transport implements bounded attempts, but the plan/CLI do not
execute it. Live requests still require an explicit disclosed request list.
"""

from __future__ import annotations

from datetime import date
import json
import re

from .catalog import COMPANY_CIKS, FORMS, identify_document


def _cik(ticker: str) -> str:
    if not isinstance(ticker, str) or ticker not in COMPANY_CIKS:
        raise ValueError("Select one covered company")
    return COMPANY_CIKS[ticker]


def submissions_url(ticker: str) -> str:
    """Build the official submissions metadata URL for one covered issuer."""
    return f"https://data.sec.gov/submissions/CIK{_cik(ticker)}.json"


def older_submissions_url(ticker: str, filename: str) -> str:
    """Accept only an older submissions filename belonging to the same CIK."""
    cik = _cik(ticker)
    if (not isinstance(filename, str)
            or not re.fullmatch(rf"CIK{cik}-submissions-[0-9]{{3}}\.json", filename, re.ASCII)):
        raise ValueError("Invalid older submissions filename")
    return "https://data.sec.gov/submissions/" + filename


def accession_index_url(ticker: str, accession: str) -> str:
    """Construct the accession directory listing URL from validated identifiers."""
    cik = _cik(ticker)
    key = identify_document(cik, accession, "index.html")
    return (f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/"
            f"{key['accession'].replace('-', '')}/index.json")


def document_url(ticker: str, accession: str, filename: str) -> str:
    """Construct a filing document URL; no caller-supplied URL is accepted."""
    return identify_document(_cik(ticker), accession, filename)["sec_url"]


def discovery_plan(ticker: str, forms: list[str], start: str, end: str) -> dict:
    """Describe a bounded metadata lookup without authorizing or executing it."""
    url = submissions_url(ticker)
    if (not isinstance(forms, list) or not forms or len(forms) > len(FORMS) * 2
            or any(not isinstance(form, str) or form.removesuffix("/A") not in FORMS for form in forms)
            or len(set(forms)) != len(forms)):
        raise ValueError("Select distinct supported filing forms")
    try:
        start_date = date.fromisoformat(start)
        end_date = date.fromisoformat(end)
    except (TypeError, ValueError):
        raise ValueError("Discovery dates must be ISO dates") from None
    if start_date.isoformat() != start or end_date.isoformat() != end or start_date > end_date:
        raise ValueError("Discovery date range is invalid")
    return {"ticker": ticker, "cik": _cik(ticker), "forms": sorted(forms),
            "start_date": start, "end_date": end, "inclusive_date_span_days": (end_date - start_date).days + 1,
            "initial_url": url,
            "max_attempts": 30, "max_retries_per_url": 2, "max_response_bytes": 40_000_000,
            "max_metadata_bytes": 5_000_000, "max_seconds_per_url": 120,
            "max_batch_seconds": 600, "sec_request_fee_usd": "0",
            "byte_budget_basis": "response bodies; uncertain attempts charged at full per-response cap plus probe",
            "network_visibility": "SEC can observe request metadata and the network address",
            "coverage": "not guaranteed; older metadata files may be needed and the attempt cap may stop discovery",
            "local_resource_limits": "small synthetic encoder check passed; filing-scale resources remain unverified",
            "filing_bodies_downloaded": False,
            "authorization": "not granted", "transport_available": True, "execution_wired": False}


def parse_recent_submissions(raw: bytes, ticker: str, forms: list[str], start: str, end: str) -> dict:
    """Select candidate records from supplied SEC submissions JSON, offline.

    These are discovery leads, not downloaded documents or verified reporting
    periods. Older submission files and complete date-range coverage are not
    resolved here. No network request is made.
    """
    plan = discovery_plan(ticker, forms, start, end)
    if not isinstance(raw, bytes) or not 0 < len(raw) <= plan["max_metadata_bytes"]:
        raise ValueError("Submissions metadata exceeds its byte limit")

    def unique_pairs(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("Duplicate JSON key in submissions metadata")
            result[key] = value
        return result

    try:
        metadata = json.loads(raw, object_pairs_hook=unique_pairs,
                              parse_constant=lambda value: (_ for _ in ()).throw(ValueError("Invalid JSON number")))
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise ValueError("Invalid submissions metadata JSON") from None
    if not isinstance(metadata, dict):
        raise ValueError("Invalid submissions metadata")
    cik = metadata.get("cik")
    if type(cik) is int:
        cik = str(cik)
    if (not isinstance(cik, str) or not re.fullmatch(r"[0-9]{1,10}", cik, re.ASCII)
            or cik.zfill(10) != plan["cik"]):
        raise ValueError("Submissions metadata belongs to a different company")
    filings = metadata.get("filings")
    recent = filings.get("recent") if isinstance(filings, dict) else None
    if not isinstance(recent, dict):
        raise ValueError("Missing recent submissions")
    fields = ("accessionNumber", "filingDate", "reportDate", "primaryDocument", "form")
    columns = [recent.get(field) for field in fields]
    if (any(not isinstance(column, list) for column in columns)
            or len(columns[0]) > 100_000 or any(len(column) != len(columns[0]) for column in columns)):
        raise ValueError("Invalid submissions columns")
    acceptance = recent.get("acceptanceDateTime")
    if acceptance is None:
        acceptance = [None] * len(columns[0])
    if not isinstance(acceptance, list) or len(acceptance) != len(columns[0]):
        raise ValueError("Invalid acceptance time column")
    candidates, seen = [], set()
    for accession, filing_date, report_date, filename, form, accepted in zip(*columns, acceptance):
        if not isinstance(form, str) or not isinstance(filing_date, str):
            raise ValueError("Invalid submission form or date")
        try:
            parsed = date.fromisoformat(filing_date)
        except ValueError:
            raise ValueError("Invalid submission filing date") from None
        if parsed.isoformat() != filing_date:
            raise ValueError("Invalid submission filing date")
        if form not in forms or not start <= filing_date <= end:
            continue
        if accepted is not None and (not isinstance(accepted, str) or len(accepted) > 64):
            raise ValueError("Invalid submission acceptance time")
        key = identify_document(plan["cik"], accession, filename)
        if key["document_id"] in seen:
            raise ValueError("Duplicate submission document")
        seen.add(key["document_id"])
        if report_date == "":
            report_date = None
        if report_date is not None:
            try:
                parsed_report = date.fromisoformat(report_date)
            except (TypeError, ValueError):
                raise ValueError("Invalid submission report date") from None
            if parsed_report.isoformat() != report_date:
                raise ValueError("Invalid submission report date")
        candidates.append({**key, "ticker": ticker, "form": form, "filing_date": filing_date,
                           "report_date": report_date, "acceptance_raw": accepted, "reporting_period": None})
    return {"ticker": ticker, "candidates": candidates, "coverage": "recent metadata only; not guaranteed",
            "reporting_period_status": "not verified", "network_requests": 0}
