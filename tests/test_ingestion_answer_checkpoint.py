"""Stage 1 fake-only contracts: synthetic bytes, no checkpoint or generation run."""

import ast
import builtins
from copy import deepcopy
from dataclasses import FrozenInstanceError, replace
import hashlib
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
from types import ModuleType
import unittest
from unittest.mock import patch
import urllib.request

from marketlens_ingest import answer_checkpoint as core
from marketlens_ingest.catalog import identify_document, observe_document


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("ascii")


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def sealed(value, key):
    return {**value, key: digest(canonical(value))}


def decoded(raw):
    return json.loads(raw)


def reseal(value, key):
    return sealed({k: v for k, v in value.items() if k != key}, key)


def rebind(blobs, review=None):
    """Explicit synthetic trust setup, never a production default."""
    blobs = dict(blobs)
    review = deepcopy(review if review is not None else decoded(blobs["review"]))
    for name in ("filing", "metadata", "selection", "questions"):
        review["bindings"]["inputs"][name]["sha256"] = digest(blobs[name])
    for name in ("preflight", "retrieval"):
        review["bindings"][name + "_report"]["sha256"] = digest(blobs[name])
    blobs["review"] = canonical(reseal(review, "review_sha256"))
    return blobs, digest(blobs["review"])


def fixtures():
    """Assemble synthetic saved-artifact shapes directly; execute no prior stage.

    Candidate wording/status/quotes below are fixed test data, independent of
    declared expectations and review labels. There is no responder callback.
    """
    texts = [
        "Shareholders re-elected Example Director for a three-year term ending in 2029." + " Detail." * 85,
        "Shareholders ratified Example Audit LLP on a non-binding advisory basis for the fiscal year ending June 30, 2027.",
    ] + [f"Synthetic administrative paragraph {i}." for i in range(2, 7)]
    raw = ("<html>" + "".join("<p>" + t + "</p>" for t in texts) + "</html>").encode()
    key = identify_document("1878848", "0001140361-26-046374", "synthetic.htm")
    observed = "2026-12-20T07:57:54.181157Z"
    metadata = canonical({"cik": 1878848, "filings": {"recent": {
        "accessionNumber": [key["accession"]], "filingDate": ["2026-12-01"], "reportDate": ["2026-11-24"],
        "primaryDocument": [key["filename"]], "form": ["8-K"], "acceptanceDateTime": ["2026-12-01T21:01:10.000Z"]}}})
    source = observe_document(key, raw, ticker="IREN", form="8-K", filing_date="2026-12-01", report_date="2026-11-24",
                              observed_at=observed, acceptance_raw="2026-12-01T21:01:10.000Z")
    selection = canonical({"schema": "marketlens-filing-selection-v1", "ticker": "IREN", "form": "8-K",
                           "accession": key["accession"], "filename": key["filename"], "observed_at": observed,
                           "start_date": "2026-09-20", "end_date": "2026-12-20", "filing_sha256": digest(raw), "metadata_sha256": digest(metadata)})
    source_id = "DOC-" + digest(b"synthetic-derivation").upper()
    catalog = [{"chunk_id": source_id + f":{i:05d}", "source_id": source_id, "version_id": source["version_id"],
                "text": text, "text_sha256": digest(text.encode())} for i, text in enumerate(texts)]
    encoder = {"policy": {"model": "synthetic-no-model", "passage_window_tokens": 128, "overlap_tokens": 64}}
    preflight = sealed({"schema": "marketlens-filing-preflight-v1", "source": source,
        "input_sha256": {"filing": digest(raw), "metadata": digest(metadata), "selection": digest(selection)},
        "encoder_identity": encoder, "encoder_sha256": digest(canonical(encoder)), "draft_sha256": digest(b"synthetic-draft"),
        "windows": 19, "passages": 7, "catalog": catalog, "eligible": True, "stop_reason": None, "answer_permitted": False,
        "provenance": "Synthetic supplied bytes; not authenticated", "staged_file_bytes": 4_000,
        "reserved_cache_bytes": 1_000, "projected_temporary_bytes": 10_000}, "preflight_sha256")
    questions = [{"id": "Q1", "question": "What did shareholders decide about the director and term?", "expectation": "supported",
                  "references": [{"chunk_id": catalog[0]["chunk_id"], "quote": texts[0].split(" Detail.")[0]}]},
                 {"id": "Q2", "question": "What did shareholders decide about the auditor, basis and fiscal year?", "expectation": "supported",
                  "references": [{"chunk_id": catalog[1]["chunk_id"], "quote": texts[1]}]},
                 {"id": "Q3", "question": "What reasons did shareholders give for re-electing the director?", "expectation": "unsupported", "references": []}]
    question_bytes = canonical({"schema": "marketlens-filing-questions-v1", "preflight_sha256": preflight["preflight_sha256"],
                                "source_reviewed": True, "questions": questions})
    inputs = {"filing": raw, "metadata": metadata, "selection": selection}
    common = {"schema": "marketlens-filing-checkpoint-v1", "preflight": preflight, "status": "PASS", "stop_reason": None,
              "inputs_unchanged": True, "retrieval_quality_status": "not_established", "answer_permitted": False,
              "resources": {"encoder_load_seconds": 0.1, "cpu_seconds": 0.2, "worker_high_water_rss_bytes": 1_000_000, "torch_threads": [1, 1]}}
    first = {**common, "mode": "preflight", "input_sha256": {k: digest(v) for k, v in inputs.items()}, "results": [],
             "query_calls": 0, "window_calls": 0, "encoded_windows": 0, "reused_windows": 0, "warm_encoded_windows": 0, "cache_bytes": 0}
    trial = {**common, "mode": "retrieval", "input_sha256": {**first["input_sha256"], "questions": digest(question_bytes)},
             "results": [], "query_calls": 3, "window_calls": 2, "encoded_windows": 19, "reused_windows": 19,
             "warm_encoded_windows": 0, "cache_bytes": 1_000, "release_sha256": digest(b"synthetic-release"),
             "collection_sha256": digest(b"synthetic-collection")}
    judged, expected_requests = [], []
    # Literal candidate data: never selected using an expectation/review label.
    fixed_candidates = (
        ("answered", "", "The director was re-elected for a three-year term ending in 2029.", 0, texts[0].split(" Detail.")[0]),
        ("answered", "", "Example Audit LLP was ratified on an advisory basis for the stated fiscal year.", 1, texts[1]),
        ("abstained", "The supplied primary filing does not state shareholder motives.", None, None, None),
    )
    candidate_bytes = []
    for index, case in enumerate(questions):
        question_hash = digest(case["question"].encode())
        arms, reviewed_arms = {}, {}
        for arm in ("keyword", "hybrid"):
            order = ([1, 0] if index == 1 else [0, 1]) + list(range(2, 7 if arm == "hybrid" else 6))
            ranked = [catalog[i]["chunk_id"] for i in order]
            passages = [{**catalog[i], "document_id": source["document_id"], "ticker": "IREN", "block_start": i, "block_end": i} for i in order]
            pack = sealed({"schema": "marketlens-draft-evidence-v1", "draft_sha256": preflight["draft_sha256"], "ticker": "IREN",
                           "version_ids": [source["version_id"]], "passages": passages,
                           "sources": {source_id: {k: source[k] for k in core.SOURCE_FIELDS}}, "table_context_status": "not_verified", "answer_permitted": False}, "evidence_sha256")
            body = {"schema": "marketlens-selected-release-" + ("hybrid-" if arm == "hybrid" else "") + "evidence-v1",
                    "scope": {"draft_sha256": preflight["draft_sha256"], "ticker": "IREN", "version_ids": [source["version_id"]], "accession": source["accession"]},
                    "release_sha256": trial["release_sha256"], "collection_sha256": trial["collection_sha256"], "answer_permitted": False,
                    "status": "retrieved_evidence_only", "evidence": pack}
            if arm == "hybrid":
                body.update(query={"question_sha256": question_hash, "encoder_sha256": preflight["encoder_sha256"], "vector_sha256": digest(b"synthetic-vector")},
                            retrieval_policy={"method": "offline_hybrid", "lexical_weight": 0.75, "dense_weight": 0.25, "lexical_floor": 3, "candidate_passages": 50})
            envelope = sealed(body, "evidence_sha256")
            coverage = None if index == 2 else [{"chunk_id": ref["chunk_id"], "quote_sha256": digest(ref["quote"].encode()),
                                                "ranked": True, "packed": True, "quote_retained": True, "source_retained": True} for ref in case["references"]]
            arms[arm] = {"ranked_ids": ranked, "evidence": envelope, "reference_coverage": coverage}
            pointer = f"/measurements/results/{index}/arms/{arm}/evidence"
            reviewed_arms[arm] = {"report_pointer": pointer, "question_sha256": question_hash, "envelope_sha256": envelope["evidence_sha256"],
                "packed_evidence_sha256": pack["evidence_sha256"], "manual_judgment": case["expectation"], "ranked_passage_count": len(ranked),
                "packed_passage_count": len(passages), "top_ranked_chunk_id": ranked[0], "all_packed_passages_complete": True,
                "supporting_reference_matches": [{"chunk_id": ref["chunk_id"], "quote_sha256": digest(ref["quote"].encode()), "rank": 1} for ref in case["references"]],
                "saved_reference_coverage": coverage, "saved_support_review": "manual_review_required", "answer_permitted": False}
            identity = {"case_id": case["id"], "arm": arm, "question_sha256": question_hash, "report_pointer": pointer,
                        "envelope_sha256": envelope["evidence_sha256"], "packed_evidence_sha256": pack["evidence_sha256"], "source_id": source_id,
                        "document_id": source["document_id"], "version_id": source["version_id"], "accession": source["accession"], "draft_sha256": preflight["draft_sha256"],
                        "encoder_sha256": preflight["encoder_sha256"], "release_sha256": trial["release_sha256"], "collection_sha256": trial["collection_sha256"]}
            request = canonical(sealed({"schema": "marketlens-filing-answer-request-v1", "bounds_version": 1, "identity": identity, "question": case["question"],
                                        "source_scope": source, "evidence": envelope, "answer_permitted": False, "activation_permitted": False}, "request_sha256"))
            expected_requests.append(request)
            status, reason, claim, chunk_index, quote = fixed_candidates[index]
            candidate_bytes.append(canonical({"schema": "marketlens-filing-answer-candidate-v1", "request_sha256": digest(request), "identity": identity,
                "status": status, "reason": reason, "claims": [] if claim is None else [{"text": claim, "citations": [{"chunk_id": catalog[chunk_index]["chunk_id"], "quote": quote}]}]}))
        trial["results"].append({"id": case["id"], "arms": arms, "support_review": "manual_review_required"})
        judged.append({"id": case["id"], "question": case["question"], "question_sha256": question_hash,
                       "declared_expectation": case["expectation"], "manual_judgment": case["expectation"], "rationale": "ORACLE_ONLY_MARKER",
                       "limitations": ["Synthetic review; not human or blinded."], "supporting_references": [
                           {**ref, "quote_sha256": digest(ref["quote"].encode()), "passage_text_sha256": catalog[index]["text_sha256"], "filing_locator": "Synthetic narrative"}
                           for ref in case["references"]], "arms": reviewed_arms})

    def wrapper(report):
        return canonical({"schema": "marketlens-supervised-filing-checkpoint-v1", "measurements": report, "answer_permitted": False,
            "code_sha256": {"synthetic.py": digest(b"synthetic")}, "input_sha256": report["input_sha256"], "limitations": "Synthetic only",
            "measurement_limits": "Not measured", "limits": dict(core.CHECKPOINT_LIMITS), "originals_unchanged": True,
            "provider_api_cost_usd": "0", "retrieval_quality_status": "not_established", "sampled_peak_rss_bytes": 1_000_000,
            "stage": "Synthetic saved report", "status": "PASS", "stop_reason": None, "temporary_file_bytes": 0,
            "temporary_files_removed": True, "wall_seconds": 0.5, "worker_exit_code": 0})

    blobs = {**inputs, "questions": question_bytes, "preflight": wrapper(first), "retrieval": wrapper(trial)}
    review = {"schema": "marketlens-filing-manual-review-v1", "review_date": "2026-12-21", "review_timezone": "Asia/Singapore",
              "reviewer_kind": "assistant", "review_method": "Synthetic ORACLE_ONLY_MARKER", "independent_review": False,
              "review_scope": "Synthetic cases only", "source": source, "bindings": {
                  "inputs": {k: {"path": "synthetic/" + k, "sha256": digest(blobs[k])} for k in inputs.keys() | {"questions"}},
                  "preflight_report": {"path": "synthetic/preflight", "sha256": digest(blobs["preflight"])},
                  "retrieval_report": {"path": "synthetic/retrieval", "sha256": digest(blobs["retrieval"])},
                  **{k: preflight[k] for k in ("preflight_sha256", "draft_sha256", "encoder_sha256")},
                  **{k: trial[k] for k in ("release_sha256", "collection_sha256")}},
              "answer_permitted": False, "answers_generated": False, "runtime_permissions_changed": False,
              "retrieval_quality_status": "not_established", "source_authentication_status": "not_established", "table_context_status": "not_verified",
              "evidence_instance_count": 6, "cases": judged, "limitations": ["Synthetic ORACLE_ONLY_MARKER"]}
    blobs["review"] = canonical(sealed(review, "review_sha256"))
    return blobs, digest(blobs["review"]), tuple(expected_requests), tuple(candidate_bytes)


class AnswerCheckpointTests(unittest.TestCase):
    def setUp(self):
        self.blobs, self.root, self.requests, self.candidates = fixtures()

    def verify(self, blobs=None, root=None):
        return core.verify_artifacts(self.blobs if blobs is None else blobs, trusted_review_sha256=self.root if root is None else root)

    def validation(self, index=0, candidate=None, request=None):
        return decoded(core.validate_candidate(self.requests[index] if request is None else request,
                                             self.candidates[index] if candidate is None else candidate))

    def invalid_candidate(self, candidate, code=None, index=0):
        result = self.validation(index, candidate if type(candidate) is bytes else canonical(candidate))
        self.assertEqual(result["contract_status"], "invalid")
        if code is not None:
            self.assertEqual(result["reason_code"], code)
        self.assertEqual(result["claims"], [])
        self.assertEqual(result["semantic_support"], "manual_review_required")
        self.assertIs(result["answer_permitted"], False)
        return result

    def expanded_source_case(self, company_bytes):
        """Synthetic source expansion to exercise report framing at its cap."""
        request = decoded(self.requests[0])
        request["source_scope"]["company"] = "x" * company_bytes
        envelope = request["evidence"]
        pack = envelope["evidence"]
        next(iter(pack["sources"].values()))["company"] = "x" * company_bytes
        envelope["evidence"] = reseal(pack, "evidence_sha256")
        request["evidence"] = reseal(envelope, "evidence_sha256")
        request["identity"]["envelope_sha256"] = request["evidence"]["evidence_sha256"]
        request["identity"]["packed_evidence_sha256"] = request["evidence"]["evidence"]["evidence_sha256"]
        raw = canonical(reseal(request, "request_sha256"))
        candidate = decoded(self.candidates[0])
        candidate.update(identity=request["identity"], request_sha256=digest(raw))
        chunk = candidate["claims"][0]["citations"][0]["chunk_id"]
        candidate["claims"][0]["citations"] = [
            {"chunk_id": chunk, "quote": quote} for quote in ("Shareholders", "three-year", "2029")]
        candidate["claims"] *= 3
        return raw, canonical(candidate)

    def test_legacy_report_and_replay_hashes_match_pre_refactor_snapshots(self):
        # Captured before extraction; these pin the old framing and seals.
        expected = (
            "bbd537cd9b78126a0c186f88dadb75b421a4cc4e35f805219f6e2f897a46b480",
            "d6851b363ba093dbfa69bd8b8f2c086124985cf026ec82787bb01d51cd51726e",
            "59fc1017065af00ab93eebae838c6b9ee8010f3c9391c934e5d868700389dd55",
            "f15ffb4221e98232f32ab5d02357a1f04e007f0d8809056ea817e0910943d14e",
            "77424c7db9bb9eefe90ae8d9e82727a99f9b7fc40f19ff2300b176a2fbe4efc2",
            "848648b60045601b610d00bc0d44c3a3e1676db007e367bda7a22045568fcd69",
        )
        for request, candidate, pin in zip(self.requests, self.candidates, expected):
            self.assertEqual(digest(core.validate_candidate(request, candidate)), pin)
        invalid = core.validate_candidate(self.requests[0], b'{"UNTRUSTED_SENTINEL":')
        self.assertEqual(digest(invalid), "c0df7188d22831f0fbc75edda7f05f274fdf2cb432da86a6063c4efa7c207dec")
        replay = core.evaluate_replay(self.verify(), self.candidates)
        self.assertEqual(digest(replay), "91a64ee27cea738d17f2ebfce204918c33b4f36801d8ed09b4ddca572d00a5c9")

    def test_contract_reports_are_bound_sealed_and_have_no_execution_assertions(self):
        fields = {"schema", "bounds_version", "request_sha256", "identity", "candidate_sha256",
                  "contract_status", "reason_code", "candidate_status", "claims", "answer_permitted",
                  "activation_permitted", "semantic_support", "source_authentication_status",
                  "retrieval_quality_status", "validation_sha256"}
        for request, candidate in zip(self.requests, self.candidates):
            raw = core.check_candidate_contract(request, candidate)
            report = decoded(raw)
            self.assertIs(type(raw), bytes)
            self.assertEqual(set(report), fields)
            self.assertEqual(report["schema"], "marketlens-filing-answer-contract-check-v1")
            self.assertEqual(report["bounds_version"], 1)
            self.assertEqual(raw, canonical(report))
            self.assertEqual(report["validation_sha256"], digest(canonical({k: v for k, v in report.items() if k != "validation_sha256"})))
            self.assertEqual(report["request_sha256"], digest(request))
            self.assertEqual(report["candidate_sha256"], digest(candidate))
            self.assertEqual(report["identity"], decoded(request)["identity"])
            self.assertEqual(report["candidate_status"], decoded(candidate)["status"])
            self.assertEqual(report["contract_status"], "valid")
            legacy = decoded(core.validate_candidate(request, candidate))
            self.assertEqual(report["claims"], legacy["claims"])
            self.assertIs(report["answer_permitted"], False)
            self.assertIs(report["activation_permitted"], False)
            self.assertEqual(report["semantic_support"], "manual_review_required")
            self.assertEqual(report["source_authentication_status"], "not_established")
            self.assertEqual(report["retrieval_quality_status"], "not_established")
            report["claims"] = []
            self.assertEqual(core.check_candidate_contract(request, candidate), raw)

    def test_contract_checker_has_no_fake_flags_or_policy_override_dependency(self):
        forbidden = AssertionError("execution or oracle path used")
        with patch.object(core, "_flags", side_effect=forbidden), \
                patch.object(core, "validate_candidate", side_effect=forbidden), \
                patch.object(core, "evaluate_replay", side_effect=forbidden), \
                patch.object(core, "verify_artifacts", side_effect=forbidden):
            for request, candidate in zip(self.requests, self.candidates):
                self.assertEqual(decoded(core.check_candidate_contract(request, candidate))["contract_status"], "valid")
        for name, value in (("execution_kind", "live"), ("answer_permitted", True),
                            ("activation_permitted", True), ("provider_cost_usd", "0"),
                            ("answers_generated", True), ("expected_status", "answered"),
                            ("oracle", object())):
            with self.subTest(name=name), self.assertRaises(TypeError):
                core.check_candidate_contract(self.requests[0], self.candidates[0], **{name: value})
        for field, value in (("answer_permitted", True), ("activation_permitted", True),
                             ("oracle", {"expected_status": "answered"})):
            request = decoded(self.requests[0])
            request[field] = value
            with self.assertRaises(core.ReplayError):
                core.check_candidate_contract(canonical(reseal(request, "request_sha256")), self.candidates[0])

    def test_contract_checker_rejects_bad_candidates_and_retains_manual_support(self):
        for candidate in (b'{"UNTRUSTED_SENTINEL":', b'{"x":1,"x":2}', b'{"x":NaN}',
                          b"x" * 16_001, None, bytearray(self.candidates[0]), self.candidates[4]):
            result = core.check_candidate_contract(self.requests[0], candidate)
            report = decoded(result)
            self.assertEqual(report["contract_status"], "invalid")
            self.assertEqual(report["claims"], [])
            self.assertNotIn(b"UNTRUSTED_SENTINEL", result)
            self.assertIs(report["answer_permitted"], False)
            self.assertIs(report["activation_permitted"], False)
            self.assertEqual(report["semantic_support"], "manual_review_required")
        candidate = decoded(self.candidates[0])
        candidate["claims"][0]["citations"][0]["quote"] = "An absent quotation."
        report = decoded(core.check_candidate_contract(self.requests[0], canonical(candidate)))
        self.assertEqual(report["reason_code"], "citation_quote")
        candidate = decoded(self.candidates[0])
        candidate["claims"][0]["text"] = "Shareholders chose the director because they expected guaranteed profit."
        report = decoded(core.check_candidate_contract(self.requests[0], canonical(candidate)))
        self.assertEqual(report["contract_status"], "valid")
        self.assertEqual(report["semantic_support"], "manual_review_required")
        self.assertIs(report["answer_permitted"], False)
        for request in (b"{}", b"x" * 32_001, self.requests[0].replace(b"director", b"changed!", 1)):
            with self.assertRaises(core.ReplayError):
                core.check_candidate_contract(request, self.candidates[0])

    def test_contract_checker_preserves_candidate_and_utf8_byte_bounds(self):
        padded = self.candidates[0] + b" " * (16_000 - len(self.candidates[0]))
        self.assertEqual(decoded(core.check_candidate_contract(self.requests[0], padded))["contract_status"], "valid")
        self.assertEqual(decoded(core.check_candidate_contract(self.requests[0], padded + b" "))["reason_code"], "input_size")
        candidate = decoded(self.candidates[0])
        candidate["claims"][0]["text"] = "é" * 501
        self.assertEqual(decoded(core.check_candidate_contract(self.requests[0], canonical(candidate)))["reason_code"], "text_size")
        candidate = decoded(self.candidates[0])
        candidate["padding"] = "é" * 4_096
        raw = json.dumps(candidate, ensure_ascii=False).encode()
        self.assertLess(len(raw), 16_000)
        self.assertEqual(decoded(core.check_candidate_contract(self.requests[0], raw))["reason_code"], "candidate_size")

    def test_legacy_framing_cap_is_preserved_after_contract_extraction(self):
        cases = (
            (2533, "valid", "valid", "5a3783a3e8dceacfda980ea83b8f90e0db2c63656d8c1f2fadbb3c271b3ceca1"),
            (2534, "valid", "invalid", "8fc1c6348cbd12f47b9e95758268c3d23b89d0846f189be4f913f4cc15c2c5f7"),
            (3000, "invalid", "invalid", "63fa74fc74db4ec29701786deac5572befdb3dd5302190a19848a09f9b6b190a"),
        )
        for size, contract_status, legacy_status, pin in cases:
            with self.subTest(company_bytes=size):
                request, candidate = self.expanded_source_case(size)
                checked = core.check_candidate_contract(request, candidate)
                legacy = core.validate_candidate(request, candidate)
                self.assertEqual(decoded(checked)["contract_status"], contract_status)
                self.assertEqual(decoded(legacy)["contract_status"], legacy_status)
                self.assertLessEqual(len(checked), 32_000)
                self.assertLessEqual(len(legacy), 32_000)
                self.assertEqual(digest(legacy), pin)
                if legacy_status == "invalid":
                    self.assertEqual(decoded(legacy)["reason_code"], "case_report_size")
                    self.assertEqual(decoded(legacy)["claims"], [])

    def test_six_positive_instances_and_deterministic_seals(self):
        verified = self.verify()
        self.assertEqual(tuple(map(core.build_request, verified.contexts)), self.requests)
        raw = core.evaluate_replay(verified, self.candidates)
        self.assertEqual(raw, core.evaluate_replay(self.verify(), self.candidates))
        report = decoded(raw)
        self.assertEqual(report["status"], "PASS")
        self.assertEqual(report["submitted_candidates"], 6)
        self.assertEqual(report["retries"], 0)
        self.assertEqual(report["report_sha256"], digest(canonical({k: v for k, v in report.items() if k != "report_sha256"})))
        for result in report["results"]:
            self.assertEqual(result["contract_status"], "valid")
            self.assertEqual(result["expected_status_comparison"], "match")
            self.assertEqual(result["semantic_support"], "manual_review_required")
            self.assertEqual(result["execution_kind"], "fake_replay")
            self.assertIs(result["answer_permitted"], False)
            self.assertIs(result["activation_permitted"], False)
            self.assertIs(result["answers_generated"], False)
            self.assertEqual(result["provider_cost_usd"], "0")
            self.assertLessEqual(len(canonical(result)), 32_000)
        self.assertLessEqual(len(raw), 256_000)

    def test_trust_anchor_required_and_all_six_raw_bindings(self):
        with self.assertRaises(TypeError):
            core.verify_artifacts(self.blobs)
        for root in (None, "", self.root.upper(), "0" * 64):
            with self.subTest(root=root), self.assertRaises(core.ReplayError):
                self.verify(root=root if root is not None else "not-a-root")
        for name in self.blobs:
            with self.subTest(name=name):
                blobs = {**self.blobs, name: self.blobs[name] + b" "}
                with self.assertRaises(core.ReplayError):
                    self.verify(blobs)
        blobs = dict(self.blobs)
        review = decoded(blobs["review"])
        review["review_sha256"] = "0" * 64
        blobs["review"] = canonical(review)
        with self.assertRaisesRegex(core.ReplayError, "seal_mismatch"):
            self.verify(blobs, digest(blobs["review"]))

    def test_exact_input_keys_types_and_byte_caps(self):
        for blobs in ({k: v for k, v in self.blobs.items() if k != "filing"}, {**self.blobs, "extra": b"x"},
                      {**self.blobs, "filing": bytearray(b"x")}, {**self.blobs, "filing": b""}):
            with self.assertRaises(core.ReplayError):
                self.verify(blobs)
        self.assertEqual(sum(core.INPUT_CAPS.values()), 360_000)
        for name, cap in core.INPUT_CAPS.items():
            with self.subTest(name=name):
                with self.assertRaisesRegex(core.ReplayError, "input_size"):
                    self.verify({**self.blobs, name: b"x" * (cap + 1)})
                # Exact byte cap passes the size gate; deliberately wrong root
                # stops the check before content/schema interpretation.
                with self.assertRaisesRegex(core.ReplayError, "untrusted_root"):
                    self.verify({**self.blobs, name: b"x" * cap}, "0" * 64)
        with self.assertRaisesRegex(core.ReplayError, "untrusted_root"):
            self.verify({k: b"x" * cap for k, cap in core.INPUT_CAPS.items()}, "0" * 64)

    def test_json_depth_and_escape_aware_scan_before_materialization(self):
        raw = b'{"x":' + b"[" * 31 + b"0" + b"]" * 31 + b"}"
        self.assertEqual(core._scan(raw, 100_000), 34)
        core._parse(raw, 100_000)
        for payload in (b'{"x":' + b"[" * 32 + b"0" + b"]" * 32 + b"}", b'{"x":' + b"1" * 65 + b"}"):
            with patch.object(core.json, "loads", side_effect=AssertionError("allocated before guard")) as loads:
                with self.assertRaises(core.ReplayError):
                    core._parse(payload, 100_000)
                loads.assert_not_called()
        escaped = {"x": '{[}] " slash \\ and backslash-quote \\"'}
        self.assertEqual(core._parse(canonical(escaped), 1_000), escaped)

    def test_json_node_and_aggregate_node_boundaries(self):
        value = {str(i): [0] * (1_000 if i < 15 else 967) for i in range(16)}
        raw = canonical(value)
        self.assertEqual(core._scan(raw, 128_000), 16_000)
        self.assertEqual(core._parse(raw, 128_000), value)
        value["15"].append(0)
        with patch.object(core.json, "loads", side_effect=AssertionError("allocated before guard")) as loads:
            with self.assertRaisesRegex(core.ReplayError, "json_nodes"):
                core._parse(canonical(value), 128_000)
            loads.assert_not_called()
        value["15"] = [0] * 966  # 15,999 nodes, three documents plus three {} = 48,000.
        blobs = {"filing": b"x", "metadata": canonical(value), "preflight": canonical(value), "retrieval": canonical(value),
                 "selection": b"{}", "questions": b"{}", "review": b"{}"}
        with self.assertRaisesRegex(core.ReplayError, "schema_fields"):
            self.verify(blobs, digest(b"{}"))
        extra = deepcopy(value)
        extra["15"].append(0)
        blobs["retrieval"] = canonical(extra)
        with patch.object(core.json, "loads", side_effect=AssertionError("allocated before guard")) as loads:
            with self.assertRaisesRegex(core.ReplayError, "bundle_nodes"):
                self.verify(blobs, digest(b"{}"))
            loads.assert_not_called()

    def test_json_collection_string_and_numeric_boundaries(self):
        for value in ({"x": [0] * 1_024}, {str(i): 0 for i in range(1_024)}):
            self.assertEqual(core._parse(canonical(value), 128_000), value)
        for value in ({"x": [0] * 1_025}, {str(i): 0 for i in range(1_025)}):
            with self.assertRaisesRegex(core.ReplayError, "json_items"):
                core._parse(canonical(value), 128_000)
        self.assertEqual(core._parse(canonical({"x": "é" * 4_096}), 128_000)["x"], "é" * 4_096)
        with self.assertRaisesRegex(core.ReplayError, "text_size"):
            core._parse(canonical({"x": "é" * 4_096 + "x"}), 128_000)
        self.assertEqual(core._parse(b'{"n":' + b"1" * 64 + b"}", 1_000)["n"], int("1" * 64))

    def test_malformed_duplicate_extra_nonfinite_and_unicode(self):
        for raw in (b"[]", b"{}{}", b'{"x":1,"x":2}', b'{"x":NaN}', b'{"x":Infinity}', b'{"x":1e999}',
                    b'{"x":"\\ud800"}', b'{"x":"\xff"}', b"\xef\xbb\xbf{}", b'{"x":"unterminated}', b"{]", b'{"x":true,}'):
            with self.subTest(raw=raw), self.assertRaises(core.ReplayError):
                core._parse(raw, 128_000)
        base = decoded(self.candidates[0])
        self.invalid_candidate({**base, "answer_permitted": True}, "schema_fields")
        duplicate = self.candidates[0][:-1] + b',"status":"answered"}'
        self.invalid_candidate(duplicate, "duplicate_key")
        self.invalid_candidate(b'{"x":"UNTRUSTED_SENTINEL"', "json_syntax")

    def test_request_and_oracle_are_separate_owned_immutable_bytes(self):
        verified = self.verify()
        requests = tuple(map(core.build_request, verified.contexts))
        for raw in requests:
            for forbidden in (b"ORACLE_ONLY_MARKER", b'"expectation"', b'"manual_judgment"', b'"reference_coverage"', b'"references"', self.root.encode()):
                self.assertNotIn(forbidden, raw)
        self.assertIn(b'"expected_status"', verified.oracle.snapshot)
        with self.assertRaises(FrozenInstanceError):
            verified.contexts[0].snapshot = b"{}"
        with self.assertRaises(FrozenInstanceError):
            verified.oracle.snapshot = b"{}"
        with self.assertRaises(core.ReplayError):
            core.build_request(verified)
        before = core.validate_candidate(requests[0], self.candidates[0])
        oracle = decoded(verified.oracle.snapshot)
        oracle["cases"][0]["expected_status"] = "abstained"
        altered = replace(verified, oracle=core.EvaluationOracle(canonical(reseal(oracle, "oracle_sha256"))))
        self.assertEqual(tuple(map(core.build_request, altered.contexts)), requests)
        self.assertEqual(core.validate_candidate(requests[0], self.candidates[0]), before)
        self.assertEqual(decoded(core.evaluate_replay(altered, self.candidates))["stop_reason"], "expected_status_mismatch")
        self.blobs["review"] = b"changed after verification"
        self.assertEqual(tuple(map(core.build_request, verified.contexts)), requests)
        copy = decoded(requests[0])
        copy["question"] = "Mutated caller copy"
        self.assertEqual(core.build_request(verified.contexts[0]), requests[0])

    def test_all_identity_fields_and_shared_hash_replay(self):
        q1, q3 = decoded(self.requests[0]), decoded(self.requests[4])
        self.assertEqual(q1["identity"]["envelope_sha256"], q3["identity"]["envelope_sha256"])
        self.assertEqual(q1["identity"]["packed_evidence_sha256"], q3["identity"]["packed_evidence_sha256"])
        self.assertNotEqual(q1["identity"]["question_sha256"], q3["identity"]["question_sha256"])
        self.invalid_candidate(self.candidates[0], "candidate_identity", index=4)
        self.invalid_candidate(self.candidates[0], "candidate_identity", index=1)
        for key in core.IDENTITY_FIELDS:
            candidate = decoded(self.candidates[0])
            candidate["identity"][key] = "wrong"
            with self.subTest(key=key):
                self.invalid_candidate(candidate, "candidate_identity")

    def test_candidate_raw_and_canonical_byte_caps(self):
        raw = self.candidates[0]
        padded = raw + b" " * (16_000 - len(raw))
        self.assertEqual(self.validation(candidate=padded)["contract_status"], "valid")
        self.invalid_candidate(padded + b" ", "input_size")
        candidate = decoded(raw)
        candidate["padding"] = "é" * 4_096
        raw = json.dumps(candidate, ensure_ascii=False).encode()
        self.assertLess(len(raw), 16_000)
        self.invalid_candidate(raw, "candidate_size")

    def test_claim_citation_and_reason_exact_limits(self):
        base = decoded(self.candidates[0])
        candidate = deepcopy(base)
        candidate["claims"][0]["text"] = "x" * 1_000
        quote = decoded(self.requests[0])["evidence"]["evidence"]["passages"][0]["text"]
        candidate["claims"][0]["citations"][0]["quote"] = quote[:500]
        candidate["claims"][0]["citations"] += [
            {"chunk_id": candidate["claims"][0]["citations"][0]["chunk_id"], "quote": "Shareholders"},
            {"chunk_id": candidate["claims"][0]["citations"][0]["chunk_id"], "quote": "three-year"}]
        candidate["claims"] *= 3
        self.assertEqual(self.validation(candidate=canonical(candidate))["contract_status"], "valid")
        for mutate, code in ((lambda c: c["claims"].append(deepcopy(c["claims"][0])), "answer_shape"),
                             (lambda c: c["claims"][0].update(text="x" * 1_001), "text_size"),
                             (lambda c: c["claims"][0]["citations"][0].update(quote=quote[:501]), "text_size"),
                             (lambda c: c["claims"][0]["citations"].append({"chunk_id": "x", "quote": "x"}), "citation_count")):
            value = deepcopy(candidate)
            mutate(value)
            self.invalid_candidate(value, code)
        abstain = decoded(self.candidates[4])
        abstain["reason"] = "x" * 1_000
        self.assertEqual(self.validation(4, canonical(abstain))["contract_status"], "valid")
        abstain["reason"] += "x"
        self.invalid_candidate(abstain, "text_size", index=4)

    def test_wrong_quotes_sources_types_and_status_shapes(self):
        base = decoded(self.candidates[0])
        changes = [lambda c: c.update(status="unavailable"), lambda c: c.update(reason="Nonempty answered reason"),
                   lambda c: c.update(claims=[]), lambda c: c.update(claims={}), lambda c: c.update(identity={}),
                   lambda c: c["claims"][0].update(text=" "), lambda c: c["claims"][0].update(citations=[]),
                   lambda c: c["claims"][0]["citations"][0].update(quote="An absent quotation."),
                   lambda c: c["claims"][0]["citations"][0].update(chunk_id="missing"),
                   lambda c: c["claims"][0]["citations"][0].update(sec_url="https://untrusted.invalid/"),
                   lambda c: c["claims"][0]["citations"].append(deepcopy(c["claims"][0]["citations"][0])),
                   lambda c: c.update(request_sha256="0" * 64), lambda c: c["claims"][0].update(numbers=[1])]
        for index, change in enumerate(changes):
            value = deepcopy(base)
            change(value)
            with self.subTest(index=index):
                self.invalid_candidate(value)
        for changes in ({"reason": ""}, {"reason": " "}, {"claims": base["claims"]}):
            self.invalid_candidate({**decoded(self.candidates[4]), **changes}, "abstention_shape", index=4)
        valid = self.validation()
        source = valid["claims"][0]["citations"][0]["source"]
        self.assertEqual(source, decoded(self.requests[0])["evidence"]["evidence"]["sources"][decoded(self.requests[0])["identity"]["source_id"]])
        self.assertIsNone(source["reporting_period"])
        self.assertIsNone(source["period_locator"])

    def test_genuine_quote_plus_false_motive_is_never_semantic_pass(self):
        candidate = decoded(self.candidates[0])
        candidate["claims"][0]["text"] = "Shareholders re-elected the director because they expected a guaranteed profit."
        raw = canonical(candidate)
        result = self.validation(candidate=raw)
        self.assertEqual(result["contract_status"], "valid")
        self.assertEqual(result["semantic_support"], "manual_review_required")
        candidates = list(self.candidates)
        candidates[0] = raw
        report = decoded(core.evaluate_replay(self.verify(), tuple(candidates)))
        self.assertEqual(report["status"], "PASS")  # Contract/status agreement only.
        self.assertEqual(report["results"][0]["semantic_support"], "manual_review_required")
        q3 = decoded(self.candidates[4])
        q3.update(status="answered", reason="", claims=candidate["claims"])
        candidates = list(self.candidates)
        candidates[4] = canonical(q3)
        candidates[5] = object()  # Must never be evaluated after the mismatch.
        with patch.object(core, "validate_candidate", wraps=core.validate_candidate) as validate:
            report = decoded(core.evaluate_replay(self.verify(), tuple(candidates)))
            self.assertEqual(validate.call_count, 5)
        self.assertEqual(report["stop_reason"], "expected_status_mismatch")
        self.assertEqual(report["results"][-1]["contract_status"], "valid")
        self.assertEqual(report["results"][-1]["expected_status_comparison"], "mismatch")
        self.assertEqual(report["results"][-1]["semantic_support"], "manual_review_required")

    def test_invalid_candidate_stops_without_retry_or_echo(self):
        candidates = (b'{"UNTRUSTED_SENTINEL":',) + (object(),) * 5
        with patch.object(core, "validate_candidate", wraps=core.validate_candidate) as validate:
            raw = core.evaluate_replay(self.verify(), candidates)
            self.assertEqual(validate.call_count, 1)
        report = decoded(raw)
        self.assertEqual(report["stop_reason"], "candidate_contract_invalid")
        self.assertEqual(report["submitted_candidates"], 1)
        self.assertEqual(report["retries"], 0)
        self.assertNotIn(b"UNTRUSTED_SENTINEL", raw)
        for candidates in (self.candidates[:5], self.candidates + (b"{}",), list(self.candidates)):
            with self.assertRaises(core.ReplayError):
                core.evaluate_replay(self.verify(), candidates)

    def test_artifact_schema_source_flags_and_six_associations(self):
        mutations = [
            ("review", lambda d: d.update(answer_permitted=True)),
            ("review", lambda d: d.update(independent_review=True)),
            ("review", lambda d: d["cases"][0]["arms"]["keyword"].update(report_pointer="/measurements/results/2/arms/keyword/evidence")),
            ("review", lambda d: d["cases"][0]["arms"]["hybrid"].update(question_sha256="0" * 64)),
            ("review", lambda d: d["cases"][0]["arms"]["keyword"].update(packed_evidence_sha256="0" * 64)),
            ("review", lambda d: d["cases"][0].update(manual_judgment="unsupported")),
            ("review", lambda d: d["source"].update(accession="0001140361-26-000000")),
            ("review", lambda d: d.update(extra=True)),
            ("retrieval", lambda d: d.update(answer_permitted=True)),
            ("retrieval", lambda d: d["measurements"].update(query_calls=True)),
            ("retrieval", lambda d: d["measurements"].update(window_calls=1)),
            ("retrieval", lambda d: d["measurements"].update(preflight={})),
            ("retrieval", lambda d: d["measurements"]["results"][0]["arms"].pop("hybrid")),
            ("retrieval", lambda d: d["measurements"]["results"][0]["arms"]["keyword"]["evidence"].update(answer_permitted=True)),
            ("questions", lambda d: d.update(preflight_sha256="0" * 64)),
            ("selection", lambda d: d.update(filing_sha256="0" * 64)),
        ]
        for index, (name, mutate) in enumerate(mutations):
            blobs = dict(self.blobs)
            value = decoded(blobs[name])
            mutate(value)
            blobs[name] = canonical(reseal(value, "review_sha256") if name == "review" else value)
            blobs, root = rebind(blobs)
            with self.subTest(index=index), patch.object(core, "build_request", side_effect=AssertionError("request escaped")) as build:
                with self.assertRaises(core.ReplayError):
                    self.verify(blobs, root)
                build.assert_not_called()

    def test_inner_seal_scope_and_catalog_mismatch_under_rebound_root(self):
        for name in ("seal", "scope", "source", "text"):
            blobs = dict(self.blobs)
            trial = decoded(blobs["retrieval"])
            envelope = trial["measurements"]["results"][0]["arms"]["keyword"]["evidence"]
            if name == "seal":
                envelope["evidence"]["evidence_sha256"] = "0" * 64
            elif name == "scope":
                envelope["scope"]["accession"] = "0001140361-26-000000"
            elif name == "source":
                source = next(iter(envelope["evidence"]["sources"].values()))
                source["sec_url"] = "https://untrusted.invalid/"
                envelope["evidence"] = reseal(envelope["evidence"], "evidence_sha256")
            else:
                passage = envelope["evidence"]["passages"][0]
                passage["text"] += " Altered."
                passage["text_sha256"] = digest(passage["text"].encode())
                envelope["evidence"] = reseal(envelope["evidence"], "evidence_sha256")
            trial["measurements"]["results"][0]["arms"]["keyword"]["evidence"] = reseal(envelope, "evidence_sha256")
            blobs["retrieval"] = canonical(trial)
            blobs, root = rebind(blobs)
            with self.subTest(name=name), self.assertRaises(core.ReplayError):
                self.verify(blobs, root)

    def test_request_tamper_oracle_binding_and_size(self):
        verified = self.verify()
        for raw in (self.requests[0] + b" " * 32_000, self.requests[0].replace(b"director", b"changed!", 1)):
            with self.assertRaises(core.ReplayError):
                core.build_request(core.RequestContext(raw))
        request = decoded(self.requests[0])
        request["oracle"] = {"expected_status": "answered"}
        with self.assertRaisesRegex(core.ReplayError, "schema_fields"):
            core.build_request(core.RequestContext(canonical(reseal(request, "request_sha256"))))
        oracle = decoded(verified.oracle.snapshot)
        oracle["cases"][0]["request_sha256"] = "0" * 64
        changed = replace(verified, oracle=core.EvaluationOracle(canonical(reseal(oracle, "oracle_sha256"))))
        with patch.object(core, "validate_candidate", side_effect=AssertionError("candidate used before oracle identity checked")) as validate:
            with self.assertRaisesRegex(core.ReplayError, "oracle_binding"):
                core.evaluate_replay(changed, self.candidates)
            validate.assert_not_called()

    def test_exact_request_cap_and_bounded_oversize_case_report(self):
        padded = self.requests[0] + b" " * (32_000 - len(self.requests[0]))
        self.assertEqual(core.build_request(core.RequestContext(padded)), padded)
        with self.assertRaisesRegex(core.ReplayError, "input_size"):
            core.build_request(core.RequestContext(padded + b" "))
        # Exercise source expansion at the standalone validator's output bound.
        # These caller-built bytes grant no source authentication or permission.
        request = decoded(self.requests[0])
        request["source_scope"]["company"] = "x" * 3_000
        envelope = request["evidence"]
        pack = envelope["evidence"]
        next(iter(pack["sources"].values()))["company"] = "x" * 3_000
        envelope["evidence"] = reseal(pack, "evidence_sha256")
        request["evidence"] = reseal(envelope, "evidence_sha256")
        request["identity"]["envelope_sha256"] = request["evidence"]["evidence_sha256"]
        request["identity"]["packed_evidence_sha256"] = request["evidence"]["evidence"]["evidence_sha256"]
        raw = canonical(reseal(request, "request_sha256"))
        core.build_request(core.RequestContext(raw))
        candidate = decoded(self.candidates[0])
        candidate.update(identity=request["identity"], request_sha256=digest(raw))
        chunk = candidate["claims"][0]["citations"][0]["chunk_id"]
        candidate["claims"][0]["citations"] = [{"chunk_id": chunk, "quote": quote} for quote in ("Shareholders", "three-year", "2029")]
        candidate["claims"] *= 3
        result_raw = core.validate_candidate(raw, canonical(candidate))
        result = decoded(result_raw)
        self.assertEqual(result["contract_status"], "invalid")
        self.assertEqual(result["reason_code"], "case_report_size")
        self.assertEqual(result["claims"], [])
        self.assertLessEqual(len(result_raw), 32_000)

    def test_no_io_network_subprocess_or_model_provider_imports(self):
        original_import = builtins.__import__
        code = compile(Path(core.__file__).read_text(), core.__file__, "exec")
        module = ModuleType("marketlens_ingest._fake_answer_checkpoint")
        module.__package__ = "marketlens_ingest"

        def guarded_import(name, *args, **kwargs):
            forbidden = ("openai", "torch", "transformers", "sentence_transformers", "requests", "weaviate",
                         "marketlens_bot", "marketlens_ingest.filing_check_run", "marketlens_ingest.encoding", "marketlens_ingest.retrieval")
            if any(name == item or name.startswith(item + ".") for item in forbidden):
                raise AssertionError("forbidden import")
            return original_import(name, *args, **kwargs)

        forbidden = AssertionError("side effect forbidden")
        with patch.dict(sys.modules, {module.__name__: module}), \
                patch("builtins.open", side_effect=forbidden), patch("io.open", side_effect=forbidden), \
                patch("os.open", side_effect=forbidden), patch("os.system", side_effect=forbidden), \
                patch.object(Path, "open", side_effect=forbidden), patch.object(socket, "socket", side_effect=forbidden), \
                patch.object(socket, "create_connection", side_effect=forbidden), patch.object(urllib.request, "urlopen", side_effect=forbidden), \
                patch.object(subprocess, "Popen", side_effect=forbidden), patch.object(subprocess, "run", side_effect=forbidden), \
                patch("builtins.__import__", side_effect=guarded_import):
            exec(code, module.__dict__)
            for request, candidate in zip(self.requests, self.candidates):
                checked = decoded(module.check_candidate_contract(request, candidate))
                self.assertEqual(checked["contract_status"], "valid")
                self.assertNotIn("execution_kind", checked)
                self.assertIs(checked["answer_permitted"], False)
            fresh = module.verify_artifacts(self.blobs, trusted_review_sha256=self.root)
            self.assertEqual(decoded(module.evaluate_replay(fresh, self.candidates))["status"], "PASS")
            verified = self.verify()
            report = decoded(core.evaluate_replay(verified, self.candidates))
            self.assertEqual(report["status"], "PASS")
            self.invalid_candidate(b"malformed")

    def test_module_imports_only_stdlib_and_existing_pure_source_helpers(self):
        tree = ast.parse(Path(core.__file__).read_text())
        modules = {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
        imports = {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
        self.assertEqual(modules, {"__future__", "dataclasses", "catalog", "sec"})
        self.assertEqual(imports, {"hashlib", "json", "math", "re"})


if __name__ == "__main__":
    unittest.main()
