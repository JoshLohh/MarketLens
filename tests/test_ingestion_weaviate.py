"""Fake-only operational snapshot reads; no network or Weaviate mutation."""

from copy import deepcopy
import json
from pathlib import Path
import re
import tempfile
import unittest
from uuid import UUID

from marketlens_ingest.collection import INT_FIELDS, TEXT_FIELDS, prepare_collection
from marketlens_ingest.embeddings import store_cached_vectors
from marketlens_ingest.lexical import DraftScope
from marketlens_ingest.release import draft_release
from marketlens_ingest.weaviate import OperationalReader
from test_ingestion_collection import schema_for
from test_ingestion_release import FakeEncoder, observation


class FakeTransport:
    def __init__(self, plan):
        self.schema = schema_for(plan)
        self.name = plan["collection_name"]
        self.rows = [{**item["properties"], "_additional": {"id": item["id"], "vector": item["vector"]}}
                     for item in plan["objects"]]
        self.counts = [len(self.rows), len(self.rows)]
        self.paths = []
        self.queries = []

    def _request(self, path, *, data=None):
        self.paths.append(path)
        if path.startswith("/v1/schema/"):
            return deepcopy(self.schema)
        query = data["query"]
        self.queries.append(query)
        if "Aggregate" in query:
            return {"data": {"Aggregate": {self.name: [{"meta": {"count": self.counts.pop(0)}}]}}}
        if "nearVector" in query:
            offset = int(re.search(r"offset: ([0-9]+)", query).group(1))
            limit = int(re.search(r"limit: ([0-9]+)", query).group(1))
            return {"data": {"Get": {self.name: deepcopy(self.rows[offset:offset + limit])}}}
        match = re.search(r'after: ("[^"]+")', query)
        after = json.loads(match.group(1)) if match else None
        start = 0 if after is None else next((i + 1 for i, row in enumerate(self.rows)
                                              if row["_additional"]["id"] == after), len(self.rows))
        return {"data": {"Get": {self.name: deepcopy(self.rows[start:start + 128])}}}


class OperationalReaderTests(unittest.TestCase):
    def plan(self, root):
        raw = b"<p>Synthetic company filing text</p>"
        records = [(observation(raw), raw)]
        encoder = FakeEncoder()
        draft = draft_release(records, encoder)
        vector = [1.0] + [0.0] * 383
        store_cached_vectors(root, [(window, vector) for window in draft["windows"]], max_cache_bytes=100_000)
        return prepare_collection(draft, records, encoder, root)

    def test_reads_only_the_derived_collection_and_detects_complete_count(self):
        with tempfile.TemporaryDirectory() as directory:
            plan = self.plan(Path(directory))
            transport = FakeTransport(plan)
            reader = OperationalReader(plan["collection_sha256"], transport=transport)
            schema, records = reader.read_snapshot()
            self.assertEqual(schema["class"], plan["collection_name"])
            self.assertEqual(len(records), len(plan["objects"]))
            self.assertEqual(set(records[0]["properties"]), set(TEXT_FIELDS + INT_FIELDS))
            self.assertTrue(all("MarketLensPilotV1" not in path for path in transport.paths))

    def test_rejects_bad_identity_and_incomplete_or_changing_listing(self):
        with tempfile.TemporaryDirectory() as directory:
            plan = self.plan(Path(directory))
            transport = FakeTransport(plan)
            transport.schema["description"] = "marketlens-pilot:wrong"
            with self.assertRaises(ValueError):
                OperationalReader(plan["collection_sha256"], transport=transport).read_snapshot()
            transport = FakeTransport(plan)
            transport.counts = [2, 2]
            with self.assertRaises(ValueError):
                OperationalReader(plan["collection_sha256"], transport=transport).read_snapshot()
            transport = FakeTransport(plan)
            transport.counts = [1, 0]
            with self.assertRaises(ValueError):
                OperationalReader(plan["collection_sha256"], transport=transport).read_snapshot()
            transport = FakeTransport(plan)
            transport.rows[0]["_additional"]["id"] = None
            with self.assertRaises(ValueError):
                OperationalReader(plan["collection_sha256"], transport=transport).read_snapshot()
        with self.assertRaises(ValueError):
            OperationalReader("not-a-hash", transport=FakeTransport(plan))

    def test_reads_multiple_pages_with_a_cursor(self):
        with tempfile.TemporaryDirectory() as directory:
            plan = self.plan(Path(directory))
            transport = FakeTransport(plan)
            template = transport.rows[0]
            transport.rows = []
            for number in range(1, 130):
                row = deepcopy(template)
                row["_additional"]["id"] = str(UUID(int=number))
                transport.rows.append(row)
            transport.counts = [129, 129]
            _, records = OperationalReader(plan["collection_sha256"], transport=transport).read_snapshot()
            self.assertEqual(len(records), 129)
            self.assertEqual(len({item["id"] for item in records}), 129)
            self.assertTrue(any("after:" in query for query in transport.queries))

    def test_scoped_vector_candidates_page_without_writes(self):
        with tempfile.TemporaryDirectory() as directory:
            plan = self.plan(Path(directory))
            transport = FakeTransport(plan)
            template = transport.rows[0]
            transport.rows = []
            for number in range(1, 130):
                row = deepcopy(template)
                row["_additional"]["id"] = str(UUID(int=number))
                row["_additional"]["distance"] = 0.0
                transport.rows.append(row)
            version = template["versionId"]
            scope = DraftScope("a" * 64, "IREN", (version,), None)
            reader = OperationalReader(plan["collection_sha256"], transport=transport)
            result = reader.search_candidates(scope, [1.0] + [0.0] * 383, expected_count=129)
            self.assertEqual(len(result), 129)
            self.assertTrue(any("offset: 128" in query for query in transport.queries))
            self.assertTrue(all("IREN" in query and version in query for query in transport.queries))
            transport.rows[-1]["_additional"]["id"] = transport.rows[0]["_additional"]["id"]
            with self.assertRaises(ValueError):
                reader.search_candidates(scope, [1.0] + [0.0] * 383, expected_count=129)
