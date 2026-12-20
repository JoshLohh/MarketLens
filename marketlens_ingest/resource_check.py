"""Supervised local-encoder resource check on fixed synthetic filing text.

The benchmark never loads the pilot corpus/cache or contacts Weaviate. Model
artifacts are read through the existing pinned LocalEncoder implementation.
Memory/directory limits are sampled kill thresholds, not OS-enforced quotas.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import json
import os
from pathlib import Path
import resource
import signal
import subprocess
import sys
import tempfile
import time


@dataclass(frozen=True)
class ResourceLimits:
    wall_seconds: int = 120
    cpu_seconds: int = 60
    max_rss_bytes: int = 2 * 1024 ** 3
    max_temporary_bytes: int = 10_000_000
    max_cache_bytes: int = 5_000_000
    max_windows: int = 64

    def validate(self):
        bounds = {"wall_seconds": (1, 300), "cpu_seconds": (1, 120),
                  "max_rss_bytes": (128 * 1024 ** 2, 4 * 1024 ** 3),
                  "max_temporary_bytes": (100_000, 20_000_000),
                  "max_cache_bytes": (50_000, 10_000_000), "max_windows": (1, 128)}
        for key, (low, high) in bounds.items():
            value = getattr(self, key)
            if type(value) is not int or not low <= value <= high:
                raise ValueError("Invalid resource limit: " + key)
        if self.max_cache_bytes > self.max_temporary_bytes:
            raise ValueError("Cache limit must fit inside the temporary-file limit")


def _rss_bytes(pid: int) -> int:
    sample = subprocess.run(["/bin/ps", "-o", "rss=", "-p", str(pid)],
                            capture_output=True, text=True, timeout=1)
    value = sample.stdout.strip()
    if sample.returncode != 0 or not value.isascii() or not value.isdigit():
        raise ValueError("Worker RSS measurement unavailable")
    return int(value) * 1024


def _directory_bytes(root: Path) -> int:
    total = 0
    for path in root.rglob("*"):
        try:
            if path.is_symlink():
                raise ValueError("Unexpected symlink in resource-check directory")
            if path.is_file():
                total += path.stat().st_size
        except FileNotFoundError:
            # Atomic cache publication can remove a temporary entry mid-scan.
            continue
    return total


def supervise(command: list[str], directory: Path, limits: ResourceLimits, *, rss_reader=_rss_bytes) -> dict:
    """Run one owned worker; kill its process group when a monitored limit fails."""
    limits.validate()
    started, peak, reason = time.monotonic(), 0, None
    environment = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "HF_HUB_OFFLINE": "1",
                   "TRANSFORMERS_OFFLINE": "1", "HF_HUB_DISABLE_TELEMETRY": "1",
                   "DO_NOT_TRACK": "1", "TMPDIR": str(directory), "HF_HOME": str(directory / "hf"),
                   "TORCH_HOME": str(directory / "torch"), "XDG_CACHE_HOME": str(directory / "xdg")}
    with (directory / "worker.log").open("wb") as output:
        process = subprocess.Popen(command, cwd=Path(__file__).resolve().parent.parent,
                                   stdout=output, stderr=subprocess.STDOUT, env=environment, start_new_session=True)
        try:
            while process.poll() is None:
                if time.monotonic() - started > limits.wall_seconds:
                    reason = "wall_time_limit"
                    break
                try:
                    rss = rss_reader(process.pid)
                    peak = max(peak, rss)
                    if rss > limits.max_rss_bytes:
                        reason = "sampled_rss_limit"
                        break
                    if _directory_bytes(directory) > limits.max_temporary_bytes:
                        reason = "sampled_temporary_bytes_limit"
                        break
                except (OSError, ValueError, subprocess.TimeoutExpired):
                    if process.poll() is not None:
                        break
                    reason = "resource_measurement_unavailable"
                    break
                time.sleep(0.1)
        finally:
            if process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            process.wait(timeout=5)
    temporary_bytes = _directory_bytes(directory)
    elapsed = time.monotonic() - started
    if reason is None and elapsed > limits.wall_seconds:
        reason = "wall_time_limit"
    if reason is None and temporary_bytes > limits.max_temporary_bytes:
        reason = "sampled_temporary_bytes_limit"
    if reason is None and process.returncode != 0:
        reason = "worker_failed"
    return {"status": "PASS" if reason is None else "FAIL", "stop_reason": reason,
            "worker_exit_code": process.returncode, "wall_seconds": elapsed,
            "sampled_peak_rss_bytes": peak, "temporary_file_bytes": temporary_bytes,
            "measurement_limits": "RSS and directory bytes sampled; transient peaks may exceed thresholds"}


def _synthetic_raw() -> bytes:
    paragraphs = [f"<p>Synthetic section {number}. " +
                  "Revenue capacity expenses and operations are described in this fictional example. " * 7 + "</p>"
                  for number in range(12)]
    return ("<html><body>" + "".join(paragraphs) + "</body></html>").encode("ascii")


def _worker(config_path: Path) -> None:
    config = json.loads(config_path.read_text())
    limits = ResourceLimits(**config["limits"])
    limits.validate()
    resource.setrlimit(resource.RLIMIT_CPU, (limits.cpu_seconds, limits.cpu_seconds))
    resource.setrlimit(resource.RLIMIT_FSIZE, (1_000_000, 1_000_000))
    from .hybrid import _fusion_module
    module = _fusion_module()
    started = time.monotonic()
    with module.no_network():
        encoder = module.LocalEncoder(Path(config["model"]), Path(config["artifacts"]),
                                      Path(config["requirements"]), passage_window_tokens=128)
        load_seconds = time.monotonic() - started
        from .catalog import identify_document, observe_document
        from .encoding import encode_draft_windows
        from .release import draft_release
        raw = _synthetic_raw()
        key = identify_document("1878848", "0001878848-26-000001", "synthetic.htm")
        observation = observe_document(key, raw, ticker="IREN", form="10-K", filing_date="2026-01-01",
                                       observed_at="2026-01-01T12:00:00Z")
        records = [(observation, raw)]
        planned = time.monotonic()
        draft = draft_release(records, encoder)
        plan_seconds = time.monotonic() - planned
        cache = config_path.parent / "cache"
        cache.mkdir(mode=0o700)
        cold_start = time.monotonic()
        cold = encode_draft_windows(draft, records, encoder, cache, max_new_windows=limits.max_windows,
                                    max_cache_bytes=limits.max_cache_bytes)
        cold_seconds = time.monotonic() - cold_start
        warm_start = time.monotonic()
        warm = encode_draft_windows(draft, records, encoder, cache, max_new_windows=0,
                                    max_cache_bytes=limits.max_cache_bytes)
        warm_seconds = time.monotonic() - warm_start
    usage = resource.getrusage(resource.RUSAGE_SELF)
    high_water_rss = int(usage.ru_maxrss) * (1 if sys.platform == "darwin" else 1024)
    report = {"encoder_identity": encoder.identity, "synthetic_source_sha256": hashlib.sha256(raw).hexdigest(),
              "synthetic_source_bytes": len(raw), "passages": draft["manifest"]["passage_count"],
              "windows": draft["manifest"]["window_count"], "encoder_load_seconds": load_seconds,
              "draft_plan_seconds": plan_seconds, "cold_encoding_seconds": cold_seconds,
              "warm_cache_seconds": warm_seconds, "encoded_windows": cold["encoded_windows"],
              "reused_windows": warm["reused_windows"], "warm_encoded_windows": warm["encoded_windows"],
              "cpu_seconds": usage.ru_utime + usage.ru_stime, "worker_high_water_rss_bytes": high_water_rss,
              "cache_bytes": _directory_bytes(cache)}
    (config_path.parent / "result.json").write_text(json.dumps(report, sort_keys=True, allow_nan=False))


def run_resource_check(python_executable: Path, model: Path, artifacts: Path, requirements: Path,
                        limits: ResourceLimits = ResourceLimits()) -> dict:
    """Measure a fresh local encoder on synthetic data; discard all vector files."""
    limits.validate()
    for path in (python_executable, artifacts, requirements):
        if not Path(path).is_file():
            raise ValueError("Required local interpreter or encoder metadata is missing")
    if not Path(model).is_dir():
        raise ValueError("Cached local model is missing")
    with tempfile.TemporaryDirectory(prefix="marketlens-resource-") as temporary:
        directory = Path(temporary)
        config = {"model": str(Path(model).resolve()), "artifacts": str(Path(artifacts).resolve()),
                  "requirements": str(Path(requirements).resolve()), "limits": asdict(limits)}
        config_path = directory / "config.json"
        config_path.write_text(json.dumps(config))
        # Keep the venv executable path: resolving its symlink loses its environment.
        command = [str(Path(python_executable).absolute()), "-m", "marketlens_ingest.resource_check",
                   "--worker", str(config_path)]
        result = supervise(command, directory, limits)
        report_path = directory / "result.json"
        if result["status"] == "PASS":
            try:
                if report_path.stat().st_size > 100_000:
                    raise ValueError("Oversized worker report")
                result["measurements"] = json.loads(report_path.read_text())
                measurements = result["measurements"]
                if (measurements["worker_high_water_rss_bytes"] > limits.max_rss_bytes
                        or measurements["warm_encoded_windows"] != 0
                        or measurements["reused_windows"] != measurements["windows"]):
                    result.update(status="FAIL", stop_reason="post_run_resource_or_reuse_check")
            except (OSError, ValueError, KeyError, TypeError):
                result.update(status="FAIL", stop_reason="invalid_worker_report")
        return {"schema": "marketlens-synthetic-resource-check-v1", **result, "limits": asdict(limits),
                "stage": "Stage 1 software rules and local resource measurement",
                "input": "fixed synthetic HTML only", "network": "disabled in Python worker",
                "provider_api_cost_usd": "0", "activation_permitted": False,
                "limitations": "Single synthetic sample; not filing-scale capacity or retrieval/answer quality"}


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "--worker":
        raise SystemExit("Use python -m marketlens_ingest resource-check")
    _worker(Path(sys.argv[2]))
