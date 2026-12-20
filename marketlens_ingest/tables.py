"""Collect table coordinates for later visibility and fact reconciliation.

These records are extraction candidates only: they are not validated financial
facts and do not establish rendered visibility, reporting period, unit, basis,
or citation. CSS stylesheets and classes are not evaluated.
"""

from __future__ import annotations

from html.parser import HTMLParser
import re

from .catalog import verify_observation


_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
_SKIP = {"head", "script", "style", "noscript", "ix:hidden"}
_FACT_ATTRIBUTES = {"name", "contextref", "unitref", "decimals", "scale", "sign", "format", "continuedat"}
MAX_TABLES = 500
MAX_ROWS = 20_000
MAX_CELLS = 100_000
MAX_CELL_CHARS = 20_000


def _text(parts: list[str]) -> str:
    return " ".join("".join(parts).split())


class _TableParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tables = []
        self.table = None
        self.row = None
        self.cell = None
        self.fact = None
        self.skip_stack = []
        self.nested_tables = 0
        self.row_count = 0
        self.cell_count = 0

    def handle_starttag(self, tag, attrs):
        if self.nested_tables:
            if tag == "table":
                self.nested_tables += 1
            return
        attributes = dict(attrs)
        if self.table is not None and len(attributes) != len(attrs):
            self.table["ambiguous_structure"] = True
        if self.skip_stack:
            if tag not in _VOID:
                self.skip_stack.append(tag)
            return
        style = attributes.get("style") or ""
        hidden = (tag in _SKIP or "hidden" in attributes or (attributes.get("aria-hidden") or "").lower() == "true"
                  or bool(re.search(r"(?:display\s*:\s*none|visibility\s*:\s*hidden|"
                                    r"opacity\s*:\s*0(?:\.0+)?\s*(?:;|$))", style, re.I)))
        if hidden:
            if tag not in _VOID:
                self.skip_stack.append(tag)
            return
        if tag == "table":
            if self.table is not None:
                self.table["ambiguous_structure"] = True
                self.nested_tables = 1
                return
            if len(self.tables) >= MAX_TABLES:
                raise ValueError("Table count exceeds the extraction limit")
            self.table = {"table_index": len(self.tables), "rows": [], "ambiguous_structure": False,
                          "header_context_verified": False, "visibility_verified": False}
        elif tag == "tr" and self.table is not None:
            if self.row is not None:
                self.table["ambiguous_structure"] = True
                self._finish_row()
            self.row_count += 1
            if self.row_count > MAX_ROWS:
                raise ValueError("Row count exceeds the extraction limit")
            self.row = {"row_index": len(self.table["rows"]), "cells": []}
        elif tag in {"td", "th"} and self.table is not None and self.row is None:
            self.table["ambiguous_structure"] = True
        elif tag in {"td", "th"} and self.row is not None:
            if self.cell is not None:
                self.table["ambiguous_structure"] = True
                self._finish_cell()
            self.cell_count += 1
            if self.cell_count > MAX_CELLS:
                raise ValueError("Cell count exceeds the extraction limit")
            if attributes.get("rowspan", "1") != "1" or attributes.get("colspan", "1") != "1":
                self.table["ambiguous_structure"] = True
            self.cell = {"cell_index": len(self.row["cells"]), "tag": tag, "parts": [], "facts": []}
        elif tag == "ix:nonfraction" and self.cell is not None:
            if self.fact is not None:
                self.table["ambiguous_structure"] = True
                return
            selected = {key: value for key, value in attributes.items() if key in _FACT_ATTRIBUTES}
            if any(value is None or len(value) > 256 for value in selected.values()):
                self.table["ambiguous_structure"] = True
                return
            self.fact = {"attributes": selected, "parts": []}
        elif tag in {"br", "p", "div"} and self.cell is not None:
            self.cell["parts"].append(" ")
            if self.fact is not None:
                self.fact["parts"].append(" ")

    def handle_endtag(self, tag):
        if self.nested_tables:
            if tag == "table":
                self.nested_tables -= 1
            return
        if self.skip_stack:
            if tag == self.skip_stack[-1]:
                self.skip_stack.pop()
            return
        if tag == "ix:nonfraction" and self.fact is not None:
            self._finish_fact()
        elif tag in {"td", "th"} and self.cell is not None:
            self._finish_cell()
        elif tag == "tr" and self.row is not None:
            self._finish_row()
        elif tag == "table" and self.table is not None:
            if self.row is not None or self.cell is not None:
                self.table["ambiguous_structure"] = True
                self._finish_row()
            self.tables.append(self.table)
            self.table = None

    def handle_data(self, data):
        if not self.skip_stack and not self.nested_tables and self.cell is not None:
            self.cell["parts"].append(data)
            if self.fact is not None:
                self.fact["parts"].append(data)

    def _finish_fact(self):
        self.cell["facts"].append({"attributes": self.fact["attributes"], "candidate_text": _text(self.fact["parts"])})
        self.fact = None

    def _finish_cell(self):
        if self.cell is None:
            return
        if self.fact is not None:
            self.table["ambiguous_structure"] = True
            self.fact = None
        value = _text(self.cell.pop("parts"))
        if len(value) > MAX_CELL_CHARS:
            raise ValueError("Table cell exceeds the extraction limit")
        self.cell["text"] = value
        self.row["cells"].append(self.cell)
        self.cell = None

    def _finish_row(self):
        if self.row is None:
            return
        if self.cell is not None:
            self.table["ambiguous_structure"] = True
            self._finish_cell()
        self.table["rows"].append(self.row)
        self.row = None

    def finish(self):
        if self.table is not None or self.nested_tables or self.skip_stack:
            raise ValueError("Incomplete or ambiguous HTML structure")


def extract_table_candidates(raw: bytes, observation: dict) -> list[dict]:
    """Collect bounded, unverified table candidates tied to one source version."""
    verify_observation(observation, raw)
    parser = _TableParser()
    parser.feed(raw.decode("utf-8", errors="replace"))
    parser.close()
    parser.finish()
    return [{**table, "document_id": observation["document_id"], "version_id": observation["version_id"],
             "ticker": observation["ticker"], "fact_validation": "not_performed"} for table in parser.tables]
