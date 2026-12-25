"""Offline one-filing planning and reference coverage; always evidence only.

References are caller review annotations. They never enter ranking or packing,
and their presence does not authenticate source origin or establish support.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict
import hashlib
import json

from .catalog import COMPANIES, COMPANY_CIKS, identify_document, observe_document
from .collection import INT_FIELDS, TEXT_FIELDS, prepare_collection
from .embeddings import _canonical
from .encoding import encode_draft_windows, plan_draft_encoding
from .evidence import _PASSAGE_FIELDS, _SOURCE_FIELDS, _source
from .intake import prepare_recent_batch
from .lifecycle import _safe_directory, publish_release, select_release
from .query_smoke import SMOKE_LIMITS, _CountedEncoder
from .retrieval import SelectedReleaseHybridSearch, SelectedReleaseKeywordSearch
from .staging import _payloads, stage_draft
from .sec import parse_recent_submissions


INPUT_LIMITS = {"filing": 1_000_000, "metadata": 1_000_000, "selection": 16_000, "questions": 16_000}
CATALOG_FIELDS = ("chunk_id", "source_id", "version_id", "text_sha256", "text")
MAX_DRAFT_BYTES = 3_000_000
FILING_MAX_WINDOWS = 19
WINDOW_ENCODING_BATCH_SIZE = 16
PROVENANCE = "caller_supplied_bytes; source origin and reporting period not authenticated"


def check_filing_limits(limits, mode):
    """Allow an explicit 19-window filing checkpoint; keep other caps fixed."""
    if mode not in ("preflight", "retrieval"):
        raise ValueError("Invalid checkpoint mode")
    limits.validate()
    ceilings = asdict(SMOKE_LIMITS)
    ceilings["max_windows"] = FILING_MAX_WINDOWS
    if any(value > ceilings[key] for key, value in asdict(limits).items()):
        raise ValueError("Filing checkpoint limits exceed the approved maximums")


def digest(payload):
    return hashlib.sha256(payload).hexdigest()


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON field")
        result[key] = value
    return result


def _constant(value):
    raise ValueError("Non-finite JSON number")


def json_object(payload):
    """Reject duplicate fields, non-finite numbers, excessive nesting and non-objects."""
    try:
        value = json.loads(payload, object_pairs_hook=_object, parse_constant=_constant)
        if not isinstance(value, dict):
            raise ValueError("A JSON object is required")
        return value
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise ValueError("Invalid checkpoint JSON object") from None


def _seal(value, key):
    return {**value, key: digest(_canonical(value))}


def _check_seal(value, key):
    if not isinstance(value, dict) or value.get(key) != digest(_canonical({k: v for k, v in value.items() if k != key})):
        raise ValueError("Checkpoint integrity hash mismatch")


def _selection(inputs):
    if (not isinstance(inputs, dict) or not {"filing", "metadata", "selection"} <= inputs.keys()
            or not inputs.keys() <= INPUT_LIMITS.keys()
            or any(not isinstance(v, bytes) or not 0 < len(v) <= INPUT_LIMITS[k] for k, v in inputs.items())):
        raise ValueError("Invalid checkpoint input bytes")
    selection = json_object(inputs["selection"])
    fields = {"schema", "ticker", "form", "accession", "filename", "start_date", "end_date", "observed_at",
              "filing_sha256", "metadata_sha256"}
    if (set(selection) != fields or selection["schema"] != "marketlens-filing-selection-v1"
            or type(selection["ticker"]) is not str or selection["ticker"] not in COMPANIES
            or any(type(v) is not str or len(v) > 256 for v in selection.values())
            or selection["filing_sha256"] != digest(inputs["filing"])
            or selection["metadata_sha256"] != digest(inputs["metadata"])):
        raise ValueError("Selection schema or source hash mismatch")
    json_object(inputs["metadata"])
    key = identify_document(COMPANY_CIKS[selection["ticker"]], selection["accession"], selection["filename"])
    return selection, key


def expected_source(inputs):
    """Rebuild source metadata without parsing HTML, tokenizing or loading a model."""
    selection, key = _selection(inputs)
    candidates = parse_recent_submissions(inputs["metadata"], selection["ticker"], [selection["form"]],
                                           selection["start_date"], selection["end_date"])["candidates"]
    source = next((c for c in candidates if c["document_id"] == key["document_id"]), None)
    if source is None:
        raise ValueError("Selected filing is absent from metadata")
    return observe_document(key, inputs["filing"], ticker=selection["ticker"], form=source["form"],
                            filing_date=source["filing_date"], report_date=source["report_date"],
                            acceptance_raw=source["acceptance_raw"], observed_at=selection["observed_at"])


def prepare_filing(inputs, encoder):
    """Check exact supplied identities and reuse the offline primary-filing intake."""
    selection, key = _selection(inputs)
    prepared = prepare_recent_batch(inputs["metadata"], selection["ticker"], [selection["form"]],
                                     selection["start_date"], selection["end_date"],
                                     [(key["document_id"], inputs["filing"])], selection["observed_at"], encoder)
    return selection, prepared


def plan_filing(inputs, encoder, cache, limits):
    """Plan the complete filing; return counts on a window-budget stop, never encode."""
    check_filing_limits(limits, "preflight")
    selection, prepared = prepare_filing(inputs, encoder)
    draft, source = prepared["draft"], prepared["records"][0][0]
    result = {"schema": "marketlens-filing-preflight-v1", "source": source,
              "input_sha256": {k: digest(inputs[k]) for k in ("filing", "metadata", "selection")},
              "encoder_identity": deepcopy(encoder.identity), "encoder_sha256": digest(_canonical(encoder.identity)),
              "draft_sha256": draft["manifest_sha256"], "windows": len(draft["windows"]),
              "passages": len(draft["passages"]), "catalog": [], "eligible": False,
              "stop_reason": "window_limit", "answer_permitted": False,
              "provenance": PROVENANCE}
    if len(draft["windows"]) <= limits.max_windows:
        rederived, top, raw = _payloads(prepared["records"], encoder)
        if rederived["manifest_sha256"] != result["draft_sha256"]:
            raise ValueError("Draft changed during preflight")
        sizes = [len(v) for v in (*top.values(), *raw.values())]
        encoding = plan_draft_encoding(draft, prepared["records"], encoder, cache,
                                        max_new_windows=limits.max_windows, max_cache_bytes=limits.max_cache_bytes)
        # Reserve a fixed questions allowance so this identity is identical in
        # preflight and retrieval modes. Other-file headroom includes reports
        # and release record temporaries; all quantities are logical bytes.
        projected = sum(len(inputs[k]) for k in ("filing", "metadata", "selection")) + 16_000
        projected += sum(sizes) + encoding["reserved_new_cache_bytes"] + 1_000_000
        result.update(staged_file_bytes=sum(sizes), reserved_cache_bytes=encoding["reserved_new_cache_bytes"],
                      projected_temporary_bytes=projected, stop_reason="storage_limit")
        if max(sizes) <= 1_000_000 and sum(sizes) <= MAX_DRAFT_BYTES and projected <= limits.max_temporary_bytes:
            result.update(eligible=True, stop_reason=None,
                          catalog=[{k: p[k] for k in CATALOG_FIELDS} for p in draft["passages"]])
    return _seal(result, "preflight_sha256"), selection, prepared


def reviewed_questions(payload, preflight, encoder=None):
    """Bind three caller-reviewed cases to an eligible preflight before inference."""
    cases = json_object(payload)
    if (set(cases) != {"schema", "preflight_sha256", "source_reviewed", "questions"}
            or cases["schema"] != "marketlens-filing-questions-v1" or cases["source_reviewed"] is not True
            or cases["preflight_sha256"] != preflight["preflight_sha256"] or preflight["eligible"] is not True
            or not isinstance(cases["questions"], list) or len(cases["questions"]) != 3):
        raise ValueError("Questions require a matching eligible preflight and source-review attestation")
    catalog = {p["chunk_id"]: p for p in preflight["catalog"]}
    identifiers, texts = set(), set()
    for index, case in enumerate(cases["questions"]):
        if (not isinstance(case, dict) or set(case) != {"id", "question", "expectation", "references"}
                or type(case["id"]) is not str or not 1 <= len(case["id"]) <= 64 or case["id"] in identifiers
                or type(case["question"]) is not str or not case["question"].strip()
                or len(case["question"].encode("utf-8")) > 2_000 or case["question"] in texts
                or case["expectation"] != ("supported" if index < 2 else "unsupported")
                or not isinstance(case["references"], list)
                or not (1 <= len(case["references"]) <= 3 if index < 2 else not case["references"])):
            raise ValueError("Invalid fixed narrative question case")
        identifiers.add(case["id"])
        texts.add(case["question"])
        if encoder is not None:
            tokens = encoder.tokens(case["question"])
            if (not isinstance(tokens, list) or not 1 <= len(tokens) <= encoder.content_limit
                    or any(type(token) is not int or token < 0 for token in tokens)):
                raise ValueError("Question cannot fit without truncation")
        seen = set()
        for ref in case["references"]:
            if (not isinstance(ref, dict) or set(ref) != {"chunk_id", "quote"}
                    or type(ref["chunk_id"]) is not str or ref["chunk_id"] not in catalog
                    or type(ref["quote"]) is not str or not ref["quote"].strip()
                    or len(ref["quote"].encode("utf-8")) > 500
                    or ref["quote"] not in catalog[ref["chunk_id"]]["text"]
                    or (ref["chunk_id"], ref["quote"]) in seen):
                raise ValueError("Reference must be an exact quote in a catalog passage")
            seen.add((ref["chunk_id"], ref["quote"]))
    return deepcopy(cases["questions"])


class _CaptureRanks:
    """Observe final IDs at the existing pack boundary, without reference access."""

    def _pack_result(self, scope, ranking, max_bytes, *, query=None):
        self.ranked_ids = [p["chunk_id"] for p in ranking["hits"]]
        return super()._pack_result(scope, ranking, max_bytes, query=query)


class _KeywordTrial(_CaptureRanks, SelectedReleaseKeywordSearch):
    pass


class _HybridTrial(_CaptureRanks, SelectedReleaseHybridSearch):
    pass


def reference_coverage(case, ranked_ids, evidence, source):
    """Compare annotations only after retrieval; unsupported support stays unknown."""
    if case["expectation"] == "unsupported":
        return None
    pack = evidence["evidence"]
    packed = {p["chunk_id"]: p for p in pack["passages"]}
    expected_source = _source(source, _SOURCE_FIELDS)
    return [{"chunk_id": ref["chunk_id"], "quote_sha256": digest(ref["quote"].encode("utf-8")),
             "ranked": ref["chunk_id"] in ranked_ids, "packed": ref["chunk_id"] in packed,
             "quote_retained": ref["quote"] in packed.get(ref["chunk_id"], {}).get("text", ""),
             "source_retained": packed.get(ref["chunk_id"], {}).get("source_id") in pack["sources"]
             and pack["sources"].get(packed[ref["chunk_id"]]["source_id"]) == expected_source}
            for ref in case["references"]]


def checkpoint(inputs, supplied_encoder, directory, mode, limits):
    """Require a separate private physical directory before creating any files."""
    with _safe_directory(directory):
        return _checkpoint(inputs, supplied_encoder, directory, mode, limits)


def _checkpoint(inputs, supplied_encoder, directory, mode, limits):
    """Plan or execute one temporary release; collect all ranks before scoring."""
    if mode not in ("preflight", "retrieval") or (mode == "retrieval") != ("questions" in inputs):
        raise ValueError("Choose preflight without questions or retrieval with questions")
    check_filing_limits(limits, mode)
    encoder = _CountedEncoder(supplied_encoder)
    cache = directory / "cache"
    cache.mkdir(mode=0o700)
    preflight, selection, prepared = plan_filing(inputs, encoder, cache, limits)
    report = {"schema": "marketlens-filing-checkpoint-v1", "mode": mode, "preflight": preflight,
              "input_sha256": {k: digest(v) for k, v in inputs.items()}, "results": [],
              "status": "PASS" if preflight["eligible"] else "FAIL", "stop_reason": preflight["stop_reason"],
              "query_calls": 0, "window_calls": 0, "encoded_windows": 0, "reused_windows": 0,
              "warm_encoded_windows": 0, "cache_bytes": 0, "inputs_unchanged": True,
              "retrieval_quality_status": "not_established", "answer_permitted": False}
    if not preflight["eligible"] or mode == "preflight":
        return report
    cases = reviewed_questions(inputs["questions"], preflight, encoder)
    draft, records = prepared["draft"], prepared["records"]
    cold = encode_draft_windows(draft, records, encoder, cache, max_new_windows=limits.max_windows,
                                max_cache_bytes=limits.max_cache_bytes, batch_size=WINDOW_ENCODING_BATCH_SIZE)
    warm = encode_draft_windows(draft, records, encoder, cache, max_new_windows=0,
                                max_cache_bytes=limits.max_cache_bytes)
    library = directory / "library"
    library.mkdir(mode=0o700)
    draft_id = stage_draft(library, records, encoder, max_draft_bytes=MAX_DRAFT_BYTES)
    plan = prepare_collection(draft, records, encoder, cache)
    schema = {"class": plan["collection_name"], "description": plan["description"], "vectorizer": "none",
              "vectorIndexType": "flat", "vectorIndexConfig": {"distance": "cosine"},
              "properties": [{"name": k, "dataType": ["text"], "tokenization": "field"} for k in TEXT_FIELDS]
              + [{"name": k, "dataType": ["int"]} for k in INT_FIELDS]}
    observed = [{k: deepcopy(obj[k]) for k in ("id", "properties", "vector")} for obj in plan["objects"]]
    args = (records, encoder, cache, schema, observed)
    release_id = publish_release(library, draft_id, *args, max_draft_bytes=MAX_DRAFT_BYTES)
    select_release(library, release_id, *args, max_draft_bytes=MAX_DRAFT_BYTES)
    keyword = _KeywordTrial(library, *args, max_draft_bytes=MAX_DRAFT_BYTES)
    hybrid = _HybridTrial(library, *args, max_draft_bytes=MAX_DRAFT_BYTES)
    from .query_smoke import _fingerprint
    from .resource_check import _directory_bytes
    before = _fingerprint(library, cache)
    collected = []
    # Only literal text and fixed source scope enter either retrieval method.
    # Reference comparison is a separate pass after all six searches finish.
    for case in cases:
        arms = {}
        for name, session in (("keyword", keyword), ("hybrid", hybrid)):
            method = session.search if name == "keyword" else session.search_with_local_query
            evidence = method(selection["ticker"], case["question"],
                              version_ids=(records[0][0]["version_id"],), accession=selection["accession"])
            arms[name] = {"ranked_ids": list(session.ranked_ids), "evidence": evidence}
        collected.append({"id": case["id"], "arms": arms, "support_review": "manual_review_required"})
    for case, row in zip(cases, collected):
        for arm in row["arms"].values():
            arm["reference_coverage"] = reference_coverage(case, arm["ranked_ids"], arm["evidence"], records[0][0])
    expected_window_calls = (preflight["windows"] + WINDOW_ENCODING_BATCH_SIZE - 1) // WINDOW_ENCODING_BATCH_SIZE
    if (before != _fingerprint(library, cache) or encoder.query_calls != 3
            or encoder.window_calls != expected_window_calls):
        raise ValueError("Retrieval changed inputs or encoded unexpected queries/windows")
    report.update(results=collected, release_sha256=release_id, collection_sha256=plan["collection_sha256"],
                  query_calls=encoder.query_calls, window_calls=encoder.window_calls,
                  encoded_windows=cold["encoded_windows"], reused_windows=warm["reused_windows"],
                  warm_encoded_windows=warm["encoded_windows"], cache_bytes=_directory_bytes(cache))
    return report


def _validate_evidence(envelope, arm, question, preflight, report):
    """Check retained evidence consistency against the bound source and catalog."""
    _check_seal(envelope, "evidence_sha256")
    source = preflight["source"]
    expected_scope = {"draft_sha256": preflight["draft_sha256"], "ticker": source["ticker"],
                      "version_ids": [source["version_id"]], "accession": source["accession"]}
    schema = "marketlens-selected-release-" + ("hybrid-" if arm == "hybrid" else "") + "evidence-v1"
    fields = {"schema", "scope", "release_sha256", "collection_sha256", "answer_permitted", "status", "evidence", "evidence_sha256"}
    if arm == "hybrid":
        fields |= {"query", "retrieval_policy"}
    if (set(envelope) != fields or envelope.get("schema") != schema or envelope.get("scope") != expected_scope
            or envelope.get("release_sha256") != report["release_sha256"]
            or envelope.get("collection_sha256") != report["collection_sha256"]
            or envelope.get("answer_permitted") is not False
            or envelope.get("status") != "retrieved_evidence_only" or len(_canonical(envelope)) > 16_000):
        raise ValueError("Evidence scope, permission or size mismatch")
    if arm == "hybrid":
        query = envelope.get("query")
        if (not isinstance(query, dict) or set(query) != {"question_sha256", "encoder_sha256", "vector_sha256"}
                or query["question_sha256"] != digest(question.encode("utf-8"))
                or query["encoder_sha256"] != preflight["encoder_sha256"]
                or envelope.get("retrieval_policy") != {"method": "offline_hybrid", "lexical_weight": 0.75,
                      "dense_weight": 0.25, "lexical_floor": 3, "candidate_passages": 50}):
            raise ValueError("Hybrid query or policy mismatch")
        from .query_smoke import _check_hash
        _check_hash(query["vector_sha256"])
    pack = envelope.get("evidence")
    _check_seal(pack, "evidence_sha256")
    if (set(pack) != {"schema", "draft_sha256", "ticker", "version_ids", "passages", "sources",
                     "table_context_status", "answer_permitted", "evidence_sha256"}
            or pack.get("schema") != "marketlens-draft-evidence-v1" or pack.get("answer_permitted") is not False
            or pack.get("table_context_status") != "not_verified" or pack.get("ticker") != source["ticker"]
            or pack.get("draft_sha256") != preflight["draft_sha256"]
            or pack.get("version_ids") != [source["version_id"]]
            or not isinstance(pack.get("passages"), list) or len(pack["passages"]) > 10
            or not isinstance(pack.get("sources"), dict)):
        raise ValueError("Invalid packed evidence")
    catalog = {p["chunk_id"]: p for p in preflight["catalog"]}
    seen, source_ids = set(), set()
    for passage in pack["passages"]:
        if (not isinstance(passage, dict) or set(passage) != set(_PASSAGE_FIELDS)
                or type(passage.get("chunk_id")) is not str
                or any(type(passage[k]) is not int for k in ("block_start", "block_end"))
                or not 0 <= passage["block_start"] <= passage["block_end"]):
            raise ValueError("Invalid packed passage")
        chunk_id = passage["chunk_id"]
        if (chunk_id in seen or chunk_id not in catalog
                or {k: passage.get(k) for k in CATALOG_FIELDS} != catalog[chunk_id]
                or passage.get("document_id") != source["document_id"] or passage.get("ticker") != source["ticker"]):
            raise ValueError("Packed passage differs from the bound catalog")
        seen.add(chunk_id)
        source_ids.add(passage["source_id"])
    if pack["sources"] != {key: _source(source, _SOURCE_FIELDS) for key in source_ids}:
        raise ValueError("Packed source metadata mismatch")


def validate_report(report, inputs, mode, limits, encoder_pins):
    """Parent integrity check and independent coverage recomputation, not reranking."""
    from .embeddings import MODEL, REVISION
    from .query_smoke import _check_hash
    fields = {"schema", "mode", "preflight", "input_sha256", "results", "status", "stop_reason", "query_calls", "window_calls",
              "encoded_windows", "reused_windows", "warm_encoded_windows", "cache_bytes", "inputs_unchanged",
              "retrieval_quality_status", "answer_permitted", "resources"}
    if mode == "retrieval":
        fields |= {"release_sha256", "collection_sha256"}
    # Ineligible retrieval stops before a release exists.
    if isinstance(report, dict) and isinstance(report.get("preflight"), dict) and report["preflight"].get("eligible") is False:
        fields -= {"release_sha256", "collection_sha256"}
    if (mode not in ("preflight", "retrieval") or not isinstance(report, dict) or set(report) != fields
            or report.get("schema") != "marketlens-filing-checkpoint-v1"
            or report.get("mode") != mode or report.get("status") not in ("PASS", "FAIL")
            or report.get("input_sha256") != {k: digest(v) for k, v in inputs.items()}
            or report.get("answer_permitted") is not False or report.get("inputs_unchanged") is not True
            or report.get("retrieval_quality_status") != "not_established"):
        raise ValueError("Invalid checkpoint report identity or permission")
    preflight = report.get("preflight")
    _check_seal(preflight, "preflight_sha256")
    source = expected_source(inputs)
    identity = preflight.get("encoder_identity")
    policy = identity.get("policy") if isinstance(identity, dict) else None
    preflight_fields = {"schema", "source", "input_sha256", "encoder_identity", "encoder_sha256", "draft_sha256",
                        "windows", "passages", "catalog", "eligible", "stop_reason", "answer_permitted", "provenance", "preflight_sha256"}
    if preflight.get("eligible") is True or preflight.get("stop_reason") == "storage_limit":
        preflight_fields |= {"staged_file_bytes", "reserved_cache_bytes", "projected_temporary_bytes"}
    if (set(preflight) != preflight_fields or preflight.get("provenance") != PROVENANCE
            or preflight.get("schema") != "marketlens-filing-preflight-v1" or preflight.get("source") != source
            or preflight.get("input_sha256") != {k: digest(inputs[k]) for k in ("filing", "metadata", "selection")}
            or preflight.get("encoder_sha256") != digest(_canonical(identity))
            or not isinstance(identity, dict) or any(identity.get(k) != v for k, v in encoder_pins.items())
            or type(identity.get("content_limit")) is not int or identity["content_limit"] < 128
            or not isinstance(policy, dict) or any(policy.get(k) != v for k, v in
               {"model": MODEL, "revision": REVISION, "device": "cpu", "dtype": "float32",
                "normalization": "L2", "passage_window_tokens": 128, "overlap_tokens": 64}.items())
            or preflight.get("answer_permitted") is not False or type(preflight.get("eligible")) is not bool):
        raise ValueError("Invalid preflight binding or encoder")
    _check_hash(preflight["draft_sha256"])
    for name in ("windows", "passages"):
        if type(preflight.get(name)) is not int or not 1 <= preflight[name] <= 5_000:
            raise ValueError("Invalid preflight counts")
    for name in ("query_calls", "window_calls", "encoded_windows", "reused_windows", "warm_encoded_windows", "cache_bytes"):
        if type(report.get(name)) is not int or report[name] < 0:
            raise ValueError("Invalid checkpoint counters")
    if not preflight["eligible"]:
        if (report["status"] != "FAIL" or report["results"] != [] or preflight["catalog"] != []
                or any(report[k] != 0 for k in ("query_calls", "window_calls", "encoded_windows", "reused_windows",
                                               "warm_encoded_windows", "cache_bytes"))
                or preflight.get("stop_reason") not in ("window_limit", "storage_limit")
                or report.get("stop_reason") != preflight["stop_reason"]):
            raise ValueError("An ineligible preflight cannot claim execution")
        return
    if (report["status"] != "PASS" or report.get("stop_reason") is not None
            or preflight.get("stop_reason") is not None or preflight["windows"] > limits.max_windows
            or not 1 <= preflight["passages"] <= preflight["windows"]):
        raise ValueError("Eligible preflight exceeds its limits")
    for key, maximum in (("staged_file_bytes", MAX_DRAFT_BYTES), ("reserved_cache_bytes", limits.max_cache_bytes),
                         ("projected_temporary_bytes", limits.max_temporary_bytes)):
        if type(preflight.get(key)) is not int or not 0 < preflight[key] <= maximum:
            raise ValueError("Invalid preflight storage plan")
    catalog = preflight.get("catalog")
    if not isinstance(catalog, list) or len(catalog) != preflight["passages"]:
        raise ValueError("Incomplete passage catalog")
    seen = set()
    for passage in catalog:
        if (not isinstance(passage, dict) or set(passage) != set(CATALOG_FIELDS)
                or any(type(passage[k]) is not str for k in CATALOG_FIELDS)
                or passage["chunk_id"] in seen or passage["version_id"] != source["version_id"]
                or not 0 < len(passage["text"]) <= 900 or passage["text_sha256"] != digest(passage["text"].encode("utf-8"))
                or not passage["chunk_id"].startswith(passage["source_id"] + ":")):
            raise ValueError("Invalid passage catalog")
        seen.add(passage["chunk_id"])
    if mode == "preflight":
        if report["results"] != [] or any(report[k] != 0 for k in
                ("query_calls", "window_calls", "encoded_windows", "reused_windows", "warm_encoded_windows", "cache_bytes")):
            raise ValueError("Preflight performed inference")
        return
    expected_window_calls = (preflight["windows"] + WINDOW_ENCODING_BATCH_SIZE - 1) // WINDOW_ENCODING_BATCH_SIZE
    if (report["query_calls"] != 3 or report["window_calls"] != expected_window_calls or report["warm_encoded_windows"] != 0
            or any(report[k] != preflight["windows"] for k in ("encoded_windows", "reused_windows"))
            or not 0 < report["cache_bytes"] <= limits.max_cache_bytes):
        raise ValueError("Retrieval inference or cache counters mismatch")
    for key in ("release_sha256", "collection_sha256"):
        _check_hash(report.get(key))
    cases = reviewed_questions(inputs["questions"], preflight)
    if not isinstance(report["results"], list) or len(report["results"]) != 3:
        raise ValueError("Incomplete retrieval results")
    for case, row in zip(cases, report["results"]):
        if (not isinstance(row, dict) or set(row) != {"id", "arms", "support_review"}
                or row["id"] != case["id"] or row["support_review"] != "manual_review_required"
                or not isinstance(row["arms"], dict) or set(row["arms"]) != {"keyword", "hybrid"}):
            raise ValueError("Invalid question result")
        for name, arm in row["arms"].items():
            if (not isinstance(arm, dict) or set(arm) != {"ranked_ids", "evidence", "reference_coverage"}
                    or not isinstance(arm["ranked_ids"], list) or len(arm["ranked_ids"]) > 10
                    or any(type(i) is not str or i not in seen for i in arm["ranked_ids"])
                    or len(set(arm["ranked_ids"])) != len(arm["ranked_ids"])):
                raise ValueError("Invalid captured ranking IDs")
            _validate_evidence(arm["evidence"], name, case["question"], preflight, report)
            packed_ids = {p["chunk_id"] for p in arm["evidence"]["evidence"]["passages"]}
            if not packed_ids <= set(arm["ranked_ids"]):
                raise ValueError("Packed passage was not ranked")
            recomputed = reference_coverage(case, arm["ranked_ids"], arm["evidence"], source)
            if _canonical(recomputed) != _canonical(arm["reference_coverage"]):
                raise ValueError("Reference coverage summary mismatch")
