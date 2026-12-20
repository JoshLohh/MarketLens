"""Stage 1 software rules for selected-release keyword evidence; synthetic only."""

from copy import deepcopy
import hashlib
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from marketlens_ingest import lifecycle
from marketlens_ingest.collection import prepare_collection
from marketlens_ingest.embeddings import _canonical, store_cached_vectors
from marketlens_ingest.lifecycle import publish_release, rollback_release, select_release
from marketlens_ingest.release import draft_release
from marketlens_ingest.retrieval import SelectedReleaseKeywordSearch
from marketlens_ingest.staging import stage_draft
from test_ingestion_collection import schema_for
from test_ingestion_lexical import record
from test_ingestion_release import FakeEncoder


class SelectedReleaseKeywordTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.root, self.cache = self.base / "library", self.base / "cache"
        self.root.mkdir(mode=0o700)
        self.cache.mkdir(mode=0o700)
        self.encoder = FakeEncoder()
        self.sources = [
            record("IREN", "1878848", "0001878848-25-000063", "first.htm",
                   b"<p>Synthetic alpha capacity expansion.</p>"),
            record("IREN", "1878848", "0001878848-25-000064", "second.htm",
                   b"<p>Synthetic beta capacity expansion.</p>"),
            record("ASTS", "1780312", "0000950170-25-031954", "asts.htm",
                   b"<p>Synthetic gamma capacity expansion.</p>")]
        self.first = self.candidate(self.sources)

    def candidate(self, records):
        identity = stage_draft(self.root, records, self.encoder, max_draft_bytes=1_000_000)
        draft = draft_release(records, self.encoder)
        store_cached_vectors(self.cache, [(w, [1.0] + [0.0] * 383) for w in draft["windows"]],
                             max_cache_bytes=2_000_000)
        plan = prepare_collection(draft, records, self.encoder, self.cache)
        schema = schema_for(plan)
        observed = [{key: item[key] for key in ("id", "properties", "vector")} for item in plan["objects"]]
        release_id = publish_release(self.root, identity, records, self.encoder, self.cache,
                                     schema, observed, max_draft_bytes=1_000_000)
        return {"draft_id": identity, "records": records, "schema": schema, "observed": observed,
                "release_id": release_id, "collection_id": plan["collection_sha256"], "draft": draft}

    def select(self, item=None, *, rollback=False):
        item = self.first if item is None else item
        arguments = [self.root] + ([] if rollback else [item["release_id"]])
        arguments += [item["records"], self.encoder, self.cache, item["schema"], item["observed"]]
        return (rollback_release if rollback else select_release)(*arguments, max_draft_bytes=1_000_000)

    def open(self, item=None, **changes):
        item = self.first if item is None else item
        return SelectedReleaseKeywordSearch(
            changes.get("root", self.root), changes.get("records", item["records"]), self.encoder,
            changes.get("cache", self.cache), changes.get("schema", item["schema"]),
            changes.get("observed", item["observed"]), max_draft_bytes=changes.get("budget", 1_000_000))

    def assert_result(self, result, item=None, max_bytes=16_000):
        item = self.first if item is None else item
        self.assertEqual(result["release_sha256"], item["release_id"])
        self.assertEqual(result["collection_sha256"], item["collection_id"])
        self.assertEqual(result["scope"]["draft_sha256"], item["draft_id"])
        self.assertEqual(result["evidence"]["draft_sha256"], item["draft_id"])
        self.assertEqual(result["scope"]["version_ids"], result["evidence"]["version_ids"])
        self.assertIs(result["answer_permitted"], False)
        self.assertIs(result["evidence"]["answer_permitted"], False)
        self.assertEqual(result["evidence"]["table_context_status"], "not_verified")
        self.assertLessEqual(len(_canonical(result)), max_bytes)
        for value in (result, result["evidence"]):
            unsigned = {key: item for key, item in value.items() if key != "evidence_sha256"}
            self.assertEqual(hashlib.sha256(_canonical(unsigned)).hexdigest(), value["evidence_sha256"])

    def test_returns_release_bound_passages_and_provenance_without_writes(self):
        self.select()
        before = {str(p): p.read_bytes() for p in self.base.rglob("*") if p.is_file()}
        result = self.open().search("IREN", "alpha")
        self.assert_result(result)
        self.assertEqual(len(result["evidence"]["passages"]), 1)
        passage = result["evidence"]["passages"][0]
        self.assertIn("alpha", passage["text"])
        self.assertIn("block_start", passage)
        source = result["evidence"]["sources"][passage["source_id"]]
        self.assertEqual(source["version_id"], passage["version_id"])
        self.assertEqual(source["accession"], self.sources[0][0]["accession"])
        self.assertTrue(source["sec_url"].endswith("/first.htm"))
        self.assertEqual(before, {str(p): p.read_bytes() for p in self.base.rglob("*") if p.is_file()})

    def test_old_sessions_stay_pinned_across_selection_and_rollback(self):
        self.select()
        old = self.open()
        second = self.candidate([record("IREN", "1878848", "0001878848-25-000065", "third.htm",
                                       b"<p>Synthetic delta capacity expansion.</p>")])
        self.select(second)
        current = self.open(second)
        self.assert_result(old.search("IREN", "alpha"))
        self.assertEqual(old.search("IREN", "delta")["evidence"]["passages"], [])
        self.assert_result(current.search("IREN", "delta"), second)
        self.assertEqual(current.search("IREN", "alpha")["evidence"]["passages"], [])
        self.select(rollback=True)
        self.assert_result(self.open().search("IREN", "alpha"))
        self.assert_result(current.search("IREN", "delta"), second)

    def test_company_version_and_accession_scope_are_applied_before_search(self):
        self.select()
        session = self.open()
        both = session.search("IREN", "capacity")
        self.assertEqual(len(both["evidence"]["passages"]), 2)
        self.assertTrue(all(p["ticker"] == "IREN" for p in both["evidence"]["passages"]))
        one = session.search("IREN", "capacity", version_ids=(self.sources[0][0]["version_id"],))
        self.assertEqual(len(one["evidence"]["passages"]), 1)
        accession = session.search("IREN", "capacity", accession=self.sources[1][0]["accession"])
        self.assertEqual(accession["scope"]["accession"], self.sources[1][0]["accession"])
        self.assertEqual(accession["scope"]["version_ids"], [self.sources[1][0]["version_id"]])
        for options in ({"version_ids": (self.sources[2][0]["version_id"],)},
                        {"accession": self.sources[0][0]["accession"],
                         "version_ids": (self.sources[1][0]["version_id"],)},
                        {"version_ids": ("a" * 64,)}, {"accession": "latest"}, {"period": "2025"}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                session.search("IREN", "capacity", **options)
        with self.assertRaises(ValueError):
            session.search("NBIS", "capacity")

    def test_caller_inputs_and_returned_results_cannot_mutate_session(self):
        self.select()
        session = self.open()
        self.sources[0][0]["company"] = "tampered"
        self.first["records"][1] = (self.sources[0][0], b"changed")
        self.first["schema"]["class"] = "MarketLensPilotV1"
        self.first["observed"].clear()
        result = session.search("IREN", "alpha")
        self.assert_result(result)
        result["release_sha256"] = "a" * 64
        result["scope"]["version_ids"].clear()
        result["evidence"]["passages"][0]["text"] = "forged"
        next(iter(result["evidence"]["sources"].values()))["sec_url"] = "https://example.invalid/"
        fresh = session.search("IREN", "alpha")
        self.assert_result(fresh)
        self.assertIn("alpha", fresh["evidence"]["passages"][0]["text"])

    def test_encoder_identity_change_is_refused(self):
        self.select()
        session = self.open()
        self.encoder.identity = deepcopy(self.encoder.identity)
        self.encoder.identity["artifact_manifest_sha256"] = "changed"
        with self.assertRaisesRegex(ValueError, "encoder identity changed"):
            session.search("IREN", "alpha")

    def test_missing_selection_and_wrong_release_inputs_prevent_opening(self):
        with self.assertRaisesRegex(ValueError, "No active release"):
            self.open()
        self.select()
        second = self.candidate([record("IREN", "1878848", "0001878848-25-000065", "other.htm",
                                       b"<p>Other synthetic text.</p>")])
        with self.assertRaises(ValueError):
            self.open(second)
        (self.root / "active.json").unlink()
        with self.assertRaises(FileNotFoundError):
            self.open()

    def test_tampered_sources_vectors_release_and_snapshot_prevent_opening(self):
        self.select()
        stage = self.root / ("draft-" + self.first["draft_id"])
        vector = self.cache / (self.first["draft"]["windows"][0]["window_id"] + ".json")
        paths = [stage / "passages.json", stage / "raw" / (self.sources[0][0]["version_id"] + ".html"),
                 vector, self.root / "releases" / (self.first["release_id"] + ".json")]
        for path in paths:
            original = path.read_bytes()
            path.write_bytes(b"tampered")
            with self.subTest(path=path.name), self.assertRaises(ValueError):
                self.open()
            path.write_bytes(original)
        for observed in ([], self.first["observed"] + [self.first["observed"][0]]):
            with self.assertRaises(ValueError):
                self.open(observed=observed)
        modified = deepcopy(self.first["observed"])
        modified[0]["properties"]["ticker"] = "NBIS"
        with self.assertRaises(ValueError):
            self.open(observed=modified)
        vector.unlink()
        with self.assertRaises(FileNotFoundError):
            self.open()

    def test_unsafe_paths_and_hardlinked_source_are_refused(self):
        self.select()
        alias = self.base / "alias"
        alias.symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(OSError):
            self.open(root=alias)
        alias.unlink()
        alias.symlink_to(self.cache, target_is_directory=True)
        with self.assertRaises(OSError):
            self.open(cache=alias)
        with self.assertRaises(ValueError):
            self.open(root="relative")
        # The same loader must retain the pilot guard, even for a cache path.
        pilot = Path(lifecycle.__file__).resolve().parent.parent / "evaluation" / "filing_corpus" / "local"
        with self.assertRaisesRegex(ValueError, "fixed pilot"):
            self.open(cache=pilot)
        os.link(self.root / ("draft-" + self.first["draft_id"]) / "passages.json", self.base / "linked")
        with self.assertRaises(ValueError):
            self.open()

    def test_bounded_metadata_and_source_counts_fail_before_verification(self):
        self.select()
        variants = [self.sources * 2, [(dict(self.sources[0][0], extra="x" * 100_001), self.sources[0][1])],
                    [(dict(self.sources[0][0], extra={"nested": True}), self.sources[0][1])]]
        with patch("marketlens_ingest.lifecycle._verify_release", side_effect=AssertionError("unexpected verification")):
            for records in variants:
                with self.subTest(records=len(records)), self.assertRaises(ValueError):
                    self.open(records=records)
            with self.assertRaises(ValueError):
                self.open(budget=1)

    def test_whole_envelope_budget_includes_release_scope_and_both_hashes(self):
        raw = ("".join("<p>Capacity synthetic passage " + str(i) + " " + "words " * 110 + "</p>"
                       for i in range(35))).encode()
        many = self.candidate([record("IREN", "1878848", "0001878848-25-000066", "many.htm", raw)])
        self.select(many)
        session = self.open(many)
        result = session.search("IREN", "capacity", limit=50)
        self.assert_result(result, many)
        self.assertGreater(len(result["evidence"]["passages"]), 0)
        self.assertLess(len(result["evidence"]["passages"]), len(many["draft"]["passages"]))
        smaller = session.search("IREN", "capacity", max_bytes=2_500)
        self.assert_result(smaller, many, max_bytes=2_500)
        for bad in (1, 0, True, 16_001):
            with self.assertRaises(ValueError):
                session.search("IREN", "capacity", max_bytes=bad)

    def test_empty_matches_and_invalid_requests_are_distinct(self):
        self.select()
        session = self.open()
        empty = session.search("IREN", "nonexistentword")
        self.assert_result(empty)
        self.assertEqual(empty["status"], "retrieved_evidence_only")
        self.assertEqual(empty["evidence"]["passages"], [])
        for question, options in (("", {}), ("x" * 2001, {}), ("capacity", {"limit": True}),
                                  ("capacity", {"limit": 51})):
            with self.assertRaises(ValueError):
                session.search("IREN", question, **options)

    def test_sources_are_copied_before_verification(self):
        self.select()
        actual = lifecycle._verify_release
        def mutate_original(*args):
            self.assertIsNot(args[3], self.sources)
            self.sources[0][0]["company"] = "changed before verification"
            return actual(*args)
        with patch("marketlens_ingest.lifecycle._verify_release", side_effect=mutate_original):
            session = self.open()
        result = session.search("IREN", "alpha")
        source = next(iter(result["evidence"]["sources"].values()))
        self.assertEqual(source["company"], "IREN")

    def test_pointer_lock_covers_loading_verified_contents(self):
        self.select()
        actual = lifecycle._verify_release
        def attempt_selection(*args):
            with self.assertRaisesRegex(ValueError, "reader or writer"):
                self.select()
            return actual(*args)
        with patch("marketlens_ingest.lifecycle._verify_release", side_effect=attempt_selection):
            session = self.open()
        self.assert_result(session.search("IREN", "alpha"))

    def test_search_uses_loaded_copy_after_disk_inputs_change(self):
        self.select()
        session = self.open()
        (self.root / ("draft-" + self.first["draft_id"]) / "passages.json").unlink()
        with patch("marketlens_ingest.lifecycle._read", side_effect=AssertionError("unexpected disk input read")):
            self.assert_result(session.search("IREN", "alpha"))
        with self.assertRaises(ValueError):
            self.open()


if __name__ == "__main__":
    unittest.main()
