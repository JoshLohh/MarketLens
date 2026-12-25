"""Bounded, data-only filing answer-contract replay. Never permits answers.

Callers own file reads and the independently reviewed root hash. This module
has no responder, transport, model, CLI, file writer or runtime integration.
Contract checks do not attest who generated supplied candidate bytes.
Hashes establish snapshot consistency, not authenticity or semantic support.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import math
import re

from .catalog import identify_document, observe_document
from .sec import parse_recent_submissions


INPUT_CAPS = {"filing": 64_000, "metadata": 64_000, "selection": 4_000,
              "questions": 4_000, "preflight": 64_000, "retrieval": 128_000, "review": 32_000}
BUNDLE_BYTES = 360_000
JSON_DEPTH = 32
JSON_NODES = 16_000
BUNDLE_NODES = 48_000
JSON_ITEMS = 1_024
STRING_BYTES = 8_192
NUMBER_BYTES = 64
REQUEST_BYTES = 32_000
CANDIDATE_BYTES = 16_000
CASE_REPORT_BYTES = 32_000
REPORT_BYTES = 256_000
EVIDENCE_BYTES = 16_000
BOUNDS_VERSION = 1
ARMS = ("keyword", "hybrid")
CASE_IDS = ("Q1", "Q2", "Q3")
CHECKPOINT_LIMITS = {"cpu_seconds": 60, "max_cache_bytes": 5_000_000,
                     "max_rss_bytes": 2_147_483_648, "max_temporary_bytes": 10_000_000,
                     "max_windows": 19, "wall_seconds": 120}
SOURCE_FIELDS = ("company", "ticker", "cik", "accession", "filename", "form", "filing_date",
                 "report_date", "reporting_period", "period_locator", "sec_url", "raw_sha256", "version_id",
                 "acceptance_raw", "acceptance_utc", "acceptance_precision", "issuer_publication_time", "observed_at")
PASSAGE_FIELDS = {"chunk_id", "source_id", "document_id", "version_id", "ticker", "block_start",
                  "block_end", "text", "text_sha256"}
IDENTITY_FIELDS = {"case_id", "arm", "question_sha256", "report_pointer", "envelope_sha256",
                   "packed_evidence_sha256", "source_id", "document_id", "version_id", "accession",
                   "draft_sha256", "encoder_sha256", "release_sha256", "collection_sha256"}


class ReplayError(ValueError):
    """A fixed reason code, never an echo of untrusted input."""


def _require(condition, code):
    if not condition:
        raise ReplayError(code)


def _keys(value, fields):
    _require(type(value) is dict and set(value) == set(fields), "schema_fields")


def _text(value, maximum=STRING_BYTES, *, empty=False):
    _require(type(value) is str, "text_type")
    try:
        size = len(value.encode("utf-8"))
    except UnicodeError:
        raise ReplayError("invalid_unicode") from None
    _require(size <= maximum and (empty or bool(value.strip())), "text_size")


def _hash(value):
    _require(type(value) is str and re.fullmatch(r"[0-9a-f]{64}", value) is not None, "hash_format")


def _digest(raw):
    return hashlib.sha256(raw).hexdigest()


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                      allow_nan=False).encode("ascii")


def _sealed(value, field):
    return {**value, field: _digest(_canonical(value))}


def _check_seal(value, field):
    _require(type(value) is dict and field in value, "missing_seal")
    _hash(value[field])
    _require(value[field] == _digest(_canonical({k: v for k, v in value.items() if k != field})), "seal_mismatch")


def _scan(raw, limit):
    """Count lexical nodes/depth before json.loads can allocate its tree."""
    _require(type(raw) is bytes and 0 < len(raw) <= limit, "input_size")
    _require(not raw.startswith(b"\xef\xbb\xbf"), "json_bom")
    try:
        raw.decode("utf-8", errors="strict")
    except UnicodeError:
        raise ReplayError("invalid_utf8") from None
    stack, nodes, index = [], 0, 0
    while index < len(raw):
        byte = raw[index]
        if byte in b" \t\r\n,:":
            index += 1
            continue
        if byte in b"{[":
            nodes += 1
            stack.append(byte)
            _require(len(stack) <= JSON_DEPTH, "json_depth")
            index += 1
        elif byte in b"}]":
            _require(bool(stack) and (stack.pop(), byte) in ((123, 125), (91, 93)), "json_syntax")
            index += 1
        elif byte == 34:
            nodes += 1
            index += 1
            while index < len(raw) and raw[index] != 34:
                _require(raw[index] >= 32, "json_syntax")
                index += 2 if raw[index] == 92 else 1
            _require(index < len(raw), "json_syntax")
            index += 1
        else:
            nodes += 1
            start = index
            while index < len(raw) and raw[index] not in b" \t\r\n,:{}[]\"":
                index += 1
            _require(index > start and index - start <= NUMBER_BYTES, "json_token")
        _require(nodes <= JSON_NODES, "json_nodes")
    _require(not stack, "json_syntax")
    return nodes


def _object(pairs):
    result = {}
    for key, value in pairs:
        _require(key not in result, "duplicate_key")
        result[key] = value
    return result


def _constant(_):
    raise ReplayError("nonfinite_number")


def _parse(raw, limit):
    _scan(raw, limit)
    try:
        value = json.loads(raw, object_pairs_hook=_object, parse_constant=_constant)
    except ReplayError:
        raise
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise ReplayError("json_syntax") from None
    _require(type(value) is dict, "json_object")
    pending = [value]
    while pending:
        item = pending.pop()
        if type(item) is str:
            _text(item, empty=True)
        elif type(item) is float:
            _require(math.isfinite(item), "nonfinite_number")
        elif type(item) in (dict, list):
            _require(len(item) <= JSON_ITEMS, "json_items")
            pending.extend(item.keys() if type(item) is dict else ())
            pending.extend(item.values() if type(item) is dict else item)
    return value


@dataclass(frozen=True, slots=True)
class RequestContext:
    """Owned, oracle-free canonical bytes. Not a security sandbox."""
    snapshot: bytes


@dataclass(frozen=True, slots=True)
class EvaluationOracle:
    """Post-validation expectations and private root bindings only."""
    snapshot: bytes


@dataclass(frozen=True, slots=True)
class VerifiedArtifacts:
    contexts: tuple[RequestContext, ...]
    oracle: EvaluationOracle


def _binding(value):
    _keys(value, {"path", "sha256"})
    _text(value["path"], 512)
    _hash(value["sha256"])
    return value["sha256"]


def _wrapper(value, mode, inputs):
    _keys(value, {"answer_permitted", "code_sha256", "input_sha256", "limitations", "limits",
                  "measurement_limits", "measurements", "originals_unchanged", "provider_api_cost_usd",
                  "retrieval_quality_status", "sampled_peak_rss_bytes", "schema", "stage", "status",
                  "stop_reason", "temporary_file_bytes", "temporary_files_removed", "wall_seconds", "worker_exit_code"})
    _require(value["schema"] == "marketlens-supervised-filing-checkpoint-v1"
             and value["status"] == "PASS" and value["stop_reason"] is None
             and value["answer_permitted"] is False and value["originals_unchanged"] is True
             and value["temporary_files_removed"] is True and value["provider_api_cost_usd"] == "0"
             and value["retrieval_quality_status"] == "not_established"
             and value["limits"] == CHECKPOINT_LIMITS and type(value["worker_exit_code"]) is int
             and value["worker_exit_code"] == 0, "checkpoint_status")
    for name in ("stage", "limitations", "measurement_limits"):
        _text(value[name])
    _require(type(value["code_sha256"]) is dict and bool(value["code_sha256"]), "code_bindings")
    for name, digest in value["code_sha256"].items():
        _text(name, 512)
        _hash(digest)
    for name, maximum in (("wall_seconds", 120), ("sampled_peak_rss_bytes", 2_147_483_648), ("temporary_file_bytes", 10_000_000)):
        _require(type(value[name]) in (int, float) and math.isfinite(value[name]) and 0 <= value[name] <= maximum, "resource_record")
    fields = {"answer_permitted", "cache_bytes", "encoded_windows", "input_sha256", "inputs_unchanged",
              "mode", "preflight", "query_calls", "resources", "results", "retrieval_quality_status",
              "reused_windows", "schema", "status", "stop_reason", "warm_encoded_windows", "window_calls"}
    if mode == "retrieval":
        fields |= {"release_sha256", "collection_sha256"}
    report = value["measurements"]
    _keys(report, fields)
    hashes = {name: _digest(raw) for name, raw in inputs.items()}
    _require(report["schema"] == "marketlens-filing-checkpoint-v1" and report["mode"] == mode
             and report["status"] == "PASS" and report["stop_reason"] is None
             and report["answer_permitted"] is False and report["inputs_unchanged"] is True
             and report["retrieval_quality_status"] == "not_established"
             and report["input_sha256"] == hashes and value["input_sha256"] == hashes, "checkpoint_binding")
    for name in ("cache_bytes", "encoded_windows", "query_calls", "reused_windows", "warm_encoded_windows", "window_calls"):
        _require(type(report[name]) is int and report[name] >= 0, "checkpoint_counter")
    resource = report["resources"]
    _keys(resource, {"encoder_load_seconds", "cpu_seconds", "worker_high_water_rss_bytes", "torch_threads"})
    for name, maximum in (("encoder_load_seconds", 120), ("cpu_seconds", 60)):
        _require(type(resource[name]) in (int, float) and math.isfinite(resource[name]) and 0 <= resource[name] <= maximum, "resource_record")
    _require(type(resource["worker_high_water_rss_bytes"]) is int and 0 < resource["worker_high_water_rss_bytes"] <= 2_147_483_648
             and resource["torch_threads"] == [1, 1] and all(type(n) is int for n in resource["torch_threads"]), "resource_record")
    return report


def _catalog(preflight, inputs, selection, source):
    _keys(preflight, {"schema", "source", "input_sha256", "encoder_identity", "encoder_sha256", "draft_sha256",
                      "windows", "passages", "catalog", "eligible", "stop_reason", "answer_permitted", "provenance",
                      "preflight_sha256", "staged_file_bytes", "reserved_cache_bytes", "projected_temporary_bytes"})
    _check_seal(preflight, "preflight_sha256")
    _require(preflight["schema"] == "marketlens-filing-preflight-v1" and preflight["source"] == source
             and preflight["input_sha256"] == {k: _digest(inputs[k]) for k in ("filing", "metadata", "selection")}
             and preflight["eligible"] is True and preflight["stop_reason"] is None
             and preflight["answer_permitted"] is False, "preflight_binding")
    _require(type(preflight["windows"]) is int and type(preflight["passages"]) is int
             and 1 <= preflight["passages"] <= preflight["windows"] <= 19, "preflight_counts")
    for name in ("draft_sha256", "encoder_sha256"):
        _hash(preflight[name])
    _require(type(preflight["encoder_identity"]) is dict
             and preflight["encoder_sha256"] == _digest(_canonical(preflight["encoder_identity"])), "encoder_binding")
    _text(preflight["provenance"])
    for name, maximum in (("staged_file_bytes", 3_000_000), ("reserved_cache_bytes", 5_000_000), ("projected_temporary_bytes", 10_000_000)):
        _require(type(preflight[name]) is int and 0 < preflight[name] <= maximum, "storage_record")
    _require(type(preflight["catalog"]) is list and len(preflight["catalog"]) == preflight["passages"], "catalog_count")
    catalog = {}
    for passage in preflight["catalog"]:
        _keys(passage, {"chunk_id", "source_id", "version_id", "text_sha256", "text"})
        for name in passage:
            _text(passage[name])
        _require(passage["chunk_id"] not in catalog and passage["version_id"] == source["version_id"]
                 and len(passage["text"]) <= 900 and passage["text_sha256"] == _digest(passage["text"].encode("utf-8"))
                 and re.fullmatch(r"DOC-[0-9A-F]{64}", passage["source_id"]) is not None
                 and re.fullmatch(re.escape(passage["source_id"]) + r":[0-9]{5}", passage["chunk_id"]) is not None,
                 "catalog_passage")
        catalog[passage["chunk_id"]] = passage
    return catalog


def _evidence(envelope, arm, question, preflight, trial, catalog):
    fields = {"schema", "scope", "release_sha256", "collection_sha256", "answer_permitted", "status", "evidence", "evidence_sha256"}
    if arm == "hybrid":
        fields |= {"query", "retrieval_policy"}
    _keys(envelope, fields)
    _check_seal(envelope, "evidence_sha256")
    source = preflight["source"]
    _require(len(_canonical(envelope)) <= EVIDENCE_BYTES
             and envelope["schema"] == "marketlens-selected-release-" + ("hybrid-" if arm == "hybrid" else "") + "evidence-v1"
             and envelope["scope"] == {"draft_sha256": preflight["draft_sha256"], "ticker": source["ticker"],
                                       "version_ids": [source["version_id"]], "accession": source["accession"]}
             and envelope["release_sha256"] == trial["release_sha256"]
             and envelope["collection_sha256"] == trial["collection_sha256"]
             and envelope["answer_permitted"] is False and envelope["status"] == "retrieved_evidence_only", "evidence_binding")
    if arm == "hybrid":
        _keys(envelope["query"], {"question_sha256", "encoder_sha256", "vector_sha256"})
        _require(envelope["query"]["question_sha256"] == _digest(question.encode("utf-8"))
                 and envelope["query"]["encoder_sha256"] == preflight["encoder_sha256"]
                 and envelope["retrieval_policy"] == {"method": "offline_hybrid", "lexical_weight": 0.75,
                     "dense_weight": 0.25, "lexical_floor": 3, "candidate_passages": 50}, "query_binding")
        _hash(envelope["query"]["vector_sha256"])
    pack = envelope["evidence"]
    _keys(pack, {"schema", "draft_sha256", "ticker", "version_ids", "passages", "sources",
                 "table_context_status", "answer_permitted", "evidence_sha256"})
    _check_seal(pack, "evidence_sha256")
    _require(pack["schema"] == "marketlens-draft-evidence-v1" and pack["draft_sha256"] == preflight["draft_sha256"]
             and pack["ticker"] == source["ticker"] and pack["version_ids"] == [source["version_id"]]
             and pack["table_context_status"] == "not_verified" and pack["answer_permitted"] is False
             and type(pack["passages"]) is list and 1 <= len(pack["passages"]) <= 10
             and type(pack["sources"]) is dict, "pack_schema")
    seen = set()
    for passage in pack["passages"]:
        _keys(passage, PASSAGE_FIELDS)
        key = passage["chunk_id"]
        _require(type(key) is str and key in catalog and key not in seen, "pack_chunk")
        _require({k: passage[k] for k in catalog[key]} == catalog[key]
                 and passage["document_id"] == source["document_id"] and passage["ticker"] == source["ticker"]
                 and type(passage["block_start"]) is int and type(passage["block_end"]) is int
                 and 0 <= passage["block_start"] <= passage["block_end"], "pack_passage")
        seen.add(key)
    source_ids = {p["source_id"] for p in pack["passages"]}
    _require(len(source_ids) == 1 and pack["sources"] == {key: {k: source[k] for k in SOURCE_FIELDS} for key in source_ids}, "pack_source")
    return pack


def _references(case, catalog):
    refs = case["references"]
    _require(type(refs) is list and (1 <= len(refs) <= 3 if case["expectation"] == "supported" else len(refs) == 0), "references")
    seen = set()
    for ref in refs:
        _keys(ref, {"chunk_id", "quote"})
        _text(ref["chunk_id"], 128)
        _text(ref["quote"], 500)
        _require(ref["chunk_id"] in catalog and ref["quote"] in catalog[ref["chunk_id"]]["text"]
                 and (ref["chunk_id"], ref["quote"]) not in seen, "reference_quote")
        seen.add((ref["chunk_id"], ref["quote"]))


def verify_artifacts(blobs, *, trusted_review_sha256):
    """Verify seven supplied snapshots; no request escapes on any failure.

    The required root must come from a separately reviewed caller configuration,
    never from the received review, its path or its freshly calculated hash.
    """
    try:
        return _verify_artifacts(blobs, trusted_review_sha256)
    except ReplayError:
        raise
    except (ValueError, TypeError, KeyError, IndexError, OverflowError, RecursionError):
        raise ReplayError("artifact_schema") from None


def _verify_artifacts(blobs, root):
    _hash(root)
    _keys(blobs, INPUT_CAPS)
    for name, cap in INPUT_CAPS.items():
        _require(type(blobs[name]) is bytes and 0 < len(blobs[name]) <= cap, "input_size")
    _require(sum(map(len, blobs.values())) <= BUNDLE_BYTES, "bundle_size")
    _require(_digest(blobs["review"]) == root, "untrusted_root")
    _require(sum(_scan(raw, INPUT_CAPS[name]) for name, raw in blobs.items() if name != "filing") <= BUNDLE_NODES, "bundle_nodes")
    docs = {"review": _parse(blobs["review"], INPUT_CAPS["review"])}
    review = docs["review"]
    _keys(review, {"schema", "review_date", "review_timezone", "reviewer_kind", "review_method", "independent_review",
                   "review_scope", "source", "bindings", "answer_permitted", "answers_generated", "runtime_permissions_changed",
                   "retrieval_quality_status", "source_authentication_status", "table_context_status", "evidence_instance_count",
                   "cases", "limitations", "review_sha256"})
    _check_seal(review, "review_sha256")
    _require(review["schema"] == "marketlens-filing-manual-review-v1" and review["reviewer_kind"] == "assistant"
             and review["independent_review"] is False and review["answer_permitted"] is False
             and review["answers_generated"] is False and review["runtime_permissions_changed"] is False
             and review["retrieval_quality_status"] == "not_established" and review["source_authentication_status"] == "not_established"
             and review["table_context_status"] == "not_verified" and type(review["evidence_instance_count"]) is int
             and review["evidence_instance_count"] == 6, "review_status")
    bindings = review["bindings"]
    _keys(bindings, {"retrieval_report", "preflight_report", "preflight_sha256", "inputs", "draft_sha256", "encoder_sha256",
                     "release_sha256", "collection_sha256"})
    _keys(bindings["inputs"], {"filing", "metadata", "selection", "questions"})
    pins = {name: _binding(value) for name, value in bindings["inputs"].items()}
    pins.update(preflight=_binding(bindings["preflight_report"]), retrieval=_binding(bindings["retrieval_report"]), review=root)
    _require(all(_digest(blobs[name]) == digest for name, digest in pins.items()), "artifact_hash")
    docs.update({name: _parse(raw, INPUT_CAPS[name]) for name, raw in blobs.items() if name not in ("filing", "review")})
    for name in ("preflight_sha256", "draft_sha256", "encoder_sha256", "release_sha256", "collection_sha256"):
        _hash(bindings[name])
    selection = docs["selection"]
    _keys(selection, {"schema", "ticker", "form", "accession", "filename", "start_date", "end_date", "observed_at", "filing_sha256", "metadata_sha256"})
    _require(all(type(v) is str and 0 < len(v) <= 256 for v in selection.values())
             and selection["schema"] == "marketlens-filing-selection-v1"
             and selection["filing_sha256"] == pins["filing"] and selection["metadata_sha256"] == pins["metadata"], "selection_binding")
    candidates = parse_recent_submissions(blobs["metadata"], selection["ticker"], [selection["form"]], selection["start_date"], selection["end_date"])["candidates"]
    matches = [c for c in candidates if c["accession"] == selection["accession"] and c["filename"] == selection["filename"]]
    _require(len(matches) == 1, "source_missing")
    row = matches[0]
    source = observe_document(identify_document(row["cik"], row["accession"], row["filename"]), blobs["filing"],
                              ticker=selection["ticker"], form=row["form"], filing_date=row["filing_date"],
                              observed_at=selection["observed_at"], report_date=row["report_date"], acceptance_raw=row["acceptance_raw"])
    _require(review["source"] == source, "review_source")
    base_inputs = {name: blobs[name] for name in ("filing", "metadata", "selection")}
    first = _wrapper(docs["preflight"], "preflight", base_inputs)
    trial = _wrapper(docs["retrieval"], "retrieval", {**base_inputs, "questions": blobs["questions"]})
    preflight = first["preflight"]
    catalog = _catalog(preflight, blobs, selection, source)
    _require(trial["preflight"] == preflight, "preflight_changed")
    _require(first["results"] == [] and all(first[k] == 0 for k in ("query_calls", "window_calls", "encoded_windows", "reused_windows", "warm_encoded_windows", "cache_bytes")), "preflight_inference")
    _require(trial["query_calls"] == 3 and trial["window_calls"] == (preflight["windows"] + 15) // 16
             and trial["encoded_windows"] == preflight["windows"] == trial["reused_windows"]
             and trial["warm_encoded_windows"] == 0 and 0 < trial["cache_bytes"] <= 5_000_000, "trial_counters")
    for name in ("preflight_sha256", "draft_sha256", "encoder_sha256"):
        _require(bindings[name] == preflight[name], "review_binding")
    for name in ("release_sha256", "collection_sha256"):
        _require(bindings[name] == trial[name], "review_binding")
    questions = docs["questions"]
    _keys(questions, {"schema", "preflight_sha256", "source_reviewed", "questions"})
    _require(questions["schema"] == "marketlens-filing-questions-v1" and questions["preflight_sha256"] == preflight["preflight_sha256"]
             and questions["source_reviewed"] is True, "questions_binding")
    for rows in (questions["questions"], review["cases"], trial["results"]):
        _require(type(rows) is list and len(rows) == 3, "case_count")
    pending, expected, seen_questions = [], [], set()
    for index, (case, judged, result) in enumerate(zip(questions["questions"], review["cases"], trial["results"])):
        _keys(case, {"id", "question", "expectation", "references"})
        _text(case["question"], 2_000)
        expectation = "supported" if index < 2 else "unsupported"
        _require(case["id"] == CASE_IDS[index] and case["expectation"] == expectation and case["question"] not in seen_questions, "case_identity")
        seen_questions.add(case["question"])
        _references(case, catalog)
        _keys(judged, {"id", "question", "question_sha256", "declared_expectation", "manual_judgment", "rationale", "limitations", "supporting_references", "arms"})
        question_hash = _digest(case["question"].encode("utf-8"))
        _require(judged["id"] == case["id"] and judged["question"] == case["question"]
                 and judged["question_sha256"] == question_hash and judged["declared_expectation"] == expectation
                 and judged["manual_judgment"] == expectation, "review_case")
        refs = judged["supporting_references"]
        _require(type(refs) is list and len(refs) == len(case["references"]), "review_references")
        for saved, ref in zip(refs, case["references"]):
            _keys(saved, {"chunk_id", "quote", "quote_sha256", "passage_text_sha256", "filing_locator"})
            _require(all(saved[k] == v for k, v in ref.items()) and saved["quote_sha256"] == _digest(ref["quote"].encode("utf-8"))
                     and saved["passage_text_sha256"] == catalog[ref["chunk_id"]]["text_sha256"], "review_reference")
        _keys(result, {"id", "arms", "support_review"})
        _require(result["id"] == case["id"] and result["support_review"] == "manual_review_required", "result_case")
        _keys(result["arms"], ARMS)
        _keys(judged["arms"], ARMS)
        for arm in ARMS:
            observed, annotated = result["arms"][arm], judged["arms"][arm]
            _keys(observed, {"ranked_ids", "evidence", "reference_coverage"})
            ranked = observed["ranked_ids"]
            _require(type(ranked) is list and 1 <= len(ranked) <= 10 and all(type(k) is str and k in catalog for k in ranked)
                     and len(set(ranked)) == len(ranked), "ranked_ids")
            envelope = observed["evidence"]
            pack = _evidence(envelope, arm, case["question"], preflight, trial, catalog)
            packed = {p["chunk_id"]: p for p in pack["passages"]}
            _require(set(packed) <= set(ranked), "unranked_passage")
            coverage = None if expectation == "unsupported" else [
                {"chunk_id": ref["chunk_id"], "quote_sha256": _digest(ref["quote"].encode("utf-8")),
                 "ranked": ref["chunk_id"] in ranked, "packed": ref["chunk_id"] in packed,
                 "quote_retained": ref["quote"] in packed.get(ref["chunk_id"], {}).get("text", ""),
                 "source_retained": packed.get(ref["chunk_id"], {}).get("source_id") in pack["sources"]}
                for ref in case["references"]]
            _require(observed["reference_coverage"] == coverage, "reference_coverage")
            pointer = f"/measurements/results/{index}/arms/{arm}/evidence"
            _keys(annotated, {"report_pointer", "question_sha256", "envelope_sha256", "packed_evidence_sha256", "manual_judgment",
                              "ranked_passage_count", "packed_passage_count", "top_ranked_chunk_id", "all_packed_passages_complete",
                              "supporting_reference_matches", "saved_reference_coverage", "saved_support_review", "answer_permitted"})
            _require(annotated["report_pointer"] == pointer and annotated["question_sha256"] == question_hash
                     and annotated["envelope_sha256"] == envelope["evidence_sha256"] and annotated["packed_evidence_sha256"] == pack["evidence_sha256"]
                     and annotated["manual_judgment"] == expectation and type(annotated["ranked_passage_count"]) is int
                     and annotated["ranked_passage_count"] == len(ranked) and type(annotated["packed_passage_count"]) is int
                     and annotated["packed_passage_count"] == len(packed) and annotated["top_ranked_chunk_id"] == ranked[0]
                     and annotated["all_packed_passages_complete"] is True and annotated["saved_reference_coverage"] == coverage
                     and annotated["saved_support_review"] == "manual_review_required" and annotated["answer_permitted"] is False, "review_arm")
            _require(annotated["supporting_reference_matches"] == [
                {"chunk_id": ref["chunk_id"], "quote_sha256": _digest(ref["quote"].encode("utf-8")), "rank": ranked.index(ref["chunk_id"]) + 1}
                for ref in case["references"] if ref["chunk_id"] in ranked and ref["chunk_id"] in packed], "review_matches")
            identity = {"case_id": case["id"], "arm": arm, "question_sha256": question_hash, "report_pointer": pointer,
                        "envelope_sha256": envelope["evidence_sha256"], "packed_evidence_sha256": pack["evidence_sha256"],
                        "source_id": next(iter(pack["sources"])), "document_id": source["document_id"], "version_id": source["version_id"],
                        "accession": source["accession"], "draft_sha256": preflight["draft_sha256"], "encoder_sha256": preflight["encoder_sha256"],
                        "release_sha256": trial["release_sha256"], "collection_sha256": trial["collection_sha256"]}
            body = {"schema": "marketlens-filing-answer-request-v1", "bounds_version": BOUNDS_VERSION,
                    "identity": identity, "question": case["question"], "source_scope": source, "evidence": envelope,
                    "answer_permitted": False, "activation_permitted": False}
            snapshot = _canonical(_sealed(body, "request_sha256"))
            _require(len(snapshot) <= REQUEST_BYTES, "request_size")
            pending.append(RequestContext(snapshot))
            expected.append({"request_sha256": _digest(snapshot), "identity": identity,
                             "expected_status": "answered" if expectation == "supported" else "abstained"})
    oracle = _canonical(_sealed({"schema": "marketlens-filing-answer-oracle-v1", "bindings": pins, "cases": expected}, "oracle_sha256"))
    _require(len(oracle) <= CASE_REPORT_BYTES, "oracle_size")
    return VerifiedArtifacts(tuple(pending), EvaluationOracle(oracle))


def build_request(context):
    """Return an immutable allowlisted request; no oracle parameter exists."""
    _require(type(context) is RequestContext, "request_context")
    try:
        _request(context.snapshot)
    except ReplayError:
        raise
    except (ValueError, TypeError, KeyError, IndexError, RecursionError):
        raise ReplayError("request_schema") from None
    return context.snapshot


def _request(raw):
    request = _parse(raw, REQUEST_BYTES)
    _keys(request, {"schema", "bounds_version", "identity", "question", "source_scope", "evidence",
                    "answer_permitted", "activation_permitted", "request_sha256"})
    _check_seal(request, "request_sha256")
    identity = request["identity"]
    _keys(identity, IDENTITY_FIELDS)
    _require(request["schema"] == "marketlens-filing-answer-request-v1" and type(request["bounds_version"]) is int
             and request["bounds_version"] == BOUNDS_VERSION and request["answer_permitted"] is False
             and request["activation_permitted"] is False and identity["case_id"] in CASE_IDS and identity["arm"] in ARMS, "request_schema")
    _text(request["question"], 2_000)
    for name, value in identity.items():
        _text(value, 256)
        if name.endswith("sha256") or name in ("document_id", "version_id"):
            _hash(value)
    index = CASE_IDS.index(identity["case_id"])
    _require(identity["question_sha256"] == _digest(request["question"].encode("utf-8"))
             and identity["report_pointer"] == f"/measurements/results/{index}/arms/{identity['arm']}/evidence", "request_identity")
    source, envelope = request["source_scope"], request["evidence"]
    _require(type(source) is dict and type(envelope) is dict, "request_source")
    preflight = {"source": source, "draft_sha256": identity["draft_sha256"], "encoder_sha256": identity["encoder_sha256"]}
    _require(type(envelope.get("evidence")) is dict and type(envelope["evidence"].get("passages")) is list, "request_pack")
    catalog = {}
    for passage in envelope["evidence"]["passages"]:
        _keys(passage, PASSAGE_FIELDS)
        _text(passage["text"])
        _text(passage["chunk_id"], 128)
        _require(passage["text_sha256"] == _digest(passage["text"].encode("utf-8")), "request_text")
        catalog[passage["chunk_id"]] = {k: passage[k] for k in ("chunk_id", "source_id", "version_id", "text_sha256", "text")}
    pack = _evidence(envelope, identity["arm"], request["question"], preflight, identity, catalog)
    _require(identity["envelope_sha256"] == envelope["evidence_sha256"]
             and identity["packed_evidence_sha256"] == pack["evidence_sha256"]
             and identity["source_id"] in pack["sources"] and identity["document_id"] == source["document_id"]
             and identity["version_id"] == source["version_id"] and identity["accession"] == source["accession"], "request_pack_binding")
    return request


def _flags():
    return {"execution_kind": "fake_replay", "answer_permitted": False, "activation_permitted": False,
            "semantic_support": "manual_review_required", "source_authentication_status": "not_established",
            "retrieval_quality_status": "not_established", "provider_cost_usd": "0", "answers_generated": False}


def check_candidate_contract(request_bytes, candidate_bytes):
    """Check supplied bytes without asserting generation provenance or cost.

    Submission/report request_sha256 binds the complete serialized request;
    the request's embedded seal hashes its body without its own seal field.
    A valid contract still requires semantic review and permits no answers.
    """
    try:
        request = _request(request_bytes)
    except ReplayError:
        raise
    except (ValueError, TypeError, KeyError, IndexError, RecursionError):
        raise ReplayError("request_schema") from None
    report = {"schema": "marketlens-filing-answer-contract-check-v1", "bounds_version": BOUNDS_VERSION,
              "request_sha256": _digest(request_bytes), "identity": request["identity"], "candidate_sha256": None,
              "contract_status": "invalid", "reason_code": None, "candidate_status": None, "claims": [],
              "answer_permitted": False, "activation_permitted": False,
              "semantic_support": "manual_review_required", "source_authentication_status": "not_established",
              "retrieval_quality_status": "not_established"}
    try:
        candidate = _parse(candidate_bytes, CANDIDATE_BYTES)
        report["candidate_sha256"] = _digest(candidate_bytes)
        _require(len(_canonical(candidate)) <= CANDIDATE_BYTES, "candidate_size")
        _keys(candidate, {"schema", "request_sha256", "identity", "status", "reason", "claims"})
        _require(candidate["schema"] == "marketlens-filing-answer-candidate-v1"
                 and candidate["request_sha256"] == _digest(request_bytes)
                 and candidate["identity"] == request["identity"], "candidate_identity")
        _text(candidate["reason"], 1_000, empty=True)
        _require(type(candidate["claims"]) is list, "claims_type")
        if candidate["status"] == "abstained":
            _require(candidate["claims"] == [] and bool(candidate["reason"].strip()), "abstention_shape")
            checked = []
        else:
            _require(candidate["status"] == "answered" and candidate["reason"] == "" and 1 <= len(candidate["claims"]) <= 3, "answer_shape")
            pack = request["evidence"]["evidence"]
            passages = {p["chunk_id"]: p for p in pack["passages"]}
            checked = []
            for claim in candidate["claims"]:
                _keys(claim, {"text", "citations"})
                _text(claim["text"], 1_000)
                _require(type(claim["citations"]) is list and 1 <= len(claim["citations"]) <= 3, "citation_count")
                citations, seen = [], set()
                for citation in claim["citations"]:
                    _keys(citation, {"chunk_id", "quote"})
                    _text(citation["chunk_id"], 128)
                    _text(citation["quote"], 500)
                    key, quote = citation["chunk_id"], citation["quote"]
                    _require(key in passages and quote in passages[key]["text"] and (key, quote) not in seen, "citation_quote")
                    seen.add((key, quote))
                    citations.append({"chunk_id": key, "quote": quote, "source": pack["sources"][passages[key]["source_id"]]})
                checked.append({"text": claim["text"], "citations": citations})
        report.update(contract_status="valid", reason_code=None, candidate_status=candidate["status"], claims=checked)
        _require(len(_canonical(_sealed(report, "validation_sha256"))) <= CASE_REPORT_BYTES, "case_report_size")
    except ReplayError as error:
        report.update(contract_status="invalid", reason_code=str(error), candidate_status=None, claims=[])
    except (ValueError, TypeError, KeyError, IndexError, OverflowError, RecursionError):
        report.update(contract_status="invalid", reason_code="candidate_schema", candidate_status=None, claims=[])
    return _canonical(_sealed(report, "validation_sha256"))


def validate_candidate(request_bytes, candidate_bytes):
    """Retain the legacy fake-replay report, including its complete byte cap."""
    report = _parse(check_candidate_contract(request_bytes, candidate_bytes), CASE_REPORT_BYTES)
    report.pop("validation_sha256")
    report.update(schema="marketlens-filing-answer-validation-v1",
                  expected_status_comparison="not_evaluated", **_flags())
    # Legacy framing can overflow even when the smaller contract report fits.
    if (report["contract_status"] == "valid"
            and len(_canonical(_sealed(report, "validation_sha256"))) > CASE_REPORT_BYTES):
        report.update(contract_status="invalid", reason_code="case_report_size", candidate_status=None, claims=[])
    return _canonical(_sealed(report, "validation_sha256"))


def evaluate_replay(verified, candidates):
    """Compare six fixed submissions only after validation; stop at first failure.

    A PASS here means scripted contract/status checks only. Semantic support is
    always manual. This function neither generates nor authorizes an answer.
    """
    _require(type(verified) is VerifiedArtifacts and type(verified.contexts) is tuple and len(verified.contexts) == 6
             and type(verified.oracle) is EvaluationOracle, "verified_inputs")
    _require(type(candidates) is tuple and len(candidates) == 6, "submission_count")
    oracle = _parse(verified.oracle.snapshot, CASE_REPORT_BYTES)
    _keys(oracle, {"schema", "bindings", "cases", "oracle_sha256"})
    _check_seal(oracle, "oracle_sha256")
    _require(oracle["schema"] == "marketlens-filing-answer-oracle-v1" and type(oracle["cases"]) is list and len(oracle["cases"]) == 6, "oracle_schema")
    _keys(oracle["bindings"], INPUT_CAPS)
    for digest in oracle["bindings"].values():
        _hash(digest)
    requests = tuple(build_request(context) for context in verified.contexts)
    for request, expected in zip(requests, oracle["cases"]):
        _keys(expected, {"request_sha256", "identity", "expected_status"})
        parsed = _parse(request, REQUEST_BYTES)
        _require(expected["request_sha256"] == _digest(request) and expected["identity"] == parsed["identity"]
                 and expected["expected_status"] in ("answered", "abstained"), "oracle_binding")
    _require(len(set(requests)) == 6, "duplicate_request")
    results, status, stop = [], "PASS", None
    for request, candidate, expected in zip(requests, candidates, oracle["cases"]):
        result = _parse(validate_candidate(request, candidate), CASE_REPORT_BYTES)
        result.pop("validation_sha256")
        if result["contract_status"] != "valid":
            status, stop = "FAIL", "candidate_contract_invalid"
        else:
            result["expected_status_comparison"] = "match" if result["candidate_status"] == expected["expected_status"] else "mismatch"
            if result["expected_status_comparison"] == "mismatch":
                status, stop = "FAIL", "expected_status_mismatch"
        results.append(_sealed(result, "validation_sha256"))
        if status == "FAIL":
            break
    report = {"schema": "marketlens-filing-answer-replay-v1", "bounds_version": BOUNDS_VERSION,
              "status": status, "stop_reason": stop, "bindings": oracle["bindings"],
              "results": results, "submitted_candidates": len(results), "retries": 0, **_flags()}
    raw = _canonical(_sealed(report, "report_sha256"))
    _require(len(raw) <= REPORT_BYTES, "report_size")
    return raw
