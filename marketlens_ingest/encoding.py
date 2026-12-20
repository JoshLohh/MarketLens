"""Encode draft windows or a bounded query through a supplied local encoder.

No encoder is loaded or selected here. Real-data CPU, wall-time and memory
measurements/enforcement remain a separate gate before invoking this on filings.
"""

from __future__ import annotations

from copy import deepcopy
import hashlib
from pathlib import Path
import struct

from .embeddings import (_cache_disk_bytes, _cache_root, _canonical, _vector_bytes,
                         _window_description, load_cached_vector, store_cached_vectors)
from .release import verify_draft


def encode_local_query(question: str, encoder, *, encoder_identity: bytes) -> dict:
    """Bind one literal question to a checked vector from the pinned encoder.

    The caller supplies an already opened encoder and its canonical, verified
    release identity. This helper loads nothing, caches nothing and never
    truncates or rewrites the question. A supplied encoder remains trusted code;
    identity checks cannot prove that it honestly implements the declared model.
    """
    if not isinstance(question, str) or not question.strip():
        raise ValueError("A nonempty literal question is required")
    try:
        question_bytes = question.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("Question must contain valid UTF-8 text") from None
    if len(question_bytes) > 2_000:
        raise ValueError("Question exceeds the UTF-8 byte limit")

    def check_encoder():
        identity = getattr(encoder, "identity", None)
        capacity = getattr(encoder, "content_limit", None)
        if (type(encoder_identity) is not bytes or not isinstance(identity, dict)
                or _canonical(identity) != encoder_identity
                or type(capacity) is not int or capacity < 1
                or type(identity.get("content_limit")) is not int
                or identity["content_limit"] != capacity):
            raise ValueError("Query encoder identity or token capacity changed")
        return capacity

    capacity = check_encoder()
    if (not callable(getattr(encoder, "tokens", None))
            or not callable(getattr(encoder, "encode_query", None))):
        raise ValueError("The supplied encoder must implement tokens and encode_query")
    tokens = encoder.tokens(question)
    check_encoder()
    if (not isinstance(tokens, list) or not 1 <= len(tokens) <= capacity
            or any(type(token) is not int or token < 0 for token in tokens)):
        raise ValueError("Query tokens are invalid or require truncation")
    vector = encoder.encode_query(question)
    check_encoder()
    packed = _vector_bytes(vector)
    check_encoder()
    return {"question_sha256": hashlib.sha256(question_bytes).hexdigest(),
            "encoder_sha256": hashlib.sha256(encoder_identity).hexdigest(),
            "vector": struct.unpack("<384f", packed)}


def _encoding_plan(draft, records, encoder, cache_directory, max_new_windows, max_cache_bytes):
    if (type(max_new_windows) is not int or not 0 <= max_new_windows <= 5_000
            or type(max_cache_bytes) is not int or max_cache_bytes < 1):
        raise ValueError("Explicit new-window and cache-byte limits are required")
    verify_draft(draft, records, encoder)
    root = _cache_root(Path(cache_directory))
    missing = [window for window in draft["windows"] if load_cached_vector(root, window) is None]
    if len(missing) > max_new_windows:
        raise ValueError("Missing windows exceed the encoding limit")
    current = _cache_disk_bytes(root)
    # Includes generous room for each float32 rendered as JSON, separators,
    # identity metadata and the vector digest. Publication rechecks exact bytes.
    reserve = sum(len(_canonical({"window_id": window["window_id"],
                                  "description": _window_description(window), "vector": [],
                                  "vector_sha256": "0" * 64})) + 384 * 33 for window in missing)
    if current + reserve > max_cache_bytes:
        raise ValueError("Cache cannot reserve space for all missing vectors")
    return missing, {"draft_sha256": draft["manifest_sha256"], "window_count": len(draft["windows"]),
                     "missing_windows": len(missing), "reused_windows": len(draft["windows"]) - len(missing),
                     "existing_cache_bytes": current, "reserved_new_cache_bytes": reserve,
                     "resource_measurements": "CPU/time/memory unmeasured; required before real filings",
                     "activation_permitted": False}


def plan_draft_encoding(draft: dict, records: list, encoder, cache_directory, *,
                        max_new_windows: int, max_cache_bytes: int) -> dict:
    """Check source/cache identities and report missing windows without inference."""
    _, plan = _encoding_plan(draft, records, encoder, cache_directory, max_new_windows, max_cache_bytes)
    return plan


def encode_draft_windows(draft: dict, records: list, encoder, cache_directory, *,
                         max_new_windows: int, max_cache_bytes: int, batch_size: int = 16) -> dict:
    """Encode missing windows with encode_ids(); save only checked vector batches.

    Uses the existing local encoder interface; no model construction, downloads
    or provider calls occur in this function. The supplied encoder is invoked.
    Source plans are rechecked after each batch. Earlier successful batches can
    be reused after a later failure. Cache publication is locked; inference is
    not serialized across independent callers. CPU/time/memory caps are not
    supplied by this helper, so real filing use still requires the resource gate.
    """
    if type(batch_size) is not int or not 1 <= batch_size <= 32:
        raise ValueError("Encoding batches must contain one to 32 windows")
    if not callable(getattr(encoder, "encode_ids", None)):
        raise ValueError("The supplied local encoder must implement encode_ids")
    snapshot, source_records = deepcopy((draft, records))
    missing, plan = _encoding_plan(snapshot, source_records, encoder, cache_directory,
                                    max_new_windows, max_cache_bytes)
    stored = 0
    for offset in range(0, len(missing), batch_size):
        batch = missing[offset:offset + batch_size]
        vectors = encoder.encode_ids([list(window["token_ids"]) for window in batch])
        if not hasattr(vectors, "__len__") or len(vectors) != len(batch):
            raise ValueError("Encoder returned the wrong number of vectors")
        entries = list(zip(batch, vectors))
        for _, vector in entries:
            _vector_bytes(vector)
        verify_draft(snapshot, source_records, encoder)
        stored += store_cached_vectors(cache_directory, entries, max_cache_bytes=max_cache_bytes)
    return {**plan, "encoded_windows": len(missing), "stored_windows": stored,
            "status": "draft_vectors_cached", "answer_permitted": False}
