"""Stage 1 synthetic response decoding; no provider, retrieval or generation."""

import ast
import builtins
from copy import deepcopy
from dataclasses import FrozenInstanceError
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

from marketlens_ingest import answer_checkpoint as core, answer_trial_request as trial, answer_trial_response as response
from test_ingestion_answer_checkpoint import canonical, decoded, digest, fixtures


MODEL = "fake-model-v1"


def envelope(candidate):
    return {"id": "resp_synthetic", "model": MODEL, "status": "completed", "service_tier": "default",
            "error": None, "incomplete_details": None,
            "usage": {"input_tokens": 100, "output_tokens": 200, "total_tokens": 300},
            "output": [{"type": "message", "role": "assistant", "status": "completed",
                        "content": [{"type": "output_text", "text": candidate.decode("utf-8")}]}]}


class TrialResponseTests(unittest.TestCase):
    def setUp(self):
        blobs, root, self.requests, self.candidates = fixtures()
        self.contexts = core.verify_artifacts(blobs, trusted_review_sha256=root).contexts

    def decode(self, body=None, *, raw=None, index=0):
        return response.decode_trial_response(self.contexts[index],
                                             canonical(envelope(self.candidates[index]) if body is None else body)
                                             if raw is None else raw, expected_model=MODEL)

    def test_six_synthetic_results_preserve_bytes_bindings_and_manual_status(self):
        for index, candidate in enumerate(self.candidates):
            raw = canonical(envelope(candidate))
            result = self.decode(raw=raw, index=index)
            self.assertEqual(result.candidate_bytes, candidate)
            self.assertEqual(result.validation_bytes, core.check_candidate_contract(self.requests[index], candidate))
            meta = decoded(result.metadata_bytes)
            self.assertEqual(meta["response_sha256"], digest(raw))
            self.assertEqual(meta["candidate_sha256"], digest(candidate))
            self.assertEqual(meta["request_sha256"], digest(self.requests[index]))
            self.assertEqual(meta["provider_request_sha256"], digest(trial.build_trial_request(self.contexts[index], model=MODEL)))
            self.assertEqual(meta["identity"], decoded(candidate)["identity"])
            self.assertEqual(meta["metadata_sha256"], digest(canonical({k: v for k, v in meta.items() if k != "metadata_sha256"})))
            self.assertEqual(meta["provider_reported_usage"], {"input_tokens": 100, "output_tokens": 200})
            self.assertEqual(meta["response_origin"], "caller_supplied_bytes")
            self.assertEqual(meta["execution_kind"], "response_validation_only")
            for key in ("generation_permitted", "answer_permitted", "activation_permitted"):
                self.assertIs(meta[key], False)
            self.assertNotIn("answers_generated", meta)
            self.assertNotIn("provider_cost_usd", meta)
            self.assertEqual(meta["semantic_support"], "manual_review_required")
            self.assertLessEqual(len(result.metadata_bytes), 4000)
            self.assertLessEqual(len(result.validation_bytes), 32000)
            self.assertEqual(result, self.decode(raw=raw, index=index))
            with self.assertRaises(FrozenInstanceError):
                result.candidate_bytes = b"changed"
            meta["identity"] = {}
            self.assertEqual(result, self.decode(raw=raw, index=index))

    def test_raw_response_cap_before_json_allocation(self):
        raw = canonical(envelope(self.candidates[0]))
        padded = raw + b" " * (256_000 - len(raw))
        self.assertEqual(self.decode(raw=padded).candidate_bytes, self.candidates[0])
        with patch.object(response.json, "loads", side_effect=AssertionError("JSON allocated")):
            with self.assertRaisesRegex(core.ReplayError, "input_size"):
                self.decode(raw=padded + b" ")
        for raw in (None, bytearray(padded), b""):
            with self.assertRaises(core.ReplayError):
                self.decode(raw=raw) if raw is not None else response.decode_trial_response(self.contexts[0], raw, expected_model=MODEL)

    def test_candidate_raw_and_canonical_caps_are_independent(self):
        candidate = self.candidates[0] + b" " * (16_000 - len(self.candidates[0]))
        self.assertEqual(self.decode(envelope(candidate)).candidate_bytes, candidate)
        with self.assertRaisesRegex(core.ReplayError, "text_size"):
            self.decode(envelope(candidate + b" "))
        value = decoded(self.candidates[0])
        value["padding"] = "é" * 4096
        candidate = json.dumps(value, ensure_ascii=False).encode()
        self.assertLess(len(candidate), 16000)
        with self.assertRaisesRegex(core.ReplayError, "response_candidate_invalid"):
            self.decode(envelope(candidate))

    def test_parser_guards_and_candidate_string_exception_are_scoped(self):
        bad = (b'{"x":1,"x":2}', b'{"x":NaN}', b'{"x":"\\ud800"}', b"\xef\xbb\xbf{}",
               b"\xff", b"{} {}", b'{"x":' + b"[" * 32 + b"0" + b"]" * 32 + b"}",
               b'{"x":' + b"1" * 65 + b"}", b"[]")
        for raw in bad:
            with self.subTest(prefix=raw[:15]), self.assertRaises(core.ReplayError):
                self.decode(raw=raw)
        for value, code in (("x" * 8193, "text_size"), ([0] * 1025, "json_items"), (float("inf"), "nonfinite_number")):
            body = envelope(self.candidates[0])
            body["extra"] = value
            raw = json.dumps(body).encode()
            with self.assertRaisesRegex(core.ReplayError, code):
                self.decode(raw=raw)
        body = envelope(self.candidates[0])
        body["extra"] = [[0] * 1000 for _ in range(16)]
        with self.assertRaisesRegex(core.ReplayError, "json_nodes"):
            self.decode(body)
        body["extra"] = {str(i): 0 for i in range(1025)}
        with self.assertRaisesRegex(core.ReplayError, "json_items"):
            self.decode(body)
        body["extra"] = "é" * 4097
        with self.assertRaisesRegex(core.ReplayError, "text_size"):
            self.decode(body)
        self.assertEqual(core.STRING_BYTES, 8192)

    def test_status_model_tier_and_response_id_rejections(self):
        changes = ({"status": "incomplete"}, {"status": "failed"}, {"error": {"message": "UNTRUSTED"}},
                   {"incomplete_details": {"reason": "max_output_tokens"}}, {"model": "another"},
                   {"service_tier": "flex"}, {"id": ""}, {"id": "x" * 257}, {"id": None})
        for change in changes:
            body = envelope(self.candidates[0]);body.update(change)
            with self.subTest(change=list(change)), self.assertRaises(core.ReplayError) as caught:
                self.decode(body)
            self.assertNotIn("UNTRUSTED", str(caught.exception))
        body = envelope(self.candidates[0])
        body["output"][0]["role"] = "user"
        with self.assertRaisesRegex(core.ReplayError, "response_message"):
            self.decode(body)
        body["output"][0]["role"] = "assistant"
        body["output"][0]["status"] = "incomplete"
        with self.assertRaisesRegex(core.ReplayError, "response_message"):
            self.decode(body)

    def test_usage_is_required_integer_bounded_and_reported_only(self):
        for field, cap in (("input_tokens", 40000), ("output_tokens", 25000)):
            for value in (None, True, 0, -1, cap + 1, 1.5, "1"):
                body = envelope(self.candidates[0]);body["usage"][field] = value
                with self.subTest(field=field, value=value), self.assertRaisesRegex(core.ReplayError, "response_usage"):
                    self.decode(body)
        for usage in (None, {}, [], {"input_tokens": 1, "output_tokens": 2, "total_tokens": True},
                      {"input_tokens": 1, "output_tokens": 2, "total_tokens": 4}):
            body = envelope(self.candidates[0]);body["usage"] = usage
            with self.assertRaisesRegex(core.ReplayError, "response_usage"):
                self.decode(body)
        body = envelope(self.candidates[0])
        body["usage"] = {"input_tokens": 40000, "output_tokens": 25000, "total_tokens": 65000}
        self.assertEqual(decoded(self.decode(body).metadata_bytes)["provider_reported_usage"],
                         {"input_tokens": 40000, "output_tokens": 25000})
        body["usage"] = {"input_tokens": 1, "output_tokens": 1}
        self.decode(body)

    def test_refusal_ambiguous_output_and_tool_calls_fail_closed(self):
        original = envelope(self.candidates[0])
        mutations = []
        for content in ([], [{"type": "refusal", "refusal": "no"}],
                        original["output"][0]["content"] * 2,
                        [{"type": "output_text", "text": None}]):
            body = deepcopy(original);body["output"][0]["content"] = content;mutations.append(body)
        for output in ([], None, original["output"] * 2, original["output"] * 17,
                       [{"type": "function_call", "name": "fetch"}],
                       [{"type": "reasoning", "summary": []}], [None]):
            body = deepcopy(original);body["output"] = output;mutations.append(body)
        body = deepcopy(original);body["output"].append({"type": "web_search_call"});mutations.append(body)
        for body in mutations:
            with self.assertRaises(core.ReplayError):
                self.decode(body)

    def test_bounded_reasoning_is_inert_and_not_returned_as_candidate(self):
        body = envelope(self.candidates[0])
        reasoning = {"type": "reasoning", "summary": [{"type": "summary_text", "text": "UNTRUSTED_REASONING"}]}
        body["output"] = [reasoning] * 15 + body["output"]
        result = self.decode(body)
        self.assertEqual(result.candidate_bytes, self.candidates[0])
        self.assertNotIn(b"UNTRUSTED_REASONING", result.metadata_bytes + result.validation_bytes)
        body["output"][0] = {"type": "reasoning", "summary": [{"type": "function_call", "text": "fetch"}]}
        with self.assertRaisesRegex(core.ReplayError, "response_reasoning"):
            self.decode(body)

    def test_wrong_case_quotes_and_malformed_candidates_are_rejected_without_repair(self):
        candidates = [self.candidates[4], b"{}", b'{"UNTRUSTED_SENTINEL":', b'{"x":1,"x":2}']
        candidate = decoded(self.candidates[0]);candidate["claims"][0]["citations"][0]["quote"] = "Missing"
        candidates.append(canonical(candidate))
        for candidate in candidates:
            with self.assertRaisesRegex(core.ReplayError, "response_candidate_invalid") as caught:
                self.decode(envelope(candidate))
            self.assertNotIn("UNTRUSTED_SENTINEL", str(caught.exception))
        candidate = decoded(self.candidates[0])
        candidate["claims"][0]["text"] = "The director was chosen because shareholders expected guaranteed profits."
        checked = decoded(self.decode(envelope(canonical(candidate))).validation_bytes)
        self.assertEqual(checked["contract_status"], "valid")
        self.assertEqual(checked["semantic_support"], "manual_review_required")
        self.assertIs(checked["answer_permitted"], False)

    def test_expected_model_context_and_policy_arguments_are_not_inferred(self):
        raw = canonical(envelope(self.candidates[0]))
        with self.assertRaises(TypeError):
            response.decode_trial_response(self.contexts[0], raw)
        for model in (None, "", "x" * 65, True, "bad model"):
            with self.assertRaises(core.ReplayError):
                response.decode_trial_response(self.contexts[0], raw, expected_model=model)
        for context in (None, {}, self.requests[0]):
            with self.assertRaises(core.ReplayError):
                response.decode_trial_response(context, raw, expected_model=MODEL)
        for name, value in (("answer_permitted", True), ("generation_permitted", True),
                            ("transport", lambda: self.fail("called")), ("oracle", object())):
            with self.assertRaises(TypeError):
                response.decode_trial_response(self.contexts[0], raw, expected_model=MODEL, **{name: value})
        with patch.object(core, "check_candidate_contract", wraps=core.check_candidate_contract) as check:
            self.decode(raw=raw)
            check.assert_called_once_with(self.requests[0], self.candidates[0])

    def test_cold_import_and_decode_have_no_io_environment_provider_or_network(self):
        code = compile(Path(response.__file__).read_text(), response.__file__, "exec")
        module = ModuleType("marketlens_ingest._fake_trial_response");module.__package__ = "marketlens_ingest"
        original_import = builtins.__import__
        raw = canonical(envelope(self.candidates[0]))
        def guarded_import(name, *args, **kwargs):
            forbidden = ("openai", "torch", "transformers", "requests", "weaviate", "marketlens_bot",
                         "marketlens_ingest.encoding", "marketlens_ingest.retrieval", "marketlens_ingest.filing_check_run")
            if any(name == item or name.startswith(item + ".") for item in forbidden):
                raise AssertionError("forbidden import")
            return original_import(name, *args, **kwargs)
        denied = AssertionError("side effect forbidden")
        with patch.dict(sys.modules, {module.__name__: module}), \
                patch("builtins.open", side_effect=denied), patch("io.open", side_effect=denied), \
                patch("os.open", side_effect=denied), patch("os.system", side_effect=denied), \
                patch("os.getenv", side_effect=denied), patch.object(os, "environ", None), \
                patch.object(Path, "open", side_effect=denied), patch.object(socket, "socket", side_effect=denied), \
                patch.object(socket, "create_connection", side_effect=denied), patch.object(urllib.request, "urlopen", side_effect=denied), \
                patch.object(subprocess, "Popen", side_effect=denied), patch.object(subprocess, "run", side_effect=denied), \
                patch("builtins.__import__", side_effect=guarded_import):
            exec(code, module.__dict__)
            self.assertEqual(module.decode_trial_response(self.contexts[0], raw, expected_model=MODEL).candidate_bytes,
                             self.candidates[0])

    def test_module_has_only_pure_dependencies_and_one_public_function(self):
        tree = ast.parse(Path(response.__file__).read_text())
        self.assertEqual([n.name for n in tree.body if isinstance(n, ast.FunctionDef) and not n.name.startswith("_")],
                         ["decode_trial_response"])
        self.assertEqual({n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)},
                         {"__future__", "dataclasses", None})
        self.assertEqual({a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}, {"json", "math"})


if __name__ == "__main__":
    unittest.main()
