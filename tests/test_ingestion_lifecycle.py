"""Stage 1 software rules: synthetic local releases, no services or models."""

from copy import deepcopy
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch

from marketlens_ingest.collection import prepare_collection
from marketlens_ingest.embeddings import store_cached_vectors
from marketlens_ingest.lifecycle import (SelectionUncertainError, publish_release,
                                        read_selected_release, rollback_release,
                                        select_release, verify_release)
from marketlens_ingest.release import _canonical, draft_release
from marketlens_ingest.staging import stage_draft
from test_ingestion_collection import schema_for
from test_ingestion_release import FakeEncoder, observation


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name).resolve()
        self.root, self.cache = self.base / "library", self.base / "cache"
        self.root.mkdir(mode=0o700)
        self.cache.mkdir(mode=0o700)
        self.encoder = FakeEncoder()
        self.first = self.candidate("first")

    def candidate(self, text, *, records=None):
        raw = ("<p>Synthetic " + text + " filing</p>").encode()
        records = records if records is not None else [(observation(raw), raw)]
        draft_hash = stage_draft(self.root, records, self.encoder, max_draft_bytes=1_000_000)
        draft = draft_release(records, self.encoder)
        store_cached_vectors(self.cache, [(w, [1.0] + [0.0] * 383) for w in draft["windows"]],
                             max_cache_bytes=1_000_000)
        plan = prepare_collection(draft, records, self.encoder, self.cache)
        return {"draft_hash": draft_hash, "records": records, "draft": draft,
                "schema": schema_for(plan), "observed": [{k: o[k] for k in ("id", "properties", "vector")}
                                                         for o in plan["objects"]]}

    def invoke(self, function, candidate=None, identity=None, **changes):
        item = self.first if candidate is None else candidate
        arguments = [changes.pop("directory", self.root)]
        if function is publish_release:
            arguments.append(item["draft_hash"])
        elif function in (select_release, verify_release):
            arguments.append(identity)
        arguments.extend([item["records"], changes.pop("encoder", self.encoder),
                          changes.pop("cache", self.cache), changes.pop("schema", item["schema"]),
                          changes.pop("observed", item["observed"])])
        return function(*arguments, max_draft_bytes=changes.pop("max_draft_bytes", 1_000_000), **changes)

    def pointer(self):
        return (self.root / "active.json").read_bytes()

    def window_file(self, item=None):
        item = self.first if item is None else item
        return self.cache / (item["draft"]["windows"][0]["window_id"] + ".json")

    def test_publish_verify_select_and_read_never_allow_answers(self):
        identity = self.invoke(publish_release)
        self.assertEqual(self.invoke(publish_release), identity)
        empty = self.pointer()
        self.assertIsNone(json.loads(empty)["selection"]["active"])
        with self.assertRaisesRegex(ValueError, "No active"):
            self.invoke(read_selected_release)
        record = self.invoke(verify_release, identity=identity)
        self.assertEqual(record["draft_sha256"], self.first["draft_hash"])
        self.assertEqual(record["draft_manifest"], self.first["draft"]["manifest"])
        self.assertEqual(record["encoder_identity"], self.encoder.identity)
        self.assertEqual(record["snapshot_verification"], "supplied_complete_snapshot_only")
        path = self.root / "releases" / (identity + ".json")
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), identity)
        self.assertEqual(path.stat().st_nlink, 1)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(self.pointer(), empty)
        selected = self.invoke(select_release, identity=identity)
        self.assertEqual(selected["selection"]["active"], identity)
        self.assertIsNone(selected["selection"]["previous"])
        self.assertEqual(selected["selection"]["generation"], 1)
        before = self.pointer()
        self.assertEqual(self.invoke(select_release, identity=identity), selected)
        self.assertEqual(self.pointer(), before)
        self.assertEqual(self.invoke(read_selected_release), selected)
        for value in (record, selected, selected["selection"], selected["release"]):
            self.assertIs(value["answer_permitted"], False)
        selected["release"]["answer_permitted"] = True
        self.assertIs(self.invoke(read_selected_release)["release"]["answer_permitted"], False)

    def test_rollback_requires_immediate_retained_previous_and_fresh_inputs(self):
        first_id = self.invoke(publish_release)
        self.invoke(select_release, identity=first_id)
        with self.assertRaisesRegex(ValueError, "No retained previous"):
            self.invoke(rollback_release)
        second, third = self.candidate("second"), self.candidate("third")
        second_id = self.invoke(publish_release, second)
        third_id = self.invoke(publish_release, third)
        self.invoke(select_release, second, second_id)
        self.invoke(select_release, third, third_id)
        before = self.pointer()
        # An older retained record is insufficient; inputs must match the
        # pointer's immediate predecessor (second), not first.
        with self.assertRaises(ValueError):
            self.invoke(rollback_release)
        self.assertEqual(self.pointer(), before)
        rolled = self.invoke(rollback_release, second)
        self.assertEqual(rolled["selection"]["active"], second_id)
        self.assertEqual(rolled["selection"]["previous"], third_id)
        self.assertEqual(rolled["selection"]["generation"], 4)
        self.assertTrue((self.root / "releases" / (first_id + ".json")).exists())

    def test_selection_and_read_reverify_sources_cache_encoder_and_snapshot(self):
        identity = self.invoke(publish_release)
        self.invoke(select_release, identity=identity)
        before = self.pointer()
        stage = self.root / ("draft-" + self.first["draft_hash"])
        raw_file = stage / "raw" / (self.first["records"][0][0]["version_id"] + ".html")
        targets = [raw_file, stage / "passages.json", stage / "windows.json", stage / "manifest.json",
                   self.window_file()]
        for target in targets:
            original = target.read_bytes()
            target.write_bytes(b"tampered")
            for function in (select_release, read_selected_release):
                with self.subTest(target=target.name, operation=function.__name__), self.assertRaises(ValueError):
                    self.invoke(function, identity=identity)
            self.assertEqual(self.pointer(), before)
            target.write_bytes(original)
        self.window_file().unlink()
        with self.assertRaises(FileNotFoundError):
            self.invoke(select_release, identity=identity)
        self.assertEqual(self.pointer(), before)

    def test_release_and_pointer_tampering_never_reset_or_overwrite(self):
        identity = self.invoke(publish_release)
        self.invoke(select_release, identity=identity)
        release = self.root / "releases" / (identity + ".json")
        good_record, good_pointer = release.read_bytes(), self.pointer()
        release.write_bytes(b"{}")
        for function in (publish_release, select_release, read_selected_release):
            with self.assertRaises(ValueError):
                self.invoke(function, identity=identity)
        self.assertEqual(release.read_bytes(), b"{}")
        self.assertEqual(self.pointer(), good_pointer)
        release.write_bytes(good_record)
        for bad in (b"{", b"[" * 2_000 + b"]" * 2_000, good_pointer.replace(b'"generation":1', b'"generation":2')):
            (self.root / "active.json").write_bytes(bad)
            with self.assertRaises(ValueError):
                self.invoke(publish_release)
            self.assertEqual(self.pointer(), bad)
        (self.root / "active.json").unlink()
        with self.assertRaises(FileNotFoundError):
            self.invoke(publish_release)
        self.assertFalse((self.root / "active.json").exists())

    def test_snapshot_must_match_all_ids_properties_vectors_and_schema(self):
        identity = self.invoke(publish_release)
        before = self.pointer()
        for change in ("missing", "extra", "duplicate", "id", "property", "vector", "extra_field", "pilot", "config"):
            observed, schema = deepcopy(self.first["observed"]), deepcopy(self.first["schema"])
            if change == "missing": observed = []
            elif change == "extra": observed.append(deepcopy(observed[0]))
            elif change == "duplicate":
                second = self.candidate("more than one", records=self.first["records"] +
                                        [(observation(b"<p>Other synthetic source</p>"), b"<p>Other synthetic source</p>")])
                observed, schema = deepcopy(second["observed"]), deepcopy(second["schema"])
                observed[1] = deepcopy(observed[0])
                with self.assertRaises(ValueError): self.invoke(publish_release, second, observed=observed)
                continue
            elif change == "id": observed[0]["id"] = "not-an-id"
            elif change == "property": observed[0]["properties"]["ticker"] = "ASTS"
            elif change == "vector": observed[0]["vector"] = [0.0, 1.0] + [0.0] * 382
            elif change == "extra_field": observed[0]["unverified"] = True
            elif change == "pilot": schema["class"] = "MarketLensPilotV1"
            else: schema["vectorIndexConfig"]["distance"] = "dot"
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.invoke(select_release, identity=identity, observed=observed, schema=schema)
            self.assertEqual(self.pointer(), before)
        changed_schema = deepcopy(self.first["schema"])
        changed_schema["description_extra"] = "changed snapshot metadata"
        with self.assertRaises(ValueError):
            self.invoke(select_release, identity=identity, schema=changed_schema)

    def test_metadata_conflict_and_unstaged_draft_cannot_publish(self):
        raw = self.first["records"][0][1]
        records = self.first["records"] + [(observation(raw, report_date="2025-06-30"), raw)]
        draft_hash = stage_draft(self.root, records, self.encoder, max_draft_bytes=1_000_000)
        conflicting = {**self.first, "records": records, "draft_hash": draft_hash}
        with self.assertRaisesRegex(ValueError, "Conflicting"):
            self.invoke(publish_release, conflicting)
        missing = {**self.first, "draft_hash": "a" * 64}
        with self.assertRaises(ValueError):
            self.invoke(publish_release, missing)
        with self.assertRaises(ValueError):
            self.invoke(publish_release, {**self.first, "records": self.first["records"] * 4})
        self.assertFalse((self.root / "releases").exists())

    def test_failed_writes_leave_complete_old_pointer_and_no_selected_orphan(self):
        first_id = self.invoke(publish_release)
        self.invoke(select_release, identity=first_id)
        second = self.candidate("second")
        second_id = self.invoke(publish_release, second)
        before = self.pointer()
        for target in ("os.replace", "_temporary"):
            with patch("marketlens_ingest.lifecycle." + target, side_effect=OSError("simulated interruption")):
                with self.assertRaises(OSError):
                    self.invoke(select_release, second, second_id)
            self.assertEqual(self.pointer(), before)
            self.assertEqual(self.invoke(read_selected_release)["selection"]["active"], first_id)
        actual_fsync = os.fsync
        def fail_file_fsync(descriptor):
            if stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise OSError("file fsync failed before replacement")
            return actual_fsync(descriptor)
        with patch("marketlens_ingest.lifecycle.os.fsync", side_effect=fail_file_fsync):
            with self.assertRaises(OSError):
                self.invoke(select_release, second, second_id)
        self.assertEqual(self.pointer(), before)
        orphan = self.root / "releases" / (".release-" + "a" * 32)
        orphan.write_bytes(b"partial")
        orphan.chmod(0o600)
        self.assertEqual(self.invoke(read_selected_release)["selection"]["active"], first_id)
        with self.assertRaises(ValueError): self.invoke(select_release, second, orphan.name)

    def test_failed_record_publication_is_unselected_and_retry_is_idempotent(self):
        first_id = self.invoke(publish_release)
        self.invoke(select_release, identity=first_id)
        before = self.pointer()
        second = self.candidate("second")
        with patch("marketlens_ingest.lifecycle.os.link", side_effect=OSError("interrupted record")):
            with self.assertRaises(OSError): self.invoke(publish_release, second)
        self.assertEqual(self.pointer(), before)
        self.assertEqual(len(list((self.root / "releases").iterdir())), 1)
        second_id = self.invoke(publish_release, second)
        self.assertEqual(self.invoke(publish_release, second), second_id)
        self.assertEqual(self.pointer(), before)

    def test_post_replace_fsync_failure_is_explicitly_uncertain_and_recoverable(self):
        first_id = self.invoke(publish_release)
        self.invoke(select_release, identity=first_id)
        second = self.candidate("second")
        second_id = self.invoke(publish_release, second)
        actual_fsync, root_inode = os.fsync, self.root.stat().st_ino
        def fail_root(descriptor):
            if os.fstat(descriptor).st_ino == root_inode: raise OSError("directory fsync failed")
            return actual_fsync(descriptor)
        with patch("marketlens_ingest.lifecycle.os.fsync", side_effect=fail_root):
            with self.assertRaises(SelectionUncertainError): self.invoke(select_release, second, second_id)
        selected = self.invoke(read_selected_release, second)
        self.assertEqual(selected["selection"]["active"], second_id)
        self.assertEqual(selected["selection"]["previous"], first_id)
        self.assertEqual(self.invoke(select_release, second, second_id), selected)

    def test_missing_previous_and_changed_rollback_vectors_preserve_current(self):
        first_id = self.invoke(publish_release)
        self.invoke(select_release, identity=first_id)
        second = self.candidate("second")
        second_id = self.invoke(publish_release, second)
        self.invoke(select_release, second, second_id)
        before = self.pointer()
        vector = self.window_file()
        original = vector.read_bytes()
        vector.write_bytes(b"{}")
        with self.assertRaises(ValueError): self.invoke(rollback_release)
        self.assertEqual(self.pointer(), before)
        vector.write_bytes(original)
        (self.root / "releases" / (first_id + ".json")).unlink()
        with self.assertRaises(FileNotFoundError): self.invoke(rollback_release)
        self.assertEqual(self.pointer(), before)

    def test_symlinks_hardlinks_fifo_and_public_files_are_rejected(self):
        identity = self.invoke(publish_release)
        self.invoke(select_release, identity=identity)
        stage = self.root / ("draft-" + self.first["draft_hash"])
        targets = [self.root / "active.json", self.root / "releases" / (identity + ".json"),
                   self.root / ".draft.lock", stage / "windows.json", self.window_file()]
        for target in targets:
            original = target.read_bytes()
            for kind in ("symlink", "hardlink", "fifo", "public"):
                with self.subTest(target=target.name, kind=kind):
                    other = self.base / "other"
                    if kind == "symlink":
                        target.rename(other)
                        target.symlink_to(other)
                    elif kind == "hardlink": os.link(target, other)
                    elif kind == "fifo":
                        target.unlink()
                        os.mkfifo(target, 0o600)
                    else: target.chmod(0o644)
                    try:
                        with self.assertRaises((OSError, ValueError)):
                            self.invoke(read_selected_release)
                    finally:
                        if kind == "symlink":
                            target.unlink()
                            other.rename(target)
                        elif kind == "hardlink": other.unlink()
                        elif kind == "fifo":
                            target.unlink()
                            target.write_bytes(original)
                            target.chmod(0o600)
                        else: target.chmod(0o600)
        for directory in (self.root, self.cache, stage, self.root / "releases", stage / "raw"):
            with self.subTest(directory=directory.name):
                other = directory.with_name(directory.name + "-real")
                directory.rename(other)
                directory.symlink_to(other, target_is_directory=True)
                try:
                    with self.assertRaises((OSError, ValueError)): self.invoke(read_selected_release)
                finally:
                    directory.unlink()
                    other.rename(directory)

    def test_invalid_paths_pilot_overlap_and_busy_lock_fail_before_writing(self):
        for value in ("relative", str(self.root / ".." / "library"), "\0", self.base / "missing",
                      "/" + str(self.root)):
            with self.subTest(value=str(value)), self.assertRaises((ValueError, OSError)):
                self.invoke(publish_release, directory=value)
        fake_module = self.base / "repo" / "marketlens_ingest" / "lifecycle.py"
        pilot = fake_module.parent.parent / "evaluation" / "filing_corpus" / "local"
        pilot.mkdir(parents=True, mode=0o700)
        with patch("marketlens_ingest.lifecycle.__file__", str(fake_module)):
            for value in (pilot, pilot / "child", pilot.parent, "/" + str(pilot)):
                with self.subTest(pilot=str(value)), self.assertRaises(ValueError):
                    self.invoke(publish_release, directory=value)
            with self.assertRaises(ValueError): self.invoke(publish_release, cache=pilot)
        self.assertEqual(list(pilot.iterdir()), [])
        with (self.root / ".draft.lock").open("r+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(ValueError, "reader or writer"): self.invoke(publish_release)
        self.assertFalse((self.root / "releases").exists())

    def test_pilot_inode_alias_and_incomplete_initialization_fail_closed(self):
        fake_module = self.base / "repo" / "marketlens_ingest" / "lifecycle.py"
        pilot = fake_module.parent.parent / "evaluation" / "filing_corpus" / "local"
        pilot.mkdir(parents=True, mode=0o700)
        actual_open = os.open
        def alias_open(name, flags, *args, **kwargs):
            if name == "pilot-alias":
                # Model an alternate filesystem spelling with the same inode.
                return actual_open(pilot, flags)
            return actual_open(name, flags, *args, **kwargs)
        with patch("marketlens_ingest.lifecycle.__file__", str(fake_module)), \
                patch("marketlens_ingest.lifecycle.os.open", side_effect=alias_open):
            with self.assertRaisesRegex(ValueError, "fixed pilot"):
                self.invoke(publish_release, directory=self.base / "pilot-alias" / "child")
        self.assertEqual(list(pilot.iterdir()), [])
        (self.root / "releases").mkdir(mode=0o700)
        with self.assertRaises(FileNotFoundError): self.invoke(publish_release)
        self.assertFalse((self.root / "active.json").exists())

    def test_byte_budget_incomplete_stage_and_encoder_change_are_checked(self):
        class NoTokens(FakeEncoder):
            def tokens(self, text): raise AssertionError("Byte cap must precede tokenization")
        with self.assertRaises(ValueError):
            self.invoke(publish_release, max_draft_bytes=1, encoder=NoTokens())
        identity = self.invoke(publish_release)
        different = FakeEncoder()
        different.identity = {**different.identity, "artifact_manifest_sha256": "another encoder"}
        with self.assertRaises(ValueError): self.invoke(select_release, identity=identity, encoder=different)
        stage = self.root / ("draft-" + self.first["draft_hash"])
        extra = stage / (".stage-" + "b" * 32)
        extra.write_bytes(b"incomplete")
        with self.assertRaises(ValueError): self.invoke(select_release, identity=identity)
        extra.unlink()
        (stage / "passages.json").unlink()
        with self.assertRaises(ValueError): self.invoke(select_release, identity=identity)


if __name__ == "__main__":
    unittest.main()
