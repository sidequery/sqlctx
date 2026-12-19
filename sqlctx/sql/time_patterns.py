"""Detect time-function candidates before loading the SQL tokenizer."""

import re

_CANDIDATE_PATTERN = re.compile(
    r"\b(?:current_date|current_timestamp|now|today|get_current_timestamp|transaction_timestamp)\b",
    re.IGNORECASE,
)


def uses_current_time(sql: str) -> bool:
    # Most generated SQL has no clock references. Skip the per-character
    # Unicode boundary scan when none of the candidate names can occur.
    if sql.isascii():
        lowered = sql.lower()
        if (
            "current_" not in lowered
            and "now" not in lowered
            and "today" not in lowered
            and "transaction_timestamp" not in lowered
        ):
            return False
    return bool(_CANDIDATE_PATTERN.search(sql))
