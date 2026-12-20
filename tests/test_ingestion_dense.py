"""Synthetic local dense-reference search; no model or Weaviate request."""

from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

from marketlens_ingest.collection import prepare_collection
from marketlens_ingest.dense import DraftWeaviateIndex, draft_dense_search
from marketlens_ingest.embeddings import store_cached_vectors
from marketlens_ingest.lexical import DraftScope, resolve_draft_scope
from marketlens_ingest.release import draft_release
from test_ingestion_collection import schema_for
from test_ingestion_lexical import record
from test_ingestion_release import FakeEncoder


class DraftDenseTests(unittest.TestCase):
    def setUp(self):
        self.records = [record("IREN", "1878848", "0001878848-25-000063", "iren.htm",
                               b"<p>Synthetic IREN revenue information.</p>"),
                        record("ASTS", "1780312", "0000950170-25-031954", "asts.htm",
                               b"<p>Synthetic ASTS revenue information.</p>")]
        self.encoder = FakeEncoder()
        self.draft = draft_release(self.records, self.encoder)

    def test_dense_reference_filters_company_before_ranking_and_keeps_source(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            vectors = [(window, ([1.0, 0.0] if window["ticker"] == "IREN" else [0.0, 1.0]) + [0.0] * 382)
                       for window in self.draft["windows"]]
            store_cached_vectors(root, vectors, max_cache_bytes=100_000)
            plan = prepare_collection(self.draft, self.records, self.encoder, root)
            observed = [{key: item[key] for key in ("id", "properties", "vector")} for item in plan["objects"]]
            scope = resolve_draft_scope(self.draft, self.records, self.encoder, "IREN")
            result = draft_dense_search(self.draft, self.records, self.encoder, root, scope, schema_for(plan),
                                        observed, [0.0, 1.0] + [0.0] * 382)
            self.assertFalse(result["answer_permitted"])
            self.assertEqual(len(result["hits"]), 1)
            self.assertEqual(result["hits"][0]["source"]["ticker"], "IREN")
            self.assertEqual(result["hits"][0]["score"], 0.0)
            self.assertTrue(result["hits"][0]["source"]["sec_url"].endswith("/iren.htm"))

    def test_wrong_scope_and_changed_snapshot_fail(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store_cached_vectors(root, [(window, [1.0] + [0.0] * 383) for window in self.draft["windows"]],
                                 max_cache_bytes=100_000)
            plan = prepare_collection(self.draft, self.records, self.encoder, root)
            observed = [{key: item[key] for key in ("id", "properties", "vector")} for item in plan["objects"]]
            scope = resolve_draft_scope(self.draft, self.records, self.encoder, "IREN")
            wrong = DraftScope(scope.draft_sha256, "IREN", (self.records[1][0]["version_id"],), None)
            with self.assertRaises(ValueError):
                draft_dense_search(self.draft, self.records, self.encoder, root, wrong, schema_for(plan),
                                   observed, [1.0] + [0.0] * 383)
            changed = deepcopy(observed)
            changed[0]["vector"] = [0.0, 1.0] + [0.0] * 382
            with self.assertRaises(ValueError):
                draft_dense_search(self.draft, self.records, self.encoder, root, scope, schema_for(plan),
                                   changed, [1.0] + [0.0] * 383)

    def test_weaviate_index_checks_scope_vectors_and_distances(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            vectors = [(window, ([1.0, 0.0] if window["ticker"] == "IREN" else [0.0, 1.0]) + [0.0] * 382)
                       for window in self.draft["windows"]]
            store_cached_vectors(root, vectors, max_cache_bytes=100_000)
            plan = prepare_collection(self.draft, self.records, self.encoder, root)

            class FakeReader:
                name = plan["collection_name"]
                description = plan["description"]
                tamper = False

                def read_snapshot(reader_self):
                    observed = [{key: deepcopy(item[key]) for key in ("id", "properties", "vector")}
                                for item in plan["objects"]]
                    return schema_for(plan), observed

                def search_candidates(reader_self, scope, query, *, expected_count):
                    selected = [item for item in plan["objects"] if item["properties"]["ticker"] == scope.ticker
                                and item["properties"]["versionId"] in scope.version_ids]
                    self.assertEqual(expected_count, len(selected))
                    rows = [{key: deepcopy(item[key]) for key in ("id", "properties", "vector")} for item in selected]
                    for row in rows:
                        row["distance"] = 1.0 - sum(a * b for a, b in zip(query, row["vector"]))
                    if reader_self.tamper:
                        rows[0]["distance"] = 0.5
                    return rows

            reader = FakeReader()
            index = DraftWeaviateIndex(self.draft, self.records, self.encoder, root, reader)
            scope = index.scope("IREN")
            result = index.search(scope, [1.0] + [0.0] * 383)
            self.assertFalse(result["answer_permitted"])
            self.assertEqual(len(result["hits"]), 1)
            self.assertEqual(result["hits"][0]["source"]["ticker"], "IREN")
            self.assertEqual(result["hits"][0]["score"], 1.0)
            reader.tamper = True
            with self.assertRaises(ValueError):
                index.search(scope, [1.0] + [0.0] * 383)
