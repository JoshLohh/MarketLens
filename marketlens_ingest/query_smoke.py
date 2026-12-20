"""Opt-in Stage 1 cached-encoder compatibility check, using fictional input only.

Reuses the resource supervisor, not the pilot corpus or its vector cache. RSS
and directory-size checks are sampled thresholds, not hard memory/disk quotas.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict
import hashlib
import json
import math
from pathlib import Path
import resource
import struct
import sys
import tempfile
import time

from .collection import INT_FIELDS, TEXT_FIELDS, prepare_collection
from .embeddings import MODEL, REVISION, _canonical, _vector_bytes
from .resource_check import ResourceLimits, _directory_bytes, _synthetic_raw, supervise


SMOKE_LIMITS = ResourceLimits(max_windows=16)
QUESTIONS = ("What is described about synthetic revenue?",
             "What does this fictional report say about operations?",
             "What does the synthetic example say about capacity—if anything?")
REJECTIONS = ("empty_question", "question_byte_limit", "question_token_limit",
              "company_scope", "evidence_budget")


def _check_limits(limits):
    """Allow tighter limits, refusing to exceed any approved smoke-check cap."""
    limits.validate()
    if any(value > asdict(SMOKE_LIMITS)[key] for key, value in asdict(limits).items()):
        raise ValueError("Query smoke limits exceed the approved maximums")


class _CountedEncoder:
    """Delegate to the same loaded encoder while counting its public calls."""

    def __init__(self, encoder):
        self.encoder = encoder
        self.query_calls = 0
        self.window_calls = 0

    def __getattr__(self, name):
        return getattr(self.encoder, name)

    def encode_ids(self, windows):
        self.window_calls += 1
        return self.encoder.encode_ids(windows)

    def encode_query(self, question):
        self.query_calls += 1
        return self.encoder.encode_query(question)


def _fingerprint(*directories):
    """Retain bytes and modification times for temporary source/cache inputs."""
    return {(index, str(path.relative_to(root))):
            (hashlib.sha256(path.read_bytes()).hexdigest(), path.stat().st_mtime_ns)
            for index, root in enumerate(directories) for path in root.rglob("*") if path.is_file()}


def _exercise(encoder, directory, limits):
    """Build one fictional release and compare three direct/adapter query pairs."""
    from .catalog import identify_document, observe_document
    from .encoding import encode_draft_windows
    from .lifecycle import publish_release, select_release
    from .release import draft_release
    from .retrieval import SelectedReleaseHybridSearch
    from .staging import stage_draft

    encoder = _CountedEncoder(encoder)
    library, cache = directory / "library", directory / "cache"
    library.mkdir(mode=0o700)
    cache.mkdir(mode=0o700)
    raw = _synthetic_raw()
    key = identify_document("1878848", "0001878848-26-000001", "synthetic.htm")
    observation = observe_document(key, raw, ticker="IREN", form="10-K", filing_date="2026-01-01",
                                   observed_at="2026-01-01T12:00:00Z")
    records = [(observation, raw)]
    draft = draft_release(records, encoder)
    started = time.monotonic()
    cold = encode_draft_windows(draft, records, encoder, cache, max_new_windows=limits.max_windows,
                                max_cache_bytes=limits.max_cache_bytes)
    cold_seconds = time.monotonic() - started
    started = time.monotonic()
    warm = encode_draft_windows(draft, records, encoder, cache, max_new_windows=0,
                                max_cache_bytes=limits.max_cache_bytes)
    warm_seconds = time.monotonic() - started
    draft_id = stage_draft(library, records, encoder, max_draft_bytes=1_000_000)
    plan = prepare_collection(draft, records, encoder, cache)
    schema = {"class": plan["collection_name"], "description": plan["description"],
              "vectorizer": "none", "vectorIndexType": "flat", "vectorIndexConfig": {"distance": "cosine"},
              "properties": [{"name": name, "dataType": ["text"], "tokenization": "field"}
                             for name in TEXT_FIELDS] + [{"name": name, "dataType": ["int"]} for name in INT_FIELDS]}
    observed = [{k: deepcopy(obj[k]) for k in ("id", "properties", "vector")} for obj in plan["objects"]]
    args = (records, encoder, cache, schema, observed)
    release_id = publish_release(library, draft_id, *args, max_draft_bytes=1_000_000)
    select_release(library, release_id, *args, max_draft_bytes=1_000_000)
    session = SelectedReleaseHybridSearch(library, *args, max_draft_bytes=1_000_000)
    before = _fingerprint(library, cache)
    window_calls = encoder.window_calls
    results = []
    for question in QUESTIONS:
        started = time.monotonic()
        vector = struct.unpack("<384f", _vector_bytes(encoder.encode_query(question)))
        direct_seconds = time.monotonic() - started
        query = {"question_sha256": hashlib.sha256(question.encode("utf-8")).hexdigest(),
                 "encoder_sha256": hashlib.sha256(_canonical(encoder.identity)).hexdigest(), "vector": vector}
        started = time.monotonic()
        manual = session.search("IREN", question, query, limit=3)
        manual_seconds = time.monotonic() - started
        calls = encoder.query_calls
        started = time.monotonic()
        automatic = session.search_with_local_query("IREN", question, limit=3)
        adapter_seconds = time.monotonic() - started
        if (_canonical(manual) != _canonical(automatic) or encoder.query_calls != calls + 1
                or automatic["answer_permitted"] is not False
                or automatic["evidence"]["answer_permitted"] is not False
                or automatic["scope"]["version_ids"] != [observation["version_id"]]
                or not automatic["evidence"]["passages"]):
            raise ValueError("Automatic/manual evidence compatibility failed")
        results.append({**automatic["query"], "evidence_sha256": automatic["evidence_sha256"],
                        "evidence_bytes": len(_canonical(automatic)),
                        "passages": len(automatic["evidence"]["passages"]),
                        "direct_encoding_seconds": direct_seconds, "manual_search_seconds": manual_seconds,
                        "adapter_search_seconds": adapter_seconds, "parity": True,
                        "answer_permitted": False})
    too_many_tokens = " a" * (encoder.content_limit + 1)
    if len(too_many_tokens.encode("utf-8")) > 2_000 or len(encoder.tokens(too_many_tokens)) <= encoder.content_limit:
        raise ValueError("Synthetic token-limit counterexample is not valid")
    bad_requests = [("IREN", "", {}), ("IREN", "q" * 2_001, {}), ("IREN", too_many_tokens, {}),
                    ("ASTS", QUESTIONS[0], {}), ("IREN", QUESTIONS[0], {"max_bytes": 1})]
    for ticker, question, options in bad_requests:
        calls = encoder.query_calls
        try:
            session.search_with_local_query(ticker, question, **options)
        except ValueError:
            pass
        else:
            raise ValueError("Invalid request was accepted")
        if encoder.query_calls != calls:
            raise ValueError("Invalid request reached query inference")
    if (before != _fingerprint(library, cache) or encoder.query_calls != 6
            or encoder.window_calls != window_calls):
        raise ValueError("Query calls changed source/cache inputs or encoded extra windows")
    return {"encoder_identity": encoder.identity, "synthetic_source_sha256": hashlib.sha256(raw).hexdigest(),
            "synthetic_source_bytes": len(raw), "passages": draft["manifest"]["passage_count"],
            "windows": len(draft["windows"]), "encoded_windows": cold["encoded_windows"],
            "reused_windows": warm["reused_windows"], "warm_encoded_windows": warm["encoded_windows"],
            "cold_encoding_seconds": cold_seconds, "warm_cache_seconds": warm_seconds,
            "release_sha256": release_id, "collection_sha256": plan["collection_sha256"],
            "query_calls": encoder.query_calls, "window_calls_before_queries": window_calls,
            "window_calls_after_queries": encoder.window_calls, "queries": results,
            "rejected_requests": list(REJECTIONS), "inputs_unchanged": True,
            "cache_bytes": _directory_bytes(cache), "answer_permitted": False}


def _worker(config_path):
    """Apply OS limits; load the pinned model and keep the full exercise offline."""
    config = json.loads(config_path.read_text())
    limits = ResourceLimits(**config["limits"])
    _check_limits(limits)
    resource.setrlimit(resource.RLIMIT_CPU, (limits.cpu_seconds, limits.cpu_seconds))
    resource.setrlimit(resource.RLIMIT_FSIZE, (1_000_000, 1_000_000))
    from .hybrid import _fusion_module
    module = _fusion_module()
    with module.no_network():
        started = time.monotonic()
        encoder = module.LocalEncoder(Path(config["model"]), Path(config["artifacts"]),
                                      Path(config["requirements"]), passage_window_tokens=128)
        load_seconds = time.monotonic() - started
        threads = encoder.torch.get_num_threads(), encoder.torch.get_num_interop_threads()
        if threads != (1, 1):
            raise ValueError("Synthetic smoke check requires one Torch thread")
        report = _exercise(encoder, config_path.parent, limits)
    usage = resource.getrusage(resource.RUSAGE_SELF)
    report.update(encoder_load_seconds=load_seconds, torch_threads=list(threads),
                  cpu_seconds=usage.ru_utime + usage.ru_stime,
                  worker_high_water_rss_bytes=int(usage.ru_maxrss) * (1 if sys.platform == "darwin" else 1024))
    (config_path.parent / "result.json").write_text(json.dumps(report, sort_keys=True, allow_nan=False))


def _validate_report(report, limits, artifacts, requirements):
    """Refuse incomplete, malformed or inconsistent worker success claims."""
    if not isinstance(report, dict):
        raise ValueError("Invalid smoke report")
    integers = {"synthetic_source_bytes": (len(_synthetic_raw()), len(_synthetic_raw())),
                "passages": (1, 16), "windows": (1, limits.max_windows), "query_calls": (6, 6),
                "window_calls_before_queries": (1, 1), "window_calls_after_queries": (1, 1),
                "warm_encoded_windows": (0, 0), "cache_bytes": (1, limits.max_cache_bytes),
                "worker_high_water_rss_bytes": (1, limits.max_rss_bytes)}
    for key, (low, high) in integers.items():
        if type(report.get(key)) is not int or not low <= report[key] <= high:
            raise ValueError("Invalid smoke report counter: " + key)
    for key in ("encoded_windows", "reused_windows"):
        if type(report.get(key)) is not int or report[key] != report["windows"]:
            raise ValueError("Inconsistent smoke window counters")
    for key, cap in (("cpu_seconds", limits.cpu_seconds), ("encoder_load_seconds", limits.wall_seconds),
                     ("cold_encoding_seconds", limits.wall_seconds), ("warm_cache_seconds", limits.wall_seconds)):
        value = report.get(key)
        if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= cap:
            raise ValueError("Invalid smoke measurement: " + key)
    identity = report.get("encoder_identity")
    policy = identity.get("policy") if isinstance(identity, dict) else None
    if (not isinstance(policy, dict) or any(policy.get(k) != v for k, v in
            {"model": MODEL, "revision": REVISION, "device": "cpu", "dtype": "float32",
             "normalization": "L2", "passage_window_tokens": 128, "overlap_tokens": 64}.items())
            or identity.get("artifact_manifest_sha256") != hashlib.sha256(artifacts.read_bytes()).hexdigest()
            or identity.get("requirements_sha256") != hashlib.sha256(requirements.read_bytes()).hexdigest()
            or identity.get("runtime") != dict(line.split("==") for line in requirements.read_text().splitlines()
                                               if line and not line.startswith("#"))
            or type(identity.get("content_limit")) is not int or identity["content_limit"] < 128
            or report.get("torch_threads") != [1, 1]
            or any(type(n) is not int for n in report["torch_threads"])
            or report.get("synthetic_source_sha256") != hashlib.sha256(_synthetic_raw()).hexdigest()
            or report.get("inputs_unchanged") is not True or report.get("answer_permitted") is not False
            or report.get("rejected_requests") != list(REJECTIONS)):
        raise ValueError("Invalid smoke identity, permission or checks")
    for key in ("release_sha256", "collection_sha256"):
        _check_hash(report.get(key))
    queries = report.get("queries")
    if not isinstance(queries, list) or len(queries) != len(QUESTIONS):
        raise ValueError("Incomplete query results")
    for question, result in zip(QUESTIONS, queries):
        if (not isinstance(result, dict) or result.get("parity") is not True
                or result.get("answer_permitted") is not False
                or result.get("question_sha256") != hashlib.sha256(question.encode("utf-8")).hexdigest()
                or result.get("encoder_sha256") != hashlib.sha256(_canonical(identity)).hexdigest()
                or type(result.get("passages")) is not int or not 1 <= result["passages"] <= 3
                or type(result.get("evidence_bytes")) is not int or not 1 <= result["evidence_bytes"] <= 16_000):
            raise ValueError("Invalid query compatibility result")
        for key in ("vector_sha256", "evidence_sha256"):
            _check_hash(result.get(key))
        for key in ("direct_encoding_seconds", "manual_search_seconds", "adapter_search_seconds"):
            value = result.get(key)
            if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= limits.wall_seconds:
                raise ValueError("Invalid query timing")


def _check_hash(value):
    if type(value) is not str or len(value) != 64 or any(c not in "0123456789abcdef" for c in value):
        raise ValueError("Invalid smoke identity hash")


def run_query_smoke(python_executable, model, artifacts, requirements, limits=SMOKE_LIMITS):
    """Supervise one bounded worker and verify both its report and temp cleanup."""
    _check_limits(limits)
    python_executable, model, artifacts, requirements = map(Path, (python_executable, model, artifacts, requirements))
    if (not all(p.is_file() for p in (python_executable, artifacts, requirements)) or not model.is_dir()):
        raise ValueError("Required cached encoder or local interpreter metadata is missing")
    directory = None
    result = {"status": "FAIL", "stop_reason": "smoke_io_or_cleanup_failed"}
    try:
        with tempfile.TemporaryDirectory(prefix="marketlens-query-smoke-") as temporary:
            directory = Path(temporary).resolve()
            config_path = directory / "config.json"
            config_path.write_text(json.dumps({"model": str(model.resolve()), "artifacts": str(artifacts.resolve()),
                                               "requirements": str(requirements.resolve()), "limits": asdict(limits)}))
            command = [str(python_executable.absolute()), "-m", "marketlens_ingest.query_smoke", "--worker", str(config_path)]
            result = supervise(command, directory, limits)
            if result["status"] == "PASS":
                try:
                    report_path = directory / "result.json"
                    if report_path.stat().st_size > 100_000:
                        raise ValueError("Oversized smoke report")
                    report = json.loads(report_path.read_text())
                    _validate_report(report, limits, artifacts, requirements)
                    result["measurements"] = report
                except (OSError, ValueError, KeyError, TypeError, RecursionError):
                    result.update(status="FAIL", stop_reason="invalid_query_smoke_report")
    except OSError:
        result.update(status="FAIL", stop_reason="smoke_io_or_cleanup_failed")
    removed = directory is not None and not directory.exists()
    if not removed:
        result.update(status="FAIL", stop_reason="temporary_cleanup_failed")
    return {"schema": "marketlens-synthetic-query-smoke-v1", **result, "limits": asdict(limits),
            "stage": "Stage 1 software rules and local resource measurement",
            "input": "fixed fictional HTML and three fixed synthetic questions", "answer_permitted": False,
            "network": "Python no_network guard and offline model settings; not an OS network sandbox",
            "provider_api_cost_usd": "0", "temporary_files_removed": removed,
            "measurement_sources": {"cpu": "OS RLIMIT_CPU and worker getrusage",
                                    "per_file_bytes": "OS RLIMIT_FSIZE: 1000000 bytes",
                                    "wall": "supervisor monotonic deadline",
                                    "rss": "supervisor ps samples and worker getrusage high-water",
                                    "temporary_file_bytes": "final directory bytes; live threshold sampled; peak not retained"},
            "limitations": "Single synthetic compatibility sample; not retrieval quality, filing-scale capacity or answer readiness"}


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "--worker":
        raise SystemExit("Use python -m marketlens_ingest query-smoke-check")
    _worker(Path(sys.argv[2]))
