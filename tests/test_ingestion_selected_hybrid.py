"""Stage 1 offline selected-release hybrid rules; synthetic vectors and sources."""

from copy import deepcopy
import hashlib
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch

from marketlens_ingest import retrieval
from marketlens_ingest.collection import prepare_collection
from marketlens_ingest.dense import _rank_verified_windows, draft_dense_search
from marketlens_ingest.embeddings import _canonical, store_cached_vectors
from marketlens_ingest.lexical import resolve_draft_scope
from marketlens_ingest.lifecycle import publish_release, rollback_release, select_release
from marketlens_ingest.release import draft_release
from marketlens_ingest.retrieval import SelectedReleaseHybridSearch, SelectedReleaseKeywordSearch
from marketlens_ingest.staging import stage_draft
from test_ingestion_collection import schema_for
from test_ingestion_lexical import record
from test_ingestion_release import FakeEncoder


X = [1.0] + [0.0] * 383
Y = [0.0, 1.0] + [0.0] * 382


class SelectedReleaseHybridTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.root, self.cache = self.base / "library", self.base / "cache"
        self.root.mkdir(mode=0o700)
        self.cache.mkdir(mode=0o700)
        self.encoder = FakeEncoder()
        raw = ("<p>Revenue alpha rose. " + "filler " * 75 + "</p><p>Revenue beta rose. " +
               "filler " * 75 + "</p>").encode()
        self.sources = [record("IREN", "1878848", "0001878848-25-000063", "revenue.htm", raw),
                        record("IREN", "1878848", "0001878848-25-000064", "operations.htm",
                               b"<p>Synthetic operations expanded.</p>"),
                        record("ASTS", "1780312", "0000950170-25-031954", "asts.htm",
                               b"<p>Revenue rose for another synthetic company.</p>")]
        self.first = self.candidate(self.sources)
        self.select()

    def candidate(self, records, vector_for=None):
        draft_id = stage_draft(self.root, records, self.encoder, max_draft_bytes=4_000_000)
        draft = draft_release(records, self.encoder)
        if vector_for is None:
            vector_for = lambda window: Y if window["version_id"] == self.sources[0][0]["version_id"] else X
        store_cached_vectors(self.cache, [(w, vector_for(w)) for w in draft["windows"]], max_cache_bytes=6_000_000)
        plan = prepare_collection(draft, records, self.encoder, self.cache)
        schema = schema_for(plan)
        observed = [{k: deepcopy(o[k]) for k in ("id", "properties", "vector")} for o in plan["objects"]]
        identity = publish_release(self.root, draft_id, records, self.encoder, self.cache, schema,
                                   observed, max_draft_bytes=4_000_000)
        return {"records": records, "draft": draft, "plan": plan, "schema": schema,
                "observed": observed, "release_id": identity}

    def select(self, item=None, *, rollback=False):
        item = self.first if item is None else item
        args = [self.root] + ([] if rollback else [item["release_id"]])
        args += [item["records"], self.encoder, self.cache, item["schema"], item["observed"]]
        return (rollback_release if rollback else select_release)(*args, max_draft_bytes=4_000_000)

    def open(self, item=None, **changes):
        item = self.first if item is None else item
        return SelectedReleaseHybridSearch(changes.get("root", self.root), item["records"], self.encoder,
                                            changes.get("cache", self.cache), item["schema"],
                                            changes.get("observed", item["observed"]), max_draft_bytes=4_000_000)

    def query(self, question="revenue", vector=None):
        return {"question_sha256": hashlib.sha256(question.encode("utf-8")).hexdigest(),
                "encoder_sha256": hashlib.sha256(_canonical(self.encoder.identity)).hexdigest(),
                "vector": list(X if vector is None else vector)}

    def check_result(self, result, item=None, max_bytes=16_000):
        item = self.first if item is None else item
        self.assertEqual(result["release_sha256"], item["release_id"])
        self.assertEqual(result["collection_sha256"], item["plan"]["collection_sha256"])
        self.assertEqual(result["scope"]["draft_sha256"], item["draft"]["manifest_sha256"])
        self.assertEqual(result["scope"]["version_ids"], result["evidence"]["version_ids"])
        self.assertIs(result["answer_permitted"], False)
        self.assertIs(result["evidence"]["answer_permitted"], False)
        self.assertEqual(result["evidence"]["table_context_status"], "not_verified")
        self.assertEqual(result["retrieval_policy"], {"method": "offline_hybrid", "lexical_weight": 0.75,
                          "dense_weight": 0.25, "lexical_floor": 3, "candidate_passages": 50})
        self.assertLessEqual(len(_canonical(result)), max_bytes)
        for value in (result, result["evidence"]):
            unsigned = {k: v for k, v in value.items() if k != "evidence_sha256"}
            self.assertEqual(value["evidence_sha256"], hashlib.sha256(_canonical(unsigned)).hexdigest())

    def test_known_ranks_protect_keyword_and_include_vector_only_passage(self):
        result = self.open().search("IREN", "revenue", self.query(), limit=3)
        self.check_result(result)
        passages = result["evidence"]["passages"]
        self.assertEqual(len(passages), 3)
        expected = sorted(p["chunk_id"] for p in self.first["draft"]["passages"] if "Revenue" in p["text"]
                          and p["ticker"] == "IREN")
        self.assertEqual([p["chunk_id"] for p in passages[:2]], expected)
        self.assertIn("operations", passages[2]["text"])
        self.assertEqual(result["query"]["vector_sha256"], hashlib.sha256(struct.pack("<384f", *X)).hexdigest())

    def test_vector_branch_uses_same_company_versions_and_accession(self):
        session = self.open()
        actual = retrieval._fuse_rankings
        def check_arms(scope, lexical, dense, *, limit):
            self.assertIs(lexical["scope"], scope)
            self.assertIs(dense["scope"], scope)
            for arm in (lexical, dense):
                self.assertTrue(all(p["version_id"] in scope.version_ids and p["ticker"] == "IREN"
                                    for p in arm["hits"]))
            return actual(scope, lexical, dense, limit=limit)
        with patch("marketlens_ingest.retrieval._fuse_rankings", side_effect=check_arms):
            result = session.search("IREN", "revenue", self.query(),
                                    version_ids=(self.sources[1][0]["version_id"],),
                                    accession=self.sources[1][0]["accession"])
        self.assertEqual(len(result["evidence"]["passages"]), 1)
        self.assertIn("operations", result["evidence"]["passages"][0]["text"])
        for options in ({"version_ids": (self.sources[2][0]["version_id"],)}, {"period": "2025"},
                        {"accession": "latest"}, {"version_ids": ("a" * 64,)}):
            with self.assertRaises(ValueError): session.search("IREN", "revenue", self.query(), **options)

    def test_query_question_encoder_shape_and_invalid_vectors_are_rejected(self):
        session = self.open()
        bad = [None, {}, {**self.query(), "extra": True}, {**self.query(), "question_sha256": "a" * 64},
               {**self.query(), "encoder_sha256": "b" * 64}]
        bad += [self.query(vector=v) for v in ([0.0] * 384, X[:-1], [2.0] + [0.0] * 383,
                    [float("nan")] + [0.0] * 383, [float("inf")] + [0.0] * 383, [True] + [0.0] * 383)]
        for query in bad:
            with self.subTest(query_type=type(query).__name__), self.assertRaises(ValueError):
                session.search("IREN", "revenue", query)
        with self.assertRaises(ValueError): session.search("IREN", "revenue ", self.query())
        for limit in (True, 2, 11):
            with self.assertRaises(ValueError): session.search("IREN", "revenue", self.query(), limit=limit)

    def test_query_is_frozen_before_either_arm_uses_it(self):
        session = self.open()
        query = self.query()
        actual = retrieval.draft_lexical_search
        def mutate_query(*args, **kwargs):
            query["vector"][:] = Y
            query["encoder_sha256"] = "a" * 64
            return actual(*args, **kwargs)
        with patch("marketlens_ingest.retrieval.draft_lexical_search", side_effect=mutate_query):
            result = session.search("IREN", "revenue", query)
        self.check_result(result)
        self.assertEqual(result["query"]["vector_sha256"], hashlib.sha256(struct.pack("<384f", *X)).hexdigest())

    def test_observed_vectors_sources_and_outputs_cannot_mutate_session(self):
        session = self.open()
        expected = session.search("IREN", "revenue", self.query())
        for row in self.first["observed"]: row["vector"][:] = Y
        self.first["observed"].clear()
        self.sources[0][0]["company"] = "changed"
        self.first["schema"]["class"] = "MarketLensPilotV1"
        changed = session.search("IREN", "revenue", self.query())
        self.assertEqual(expected, changed)
        changed["query"]["vector_sha256"] = "a" * 64
        changed["evidence"]["passages"][0]["text"] = "forged"
        changed["retrieval_policy"]["lexical_weight"] = 0
        self.assertEqual(expected, session.search("IREN", "revenue", self.query()))

    def test_selection_and_rollback_only_affect_reopened_sessions(self):
        old = self.open()
        second = self.candidate([record("IREN", "1878848", "0001878848-25-000065", "new.htm",
                                       b"<p>Synthetic new financing.</p>")])
        self.select(second)
        current = self.open(second)
        self.check_result(old.search("IREN", "revenue", self.query()))
        self.check_result(current.search("IREN", "revenue", self.query()), second)
        self.select(rollback=True)
        self.check_result(self.open().search("IREN", "revenue", self.query()))
        self.check_result(current.search("IREN", "revenue", self.query()), second)

    def test_search_reuses_pinned_vectors_after_cache_and_source_changes(self):
        session = self.open()
        expected = session.search("IREN", "revenue", self.query())
        vector = self.cache / (self.first["draft"]["windows"][0]["window_id"] + ".json")
        vector.unlink()
        with patch("marketlens_ingest.lifecycle._read", side_effect=AssertionError("unexpected input read")), \
                patch("marketlens_ingest.dense.prepare_collection", side_effect=AssertionError("unexpected cache reload")):
            self.assertEqual(expected, session.search("IREN", "revenue", self.query()))
        with self.assertRaises(FileNotFoundError): self.open()

    def test_startup_requires_matching_vectors_snapshot_and_safe_paths(self):
        changed = deepcopy(self.first["observed"])
        changed[0]["vector"] = Y if changed[0]["vector"] != Y else X
        for snapshot in ([], changed, self.first["observed"] + [self.first["observed"][0]]):
            with self.assertRaises(ValueError): self.open(observed=snapshot)
        alias = self.base / "alias"
        alias.symlink_to(self.cache, target_is_directory=True)
        with self.assertRaises(OSError): self.open(cache=alias)
        with self.assertRaises(ValueError): self.open(root="relative")

    def test_declared_encoder_mutation_is_rejected(self):
        session = self.open()
        query = self.query()
        self.encoder.identity = {**self.encoder.identity, "artifact_manifest_sha256": "changed"}
        with self.assertRaisesRegex(ValueError, "encoder identity changed"):
            session.search("IREN", "revenue", query)

    def test_conflicting_arms_and_wrong_scope_never_fall_back(self):
        session = self.open()
        actual = retrieval._rank_verified_windows
        for change in ("source", "scope"):
            def corrupt(*args, **kwargs):
                result = actual(*args, **kwargs)
                if change == "source": result["hits"][0]["source"]["sec_url"] = "https://example.invalid/"
                else: result["scope"] = None
                return result
            with patch("marketlens_ingest.retrieval._rank_verified_windows", side_effect=corrupt):
                with self.assertRaises(ValueError): session.search("IREN", "revenue", self.query())

    def test_whole_result_bound_covers_query_policy_and_both_hashes(self):
        session = self.open()
        for budget in (16_000, 3_000):
            result = session.search("IREN", "revenue", self.query(), max_bytes=budget)
            self.check_result(result, max_bytes=budget)
        for budget in (1, True, 16_001):
            with self.assertRaises(ValueError):
                session.search("IREN", "revenue", self.query(), max_bytes=budget)

    def test_aggregate_before_top50_and_preserve_dense_reference_scores(self):
        class CrowdedEncoder(FakeEncoder):
            identity = {**FakeEncoder.identity, "synthetic_layout": "crowded"}
            def tokens(self, text):
                return list(range(1, 255)) if "Crowded" in text else [1, 2, 3]
        self.encoder = CrowdedEncoder()
        raw = ("<p>Crowded " + "filler " * 75 + "</p>" +
               "".join("<p>Candidate " + str(i) + " " + "filler " * 75 + "</p>" for i in range(50))).encode()
        many = self.candidate([record("IREN", "1878848", "0001878848-25-000066", "many.htm", raw)],
                              lambda w: X if w["chunk_id"].endswith(":00000") else [0.6, 0.8] + [0.0] * 382)
        scope = resolve_draft_scope(many["draft"], many["records"], self.encoder, "IREN")
        local = _rank_verified_windows(many["draft"], scope, many["plan"]["objects"], X)
        reference = draft_dense_search(many["draft"], many["records"], self.encoder, self.cache,
                                       scope, many["schema"], many["observed"], X)
        self.assertEqual(local["hits"], reference["hits"])
        self.assertAlmostEqual(local["hits"][0]["score"], 1.0, places=6)
        for hit in local["hits"][1:]:
            self.assertAlmostEqual(hit["score"], 0.6, places=6)
        self.assertEqual(len(local["hits"]), 50)
        self.assertEqual(len({p["chunk_id"] for p in local["hits"]}), 50)
        top_windows = sorted(many["plan"]["objects"], key=lambda w: -w["vector"][0])[:50]
        self.assertLess(len({w["properties"]["chunkId"] for w in top_windows}), 50)

    def test_keyword_session_does_not_retain_vectors_and_keeps_schema(self):
        item = self.first
        keyword = SelectedReleaseKeywordSearch(self.root, item["records"], self.encoder, self.cache,
                                                item["schema"], item["observed"], max_draft_bytes=4_000_000)
        result = keyword.search("IREN", "revenue")
        self.assertEqual(result["schema"], "marketlens-selected-release-evidence-v1")
        self.assertNotIn("query", result)
        self.assertNotIn("retrieval_policy", result)
        self.assertFalse(hasattr(keyword, "_windows"))

    def test_opening_and_search_do_not_write_inputs(self):
        before = {str(p): p.read_bytes() for p in self.base.rglob("*") if p.is_file()}
        self.check_result(self.open().search("IREN", "revenue", self.query()))
        self.assertEqual(before, {str(p): p.read_bytes() for p in self.base.rglob("*") if p.is_file()})


if __name__ == "__main__":
    unittest.main()
