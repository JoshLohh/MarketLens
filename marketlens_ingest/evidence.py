"""Build and check source-bound evidence leads for a non-activatable draft.

This is a minimal evidence envelope, not the approved table-aware packer or an
answer-validation contract. It must not be sent to a model as a checked answer.
"""

from __future__ import annotations

from copy import deepcopy
import hashlib
import math

from .embeddings import _canonical
from .lexical import DraftScope, resolve_draft_scope, validate_scope_token


MAX_EVIDENCE_BYTES = 16_000
_PASSAGE_FIELDS = ("chunk_id", "source_id", "document_id", "version_id", "ticker", "block_start", "block_end",
                   "text", "text_sha256")
_HIT_SOURCE_FIELDS = ("company", "ticker", "cik", "accession", "filename", "form", "filing_date",
                      "report_date", "reporting_period", "period_locator", "sec_url", "raw_sha256", "version_id")
_SOURCE_FIELDS = _HIT_SOURCE_FIELDS + ("acceptance_raw", "acceptance_utc", "acceptance_precision",
                                        "issuer_publication_time", "observed_at")


def _guard_small(value, limit: int, *, max_nodes: int = 10_000, max_items: int = 1_000) -> None:
    """Reject oversized or cyclic caller input before making a private copy."""
    pending, visited, size, count = [value], set(), 0, 0
    while pending:
        item = pending.pop()
        count += 1
        if count > max_nodes:
            raise ValueError("Evidence input is too complex")
        if isinstance(item, str):
            if len(item) > limit:
                raise ValueError("Evidence input is too large")
            try:
                size += len(item.encode("utf-8")) + 2
            except UnicodeEncodeError:
                raise ValueError("Evidence input contains invalid text") from None
        elif item is None or type(item) is bool:
            size += 5
        elif type(item) is int:
            if item.bit_length() > 64:
                raise ValueError("Evidence integer is too large")
            size += 24
        elif type(item) is float:
            if not math.isfinite(item):
                raise ValueError("Evidence score is invalid")
            size += 32
        elif isinstance(item, DraftScope):
            pending.extend((item.draft_sha256, item.ticker, item.version_ids, item.accession))
        elif isinstance(item, (dict, list, tuple)):
            ident = id(item)
            if ident in visited:
                raise ValueError("Evidence input contains repeated containers")
            visited.add(ident)
            if len(item) > max_items:
                raise ValueError("Evidence input is too complex")
            size += 2 + len(item) * 2
            if isinstance(item, dict):
                if any(not isinstance(key, str) for key in item):
                    raise ValueError("Evidence input has an invalid key")
                pending.extend(item.keys())
                pending.extend(item.values())
            else:
                pending.extend(item)
        else:
            raise ValueError("Evidence input contains an unsupported value")
        if size > limit:
            raise ValueError("Evidence input is too large")


def _scope_snapshot(draft, records, encoder, scope):
    validate_scope_token(scope)
    if (not isinstance(records, list) or not 1 <= len(records) <= 3
            or any(not isinstance(item, tuple) or len(item) != 2 or not isinstance(item[0], dict)
                   or not isinstance(item[1], bytes) or not 0 < len(item[1]) <= 6_000_000 for item in records)
            or sum(len(item[1]) for item in records) > 18_000_000):
        raise ValueError("Invalid or oversized source records")
    for observation, _ in records:
        _guard_small(observation, 100_000)
    if (not isinstance(draft, dict) or set(draft) != {"manifest", "manifest_sha256", "passages", "windows"}
            or not isinstance(draft.get("manifest"), dict) or not isinstance(draft.get("passages"), list)
            or not isinstance(draft.get("windows"), list) or len(draft["passages"]) > 5_000
            or len(draft["windows"]) > 5_000):
        raise ValueError("Invalid or oversized draft")
    _guard_small(draft, 64_000_000, max_nodes=2_000_000, max_items=5_000)
    snapshot, source_records = deepcopy((draft, records))
    expected = resolve_draft_scope(snapshot, source_records, encoder, scope.ticker,
                                   accession=scope.accession, version_ids=scope.version_ids)
    if expected != scope:
        raise ValueError("Draft scope does not match its source snapshot")
    chunks = {chunk["chunk_id"]: chunk for chunk in snapshot["passages"]
              if chunk["ticker"] == scope.ticker and chunk["version_id"] in scope.version_ids}
    sources = {document["version_id"]: document["observations"][0]
               for document in snapshot["manifest"]["documents"] if document["version_id"] in scope.version_ids}
    return chunks, sources


def _source(source: dict, fields: tuple[str, ...]) -> dict:
    return {field: source[field] for field in fields}


def _with_hash(pack: dict) -> dict:
    return {**pack, "evidence_sha256": hashlib.sha256(_canonical(pack)).hexdigest()}


def pack_draft_hits(draft: dict, records: list[tuple[dict, bytes]], encoder, scope: DraftScope,
                    ranking: dict, *, max_bytes: int = MAX_EVIDENCE_BYTES) -> dict:
    """Pack verified draft passages and source metadata, with no answer permission."""
    if type(max_bytes) is not int or not 1 <= max_bytes <= MAX_EVIDENCE_BYTES:
        raise ValueError("Invalid evidence byte limit")
    _guard_small(ranking, 256_000)
    ranking = deepcopy(ranking)
    chunks, sources = _scope_snapshot(draft, records, encoder, scope)
    if (not isinstance(ranking, dict) or ranking.get("scope") != scope
            or ranking.get("status") != "draft_evidence_only" or ranking.get("answer_permitted") is not False
            or not isinstance(ranking.get("hits"), list) or len(ranking["hits"]) > 50):
        raise ValueError("Invalid draft evidence ranking")
    pack = {"schema": "marketlens-draft-evidence-v1", "draft_sha256": scope.draft_sha256,
            "ticker": scope.ticker, "version_ids": list(scope.version_ids), "passages": [], "sources": {},
            "table_context_status": "not_verified", "answer_permitted": False}
    if len(_canonical(_with_hash(pack))) > max_bytes:
        raise ValueError("Evidence envelope exceeds the byte limit")
    seen = set()
    for hit in ranking["hits"]:
        if not isinstance(hit, dict) or not isinstance(hit.get("chunk_id"), str):
            raise ValueError("Invalid evidence hit")
        ident = hit["chunk_id"]
        chunk = chunks.get(ident)
        if chunk is None or ident in seen:
            raise ValueError("Evidence hit is duplicated or outside the scope")
        source = sources[chunk["version_id"]]
        if (_canonical({field: hit.get(field) for field in _PASSAGE_FIELDS}) !=
                _canonical({field: chunk[field] for field in _PASSAGE_FIELDS})
                or _canonical(hit.get("source")) != _canonical(_source(source, _HIT_SOURCE_FIELDS))):
            raise ValueError("Evidence hit differs from its source snapshot")
        seen.add(ident)
        passage = {field: chunk[field] for field in _PASSAGE_FIELDS}
        candidate = {**pack, "passages": pack["passages"] + [passage],
                     "sources": {**pack["sources"], chunk["source_id"]: _source(source, _SOURCE_FIELDS)}}
        if len(_canonical(_with_hash(candidate))) <= max_bytes:
            pack = candidate
    return _with_hash(pack)


def verify_draft_evidence(pack: dict, draft: dict, records: list[tuple[dict, bytes]], encoder,
                          scope: DraftScope) -> dict:
    """Return a verified private copy, without checking semantic claim support."""
    # The shallow guard is deliberately looser than the exact canonical 16 KB
    # check below, so its per-value overhead cannot reject a valid built pack.
    _guard_small(pack, MAX_EVIDENCE_BYTES * 4)
    pack = deepcopy(pack)
    chunks, sources = _scope_snapshot(draft, records, encoder, scope)
    fields = {"schema", "draft_sha256", "ticker", "version_ids", "passages", "sources",
              "table_context_status", "answer_permitted", "evidence_sha256"}
    if (not isinstance(pack, dict) or set(pack) != fields or pack.get("schema") != "marketlens-draft-evidence-v1"
            or pack.get("draft_sha256") != scope.draft_sha256 or pack.get("ticker") != scope.ticker
            or pack.get("version_ids") != list(scope.version_ids) or pack.get("table_context_status") != "not_verified"
            or pack.get("answer_permitted") is not False or not isinstance(pack.get("passages"), list)
            or not isinstance(pack.get("sources"), dict) or len(pack["passages"]) > 50
            or len(_canonical(pack)) > MAX_EVIDENCE_BYTES):
        raise ValueError("Invalid draft evidence envelope")
    unsigned = {key: value for key, value in pack.items() if key != "evidence_sha256"}
    if pack["evidence_sha256"] != hashlib.sha256(_canonical(unsigned)).hexdigest():
        raise ValueError("Evidence fingerprint mismatch")
    seen, expected_sources = set(), {}
    for passage in pack["passages"]:
        if not isinstance(passage, dict) or not isinstance(passage.get("chunk_id"), str):
            raise ValueError("Invalid evidence passage")
        ident = passage["chunk_id"]
        chunk = chunks.get(ident)
        if (chunk is None or ident in seen or set(passage) != set(_PASSAGE_FIELDS)
                or _canonical(passage) != _canonical({field: chunk[field] for field in _PASSAGE_FIELDS})):
            raise ValueError("Evidence passage differs from the scoped source")
        seen.add(ident)
        expected_sources[chunk["source_id"]] = _source(sources[chunk["version_id"]], _SOURCE_FIELDS)
    if _canonical(pack["sources"]) != _canonical(expected_sources):
        raise ValueError("Evidence source metadata differs from the scoped source")
    return pack


def draft_citation(pack: dict, draft: dict, records: list[tuple[dict, bytes]], encoder,
                   scope: DraftScope, chunk_id: str, quote: str) -> dict:
    """Reconstruct a draft citation only for a verbatim supplied passage quote."""
    pack = verify_draft_evidence(pack, draft, records, encoder, scope)
    if not isinstance(chunk_id, str) or not isinstance(quote, str) or not quote.strip():
        raise ValueError("A passage ID and exact quote are required")
    passage = next((item for item in pack["passages"] if item["chunk_id"] == chunk_id), None)
    if passage is None or quote not in passage["text"]:
        raise ValueError("Quote is not present in the supplied evidence")
    return {"chunk_id": chunk_id, "source_id": passage["source_id"], "quote": quote,
            **pack["sources"][passage["source_id"]]}
