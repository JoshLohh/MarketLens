"""Source identities and observations for the separate filing library.

These pure functions perform no network or filesystem operations.  A document
identity is distinct from a particular observation of its bytes.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
import hashlib
import json
import re


COMPANIES = {"NBIS": "Nebius Group", "IREN": "IREN", "ASTS": "AST SpaceMobile"}
COMPANY_CIKS = {"NBIS": "0001513845", "IREN": "0001878848", "ASTS": "0001780312"}
FORMS = {"20-F", "6-K", "10-K", "10-Q", "8-K"}
_ACCESSION = re.compile(r"[0-9]{10}-[0-9]{2}-[0-9]{6}\Z", re.ASCII)
_FILENAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,175}\.(?:htm|html)\Z", re.ASCII)
MAX_DOCUMENT_BYTES = 6_000_000


def _fingerprint(value: object) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"),
                         ensure_ascii=True, allow_nan=False).encode("ascii")
    return hashlib.sha256(encoded).hexdigest()


def identify_document(cik: str, accession: str, filename: str) -> dict:
    """Return a stable document key and its constructed official SEC URL."""
    if not isinstance(cik, str) or not re.fullmatch(r"[0-9]{1,10}", cik, re.ASCII) or int(cik) == 0:
        raise ValueError("CIK must contain one to ten digits and be nonzero")
    if not isinstance(accession, str) or not _ACCESSION.fullmatch(accession):
        raise ValueError("Invalid SEC accession")
    if (not isinstance(filename, str) or not _FILENAME.fullmatch(filename)
            or ".." in filename):
        raise ValueError("Invalid SEC HTML document basename")
    canonical_cik = cik.zfill(10)
    key = {"cik": canonical_cik, "accession": accession, "filename": filename}
    return {**key, "document_id": _fingerprint(key),
            "sec_url": (f"https://www.sec.gov/Archives/edgar/data/{int(canonical_cik)}/"
                        f"{accession.replace('-', '')}/{filename}")}


def _iso_date(value: str | None, name: str, *, optional: bool = False) -> str | None:
    if value is None and optional:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{name} must be an ISO date")
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise ValueError(f"{name} must be an ISO date") from None
    if parsed.isoformat() != value:
        raise ValueError(f"{name} must be an ISO date")
    return value


def _normalize_acceptance(value: str | None) -> tuple[str | None, str | None]:
    """Normalize only timestamps with an explicit timezone and known precision."""
    if value is None:
        return None, None
    match = re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
                         r"(?:\.([0-9]{1,6}))?(?:Z|[+-][0-9]{2}:[0-9]{2})", value, re.ASCII)
    if match is None:
        return None, None
    try:
        instant = datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None, None
    fraction = match.group(1)
    normalized = instant.isoformat(timespec="microseconds" if fraction else "seconds").replace("+00:00", "Z")
    return normalized, f"fractional:{len(fraction)}" if fraction else "seconds"


def observe_document(key: dict, raw: bytes, *, ticker: str, form: str,
                     filing_date: str, observed_at: str, report_date: str | None = None,
                     reporting_period: str | None = None, period_locator: str | None = None,
                     acceptance_raw: str | None = None, issuer_publication_time: str | None = None,
                     amends_accession: str | None = None) -> dict:
    """Describe one byte version; a supplied period locator still needs source review."""
    if not isinstance(key, dict):
        raise ValueError("Invalid document key")
    expected = identify_document(key.get("cik"), key.get("accession"), key.get("filename"))
    if key != expected:
        raise ValueError("Document identity or source URL does not match its key")
    if not isinstance(raw, bytes) or not 0 < len(raw) <= MAX_DOCUMENT_BYTES:
        raise ValueError("Document bytes are empty or exceed the size limit")
    if (not isinstance(ticker, str) or ticker not in COMPANIES or key["cik"] != COMPANY_CIKS[ticker]
            or not isinstance(form, str) or form.removesuffix("/A") not in FORMS):
        raise ValueError("Unsupported company or filing form")
    _iso_date(filing_date, "filing_date")
    _iso_date(report_date, "report_date", optional=True)
    if (reporting_period is None) != (period_locator is None):
        raise ValueError("A reviewed reporting period requires its source locator")
    for name, value in (("reporting_period", reporting_period), ("period_locator", period_locator)):
        if value is not None and (not isinstance(value, str) or not value.strip() or len(value) > 256):
            raise ValueError(f"Invalid {name}")
    if not isinstance(observed_at, str):
        raise ValueError("Observation time must include a timezone")
    try:
        instant = datetime.fromisoformat(observed_at.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError("Observation time must include a timezone") from None
    if instant.tzinfo is None or instant.utcoffset() is None:
        raise ValueError("Observation time must include a timezone")
    for name, value in (("acceptance_raw", acceptance_raw),
                        ("issuer_publication_time", issuer_publication_time)):
        if value is not None and (not isinstance(value, str) or not value.strip() or len(value) > 128):
            raise ValueError(f"Invalid {name}")
    if amends_accession is not None:
        if (not isinstance(amends_accession, str) or not _ACCESSION.fullmatch(amends_accession)
                or amends_accession == key["accession"]):
            raise ValueError("Invalid amended accession")
    raw_sha256 = hashlib.sha256(raw).hexdigest()
    version_id = _fingerprint({"document_id": key["document_id"], "raw_sha256": raw_sha256})
    acceptance_utc, acceptance_precision = _normalize_acceptance(acceptance_raw)
    return {**key, "version_id": version_id, "raw_sha256": raw_sha256, "raw_bytes": len(raw),
            "ticker": ticker, "company": COMPANIES[ticker], "form": form,
            "filing_date": filing_date, "report_date": report_date, "reporting_period": reporting_period,
            "period_locator": period_locator, "observed_at": observed_at,
            "acceptance_raw": acceptance_raw, "acceptance_utc": acceptance_utc,
            "acceptance_precision": acceptance_precision, "issuer_publication_time": issuer_publication_time,
            "amends_accession": amends_accession}


def classify_revision(previous: dict, current: dict) -> str:
    """Classify observations without inferring that an amendment supersedes a filing."""
    for record in (previous, current):
        if not isinstance(record, dict):
            raise ValueError("Invalid observation")
        key = identify_document(record.get("cik"), record.get("accession"), record.get("filename"))
        metadata = observe_document(key, b"validation", ticker=record.get("ticker"), form=record.get("form"),
                                    filing_date=record.get("filing_date"), observed_at=record.get("observed_at"),
                                    report_date=record.get("report_date"),
                                    reporting_period=record.get("reporting_period"),
                                    period_locator=record.get("period_locator"), acceptance_raw=record.get("acceptance_raw"),
                                    issuer_publication_time=record.get("issuer_publication_time"),
                                    amends_accession=record.get("amends_accession"))
        raw_hash = record.get("raw_sha256")
        if (set(record) != set(metadata)
                or any(record.get(field) != value for field, value in metadata.items()
                       if field not in {"raw_sha256", "raw_bytes", "version_id"})
                or type(record.get("raw_bytes")) is not int or not 0 < record["raw_bytes"] <= MAX_DOCUMENT_BYTES
                or not isinstance(raw_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", raw_hash)
                or record.get("version_id") != _fingerprint({"document_id": key["document_id"],
                                                               "raw_sha256": raw_hash})):
            raise ValueError("Observation identity is invalid")
    if previous["document_id"] != current["document_id"]:
        return "different_document"
    return "same_version" if previous["version_id"] == current["version_id"] else "changed_bytes"


def verify_observation(observation: dict, raw: bytes) -> None:
    """Check supplied bytes and all metadata against a recorded observation."""
    if not isinstance(raw, bytes) or not isinstance(observation, dict):
        raise ValueError("A document observation and its bytes are required")
    key = {name: observation.get(name) for name in
           ("cik", "accession", "filename", "document_id", "sec_url")}
    verified = observe_document(key, raw, ticker=observation.get("ticker"), form=observation.get("form"),
                                filing_date=observation.get("filing_date"), observed_at=observation.get("observed_at"),
                                report_date=observation.get("report_date"),
                                reporting_period=observation.get("reporting_period"),
                                period_locator=observation.get("period_locator"), acceptance_raw=observation.get("acceptance_raw"),
                                issuer_publication_time=observation.get("issuer_publication_time"),
                                amends_accession=observation.get("amends_accession"))
    if verified != observation:
        raise ValueError("Document bytes or metadata do not match the observation")
