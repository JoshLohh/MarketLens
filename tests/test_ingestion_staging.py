"""Synthetic durable draft staging; never downloads or encodes filings."""

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from marketlens_ingest.release import draft_release
from marketlens_ingest.staging import (load_staged_combined_draft, load_staged_draft,
                                      stage_combined_draft, stage_draft, verify_staged_draft)
from test_ingestion_release import FakeEncoder, observation


class StagingTests(unittest.TestCase):
    def setUp(self):
        self.raw = b"<p>Synthetic company filing text</p>"
        self.records = [(observation(self.raw), self.raw)]

    def test_combined_draft_can_be_staged_reloaded_and_retried(self):
        raw_items = [f"<p>Synthetic revision {n}</p>".encode() for n in range(4)]
        first = [(observation(raw), raw) for raw in raw_items[:3]]
        second = [(observation(raw_items[3]), raw_items[3])]
        encoder = FakeEncoder()
        batches = [(draft_release(first, encoder), first), (draft_release(second, encoder), second)]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            identity = stage_combined_draft(root, batches, encoder, max_draft_bytes=100_000)
            loaded = load_staged_combined_draft(root, identity, encoder, max_draft_bytes=100_000)
            self.assertEqual(loaded["draft"]["manifest"]["document_versions"], 4)
            self.assertFalse(loaded["draft"]["manifest"]["activation_permitted"])
            self.assertEqual(loaded["batches"], batches)
            self.assertEqual(stage_combined_draft(root, batches, encoder, max_draft_bytes=100_000), identity)

    def test_combined_draft_rejects_modified_inventory_and_raw_bytes(self):
        encoder = FakeEncoder()
        batches = [(draft_release(self.records, encoder), self.records)]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            identity = stage_combined_draft(root, batches, encoder, max_draft_bytes=100_000)
            stage = root / ("combined-" + identity)
            inventory = stage / "batches.json"
            original = inventory.read_bytes()
            inventory.write_bytes(b"[]")
            with self.assertRaises(ValueError):
                load_staged_combined_draft(root, identity, encoder, max_draft_bytes=100_000)
            inventory.write_bytes(original)
            (stage / "raw" / (self.records[0][0]["version_id"] + ".html")).write_bytes(b"changed")
            with self.assertRaises(ValueError):
                load_staged_combined_draft(root, identity, encoder, max_draft_bytes=100_000)

    def test_stage_verify_and_idempotent_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            identity = stage_draft(root, self.records, FakeEncoder(), max_draft_bytes=100_000)
            verify_staged_draft(root, identity, self.records, FakeEncoder(), max_draft_bytes=100_000)
            loaded = load_staged_draft(root, identity, FakeEncoder(), max_draft_bytes=100_000)
            self.assertEqual(loaded["draft"], draft_release(self.records, FakeEncoder()))
            self.assertEqual(loaded["records"], self.records)
            self.assertEqual(stage_draft(root, self.records, FakeEncoder(), max_draft_bytes=100_000), identity)
            self.assertTrue((root / ("draft-" + identity) / "raw" /
                             (self.records[0][0]["version_id"] + ".html")).exists())

    def test_incomplete_draft_and_orphan_can_resume_without_overwriting(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            identity = stage_draft(root, self.records, FakeEncoder(), max_draft_bytes=100_000)
            draft = root / ("draft-" + identity)
            (draft / "windows.json").unlink()
            orphan = draft / (".stage-" + "a" * 32)
            orphan.write_bytes(b"unfinished")
            with self.assertRaises(ValueError):
                verify_staged_draft(root, identity, self.records, FakeEncoder(), max_draft_bytes=100_000)
            with self.assertRaises(ValueError):
                load_staged_draft(root, identity, FakeEncoder(), max_draft_bytes=100_000)
            self.assertEqual(stage_draft(root, self.records, FakeEncoder(), max_draft_bytes=100_000), identity)
            self.assertTrue(orphan.exists())
            verify_staged_draft(root, identity, self.records, FakeEncoder(), max_draft_bytes=100_000)

    def test_modified_file_and_disk_cap_fail_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self.assertRaises(ValueError):
                stage_draft(root, self.records, FakeEncoder(), max_draft_bytes=1)
            identity = stage_draft(root, self.records, FakeEncoder(), max_draft_bytes=100_000)
            manifest = root / ("draft-" + identity) / "manifest.json"
            manifest.write_bytes(b"modified")
            with self.assertRaises(ValueError):
                stage_draft(root, self.records, FakeEncoder(), max_draft_bytes=100_000)
            self.assertEqual(manifest.read_bytes(), b"modified")
            with self.assertRaises(ValueError):
                verify_staged_draft(root, identity, self.records, FakeEncoder(), max_draft_bytes=100_000)

    def test_byte_limit_is_checked_before_tokenizing(self):
        class NoTokenEncoder(FakeEncoder):
            def tokens(self, text):
                raise AssertionError("Byte limit should stop before tokenizing")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self.assertRaises(ValueError):
                stage_draft(root, self.records, NoTokenEncoder(), max_draft_bytes=1)
            identity = stage_draft(root, self.records, FakeEncoder(), max_draft_bytes=100_000)
            with self.assertRaises(ValueError):
                load_staged_draft(root, identity, NoTokenEncoder(), max_draft_bytes=1)
            with self.assertRaises(ValueError):
                verify_staged_draft(root, identity, self.records, NoTokenEncoder(), max_draft_bytes=1)

    def test_deeply_nested_tampered_manifest_fails_cleanly(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            identity = stage_draft(root, self.records, FakeEncoder(), max_draft_bytes=100_000)
            manifest = root / ("draft-" + identity) / "manifest.json"
            manifest.write_bytes(b"[" * 2_000 + b"]" * 2_000)
            with self.assertRaises(ValueError):
                load_staged_draft(root, identity, FakeEncoder(), max_draft_bytes=100_000)

    def test_symlinked_draft_and_read_only_verification_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            identity = draft_release(self.records, FakeEncoder())["manifest_sha256"]
            other = root / "other"
            other.mkdir(mode=0o700)
            (root / ("draft-" + identity)).symlink_to(other, target_is_directory=True)
            with self.assertRaises((ValueError, OSError)):
                stage_draft(root, self.records, FakeEncoder(), max_draft_bytes=100_000)
            self.assertEqual(list(other.iterdir()), [])
            (root / ("draft-" + identity)).unlink()
            identity = stage_draft(root, self.records, FakeEncoder(), max_draft_bytes=100_000)
            (root / ".draft.lock").unlink()
            with self.assertRaises(FileNotFoundError):
                verify_staged_draft(root, identity, self.records, FakeEncoder(), max_draft_bytes=100_000)
            self.assertFalse((root / ".draft.lock").exists())

    def test_rejects_pilot_location_and_nonprivate_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fake_repo = root / "repo"
            pilot = fake_repo / "evaluation" / "filing_corpus" / "local"
            pilot.mkdir(parents=True, mode=0o700)
            fake_module = fake_repo / "marketlens_ingest" / "staging.py"
            with patch("marketlens_ingest.staging.__file__", str(fake_module)):
                with self.assertRaises(ValueError):
                    stage_draft(pilot, self.records, FakeEncoder(), max_draft_bytes=100_000)
            self.assertEqual(list(pilot.iterdir()), [])
            public = root / "public"
            public.mkdir(mode=0o755)
            public.chmod(0o755)
            with self.assertRaises(ValueError):
                stage_draft(public, self.records, FakeEncoder(), max_draft_bytes=100_000)


if __name__ == "__main__":
    unittest.main()
