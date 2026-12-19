"""Pass one request instant and its session-local date to the Rust SQL compiler."""

import re
from datetime import UTC, datetime, tzinfo

from sqlctx.sql.time_patterns import uses_current_time

_DATE_CANDIDATE_PATTERN = re.compile(r"\b(?:current_date|today)\b", re.IGNORECASE)


def uses_current_date(sql: str) -> bool:
    return bool(_DATE_CANDIDATE_PATTERN.search(sql))


def freeze_current_time(
    sql: str,
    dialect: str,
    *,
    now: datetime | None = None,
    timezone: tzinfo | None = None,
    freeze_dates: bool = True,
) -> str:
    if not uses_current_time(sql):
        return sql

    from sqlctx_rs import freeze_current_time as freeze_native

    instant = now if now is not None else datetime.now(UTC)
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=UTC)
    local_date = instant.astimezone(timezone).date().isoformat() if freeze_dates else None
    return freeze_native(sql, dialect, instant.astimezone(UTC).isoformat(), local_date)
