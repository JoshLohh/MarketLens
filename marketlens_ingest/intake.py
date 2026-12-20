"""Offline intake of explicitly selected primary filings from supplied bytes.

Retains the supplied submissions metadata as well as the staged filing sources.
No SEC requests, model encoding, vector writes, or activation occur here.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import os

from .catalog import identify_document, observe_document
from .release import _canonical, draft_release
from .sec import parse_recent_submissions
from .staging import (_check_files, _open_private_child, _read_bounded, _root_directory,
                      _write_missing, load_staged_draft, stage_draft)


def prepare_recent_batch(metadata_raw: bytes, ticker: str, forms: list[str], start: str, end: str,
                         selected: list[tuple[str, bytes]], observed_at: str, encoder) -> dict:
    """Build a draft from selected document IDs and supplied primary HTML bytes.

    Metadata is a discovery record, not proof that supplied bytes were fetched
    from the SEC. Only primary documents listed in the filtered metadata can be
    selected; financial periods remain unverified and exhibits need a later
    accession-listing workflow.
    """
    if (not isinstance(selected, list) or not 1 <= len(selected) <= 3
            or any(not isinstance(item, tuple) or len(item) != 2 or not isinstance(item[0], str)
                   or not isinstance(item[1], bytes) for item in selected)
            or len({item[0] for item in selected}) != len(selected)):
        raise ValueError("Select one to three distinct primary document IDs and supplied bytes")
    if sum(len(raw) for _, raw in selected) > 18_000_000:
        raise ValueError("Selected source bytes exceed the batch limit")
    discovery = parse_recent_submissions(metadata_raw, ticker, forms, start, end)
    candidates = {item["document_id"]: item for item in discovery["candidates"]}
    records = []
    for document_id, raw in sorted(selected):
        source = candidates.get(document_id)
        if source is None:
            raise ValueError("Selected document is absent from the requested company, forms or dates")
        key = identify_document(source["cik"], source["accession"], source["filename"])
        observation = observe_document(key, raw, ticker=ticker, form=source["form"],
                                       filing_date=source["filing_date"], report_date=source["report_date"],
                                       acceptance_raw=source["acceptance_raw"], observed_at=observed_at)
        records.append((observation, raw))
    return {"draft": draft_release(records, encoder), "records": records,
            "metadata_sha256": hashlib.sha256(metadata_raw).hexdigest()}


def stage_recent_batch(directory: Path, metadata_raw: bytes, ticker: str, forms: list[str],
                       start: str, end: str, selected: list[tuple[str, bytes]], observed_at: str,
                       encoder, *, max_draft_bytes: int) -> dict:
    """Stage an offline primary-filing batch and a separate immutable intake receipt.

    The caller's logical draft cap covers the draft files. Retained metadata and
    receipt add at most 5 MB and 100 KB respectively. Interrupted files are kept
    and counted; an incomplete intake is never returned as successful.
    """
    # Reject the caller's source budget before tokenizing any filing.
    if (type(max_draft_bytes) is not int or max_draft_bytes < 1
            or not isinstance(selected, list)
            or any(not isinstance(item, tuple) or len(item) != 2 or not isinstance(item[1], bytes)
                   for item in selected)
            or sum(len(item[1]) for item in selected) > max_draft_bytes):
        raise ValueError("Invalid or exceeded draft byte limit")
    prepared = prepare_recent_batch(metadata_raw, ticker, forms, start, end, selected, observed_at, encoder)
    draft_hash = prepared["draft"]["manifest_sha256"]
    receipt = {"schema": "marketlens-local-intake-v1", "ticker": ticker, "forms": sorted(forms),
               "start_date": start, "end_date": end, "observed_at": observed_at,
               "document_ids": sorted(item[0] for item in selected), "draft_sha256": draft_hash,
               "metadata_sha256": prepared["metadata_sha256"], "provenance": "caller_supplied_bytes",
               "reporting_period_status": "not_verified", "activation_permitted": False}
    encoded = _canonical(receipt)
    if len(encoded) > 100_000:
        raise ValueError("Intake receipt exceeds its byte limit")
    intake_hash = hashlib.sha256(encoded).hexdigest()
    stored = stage_draft(directory, prepared["records"], encoder, max_draft_bytes=max_draft_bytes)
    if stored != draft_hash:
        raise ValueError("Draft identity changed during intake")
    with _root_directory(directory, exclusive=True) as root_fd:
        intake_fd = _open_private_child(root_fd, "intake-" + intake_hash, create=True)
        try:
            files = {"receipt.json": encoded, "submissions.json": metadata_raw}
            # Use the common draft-file checker with an empty raw directory.
            raw_fd = _open_private_child(intake_fd, "raw", create=True)
            try:
                _, missing = _check_files(intake_fd, raw_fd, files, {}, 5_100_000, require_complete=False)
                for descriptor, name, payload in missing:
                    _write_missing(descriptor, name, payload)
                _check_files(intake_fd, raw_fd, files, {}, 5_100_000, require_complete=True)
            finally:
                os.close(raw_fd)
        finally:
            os.close(intake_fd)
    return {"intake_sha256": intake_hash, "draft_sha256": draft_hash,
            "version_ids": [doc["version_id"] for doc in prepared["draft"]["manifest"]["documents"]],
            "activation_permitted": False}


def load_recent_batch(directory: Path, intake_hash: str, encoder, *, max_draft_bytes: int) -> dict:
    """Reload source bytes and recheck their observations against retained metadata."""
    if not isinstance(intake_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", intake_hash):
        raise ValueError("Invalid intake identity")
    with _root_directory(directory, exclusive=False) as root_fd:
        intake_fd = _open_private_child(root_fd, "intake-" + intake_hash, create=False)
        try:
            encoded = _read_bounded(intake_fd, "receipt.json", 100_000)
            try:
                receipt = json.loads(encoded)
                if _canonical(receipt) != encoded or hashlib.sha256(encoded).hexdigest() != intake_hash:
                    raise ValueError("Intake receipt identity mismatch")
            except (ValueError, TypeError, UnicodeDecodeError, RecursionError):
                raise ValueError("Invalid intake receipt") from None
            fields = {"schema", "ticker", "forms", "start_date", "end_date", "observed_at", "document_ids",
                      "draft_sha256", "metadata_sha256", "provenance", "reporting_period_status", "activation_permitted"}
            if (not isinstance(receipt, dict) or set(receipt) != fields
                    or receipt["schema"] != "marketlens-local-intake-v1"
                    or receipt["activation_permitted"] is not False
                    or receipt["provenance"] != "caller_supplied_bytes"
                    or receipt["reporting_period_status"] != "not_verified"):
                raise ValueError("Invalid intake receipt fields")
            metadata_raw = _read_bounded(intake_fd, "submissions.json", 5_000_000)
            if hashlib.sha256(metadata_raw).hexdigest() != receipt["metadata_sha256"]:
                raise ValueError("Retained submissions metadata changed")
            raw_fd = _open_private_child(intake_fd, "raw", create=False)
            try:
                _check_files(intake_fd, raw_fd, {"receipt.json": encoded, "submissions.json": metadata_raw},
                             {}, 5_100_000, require_complete=True)
            finally:
                os.close(raw_fd)
        finally:
            os.close(intake_fd)
    loaded = load_staged_draft(directory, receipt["draft_sha256"], encoder, max_draft_bytes=max_draft_bytes)
    selected = [(observation["document_id"], raw) for observation, raw in loaded["records"]]
    if sorted(item[0] for item in selected) != receipt["document_ids"]:
        raise ValueError("Intake selection differs from staged sources")
    prepared = prepare_recent_batch(metadata_raw, receipt["ticker"], receipt["forms"], receipt["start_date"],
                                    receipt["end_date"], selected, receipt["observed_at"], encoder)
    if _canonical(prepared["draft"]) != _canonical(loaded["draft"]):
        raise ValueError("Staged source observations differ from retained metadata")
    return {**loaded, "receipt": receipt, "metadata_raw": metadata_raw}
