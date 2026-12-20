"""Offline dense-reference search over a verified draft collection snapshot."""

from __future__ import annotations

from copy import deepcopy
import math
import struct

from .collection import prepare_collection, verify_collection_snapshot
from .embeddings import _canonical, _vector_bytes
from .lexical import DraftScope, resolve_draft_scope, validate_scope_token


def _source_hits(snapshot: dict, scope: DraftScope, scores: dict[str, float], limit: int) -> list[dict]:
    by_chunk = {chunk["chunk_id"]: chunk for chunk in snapshot["passages"]
                if chunk["ticker"] == scope.ticker and chunk["version_id"] in scope.version_ids}
    documents = {document["version_id"]: document["observations"][0]
                 for document in snapshot["manifest"]["documents"] if document["version_id"] in scope.version_ids}
    hits = []
    for ident in sorted(scores, key=lambda item: (-scores[item], item))[:limit]:
        chunk = by_chunk.get(ident)
        if chunk is None:
            raise ValueError("Window points outside the scoped passages")
        source = documents[chunk["version_id"]]
        metadata = {field: source[field] for field in ("company", "ticker", "cik", "accession", "filename",
                    "form", "filing_date", "report_date", "reporting_period", "period_locator", "sec_url",
                    "raw_sha256", "version_id")}
        hits.append({**chunk, "score": scores[ident], "source": metadata})
    return hits


def draft_dense_search(draft: dict, records: list[tuple[dict, bytes]], encoder, cache_directory,
                       scope: DraftScope, schema: dict, observed: list[dict], query_vector,
                       *, limit: int = 50) -> dict:
    """Rank scoped passages from a supplied snapshot; return evidence leads only.

    This is a local reference calculation, not a Weaviate near-vector query or
    an operational answer path. The caller supplies an already encoded query.
    """
    validate_scope_token(scope)
    if type(limit) is not int or not 1 <= limit <= 50:
        raise ValueError("A draft scope and bounded result limit are required")
    snapshot, source_records, schema_copy, windows = deepcopy((draft, records, schema, observed))
    expected = resolve_draft_scope(snapshot, source_records, encoder, scope.ticker,
                                   accession=scope.accession, version_ids=scope.version_ids)
    if scope != expected:
        raise ValueError("Draft scope does not match the source snapshot")
    query = struct.unpack("<384f", _vector_bytes(query_vector))
    verify_collection_snapshot(snapshot, source_records, encoder, cache_directory, schema_copy, windows)
    return _rank_verified_windows(snapshot, scope, windows, query, limit=limit)


def _rank_verified_windows(snapshot: dict, scope: DraftScope, windows: list[dict], query_vector,
                           *, limit: int = 50) -> dict:
    """Pure cosine ranking over privately source/vector-verified windows.

    Callers must verify the complete draft/collection and resolve its scope first.
    Score every eligible window and aggregate before truncating original passages.
    This seam does not load sources, cache files, models or a service reader.
    """
    validate_scope_token(scope)
    if type(limit) is not int or not 1 <= limit <= 50:
        raise ValueError("A bounded dense passage limit is required")
    query = struct.unpack("<384f", _vector_bytes(query_vector))
    query_norm = math.sqrt(math.fsum(value * value for value in query))
    scores = {}
    for item in windows:
        props = item["properties"]
        if props["ticker"] != scope.ticker or props["versionId"] not in scope.version_ids:
            continue
        vector = struct.unpack("<384f", _vector_bytes(item["vector"]))
        norm = math.sqrt(math.fsum(value * value for value in vector))
        score = math.fsum(a * b for a, b in zip(query, vector)) / (query_norm * norm)
        chunk_id = props["chunkId"]
        scores[chunk_id] = max(scores.get(chunk_id, -math.inf), score)
    return {"scope": scope, "hits": _source_hits(snapshot, scope, scores, limit),
            "status": "draft_evidence_only", "answer_permitted": False}


class DraftWeaviateIndex:
    """Pin a verified draft/snapshot and validate every scoped vector result.

    Constructing this object invokes the supplied reader, which may make
    loopback requests. It cannot activate a release or produce an answer.
    """

    def __init__(self, draft: dict, records: list[tuple[dict, bytes]], encoder, cache_directory, reader):
        self._draft, self._records = deepcopy((draft, records))
        self._encoder, self._cache, self._reader = encoder, cache_directory, reader
        self._plan = prepare_collection(self._draft, self._records, encoder, cache_directory)
        if (getattr(reader, "name", None) != self._plan["collection_name"]
                or getattr(reader, "description", None) != self._plan["description"]):
            raise ValueError("Reader does not match the draft collection identity")
        schema, observed = reader.read_snapshot()
        verify_collection_snapshot(self._draft, self._records, encoder, cache_directory, schema, observed)

    def scope(self, ticker: str, *, accession: str | None = None,
              version_ids: tuple[str, ...] | None = None, period: str | None = None) -> DraftScope:
        return resolve_draft_scope(self._draft, self._records, self._encoder, ticker,
                                   accession=accession, version_ids=version_ids, period=period)

    def search(self, scope: DraftScope, query_vector, *, limit: int = 50) -> dict:
        validate_scope_token(scope)
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("A draft scope and bounded result limit are required")
        expected_scope = self.scope(scope.ticker, accession=scope.accession, version_ids=scope.version_ids)
        if scope != expected_scope:
            raise ValueError("Draft scope does not match the source snapshot")
        current = prepare_collection(self._draft, self._records, self._encoder, self._cache)
        if (_canonical(current) != _canonical(self._plan)
                or getattr(self._reader, "name", None) != self._plan["collection_name"]
                or getattr(self._reader, "description", None) != self._plan["description"]):
            raise ValueError("Draft collection or cache changed")
        eligible = {item["id"]: item for item in self._plan["objects"]
                    if item["properties"]["ticker"] == scope.ticker
                    and item["properties"]["versionId"] in scope.version_ids}
        if not eligible:
            raise ValueError("The selected scope has no vector windows")
        query = struct.unpack("<384f", _vector_bytes(query_vector))
        query_norm = math.sqrt(math.fsum(value * value for value in query))
        rows = self._reader.search_candidates(scope, query, expected_count=len(eligible))
        if not isinstance(rows, list):
            raise ValueError("Invalid scoped vector response")
        scores, seen = {}, set()
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("Invalid scoped vector result")
            ident, distance = row.get("id"), row.get("distance")
            if (not isinstance(ident, str) or ident not in eligible or ident in seen
                    or type(distance) not in (int, float) or not math.isfinite(distance)):
                raise ValueError("Unexpected scoped vector result")
            wanted = eligible[ident]
            packed = _vector_bytes(row.get("vector"))
            if (_canonical(row.get("properties")) != _canonical(wanted["properties"])
                    or packed != _vector_bytes(wanted["vector"])):
                raise ValueError("Scoped vector metadata or contents changed")
            vector = struct.unpack("<384f", packed)
            norm = math.sqrt(math.fsum(value * value for value in vector))
            expected_distance = 1.0 - math.fsum(a * b for a, b in zip(query, vector)) / (query_norm * norm)
            if not math.isclose(float(distance), expected_distance, rel_tol=0.0, abs_tol=1e-5):
                raise ValueError("Scoped vector distance does not match the supplied vector")
            seen.add(ident)
            chunk_id = wanted["properties"]["chunkId"]
            scores[chunk_id] = max(scores.get(chunk_id, -math.inf), 1.0 - float(distance))
        if seen != set(eligible):
            raise ValueError("Scoped vector results are incomplete")
        return {"scope": scope, "hits": _source_hits(self._draft, scope, scores, limit),
                "status": "draft_evidence_only", "answer_permitted": False}
