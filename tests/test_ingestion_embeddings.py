"""Offline window identity checks with a synthetic encoder."""

import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from marketlens_ingest.embeddings import (MODEL, REVISION, load_cached_vector, plan_windows,
                                         store_cached_vectors)
from marketlens_ingest.catalog import identify_document, observe_document


class FakeEncoder:
    passage_window_tokens = 128
    content_limit = 254
    identity = {"content_limit": 254, "policy": {"model": MODEL, "revision": REVISION, "device": "cpu",
                "dtype": "float32", "normalization": "L2", "passage_window_tokens": 128,
                "overlap_tokens": 64}, "artifact_manifest_sha256": "synthetic"}

    def tokens(self, text):
        return list(range(130)) if text == "long" else [1, 2, 3]


def passage(name, text):
    number = int(hashlib.sha256(name.encode()).hexdigest()[:6], 16) % 1_000_000
    key = identify_document("1878848", f"0001878848-25-{number:06d}", name.lower() + ".htm")
    observation = observe_document(key, text.encode(), ticker="IREN", form="10-K", filing_date="2025-08-28",
                                   observed_at="2026-11-03T10:00:00Z")
    version = observation["version_id"]
    extractor_hash = "c" * 64
    derivation = hashlib.sha256(f"{version}:html-blocks-v1:{extractor_hash}".encode("ascii")).hexdigest()
    source = "DOC-" + derivation.upper()
    return {"source_id": source, "chunk_id": source + ":00000", "version_id": version,
            "document_id": key["document_id"], "derivation_id": derivation, "ticker": "IREN",
            "cik": key["cik"], "accession": key["accession"], "filename": key["filename"],
            "raw_sha256": observation["raw_sha256"],
            "extractor_version": "html-blocks-v1", "extractor_file_sha256": extractor_hash,
            "block_start": 0, "block_end": 0,
            "text": text, "text_sha256": hashlib.sha256(text.encode()).hexdigest()}


class WindowPlanTests(unittest.TestCase):
    def test_windows_overlap_and_keep_identity_when_other_passages_are_added(self):
        first = passage("FIRST", "long")
        original = plan_windows([first], FakeEncoder())
        expanded = plan_windows([first, passage("SECOND", "short")], FakeEncoder())
        self.assertEqual([(item["start"], item["end"]) for item in original], [(0, 128), (64, 130)])
        self.assertEqual([item["window_id"] for item in original],
                         [item["window_id"] for item in expanded[:2]])

    def test_changed_text_identity_and_corruption_are_detected(self):
        old = passage("FIRST", "long")
        changed = passage("FIRST", "short")
        self.assertNotEqual(plan_windows([old], FakeEncoder())[0]["window_id"],
                            plan_windows([changed], FakeEncoder())[0]["window_id"])
        with self.assertRaises(ValueError):
            plan_windows([{**old, "text": "modified"}], FakeEncoder())
        with self.assertRaises(ValueError):
            plan_windows([old, old], FakeEncoder())
        with self.assertRaises(ValueError):
            plan_windows([{**old, "ticker": None}], FakeEncoder())
        with self.assertRaises(ValueError):
            plan_windows([{**old, "ticker": "NBIS"}], FakeEncoder())
        with self.assertRaises(ValueError):
            plan_windows([{**old, "chunk_id": old["source_id"] + ":bad"}], FakeEncoder())

    def test_rejects_wrong_encoder_policy(self):
        encoder = FakeEncoder()
        encoder.passage_window_tokens = 254
        with self.assertRaises(ValueError):
            plan_windows([passage("FIRST", "short")], encoder)

    def test_window_cap_is_enforced(self):
        class LongEncoder(FakeEncoder):
            def tokens(self, text):
                return list(range(320_129))
        with self.assertRaises(ValueError):
            plan_windows([passage("FIRST", "short")], LongEncoder())

    def test_cache_round_trip_reuse_and_corruption_fail_closed(self):
        window = plan_windows([passage("FIRST", "short")], FakeEncoder())[0]
        vector = [1.0] + [0.0] * 383
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertIsNone(load_cached_vector(root, window))
            self.assertEqual(store_cached_vectors(root, [(window, vector)], max_cache_bytes=100_000), 1)
            self.assertEqual(load_cached_vector(root, window), vector)
            self.assertEqual(store_cached_vectors(root, [(window, vector)], max_cache_bytes=100_000), 0)
            with self.assertRaises(ValueError):
                store_cached_vectors(root, [(window, [0.0, 1.0] + [0.0] * 382)], max_cache_bytes=100_000)
            (root / (window["window_id"] + ".json")).write_text("{}")
            with self.assertRaises(ValueError):
                load_cached_vector(root, window)

    def test_cache_rejects_invalid_vectors_and_disk_limit(self):
        window = plan_windows([passage("FIRST", "short")], FakeEncoder())[0]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self.assertRaises(ValueError):
                store_cached_vectors(root, [(window, [0.0] * 384)], max_cache_bytes=100_000)
            with self.assertRaises(ValueError):
                store_cached_vectors(root, [(window, [1.0] + [0.0] * 383)], max_cache_bytes=1)
            self.assertIsNone(load_cached_vector(root, window))

    def test_cache_rejects_pilot_location_and_symlinked_entry(self):
        window = plan_windows([passage("FIRST", "short")], FakeEncoder())[0]
        vector = [1.0] + [0.0] * 383
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fake_repo = root / "repo"
            pilot = fake_repo / "evaluation" / "filing_corpus" / "local"
            pilot.mkdir(parents=True)
            fake_module = fake_repo / "marketlens_ingest" / "embeddings.py"
            with patch("marketlens_ingest.embeddings.__file__", str(fake_module)):
                with self.assertRaises(ValueError):
                    store_cached_vectors(pilot, [(window, vector)], max_cache_bytes=100_000)
            self.assertEqual(list(pilot.iterdir()), [])
            cache = root / "cache"
            cache.mkdir()
            secret = root / "other-file"
            secret.write_text("unchanged")
            (cache / (window["window_id"] + ".json")).symlink_to(secret)
            with self.assertRaises(ValueError):
                load_cached_vector(cache, window)
            self.assertEqual(secret.read_text(), "unchanged")
            public = root / "public"
            public.mkdir(mode=0o755)
            public.chmod(0o755)
            with self.assertRaises(ValueError):
                store_cached_vectors(public, [(window, vector)], max_cache_bytes=100_000)

    def test_cache_recovers_with_retained_orphan_and_rejects_forged_company(self):
        window = plan_windows([passage("FIRST", "short")], FakeEncoder())[0]
        vector = [1.0] + [0.0] * 383
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            orphan = root / ".window-abcdefgh"
            orphan.write_bytes(b"interrupted write")
            self.assertEqual(store_cached_vectors(root, [(window, vector)], max_cache_bytes=100_000), 1)
            self.assertTrue(orphan.exists())
            forged = {**window, "ticker": "NBIS"}
            description = {key: value for key, value in forged.items() if key not in {"window_id", "token_ids"}}
            canonical = json.dumps(description, sort_keys=True, separators=(",", ":"),
                                   ensure_ascii=True, allow_nan=False).encode("ascii")
            forged["window_id"] = hashlib.sha256(canonical).hexdigest()
            with self.assertRaises(ValueError):
                store_cached_vectors(root, [(forged, vector)], max_cache_bytes=100_000)

    def test_cache_rejects_boolean_substituted_for_integer_metadata(self):
        window = plan_windows([passage("FIRST", "short")], FakeEncoder())[0]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store_cached_vectors(root, [(window, [1.0] + [0.0] * 383)], max_cache_bytes=100_000)
            path = root / (window["window_id"] + ".json")
            entry = json.loads(path.read_text())
            entry["description"]["start"] = False
            path.write_text(json.dumps(entry, sort_keys=True, separators=(",", ":"),
                                       ensure_ascii=True, allow_nan=False))
            with self.assertRaises(ValueError):
                load_cached_vector(root, window)


if __name__ == "__main__":
    unittest.main()
