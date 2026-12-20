"""Link unverified inline fact candidates to same-document XBRL resources.

Matching references alone does not validate a number, reporting period, unit,
company, rendered visibility, table header, or citation. No checked financial
facts are produced by this module yet.
"""

from __future__ import annotations

from .tables import extract_table_candidates
from .xbrl import extract_resource_candidates


def link_fact_candidates(raw: bytes, observation: dict) -> dict:
    """Link candidate context/unit IDs within one verified document version."""
    tables = extract_table_candidates(raw, observation)
    resources = extract_resource_candidates(raw, observation)
    by_id = {resource["id"]: resource for resource in resources}
    links = []
    for table in tables:
        for row in table["rows"]:
            for cell in row["cells"]:
                for fact_index, fact in enumerate(cell["facts"]):
                    attrs = fact["attributes"]
                    context_ref, unit_ref = attrs.get("contextref"), attrs.get("unitref")
                    context = by_id.get(context_ref)
                    unit = by_id.get(unit_ref)
                    context_found = context is not None and context["kind"] == "context"
                    unit_found = unit is not None and unit["kind"] == "unit"
                    links.append({"table_index": table["table_index"], "row_index": row["row_index"],
                                  "cell_index": cell["cell_index"], "fact_index": fact_index,
                                  "context_ref": context_ref, "unit_ref": unit_ref,
                                  "context_reference": "found" if context_found else "missing",
                                  "unit_reference": "found" if unit_found else "missing",
                                  "transformation": "unsupported" if "format" in attrs else "not_present",
                                  "continuation": "unsupported" if "continuedat" in attrs else "not_present",
                                  "fact_validation": "not_performed"})
    return {"document_id": observation["document_id"], "version_id": observation["version_id"],
            "ticker": observation["ticker"], "tables": tables, "resources": resources, "links": links,
            "fact_validation": "not_performed"}
