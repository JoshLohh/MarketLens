"""Collect unverified Inline XBRL context and unit resources from supplied HTML.

This parser does not turn tagged values into financial facts.  Context, unit,
period, dimensions, HTML visibility and table headers require reconciliation.
"""

from __future__ import annotations

from html.parser import HTMLParser
import re

from .catalog import verify_observation


_ROOTS = {"xbrli:context": "context", "xbrli:unit": "unit"}
_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
MAX_RESOURCES = 20_000
MAX_ELEMENTS = 200_000
MAX_DEPTH = 64
MAX_ELEMENT_CHARS = 20_000


class _ResourceParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.resources = []
        self.ids = set()
        self.stack = []
        self.current = None
        self.element_count = 0

    def handle_starttag(self, tag, attrs):
        if not self.stack and tag not in _ROOTS:
            return
        attributes = dict(attrs)
        if len(attributes) != len(attrs) or any(value is None or len(value) > 256 for value in attributes.values()):
            raise ValueError("Duplicate or invalid XBRL resource attribute")
        if not self.stack:
            identifier = attributes.get("id")
            if (not isinstance(identifier, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,256}", identifier)
                    or identifier in self.ids or len(self.resources) >= MAX_RESOURCES):
                raise ValueError("Missing, duplicate or excessive XBRL resource identity")
            self.ids.add(identifier)
            self.current = {"id": identifier, "kind": _ROOTS[tag], "elements": [],
                            "validation_status": "not_performed"}
        elif tag in _ROOTS or tag in _VOID:
            raise ValueError("Unsupported nested XBRL resource structure")
        if len(self.stack) >= MAX_DEPTH:
            raise ValueError("XBRL resource nesting exceeds the limit")
        self.element_count += 1
        if self.element_count > MAX_ELEMENTS:
            raise ValueError("XBRL resource elements exceed the limit")
        self.stack.append({"tag": tag, "attributes": attributes, "parts": [], "chars": 0})

    def handle_endtag(self, tag):
        if not self.stack:
            return
        if self.stack[-1]["tag"] != tag:
            raise ValueError("Malformed XBRL resource structure")
        node = self.stack.pop()
        path = [item["tag"] for item in self.stack] + [tag]
        self.current["elements"].append({"path": path, "attributes": node["attributes"],
                                         "text": " ".join("".join(node["parts"]).split())})
        if not self.stack:
            self.resources.append(self.current)
            self.current = None

    def handle_data(self, data):
        if self.stack:
            node = self.stack[-1]
            node["chars"] += len(data)
            if node["chars"] > MAX_ELEMENT_CHARS:
                raise ValueError("XBRL resource text exceeds the limit")
            node["parts"].append(data)

    def finish(self):
        if self.stack or self.current is not None:
            raise ValueError("Incomplete XBRL resource structure")


def extract_resource_candidates(raw: bytes, observation: dict) -> list[dict]:
    """Collect bounded source-bound context/unit candidates, without validating them."""
    verify_observation(observation, raw)
    parser = _ResourceParser()
    parser.feed(raw.decode("utf-8", errors="replace"))
    parser.close()
    parser.finish()
    return [{**resource, "document_id": observation["document_id"], "version_id": observation["version_id"],
             "ticker": observation["ticker"]} for resource in parser.resources]
