"""Stage 1 smoke-runner controls; fake encoder only, never load a real model."""

from contextlib import contextmanager, redirect_stdout
from copy import deepcopy
import hashlib
from io import StringIO
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import call, patch

from marketlens_ingest.__main__ import main
from marketlens_ingest import query_smoke as smoke
from marketlens_ingest.retrieval import SelectedReleaseHybridSearch
from marketlens_ingest.resource_check import ResourceLimits
from test_ingestion_release import FakeEncoder as PlanningEncoder


class FakeSmokeEncoder(PlanningEncoder):
    def __init__(self, artifacts, requirements):
        self.identity = deepcopy(self.identity)
        self.identity.update(artifact_manifest_sha256=hashlib.sha256(artifacts.read_bytes()).hexdigest(),
                             requirements_sha256=hashlib.sha256(requirements.read_bytes()).hexdigest(),
                             runtime={"fake": "0"})
        self.torch = SimpleNamespace(get_num_threads=lambda: 1, get_num_interop_threads=lambda: 1)

    def tokens(self, text):
        return list(range(len(text.split())))

    def encode_ids(self, windows):
        return [[1.0] + [0.0] * 383 for _ in windows]

    def encode_query(self, text):
        return self.encode_ids([self.tokens(text)])[0]


class QuerySmokeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.model = self.root / "model"
        self.model.mkdir()
        self.artifacts, self.requirements = self.root / "artifacts.json", self.root / "requirements.txt"
        self.artifacts.write_text("{}")
        self.requirements.write_text("fake==0\n")
        self.encoder = FakeSmokeEncoder(self.artifacts, self.requirements)
        exercise = self.root / "exercise"
        exercise.mkdir(mode=0o700)
        self.report = smoke._exercise(self.encoder, exercise, smoke.SMOKE_LIMITS)
        self.report.update(encoder_load_seconds=0.1, torch_threads=[1, 1], cpu_seconds=0.2,
                           worker_high_water_rss_bytes=1_000_000)

    def validate(self, report):
        smoke._validate_report(report, smoke.SMOKE_LIMITS, self.artifacts, self.requirements)

    def run_parent(self, report=None, *, worker_status="PASS"):
        def supervised(command, directory, limits):
            self.worker_directory = directory
            self.assertEqual(command[1:4], ["-m", "marketlens_ingest.query_smoke", "--worker"])
            self.assertEqual(limits.max_windows, 16)
            if report is not None:
                (directory / "result.json").write_text(json.dumps(report))
            return {"status": worker_status, "stop_reason": None if worker_status == "PASS" else "worker_failed",
                    "worker_exit_code": 0 if worker_status == "PASS" else 1}
        with patch.object(smoke, "supervise", side_effect=supervised):
            return smoke.run_query_smoke(Path(sys.executable), self.model, self.artifacts, self.requirements)

    def test_fake_exercise_and_report_capture_required_compatibility_evidence(self):
        self.validate(self.report)
        self.assertEqual(self.report["query_calls"], 6)
        self.assertEqual(self.report["rejected_requests"], list(smoke.REJECTIONS))
        self.assertTrue(all(q["parity"] and not q["answer_permitted"] for q in self.report["queries"]))
        self.assertEqual(self.report["window_calls_before_queries"], self.report["window_calls_after_queries"])

    def test_each_missing_report_field_cannot_pass(self):
        for key in self.report:
            bad = deepcopy(self.report)
            del bad[key]
            with self.subTest(key=key), self.assertRaises((ValueError, KeyError, TypeError)):
                self.validate(bad)

    def test_malformed_caps_counts_permissions_identities_and_query_results_cannot_pass(self):
        changes = {"windows": 17, "cpu_seconds": 61, "cache_bytes": 5_000_001,
                   "worker_high_water_rss_bytes": 2 * 1024 ** 3 + 1, "query_calls": True,
                   "window_calls_after_queries": 2, "warm_encoded_windows": 1,
                   "reused_windows": 0, "inputs_unchanged": False, "answer_permitted": True,
                   "rejected_requests": [], "torch_threads": [True, 1],
                   "synthetic_source_sha256": "0" * 64, "release_sha256": "invalid",
                   "encoder_load_seconds": float("nan"), "queries": []}
        for key, value in changes.items():
            bad = deepcopy(self.report)
            bad[key] = value
            with self.subTest(key=key), self.assertRaises(ValueError): self.validate(bad)
        for key, value in {"parity": False, "answer_permitted": 0, "evidence_bytes": 16_001,
                           "passages": 0, "encoder_sha256": "0" * 64,
                           "vector_sha256": [], "adapter_search_seconds": float("inf")}.items():
            bad = deepcopy(self.report)
            bad["queries"][0][key] = value
            with self.subTest(query_key=key), self.assertRaises(ValueError): self.validate(bad)
        bad = deepcopy(self.report)
        bad["encoder_identity"]["runtime"] = {}
        with self.assertRaises(ValueError): self.validate(bad)

    def test_parent_requires_valid_report_and_confirms_cleanup_after_exit(self):
        result = self.run_parent(self.report)
        self.assertEqual(result["status"], "PASS")
        self.assertIs(result["answer_permitted"], False)
        self.assertIs(result["temporary_files_removed"], True)
        self.assertFalse(self.worker_directory.exists())
        for report in (None, {}, {**self.report, "answer_permitted": True}):
            result = self.run_parent(report)
            self.assertEqual(result["stop_reason"], "invalid_query_smoke_report")
            self.assertTrue(result["temporary_files_removed"])
        self.assertEqual(self.run_parent(self.report, worker_status="FAIL")["status"], "FAIL")

    def test_parent_refuses_oversized_or_unparseable_report(self):
        for content in ("x" * 100_001, "{", "null"):
            def supervised(command, directory, limits):
                (directory / "result.json").write_text(content)
                return {"status": "PASS"}
            with patch.object(smoke, "supervise", side_effect=supervised):
                result = smoke.run_query_smoke(Path(sys.executable), self.model, self.artifacts, self.requirements)
            self.assertEqual(result["status"], "FAIL")

    def test_undeleted_temporary_directory_cannot_pass(self):
        retained = self.root / "retained"
        retained.mkdir(mode=0o700)
        @contextmanager
        def no_cleanup(**kwargs):
            yield str(retained)
        with patch.object(smoke.tempfile, "TemporaryDirectory", no_cleanup):
            result = self.run_parent(self.report)
        self.assertEqual(result["stop_reason"], "temporary_cleanup_failed")
        self.assertFalse(result["temporary_files_removed"])

    def test_cleanup_exception_cannot_leave_a_success_report(self):
        retained = self.root / "failed-cleanup"
        retained.mkdir(mode=0o700)
        @contextmanager
        def failed_cleanup(**kwargs):
            yield str(retained)
            raise OSError("synthetic cleanup failure")
        with patch.object(smoke.tempfile, "TemporaryDirectory", failed_cleanup):
            result = self.run_parent(self.report)
        self.assertEqual(result["status"], "FAIL")
        self.assertEqual(result["stop_reason"], "temporary_cleanup_failed")
        self.assertFalse(result["temporary_files_removed"])

    def test_approved_limits_cannot_be_widened_or_missing_paths_ignored(self):
        for limits in (ResourceLimits(), ResourceLimits(max_windows=17), ResourceLimits(max_windows=16, wall_seconds=121),
                       ResourceLimits(max_windows=16, cpu_seconds=61), ResourceLimits(max_windows=16, max_rss_bytes=3*1024**3),
                       ResourceLimits(max_windows=16, max_temporary_bytes=11_000_000)):
            with self.subTest(limits=limits), patch.object(smoke, "supervise") as supervised:
                with self.assertRaises(ValueError):
                    smoke.run_query_smoke(Path(sys.executable), self.model, self.artifacts, self.requirements, limits)
                supervised.assert_not_called()
        with self.assertRaises(ValueError):
            smoke.run_query_smoke(Path(sys.executable), self.root / "missing", self.artifacts, self.requirements)

    def test_worker_enforces_os_limits_and_full_exercise_network_guard_without_real_model(self):
        state = {"offline": False}
        @contextmanager
        def offline():
            state["offline"] = True
            try: yield
            finally: state["offline"] = False
        def construct(model, artifacts, requirements, **kwargs):
            self.assertTrue(state["offline"])
            self.assertEqual(kwargs, {"passage_window_tokens": 128})
            return self.encoder
        def exercise(*args):
            self.assertTrue(state["offline"])
            return deepcopy(self.report)
        config = self.root / "config.json"
        config.write_text(json.dumps({"limits": smoke.asdict(smoke.SMOKE_LIMITS), "model": str(self.model),
                                     "artifacts": str(self.artifacts), "requirements": str(self.requirements)}))
        module = SimpleNamespace(no_network=offline, LocalEncoder=construct)
        with patch("marketlens_ingest.hybrid._fusion_module", return_value=module), \
                patch.object(smoke.resource, "setrlimit") as os_limits, patch.object(smoke, "_exercise", side_effect=exercise):
            smoke._worker(config)
        self.assertEqual(os_limits.call_args_list, [call(smoke.resource.RLIMIT_CPU, (60, 60)),
                                                   call(smoke.resource.RLIMIT_FSIZE, (1_000_000, 1_000_000))])
        self.assertFalse(state["offline"])

    def test_parity_failure_or_input_mutation_is_not_reported_as_success(self):
        actual = SelectedReleaseHybridSearch.search_with_local_query
        for mode in ("parity", "mutation", "extra_call", "invalid_inference"):
            directory = self.root / mode
            directory.mkdir(mode=0o700)
            def changed(session, ticker, question, **options):
                if mode == "invalid_inference" and not question:
                    session._encoder.encode_query(smoke.QUESTIONS[0])
                    raise ValueError("injected failure")
                result = actual(session, ticker, question, **options)
                if mode == "parity": result["answer_permitted"] = True
                if mode == "mutation": (directory / "cache" / "extra").write_text("changed")
                if mode == "extra_call": actual(session, ticker, question, **options)
                return result
            with self.subTest(mode=mode), patch.object(SelectedReleaseHybridSearch, "search_with_local_query", changed):
                with self.assertRaises(ValueError): smoke._exercise(self.encoder, directory, smoke.SMOKE_LIMITS)

    def test_cli_is_opt_in_and_preserves_existing_resource_defaults(self):
        for command, target, expected in (("query-smoke-check", "marketlens_ingest.query_smoke.run_query_smoke", 16),
                                           ("resource-check", "marketlens_ingest.resource_check.run_resource_check", 64)):
            with patch(target, return_value={"status": "PASS"}) as run, redirect_stdout(StringIO()):
                self.assertEqual(main([command]), 0)
            self.assertEqual(run.call_args.args[-1].max_windows, expected)
        with patch("marketlens_ingest.query_smoke.run_query_smoke", return_value={"status": "FAIL"}), redirect_stdout(StringIO()):
            self.assertEqual(main(["query-smoke-check"]), 1)
