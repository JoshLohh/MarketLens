"""Stage 1 software rules: fake query encoding with synthetic selected releases."""

from copy import deepcopy
import hashlib
import unittest
from unittest.mock import patch

from marketlens_ingest.embeddings import _canonical
from marketlens_ingest.encoding import encode_local_query
from test_ingestion_release import FakeEncoder
import test_ingestion_selected_hybrid as fixtures


class FakeQueryEncoder(FakeEncoder):
    """Record literal query calls and return a known synthetic vector."""

    def __init__(self):
        self.identity = deepcopy(self.identity)
        self.queries = []
        self.vector = list(fixtures.X)
        self.query_text = None
        self.query_tokens = None

    def tokens(self, text):
        if text == self.query_text:
            return self.query_tokens
        return super().tokens(text)

    def encode_query(self, question):
        self.queries.append(question)
        return self.vector


class QueryEncodingTests(unittest.TestCase):
    def setUp(self):
        self.encoder = FakeQueryEncoder()
        self.identity = _canonical(self.encoder.identity)

    def encode(self, question="revenue"):
        return encode_local_query(question, self.encoder, encoder_identity=self.identity)

    def test_exact_unicode_and_whitespace_are_bound_and_vector_is_frozen(self):
        question = "  revenue café\n"
        result = self.encode(question)
        self.assertEqual(self.encoder.queries, [question])
        self.assertEqual(result["question_sha256"], hashlib.sha256(question.encode("utf-8")).hexdigest())
        self.assertEqual(result["encoder_sha256"], hashlib.sha256(self.identity).hexdigest())
        self.assertIsInstance(result["vector"], tuple)
        self.encoder.vector[0] = 0.0
        self.assertEqual(result["vector"], tuple(fixtures.X))

    def test_byte_boundary_and_token_boundary_are_inclusive(self):
        for question in ("é" * 1_000, "q" * 2_000):
            self.encoder.query_text = question
            self.encoder.query_tokens = list(range(self.encoder.content_limit))
            self.encode(question)
        self.assertEqual(len(self.encoder.queries), 2)
        self.encoder.queries.clear()
        for question in ("é" * 1_001, "q" * 2_001, "", " \n", None, "\ud800"):
            with self.subTest(question=repr(question)), self.assertRaises(ValueError):
                self.encode(question)
        self.assertEqual(self.encoder.queries, [])

    def test_bad_or_over_capacity_tokens_stop_before_inference(self):
        self.encoder.query_text = "revenue"
        for tokens in ([], (), None, [True], [-1], [1.0], ["1"], list(range(255))):
            self.encoder.query_tokens = tokens
            with self.subTest(tokens=repr(tokens)[:40]), self.assertRaises(ValueError):
                self.encode()
        self.assertEqual(self.encoder.queries, [])

    def test_missing_methods_wrong_identity_and_changed_capacity_stop_before_inference(self):
        for field, value in (("encode_query", None), ("tokens", None),
                             ("content_limit", True), ("content_limit", 255),
                             ("content_limit", 0), ("identity", {"content_limit": 254})):
            with self.subTest(field=field, value=value), patch.object(self.encoder, field, value):
                with self.assertRaises(ValueError):
                    self.encode()
        self.assertEqual(self.encoder.queries, [])

    def test_identity_and_capacity_mutation_during_tokenization_or_inference_are_rejected(self):
        for method in ("tokens", "encode_query"):
            for field in ("identity", "content_limit"):
                self.setUp()
                original = getattr(self.encoder, method)

                def mutate(question):
                    result = original(question)
                    if field == "identity":
                        self.encoder.identity["artifact_manifest_sha256"] = "changed"
                    else:
                        self.encoder.content_limit = 255
                    return result

                with self.subTest(method=method, field=field), patch.object(self.encoder, method, mutate):
                    with self.assertRaises(ValueError):
                        self.encode()
                self.assertEqual(len(self.encoder.queries), int(method == "encode_query"))

    def test_invalid_vectors_and_encoder_failures_have_no_fallback(self):
        invalid = [None, [], fixtures.X[:-1], [0.0] * 384, [2.0] + [0.0] * 383,
                   [True] + [0.0] * 383, [float("nan")] + [0.0] * 383,
                   [float("inf")] + [0.0] * 383, ["1"] + [0.0] * 383]
        for vector in invalid:
            self.encoder.vector = vector
            with self.subTest(vector=repr(vector)[:35]), self.assertRaises(ValueError):
                self.encode()
        for method in ("tokens", "encode_query"):
            with patch.object(self.encoder, method, side_effect=RuntimeError("synthetic failure")):
                with self.assertRaisesRegex(RuntimeError, "synthetic failure"):
                    self.encode()

    def test_identity_change_while_copying_the_vector_is_rejected(self):
        encoder = self.encoder

        class MutatingVector(list):
            def __iter__(self):
                encoder.identity["artifact_manifest_sha256"] = "changed"
                return super().__iter__()

        self.encoder.vector = MutatingVector(fixtures.X)
        with self.assertRaises(ValueError):
            self.encode()


class SelectedReleaseLocalQueryTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.SelectedReleaseHybridTests()
        self.addCleanup(self.fixture.doCleanups)
        with patch.object(fixtures, "FakeEncoder", FakeQueryEncoder):
            self.fixture.setUp()
        self.encoder = self.fixture.encoder
        self.session = self.fixture.open()

    def search(self, question="revenue", **options):
        return self.session.search_with_local_query("IREN", question, **options)

    def test_automatic_and_supplied_vector_evidence_are_byte_identical(self):
        for question in ("revenue", "  café revenue\n"):
            manual = self.session.search("IREN", question, self.fixture.query(question), limit=3)
            automatic = self.search(question, limit=3)
            self.assertEqual(_canonical(automatic), _canonical(manual))
            self.fixture.check_result(automatic)
        self.assertEqual(self.encoder.queries, ["revenue", "  café revenue\n"])

    def test_scope_and_request_limits_are_rejected_before_inference(self):
        invalid = [{"limit": value} for value in (True, 0, 2, 11)]
        invalid += [{"max_bytes": value} for value in (True, 0, 1, 16_001)]
        invalid += [{"period": "2025"}, {"accession": "latest"},
                    {"version_ids": ("a" * 64,)},
                    {"version_ids": (self.fixture.sources[2][0]["version_id"],)}]
        for options in invalid:
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.search(**options)
        for question in ("", " " * 10, "q" * 2_001, "\ud800"):
            with self.assertRaises(ValueError):
                self.search(question)
        for ticker in (None, "UNKNOWN", "NBIS"):
            with self.assertRaises(ValueError):
                self.session.search_with_local_query(ticker, "revenue")
        self.assertEqual(self.encoder.queries, [])

    def test_requested_source_scope_is_preserved(self):
        source = self.fixture.sources[1][0]
        result = self.search(version_ids=(source["version_id"],), accession=source["accession"])
        self.assertEqual(result["scope"]["version_ids"], [source["version_id"]])
        self.assertEqual(result["scope"]["accession"], source["accession"])
        self.assertEqual(len(result["evidence"]["passages"]), 1)
        self.assertIn("operations", result["evidence"]["passages"][0]["text"])
        self.fixture.check_result(result)

    def test_exact_minimum_envelope_budget_is_checked_before_inference(self):
        scope = self.session._scope("IREN", "revenue", None, None, None, 10, 16_000)
        _, provenance = self.session._query_vector("revenue", self.fixture.query())
        empty = self.session._pack_result(scope, {"scope": scope, "hits": [],
                    "status": "draft_evidence_only", "answer_permitted": False},
                    16_000, query=provenance)
        minimum = len(_canonical(empty))
        with self.assertRaises(ValueError):
            self.search(max_bytes=minimum - 1)
        self.assertEqual(self.encoder.queries, [])
        result = self.search(max_bytes=minimum)
        self.assertEqual(result["evidence"]["passages"], [])
        self.assertEqual(result, self.session.search("IREN", "revenue", self.fixture.query(),
                                                     max_bytes=minimum))
        self.fixture.check_result(result, max_bytes=minimum)

    def test_failure_or_identity_change_never_reaches_ranking(self):
        with patch("marketlens_ingest.retrieval.draft_lexical_search") as lexical:
            self.encoder.vector = [0.0] * 384
            with self.assertRaises(ValueError):
                self.search()
            with patch.object(self.encoder, "encode_query", side_effect=RuntimeError("synthetic failure")):
                with self.assertRaises(RuntimeError):
                    self.search()
            self.encoder.identity["artifact_manifest_sha256"] = "changed"
            with self.assertRaises(ValueError):
                self.search()
            lexical.assert_not_called()

    def test_session_remains_pinned_across_selection_and_rollback(self):
        before = self.search()
        replacement = self.fixture.candidate(self.fixture.sources[:1])
        self.fixture.select(replacement)
        self.assertEqual(self.search(), before)
        newer = self.fixture.open(replacement).search_with_local_query("IREN", "revenue")
        self.assertEqual(newer["release_sha256"], replacement["release_id"])
        self.fixture.select(rollback=True)
        self.assertEqual(self.search(), before)
        self.assertEqual(self.fixture.open().search_with_local_query("IREN", "revenue"), before)

    def test_search_makes_no_local_writes_or_service_calls(self):
        def snapshot():
            return {p.relative_to(self.fixture.base): (p.read_bytes(), p.stat().st_mtime_ns)
                    for p in self.fixture.base.rglob("*") if p.is_file()}

        before = snapshot()
        with patch("socket.socket", side_effect=AssertionError("network forbidden")):
            result = self.search(max_bytes=4_000)
        self.fixture.check_result(result, max_bytes=4_000)
        self.assertEqual(snapshot(), before)
        self.assertEqual(self.encoder.queries, ["revenue"])
