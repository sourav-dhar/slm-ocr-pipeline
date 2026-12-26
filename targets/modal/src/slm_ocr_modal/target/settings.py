"""The settings of the Modal target, from the ``SLM_OCR_TARGET_*`` variables of a
function's environment. A variable that is empty counts as not set."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Self

PAGE_LIMIT_VARIABLE = "SLM_OCR_TARGET_PAGE_LIMIT"
MAX_UNFINISHED_VARIABLE = "SLM_OCR_TARGET_MAX_UNFINISHED"
# The session's deadline (C181), as an RFC 3339 time.
STOP_AT_VARIABLE = "SLM_OCR_TARGET_STOP_AT"
# The session's Dict, which holds its jobs (C174).
JOBS_DICT_VARIABLE = "SLM_OCR_TARGET_JOBS_DICT"
# The engine the app is built with (C172).
ENGINE_VARIABLE = "SLM_OCR_TARGET_ENGINE"
# A test-only header for the engine, set by the session (C176).
EXTRA_HEADERS_VARIABLE = "SLM_OCR_TARGET_EXTRA_ENGINE_HEADERS"


class SettingsError(Exception):
    """A setting that cannot be used, named by its variable."""


@dataclass(frozen=True)
class Settings:
    # The most pages a PDF may have, as the API's ``API_PAGE_LIMIT``.
    page_limit: int = 500
    # The most jobs waiting or running, as the API's ``API_MAX_UNFINISHED``.
    max_unfinished: int = 100
    # When the session stops, after which no document is taken (C181).
    stop_at: datetime | None = None

    @classmethod
    def from_env(cls, environ: Mapping[str, str]) -> Self:
        return cls(
            page_limit=_count(environ, PAGE_LIMIT_VARIABLE, cls.page_limit),
            max_unfinished=_count(environ, MAX_UNFINISHED_VARIABLE, cls.max_unfinished),
            stop_at=_moment(environ, STOP_AT_VARIABLE),
        )


def _count(environ: Mapping[str, str], variable: str, default: int) -> int:
    value = environ.get(variable)
    if not value:
        return default
    if not value.isdecimal() or int(value) < 1:
        raise SettingsError(f"{variable}: not a whole number from 1")
    return int(value)


def _moment(environ: Mapping[str, str], variable: str) -> datetime | None:
    value = environ.get(variable)
    if not value:
        return None
    wrong = SettingsError(f"{variable}: not an RFC 3339 time with a zone")
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        raise wrong from None
    if moment.tzinfo is None:
        raise wrong
    return moment.astimezone(UTC)
