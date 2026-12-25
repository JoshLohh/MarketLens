"""Supervised opt-in offline filing checkpoint. No transport or answer branch.

Original inputs are read with pinned, bounded, non-following file descriptors.
Only immutable copies enter the worker. Model loading and all filing processing
are offline; the existing supervisor's RSS/disk thresholds remain sampled.
"""

from __future__ import annotations

from dataclasses import asdict
import math
import os
from pathlib import Path
import resource
import stat
import sys
import tempfile
import time

from . import filing_checkpoint as core
from .embeddings import _canonical
from .lifecycle import _safe_directory
from .query_smoke import SMOKE_LIMITS
from .resource_check import ResourceLimits, supervise


def _file_state(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns,
            info.st_ctime_ns, info.st_mode, info.st_nlink)


def read_input(path, limit):
    """Read one single-link regular file without following any path component."""
    raw = os.fspath(path)
    if (not isinstance(raw, str) or not raw or "\0" in raw or raw.startswith("//")
            or any(p in (".", "..") for p in raw.split("/"))):
        raise ValueError("Use an input path without dot or parent components")
    absolute = Path(raw) if raw.startswith("/") else Path.cwd() / raw
    pilot = (Path(__file__).resolve().parent.parent / "evaluation" / "filing_corpus" / "local").resolve()
    if absolute == pilot or absolute.is_relative_to(pilot):
        raise ValueError("Checkpoint inputs must be separate from the fixed pilot")
    info = pilot.stat() if pilot.exists() else None
    pilot_key = (info.st_dev, info.st_ino) if info else None
    descriptor = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for component in absolute.parts[1:-1]:
            child = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
            info = os.fstat(descriptor)
            if (info.st_dev, info.st_ino) == pilot_key:
                raise ValueError("Pilot directory alias is forbidden")
        file_fd = os.open(absolute.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=descriptor)
        try:
            before = os.fstat(file_fd)
            if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or not 0 < before.st_size <= limit:
                raise ValueError("Expected a bounded single-link regular input file")
            with os.fdopen(file_fd, "rb", closefd=False) as handle:
                payload = handle.read(limit + 1)
            after = os.fstat(file_fd)
            if len(payload) != before.st_size or _file_state(before) != _file_state(after):
                raise ValueError("Checkpoint input changed during reading")
            return payload, _file_state(after)
        finally:
            os.close(file_fd)
    finally:
        os.close(descriptor)


def _encoder_pins(artifacts, requirements):
    if not artifacts.is_file() or not requirements.is_file() or artifacts.stat().st_size > 1_000_000 or requirements.stat().st_size > 16_000:
        raise ValueError("Missing or oversized cached encoder metadata")
    return {"artifact_manifest_sha256": core.digest(artifacts.read_bytes()),
            "requirements_sha256": core.digest(requirements.read_bytes()),
            "runtime": dict(line.split("==") for line in requirements.read_text().splitlines()
                            if line and not line.startswith("#"))}


def _code_hashes():
    """Bind the runner and reused retrieval implementation, including local edits."""
    root = Path(__file__).resolve().parent.parent
    files = list((root / "marketlens_ingest").glob("*.py"))
    files += [root / "evaluation" / "filing_corpus" / name for name in
              ("corpus.py", "qa_baseline.py", "hybrid_retrieval.py", "qa_contract.py")]
    return {str(path.relative_to(root)): core.digest(path.read_bytes()) for path in sorted(files)}


def _worker(config_path):
    """Apply OS caps and keep model loading plus the whole checkpoint offline."""
    config = core.json_object(read_input(config_path, 16_000)[0])
    mode = config["mode"]
    if mode not in ("preflight", "retrieval"):
        raise ValueError("Invalid checkpoint mode")
    limits = ResourceLimits(**config["limits"])
    core.check_filing_limits(limits, mode)
    resource.setrlimit(resource.RLIMIT_CPU, (limits.cpu_seconds, limits.cpu_seconds))
    resource.setrlimit(resource.RLIMIT_FSIZE, (1_000_000, 1_000_000))
    directory = config_path.parent
    with _safe_directory(directory):
        names = ("filing", "metadata", "selection") + (("questions",) if mode == "retrieval" else ())
        inputs = {name: read_input(directory / (name + ".input"), core.INPUT_LIMITS[name])[0] for name in names}
        if config["input_sha256"] != {k: core.digest(v) for k, v in inputs.items()}:
            raise ValueError("Private input snapshot changed")
        from .hybrid import _fusion_module
        module = _fusion_module()
        with module.no_network():
            started = time.monotonic()
            encoder = module.LocalEncoder(Path(config["model"]), Path(config["artifacts"]),
                                          Path(config["requirements"]), passage_window_tokens=128)
            load_seconds = time.monotonic() - started
            threads = [encoder.torch.get_num_threads(), encoder.torch.get_num_interop_threads()]
            if threads != [1, 1] or any(type(n) is not int for n in threads):
                raise ValueError("Checkpoint requires one Torch and inter-op thread")
            report = core.checkpoint(inputs, encoder, directory, mode, limits)
        usage = resource.getrusage(resource.RUSAGE_SELF)
        report["resources"] = {"encoder_load_seconds": load_seconds, "torch_threads": threads,
                               "cpu_seconds": usage.ru_utime + usage.ru_stime,
                               "worker_high_water_rss_bytes": int(usage.ru_maxrss) * (1 if sys.platform == "darwin" else 1024)}
        with (directory / "result.json").open("xb") as handle:
            handle.write(_canonical(report))


def _validate_resources(report, limits):
    usage = report["resources"]
    for key, cap in (("encoder_load_seconds", limits.wall_seconds), ("cpu_seconds", limits.cpu_seconds)):
        value = usage[key]
        if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= cap:
            raise ValueError("Invalid checkpoint resource measurement")
    if (type(usage["worker_high_water_rss_bytes"]) is not int
            or not 0 < usage["worker_high_water_rss_bytes"] <= limits.max_rss_bytes
            or usage["torch_threads"] != [1, 1] or any(type(n) is not int for n in usage["torch_threads"])):
        raise ValueError("Checkpoint memory/thread measurement mismatch")


def run_filing_checkpoint(mode, python_executable, model, artifacts, requirements, filing, metadata, selection,
                          *, questions=None, limits=SMOKE_LIMITS):
    """Read bounded originals, supervise private copies, validate results and cleanup."""
    core.check_filing_limits(limits, mode)
    if mode not in ("preflight", "retrieval") or (mode == "retrieval") != (questions is not None):
        raise ValueError("Preflight takes no questions; retrieval requires reviewed questions")
    python_executable, model, artifacts, requirements = map(Path, (python_executable, model, artifacts, requirements))
    if not python_executable.is_file() or not model.is_dir():
        raise ValueError("Cached model or interpreter is missing")
    pins = _encoder_pins(artifacts, requirements)
    paths = {"filing": filing, "metadata": metadata, "selection": selection}
    if questions is not None:
        paths["questions"] = questions
    snapshots = {name: read_input(path, core.INPUT_LIMITS[name]) for name, path in paths.items()}
    inputs = {k: value[0] for k, value in snapshots.items()}
    # Source/schema/hash checks happen again in the worker before derivation.
    core.expected_source(inputs)
    code_hashes = _code_hashes()
    directory = None
    result = {"status": "FAIL", "stop_reason": "checkpoint_io_or_cleanup_failed"}
    originals_unchanged = False
    try:
        with tempfile.TemporaryDirectory(prefix="marketlens-filing-check-") as temporary:
            directory = Path(temporary).resolve()
            for name, payload in inputs.items():
                with (directory / (name + ".input")).open("xb") as handle:
                    handle.write(payload)
            config = {"mode": mode, "limits": asdict(limits), "model": str(model.resolve()),
                      "artifacts": str(artifacts.resolve()), "requirements": str(requirements.resolve()),
                      "input_sha256": {k: core.digest(v) for k, v in inputs.items()}}
            config_path = directory / "config.json"
            with config_path.open("xb") as handle:
                handle.write(_canonical(config))
            command = [str(python_executable.absolute()), "-m", "marketlens_ingest.filing_check_run", "--worker", str(config_path)]
            result = supervise(command, directory, limits)
            if result["status"] == "PASS":
                try:
                    report = core.json_object(read_input(directory / "result.json", 256_000)[0])
                    _validate_resources(report, limits)
                    core.validate_report(report, inputs, mode, limits, pins)
                    result.update(measurements=report, status=report["status"], stop_reason=report["stop_reason"])
                except (OSError, ValueError, KeyError, TypeError, RecursionError):
                    result.update(status="FAIL", stop_reason="invalid_checkpoint_report")
            originals_unchanged = all(read_input(path, core.INPUT_LIMITS[name]) == snapshots[name] for name, path in paths.items())
            if not originals_unchanged or _code_hashes() != code_hashes or _encoder_pins(artifacts, requirements) != pins:
                result.update(status="FAIL", stop_reason="checkpoint_original_or_code_changed")
    except (OSError, ValueError):
        result.update(status="FAIL", stop_reason="checkpoint_io_or_cleanup_failed")
    removed = directory is not None and not directory.exists()
    if not removed:
        result.update(status="FAIL", stop_reason="temporary_cleanup_failed")
    return {"schema": "marketlens-supervised-filing-checkpoint-v1", **result,
            "stage": "Stage 1 preflight/resource planning" if mode == "preflight" else "Stage 2 retrieval evidence; manual review required",
            "limits": asdict(limits), "code_sha256": code_hashes, "input_sha256": {k: core.digest(v) for k, v in inputs.items()},
            "temporary_files_removed": removed, "originals_unchanged": originals_unchanged,
            "answer_permitted": False, "retrieval_quality_status": "not_established", "provider_api_cost_usd": "0",
            "limitations": "Caller review is not source authentication. Captured rankings trust the worker. Python guard is not OS network isolation. RSS/temp thresholds sampled; logical file sizes exclude allocation overhead; final bytes are not peak. No CPU/time prediction from the size plan."}


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "--worker":
        raise SystemExit("Use python -m marketlens_ingest filing-preflight or filing-retrieval-check")
    _worker(Path(sys.argv[2]))
