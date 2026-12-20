"""Small supervisor checks; no real model, real data, or network."""

from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
import json
import sys
import tempfile
import unittest
from unittest.mock import patch

from marketlens_ingest.__main__ import main
from marketlens_ingest.resource_check import ResourceLimits, _directory_bytes, run_resource_check, supervise


class ResourceTests(unittest.TestCase):
    def test_success_and_worker_failure_are_distinct(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            passed = supervise([sys.executable, "-c", "pass"], root, ResourceLimits(), rss_reader=lambda _: 1)
            self.assertEqual(passed["status"], "PASS")
            failed = supervise([sys.executable, "-c", "raise SystemExit(7)"], root, ResourceLimits(),
                                rss_reader=lambda _: 1)
            self.assertEqual(failed["status"], "FAIL")
            self.assertEqual(failed["worker_exit_code"], 7)

    def test_sampled_memory_limit_stops_owned_worker(self):
        with tempfile.TemporaryDirectory() as directory:
            result = supervise([sys.executable, "-c", "import time; time.sleep(30)"], Path(directory),
                                ResourceLimits(), rss_reader=lambda _: 3 * 1024 ** 3)
            self.assertEqual(result["stop_reason"], "sampled_rss_limit")
            self.assertNotEqual(result["worker_exit_code"], 0)

    def test_wall_limit_and_unavailable_measurement_fail_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            command = [sys.executable, "-c", "import time; time.sleep(30)"]
            result = supervise(command, root, ResourceLimits(wall_seconds=1), rss_reader=lambda _: 1)
            self.assertEqual(result["stop_reason"], "wall_time_limit")
            def unavailable(_):
                raise ValueError("No RSS sample")
            result = supervise(command, root, ResourceLimits(), rss_reader=unavailable)
            self.assertEqual(result["stop_reason"], "resource_measurement_unavailable")

    def test_temporary_bytes_and_symlinks_are_checked(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "large").write_bytes(b"x" * 100_001)
            result = supervise([sys.executable, "-c", "import time; time.sleep(30)"], root,
                                ResourceLimits(max_temporary_bytes=100_000, max_cache_bytes=50_000),
                                rss_reader=lambda _: 1)
            self.assertEqual(result["stop_reason"], "sampled_temporary_bytes_limit")
            (root / "link").symlink_to(root / "large")
            with self.assertRaises(ValueError):
                _directory_bytes(root)

    def test_cli_dispatch_and_invalid_limits(self):
        output = StringIO()
        with patch("marketlens_ingest.resource_check.run_resource_check", return_value={"status": "PASS"}) as run:
            with redirect_stdout(output):
                self.assertEqual(main(["resource-check"]), 0)
            self.assertEqual(run.call_count, 1)
        with self.assertRaises(ValueError):
            ResourceLimits(max_windows=True).validate()
        with self.assertRaises(ValueError):
            ResourceLimits(max_cache_bytes=10_000_000, max_temporary_bytes=100_000).validate()

    def test_missing_or_inconsistent_worker_report_cannot_pass(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            model = root / "model"
            model.mkdir()
            artifacts = root / "artifacts.json"
            requirements = root / "requirements.txt"
            artifacts.write_text("{}")
            requirements.write_text("")
            with patch("marketlens_ingest.resource_check.supervise", return_value={"status": "PASS"}):
                result = run_resource_check(Path(sys.executable), model, artifacts, requirements)
            self.assertEqual(result["stop_reason"], "invalid_worker_report")

            def inconsistent(command, temporary, limits):
                (temporary / "result.json").write_text(json.dumps({"worker_high_water_rss_bytes": 1,
                    "warm_encoded_windows": 1, "reused_windows": 0, "windows": 1}))
                return {"status": "PASS"}

            with patch("marketlens_ingest.resource_check.supervise", side_effect=inconsistent):
                result = run_resource_check(Path(sys.executable), model, artifacts, requirements)
            self.assertEqual(result["stop_reason"], "post_run_resource_or_reuse_check")
