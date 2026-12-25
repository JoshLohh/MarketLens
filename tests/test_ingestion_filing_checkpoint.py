"""Stage 1 rules only: synthetic filing bytes and fake encoders/supervision."""

from contextlib import contextmanager, redirect_stdout
from copy import deepcopy
from dataclasses import replace
from io import StringIO
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from marketlens_ingest import filing_checkpoint as core, filing_check_run as runner
from marketlens_ingest.__main__ import main
from marketlens_ingest.embeddings import _canonical
from marketlens_ingest.evidence import _with_hash
from marketlens_ingest.query_smoke import SMOKE_LIMITS
from marketlens_ingest.resource_check import ResourceLimits
from test_ingestion_query_smoke import FakeSmokeEncoder


class FilingCheckpointTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.artifacts, self.requirements = self.root / "artifacts.json", self.root / "requirements.txt"
        self.artifacts.write_text("{}")
        self.requirements.write_text("fake==0\n")
        self.model = self.root / "model"
        self.model.mkdir()
        self.encoder = FakeSmokeEncoder(self.artifacts, self.requirements)
        raw = ("<p>Synthetic revenue grew steadily. " + "filler " * 75 + "</p>"
               "<p>Synthetic operations expanded cautiously. " + "filler " * 75 + "</p>"
               "<p>Synthetic capacity remained available. " + "filler " * 75 + "</p>").encode()
        metadata = _canonical({"cik": 1878848, "filings": {"recent": {
            "accessionNumber": ["0001878848-25-000063"], "filingDate": ["2025-08-28"],
            "reportDate": ["2025-06-30"], "primaryDocument": ["example.htm"], "form": ["10-K"],
            "acceptanceDateTime": ["2025-08-28T12:34:56Z"]}}})
        selection = {"schema": "marketlens-filing-selection-v1", "ticker": "IREN", "form": "10-K",
                     "accession": "0001878848-25-000063", "filename": "example.htm",
                     "start_date": "2025-01-01", "end_date": "2025-12-31", "observed_at": "2026-12-20T00:00:00Z",
                     "filing_sha256": core.digest(raw), "metadata_sha256": core.digest(metadata)}
        self.inputs = {"filing": raw, "metadata": metadata, "selection": _canonical(selection)}
        self.paths = {}
        for name, payload in self.inputs.items():
            self.paths[name] = self.root / (name + ".input")
            self.paths[name].write_bytes(payload)
        self.counter = 0
        self.preflight = self.exercise("preflight")
        catalog = self.preflight["preflight"]["catalog"]
        self.cases = {"schema": "marketlens-filing-questions-v1", "preflight_sha256": self.preflight["preflight"]["preflight_sha256"],
                      "source_reviewed": True, "questions": [
            {"id": "Q1", "question": "What happened to synthetic revenue?", "expectation": "supported",
             "references": [{"chunk_id": catalog[0]["chunk_id"], "quote": "Synthetic revenue grew steadily."}]},
            {"id": "Q2", "question": "What happened to synthetic operations?", "expectation": "supported",
             "references": [{"chunk_id": catalog[1]["chunk_id"], "quote": "Synthetic operations expanded cautiously."}]},
            {"id": "Q3", "question": "What asteroid insurance payment was made?", "expectation": "unsupported", "references": []}]}
        self.full_inputs = {**self.inputs, "questions": _canonical(self.cases)}
        self.paths["questions"] = self.root / "questions.input"
        self.paths["questions"].write_bytes(self.full_inputs["questions"])

    def exercise(self, mode, inputs=None, encoder=None, limits=SMOKE_LIMITS):
        self.counter += 1
        directory = self.root / ("trial-" + str(self.counter))
        directory.mkdir(mode=0o700)
        report = core.checkpoint(inputs or (self.inputs if mode == "preflight" else self.full_inputs),
                                 encoder or self.encoder, directory, mode, limits)
        report["resources"] = {"encoder_load_seconds": 0.1, "cpu_seconds": 0.2,
                               "worker_high_water_rss_bytes": 1_000_000, "torch_threads": [1, 1]}
        return report

    def validate(self, report, inputs=None, *, limits=SMOKE_LIMITS):
        runner._validate_resources(report, limits)
        core.validate_report(report, inputs or (self.inputs if report["mode"] == "preflight" else self.full_inputs),
                             report["mode"], limits, runner._encoder_pins(self.artifacts, self.requirements))

    def parent(self, report, *, mode="retrieval", callback=None, worker_status="PASS", limits=SMOKE_LIMITS):
        def supervised(command, directory, limits):
            self.assertEqual(command[1:4], ["-m", "marketlens_ingest.filing_check_run", "--worker"])
            if report is not None:
                (directory / "result.json").write_bytes(_canonical(report))
            if callback: callback(directory)
            return {"status": worker_status, "stop_reason": None if worker_status == "PASS" else "worker_failed"}
        with patch.object(runner, "supervise", side_effect=supervised):
            return runner.run_filing_checkpoint(mode, Path(sys.executable), self.model, self.artifacts, self.requirements,
                self.paths["filing"], self.paths["metadata"], self.paths["selection"],
                questions=self.paths["questions"] if mode == "retrieval" else None, limits=limits)

    def test_preflight_has_no_vector_inference_and_is_stable_across_modes(self):
        with patch.object(self.encoder, "encode_ids", side_effect=AssertionError("inference forbidden")), \
                patch.object(self.encoder, "encode_query", side_effect=AssertionError("inference forbidden")):
            planned = self.exercise("preflight")
        self.validate(planned)
        actual = self.exercise("retrieval")
        self.assertEqual(actual["preflight"], planned["preflight"])
        self.validate(actual)
        self.assertEqual(actual["query_calls"], 3)
        self.assertEqual(actual["window_calls"], 1)
        self.assertIsNone(actual["results"][2]["arms"]["hybrid"]["reference_coverage"])
        self.assertEqual(actual["results"][2]["support_review"], "manual_review_required")

    def test_complete_oversized_plan_stops_before_vector_inference(self):
        with patch.object(self.encoder, "tokens", return_value=list(range(1_152))), \
                patch.object(self.encoder, "encode_ids", side_effect=AssertionError("inference forbidden")), \
                patch.object(self.encoder, "encode_query", side_effect=AssertionError("inference forbidden")):
            report = self.exercise("preflight")
        self.assertEqual(report["status"], "FAIL")
        self.assertGreater(report["preflight"]["windows"], 16)
        self.assertEqual(report["preflight"]["catalog"], [])
        self.validate(report)

    def test_retrieval_batch_boundaries_reuse_and_identity_with_fake_vectors(self):
        original_tokens = self.encoder.tokens
        original_encode = self.encoder.encode_ids
        passages = [entry["text"] for entry in self.preflight["preflight"]["catalog"]]
        for windows, sizes, batches in ((16, (384, 384, 448), [16]),
                                        (17, (384, 448, 448), [16, 1]),
                                        (19, (448, 448, 512), [16, 3])):
            with self.subTest(windows=windows):
                lengths = dict(zip(passages, sizes))
                def tokens(text):
                    return list(range(lengths[text])) if text in lengths else original_tokens(text)
                limits = replace(SMOKE_LIMITS, max_windows=19)
                with patch.object(self.encoder, "tokens", side_effect=tokens), \
                        patch.object(self.encoder, "encode_ids", wraps=original_encode) as encoded:
                    with patch.object(self.encoder, "encode_query", side_effect=AssertionError("preflight inference forbidden")):
                        planned = self.exercise("preflight", limits=limits)
                    encoded.assert_not_called()
                    cases = deepcopy(self.cases)
                    cases["preflight_sha256"] = planned["preflight"]["preflight_sha256"]
                    inputs = {**self.inputs, "questions": _canonical(cases)}
                    actual = self.exercise("retrieval", inputs=inputs, limits=limits)
                self.validate(planned, limits=limits)
                self.validate(actual, inputs, limits=limits)
                self.assertEqual(actual["preflight"], planned["preflight"])
                self.assertEqual(actual["preflight"]["windows"], windows)
                self.assertEqual([len(call.args[0]) for call in encoded.call_args_list], batches + [1, 1, 1])
                self.assertEqual(actual["window_calls"], len(batches))
                self.assertEqual(actual["query_calls"], 3)
                self.assertEqual(actual["encoded_windows"], windows)
                self.assertEqual(actual["reused_windows"], windows)
                self.assertEqual(actual["warm_encoded_windows"], 0)
                self.assertEqual(sum(len(row["arms"]) for row in actual["results"]), 6)
                self.assertTrue(all(row["support_review"] == "manual_review_required" for row in actual["results"]))
                self.assertTrue(all(arm["reference_coverage"] is None for arm in actual["results"][2]["arms"].values()))
                self.paths["questions"].write_bytes(inputs["questions"])
                result = self.parent(actual, limits=limits)
                self.assertEqual(result["status"], "PASS")
                self.assertIs(result["answer_permitted"], False)
                self.assertTrue(result["originals_unchanged"] and result["temporary_files_removed"])
                if windows == 19:
                    for wrong_count in (1, 3):
                        bad = deepcopy(actual)
                        bad["window_calls"] = wrong_count
                        with self.assertRaises(ValueError):
                            self.validate(bad, inputs, limits=limits)
                        self.assertEqual(self.parent(bad, limits=limits)["stop_reason"], "invalid_checkpoint_report")

    def test_twenty_window_retrieval_stops_before_any_inference(self):
        passages = [entry["text"] for entry in self.preflight["preflight"]["catalog"]]
        lengths = dict(zip(passages, (512, 448, 512)))
        limits = replace(SMOKE_LIMITS, max_windows=19)
        with patch.object(self.encoder, "tokens", side_effect=lambda text: list(range(lengths[text]))), \
                patch.object(self.encoder, "encode_ids", side_effect=AssertionError("inference forbidden")), \
                patch.object(self.encoder, "encode_query", side_effect=AssertionError("inference forbidden")):
            report = self.exercise("retrieval", limits=limits)
        self.validate(report, limits=limits)
        self.assertEqual(report["status"], "FAIL")
        self.assertEqual(report["stop_reason"], "window_limit")
        self.assertEqual(report["preflight"]["windows"], 20)
        self.assertEqual(report["preflight"]["catalog"], [])
        self.assertEqual(report["window_calls"], 0)
        self.assertEqual(report["query_calls"], 0)

    def test_explicit_nineteen_window_preflight_boundary_without_inference(self):
        for windows, maximum, expected in ((19, 19, "PASS"), (19, 16, "FAIL"), (20, 19, "FAIL")):
            with self.subTest(windows=windows, maximum=maximum):
                counts = {"revenue": 448 if windows == 19 else 512,
                          "operations": 448, "capacity": 512}
                def tokens(text):
                    matches = [count for marker, count in counts.items() if marker in text]
                    self.assertEqual(len(matches), 1)
                    return list(range(matches[0]))
                limits = replace(SMOKE_LIMITS, max_windows=maximum)
                with patch.object(self.encoder, "tokens", side_effect=tokens), \
                        patch.object(self.encoder, "encode_ids", side_effect=AssertionError("inference forbidden")), \
                        patch.object(self.encoder, "encode_query", side_effect=AssertionError("inference forbidden")):
                    report = self.exercise("preflight", limits=limits)
                self.validate(report, limits=limits)
                self.assertEqual(report["status"], expected)
                self.assertEqual(report["preflight"]["windows"], windows)
                self.assertEqual(report["preflight"]["passages"], 3)
                self.assertEqual(report["preflight"]["eligible"], expected == "PASS")
                self.assertEqual(report["stop_reason"], None if expected == "PASS" else "window_limit")
                self.assertEqual(len(report["preflight"]["catalog"]), 3 if expected == "PASS" else 0)
                self.assertTrue(all(report[key] == 0 for key in
                                    ("query_calls", "window_calls", "encoded_windows", "reused_windows",
                                     "warm_encoded_windows", "cache_bytes")))
                result = self.parent(report, mode="preflight", limits=limits)
                self.assertEqual(result["status"], expected)
                self.assertTrue(result["originals_unchanged"] and result["temporary_files_removed"])
                self.assertIs(result["answer_permitted"], False)
                self.assertIs(report["preflight"]["answer_permitted"], False)

    def test_only_filing_window_ceiling_can_increase_through_all_entry_points(self):
        allowed = replace(SMOKE_LIMITS, max_windows=19)
        rejected = []
        for mode in ("preflight", "retrieval"):
            core.check_filing_limits(allowed, mode)
            for key, value in (("max_windows", 20), ("max_windows", True),
                               ("wall_seconds", 121), ("cpu_seconds", 61),
                               ("max_rss_bytes", 2 * 1024 ** 3 + 1), ("max_temporary_bytes", 10_000_001),
                               ("max_cache_bytes", 5_000_001)):
                rejected.append((mode, replace(allowed, **{key: value})))
        for index, (mode, limits) in enumerate(rejected):
            with self.subTest(mode=mode, limits=limits):
                directory = self.root / ("rejected-" + str(index))
                directory.mkdir(mode=0o700)
                config = {"mode": mode, "limits": runner.asdict(limits), "model": str(self.model),
                          "artifacts": str(self.artifacts), "requirements": str(self.requirements)}
                config_path = directory / "config.json"
                config_path.write_bytes(_canonical(config))
                before = set(directory.iterdir())
                with patch.object(runner, "supervise") as supervised, \
                        patch.object(core, "prepare_filing") as prepared, \
                        patch.object(runner.resource, "setrlimit") as caps, \
                        patch("marketlens_ingest.hybrid._fusion_module") as loaded:
                    with self.assertRaises(ValueError):
                        core.checkpoint(self.inputs if mode == "preflight" else self.full_inputs,
                                        self.encoder, directory, mode, limits)
                    with self.assertRaises(ValueError):
                        runner.run_filing_checkpoint(mode, Path(sys.executable), self.model,
                            self.artifacts, self.requirements, self.paths["filing"], self.paths["metadata"],
                            self.paths["selection"],
                            questions=self.paths["questions"] if mode == "retrieval" else None, limits=limits)
                    with self.assertRaises(ValueError):
                        runner._worker(config_path)
                    supervised.assert_not_called()
                    prepared.assert_not_called()
                    caps.assert_not_called()
                    loaded.assert_not_called()
                self.assertEqual(set(directory.iterdir()), before)
        self.assertEqual(SMOKE_LIMITS.max_windows, 16)

    def test_bad_case_bindings_or_quotes_stop_before_encoding(self):
        variants = [None]
        for key, value in (("preflight_sha256", "0" * 64), ("source_reviewed", False)):
            bad = deepcopy(self.cases); bad[key] = value; variants.append(bad)
        for field, value in (("quote", "not in the filing"), ("chunk_id", "wrong")):
            bad = deepcopy(self.cases); bad["questions"][0]["references"][0][field] = value; variants.append(bad)
        bad = deepcopy(self.cases); bad["questions"][2]["references"] = bad["questions"][0]["references"]; variants.append(bad)
        bad = deepcopy(self.cases); bad["questions"][0]["question"] = "q" * 2_001; variants.append(bad)
        for case in variants:
            with self.subTest(case=case), patch.object(self.encoder, "encode_ids", side_effect=AssertionError("inference forbidden")):
                with self.assertRaises(ValueError): self.exercise("retrieval", {**self.inputs, "questions": _canonical(case)})

    def test_source_conflicts_hashes_invalid_json_and_oversize_are_refused(self):
        variants = [{**self.inputs, "filing": self.inputs["filing"] + b"changed"},
                    {**self.inputs, "metadata": b'{}'}, {**self.inputs, "selection": b'{"a":1,"a":2}'},
                    {**self.inputs, "selection": b'{"a":NaN}'}, {**self.inputs, "filing": b"x" * 1_000_001}]
        for field, value in (("ticker", "ASTS"), ("accession", "0001878848-25-000064"), ("filename", "../bad.htm")):
            selection = core.json_object(self.inputs["selection"]); selection[field] = value
            variants.append({**self.inputs, "selection": _canonical(selection)})
        for inputs in variants:
            with self.subTest(inputs=list(inputs)), self.assertRaises(ValueError): self.exercise("preflight", inputs)

    def test_reference_changes_do_not_change_rankings_or_evidence(self):
        first = self.exercise("retrieval")
        cases = deepcopy(self.cases)
        cases["questions"][0]["references"] = deepcopy(cases["questions"][1]["references"])
        second_inputs = {**self.inputs, "questions": _canonical(cases)}
        second = self.exercise("retrieval", second_inputs)
        self.validate(second, second_inputs)
        for left, right in zip(first["results"], second["results"]):
            for name in ("keyword", "hybrid"):
                self.assertEqual(left["arms"][name]["ranked_ids"], right["arms"][name]["ranked_ids"])
                self.assertEqual(left["arms"][name]["evidence"], right["arms"][name]["evidence"])

    def test_ranked_packed_quote_and_source_coverage_are_separate(self):
        report = self.exercise("retrieval")
        case = self.cases["questions"][0]
        arm = report["results"][0]["arms"]["hybrid"]
        evidence = deepcopy(arm["evidence"])
        evidence["evidence"]["passages"] = []
        evidence["evidence"]["sources"] = {}
        score = core.reference_coverage(case, arm["ranked_ids"], evidence, report["preflight"]["source"])[0]
        self.assertEqual([score[k] for k in ("ranked", "packed", "quote_retained", "source_retained")], [True, False, False, False])
        self.assertIsNone(core.reference_coverage(self.cases["questions"][2], arm["ranked_ids"], evidence, report["preflight"]["source"]))

    def test_each_missing_report_field_and_tampered_coverage_cannot_pass(self):
        report = self.exercise("retrieval")
        self.validate(report)
        for key in report:
            bad = deepcopy(report); del bad[key]
            with self.subTest(key=key), self.assertRaises((ValueError, KeyError, TypeError)):
                self.validate(bad)
        for key, value in (("query_calls", True), ("window_calls", 2), ("answer_permitted", True),
                           ("inputs_unchanged", False), ("retrieval_quality_status", "approved")):
            bad = deepcopy(report); bad[key] = value
            with self.subTest(key=key), self.assertRaises(ValueError): self.validate(bad)
        bad = deepcopy(report)
        bad["results"][0]["arms"]["hybrid"]["reference_coverage"][0]["ranked"] = False
        with self.assertRaises(ValueError): self.validate(bad)

    def test_rehashed_evidence_scope_source_policy_and_flags_cannot_pass(self):
        report = self.exercise("retrieval")
        for mode in ("scope", "source", "policy", "permission", "unsupported"):
            bad = deepcopy(report)
            arm = bad["results"][0]["arms"]["hybrid"]
            evidence = arm["evidence"]
            if mode == "scope": evidence["scope"]["ticker"] = "ASTS"
            if mode == "source":
                source = next(iter(evidence["evidence"]["sources"].values())); source["filing_date"] = "2000-01-01"
                evidence["evidence"] = _with_hash({k: v for k, v in evidence["evidence"].items() if k != "evidence_sha256"})
            if mode == "policy": evidence["retrieval_policy"]["lexical_weight"] = 0.5
            if mode == "permission": evidence["answer_permitted"] = True
            if mode == "unsupported": bad["results"][2]["support_review"] = "correct_abstention"
            arm["evidence"] = _with_hash({k: v for k, v in evidence.items() if k != "evidence_sha256"})
            with self.subTest(mode=mode), self.assertRaises(ValueError): self.validate(bad)

    def test_safe_reader_refuses_links_fifo_parent_paths_oversize_and_pilot_alias(self):
        original = self.paths["filing"]
        link = self.root / "link"; link.symlink_to(original)
        hard = self.root / "hard"; os.link(original, hard)
        fifo = self.root / "fifo"; os.mkfifo(fifo)
        for path in (original, hard, link, fifo, self.root / ".." / "outside"):
            with self.subTest(path=path), self.assertRaises((OSError, ValueError)):
                runner.read_input(path, 1_000_000)
        hard.unlink()
        alias = self.root / "alias"; alias.symlink_to(self.root, target_is_directory=True)
        with self.assertRaises((OSError, ValueError)): runner.read_input(alias / original.name, 1_000_000)
        with self.assertRaises(ValueError): runner.read_input(original, 1)
        pilot = Path(core.__file__).resolve().parent.parent / "evaluation" / "filing_corpus" / "local"
        with self.assertRaises(ValueError): runner.read_input(pilot / "not-read", 1_000_000)
        with patch.object(runner.os, "fstat", side_effect=[pilot.stat(), *([original.stat()] * 30)]):
            with self.assertRaises(ValueError): runner.read_input(original, 1_000_000)

    def test_direct_checkpoint_rejects_pilot_and_symlink_directory_before_writes(self):
        pilot = Path(core.__file__).resolve().parent.parent / "evaluation" / "filing_corpus" / "local"
        before = set(pilot.iterdir())
        with self.assertRaises(ValueError): core.checkpoint(self.inputs, self.encoder, pilot, "preflight", SMOKE_LIMITS)
        self.assertEqual(set(pilot.iterdir()), before)
        target = self.root / "physical"; target.mkdir(mode=0o700)
        alias = self.root / "linked"; alias.symlink_to(target, target_is_directory=True)
        with self.assertRaises((OSError, ValueError)):
            core.checkpoint(self.inputs, self.encoder, alias, "preflight", SMOKE_LIMITS)
        self.assertEqual(list(target.iterdir()), [])

    def test_parent_rechecks_originals_report_caps_and_cleanup(self):
        report = self.exercise("retrieval")
        result = self.parent(report)
        self.assertEqual(result["status"], "PASS")
        self.assertTrue(result["temporary_files_removed"] and result["originals_unchanged"])
        self.assertIs(result["answer_permitted"], False)
        for invalid in (None, {}, {**report, "query_calls": 4}):
            self.assertEqual(self.parent(invalid)["status"], "FAIL")
        bad = deepcopy(report); bad["resources"]["cpu_seconds"] = 61
        self.assertEqual(self.parent(bad)["stop_reason"], "invalid_checkpoint_report")
        self.assertEqual(self.parent(report, worker_status="FAIL")["status"], "FAIL")
        result = self.parent(report, callback=lambda _: self.paths["filing"].write_bytes(self.inputs["filing"] + b"changed"))
        self.assertEqual(result["status"], "FAIL")
        self.assertFalse(result["originals_unchanged"])

    def test_reader_detects_changes_during_the_pinned_read(self):
        original = runner.os.fstat
        regular_reads = []
        def changed(descriptor):
            info = original(descriptor)
            if stat.S_ISREG(info.st_mode):
                regular_reads.append(True)
                if len(regular_reads) == 2:
                    fields = ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns", "st_mode", "st_nlink")
                    values = {key: getattr(info, key) for key in fields}
                    values["st_mtime_ns"] += 1
                    return SimpleNamespace(**values)
            return info
        with patch.object(runner.os, "fstat", side_effect=changed), self.assertRaises(ValueError):
            runner.read_input(self.paths["filing"], 1_000_000)

    def test_limit_widening_invalid_modes_and_changed_code_cannot_pass(self):
        with patch.object(runner, "supervise") as supervised:
            for mode, questions, limits in (("invalid", None, SMOKE_LIMITS), ("retrieval", None, SMOKE_LIMITS),
                                            ("preflight", None, ResourceLimits(max_windows=20))):
                with self.assertRaises(ValueError):
                    runner.run_filing_checkpoint(mode, Path(sys.executable), self.model, self.artifacts, self.requirements,
                        self.paths["filing"], self.paths["metadata"], self.paths["selection"], questions=questions, limits=limits)
            supervised.assert_not_called()
        report = self.exercise("retrieval")
        with patch.object(runner, "_code_hashes", side_effect=[{"code": "before"}, {"code": "changed"}]):
            self.assertEqual(self.parent(report)["stop_reason"], "checkpoint_original_or_code_changed")

    def test_cleanup_failure_cannot_leave_parent_success(self):
        report = self.exercise("retrieval")
        retained = self.root / "retained"; retained.mkdir(mode=0o700)
        @contextmanager
        def retained_directory(**kwargs):
            yield str(retained)
        with patch.object(runner.tempfile, "TemporaryDirectory", retained_directory):
            result = self.parent(report)
        self.assertEqual(result["stop_reason"], "temporary_cleanup_failed")
        self.assertFalse(result["temporary_files_removed"])

    def test_cleanup_exception_and_corrupt_supervised_reports_fail_closed(self):
        report = self.exercise("retrieval")
        retained = self.root / "cleanup-error"; retained.mkdir(mode=0o700)
        @contextmanager
        def failed_cleanup(**kwargs):
            yield str(retained)
            raise OSError("synthetic cleanup failure")
        with patch.object(runner.tempfile, "TemporaryDirectory", failed_cleanup):
            result = self.parent(report)
        self.assertEqual(result["status"], "FAIL")
        for content in (b"x" * 256_001, b"null", b'{"a":1,"a":2}'):
            def supervised(command, directory, limits):
                (directory / "result.json").write_bytes(content)
                return {"status": "PASS"}
            with patch.object(runner, "supervise", side_effect=supervised):
                result = runner.run_filing_checkpoint("preflight", Path(sys.executable), self.model, self.artifacts,
                    self.requirements, self.paths["filing"], self.paths["metadata"], self.paths["selection"])
            self.assertEqual(result["stop_reason"], "invalid_checkpoint_report")

    def test_worker_applies_limits_and_full_offline_guard_with_fake_model(self):
        directory = self.root / "worker"; directory.mkdir(mode=0o700)
        for name, payload in self.inputs.items(): (directory / (name + ".input")).write_bytes(payload)
        limits = replace(SMOKE_LIMITS, max_windows=19)
        config = {"mode": "preflight", "limits": runner.asdict(limits), "model": str(self.model),
                  "artifacts": str(self.artifacts), "requirements": str(self.requirements),
                  "input_sha256": {k: core.digest(v) for k, v in self.inputs.items()}}
        config_path = directory / "config.json"; config_path.write_bytes(_canonical(config))
        active = []
        @contextmanager
        def offline():
            active.append(True)
            try: yield
            finally: active.pop()
        def construct(*args, **kwargs):
            self.assertTrue(active); return self.encoder
        actual = core.checkpoint
        def exercise(*args, **kwargs):
            self.assertTrue(active); return actual(*args, **kwargs)
        module = SimpleNamespace(no_network=offline, LocalEncoder=construct)
        with patch("marketlens_ingest.hybrid._fusion_module", return_value=module), \
                patch.object(runner.resource, "setrlimit") as caps, patch.object(core, "checkpoint", side_effect=exercise):
            runner._worker(config_path)
        self.assertEqual(caps.call_args_list[0].args, (runner.resource.RLIMIT_CPU, (60, 60)))
        self.assertEqual(caps.call_args_list[1].args, (runner.resource.RLIMIT_FSIZE, (1_000_000, 1_000_000)))
        self.validate(core.json_object((directory / "result.json").read_bytes()), limits=limits)

    def test_cli_is_explicit_and_existing_commands_keep_defaults(self):
        arguments = ["--filing", "filing.htm", "--metadata", "metadata.json", "--selection", "selection.json"]
        for command, mode in (("filing-preflight", "preflight"), ("filing-retrieval-check", "retrieval")):
            extra = ["--questions", "questions.json"] if mode == "retrieval" else []
            with patch.object(runner, "run_filing_checkpoint", return_value={"status": "PASS"}) as run, redirect_stdout(StringIO()):
                self.assertEqual(main([command, *arguments, *extra]), 0)
            self.assertEqual(run.call_args.args[0], mode)
            self.assertEqual(run.call_args.kwargs["limits"].max_windows, 16)
            with patch.object(runner, "run_filing_checkpoint", return_value={"status": "PASS"}) as run, redirect_stdout(StringIO()):
                self.assertEqual(main([command, *arguments, *extra, "--max-windows", "19"]), 0)
            self.assertEqual(run.call_args.args[0], mode)
            self.assertEqual(run.call_args.kwargs["limits"].max_windows, 19)
        for command, target, windows in (("resource-check", "marketlens_ingest.resource_check.run_resource_check", 64),
                                          ("query-smoke-check", "marketlens_ingest.query_smoke.run_query_smoke", 16)):
            with patch(target, return_value={"status": "PASS"}) as run, redirect_stdout(StringIO()): main([command])
            self.assertEqual(run.call_args.args[-1].max_windows, windows)
