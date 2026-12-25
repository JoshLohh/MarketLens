"""Pure provider-request construction for the separate filing checkpoint.

The returned bytes are inert data: no transport, credential loading, model call,
callback, CLI or permission change is provided. Provider acceptance, token
reservations and spending approval belong to a separately reviewed trial.
"""

from __future__ import annotations

import re

from . import answer_checkpoint as core, answer_prompt as prompt


MAX_REQUEST_BYTES = 32_000
MAX_OUTPUT_TOKENS = 25_000


def build_trial_request(context, *, model):
    """Encode one bounded request containing the exact generation packet.

    Model identifiers are 1-64 ASCII letters/digits/dots/underscores/colons/
    hyphens, starting with a letter or digit. There is no default model.
    The caller obtains context through artifact verification; this function
    neither authenticates the source nor authorizes dispatch.
    """
    core._require(type(model) is str and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}", model) is not None,
                  "trial_model")
    packet = prompt.build_generation_packet(context)
    body = {
        "model": model,
        "instructions": prompt.INSTRUCTIONS,
        "input": packet.decode("ascii"),
        "text": {"format": {"type": "json_object"}},
        "max_output_tokens": MAX_OUTPUT_TOKENS,
        "store": False,
        "background": False,
        "service_tier": "default",
    }
    # This cap includes provider framing and the escaping of the complete input
    # string. No packet, evidence or instruction is shortened to make it fit.
    encoded = core._canonical(body)
    core._require(len(encoded) <= MAX_REQUEST_BYTES, "trial_request_size")
    return encoded
