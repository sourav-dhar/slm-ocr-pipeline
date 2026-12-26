"""The Modal target's HTTP application: the contract's three operations, over a
``Store`` and a ``Delivery`` (C175).

A submission is checked in the contract's order, by the pipeline's **checker**
in a process of its own, then written and spawned. A read answers from the job's
record. What Modal's clients do is blocking, so it runs in threads.

Its logs hold a job's ID and nothing of a document, a request's headers or a
failure's message, which may name the engine's URL.
"""

import asyncio
import contextlib
import logging
import re
import traceback
import uuid
from collections.abc import AsyncGenerator, Callable
from datetime import UTC, datetime
from http import HTTPStatus
from typing import cast

from python_multipart.multipart import parse_options_header
from starlette.applications import Starlette
from starlette.datastructures import FormData, Headers, UploadFile
from starlette.exceptions import HTTPException
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.middleware import Middleware
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from slm_ocr_modal.target.backstop import current_record
from slm_ocr_modal.target.checker import Checker, NoVerdictError, RefusalCode
from slm_ocr_modal.target.delivery import Delivery
from slm_ocr_modal.target.jobs import JobRecord, JobStatus
from slm_ocr_modal.target.settings import Settings
from slm_ocr_modal.target.store import (
    DOCUMENT_LIMIT,
    Store,
    StoreError,
    StoreUnavailableError,
)

_logger = logging.getLogger(__name__)

# The largest request body that is judged on its fields: 10 MiB + 64 KiB (C14).
BODY_ALLOWANCE = DOCUMENT_LIMIT + 64 * 1024
# The most of a body the parser is given before other requests get their turn.
_PIECE = 64 * 1024
# A control character other than the tab, which the API reads in no part header.
_CONTROL = re.compile(rb"[\x00-\x08\x0a-\x1f\x7f]")
# The contract's pattern. An ID that does not match it names no job.
_JOB_ID = re.compile(r"[A-Za-z0-9_-]+")
# The names RFC 9110 gives 413 and 422, which the contract's examples and the API
# use. Python 3.12 has the older ones.
_TITLES = {413: "Content Too Large", 422: "Unprocessable Content"}
# What a refusal of the checker's is answered with. The details are fixed, so
# that nothing of a document reaches an answer.
_REFUSALS: dict[RefusalCode, tuple[int, str]] = {
    "document_too_large": (413, "The document is over the limit of 10485760 bytes."),
    "unsupported_document_type": (415, "The document is not a PDF, a PNG or a JPEG."),
    "unreadable_document": (422, "The document cannot be opened."),
    "too_many_pages": (422, "The document has more pages than are accepted."),
}


class _RefusalError(Exception):
    """A request that is answered with one of the contract's errors."""

    def __init__(self, status: int, code: str, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.code = code
        self.detail = detail


def _missing_document() -> _RefusalError:
    return _RefusalError(
        400, "missing_document", "The request has no file part named document."
    )


def _refusal(code: RefusalCode) -> _RefusalError:
    status, detail = _REFUSALS[code]
    return _RefusalError(status, code, detail)


def _unavailable(detail: str) -> _RefusalError:
    return _RefusalError(503, "service_unavailable", detail)


def _job_not_found() -> _RefusalError:
    return _RefusalError(404, "job_not_found", "No job has this ID, or it has expired.")


def _causes(error: BaseException) -> str:
    """The types of a failure and what caused it, without their messages."""
    names = [type(error).__name__]
    while (cause := error.__cause__) is not None:
        names.append(type(cause).__name__)
        error = cause
    return " from ".join(names)


async def _read_body(request: Request) -> bytes:
    body = bytearray()
    received = 0
    try:
        async for chunk in request.stream():
            received += len(chunk)
            # What is over the allowance is read, so that the client can finish
            # sending and read the answer, but it is not kept.
            if received <= BODY_ALLOWANCE:
                body += chunk
    except ClientDisconnect:
        raise _missing_document() from None
    if received > BODY_ALLOWANCE:
        raise _refusal("document_too_large")
    return bytes(body)


class _Parser(MultiPartParser):
    """Starlette's parser, which also says whether the body came to its end."""

    # A document is held in memory, and never written to disk.
    spool_max_size = BODY_ALLOWANCE
    ended = False

    def on_header_value(self, data: bytes, start: int, end: int) -> None:
        if _CONTROL.search(data, start, end):
            raise MultiPartException("A part header holds a control character.")
        super().on_header_value(data, start, end)

    def on_end(self) -> None:
        self.ended = True


async def _in_pieces(body: bytes) -> AsyncGenerator[bytes]:
    """``body`` for the parser, which does not yield while it works on what it is
    given: a body of many small parts given whole would hold up every other
    request."""
    for start in range(0, len(body), _PIECE):
        yield body[start : start + _PIECE]
        await asyncio.sleep(0)


async def _parse_multipart(headers: Headers, body: bytes) -> FormData:
    media_type, _ = parse_options_header(headers.get("content-type"))
    if media_type != b"multipart/form-data":
        raise _missing_document()
    parser = _Parser(
        headers,
        _in_pieces(body),
        # The body is already bounded. The parser's own limits are lower, and
        # would refuse fields that the contract says are ignored.
        max_files=BODY_ALLOWANCE,
        max_fields=BODY_ALLOWANCE,
        max_part_size=BODY_ALLOWANCE,
    )
    try:
        form = await parser.parse()
    except MultiPartException:
        raise _missing_document() from None
    if not parser.ended:
        await form.close()
        raise _missing_document()
    return form


async def _read_document(request: Request) -> bytes:
    """The content of the one file part named ``document``."""
    form = await _parse_multipart(request.headers, await _read_body(request))
    try:
        parts = form.getlist("document")
        if len(parts) > 1:
            raise _RefusalError(
                400,
                "multiple_documents",
                "The request has more than one part named document.",
            )
        if not parts or not isinstance(parts[0], UploadFile):
            raise _missing_document()
        document = await parts[0].read()
    finally:
        await form.close()
    if len(document) > DOCUMENT_LIMIT:
        raise _refusal("document_too_large")
    return document


class _Target:
    def __init__(
        self,
        store: Store,
        delivery: Delivery,
        settings: Settings,
        checker: Checker,
        clock: Callable[[], datetime],
    ) -> None:
        self._store = store
        self._delivery = delivery
        self._settings = settings
        self._checker = checker
        self._clock = clock
        # The submissions being written, which the delivery does not count yet,
        # and how many have stopped being written since the application started.
        self._accepting = 0
        self._released = 0

    async def submit(self, request: Request) -> Response:
        document = await _read_document(request)
        await self._check(document)
        await self._admit()
        job_id = str(uuid.uuid4())
        about = {"job_id": job_id}
        self._accepting += 1
        try:
            await asyncio.to_thread(self._accept, job_id, document)
        except Exception as error:
            _logger.warning(
                "the job was not accepted", extra=about | {"error": _causes(error)}
            )
            raise _unavailable("The job cannot be accepted. Try again later.") from None
        finally:
            self._accepting -= 1
            self._released += 1
        _logger.info("a job was accepted", extra=about)
        return JSONResponse(
            {"job_id": job_id, "status": JobStatus.QUEUED},
            status_code=202,
            # Relative, so that it resolves under any path prefix (C40).
            headers={"location": f"jobs/{job_id}"},
        )

    async def _check(self, document: bytes) -> None:
        try:
            refusal = await self._checker.check(document)
        except NoVerdictError as error:
            _logger.error("a document could not be checked: %s", error)
            raise _unavailable(
                "The document cannot be checked. Try again later."
            ) from None
        if refusal is not None:
            # The pipeline's messages say what is wrong with a document, and hold
            # nothing of what is in it.
            _logger.info(
                "a document was refused",
                extra={"code": refusal.code, "reason": refusal.message},
            )
            raise _refusal(refusal.code)

    async def _admit(self) -> None:
        """Refuses a submission past the session's deadline, or at the limit of
        unfinished jobs, before anything is written."""
        stop_at = self._settings.stop_at
        if stop_at is not None and self._clock() >= stop_at:
            raise _unavailable("The service is stopping.")
        # A submission that stops being written while the jobs are counted may
        # have been spawned too late for the count, so it is added to it. One
        # that the count has is then counted twice, which refuses too early
        # rather than too late.
        released = self._released
        try:
            waiting = await asyncio.to_thread(self._delivery.unfinished)
        except Exception as error:
            _logger.warning(
                "the unfinished jobs could not be counted",
                extra={"error": _causes(error)},
            )
            raise _unavailable("The job cannot be accepted. Try again later.") from None
        waiting += self._accepting + self._released - released
        if waiting >= self._settings.max_unfinished:
            _logger.warning("too many jobs are unfinished")
            raise _unavailable("Too many jobs are unfinished. Try again later.")

    def _accept(self, job_id: str, document: bytes) -> None:
        """Writes the job and spawns it. A failure leaves none of its keys."""
        try:
            created = self._store.create(job_id)
            if created:
                self._store.write_document(job_id, document)
                self._store.write_call(job_id, self._delivery.spawn(job_id))
        except Exception:
            self._discard(job_id)
            raise
        if not created:
            # The keys are another job's, and are left as they are.
            raise StoreError("a job with this ID exists")

    def _discard(self, job_id: str) -> None:
        try:
            self._store.delete(job_id)
        except StoreError as error:
            # They go with the job's expiry, or with the session's Dict.
            _logger.warning(
                "its keys were not removed",
                extra={"job_id": job_id, "error": _causes(error)},
            )

    async def read_job(self, request: Request) -> Response:
        job_id, record = await self._find(request)
        # Not the attempts or the expiry, which are the target's own. A member
        # that does not apply is absent.
        members = record.model_dump(
            mode="json",
            include={"status", "created_at", "started_at", "finished_at", "error"},
            exclude_none=True,
        )
        return JSONResponse({"job_id": job_id} | members)

    async def read_result(self, request: Request) -> Response:
        job_id, record = await self._find(request)
        if not record.status.finished:
            raise _RefusalError(409, "job_not_finished", f"The job is {record.status}.")
        if record.status is JobStatus.FAILED:
            raise _RefusalError(
                409,
                "job_failed",
                "The job failed and has no result. Its status read carries the error.",
            )
        result = await asyncio.to_thread(self._store.read_result, job_id)
        if result is None:
            _logger.warning(
                "the job has finished and has no result", extra={"job_id": job_id}
            )
            raise _job_not_found()
        return Response(result, media_type="application/json")

    async def _find(self, request: Request) -> tuple[str, JobRecord]:
        """The job the path names, with its record."""
        job_id: str = request.path_params["job_id"]
        if not _JOB_ID.fullmatch(job_id):
            raise _job_not_found()
        record = await asyncio.to_thread(
            current_record, self._store, self._delivery, job_id
        )
        if record is None:
            raise _job_not_found()
        return job_id, record


def _problem(
    status: int,
    detail: str,
    code: str | None = None,
    headers: dict[str, str] | None = None,
) -> Response:
    body: dict[str, str | int] = {
        "title": _TITLES.get(status, HTTPStatus(status).phrase),
        "status": status,
        "detail": detail,
    }
    if code is not None:
        body["code"] = code
    return JSONResponse(
        body,
        status_code=status,
        headers=headers,
        media_type="application/problem+json",
    )


def _internal_error() -> Response:
    return _problem(500, "The request could not be answered.", "internal_error")


# Starlette calls a handler only with the exception it is registered for, hence
# the casts.


def _refused(_: Request, error: Exception) -> Response:
    refusal = cast("_RefusalError", error)
    return _problem(refusal.status, refusal.detail, refusal.code)


def _store_failed(request: Request, error: Exception) -> Response:
    """A read that the store did not answer, or could not."""
    about = {"job_id": request.path_params["job_id"], "error": _causes(error)}
    if isinstance(error, StoreUnavailableError):
        _logger.warning("the job store is unavailable", extra=about)
        return _problem(
            503,
            "Job storage cannot be reached. Try again later.",
            "service_unavailable",
        )
    _logger.error("the job cannot be read", extra=about)
    return _internal_error()


def _not_an_operation(_: Request, error: Exception) -> Response:
    """An unknown path or a wrong method. No code of the contract says that."""
    exception = cast("HTTPException", error)
    headers = dict(exception.headers) if exception.headers else None
    return _problem(exception.status_code, exception.detail, headers=headers)


class _Contained:
    """Answers 500 for a failure nothing else expected, and logs where it was
    without its message. Left to the server, it would be logged whole."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            # A failure to start is the server's to hear of, and stops it.
            await self._app(scope, receive, send)
            return
        try:
            await self._app(scope, receive, send)
        except Exception as error:
            _logger.error(
                "a request failed",
                extra={
                    "error": _causes(error),
                    "traceback": "".join(traceback.format_tb(error.__traceback__)),
                },
            )
            await _internal_error()(scope, receive, send)


async def _run_logged(work: Callable[[], None]) -> None:
    try:
        await asyncio.to_thread(work)
    except Exception as error:
        _logger.warning("the work at the start failed", extra={"error": _causes(error)})


def _now() -> datetime:
    return datetime.now(UTC)


def create_app(
    store: Store,
    delivery: Delivery,
    settings: Settings,
    *,
    checker: Checker | None = None,
    clock: Callable[[], datetime] = _now,
    on_start: Callable[[], None] | None = None,
) -> Starlette:
    """The application, over ``store`` and ``delivery``. ``checker`` is the one
    that ``settings`` describes, unless another is given. The application does
    not start with a checker that cannot work, as the API does not.

    ``on_start`` runs in a thread once the application starts, while it already
    serves; a failure of it is logged and stops nothing."""
    # It logs what it cannot read of a body, a byte at a time.
    logging.getLogger("python_multipart").setLevel(logging.ERROR)
    checker = checker or Checker(page_limit=settings.page_limit)
    target = _Target(store, delivery, settings, checker, clock)

    @contextlib.asynccontextmanager
    async def lifespan(_: Starlette) -> AsyncGenerator[None]:
        try:
            await checker.probe()
        except NoVerdictError as error:
            _logger.error("the checker does not work: %s", error)
            raise
        task = asyncio.create_task(_run_logged(on_start)) if on_start else None
        yield
        if task is not None:
            await task

    app = Starlette(
        lifespan=lifespan,
        routes=[
            Route("/v1/jobs", target.submit, methods=["POST"]),
            Route("/v1/jobs/{job_id}", target.read_job, methods=["GET"]),
            Route("/v1/jobs/{job_id}/result", target.read_result, methods=["GET"]),
        ],
        middleware=[Middleware(_Contained)],
        exception_handlers={
            _RefusalError: _refused,
            StoreError: _store_failed,
            HTTPException: _not_an_operation,
        },
    )
    # A path with a slash too many is unknown, not redirected.
    app.router.redirect_slashes = False
    return app
