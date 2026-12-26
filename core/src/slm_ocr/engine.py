"""A client for an OpenAI-compatible **engine**.

``EngineClient.complete`` sends one image and a prompt as a chat completion. It
returns the engine's answer or raises an ``EngineError``: a failure is never an
empty answer.

A request is sent again after a connection error or a 429, 502, 503 or 504, as
``RetryPolicy`` says, and within ``Timeouts.overall``. Nothing else is retried.
Every answer and every error says how many times the request was sent.

The simulator, while it drains as an engine being removed does, answers 503 and
can keep the connection open. So a connection that answered 503 is closed, and a
request that is sent again goes over a new connection, which an address with
several engines behind it can give to another. That leaves a draining engine only
if it answers 503 or breaks the connection. A real vLLM, read from its source and
not run, does neither, and its answers are not sent again (issue #212).

One redirect is followed: a 303 whose ``Location`` has the scheme, host and port
that were asked, so that nothing is sent anywhere else. Modal answers a request
still running after 150 s with one, to fetch the answer by. It is followed with a
``GET``, which a retry then repeats, so that the request's body, and with it a
generation, is not sent twice. It does not count as sending the request again.
"""

import asyncio
import base64
import functools
import random as random_module
import re
import ssl
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from enum import StrEnum
from types import TracebackType
from typing import Self

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

_COMPLETIONS = "/v1/chat/completions"
# vLLM and SGLang answer this once they serve, and so does the simulator.
_HEALTH = "/health"

_UNAVAILABLE = 503
_RETRIED_STATUSES = frozenset({429, 502, _UNAVAILABLE, 504})

# The most redirects one call, or one readiness question, follows: with Modal's
# one every 150 s, about 50 minutes (C61).
_MAX_REDIRECTS = 20

# The connection could not be made, or broke before the answer had arrived.
# Another attempt can succeed, and repeating a completion changes nothing.
_CONNECTION_ERRORS = (
    httpx.NetworkError,
    httpx.ConnectTimeout,
    httpx.RemoteProtocolError,
)

# `stream` changes the form of the answer, which the client could then not read.
_RESERVED_FIELDS = frozenset({"model", "messages", "stream"})

# Visible ASCII, with spaces and tabs only between. Left to `httpx`, a value of
# another form, such as a secret with the newline of its file, fails only when a
# request is sent, with an error that quotes it.
_HEADER_VALUE = re.compile(r"(?:[!-~]+(?:[ \t]+[!-~]+)*)?")


def check_headers(headers: Mapping[str, str]) -> None:
    """Raise ``ValueError`` for a header whose value HTTP does not allow, naming
    the header and leaving the value out, as it can be a secret."""
    for name, value in headers.items():
        if not _HEADER_VALUE.fullmatch(value):
            raise ValueError(f"the value of header {name!r} is not legal in HTTP")


class EngineError(Exception):
    """A request to the engine failed.

    ``attempts`` is how many times the request was sent.
    """

    def __init__(self, message: str, *, attempts: int) -> None:
        super().__init__(message)
        self.attempts = attempts

    def __reduce__(
        self,
    ) -> tuple[Callable[..., "EngineError"], tuple[object, ...], dict[str, object]]:
        # For pickle. An exception's own way calls `__init__` with `args`, which
        # is the message alone and too little for most of these.
        return _restore, (type(self), *self.args), self.__dict__


def _restore(kind: type[EngineError], *args: object) -> EngineError:
    """An error of ``kind`` with ``args``, made without calling ``__init__``."""
    return kind.__new__(kind, *args)


class EngineTimeoutError(EngineError):
    """The engine did not answer in time."""


class EngineUnavailableError(EngineError):
    """The engine could not be reached, or said that it cannot serve now.

    ``status`` is the status the last attempt got, or ``None`` if it got no
    answer.
    """

    def __init__(self, message: str, *, attempts: int, status: int | None) -> None:
        super().__init__(message, attempts=attempts)
        self.status = status


class EngineRejectedError(EngineError):
    """The engine answered with an error status that is not retried, or with a
    redirect that is not followed.

    ``body`` is its answer. It is left out of the message, because it can quote
    the request and messages reach logs.
    """

    def __init__(
        self, status: int, body: str, *, attempts: int, message: str | None = None
    ) -> None:
        super().__init__(
            message or f"the engine rejected the request with status {status}",
            attempts=attempts,
        )
        self.status = status
        self.body = body


class MalformedResponseError(EngineError):
    """The engine reported success, but its answer is not a usable chat
    completion.

    The answer is in ``body``. It is left out of the message, because it can
    quote the document and messages reach logs.
    """

    def __init__(self, reason: str, body: str, *, attempts: int) -> None:
        super().__init__(
            f"the engine's answer is not a chat completion: {reason}", attempts=attempts
        )
        self.body = body


class FinishReason(StrEnum):
    """Why the engine stopped writing."""

    STOP = "stop"
    LENGTH = "length"


@dataclass(frozen=True)
class Completion:
    """The engine's answer to one request."""

    text: str
    finish_reason: FinishReason
    prompt_tokens: int
    completion_tokens: int
    attempts: int
    """How many times the request was sent."""

    @property
    def cut_off(self) -> bool:
        """Whether the token limit ended the text before the engine had."""
        return self.finish_reason is FinishReason.LENGTH


@dataclass(frozen=True, kw_only=True)
class Timeouts:
    """How long the client waits, in seconds."""

    connect: float = 10.0
    """To open a connection."""

    read: float = 180.0
    """For the engine to send more, and to accept more of the request. It is
    longer than the 150 s after which Modal answers a request still running with
    a redirect, so that the redirect arrives first."""

    overall: float = 300.0
    """For one call, with all its attempts, the waits between them and the
    redirects followed."""


@dataclass(frozen=True, kw_only=True)
class RetryPolicy:
    """How often a failed request is sent again, and how long after.

    The wait before the next attempt is a random time between half of a step and
    all of it. The step is ``initial_backoff`` seconds after the first attempt
    and doubles after each, up to ``max_backoff``. An engine that names a wait in
    ``Retry-After`` gets that wait instead.

    After a 503 the last attempt waits longer if it has to, until ``drain``
    seconds after the first 503: an engine that is draining answers 503 until it
    has finished what it had. If the overall timeout leaves no time for that, the
    wait is the usual one.
    """

    max_attempts: int = 4
    """How often a request is sent, the first time included."""

    initial_backoff: float = 1.0
    max_backoff: float = 30.0

    drain: float = 30.0
    """The longest an engine drains for, as the Kubernetes target's does."""

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ValueError("max_attempts is at least 1")

    def backoff(self, attempt: int, jitter: float) -> float:
        """The wait after attempt number ``attempt``, with ``jitter`` in [0, 1]."""
        doublings = min(attempt - 1, 62)  # Beyond this a float could overflow.
        step = min(self.max_backoff, self.initial_backoff * 2.0**doublings)
        return step * (1 + jitter) / 2


class _Model(BaseModel):
    # Strict, so that nothing is turned into the type that was expected.
    model_config = ConfigDict(strict=True)


class _Message(_Model):
    content: str


class _Choice(_Model):
    message: _Message
    # Any other reason, such as `abort`, means the text is not the engine's answer.
    finish_reason: FinishReason


class _Usage(_Model):
    prompt_tokens: int
    completion_tokens: int


class _ChatCompletion(_Model):
    choices: list[_Choice] = Field(min_length=1)
    usage: _Usage


def _read_completion(response: httpx.Response, attempts: int) -> Completion:
    try:
        answer = _ChatCompletion.model_validate_json(response.content)
    except ValidationError as error:
        reason = "; ".join(
            ": ".join(
                part
                for part in (".".join(map(str, found["loc"])), found["msg"])
                if part
            )
            for found in error.errors(include_input=False, include_url=False)
        )
        # `from None`: pydantic's own message quotes the answer.
        raise MalformedResponseError(reason, response.text, attempts=attempts) from None
    choice = answer.choices[0]
    return Completion(
        text=choice.message.content,
        finish_reason=choice.finish_reason,
        prompt_tokens=answer.usage.prompt_tokens,
        completion_tokens=answer.usage.completion_tokens,
        attempts=attempts,
    )


def _retry_after(response: httpx.Response) -> float | None:
    """The wait ``Retry-After`` asks for, in seconds, if it asks for one."""
    value = response.headers.get("Retry-After", "")
    if value.isascii() and value.isdigit():
        return float(value)
    retry_at = _http_date(value)
    if retry_at is None:
        return None
    # Counted from the engine's clock when it sends one, as ours may differ.
    now = _http_date(response.headers.get("Date", "")) or datetime.now(UTC)
    return max(0.0, (retry_at - now).total_seconds())


def _http_date(value: str) -> datetime | None:
    try:
        date = parsedate_to_datetime(value)
    except (ValueError, OverflowError):  # The latter for a field out of range.
        return None
    return date if date.tzinfo else date.replace(tzinfo=UTC)


def _origin(url: httpx.URL) -> tuple[str, str, int | None]:
    return url.scheme, url.host, url.port  # `httpx` gives no default port.


def _redirect_target(
    response: httpx.Response, *, followed: int, attempts: int
) -> httpx.URL | None:
    """Where to ``GET`` the rest of the answer from, or ``None`` if ``response``
    is not a 303 with a ``Location``.

    Only the URL's own scheme, host and port are followed to, so that nothing is
    sent to another, and only ``followed`` times of ``_MAX_REDIRECTS``. A 303
    that cannot be followed raises.
    """
    # `httpx` resolves `Location` against the URL it asked, and sends nothing.
    target = response.next_request
    if response.status_code != 303 or target is None:
        return None
    asked = response.request.url
    # The messages do not quote `Location`, which is the engine's answer.
    if _origin(target.url) != _origin(asked):
        reason = "the engine redirected with status 303 to another origin"
    elif followed >= _MAX_REDIRECTS:
        reason = f"the engine redirected more than {_MAX_REDIRECTS} times, status 303"
    else:
        # The user and password of the engine's URL, not any in `Location`.
        return target.url.copy_with(userinfo=asked.userinfo)
    raise EngineRejectedError(303, response.text, attempts=attempts, message=reason)


def _unreadable_redirect(error: Exception) -> bool:
    """Whether ``error``, raised in sending a request that was built, is of a
    ``Location`` that is not a URL.

    ``httpx`` reports most as a broken connection, ``InvalidURL`` its context,
    and lets ``InvalidURL`` or ``idna``'s ``UnicodeError`` out for the rest.
    """
    if isinstance(error, httpx.RemoteProtocolError):
        return isinstance(error.__context__, httpx.InvalidURL)
    return isinstance(error, httpx.InvalidURL | UnicodeError)


def _not_sent(error: httpx.HTTPError, attempts: int) -> EngineUnavailableError:
    """The error for a request that another attempt would not get through."""
    return EngineUnavailableError(
        f"the request could not be sent: {type(error).__name__}",
        attempts=attempts,
        status=None,
    )


def _cause(error: httpx.HTTPError) -> httpx.HTTPError | None:
    """``error``, unless a traceback must not show it."""
    # A `LocalProtocolError` quotes what it refused, such as a header's value.
    return None if isinstance(error, httpx.LocalProtocolError) else error


@dataclass
class _Sent:
    """How often one request has been sent. The count outlives the attempt that
    is abandoned at the overall timeout."""

    attempts: int = 0


class EngineClient:
    """Sends requests to one engine, for one served model.

    ``base_url`` is where the engine is, without ``/v1``. ``headers`` go with
    every request; a value that HTTP does not allow is a ``ValueError``. Close
    the client with ``aclose``, or use it with ``async with``.

    An engine's certificate is checked against ``certifi``'s bundle: the system
    store and ``SSL_CERT_FILE`` are not read. To trust a private CA, pass
    ``ssl_context``, such as ``ssl.create_default_context(cafile=...)``, which
    then takes the bundle's place.

    ``transport``, ``sleep``, ``random`` and ``clock`` are for tests: how a
    request is sent, how the client waits, the jitter in [0, 1] and the time in
    seconds.
    """

    def __init__(
        self,
        base_url: str,
        model: str,
        *,
        headers: Mapping[str, str] | None = None,
        timeouts: Timeouts | None = None,
        retry: RetryPolicy | None = None,
        ssl_context: ssl.SSLContext | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
        random: Callable[[], float] = random_module.random,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        check_headers(headers or {})
        self._model = model
        self._timeouts = timeouts or Timeouts()
        self._retry = retry or RetryPolicy()
        self._sleep = sleep
        self._random = random
        self._clock = clock
        client = functools.partial(
            httpx.AsyncClient,
            base_url=base_url,
            headers=headers,
            transport=transport,
            # `True` is the certificates of `certifi`'s bundle.
            verify=True if ssl_context is None else ssl_context,
            timeout=httpx.Timeout(
                connect=self._timeouts.connect,
                read=self._timeouts.read,
                write=self._timeouts.read,
                # `overall` bounds the wait for a free connection.
                pool=None,
            ),
            # Documents go to `base_url` and nowhere else, so no proxy is taken
            # from the environment.
            trust_env=False,
        )
        # How many requests run at once is the caller's choice.
        self._http = client(
            limits=httpx.Limits(max_connections=None, max_keepalive_connections=20)
        )
        # A request that is sent again keeps no connection, so it goes over a new
        # one: the others kept may lead to the engine that just failed it.
        self._resending = client(
            limits=httpx.Limits(max_connections=None, max_keepalive_connections=0)
        )

    async def aclose(self) -> None:
        await self._http.aclose()
        await self._resending.aclose()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def complete(
        self,
        image: bytes,
        *,
        media_type: str,
        prompt: str,
        sampling: Mapping[str, object] | None = None,
    ) -> Completion:
        """The engine's answer to ``prompt`` about ``image``.

        ``media_type`` is that of ``image``, such as ``image/png``. ``sampling``
        is added to the request as it is: ``max_tokens``, ``temperature`` and
        vLLM's own fields such as ``repetition_penalty`` and ``top_k``.
        """
        fields = dict(sampling or {})
        if reserved := _RESERVED_FIELDS & fields.keys():
            raise ValueError(f"the client sets {', '.join(sorted(reserved))} itself")
        url = f"data:{media_type};base64,{base64.b64encode(image).decode('ascii')}"
        content = [
            {"type": "image_url", "image_url": {"url": url}},
            {"type": "text", "text": prompt},
        ]
        body = fields | {
            "model": self._model,
            "messages": [{"role": "user", "content": content}],
        }
        overall = self._timeouts.overall
        sent = _Sent()
        try:
            async with asyncio.timeout(overall):
                response = await self._send(body, sent)
        except TimeoutError:
            raise EngineTimeoutError(
                "the engine did not answer within the overall timeout of "
                f"{overall:g} s",
                attempts=sent.attempts,
            ) from None
        return _read_completion(response, sent.attempts)

    async def wait_until_ready(
        self, *, timeout: float = 600.0, interval: float = 1.0
    ) -> None:
        """Return once the engine answers ``GET /health`` with success.

        For a **cold start**: asks every ``interval`` seconds for up to
        ``timeout`` seconds, through connection errors, timeouts and error
        statuses. Waiting does not mend the request, so these are raised at
        once: a 4xx other than 408 and 429, a 3xx that is not followed (any but
        a 303 with a ``Location``, one to another origin, the 21st of one
        question) and a ``Location`` that is not a URL. After a redirected
        question fails, ``/health`` is asked afresh. The timeout error names the
        last failure, and has its exception as the cause if it raised one.
        """
        last, cause = "no answer yet", None
        attempts = 0
        try:
            async with asyncio.timeout(timeout):
                started = self._clock()
                while True:
                    attempts += 1
                    why_not = await self._not_ready(attempts)
                    if why_not is None:
                        return
                    last, cause = why_not
                    if self._clock() - started + interval >= timeout:
                        break
                    await self._sleep(interval)
        except TimeoutError:
            pass  # A request was still running at the deadline.
        raise EngineTimeoutError(
            f"the engine was not ready within {timeout:g} s: {last}", attempts=attempts
        ) from cause

    async def ask_ready(self) -> str | None:
        """Ask the engine once whether it is ready: ``None`` if it answers
        ``GET /health`` with success, else why not.

        For a caller that keeps its own watch on an engine, and sets its own time
        limit. It raises what waiting cannot mend, as ``wait_until_ready`` does.
        """
        why_not = await self._not_ready(1)
        return None if why_not is None else why_not[0]

    async def _not_ready(self, attempts: int) -> tuple[str, Exception | None] | None:
        """One readiness question: ``None`` if the engine is ready, else why not
        and the exception that said so, if one did. It raises what waiting cannot
        mend."""
        try:
            response = await self._ask_health(attempts)
        except (*_CONNECTION_ERRORS, httpx.TimeoutException) as error:
            last = type(error).__name__
            if message := str(error):
                last = f"{last}: {message}"
            return last, error
        except httpx.HTTPError as error:
            raise _not_sent(error, attempts) from _cause(error)
        if response.is_success:
            return None
        status = response.status_code
        # A redirect here is one that is not followed.
        if response.is_redirect or (
            response.is_client_error and status not in {408, 429}
        ):
            raise EngineRejectedError(status, response.text, attempts=attempts)
        return f"status {status}", None

    async def _exchange(
        self,
        method: str,
        url: httpx.URL | str,
        *,
        attempts: int,
        content: Mapping[str, object] | None = None,
        resend: bool = False,
    ) -> httpx.Response:
        """The engine's response to one request, sent once. A ``resend`` goes
        over a new connection.

        A ``Location`` that is not a URL is an ``EngineError``, which is not
        retried: that would send the request again.
        """
        # Built outside the `try`: what fails here is the client's own URL or
        # body, not the engine's answer.
        http = self._resending if resend else self._http
        request = http.build_request(method, url, json=content)
        try:
            response = await http.send(request, stream=True)
            try:
                # A 503's body is left unread, which closes its connection: an
                # engine that is draining answers 503 and keeps it open.
                if response.status_code != _UNAVAILABLE:
                    await response.aread()
            finally:
                await response.aclose()
            return response
        except (httpx.RemoteProtocolError, httpx.InvalidURL, UnicodeError) as error:
            if not _unreadable_redirect(error):
                raise
        # Outside the `except`, so that the error, which quotes `Location`, is not
        # even the context of this one.
        raise EngineError(
            "the engine redirected to what is not a URL", attempts=attempts
        )

    async def _ask_health(self, attempts: int) -> httpx.Response:
        """The answer to one readiness question, its redirects followed."""
        response = await self._exchange("GET", _HEALTH, attempts=attempts)
        followed = 0
        while target := _redirect_target(
            response, followed=followed, attempts=attempts
        ):
            response = await self._exchange("GET", target, attempts=attempts)
            followed += 1
        return response

    async def _send(self, body: Mapping[str, object], sent: _Sent) -> httpx.Response:
        """The first successful response to ``body``, retrying as the policy says.

        Counts the attempts in ``sent``.
        """
        started = self._clock()
        method, url, content = "POST", httpx.URL(_COMPLETIONS), body
        redirects = 0
        # When an engine that has answered 503 has finished draining.
        drained: float | None = None
        sent.attempts += 1
        while True:
            attempts = sent.attempts
            status, wait, cause = None, None, None
            try:
                response = await self._exchange(
                    method,
                    url,
                    attempts=attempts,
                    content=content,
                    resend=attempts > 1,
                )
            except _CONNECTION_ERRORS as error:
                failure, cause = type(error).__name__, error
            except httpx.TimeoutException as error:
                raise EngineTimeoutError(
                    f"the engine did not answer in time: {type(error).__name__}",
                    attempts=attempts,
                ) from error
            except httpx.DecodingError as error:
                raise MalformedResponseError(
                    type(error).__name__, "", attempts=attempts
                ) from error
            except httpx.HTTPError as error:
                raise _not_sent(error, attempts) from _cause(error)
            else:
                if target := _redirect_target(
                    response, followed=redirects, attempts=attempts
                ):
                    # The same request carried on, so it is not sent again, and a
                    # retry from here repeats the `GET`.
                    method, url, content = "GET", target, None
                    redirects += 1
                    continue
                if response.is_success:
                    return response
                status = response.status_code
                if status not in _RETRIED_STATUSES:
                    raise EngineRejectedError(status, response.text, attempts=attempts)
                failure, wait = f"status {status}", _retry_after(response)
                if status == _UNAVAILABLE and drained is None:
                    drained = self._clock() + self._retry.drain

            unavailable = f"the engine was unavailable: {failure}, attempt {attempts}"
            if attempts >= self._retry.max_attempts:
                raise EngineUnavailableError(
                    unavailable, attempts=attempts, status=status
                ) from cause
            left = self._timeouts.overall - (self._clock() - started)
            if wait is None:
                wait = self._retry.backoff(attempts, self._random())
                last = attempts + 1 == self._retry.max_attempts
                if last and drained is not None:
                    draining = drained - self._clock()
                    if wait < draining < left:
                        wait = draining
            if wait >= left:
                raise EngineUnavailableError(
                    f"{unavailable}; the overall timeout of "
                    f"{self._timeouts.overall:g} s leaves no time for another",
                    attempts=attempts,
                    status=status,
                ) from cause
            await self._sleep(wait)
            sent.attempts += 1
