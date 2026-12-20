"""Draft-only hybrid evidence ranking using the existing fixed fusion policy."""

from __future__ import annotations

import builtins
from copy import deepcopy
import importlib.util
from pathlib import Path

from evaluation.filing_corpus import qa_contract

from .dense import DraftWeaviateIndex
from .embeddings import _canonical
from .lexical import DraftScope, _lexical_module, draft_lexical_search


def _fusion_module():
    """Load the existing fusion code without changing global import paths."""
    path = Path(__file__).resolve().parent.parent / "evaluation" / "filing_corpus" / "hybrid_retrieval.py"
    spec = importlib.util.spec_from_file_location("_marketlens_draft_fusion", path)
    if spec is None or spec.loader is None:
        raise ValueError("Hybrid fusion module is unavailable")
    module = importlib.util.module_from_spec(spec)
    lexical = _lexical_module()
    local_builtins = dict(vars(builtins))

    def local_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "qa_baseline" and level == 0:
            return lexical
        if name == "qa_contract" and level == 0:
            return qa_contract
        return builtins.__import__(name, globals, locals, fromlist, level)

    local_builtins["__import__"] = local_import
    module.__dict__["__builtins__"] = local_builtins
    spec.loader.exec_module(module)
    return module


def _fuse_rankings(scope: DraftScope, lexical: dict, dense: dict, *, limit: int) -> dict:
    """Fuse same-scope draft evidence using the established policy."""
    if type(limit) is not int or not 3 <= limit <= 10:
        raise ValueError("Draft hybrid result limit must be between 3 and 10")
    if lexical["scope"] != dense["scope"] or lexical["scope"] != scope:
        raise ValueError("Retrieval arms used different scopes")
    by_id = {hit["chunk_id"]: hit for hit in lexical["hits"]}
    for hit in dense["hits"]:
        previous = by_id.get(hit["chunk_id"])
        if previous is not None:
            fields = ("source_id", "ticker", "version_id", "document_id", "text", "text_sha256", "source")
            if _canonical({field: previous[field] for field in fields}) != _canonical(
                    {field: hit[field] for field in fields}):
                raise ValueError("Retrieval arms disagree on source evidence")
    fused = _fusion_module().fuse(lexical["hits"], dense["hits"], limit=limit,
                                  lexical_weight=0.75, dense_weight=0.25, lexical_floor=3)
    return {"scope": scope, "hits": fused, "status": "draft_evidence_only", "answer_permitted": False,
            "packing_status": "not_implemented"}


class DraftHybridIndex:
    """Combine scoped lexical and validated Weaviate evidence leads, not answers."""

    def __init__(self, draft: dict, records: list[tuple[dict, bytes]], encoder, cache_directory, reader):
        self._draft, self._records = deepcopy((draft, records))
        self._encoder = encoder
        self._dense = DraftWeaviateIndex(self._draft, self._records, encoder, cache_directory, reader)

    def scope(self, ticker: str, *, accession: str | None = None,
              version_ids: tuple[str, ...] | None = None, period: str | None = None) -> DraftScope:
        return self._dense.scope(ticker, accession=accession, version_ids=version_ids, period=period)

    def search(self, scope: DraftScope, question: str, query_vector, *, limit: int = 10) -> dict:
        if type(limit) is not int or not 3 <= limit <= 10:
            raise ValueError("Draft hybrid result limit must be between 3 and 10")
        lexical = draft_lexical_search(self._draft, self._records, self._encoder, scope, question, limit=50)
        dense = self._dense.search(scope, query_vector, limit=50)
        return _fuse_rankings(scope, lexical, dense, limit=limit)
