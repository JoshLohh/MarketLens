"""Read-only keyword or offline hybrid evidence from a pinned selected release.

Opening a session rechecks the full release using caller-supplied inputs. Each
query uses only that private snapshot, even after selection or rollback. Only
the explicit text-query method invokes the supplied encoder. No service,
model construction, answer generation or Telegram integration runs here.
"""

from __future__ import annotations

import hashlib
import struct

from .dense import _rank_verified_windows
from .embeddings import _canonical, _vector_bytes
from .encoding import encode_local_query
from .evidence import MAX_EVIDENCE_BYTES, _with_hash, pack_draft_hits
from .hybrid import _fuse_rankings
from .lexical import draft_lexical_search, resolve_draft_scope
from .lifecycle import _load_selected_release


class SelectedReleaseKeywordSearch:
    """Open a verified local release once; explicitly reopen to follow selection."""

    def __init__(self, directory, records, encoder, cache_directory, schema, observed,
                 *, max_draft_bytes: int):
        loaded = _load_selected_release(directory, records, encoder, cache_directory, schema,
                                         observed, max_draft_bytes=max_draft_bytes)
        self._initialize(loaded, encoder)

    def _initialize(self, loaded, encoder):
        """Keep shared identity and private contents from one verified opening."""
        self._release_sha256 = loaded["selection"]["active"]
        self._collection_sha256 = loaded["release"]["collection_sha256"]
        self._draft, self._records = loaded["draft"], loaded["records"]
        self._encoder = encoder
        self._encoder_identity = _canonical(loaded["release"]["encoder_identity"])
        self._check_encoder()

    def _check_encoder(self):
        """Refuse a caller changing the tokenizer/embedding identity after opening."""
        if _canonical(getattr(self._encoder, "identity", None)) != self._encoder_identity:
            raise ValueError("Session encoder identity changed")

    def _scope(self, ticker, question, version_ids, accession, period, limit, max_bytes):
        """Validate a bounded request and resolve the same scope for every arm."""
        if (not isinstance(question, str) or not question.strip()
                or len(question.encode("utf-8")) > 2_000
                or type(limit) is not int or not 1 <= limit <= 50
                or type(max_bytes) is not int or not 1 <= max_bytes <= MAX_EVIDENCE_BYTES):
            raise ValueError("Invalid question, result limit or evidence byte limit")
        self._check_encoder()
        return resolve_draft_scope(self._draft, self._records, self._encoder, ticker,
                                    version_ids=version_ids, accession=accession, period=period)

    def _pack_result(self, scope, ranking, max_bytes, *, query=None):
        """Bind provenance into the complete hashed evidence byte budget."""
        result = {"schema": "marketlens-selected-release-evidence-v1",
                  "release_sha256": self._release_sha256,
                  "collection_sha256": self._collection_sha256,
                  "scope": {"draft_sha256": scope.draft_sha256, "ticker": scope.ticker,
                            "version_ids": list(scope.version_ids), "accession": scope.accession},
                  "status": "retrieved_evidence_only", "answer_permitted": False, "evidence": {}}
        if query is not None:
            result.update(schema="marketlens-selected-release-hybrid-evidence-v1", query=query,
                          retrieval_policy={"method": "offline_hybrid", "lexical_weight": 0.75,
                                            "dense_weight": 0.25, "lexical_floor": 3,
                                            "candidate_passages": 50})
        # Reserve the exact wrapper/hash cost before asking the existing packer
        # to fill the remaining budget. The empty object occupies two bytes.
        remaining = max_bytes - (len(_canonical(_with_hash(result))) - 2)
        if remaining < 1:
            raise ValueError("Release evidence envelope exceeds its byte limit")
        result["evidence"] = pack_draft_hits(self._draft, self._records, self._encoder,
                                             scope, ranking, max_bytes=remaining)
        self._check_encoder()
        result = _with_hash(result)
        if len(_canonical(result)) > max_bytes:
            raise ValueError("Release evidence envelope exceeds its byte limit")
        return result

    def search(self, ticker: str, question: str, *, version_ids: tuple[str, ...] | None = None,
               accession: str | None = None, period: str | None = None, limit: int = 10,
               max_bytes: int = MAX_EVIDENCE_BYTES) -> dict:
        """Return keyword evidence; limits, schema and source rules stay unchanged."""
        scope = self._scope(ticker, question, version_ids, accession, period, limit, max_bytes)
        ranking = draft_lexical_search(self._draft, self._records, self._encoder, scope,
                                       question, limit=limit)
        return self._pack_result(scope, ranking, max_bytes)


class SelectedReleaseHybridSearch(SelectedReleaseKeywordSearch):
    """Opt-in local hybrid reference using private vectors retained at opening."""

    def __init__(self, directory, records, encoder, cache_directory, schema, observed,
                 *, max_draft_bytes: int):
        loaded = _load_selected_release(directory, records, encoder, cache_directory, schema,
                                         observed, max_draft_bytes=max_draft_bytes, include_vectors=True)
        self._initialize(loaded, encoder)
        self._windows = loaded["collection_plan"]["objects"]

    def _query_vector(self, question, query):
        """Check declared question/encoder binding, then freeze validated float32.

        Supplied provenance is a consistency check, not authentication that a
        particular model actually encoded the question. No encoding runs here.
        """
        if (not isinstance(query, dict) or len(query) != 3
                or set(query) != {"question_sha256", "encoder_sha256", "vector"}):
            raise ValueError("A question/encoder-bound query vector is required")
        question_hash = hashlib.sha256(question.encode("utf-8")).hexdigest()
        encoder_hash = hashlib.sha256(self._encoder_identity).hexdigest()
        if (type(query["question_sha256"]) is not str or query["question_sha256"] != question_hash
                or type(query["encoder_sha256"]) is not str or query["encoder_sha256"] != encoder_hash):
            raise ValueError("Query question or encoder identity mismatch")
        packed = _vector_bytes(query["vector"])
        return struct.unpack("<384f", packed), {"question_sha256": question_hash,
                                               "encoder_sha256": encoder_hash,
                                               "vector_sha256": hashlib.sha256(packed).hexdigest()}

    def search(self, ticker: str, question: str, query: dict, *,
               version_ids: tuple[str, ...] | None = None, accession: str | None = None,
               period: str | None = None, limit: int = 10,
               max_bytes: int = MAX_EVIDENCE_BYTES) -> dict:
        """Fuse same-scope keyword and local vector ranks; always evidence only."""
        if type(limit) is not int or not 3 <= limit <= 10:
            raise ValueError("Hybrid result limit must be between 3 and 10")
        scope = self._scope(ticker, question, version_ids, accession, period, limit, max_bytes)
        vector, provenance = self._query_vector(question, query)
        lexical = draft_lexical_search(self._draft, self._records, self._encoder, scope,
                                       question, limit=50)
        dense = _rank_verified_windows(self._draft, scope, self._windows, vector, limit=50)
        ranking = _fuse_rankings(scope, lexical, dense, limit=limit)
        return self._pack_result(scope, ranking, max_bytes, query=provenance)

    def search_with_local_query(self, ticker: str, question: str, *,
                                version_ids: tuple[str, ...] | None = None,
                                accession: str | None = None, period: str | None = None,
                                limit: int = 10, max_bytes: int = MAX_EVIDENCE_BYTES) -> dict:
        """Encode one bounded question locally, then reuse supplied-vector search.

        The session's encoder must already be supplied and opened. Scope and
        the minimum complete evidence envelope are checked before inference.
        Encoding failures propagate; no alternate model or keyword fallback is
        attempted. Output keeps the existing hybrid schema and false permission.
        """
        if type(limit) is not int or not 3 <= limit <= 10:
            raise ValueError("Hybrid result limit must be between 3 and 10")
        scope = self._scope(ticker, question, version_ids, accession, period, limit, max_bytes)
        # All three provenance digests have fixed-width ASCII values. A packed
        # empty ranking checks the exact minimum wrapper + nested pack cost
        # without inference or changing the existing packer's budget rules.
        self._pack_result(scope, {"scope": scope, "hits": [], "status": "draft_evidence_only",
                                  "answer_permitted": False}, max_bytes,
                          query={key: "0" * 64 for key in
                                 ("question_sha256", "encoder_sha256", "vector_sha256")})
        query = encode_local_query(question, self._encoder, encoder_identity=self._encoder_identity)
        return self.search(ticker, question, query, version_ids=scope.version_ids,
                           accession=scope.accession, limit=limit, max_bytes=max_bytes)
