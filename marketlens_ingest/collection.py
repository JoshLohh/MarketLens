"""Prepare and verify an operational collection description without network I/O.

These helpers do not create a Weaviate collection or activate a release.
"""

from __future__ import annotations

import hashlib
import re
from uuid import NAMESPACE_URL, uuid5

from .embeddings import _canonical, _vector_bytes, load_cached_vector
from .release import verify_draft


TEXT_FIELDS = ("windowId", "chunkId", "sourceId", "versionId", "documentId", "ticker")
INT_FIELDS = ("start", "end", "tokenCount")


def collection_name(identity: str) -> str:
    """Derive a separate Weaviate class name from a full collection hash."""
    if not isinstance(identity, str) or not re.fullmatch(r"[0-9a-f]{64}", identity):
        raise ValueError("Invalid operational collection identity")
    return "MarketLensOp" + identity[:32].upper()


def prepare_collection(draft: dict, records: list[tuple[dict, bytes]], encoder, cache_directory) -> dict:
    """Bind a verified draft and cached vectors into a non-activatable collection plan."""
    verify_draft(draft, records, encoder)
    if any(document["metadata_conflict"] for document in draft["manifest"]["documents"]):
        raise ValueError("Conflicting source metadata needs review")
    vectors = [load_cached_vector(cache_directory, window) for window in draft["windows"]]
    return _prepare_verified_collection(draft, vectors)


def _prepare_verified_collection(draft: dict, vectors: list) -> dict:
    """Build the same plan from already source-verified windows and supplied vectors.

    Internal seam for the lifecycle's descriptor-relative cache reader. Callers
    must rederive the draft first; this helper performs no filesystem access.
    """
    if any(document["metadata_conflict"] for document in draft["manifest"]["documents"]):
        raise ValueError("Conflicting source metadata needs review")
    if not isinstance(vectors, list) or len(vectors) != len(draft["windows"]):
        raise ValueError("Every window needs a vector")
    objects = []
    seen = set()
    for window, vector in zip(draft["windows"], vectors):
        if vector is None:
            raise ValueError("A required window vector is missing")
        ident = str(uuid5(NAMESPACE_URL, "marketlens:operational:" + window["window_id"]))
        if ident in seen:
            raise ValueError("Duplicate operational vector identity")
        seen.add(ident)
        properties = {"windowId": window["window_id"], "chunkId": window["chunk_id"],
                      "sourceId": window["source_id"], "versionId": window["version_id"],
                      "documentId": window["document_id"], "ticker": window["ticker"],
                      "start": window["start"], "end": window["end"], "tokenCount": window["token_count"]}
        objects.append({"id": ident, "properties": properties, "vector": vector,
                        "vector_sha256": hashlib.sha256(_vector_bytes(vector)).hexdigest()})
    objects.sort(key=lambda item: item["id"])
    identity_input = {"draft_sha256": draft["manifest_sha256"],
                      "windows": [{key: item[key] for key in ("id", "properties", "vector_sha256")}
                                  for item in objects]}
    identity = hashlib.sha256(_canonical(identity_input)).hexdigest()
    return {"collection_sha256": identity, "collection_name": collection_name(identity),
            "description": "marketlens-operational:" + identity, "objects": objects,
            "activation_permitted": False}


def collection_write_plan(draft: dict, records: list[tuple[dict, bytes]], encoder, cache_directory) -> dict:
    """Describe a prospective local vector import without authorizing or performing it."""
    plan = prepare_collection(draft, records, encoder, cache_directory)
    count = len(plan["objects"])
    return {"collection_sha256": plan["collection_sha256"], "collection_name": plan["collection_name"],
            "draft_sha256": draft["manifest_sha256"], "window_count": count,
            "raw_float32_vector_bytes": count * 384 * 4,
            "serialized_plan_objects_bytes": len(_canonical(plan["objects"])),
            "maximum_batch_size": 50, "maximum_batches": (count + 49) // 50,
            "destination": "local Weaviate on loopback", "provider_api_fee_usd": "0",
            "actual_weaviate_disk_and_memory": "unmeasured",
            "authorization": "not granted", "writes_available": False}


def _missing_windows(plan: dict, schema: dict, observed: list[dict]) -> list[str]:
    """Validate a supplied partial snapshot and return confirmed missing IDs."""
    if not isinstance(schema, dict):
        raise ValueError("Invalid collection schema")
    config = schema.get("vectorIndexConfig")
    if (schema.get("class") != plan["collection_name"] or schema.get("description") != plan["description"]
            or schema.get("vectorizer") != "none" or schema.get("vectorIndexType") != "flat"
            or not isinstance(config, dict) or config.get("distance") != "cosine"
            or any(not isinstance(config.get(kind, {}), dict)
                   or ("enabled" in config.get(kind, {}) and config[kind]["enabled"] is not False)
                   for kind in ("bq", "rq", "pq", "sq"))):
        raise ValueError("Collection identity or vector configuration mismatch")
    properties = schema.get("properties")
    if not isinstance(properties, list) or len(properties) != len(TEXT_FIELDS) + len(INT_FIELDS):
        raise ValueError("Collection property schema mismatch")
    names = set()
    for prop in properties:
        if not isinstance(prop, dict):
            raise ValueError("Collection property schema mismatch")
        name = prop.get("name")
        if not isinstance(name, str) or name in names or name not in TEXT_FIELDS + INT_FIELDS:
            raise ValueError("Collection property schema mismatch")
        names.add(name)
        if name in TEXT_FIELDS:
            if prop.get("dataType") != ["text"] or prop.get("tokenization") != "field":
                raise ValueError("Collection text property mismatch")
        elif prop.get("dataType") != ["int"]:
            raise ValueError("Collection integer property mismatch")
    if names != set(TEXT_FIELDS + INT_FIELDS) or not isinstance(observed, list):
        raise ValueError("Collection property or snapshot mismatch")
    expected = {item["id"]: item for item in plan["objects"]}
    seen = set()
    for item in observed:
        if not isinstance(item, dict):
            raise ValueError("Invalid collection window")
        ident = item.get("id")
        if not isinstance(ident, str) or ident not in expected or ident in seen:
            raise ValueError("Unknown or duplicate collection window")
        wanted = expected[ident]
        if (_canonical(item.get("properties")) != _canonical(wanted["properties"])
                or _vector_bytes(item.get("vector")) != _vector_bytes(wanted["vector"])):
            raise ValueError("Collection window metadata or vector mismatch")
        seen.add(ident)
    return sorted(set(expected) - seen)


def missing_collection_windows(draft: dict, records: list[tuple[dict, bytes]], encoder, cache_directory,
                               schema: dict, observed: list[dict]) -> list[str]:
    """Find missing IDs after validating a supplied partial snapshot.

    The caller must first obtain a complete collection listing; this helper
    cannot tell a partial network response from a complete listing.
    """
    plan = prepare_collection(draft, records, encoder, cache_directory)
    return _missing_windows(plan, schema, observed)


def verify_collection_snapshot(draft: dict, records: list[tuple[dict, bytes]], encoder, cache_directory,
                               schema: dict, observed: list[dict]) -> None:
    """Check a supplied collection snapshot against the source-bound local plan.

    This verifies only the supplied snapshot; it does not query Weaviate or
    establish a sealed release, fact coverage, or answer readiness.
    """
    if missing_collection_windows(draft, records, encoder, cache_directory, schema, observed):
        raise ValueError("Collection snapshot is incomplete")
