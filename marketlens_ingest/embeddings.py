"""Plan independently keyed local embedding windows; no model is loaded here."""

from __future__ import annotations

import hashlib
import json
import math
import numbers
import os
from pathlib import Path
import re
import stat
import struct
import tempfile
import fcntl

from .catalog import COMPANIES, COMPANY_CIKS, identify_document


MODEL = "sentence-transformers/all-MiniLM-L6-v2"
REVISION = "1110a243fdf4706b3f48f1d95db1a4f5529b4d41"
MAX_WINDOWS = 5_000


def _canonical(value: object) -> bytes:
    try:
        return json.dumps(value, sort_keys=True, separators=(",", ":"),
                          ensure_ascii=True, allow_nan=False).encode("ascii")
    except (TypeError, ValueError, RecursionError):
        raise ValueError("Encoder identity is not serializable") from None


def plan_windows(chunks: list[dict], encoder) -> list[dict]:
    """Derive stable per-window keys before encoding; reject oversized releases.

    The caller must supply the existing verified local encoder. Planning alone
    neither proves the model artifacts were verified nor creates a vector cache.
    """
    identity = getattr(encoder, "identity", None)
    policy = identity.get("policy") if isinstance(identity, dict) else None
    if (not isinstance(policy, dict) or policy.get("model") != MODEL or policy.get("revision") != REVISION
            or policy.get("device") != "cpu" or policy.get("dtype") != "float32"
            or policy.get("normalization") != "L2" or policy.get("passage_window_tokens") != 128
            or policy.get("overlap_tokens") != 64 or getattr(encoder, "passage_window_tokens", None) != 128
            or type(getattr(encoder, "content_limit", None)) is not int
            or encoder.content_limit < 128 or identity.get("content_limit") != encoder.content_limit):
        raise ValueError("Encoder does not match the local 128/64 policy")
    encoder_hash = hashlib.sha256(_canonical(identity)).hexdigest()
    if not isinstance(chunks, list) or not chunks:
        raise ValueError("A nonempty passage list is required")
    result, seen = [], set()
    for chunk in chunks:
        if not isinstance(chunk, dict):
            raise ValueError("Invalid passage")
        chunk_id, source_id, version_id, text = (chunk.get("chunk_id"), chunk.get("source_id"),
                                                  chunk.get("version_id"), chunk.get("text"))
        derivation = chunk.get("derivation_id")
        document_id = chunk.get("document_id")
        extractor_hash = chunk.get("extractor_file_sha256")
        if (not isinstance(chunk_id, str) or not isinstance(source_id, str)
                or not isinstance(derivation, str) or not re.fullmatch(r"[0-9a-f]{64}", derivation)
                or source_id != "DOC-" + derivation.upper()
                or not re.fullmatch(re.escape(source_id) + r":[0-9]{5}", chunk_id) or chunk_id in seen
                or any(not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value)
                       for value in (version_id, document_id, extractor_hash))
                or not isinstance(chunk.get("ticker"), str) or chunk["ticker"] not in COMPANIES
                or not isinstance(chunk.get("extractor_version"), str)
                or not re.fullmatch(r"[a-z0-9-]{1,64}", chunk["extractor_version"])
                or type(chunk.get("block_start")) is not int or type(chunk.get("block_end")) is not int
                or not 0 <= chunk["block_start"] <= chunk["block_end"]
                or not isinstance(text, str) or not text or len(text) > 900
                or chunk.get("text_sha256") != hashlib.sha256(text.encode("utf-8")).hexdigest()):
            raise ValueError("Passage identity or text hash is invalid")
        derivation_input = f"{version_id}:{chunk['extractor_version']}:{extractor_hash}".encode("ascii")
        if hashlib.sha256(derivation_input).hexdigest() != derivation:
            raise ValueError("Passage derivation identity is invalid")
        key = identify_document(chunk.get("cik"), chunk.get("accession"), chunk.get("filename"))
        raw_hash = chunk.get("raw_sha256")
        if (key["document_id"] != document_id or key["cik"] != COMPANY_CIKS[chunk["ticker"]]
                or not isinstance(raw_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", raw_hash)
                or hashlib.sha256(_canonical({"document_id": document_id, "raw_sha256": raw_hash})).hexdigest()
                != version_id):
            raise ValueError("Passage company or document version is invalid")
        seen.add(chunk_id)
        tokens = encoder.tokens(text)
        if (not isinstance(tokens, list) or not tokens
                or any(type(token) is not int or token < 0 for token in tokens)):
            raise ValueError("Encoder returned invalid passage tokens")
        start = 0
        while start < len(tokens):
            end = min(start + 128, len(tokens))
            token_ids = tokens[start:end]
            description = {"chunk_id": chunk_id, "source_id": source_id, "version_id": version_id,
                           "document_id": document_id, "ticker": chunk["ticker"], "cik": key["cik"],
                           "accession": key["accession"], "filename": key["filename"], "raw_sha256": raw_hash,
                           "derivation_id": derivation, "extractor_version": chunk["extractor_version"],
                           "extractor_file_sha256": extractor_hash,
                           "text_sha256": chunk["text_sha256"], "encoder_sha256": encoder_hash,
                           "start": start, "end": end, "token_count": len(tokens),
                           "token_ids_sha256": hashlib.sha256(_canonical(token_ids)).hexdigest()}
            result.append({**description, "window_id": hashlib.sha256(_canonical(description)).hexdigest(),
                           "token_ids": token_ids})
            if len(result) > MAX_WINDOWS:
                raise ValueError("Operational release exceeds the window cap")
            if end == len(tokens):
                break
            start = end - 64
    return result


def _window_description(window: dict) -> dict:
    fields = {"chunk_id", "source_id", "version_id", "document_id", "ticker", "cik", "accession", "filename",
              "raw_sha256", "derivation_id", "extractor_version", "extractor_file_sha256", "text_sha256",
              "encoder_sha256", "start", "end", "token_count", "token_ids_sha256"}
    if not isinstance(window, dict) or set(window) != fields | {"window_id", "token_ids"}:
        raise ValueError("Invalid window record")
    tokens = window["token_ids"]
    start, end, count = window["start"], window["end"], window["token_count"]
    if (not isinstance(tokens, list) or not tokens or len(tokens) > 128
            or any(type(token) is not int or token < 0 for token in tokens)
            or any(type(value) is not int for value in (start, end, count))
            or not 0 <= start < end <= count or start % 64 != 0 or end != min(start + 128, count)
            or end - start != len(tokens)
            or window["token_ids_sha256"] != hashlib.sha256(_canonical(tokens)).hexdigest()):
        raise ValueError("Invalid window token layout")
    ticker = window["ticker"]
    if not isinstance(ticker, str) or ticker not in COMPANY_CIKS:
        raise ValueError("Invalid window company")
    key = identify_document(window["cik"], window["accession"], window["filename"])
    hashes = ("version_id", "document_id", "raw_sha256", "derivation_id", "extractor_file_sha256",
              "text_sha256", "encoder_sha256", "token_ids_sha256")
    if (any(not isinstance(window[field], str) or not re.fullmatch(r"[0-9a-f]{64}", window[field])
            for field in hashes) or key["document_id"] != window["document_id"]
            or key["cik"] != COMPANY_CIKS[ticker]
            or not isinstance(window["extractor_version"], str)
            or not re.fullmatch(r"[a-z0-9-]{1,64}", window["extractor_version"])
            or window["source_id"] != "DOC-" + window["derivation_id"].upper()
            or not isinstance(window["chunk_id"], str)
            or not re.fullmatch(re.escape(window["source_id"]) + r":[0-9]{5}", window["chunk_id"])):
        raise ValueError("Invalid window source identity")
    version = hashlib.sha256(_canonical({"document_id": key["document_id"],
                                         "raw_sha256": window["raw_sha256"]})).hexdigest()
    derivation = hashlib.sha256((version + ":" + window["extractor_version"] + ":" +
                                 window["extractor_file_sha256"]).encode("ascii")).hexdigest()
    if window["version_id"] != version or window["derivation_id"] != derivation:
        raise ValueError("Invalid window source version")
    description = {field: window[field] for field in fields}
    if window["window_id"] != hashlib.sha256(_canonical(description)).hexdigest():
        raise ValueError("Invalid window identity")
    return description


def _vector_bytes(vector) -> bytes:
    if not hasattr(vector, "__len__") or len(vector) != 384:
        raise ValueError("A 384-dimensional vector is required")
    if any(not isinstance(value, numbers.Real) or isinstance(value, bool) for value in vector):
        raise ValueError("Invalid vector values")
    try:
        packed = struct.pack("<384f", *(float(value) for value in vector))
    except (OverflowError, ValueError, struct.error):
        raise ValueError("Invalid vector values") from None
    values = struct.unpack("<384f", packed)
    if any(not math.isfinite(value) for value in values) or not math.isclose(
            math.fsum(value * value for value in values), 1.0, rel_tol=0.0, abs_tol=1e-4):
        raise ValueError("Vector must be finite and L2 normalized")
    return packed


def _cache_root(directory: Path) -> Path:
    root = Path(directory).resolve(strict=True)
    pilot = (Path(__file__).resolve().parent.parent / "evaluation" / "filing_corpus" / "local").resolve()
    if not root.is_dir() or root == pilot or root.is_relative_to(pilot) or pilot.is_relative_to(root):
        raise ValueError("Cache must use a separate directory from the pilot")
    info = root.stat()
    if info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError("Cache requires a private directory owned by the current user")
    return root


def _read_cache_file(path: Path, description: dict, window_id: str) -> list[float]:
    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(descriptor, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                raise ValueError("Invalid cache file")
            raw = handle.read(50_001)
        if len(raw) > 50_000:
            raise ValueError("Cache file exceeds the size limit")
        entry = json.loads(raw)
        if (not isinstance(entry, dict) or set(entry) != {"window_id", "description", "vector", "vector_sha256"}
                or raw != _canonical(entry) or entry["window_id"] != window_id
                or _canonical(entry["description"]) != _canonical(description)):
            raise ValueError("Cached window identity mismatch")
        packed = _vector_bytes(entry["vector"])
        if hashlib.sha256(packed).hexdigest() != entry["vector_sha256"]:
            raise ValueError("Cached vector hash mismatch")
        return list(struct.unpack("<384f", packed))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError, TypeError, KeyError, RecursionError):
        raise ValueError("Cached vector is missing or invalid") from None


def load_cached_vector(directory: Path, window: dict) -> list[float] | None:
    """Read and validate a cached window, or return None when it is missing."""
    description = _window_description(window)
    root = _cache_root(directory)
    path = root / (window["window_id"] + ".json")
    if not os.path.lexists(path):
        return None
    return _read_cache_file(path, description, window["window_id"])


def store_cached_vectors(directory: Path, entries: list[tuple[dict, object]], *, max_cache_bytes: int) -> int:
    """Atomically store supplied vectors under a single-writer lock and byte cap.

    This function does not load a model or encode text. Existing mismatched
    entries fail closed rather than being replaced. A release must separately
    verify windows against its source documents before activation. The cap is
    on logical cache file bytes, not filesystem allocation or model memory.
    """
    if type(max_cache_bytes) is not int or max_cache_bytes < 1:
        raise ValueError("A positive cache disk limit is required")
    if not isinstance(entries, list) or not entries or len(entries) > MAX_WINDOWS:
        raise ValueError("Invalid cache batch")
    root = _cache_root(directory)
    prepared = []
    seen = set()
    for window, vector in entries:
        description = _window_description(window)
        window_id = window["window_id"]
        if window_id in seen:
            raise ValueError("Duplicate window in cache batch")
        seen.add(window_id)
        packed = _vector_bytes(vector)
        payload = _canonical({"window_id": window_id, "description": description,
                              "vector": list(struct.unpack("<384f", packed)),
                              "vector_sha256": hashlib.sha256(packed).hexdigest()})
        prepared.append((window_id, description, packed, payload))
    lock_path = root / ".window-cache.lock"
    descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(descriptor, "r+b") as lock:
        if not stat.S_ISREG(os.fstat(lock.fileno()).st_mode):
            raise ValueError("Invalid cache lock")
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("Window cache already has a writer") from None
        current_size = _cache_disk_bytes(root)
        missing = []
        for window_id, description, packed, payload in prepared:
            target = root / (window_id + ".json")
            if os.path.lexists(target):
                cached = _read_cache_file(target, description, window_id)
                if _vector_bytes(cached) != packed:
                    raise ValueError("Existing cached vector differs")
            else:
                missing.append((target, payload))
        if current_size + sum(len(payload) for _, payload in missing) > max_cache_bytes:
            raise ValueError("Window cache would exceed its disk limit")
        for target, payload in missing:
            temporary = None
            try:
                with tempfile.NamedTemporaryFile(dir=root, prefix=".window-", delete=False) as handle:
                    temporary = Path(handle.name)
                    handle.write(payload)
                    handle.flush()
                    os.fsync(handle.fileno())
                # An exclusive link will not overwrite a file created by a
                # non-cooperating process after the existence check.
                os.link(temporary, target)
                temporary.unlink()
                temporary = None
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
        if missing:
            directory_fd = os.open(root, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        return len(missing)


def _cache_disk_bytes(root: Path) -> int:
    """Count logical cache bytes, including retained temporary files."""
    current_size = 0
    for path in root.iterdir():
        metadata = path.lstat()
        if path.name == ".window-cache.lock":
            if not stat.S_ISREG(metadata.st_mode):
                raise ValueError("Invalid cache lock")
            continue
        if (not stat.S_ISREG(metadata.st_mode)
                or not (re.fullmatch(r"[0-9a-f]{64}\.json", path.name)
                        or re.fullmatch(r"\.window-[a-z0-9_]{8}", path.name))):
            raise ValueError("Unexpected file in window cache")
        current_size += metadata.st_size
    return current_size
