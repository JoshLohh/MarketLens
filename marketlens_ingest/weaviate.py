"""Read a complete operational Weaviate snapshot over the existing local transport.

No writes, collection creation or release activation are implemented here.
The real transport is fixed to loopback by the bot adapter.
"""

from __future__ import annotations

import json
import math
import re
import struct
from uuid import UUID

from .collection import INT_FIELDS, TEXT_FIELDS, collection_name
from .embeddings import MAX_WINDOWS, _vector_bytes
from .lexical import DraftScope


class OperationalReader:
    """Read one hash-bound operational collection; never select the pilot."""

    def __init__(self, identity: str, api_key: str = "", *, transport=None):
        self.name = collection_name(identity)
        self.description = "marketlens-operational:" + identity
        if transport is None:
            from marketlens_bot.weaviate_client import WeaviateClient
            transport = WeaviateClient(api_key)
        self._transport = transport

    def schema(self) -> dict:
        schema = self._transport._request("/v1/schema/" + self.name)
        if (not isinstance(schema, dict) or schema.get("class") != self.name
                or schema.get("description") != self.description):
            raise ValueError("Operational collection identity mismatch")
        return schema

    def _query(self, query: str, operation: str):
        response = self._transport._request("/v1/graphql", data={"query": query})
        if not isinstance(response, dict) or response.get("errors"):
            raise ValueError("Operational collection query failed")
        try:
            result = response["data"][operation][self.name]
        except (KeyError, TypeError):
            raise ValueError("Invalid operational collection response") from None
        if not isinstance(result, list) or any(not isinstance(item, dict) for item in result):
            raise ValueError("Invalid operational collection response")
        return result

    def _count(self) -> int:
        rows = self._query("{ Aggregate { " + self.name + " { meta { count } } } }", "Aggregate")
        try:
            count = rows[0]["meta"]["count"] if len(rows) == 1 else None
        except (KeyError, TypeError):
            raise ValueError("Invalid operational collection count") from None
        if type(count) is not int or not 0 <= count <= MAX_WINDOWS:
            raise ValueError("Invalid operational collection count")
        return count

    def read_snapshot(self) -> tuple[dict, list[dict]]:
        """Read pages and require unique IDs and stable matching counts.

        The returned snapshot still needs source/vector verification. A stable
        count cannot prove that an independently mutating service was quiescent.
        """
        schema = self.schema()
        before = self._count()
        records, seen, after = [], set(), None
        fields = " ".join(TEXT_FIELDS + INT_FIELDS)
        while True:
            cursor = "" if after is None else ", after: " + json.dumps(after)
            rows = self._query("{ Get { " + self.name + "(limit: 128" + cursor + ") { " + fields +
                               " _additional { id vector } } } }", "Get")
            if len(rows) > 128:
                raise ValueError("Operational collection page is too large")
            for row in rows:
                extra = row.get("_additional")
                ident = extra.get("id") if isinstance(extra, dict) else None
                try:
                    canonical = str(UUID(ident)) if isinstance(ident, str) else None
                except ValueError:
                    canonical = None
                if canonical is None or canonical != ident or ident in seen:
                    raise ValueError("Invalid or duplicate operational window ID")
                seen.add(ident)
                records.append({"id": ident, "vector": extra.get("vector"),
                                "properties": {field: row.get(field) for field in TEXT_FIELDS + INT_FIELDS}})
                if len(records) > MAX_WINDOWS:
                    raise ValueError("Operational collection exceeds the window cap")
            if len(rows) < 128:
                break
            next_after = records[-1]["id"]
            if next_after == after:
                raise ValueError("Operational collection cursor did not advance")
            after = next_after
        if self._count() != before or len(records) != before:
            raise ValueError("Operational collection listing is incomplete or changed")
        return schema, records

    def search_candidates(self, scope: DraftScope, query_vector, *, expected_count: int) -> list[dict]:
        """Read raw, unverified scoped near-vector candidates from local Weaviate.

        A caller must independently validate the draft scope, all returned
        properties/vectors/distances, and completeness before using the results.
        """
        if (not isinstance(scope, DraftScope) or scope.ticker not in ("NBIS", "IREN", "ASTS")
                or not isinstance(scope.draft_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", scope.draft_sha256)
                or not isinstance(scope.version_ids, tuple) or not 1 <= len(scope.version_ids) <= 3
                or any(not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value)
                       for value in scope.version_ids)
                or len(scope.version_ids) != len(set(scope.version_ids))
                or type(expected_count) is not int or not 1 <= expected_count <= MAX_WINDOWS):
            raise ValueError("Invalid scoped vector query")
        vector = list(struct.unpack("<384f", _vector_bytes(query_vector)))
        version_filters = ["{path: [\"versionId\"], operator: Equal, valueText: " + json.dumps(value) + "}"
                           for value in scope.version_ids]
        version_filter = (version_filters[0] if len(version_filters) == 1 else
                          "{operator: Or, operands: [" + ", ".join(version_filters) + "]}")
        filters = ("{operator: And, operands: [{path: [\"ticker\"], operator: Equal, valueText: " +
                   json.dumps(scope.ticker) + "}, " + version_filter + "]}")
        fields = " ".join(TEXT_FIELDS + INT_FIELDS)
        records, seen = [], set()
        while len(records) < expected_count:
            limit = min(128, expected_count - len(records))
            query = ("{ Get { " + self.name + "(limit: " + str(limit) + ", offset: " + str(len(records)) +
                     ", nearVector: {vector: " + json.dumps(vector, allow_nan=False) + "}, where: " + filters +
                     ") { " + fields + " _additional { id distance vector } } } }")
            rows = self._query(query, "Get")
            if len(rows) != limit:
                raise ValueError("Scoped vector query returned an incomplete page")
            for row in rows:
                extra = row.get("_additional")
                ident = extra.get("id") if isinstance(extra, dict) else None
                distance = extra.get("distance") if isinstance(extra, dict) else None
                try:
                    canonical = str(UUID(ident)) if isinstance(ident, str) else None
                except ValueError:
                    canonical = None
                if (canonical is None or canonical != ident or ident in seen
                        or type(distance) not in (int, float) or not math.isfinite(distance)
                        or not -1e-5 <= distance <= 2 + 1e-5):
                    raise ValueError("Invalid or duplicate scoped vector result")
                seen.add(ident)
                records.append({"id": ident, "distance": float(distance), "vector": extra.get("vector"),
                                "properties": {field: row.get(field) for field in TEXT_FIELDS + INT_FIELDS}})
        return records
