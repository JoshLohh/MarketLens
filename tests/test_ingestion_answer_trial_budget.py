"""Stage 1 budget arithmetic with synthetic prices and contexts only."""

import ast
import builtins
from datetime import date, datetime, timedelta
import os
from pathlib import Path
import socket
import subprocess
import sys
from types import ModuleType
import unittest
from unittest.mock import patch
import urllib.request

from marketlens_ingest import answer_checkpoint as core, answer_trial_request as trial, answer_trial_budget as budget
from test_ingestion_answer_checkpoint import canonical, decoded, digest, fixtures
from test_ingestion_answer_prompt import context_with


MODEL = "fake-model-v1"
AS_OF = date(2026, 12, 23)


def pricing():
    return {"schema": "marketlens-filing-trial-pricing-v1", "model": MODEL, "currency": "USD",
            "service_tier": "default", "checked_on": "2026-12-23", "source": "synthetic-pricing-fixture",
            "input_nanodollars_per_token": 250, "output_nanodollars_per_token": 500}


class TrialBudgetTests(unittest.TestCase):
    def setUp(self):
        blobs, root, self.requests, _ = fixtures()
        self.contexts = core.verify_artifacts(blobs, trusted_review_sha256=root).contexts

    def plan(self, value=None, *, raw=None, contexts=None, as_of=AS_OF, model=MODEL):
        return budget.build_trial_budget(self.contexts if contexts is None else contexts, model=model,
                                         pricing_snapshot=canonical(pricing() if value is None else value)
                                         if raw is None else raw, as_of=as_of)

    def test_exact_integer_arithmetic_bindings_canonical_seal_and_false_permissions(self):
        raw = self.plan()
        plan = decoded(raw)
        self.assertEqual(raw, canonical(plan))
        self.assertEqual(plan["budget_sha256"], digest(canonical({k: v for k, v in plan.items() if k != "budget_sha256"})))
        self.assertEqual(plan["pricing_snapshot_sha256"], digest(canonical(pricing())))
        self.assertEqual(plan["total_planned_nanodollars"], 135_000_000)
        self.assertEqual(plan["total_planned_usd"], "0.135000000")
        self.assertEqual(plan["case_count"], 6)
        self.assertEqual(plan["max_attempts"], 6)
        self.assertEqual(plan["retries"], 0)
        for index, row in enumerate(plan["cases"]):
            self.assertEqual(row["planned_nanodollars"], 22_500_000)
            self.assertIs(type(row["planned_nanodollars"]), int)
            self.assertEqual(row["planned_usd"], "0.022500000")
            self.assertEqual(row["request_sha256"], digest(self.requests[index]))
            self.assertEqual(row["provider_request_sha256"], digest(trial.build_trial_request(self.contexts[index], model=MODEL)))
            self.assertEqual(row["identity"], decoded(self.requests[index])["identity"])
            self.assertEqual((row["reserved_input_tokens"], row["reserved_output_tokens"]), (40000, 25000))
        self.assertEqual(len({row["provider_request_sha256"] for row in plan["cases"]}), 6)
        self.assertEqual(plan["execution_kind"], "budget_plan_only")
        self.assertEqual(plan["limits"]["case_nanodollars"], 30_000_000)
        self.assertEqual(plan["limits"]["trial_nanodollars"], 180_000_000)
        for flag in ("pricing_verified", "token_bound_verified", "funds_reserved", "generation_permitted",
                     "answer_permitted", "activation_permitted", "answers_generated"):
            self.assertIs(plan[flag], False)
        self.assertEqual(plan["semantic_support"], "manual_review_required")
        self.assertLessEqual(len(raw), 32000)
        plan["cases"][0]["planned_usd"] = "changed"
        self.assertEqual(self.plan(), raw)
        with self.assertRaises(TypeError):
            raw[0] = 0

    def test_case_and_trial_cap_boundaries_do_not_use_floating_point(self):
        value = pricing()
        value.update(input_nanodollars_per_token=350, output_nanodollars_per_token=640)
        plan = decoded(self.plan(value))
        self.assertEqual(plan["cases"][0]["planned_nanodollars"], 30_000_000)
        self.assertEqual(plan["total_planned_nanodollars"], 180_000_000)
        self.assertEqual(plan["total_planned_usd"], "0.180000000")
        with patch.object(budget, "MAX_TRIAL_NANODOLLARS", 179_999_999):
            with self.assertRaisesRegex(core.ReplayError, "trial_total_budget"):
                self.plan(value)
        value["output_nanodollars_per_token"] = 641
        with self.assertRaisesRegex(core.ReplayError, "trial_case_budget"):
            self.plan(value)
        value.update(input_nanodollars_per_token=1, output_nanodollars_per_token=1)
        plan = decoded(self.plan(value))
        self.assertEqual(plan["cases"][0]["planned_nanodollars"], 65000)
        self.assertEqual(plan["cases"][0]["planned_usd"], "0.000065000")

    def test_pricing_age_and_explicit_date_rules(self):
        for age in (0, 31):
            value = pricing();value["checked_on"] = (AS_OF - timedelta(days=age)).isoformat()
            self.assertEqual(decoded(self.plan(value))["pricing_age_days"], age)
        for age in (-1, 32):
            value = pricing();value["checked_on"] = (AS_OF - timedelta(days=age)).isoformat()
            with self.assertRaisesRegex(core.ReplayError, "pricing_age"):
                self.plan(value)
        for text in ("20261223", "2026-02-30", "2026-12-23T00:00:00", "", None, 20261223):
            value = pricing();value["checked_on"] = text
            with self.assertRaisesRegex(core.ReplayError, "pricing_date"):
                self.plan(value)
        for as_of in (None, "2026-12-23", True, datetime(2026, 12, 23)):
            with self.assertRaisesRegex(core.ReplayError, "budget_as_of"):
                self.plan(as_of=as_of)

    def test_malformed_rates_are_rejected(self):
        for key in ("input_nanodollars_per_token", "output_nanodollars_per_token"):
            for rate in (0, -1, True, False, 0.5, "250", None):
                value = pricing();value[key] = rate
                with self.subTest(key=key, rate=rate), self.assertRaisesRegex(core.ReplayError, "pricing_rate"):
                    self.plan(value)
        value = pricing();value["input_nanodollars_per_token"] = 10 ** 50
        with self.assertRaisesRegex(core.ReplayError, "trial_case_budget"):
            self.plan(value)

    def test_pricing_schema_currency_tier_source_and_model_are_bound(self):
        for key, changed in (("schema", "other"), ("currency", "SGD"), ("service_tier", "flex"),
                             ("model", "another-model"), ("source", ""), ("source", "x" * 1025)):
            value = pricing();value[key] = changed
            with self.subTest(key=key), self.assertRaises(core.ReplayError):
                self.plan(value)
        for key in pricing():
            value = pricing();value.pop(key)
            with self.assertRaises(core.ReplayError):
                self.plan(value)
        value = pricing();value["answer_permitted"] = True
        with self.assertRaisesRegex(core.ReplayError, "schema_fields"):
            self.plan(value)
        for model in (None, "", True, "x" * 65, "bad model"):
            value = pricing();value["model"] = model
            with self.assertRaises(core.ReplayError):
                self.plan(value, model=model)

    def test_pricing_raw_boundary_and_existing_parser_guards(self):
        raw = canonical(pricing())
        padded = raw + b" " * (4000 - len(raw))
        self.assertEqual(decoded(self.plan(raw=padded))["pricing_snapshot_sha256"], digest(padded))
        with patch.object(core.json, "loads", side_effect=AssertionError("JSON allocated")):
            with self.assertRaisesRegex(core.ReplayError, "input_size"):
                self.plan(raw=padded + b" ")
        for raw in (b"", b"{}", b'{"x":1,"x":2}', b'{"x":NaN}', b'{"x":"\\ud800"}', b"\xef\xbb\xbf{}",
                    b"\xff", b"{} {}", b'{"x":' + b"[" * 32 + b"0" + b"]" * 32 + b"}",
                    b'{"x":' + b"1" * 65 + b"}", bytearray(b"{}")):
            with self.assertRaises(core.ReplayError):
                self.plan(raw=raw)

    def test_missing_duplicate_reordered_and_malformed_contexts_are_rejected(self):
        for contexts in ((), self.contexts[:5], self.contexts + self.contexts[:1], list(self.contexts), None):
            with self.assertRaisesRegex(core.ReplayError, "budget_contexts"):
                budget.build_trial_budget(contexts, model=MODEL, pricing_snapshot=canonical(pricing()), as_of=AS_OF)
        for contexts in (self.contexts[::-1], (self.contexts[0],) * 6,
                         (core.RequestContext(b"{}"),) + self.contexts[1:],
                         (object(),) + self.contexts[1:]):
            with self.assertRaises(core.ReplayError):
                self.plan(contexts=contexts)
        request = decoded(self.requests[0])
        request["question"] += " Additional wording."
        request["identity"]["question_sha256"] = digest(request["question"].encode())
        with self.assertRaisesRegex(core.ReplayError, "trial_question_pair"):
            self.plan(contexts=(context_with(request),) + self.contexts[1:])
        request = decoded(self.requests[0])
        request["identity"]["release_sha256"] = "a" * 64
        request["evidence"]["release_sha256"] = "a" * 64
        with self.assertRaisesRegex(core.ReplayError, "trial_scope"):
            self.plan(contexts=(context_with(request),) + self.contexts[1:])

    def test_no_caller_cap_permission_retry_or_clock_defaults(self):
        for extra in ({"max_case_nanodollars": 999999999}, {"max_trial_nanodollars": 999999999},
                      {"retries": 1}, {"generation_permitted": True}, {"answer_permitted": True},
                      {"input_tokens": 1}, {"output_tokens": 1}, {"oracle": object()}, {"transport": object()}):
            with self.assertRaises(TypeError):
                budget.build_trial_budget(self.contexts, model=MODEL, pricing_snapshot=canonical(pricing()),
                                          as_of=AS_OF, **extra)
        with self.assertRaises(TypeError):
            budget.build_trial_budget(self.contexts, model=MODEL, pricing_snapshot=canonical(pricing()))
        with patch.object(trial, "build_trial_request", wraps=trial.build_trial_request) as build:
            self.plan()
            self.assertEqual(build.call_count, 6)

    def test_cold_import_and_plan_have_no_io_clock_environment_or_provider(self):
        code = compile(Path(budget.__file__).read_text(), budget.__file__, "exec")
        module = ModuleType("marketlens_ingest._fake_trial_budget");module.__package__ = "marketlens_ingest"
        original_import = builtins.__import__
        raw = canonical(pricing())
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
            plan = decoded(module.build_trial_budget(self.contexts, model=MODEL, pricing_snapshot=raw, as_of=AS_OF))
            self.assertIs(plan["funds_reserved"], False)
            self.assertIs(plan["answer_permitted"], False)

    def test_module_has_one_public_function_and_only_pure_dependencies(self):
        tree = ast.parse(Path(budget.__file__).read_text())
        self.assertEqual([n.name for n in tree.body if isinstance(n, ast.FunctionDef) and not n.name.startswith("_")],
                         ["build_trial_budget"])
        self.assertEqual({n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)},
                         {"__future__", "datetime", None})
        self.assertFalse(any(isinstance(n, ast.Import) for n in ast.walk(tree)))
        self.assertFalse(any(isinstance(n, ast.Attribute) and n.attr in ("today", "now", "utcnow", "time")
                             for n in ast.walk(tree)))


if __name__ == "__main__":
    unittest.main()
