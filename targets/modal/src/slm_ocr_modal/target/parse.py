"""The body of the Modal target's ``parse`` function: one **job**, to its ending
(C178, C188).

Every attempt of a job runs within one call, in the worker's **parse process**
and under the worker's bounds. Endings are written to the job's record, never
raised. Only a failure of the store is raised, which is not an ending: the call
then ends in an error, and the backstop of ``api`` ends the job (C173).
"""

import asyncio
import logging
from collections.abc import AsyncGenerator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Protocol

from slm_ocr.engine import EngineClient, EngineError
from slm_ocr.pipeline.report import ParseReport
from slm_ocr.pipeline.settings import HEADERS_VARIABLE, VARIABLES, SettingsError
from slm_ocr_modal.target.jobs import JobRecord, JobStatus
from slm_ocr_modal.target.settings import EXTRA_HEADERS_VARIABLE, Settings
from slm_ocr_modal.target.store import Store
from slm_ocr_worker.config import Config, load_config
from slm_ocr_worker.loop import DOCUMENT_EXPIRED
from slm_ocr_worker.parsing import (
    Attempt,
    DocumentFault,
    NotStarted,
    Parsed,
    ParseFailed,
    Parser,
    ProcessParser,
    ResultTooLarge,
    TimedOut,
    Unanswered,
)
from slm_ocr_worker.store import DeadLetterReason, given_up_message

# The ``timeout`` of the ``parse`` function, after which Modal ends a call (C172).
CALL_TIMEOUT = 7200


@dataclass(frozen=True)
class Limits:
    """How long ``parse`` takes and waits, in seconds, and how often it tries.
    The bounds of an attempt are the worker's (``slm_ocr_worker.config``)."""

    max_attempts: int = 3
    engine_wait: float = 20 * 60
    """The longest, over one call, that the engine is waited for."""

    ask_every: float = 1.0
    ask_within: float = 10.0
    """How long one question after an attempt whether the engine is there may
    take."""

    uncounted_reruns: int = 2
    """How many attempts of one call that an engine not ready may have spoilt
    are run again uncounted. One after them is taken as it came."""

    not_started_tries: int = 3
    not_started_pause: float = 5.0
    call_timeout: float = CALL_TIMEOUT
    call_margin: float = 300.0
    """Left at the end of a call, for the body to write its ending before Modal
    ends it."""

    attempt_timeout: float = 1800.0
    """The longest one attempt takes. ``parse_body`` sets it to the worker's."""


class Engine(Protocol):
    """What ``parse`` asks of the **engine**, which ``EngineClient`` is."""

    async def wait_until_ready(self, *, timeout: float, interval: float) -> None:
        """Return once the engine is ready; ``EngineError`` if it is not within
        ``timeout`` seconds, or if waiting cannot mend what it answers."""
        ...

    async def ask_ready(self) -> str | None:
        """``None`` if the engine is ready, else why not; ``EngineError`` if
        waiting cannot mend it."""
        ...


logger = logging.getLogger("slm_ocr_modal.target.parse")

# What the parse process gets of its container's environment, and no other
# variable (C179): no ``MODAL_*`` and no ``SLM_OCR_TARGET_*`` one.
_PASSED_ON = (
    *("PATH", "HOME", "LANG", "LC_ALL", "TZ", "TMPDIR", "MALLOC_ARENA_MAX"),
    # No telemetry (C58).
    "VLLM_NO_USAGE_STATS",
    "DO_NOT_TRACK",
    "HF_HUB_OFFLINE",
    "HF_HUB_DISABLE_TELEMETRY",
    "ORT_DISABLE_TELEMETRY",
    # The pipeline's settings.
    *VARIABLES,
)

_ENGINE_NOT_READY = "The engine did not become ready in time."
_NOT_STARTED = "The service could not start its parser."
_STOPPED = "The service was stopped before the job finished."
_OUT_OF_TIME = "The job was not finished in the time one call may take."


class _GivenUpError(Exception):
    """The job ends ``failed``, with this for its client to read.

    ``reason`` is what to log of an ending that nothing has logged yet: fixed
    words, never anything of the document or of the engine."""

    def __init__(self, message: str, *, reason: str | None = None) -> None:
        super().__init__(message)
        self.reason = reason


def _now() -> datetime:
    return datetime.now(UTC)


class ParseBody:
    """What ``parse`` does with a job, given the store, the parser that runs an
    attempt and the engine."""

    def __init__(
        self,
        store: Store,
        parser: Parser,
        engine: Engine,
        *,
        limits: Limits | None = None,
        stop_at: datetime | None = None,
        clock: Callable[[], datetime] = _now,
    ) -> None:
        self._store = store
        self._parser = parser
        self._engine = engine
        self._limits = limits or Limits()
        self._stop_at = stop_at
        self._clock = clock

    async def run(self, job_id: str) -> None:
        """Parse the job and end it. A job that is finished, gone or past its
        expiry is not parsed; the last is deleted."""
        called_at = self._clock()
        record = await asyncio.to_thread(self._store.read, job_id)
        if record is None or record.status.finished:
            return
        if record.expired(self._clock()):
            await asyncio.to_thread(self._store.delete, job_id)
            return
        try:
            await self._attempts(job_id, record, called_at)
        except _GivenUpError as ending:
            if ending.reason is not None:
                logger.warning(
                    "the job fails",
                    extra={"job_id": job_id, "reason": ending.reason},
                )
            await asyncio.to_thread(self._store.fail, job_id, str(ending))

    async def _attempts(
        self, job_id: str, record: JobRecord, called_at: datetime
    ) -> None:
        """Run attempts at the job until one finishes it."""
        limits = self._limits
        # After it, an attempt could still be running when Modal ends the call.
        last_start = called_at + timedelta(
            seconds=limits.call_timeout - limits.call_margin - limits.attempt_timeout
        )
        about = {"job_id": job_id}
        attempts = record.attempts
        not_started = 0
        uncounted = 0
        waited = _Waited()
        while True:
            if attempts >= self._limits.max_attempts:
                raise _GivenUpError(
                    given_up_message(DeadLetterReason.ATTEMPTS_EXHAUSTED),
                    reason="its attempts are used up",
                )
            self._in_time_to_start(last_start)
            await self._wait_for_engine(waited, about)
            self._in_time_to_start(last_start)
            written = await asyncio.to_thread(
                self._store.write_attempts, job_id, attempts + 1
            )
            if written is None:
                return
            attempts += 1
            document = await asyncio.to_thread(self._store.read_document, job_id)
            if document is None:
                raise _GivenUpError(DOCUMENT_EXPIRED, reason="its document is gone")
            attempt = await self._parse(job_id, document, about)
            if attempt is None:  # A fault of the parser's, which stays counted.
                continue
            if isinstance(attempt, NotStarted):
                attempts -= 1
                await self._write_back(job_id, attempts)
                not_started += 1
                if not_started >= self._limits.not_started_tries:
                    logger.error(
                        "the parse process cannot start",
                        extra=about | {"why": attempt.message},
                    )
                    raise _GivenUpError(_NOT_STARTED)
                async with self._before_deadline():
                    await asyncio.sleep(self._limits.not_started_pause)
                continue
            if (
                uncounted < self._limits.uncounted_reruns
                and _may_be_the_engines(attempt)
                and not await self._engine_is_there()
            ):
                logger.warning(
                    "the engine is not ready, so the attempt is not counted",
                    extra=about,
                )
                uncounted += 1
                attempts -= 1
                await self._write_back(job_id, attempts)
                continue
            match attempt:
                case Parsed(outcome, result, report):
                    _log_answer(about, outcome, report)
                    status = (
                        JobStatus.SUCCEEDED
                        if outcome == "succeeded"
                        else JobStatus.PARTIAL
                    )
                    await asyncio.to_thread(
                        self._store.finish_with_result, job_id, status, result
                    )
                    return
                case ParseFailed(code, message, report):
                    _log_answer(about, "failed", report, code=code)
                    raise _GivenUpError(message)
                case ResultTooLarge(message):
                    raise _GivenUpError(message, reason="its result is too large")
                case DocumentFault(reason, message):
                    logger.warning(
                        "the document cannot be parsed",
                        extra=about | {"reason": reason, "why": message},
                    )
                    raise _GivenUpError(given_up_message(DeadLetterReason(reason)))
                case _:  # ``TimedOut`` or ``Unanswered``, which count.
                    logger.warning(
                        "the attempt failed",
                        extra=about | {"attempts": attempts, "why": attempt.message},
                    )

    def _in_time_to_start(self, last_start: datetime) -> None:
        """Ends the job if the call has no time left for a whole attempt."""
        if self._clock() > last_start:
            raise _GivenUpError(
                _OUT_OF_TIME, reason="the call has no time left for an attempt"
            )

    @asynccontextmanager
    async def _before_deadline(self) -> AsyncGenerator[None]:
        """Ends what it holds, and the job, at the session's deadline (C181).
        No write to the store is held, so that none is left half made."""
        if self._stop_at is None:
            yield
            return
        left = (self._stop_at - self._clock()).total_seconds()
        if left <= 0:
            raise _stopped()
        deadline = asyncio.timeout(left)
        try:
            async with deadline:
                yield
        except TimeoutError:
            if not deadline.expired():
                raise
            raise _stopped() from None

    async def _write_back(self, job_id: str, attempts: int) -> None:
        """Take back the count of an attempt that does not count."""
        await asyncio.to_thread(self._store.write_attempts, job_id, attempts)

    async def _parse(
        self, job_id: str, document: bytes, about: dict[str, str]
    ) -> Attempt | None:
        """One attempt, or None for a fault of the parser's own, which counts
        without asking after the engine, as the worker counts it. Only its type
        is logged: it may quote the document."""
        try:
            # Cancelling it ends the attempt and its parse process.
            async with self._before_deadline():
                return await self._parser.parse(job_id, document)
        except _GivenUpError:
            raise
        except Exception as error:
            logger.error(
                "the attempt failed within parse",
                extra=about | {"error": type(error).__name__},
            )
            return None

    async def _wait_for_engine(self, waited: "_Waited", about: dict[str, str]) -> None:
        """Wait for the engine to answer ready, within what is left of the time
        one call waits for it."""
        left = self._limits.engine_wait - waited.seconds
        loop = asyncio.get_running_loop()
        started = loop.time()
        try:
            if left <= 0:
                raise _GivenUpError(
                    _ENGINE_NOT_READY, reason="no time is left to wait for the engine"
                )
            async with self._before_deadline():
                await self._engine.wait_until_ready(
                    timeout=left, interval=self._limits.ask_every
                )
        except EngineError as error:
            # Its type alone: its message can quote what the engine answered.
            logger.error(
                "SLM_OCR_ENGINE_URL: the engine did not become ready",
                extra=about | {"error": type(error).__name__},
            )
            raise _GivenUpError(_ENGINE_NOT_READY) from None
        finally:
            waited.seconds += loop.time() - started

    async def _engine_is_there(self) -> bool:
        """Ask the engine afresh after an attempt that it may have spoilt."""
        try:
            async with (
                self._before_deadline(),
                asyncio.timeout(self._limits.ask_within),
            ):
                return await self._engine.ask_ready() is None
        except (EngineError, TimeoutError):
            return False


def _stopped() -> _GivenUpError:
    return _GivenUpError(_STOPPED, reason="the session's deadline")


@dataclass
class _Waited:
    """How long one call has waited for the engine."""

    seconds: float = 0.0


def _may_be_the_engines(attempt: Attempt) -> bool:
    """Whether an engine that is not ready can have caused ``attempt`` (C178)."""
    match attempt:
        case Parsed(outcome):
            return outcome == "partial"
        case ParseFailed() | TimedOut() | Unanswered():
            return True
        case _:
            return False


def _log_answer(
    about: dict[str, str],
    outcome: str,
    report: ParseReport | None,
    *,
    code: str | None = None,
) -> None:
    """Log what the parse answered, with its report less the configuration,
    which names the engine's URL."""
    extra: dict[str, object] = dict(about)
    if code is not None:
        extra["code"] = code
    if report is not None:
        extra["report"] = report.model_dump(mode="json", exclude={"configuration"})
    logger.info("the parse answered %s", outcome, extra=extra)


@asynccontextmanager
async def parse_body(
    environ: Mapping[str, str],
    store: Store,
    *,
    simulator: bool,
    stop_at: datetime | None = None,
    limits: Limits | None = None,
    parser_program: str | None = None,
) -> AsyncGenerator[ParseBody]:
    """The body of ``parse`` in a container with the environment ``environ``:
    attempts in the worker's parse process, under its bounds, and the engine of
    ``SLM_OCR_ENGINE_URL``. ``simulator`` says whether that is the simulator.

    ``parser_program`` is run in place of ``slm-ocr-parse-job``. A setting that
    cannot be used raises here, before any job is read.
    """
    environment, config = parse_settings(environ, simulator=simulator)
    if parser_program is not None:
        config = replace(config, parser=parser_program)
    engine = config.pipeline.engine
    headers = {name: value.get_secret_value() for name, value in engine.headers.items()}
    async with EngineClient(engine.base_url, engine.model, headers=headers) as client:
        yield ParseBody(
            store,
            ProcessParser(config, environment),
            client,
            limits=replace(
                limits or Limits(),
                max_attempts=config.max_attempts,
                attempt_timeout=config.job_timeout,
            ),
            stop_at=stop_at,
        )


def parse_settings(
    environ: Mapping[str, str], *, simulator: bool
) -> tuple[dict[str, str], Config]:
    """The environment of the parse process, and the worker's configuration of
    it. A setting that cannot be used raises."""
    environment = parse_environment(environ, simulator=simulator)
    # With no ``WORKER_*`` variable, every bound is the worker's default.
    return environment, load_config(environment)


def parse_environment(environ: Mapping[str, str], *, simulator: bool) -> dict[str, str]:
    """The environment of the parse process: what of ``environ`` it gets, with
    the engine's headers composed (C176, C179) and the target's page limit, so
    that the parse reads what the application accepts (C183)."""
    environment = {name: environ[name] for name in _PASSED_ON if name in environ}
    environment["SLM_OCR_MAX_PAGES"] = str(Settings.from_env(environ).page_limit)
    if headers := _engine_headers(environ, simulator=simulator):
        environment[HEADERS_VARIABLE] = headers
    return environment


def _engine_headers(environ: Mapping[str, str], *, simulator: bool) -> str:
    """The headers of the Secret, ``SLM_OCR_ENGINE_HEADERS``, then the extra
    ones. An extra header can neither replace nor shadow a proxy header. No
    refusal quotes anything of either."""
    secret = _lines(environ.get(HEADERS_VARIABLE, ""))
    extra = _lines(environ.get(EXTRA_HEADERS_VARIABLE, ""))
    if extra and not simulator:
        raise SettingsError(
            f"{EXTRA_HEADERS_VARIABLE}: is refused unless the engine is the simulator"
        )
    held = {_header_name(line) for line in secret} | {"authorization"}
    if any(_header_name(line) in held for line in extra):
        raise SettingsError(
            f"{EXTRA_HEADERS_VARIABLE}: names a header that {HEADERS_VARIABLE} "
            "holds, or Authorization"
        )
    return "\n".join(secret + extra)


def _lines(headers: str) -> list[str]:
    return [line for line in headers.splitlines() if line.strip()]


def _header_name(line: str) -> str:
    return line.partition(":")[0].strip().lower()
