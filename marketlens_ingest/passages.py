"""Derive versioned passages using the existing pilot's pure HTML extractor."""

from __future__ import annotations

import hashlib
from pathlib import Path

from evaluation.filing_corpus import corpus

from .catalog import verify_observation


def derive_passages(raw: bytes, observation: dict) -> list[dict]:
    """Split one observed document into stable, source-bound passage records."""
    verify_observation(observation, raw)
    extractor_hash = hashlib.sha256(Path(corpus.__file__).read_bytes()).hexdigest()
    derivation = hashlib.sha256((observation["version_id"] + ":" + corpus.EXTRACTION_VERSION + ":" +
                                 extractor_hash).encode("ascii")).hexdigest()
    source_id = "DOC-" + derivation.upper()
    blocks = corpus.extract_blocks(raw)
    if not blocks:
        raise ValueError("No visible filing text was extracted")
    chunks = corpus.make_chunks(blocks, {"source_id": source_id, "ticker": observation["ticker"]})
    if not chunks:
        raise ValueError("No passages were extracted")
    for chunk in chunks:
        chunk.update({"document_id": observation["document_id"], "version_id": observation["version_id"],
                      "cik": observation["cik"], "accession": observation["accession"],
                      "filename": observation["filename"], "raw_sha256": observation["raw_sha256"],
                      "derivation_id": derivation, "extractor_version": corpus.EXTRACTION_VERSION,
                      "extractor_file_sha256": extractor_hash})
    return chunks
