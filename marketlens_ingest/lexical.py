"""Scoped keyword retrieval over a non-activatable draft for offline evaluation."""

from __future__ import annotations

from dataclasses import dataclass
from copy import deepcopy
import builtins
import importlib.util
from pathlib import Path
import re

from evaluation.filing_corpus import corpus

from .catalog import COMPANIES
from .release import verify_draft


@dataclass(frozen=True)
class DraftScope:
    draft_sha256: str
    ticker: str
    version_ids: tuple[str, ...]
    accession: str | None


def _validate_scope_fields(ticker, accession, version_ids, period) -> None:
    if not isinstance(ticker, str) or ticker not in COMPANIES:
        raise ValueError("Select one covered company")
    if period is not None:
        raise ValueError("Period-specific draft retrieval is not implemented")
    if accession is not None and (not isinstance(accession, str) or len(accession) != 20
                                  or not re.fullmatch(r"[0-9]{10}-[0-9]{2}-[0-9]{6}", accession)):
        raise ValueError("Invalid accession scope")
    if version_ids is not None:
        if (not isinstance(version_ids, tuple) or not 1 <= len(version_ids) <= 3
                or any(not isinstance(item, str) or len(item) != 64 or not re.fullmatch(r"[0-9a-f]{64}", item)
                       for item in version_ids) or len(set(version_ids)) != len(version_ids)):
            raise ValueError("Invalid source version scope")


def validate_scope_token(scope: DraftScope) -> None:
    """Bound and validate a draft scope before copying or searching data."""
    if (not isinstance(scope, DraftScope) or not isinstance(scope.draft_sha256, str)
            or len(scope.draft_sha256) != 64 or not re.fullmatch(r"[0-9a-f]{64}", scope.draft_sha256)
            or scope.version_ids is None):
        raise ValueError("A valid draft scope is required")
    _validate_scope_fields(scope.ticker, scope.accession, scope.version_ids, None)


def resolve_draft_scope(draft: dict, records: list[tuple[dict, bytes]], encoder, ticker: str, *,
                        accession: str | None = None, version_ids: tuple[str, ...] | None = None,
                        period: str | None = None) -> DraftScope:
    """Resolve a company/source scope for draft-only retrieval, not for answers."""
    _validate_scope_fields(ticker, accession, version_ids, period)
    verify_draft(draft, records, encoder)
    eligible = set()
    for document in draft["manifest"]["documents"]:
        source = document["observations"][0]
        if source["ticker"] != ticker or (accession is not None and source["accession"] != accession):
            continue
        if document["metadata_conflict"]:
            raise ValueError("Conflicting source metadata needs review")
        eligible.add(document["version_id"])
    if version_ids is None:
        selected = eligible
    else:
        selected = set(version_ids)
        if not selected <= eligible:
            raise ValueError("Source version is outside the selected company and accession")
    if not selected:
        raise ValueError("No source version is available in the selected scope")
    return DraftScope(draft["manifest_sha256"], ticker, tuple(sorted(selected)), accession)


def _lexical_module():
    """Load the existing BM25 module without changing global import paths."""
    location = Path(__file__).resolve().parent.parent / "evaluation" / "filing_corpus"
    spec = importlib.util.spec_from_file_location("_marketlens_draft_lexical", location / "qa_baseline.py")
    if spec is None or spec.loader is None:
        raise ValueError("Lexical index module is unavailable")
    module = importlib.util.module_from_spec(spec)
    local_builtins = dict(vars(builtins))

    def local_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "corpus" and level == 0:
            return corpus
        return builtins.__import__(name, globals, locals, fromlist, level)

    local_builtins["__import__"] = local_import
    module.__dict__["__builtins__"] = local_builtins
    spec.loader.exec_module(module)
    return module


def _lexical_index(chunks: list[dict]):
    return _lexical_module().LexicalIndex(chunks)


def draft_lexical_search(draft: dict, records: list[tuple[dict, bytes]], encoder,
                         scope: DraftScope, question: str, *, limit: int = 10) -> dict:
    """Search only passages in one checked draft scope; return evidence leads."""
    validate_scope_token(scope)
    # Work on a private snapshot after validation; caller-owned dictionaries can
    # otherwise change between scope selection and passage lookup.
    snapshot, source_records = deepcopy(draft), deepcopy(records)
    expected = resolve_draft_scope(snapshot, source_records, encoder, scope.ticker,
                                   accession=scope.accession, version_ids=scope.version_ids)
    if expected != scope:
        raise ValueError("Draft scope does not match the source snapshot")
    if (not isinstance(question, str) or not question.strip() or len(question.encode("utf-8")) > 2_000
            or type(limit) is not int or not 1 <= limit <= 50):
        raise ValueError("Invalid question or result limit")
    documents = {document["version_id"]: document["observations"][0]
                 for document in snapshot["manifest"]["documents"] if document["version_id"] in scope.version_ids}
    chunks = [chunk for chunk in snapshot["passages"]
              if chunk["version_id"] in scope.version_ids and chunk["ticker"] == scope.ticker]
    results = _lexical_index(chunks).search(scope.ticker, question, limit)
    hits = []
    for chunk in results:
        source = documents[chunk["version_id"]]
        metadata = {field: source[field] for field in ("company", "ticker", "cik", "accession", "filename",
                    "form", "filing_date", "report_date", "reporting_period", "period_locator", "sec_url",
                    "raw_sha256", "version_id")}
        hits.append({**chunk, "source": metadata})
    return {"scope": scope, "hits": hits, "status": "draft_evidence_only", "answer_permitted": False}
