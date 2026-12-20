"""Create an in-memory draft for a separate filing library.

A draft is not a sealed release and cannot be activated. Source archives,
facts, encoded vectors, Weaviate verification, and durable publication still
need to be implemented.
"""

from __future__ import annotations

import hashlib
import json

from .embeddings import plan_windows
from .catalog import verify_observation
from .passages import derive_passages


MAX_DOCUMENTS_PER_BATCH = 3
MAX_RAW_BYTES_PER_BATCH = 18_000_000
MAX_RECORDS_IN_COMBINED_DRAFT = 5_000


def _canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True, allow_nan=False).encode("ascii")


def draft_release(records: list[tuple[dict, bytes]], encoder) -> dict:
    """Create a deterministic, non-activatable draft from bounded supplied data.

    Repeated observations of the same bytes retain their observations while
    sharing one passage/window derivation. Conflicting metadata is recorded for
    review; this function never decides which observation supersedes another.
    No data is downloaded, converted into vectors, written, or published here.
    """
    return _draft_from_records(records, encoder, MAX_DOCUMENTS_PER_BATCH)


def _draft_from_records(records: list[tuple[dict, bytes]], encoder, max_records: int) -> dict:
    if not isinstance(records, list) or not 1 <= len(records) <= max_records:
        raise ValueError("Draft record count is outside its allowed limit")
    grouped = {}
    total_bytes = 0
    for record in records:
        if not isinstance(record, tuple) or len(record) != 2:
            raise ValueError("Each document needs an observation and bytes")
        observation, raw = record
        if not isinstance(observation, dict) or not isinstance(raw, bytes):
            raise ValueError("Each document needs an observation and bytes")
        total_bytes += len(raw)
        if total_bytes > MAX_RAW_BYTES_PER_BATCH:
            raise ValueError("Batch exceeds the raw byte limit")
        verify_observation(observation, raw)
        version_id = observation["version_id"]
        existing = grouped.get(version_id)
        if existing is None:
            grouped[version_id] = {"raw": raw, "passages": derive_passages(raw, observation),
                                   "observations": [dict(observation)]}
        else:
            if (existing["raw"] != raw
                    or existing["observations"][0]["document_id"] != observation["document_id"]):
                raise ValueError("Same version has conflicting document identity or bytes")
            if all(_canonical(item) != _canonical(observation) for item in existing["observations"]):
                existing["observations"].append(dict(observation))

    documents, all_passages = [], []
    for version_id in sorted(grouped):
        item = grouped[version_id]
        observations = sorted(item["observations"], key=_canonical)
        comparable = [{key: value for key, value in observation.items() if key != "observed_at"}
                      for observation in observations]
        first = observations[0]
        documents.append({"document_id": first["document_id"], "version_id": version_id,
                          "raw_sha256": first["raw_sha256"], "raw_bytes": first["raw_bytes"],
                          "observations": observations,
                          "metadata_conflict": any(value != comparable[0] for value in comparable[1:])})
        all_passages.extend(item["passages"])
    windows = plan_windows(all_passages, encoder)
    manifest = {"schema": "marketlens-draft-v1", "activation_permitted": False,
                "documents": documents, "document_versions": len(documents),
                "passage_count": len(all_passages), "window_count": len(windows),
                "passages_sha256": hashlib.sha256(_canonical(all_passages)).hexdigest(),
                "windows_sha256": hashlib.sha256(_canonical(windows)).hexdigest(),
                "encoder_sha256": windows[0]["encoder_sha256"],
                "facts_status": "missing", "vectors_status": "missing", "collection_status": "missing"}
    return {"manifest": manifest, "manifest_sha256": hashlib.sha256(_canonical(manifest)).hexdigest(),
            "passages": all_passages, "windows": windows}


def combine_drafts(batches: list[tuple[dict, list]], encoder) -> dict:
    """Rebuild several verified batches as one bounded, non-activatable draft.

    This is an offline bridge toward incremental releases. Each batch keeps its
    original three-record limit; the combined input has the same conservative
    18 MB raw-byte cap and 5,000-window cap. It rederives content, so it does
    not yet reuse prior derivations or make the result usable by the bot.
    """
    if not isinstance(batches, list) or not batches or len(batches) > MAX_RECORDS_IN_COMBINED_DRAFT:
        raise ValueError("A bounded nonempty list of drafts is required")
    records = []
    total_bytes = 0
    for batch in batches:
        if not isinstance(batch, tuple) or len(batch) != 2:
            raise ValueError("Each batch needs a draft and its source records")
        _, sources = batch
        if not isinstance(sources, list) or not 1 <= len(sources) <= MAX_DOCUMENTS_PER_BATCH:
            raise ValueError("Each batch must contain one to three source records")
        for source in sources:
            if (not isinstance(source, tuple) or len(source) != 2
                    or not isinstance(source[0], dict) or not isinstance(source[1], bytes)):
                raise ValueError("Each source needs an observation and bytes")
            total_bytes += len(source[1])
            if total_bytes > MAX_RAW_BYTES_PER_BATCH:
                raise ValueError("Combined draft exceeds the raw byte limit")
            records.append(source)
            if len(records) > MAX_RECORDS_IN_COMBINED_DRAFT:
                raise ValueError("Combined draft exceeds the record limit")
    for draft, sources in batches:
        verify_draft(draft, sources, encoder)
    return _draft_from_records(records, encoder, MAX_RECORDS_IN_COMBINED_DRAFT)


def verify_combined_draft(draft: dict, batches: list[tuple[dict, list]], encoder) -> None:
    """Rebuild and compare a combined draft against its supplied source batches."""
    try:
        matches = _canonical(draft) == _canonical(combine_drafts(batches, encoder))
    except (TypeError, RecursionError):
        raise ValueError("Invalid combined draft content") from None
    if not matches:
        raise ValueError("Combined draft does not match its source batches")


def verify_draft(draft: dict, records: list[tuple[dict, bytes]], encoder) -> None:
    """Recompute a draft from its source bytes; do not treat it as a release."""
    if not isinstance(draft, dict) or set(draft) != {"manifest", "manifest_sha256", "passages", "windows"}:
        raise ValueError("Invalid draft shape")
    expected = draft_release(records, encoder)
    try:
        matches = _canonical(draft) == _canonical(expected)
    except (TypeError, ValueError, RecursionError):
        raise ValueError("Invalid draft content") from None
    if not matches:
        raise ValueError("Draft does not match its source bytes and window plan")
