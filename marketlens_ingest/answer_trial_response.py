"""Pure, bounded decoding of caller-supplied provider response bytes.

No transport or provider authentication is performed. Reported model/usage are
untrusted response fields, never proof of generation, cost or permission.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import math

from . import answer_checkpoint as core, answer_trial_request as trial


MAX_RESPONSE_BYTES = 256_000
MAX_METADATA_BYTES = 4_000
MAX_OUTPUT_ITEMS = 16
MAX_INPUT_TOKENS = 40_000
MAX_OUTPUT_TOKENS = 25_000


@dataclass(frozen=True, slots=True)
class DecodedTrialResponse:
    candidate_bytes: bytes
    validation_bytes: bytes
    metadata_bytes: bytes


def _bounded_response(raw):
    # Scan before JSON allocation, preserving existing UTF-8/BOM/depth/node/
    # numeric-token policy. The ordinary artifact parser is not widened.
    core._scan(raw, MAX_RESPONSE_BYTES)
    try:
        body = json.loads(raw, object_pairs_hook=core._object, parse_constant=core._constant)
    except core.ReplayError:
        raise
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise core.ReplayError("response_json") from None
    core._require(type(body) is dict, "response_object")
    output = body.get("output")
    core._require(type(output) is list and 1 <= len(output) <= MAX_OUTPUT_ITEMS, "response_output")
    messages = []
    for index, item in enumerate(output):
        core._require(type(item) is dict, "response_output_item")
        if item.get("type") == "message":
            core._require(item.get("role") == "assistant" and item.get("status") == "completed",
                          "response_message")
            content = item.get("content")
            core._require(type(content) is list and len(content) == 1 and type(content[0]) is dict
                          and content[0].get("type") == "output_text"
                          and type(content[0].get("text")) is str, "response_candidate")
            messages.append((index, content[0]["text"]))
        else:
            # Reasoning summaries are bounded inert metadata. Every other
            # output kind, including tool calls, fails closed.
            core._require(item.get("type") == "reasoning" and type(item.get("summary")) is list,
                          "response_output_kind")
            for summary in item["summary"]:
                core._require(type(summary) is dict and summary.get("type") == "summary_text"
                              and type(summary.get("text")) is str, "response_reasoning")
    core._require(len(messages) == 1, "response_candidate_count")
    candidate_index, text = messages[0]
    candidate_path = ("output", candidate_index, "content", 0, "text")
    pending = [((), body)]
    while pending:
        path, value = pending.pop()
        if type(value) is str:
            core._text(value, core.CANDIDATE_BYTES if path == candidate_path else core.STRING_BYTES, empty=True)
        elif type(value) is float:
            core._require(math.isfinite(value), "nonfinite_number")
        elif type(value) in (dict, list):
            core._require(len(value) <= core.JSON_ITEMS, "json_items")
            if type(value) is dict:
                for key, child in value.items():
                    core._text(key, empty=True)
                    pending.append((path + (key,), child))
            else:
                pending.extend((path + (index,), child) for index, child in enumerate(value))
    return body, text


def decode_trial_response(context, response_bytes, *, expected_model):
    """Return immutable checked data; reject malformed or invalid candidates.

    Context must come from artifact verification. Expected model is mandatory
    and matched exactly; there is no alias fallback, repair, retry or dispatch.
    """
    body, text = _bounded_response(response_bytes)
    request_bytes = core.build_request(context)
    provider_request = trial.build_trial_request(context, model=expected_model)
    core._require(body.get("status") == "completed" and body.get("error") is None
                  and body.get("incomplete_details") is None, "response_status")
    core._require(body.get("model") == expected_model, "response_model")
    core._require(body.get("service_tier") == "default", "response_service_tier")
    response_id = body.get("id")
    core._text(response_id, 256)
    usage = body.get("usage")
    core._require(type(usage) is dict, "response_usage")
    for field, maximum in (("input_tokens", MAX_INPUT_TOKENS), ("output_tokens", MAX_OUTPUT_TOKENS)):
        core._require(type(usage.get(field)) is int and 0 < usage[field] <= maximum, "response_usage")
    if "total_tokens" in usage:
        core._require(type(usage["total_tokens"]) is int
                      and usage["total_tokens"] == usage["input_tokens"] + usage["output_tokens"], "response_usage")
    candidate = text.encode("utf-8")
    validation = core.check_candidate_contract(request_bytes, candidate)
    checked = core._parse(validation, core.CASE_REPORT_BYTES)
    core._require(checked["contract_status"] == "valid", "response_candidate_invalid")
    metadata = {
        "schema": "marketlens-filing-response-metadata-v1",
        "execution_kind": "response_validation_only",
        "response_origin": "caller_supplied_bytes",
        "response_sha256": core._digest(response_bytes),
        "provider_request_sha256": core._digest(provider_request),
        "request_sha256": core._digest(request_bytes),
        "candidate_sha256": core._digest(candidate),
        "validation_sha256": checked["validation_sha256"],
        "identity": checked["identity"],
        "provider_reported_id": response_id,
        "provider_reported_model": body["model"],
        "provider_reported_usage": {key: usage[key] for key in ("input_tokens", "output_tokens")},
        "generation_permitted": False,
        "answer_permitted": False,
        "activation_permitted": False,
        "semantic_support": "manual_review_required",
        "source_authentication_status": "not_established",
    }
    encoded = core._canonical(core._sealed(metadata, "metadata_sha256"))
    core._require(len(encoded) <= MAX_METADATA_BYTES, "response_metadata_size")
    return DecodedTrialResponse(candidate, validation, encoded)
