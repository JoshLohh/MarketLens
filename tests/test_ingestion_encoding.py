"""Cache reuse and encoding failure checks with a fake local encoder."""

from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

from marketlens_ingest.encoding import encode_draft_windows, plan_draft_encoding
from marketlens_ingest.embeddings import load_cached_vector
from marketlens_ingest.release import draft_release
from test_ingestion_release import FakeEncoder, observation


class CountingEncoder(FakeEncoder):
    def __init__(self):
        self.calls = []
        self.bad = False

    def encode_ids(self, windows):
        self.calls.append(deepcopy(windows))
        return [[0.0] * 384 if self.bad else [1.0] + [0.0] * 383 for _ in windows]


class EncodingTests(unittest.TestCase):
    def setUp(self):
        self.raw = b"<p>Synthetic revenue increased.</p>"
        self.records = [(observation(self.raw), self.raw)]
        self.encoder = CountingEncoder()
        self.draft = draft_release(self.records, self.encoder)

    def test_encodes_exact_token_ids_then_reuses_cache_without_inference(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            plan = plan_draft_encoding(self.draft, self.records, self.encoder, root,
                                        max_new_windows=10, max_cache_bytes=100_000)
            self.assertEqual(self.encoder.calls, [])
            self.assertEqual(plan["missing_windows"], len(self.draft["windows"]))
            first = encode_draft_windows(self.draft, self.records, self.encoder, root,
                                          max_new_windows=10, max_cache_bytes=100_000)
            self.assertEqual(self.encoder.calls[0], [window["token_ids"] for window in self.draft["windows"]])
            self.assertEqual(first["stored_windows"], len(self.draft["windows"]))
            again = encode_draft_windows(self.draft, self.records, self.encoder, root,
                                          max_new_windows=0, max_cache_bytes=100_000)
            self.assertEqual(again["encoded_windows"], 0)
            self.assertEqual(again["reused_windows"], first["stored_windows"])
            self.assertEqual(len(self.encoder.calls), 1)

    def test_limits_stop_before_inference_and_invalid_vectors_are_not_saved(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for windows, budget in ((0, 100_000), (10, 1)):
                with self.assertRaises(ValueError):
                    encode_draft_windows(self.draft, self.records, self.encoder, root,
                                          max_new_windows=windows, max_cache_bytes=budget)
            self.assertEqual(self.encoder.calls, [])
            self.encoder.bad = True
            with self.assertRaises(ValueError):
                encode_draft_windows(self.draft, self.records, self.encoder, root,
                                      max_new_windows=10, max_cache_bytes=100_000)
            self.assertIsNone(load_cached_vector(root, self.draft["windows"][0]))

    def test_changed_encoder_identity_is_rejected_after_inference(self):
        class ChangingEncoder(CountingEncoder):
            identity = deepcopy(FakeEncoder.identity)

            def encode_ids(encoder_self, windows):
                result = super().encode_ids(windows)
                encoder_self.identity = {**encoder_self.identity, "artifact_manifest_sha256": "changed"}
                return result
        encoder = ChangingEncoder()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self.assertRaises(ValueError):
                encode_draft_windows(self.draft, self.records, encoder, root,
                                      max_new_windows=10, max_cache_bytes=100_000)
            self.assertIsNone(load_cached_vector(root, self.draft["windows"][0]))

    def test_retry_reuses_batches_saved_before_a_later_encoding_failure(self):
        revised_raw = b"<p>Revised synthetic revenue.</p>"
        records = self.records + [(observation(revised_raw), revised_raw)]

        class FailSecondBatch(CountingEncoder):
            fail = True

            def encode_ids(encoder_self, windows):
                if encoder_self.fail and len(encoder_self.calls) == 1:
                    raise RuntimeError("Synthetic model failure")
                return super().encode_ids(windows)

        encoder = FailSecondBatch()
        draft = draft_release(records, encoder)
        self.assertEqual(len(draft["windows"]), 2)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self.assertRaises(RuntimeError):
                encode_draft_windows(draft, records, encoder, root, max_new_windows=2,
                                      max_cache_bytes=100_000, batch_size=1)
            encoder.fail = False
            retry = encode_draft_windows(draft, records, encoder, root, max_new_windows=1,
                                         max_cache_bytes=100_000, batch_size=1)
            self.assertEqual(retry["reused_windows"], 1)
            self.assertEqual(retry["encoded_windows"], 1)
            self.assertEqual(len(encoder.calls), 2)
