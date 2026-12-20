"""Conservative XBRL context/unit validation for well-formed XML filings.

Structurally checked resources are not financial facts: taxonomy membership,
actual reporting scope, table visibility, displayed value, header, basis and
citation still require separate reconciliation. Unsupported input fails closed.
"""

from __future__ import annotations

from datetime import date
import re
from xml.parsers import expat

from .catalog import verify_observation


_INSTANCE = "http://www.xbrl.org/2003/instance|"
_DIMENSION = "http://xbrl.org/2006/xbrldi|"
_ISO4217 = "http://www.xbrl.org/2003/iso4217"
_CONTEXT = _INSTANCE + "context"
_UNIT = _INSTANCE + "unit"
_ALLOWED_CONTEXT = {_CONTEXT, _INSTANCE + "entity", _INSTANCE + "identifier", _INSTANCE + "segment",
                    _INSTANCE + "scenario", _INSTANCE + "period", _INSTANCE + "instant",
                    _INSTANCE + "startDate", _INSTANCE + "endDate", _DIMENSION + "explicitMember"}
_ALLOWED_UNIT = {_UNIT, _INSTANCE + "measure"}
_CONTEXT_PATHS = {(_CONTEXT,), (_CONTEXT, _INSTANCE + "entity"),
                  (_CONTEXT, _INSTANCE + "entity", _INSTANCE + "identifier"),
                  (_CONTEXT, _INSTANCE + "entity", _INSTANCE + "segment"),
                  (_CONTEXT, _INSTANCE + "entity", _INSTANCE + "segment", _DIMENSION + "explicitMember"),
                  (_CONTEXT, _INSTANCE + "period"), (_CONTEXT, _INSTANCE + "period", _INSTANCE + "instant"),
                  (_CONTEXT, _INSTANCE + "period", _INSTANCE + "startDate"),
                  (_CONTEXT, _INSTANCE + "period", _INSTANCE + "endDate"),
                  (_CONTEXT, _INSTANCE + "scenario"), (_CONTEXT, _INSTANCE + "scenario", _DIMENSION + "explicitMember")}
_UNIT_PATHS = {(_UNIT,), (_UNIT, _INSTANCE + "measure")}
_ID = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,255}\Z", re.ASCII)
_QNAME = re.compile(r"([A-Za-z_][A-Za-z0-9_.-]*):([A-Za-z_][A-Za-z0-9_.-]*)\Z", re.ASCII)


def _date(value: str) -> str | None:
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        return None
    return value if parsed.isoformat() == value else None


def validate_xml_resources(raw: bytes, observation: dict) -> dict:
    """Validate a strict subset of source-bound contexts and simple units.

    The XML parser rejects DTDs and external entities. A resource marked
    unsupported must not be used for numbers. A structurally checked resource
    alone does not establish taxonomy membership or validate any tagged value.
    """
    verify_observation(observation, raw)
    parser = expat.ParserCreate(namespace_separator="|")
    parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)
    bindings, frames, ids = {}, [], set()
    results = {"contexts": [], "units": [], "fact_validation": "not_performed"}
    active = None
    element_count = 0
    namespace_count = 0

    def reject_dtd(*_args):
        raise ValueError("DTD and entity declarations are unsupported")

    def start_namespace(prefix, uri):
        nonlocal namespace_count
        namespace_count += 1
        if namespace_count > 10_000:
            raise ValueError("XML namespace declarations exceed the limit")
        key = prefix or ""
        bindings.setdefault(key, []).append(uri)

    def end_namespace(prefix):
        key = prefix or ""
        if key not in bindings or not bindings[key]:
            raise ValueError("Invalid XML namespace scope")
        bindings[key].pop()
        if not bindings[key]:
            del bindings[key]

    def qname(value, namespaces):
        match = _QNAME.fullmatch(value) if isinstance(value, str) else None
        if not match or not isinstance(namespaces.get(match.group(1)), str) or not namespaces[match.group(1)]:
            return None
        return (namespaces[match.group(1)], match.group(2))

    def start(tag, attrs):
        nonlocal active, element_count
        element_count += 1
        if element_count > 200_000 or len(frames) >= 128:
            raise ValueError("XML structure exceeds the limit")
        if active is None and tag in (_CONTEXT, _UNIT):
            identity = attrs.get("id")
            if not isinstance(identity, str) or not _ID.fullmatch(identity) or identity in ids or len(ids) >= 20_000:
                raise ValueError("Invalid or duplicate XBRL resource ID")
            ids.add(identity)
            active = {"kind": "context" if tag == _CONTEXT else "unit", "id": identity,
                      "depth": len(frames), "unsupported": set(), "identifiers": [], "instant": [],
                      "start": [], "end": [], "dimensions": [], "measures": [], "paths": {}}
        elif active is not None and tag in (_CONTEXT, _UNIT):
            raise ValueError("Nested XBRL resources are unsupported")
        frame = {"tag": tag, "attrs": attrs, "text": [], "chars": 0,
                 "namespaces": {key: value[-1] for key, value in bindings.items()}}
        frames.append(frame)
        if active is not None:
            allowed = _ALLOWED_CONTEXT if active["kind"] == "context" else _ALLOWED_UNIT
            path = tuple(item["tag"] for item in frames[active["depth"]:])
            paths = _CONTEXT_PATHS if active["kind"] == "context" else _UNIT_PATHS
            active["paths"][path] = active["paths"].get(path, 0) + 1
            if tag not in allowed or path not in paths:
                active["unsupported"].add("unsupported_structure")
            allowed_attrs = ({"id"} if tag in (_CONTEXT, _UNIT) else {"scheme"} if tag == _INSTANCE + "identifier"
                             else {"dimension"} if tag == _DIMENSION + "explicitMember" else set())
            if set(attrs) - allowed_attrs:
                active["unsupported"].add("unsupported_attributes")

    def data(value):
        if active is not None and frames:
            frame = frames[-1]
            frame["chars"] += len(value)
            if frame["chars"] > 20_000:
                raise ValueError("XBRL resource text exceeds the limit")
            frame["text"].append(value)

    def end(tag):
        nonlocal active
        if not frames or frames[-1]["tag"] != tag:
            raise ValueError("Malformed XML structure")
        frame = frames[-1]
        if active is not None:
            path = tuple(item["tag"] for item in frames[active["depth"]:])
            value = " ".join("".join(frame["text"]).split())
            if path == (_CONTEXT, _INSTANCE + "entity", _INSTANCE + "identifier"):
                active["identifiers"].append((frame["attrs"].get("scheme"), value))
            elif path == (_CONTEXT, _INSTANCE + "period", _INSTANCE + "instant"):
                active["instant"].append(value)
            elif path == (_CONTEXT, _INSTANCE + "period", _INSTANCE + "startDate"):
                active["start"].append(value)
            elif path == (_CONTEXT, _INSTANCE + "period", _INSTANCE + "endDate"):
                active["end"].append(value)
            elif tag == _DIMENSION + "explicitMember":
                dimension = qname(frame["attrs"].get("dimension"), frame["namespaces"])
                member = qname(value, frame["namespaces"])
                active["dimensions"].append((dimension, member))
            elif path == (_UNIT, _INSTANCE + "measure"):
                active["measures"].append(qname(value, frame["namespaces"]))
            elif value:
                active["unsupported"].add("unexpected_text")
            if len(frames) - 1 == active["depth"]:
                if active["kind"] == "context":
                    paths = active["paths"]
                    if (paths.get((_CONTEXT, _INSTANCE + "entity"), 0) != 1
                            or paths.get((_CONTEXT, _INSTANCE + "period"), 0) != 1
                            or paths.get((_CONTEXT, _INSTANCE + "entity", _INSTANCE + "segment"), 0) > 1
                            or paths.get((_CONTEXT, _INSTANCE + "scenario"), 0) > 1):
                        active["unsupported"].add("unsupported_structure")
                    for wrapper in ((_CONTEXT, _INSTANCE + "entity", _INSTANCE + "segment"),
                                    (_CONTEXT, _INSTANCE + "scenario")):
                        if paths.get(wrapper, 0) and not paths.get(wrapper + (_DIMENSION + "explicitMember",), 0):
                            active["unsupported"].add("unsupported_structure")
                    identifiers = active["identifiers"]
                    if (len(identifiers) != 1 or identifiers[0][0] != "http://www.sec.gov/CIK"
                            or not re.fullmatch(r"[0-9]{1,10}", identifiers[0][1], re.ASCII)
                            or identifiers[0][1].zfill(10) != observation["cik"]):
                        active["unsupported"].add("company_identity")
                    instant, start_date, end_date = active["instant"], active["start"], active["end"]
                    period = None
                    if len(instant) == 1 and not start_date and not end_date and _date(instant[0]):
                        period = {"kind": "instant", "date": instant[0]}
                    elif (not instant and len(start_date) == len(end_date) == 1 and _date(start_date[0])
                          and _date(end_date[0]) and start_date[0] <= end_date[0]):
                        period = {"kind": "duration", "start": start_date[0], "end": end_date[0]}
                    else:
                        active["unsupported"].add("period")
                    dimensions = active["dimensions"]
                    if (any(dimension is None or member is None for dimension, member in dimensions)
                            or len({dimension for dimension, _ in dimensions}) != len(dimensions)):
                        active["unsupported"].add("dimensions")
                    results["contexts"].append({"id": active["id"], "period": period,
                                                "dimensions": dimensions,
                                                "status": "unsupported" if active["unsupported"] else "structurally_checked",
                                                "reasons": sorted(active["unsupported"])})
                else:
                    measures = active["measures"]
                    unit = None
                    if len(measures) == 1 and measures[0] is not None:
                        uri, local = measures[0]
                        if uri == _ISO4217 and local == "USD":
                            unit = {"kind": "currency", "code": local}
                        elif uri == _INSTANCE[:-1] and local in ("shares", "pure"):
                            unit = {"kind": local}
                    if unit is None:
                        active["unsupported"].add("unit")
                    results["units"].append({"id": active["id"], "unit": unit,
                                             "status": "unsupported" if active["unsupported"] else "structurally_checked",
                                             "reasons": sorted(active["unsupported"])})
                active = None
        frames.pop()

    parser.StartNamespaceDeclHandler = start_namespace
    parser.EndNamespaceDeclHandler = end_namespace
    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = data
    parser.StartDoctypeDeclHandler = reject_dtd
    parser.EntityDeclHandler = reject_dtd
    parser.ExternalEntityRefHandler = lambda *_args: 0
    try:
        parser.Parse(raw, True)
    except (expat.ExpatError, UnicodeError):
        raise ValueError("Filing is not supported well-formed XML") from None
    if active is not None or frames:
        raise ValueError("Incomplete XML resource structure")
    return {**results, "document_id": observation["document_id"], "version_id": observation["version_id"],
            "ticker": observation["ticker"]}
