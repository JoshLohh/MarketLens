"""Synthetic draft hybrid evidence ranking; fake reader, no network."""

from copy import deepcopy
from pathlib import Path
import sys
import tempfile
import unittest

from marketlens_ingest.collection import prepare_collection
from marketlens_ingest.embeddings import store_cached_vectors
from marketlens_ingest.hybrid import DraftHybridIndex
from marketlens_ingest.release import draft_release
from test_ingestion_collection import schema_for
from test_ingestion_lexical import record
from test_ingestion_release import FakeEncoder


class DraftHybridTests(unittest.TestCase):
    def test_scoped_fusion_protects_keyword_evidence_and_returns_no_answer(self):
        records = [record("IREN", "1878848", "0001878848-25-000063", "revenue.htm",
                          b"<p>Revenue rose in this synthetic filing.</p>"),
                   record("IREN", "1878848", "0001878848-25-000064", "costs.htm",
                          b"<p>Operating expenses changed in this synthetic filing.</p>"),
                   record("ASTS", "1780312", "0000950170-25-031954", "asts.htm",
                          b"<p>Revenue rose in this other company filing.</p>")]
        encoder = FakeEncoder()
        draft = draft_release(records, encoder)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            vectors = [(window, ([0.0, 1.0] if window["version_id"] == records[0][0]["version_id"]
                                 else [1.0, 0.0]) + [0.0] * 382) for window in draft["windows"]]
            store_cached_vectors(root, vectors, max_cache_bytes=100_000)
            plan = prepare_collection(draft, records, encoder, root)

            class FakeReader:
                name = plan["collection_name"]
                description = plan["description"]

                def read_snapshot(reader_self):
                    return schema_for(plan), [{key: deepcopy(item[key]) for key in ("id", "properties", "vector")}
                                              for item in plan["objects"]]

                def search_candidates(reader_self, scope, query, *, expected_count):
                    selected = [item for item in plan["objects"] if item["properties"]["ticker"] == scope.ticker
                                and item["properties"]["versionId"] in scope.version_ids]
                    self.assertEqual(expected_count, len(selected))
                    rows = [{key: deepcopy(item[key]) for key in ("id", "properties", "vector")}
                            for item in selected]
                    for row in rows:
                        row["distance"] = 1.0 - sum(a * b for a, b in zip(query, row["vector"]))
                    return sorted(rows, key=lambda row: (row["distance"], row["id"]))

            index = DraftHybridIndex(draft, records, encoder, root, FakeReader())
            scope = index.scope("IREN")
            original_path = list(sys.path)
            result = index.search(scope, "revenue", [1.0] + [0.0] * 383)
            self.assertEqual(sys.path, original_path)
            self.assertFalse(result["answer_permitted"])
            self.assertEqual(result["packing_status"], "not_implemented")
            self.assertTrue(result["hits"][0]["lexical_protected"])
            self.assertIn("Revenue rose", result["hits"][0]["text"])
            self.assertTrue(all(hit["ticker"] == "IREN" for hit in result["hits"]))
            self.assertTrue(all(hit["version_id"] in scope.version_ids for hit in result["hits"]))
            with self.assertRaises(ValueError):
                index.search(scope, "revenue", [1.0] + [0.0] * 383, limit=2)
