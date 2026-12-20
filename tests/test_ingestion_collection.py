"""Synthetic operational collection planning; no Weaviate requests."""

from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

from marketlens_ingest.collection import (INT_FIELDS, TEXT_FIELDS, collection_write_plan, missing_collection_windows,
                                         prepare_collection, verify_collection_snapshot)
from marketlens_ingest.embeddings import store_cached_vectors
from marketlens_ingest.release import draft_release
from test_ingestion_release import FakeEncoder, observation


def schema_for(plan):
    properties = ([{"name": name, "dataType": ["text"], "tokenization": "field"} for name in TEXT_FIELDS] +
                  [{"name": name, "dataType": ["int"]} for name in INT_FIELDS])
    return {"class": plan["collection_name"], "description": plan["description"], "vectorizer": "none",
            "vectorIndexType": "flat", "vectorIndexConfig": {"distance": "cosine"}, "properties": properties}


class CollectionPlanTests(unittest.TestCase):
    def setUp(self):
        self.raw = b"<p>Synthetic company filing text</p>"
        self.records = [(observation(self.raw), self.raw)]
        self.encoder = FakeEncoder()
        self.draft = draft_release(self.records, self.encoder)

    def prepared(self, root):
        vector = [1.0] + [0.0] * 383
        store_cached_vectors(root, [(window, vector) for window in self.draft["windows"]], max_cache_bytes=100_000)
        return prepare_collection(self.draft, self.records, self.encoder, root)

    def test_plan_is_separate_and_snapshot_matches(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            plan = self.prepared(root)
            self.assertTrue(plan["collection_name"].startswith("MarketLensOp"))
            self.assertNotEqual(plan["collection_name"], "MarketLensPilotV1")
            self.assertFalse(plan["activation_permitted"])
            costs = collection_write_plan(self.draft, self.records, self.encoder, root)
            self.assertEqual(costs["raw_float32_vector_bytes"], len(plan["objects"]) * 384 * 4)
            self.assertEqual(costs["authorization"], "not granted")
            self.assertFalse(costs["writes_available"])
            observed = [{key: item[key] for key in ("id", "properties", "vector")} for item in plan["objects"]]
            verify_collection_snapshot(self.draft, self.records, self.encoder, root, schema_for(plan), observed)

    def test_missing_vectors_and_tampered_or_duplicate_windows_fail(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self.assertRaises(ValueError):
                prepare_collection(self.draft, self.records, self.encoder, root)
            plan = self.prepared(root)
            observed = [{key: item[key] for key in ("id", "properties", "vector")} for item in plan["objects"]]
            self.assertEqual(missing_collection_windows(self.draft, self.records, self.encoder, root,
                                                        schema_for(plan), []), [plan["objects"][0]["id"]])
            for mutated in ([], observed + observed, [{**observed[0], "vector": [0.0, 1.0] + [0.0] * 382}]):
                with self.subTest(mutated=mutated), self.assertRaises(ValueError):
                    verify_collection_snapshot(self.draft, self.records, self.encoder, root, schema_for(plan), mutated)
            changed = deepcopy(observed)
            changed[0]["properties"]["start"] = False
            with self.assertRaises(ValueError):
                verify_collection_snapshot(self.draft, self.records, self.encoder, root, schema_for(plan), changed)

    def test_schema_identity_and_source_metadata_conflicts_fail(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            plan = self.prepared(root)
            schema = schema_for(plan)
            schema["description"] = "marketlens-pilot:other"
            with self.assertRaises(ValueError):
                verify_collection_snapshot(self.draft, self.records, self.encoder, root, schema, [])
            schema = schema_for(plan)
            schema["vectorIndexConfig"]["sq"] = {"enabled": 0}
            with self.assertRaises(ValueError):
                verify_collection_snapshot(self.draft, self.records, self.encoder, root, schema, [])
            changed = observation(self.raw, observed_at="2026-11-04T10:00:00Z", report_date="2025-06-30")
            conflict_records = self.records + [(changed, self.raw)]
            conflict = draft_release(conflict_records, self.encoder)
            with self.assertRaises(ValueError):
                prepare_collection(conflict, conflict_records, self.encoder, root)


if __name__ == "__main__":
    unittest.main()
