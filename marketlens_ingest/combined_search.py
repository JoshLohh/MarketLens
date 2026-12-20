"""Offline keyword evidence from a checked, staged combined draft.

This is a bounded bridge to the existing draft search, not an active release
or answer path. The reader-based function can make local service requests when
invoked; the other functions operate on supplied local data.
"""

from __future__ import annotations

from .embeddings import _canonical
from .collection import prepare_collection
from .dense import draft_dense_search
from .evidence import pack_draft_hits
from .hybrid import DraftHybridIndex, _fuse_rankings
from .lexical import draft_lexical_search, resolve_draft_scope
from .release import draft_release
from .staging import load_staged_combined_draft


def _select_staged(directory, draft_hash, encoder, ticker, version_ids, max_draft_bytes):
    """Select all observations for explicit versions from a rechecked parent."""
    if (not isinstance(version_ids, tuple) or not 1 <= len(version_ids) <= 3
            or any(not isinstance(item, str) for item in version_ids)
            or len(set(version_ids)) != len(version_ids)):
        raise ValueError("Select one to three distinct source versions")
    loaded = load_staged_combined_draft(directory, draft_hash, encoder, max_draft_bytes=max_draft_bytes)
    parent = loaded["draft"]
    wanted = set(version_ids)
    documents = [doc for doc in parent["manifest"]["documents"] if doc["version_id"] in wanted]
    if len(documents) != len(wanted):
        raise ValueError("A selected source version is absent from the combined draft")
    if any(doc["metadata_conflict"] or doc["observations"][0]["ticker"] != ticker for doc in documents):
        raise ValueError("Selected source metadata conflicts or belongs to another company")
    records, seen = [], set()
    for _, sources in loaded["batches"]:
        for observation, raw in sources:
            if observation["version_id"] not in wanted:
                continue
            identity = _canonical(observation)
            if identity not in seen:
                seen.add(identity)
                records.append((observation, raw))
    if len(records) > 3:
        raise ValueError("Selected versions exceed the three-observation search limit")
    selected = draft_release(records, encoder)
    if _canonical(selected["manifest"]["documents"]) != _canonical(documents):
        raise ValueError("Selected source observations differ from the combined draft")
    for key in ("passages", "windows"):
        expected = [item for item in parent[key] if item["version_id"] in wanted]
        if _canonical(selected[key]) != _canonical(expected):
            raise ValueError("Selected content differs from the combined draft")
    scope = resolve_draft_scope(selected, records, encoder, ticker, version_ids=tuple(sorted(wanted)))
    return parent, selected, records, scope


def search_staged_combined(directory, draft_hash: str, encoder, ticker: str,
                           version_ids: tuple[str, ...], question: str, *,
                           max_draft_bytes: int, limit: int = 10) -> dict:
    """Return keyword evidence for a bounded selection of a staged draft."""
    parent, selected, records, scope = _select_staged(directory, draft_hash, encoder, ticker,
                                                      version_ids, max_draft_bytes)
    ranking = draft_lexical_search(selected, records, encoder, scope, question, limit=limit)
    evidence = pack_draft_hits(selected, records, encoder, scope, ranking)
    return {"combined_draft_sha256": parent["manifest_sha256"],
            "selected_draft_sha256": selected["manifest_sha256"], "evidence": evidence,
            "status": "draft_evidence_only", "answer_permitted": False}


def search_staged_combined_hybrid(directory, draft_hash: str, encoder, ticker: str,
                                  version_ids: tuple[str, ...], question: str, query_vector,
                                  cache_directory, schema: dict, observed: list[dict], *,
                                  max_draft_bytes: int, limit: int = 10) -> dict:
    """Fuse keyword and local vector reference evidence from supplied inputs.

    All vectors and the collection snapshot must be supplied by the caller. This
    performs no model encoding, Weaviate request, activation, or answer generation.
    """
    parent, selected, records, scope = _select_staged(directory, draft_hash, encoder, ticker,
                                                      version_ids, max_draft_bytes)
    lexical = draft_lexical_search(selected, records, encoder, scope, question, limit=50)
    dense = draft_dense_search(selected, records, encoder, cache_directory, scope, schema, observed,
                               query_vector, limit=50)
    ranking = _fuse_rankings(scope, lexical, dense, limit=limit)
    evidence = pack_draft_hits(selected, records, encoder, scope, ranking)
    return {"combined_draft_sha256": parent["manifest_sha256"],
            "selected_draft_sha256": selected["manifest_sha256"], "evidence": evidence,
            "status": "draft_evidence_only", "answer_permitted": False}


def plan_staged_combined_selection(directory, draft_hash: str, encoder, ticker: str,
                                   version_ids: tuple[str, ...], cache_directory, *,
                                   max_draft_bytes: int) -> dict:
    """Plan a selection-specific collection from supplied cached vectors offline.

    This is a draft-only plan, not a whole-library collection or permission to
    create one. It performs no network access, model encoding, or writes.
    """
    parent, selected, records, _ = _select_staged(directory, draft_hash, encoder, ticker,
                                                   version_ids, max_draft_bytes)
    plan = prepare_collection(selected, records, encoder, cache_directory)
    return {"combined_draft_sha256": parent["manifest_sha256"],
            "selected_draft_sha256": selected["manifest_sha256"], "collection_plan": plan,
            "status": "draft_only", "activation_permitted": False}


def search_staged_combined_with_reader(directory, draft_hash: str, encoder, ticker: str,
                                       version_ids: tuple[str, ...], question: str, query_vector,
                                       cache_directory, reader, *, max_draft_bytes: int,
                                       limit: int = 10) -> dict:
    """Search checked selection-specific reader results; return draft evidence.

    The supplied reader is invoked and may make local network requests. This
    function never creates or writes a collection, encodes vectors, or answers.
    """
    parent, selected, records, scope = _select_staged(directory, draft_hash, encoder, ticker,
                                                      version_ids, max_draft_bytes)
    index = DraftHybridIndex(selected, records, encoder, cache_directory, reader)
    ranking = index.search(scope, question, query_vector, limit=limit)
    evidence = pack_draft_hits(selected, records, encoder, scope, ranking)
    return {"combined_draft_sha256": parent["manifest_sha256"],
            "selected_draft_sha256": selected["manifest_sha256"], "evidence": evidence,
            "status": "draft_evidence_only", "answer_permitted": False}
