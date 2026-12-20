"""Synthetic end-to-end keyword evidence for staged combined drafts."""

from pathlib import Path
from copy import deepcopy
import tempfile
import unittest

from marketlens_ingest.collection import prepare_collection
from marketlens_ingest.combined_search import (plan_staged_combined_selection, search_staged_combined,
                                               search_staged_combined_hybrid,
                                               search_staged_combined_with_reader)
from marketlens_ingest.embeddings import store_cached_vectors
from marketlens_ingest.release import draft_release
from marketlens_ingest.staging import stage_combined_draft
from test_ingestion_release import FakeEncoder, observation
from test_ingestion_collection import schema_for


class CombinedSearchTests(unittest.TestCase):
    def test_hybrid_uses_selected_sources_and_rejects_changed_vectors(self):
        raw = [f"<p>Synthetic revision {n} reports revenue.</p>".encode() for n in range(4)]
        first = [(observation(item), item) for item in raw[:3]]
        second = [(observation(raw[3]), raw[3])]
        encoder = FakeEncoder()
        batches = [(draft_release(first, encoder), first), (draft_release(second, encoder), second)]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            staging = root / "staging"
            cache = root / "cache"
            staging.mkdir(mode=0o700)
            cache.mkdir(mode=0o700)
            identity = stage_combined_draft(staging, batches, encoder, max_draft_bytes=100_000)
            selected = draft_release(second, encoder)
            store_cached_vectors(cache, [(window, [1.0] + [0.0] * 383) for window in selected["windows"]],
                                 max_cache_bytes=100_000)
            plan = prepare_collection(selected, second, encoder, cache)
            schema = schema_for(plan)
            rows = [{key: deepcopy(item[key]) for key in ("id", "properties", "vector")}
                    for item in plan["objects"]]
            versions = (second[0][0]["version_id"],)
            selection_plan = plan_staged_combined_selection(staging, identity, encoder, "IREN", versions,
                                                            cache, max_draft_bytes=100_000)
            self.assertEqual(selection_plan["collection_plan"], plan)
            self.assertFalse(selection_plan["activation_permitted"])
            result = search_staged_combined_hybrid(staging, identity, encoder, "IREN", versions,
                                                   "revenue", [1.0] + [0.0] * 383, cache, schema, rows,
                                                   max_draft_bytes=100_000)
            self.assertEqual(result["combined_draft_sha256"], identity)
            self.assertEqual(result["selected_draft_sha256"], selected["manifest_sha256"])
            self.assertFalse(result["answer_permitted"])
            self.assertEqual(result["evidence"]["version_ids"], list(versions))
            self.assertIn("revision 3", result["evidence"]["passages"][0]["text"])
            changed = deepcopy(rows)
            changed[0]["vector"] = [0.0, 1.0] + [0.0] * 382
            with self.assertRaises(ValueError):
                search_staged_combined_hybrid(staging, identity, encoder, "IREN", versions, "revenue",
                                              [1.0] + [0.0] * 383, cache, schema, changed,
                                              max_draft_bytes=100_000)

            class FakeReader:
                name = plan["collection_name"]
                description = plan["description"]
                incomplete = False

                def read_snapshot(reader_self):
                    return deepcopy(schema), deepcopy(rows)

                def search_candidates(reader_self, scope, query, *, expected_count):
                    self.assertEqual(expected_count, len(rows))
                    if reader_self.incomplete:
                        return []
                    return [{**deepcopy(item), "distance": 0.0} for item in rows]

            reader = FakeReader()
            result = search_staged_combined_with_reader(staging, identity, encoder, "IREN", versions,
                                                        "revenue", [1.0] + [0.0] * 383, cache, reader,
                                                        max_draft_bytes=100_000)
            self.assertEqual(result["selected_draft_sha256"], selected["manifest_sha256"])
            self.assertEqual(result["evidence"]["version_ids"], list(versions))
            self.assertFalse(result["answer_permitted"])
            reader.incomplete = True
            with self.assertRaises(ValueError):
                search_staged_combined_with_reader(staging, identity, encoder, "IREN", versions,
                                                   "revenue", [1.0] + [0.0] * 383, cache, reader,
                                                   max_draft_bytes=100_000)

    def test_searches_selected_version_and_keeps_parent_identity(self):
        raw = [f"<p>Synthetic revision {n} reports revenue.</p>".encode() for n in range(4)]
        first = [(observation(item), item) for item in raw[:3]]
        second = [(observation(raw[3]), raw[3])]
        encoder = FakeEncoder()
        batches = [(draft_release(first, encoder), first), (draft_release(second, encoder), second)]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            identity = stage_combined_draft(root, batches, encoder, max_draft_bytes=100_000)
            selected = second[0][0]["version_id"]
            result = search_staged_combined(root, identity, encoder, "IREN", (selected,), "revenue",
                                            max_draft_bytes=100_000)
            self.assertEqual(result["combined_draft_sha256"], identity)
            self.assertFalse(result["answer_permitted"])
            self.assertEqual(result["evidence"]["version_ids"], [selected])
            self.assertEqual(len(result["evidence"]["passages"]), 1)
            self.assertIn("revision 3", result["evidence"]["passages"][0]["text"])
            with self.assertRaises(ValueError):
                search_staged_combined(root, identity, encoder, "ASTS", (selected,), "revenue",
                                       max_draft_bytes=100_000)
            with self.assertRaises(ValueError):
                search_staged_combined(root, identity, encoder, "IREN", ("0" * 64,), "revenue",
                                       max_draft_bytes=100_000)
            path = root / ("combined-" + identity) / "passages.json"
            path.write_bytes(b"changed")
            with self.assertRaises(ValueError):
                search_staged_combined(root, identity, encoder, "IREN", (selected,), "revenue",
                                       max_draft_bytes=100_000)

    def test_conflicting_observations_are_not_selected(self):
        raw = b"<p>Synthetic revenue.</p>"
        first = [(observation(raw), raw)]
        second = [(observation(raw, observed_at="2026-11-04T10:00:00Z", report_date="2025-06-30"), raw)]
        encoder = FakeEncoder()
        batches = [(draft_release(first, encoder), first), (draft_release(second, encoder), second)]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            identity = stage_combined_draft(root, batches, encoder, max_draft_bytes=100_000)
            with self.assertRaises(ValueError):
                search_staged_combined(root, identity, encoder, "IREN", (first[0][0]["version_id"],),
                                       "revenue", max_draft_bytes=100_000)

    def test_too_many_observations_are_not_silently_discarded(self):
        raw = b"<p>Synthetic revenue.</p>"
        records = [(observation(raw, observed_at=f"2026-11-0{n}T10:00:00Z"), raw) for n in range(1, 5)]
        encoder = FakeEncoder()
        batches = [(draft_release(records[:3], encoder), records[:3]),
                   (draft_release(records[3:], encoder), records[3:])]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            identity = stage_combined_draft(root, batches, encoder, max_draft_bytes=100_000)
            with self.assertRaises(ValueError):
                search_staged_combined(root, identity, encoder, "IREN", (records[0][0]["version_id"],),
                                       "revenue", max_draft_bytes=100_000)
