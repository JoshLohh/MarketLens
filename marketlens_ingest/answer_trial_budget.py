"""Pure trial-cost planning; never reserves funds or authorizes dispatch."""

from __future__ import annotations

from datetime import date

from . import answer_checkpoint as core, answer_trial_request as trial


MAX_PRICING_BYTES = 4_000
MAX_PLAN_BYTES = 32_000
MAX_PRICING_AGE_DAYS = 31
RESERVED_INPUT_TOKENS = 40_000
RESERVED_OUTPUT_TOKENS = 25_000
MAX_CASE_NANODOLLARS = 30_000_000
MAX_TRIAL_NANODOLLARS = 180_000_000
NANODOLLARS_PER_USD = 1_000_000_000
ORDER = tuple((case, arm) for case in core.CASE_IDS for arm in core.ARMS)
SCOPE_FIELDS = ("source_id", "document_id", "version_id", "accession", "draft_sha256",
                "encoder_sha256", "release_sha256", "collection_sha256")


def _usd(value):
    return f"{value // NANODOLLARS_PER_USD}.{value % NANODOLLARS_PER_USD:09d}"


def build_trial_budget(contexts, *, model, pricing_snapshot, as_of):
    """Return sealed estimate bytes using explicit caller-supplied pricing/date.

    Contexts must come from artifact verification. Pricing is bounded and
    checked for internal consistency/freshness, never externally verified.
    Fixed token bounds are planning assumptions, not tokenizer guarantees.
    The result is not a reservation, spending ticket or generation approval.
    """
    core._require(type(contexts) is tuple and len(contexts) == 6, "budget_contexts")
    core._require(type(as_of) is date, "budget_as_of")
    pricing = core._parse(pricing_snapshot, MAX_PRICING_BYTES)
    core._require(len(core._canonical(pricing)) <= MAX_PRICING_BYTES, "pricing_size")
    core._keys(pricing, {"schema", "model", "currency", "service_tier", "checked_on", "source",
                         "input_nanodollars_per_token", "output_nanodollars_per_token"})
    core._require(pricing["schema"] == "marketlens-filing-trial-pricing-v1"
                  and pricing["currency"] == "USD" and pricing["service_tier"] == "default", "pricing_profile")
    core._require(type(model) is str and pricing["model"] == model, "pricing_model")
    core._text(pricing["source"], 1_024)
    try:
        core._require(type(pricing["checked_on"]) is str, "pricing_date")
        checked_on = date.fromisoformat(pricing["checked_on"])
        core._require(checked_on.isoformat() == pricing["checked_on"], "pricing_date")
    except (TypeError, ValueError):
        raise core.ReplayError("pricing_date") from None
    age = (as_of - checked_on).days
    core._require(0 <= age <= MAX_PRICING_AGE_DAYS, "pricing_age")
    for key in ("input_nanodollars_per_token", "output_nanodollars_per_token"):
        core._require(type(pricing[key]) is int and pricing[key] > 0, "pricing_rate")
    per_case = (RESERVED_INPUT_TOKENS * pricing["input_nanodollars_per_token"]
                + RESERVED_OUTPUT_TOKENS * pricing["output_nanodollars_per_token"])
    core._require(per_case <= MAX_CASE_NANODOLLARS, "trial_case_budget")
    total = per_case * len(contexts)
    core._require(total <= MAX_TRIAL_NANODOLLARS, "trial_total_budget")
    cases, requests, scope, questions = [], set(), None, {}
    for context, expected in zip(contexts, ORDER):
        raw = core.build_request(context)
        request = core._parse(raw, core.REQUEST_BYTES)
        identity = request["identity"]
        core._require((identity["case_id"], identity["arm"]) == expected, "trial_case_order")
        current_scope = {key: identity[key] for key in SCOPE_FIELDS}
        if scope is None:
            scope = current_scope
        core._require(current_scope == scope, "trial_scope")
        case_id = identity["case_id"]
        if case_id in questions:
            core._require(questions[case_id] == identity["question_sha256"], "trial_question_pair")
        questions[case_id] = identity["question_sha256"]
        body = trial.build_trial_request(context, model=model)
        body_hash = core._digest(body)
        core._require(body_hash not in requests, "trial_duplicate_request")
        requests.add(body_hash)
        cases.append({
            "identity": identity, "request_sha256": core._digest(raw),
            "provider_request_sha256": body_hash, "provider_request_bytes": len(body),
            "attempts": 1, "retries": 0, "reserved_input_tokens": RESERVED_INPUT_TOKENS,
            "reserved_output_tokens": RESERVED_OUTPUT_TOKENS,
            "planned_nanodollars": per_case, "planned_usd": _usd(per_case),
        })
    plan = {
        "schema": "marketlens-filing-trial-budget-v1", "execution_kind": "budget_plan_only",
        "model": model, "currency": "USD", "service_tier": "default",
        "as_of": as_of.isoformat(), "pricing_age_days": age,
        "pricing_snapshot_sha256": core._digest(pricing_snapshot), "pricing": pricing,
        "pricing_verified": False, "token_bound_verified": False, "funds_reserved": False,
        "within_local_budget": True, "cases": cases, "case_count": 6,
        "max_attempts": 6, "retries": 0, "total_planned_nanodollars": total, "total_planned_usd": _usd(total),
        "limits": {"pricing_bytes": MAX_PRICING_BYTES, "plan_bytes": MAX_PLAN_BYTES,
                   "pricing_age_days": MAX_PRICING_AGE_DAYS, "provider_request_bytes": trial.MAX_REQUEST_BYTES,
                   "input_tokens_per_case": RESERVED_INPUT_TOKENS, "output_tokens_per_case": RESERVED_OUTPUT_TOKENS,
                   "case_nanodollars": MAX_CASE_NANODOLLARS, "trial_nanodollars": MAX_TRIAL_NANODOLLARS},
        "generation_permitted": False, "answer_permitted": False, "activation_permitted": False,
        "answers_generated": False, "semantic_support": "manual_review_required",
        "limitations": [
            "Caller-supplied prices and evaluation date are not independently authenticated.",
            "Token ceilings are planning assumptions; byte fit does not establish token fit.",
            "This estimate neither reserves funds nor authorizes calls or guarantees provider charges.",
        ],
    }
    encoded = core._canonical(core._sealed(plan, "budget_sha256"))
    core._require(len(encoded) <= MAX_PLAN_BYTES, "budget_plan_size")
    return encoded
