"""The engine client and an **engine** that stops serving: what it resends, over
which connection. The engines here are a stub over real connections, as which
connection a request goes over is the point."""

import asyncio
import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

import pytest

from slm_ocr.engine import Completion, EngineClient

pytestmark = pytest.mark.anyio

_ANSWER = json.dumps(
    {
        "choices": [{"message": {"content": "x"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1},
    }
).encode()


@dataclass
class Engines:
    """Engines behind one address, as behind a Kubernetes Service: a connection
    stays with the engine that accepted it, and a new one reaches an engine that
    still serves."""

    url: str = ""
    opened: int = 0
    seen: list[int] = field(default_factory=list[int])
    """The connection each request came over, numbered in the order opened."""
    draining: set[int] = field(default_factory=set[int])
    """Connections to a draining engine: it answers 503 and, as the simulator,
    keeps the connection open."""
    gone: set[int] = field(default_factory=set[int])
    """Connections to an engine that has stopped: it closes them on the next
    request, unanswered."""

    async def serve(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self.opened += 1
        connection = self.opened
        try:
            while True:
                head = await reader.readuntil(b"\r\n\r\n")
                [length] = [
                    int(line.split(b":")[1])
                    for line in head.split(b"\r\n")
                    if line.lower().startswith(b"content-length:")
                ]
                await reader.readexactly(length)
                self.seen.append(connection)
                # Long enough that requests sent together open a connection each.
                await asyncio.sleep(0.05)
                if connection in self.gone:
                    break
                status, body = b"200 OK", _ANSWER
                if connection in self.draining:
                    status, body = b"503 Service Unavailable", b"{}"
                writer.write(
                    b"HTTP/1.1 %s\r\nContent-Type: application/json\r\n"
                    b"Content-Length: %d\r\n\r\n%s" % (status, len(body), body)
                )
                await writer.drain()
        except asyncio.IncompleteReadError:
            pass  # The client closed the connection.
        finally:
            writer.close()


@asynccontextmanager
async def engines() -> AsyncGenerator[Engines]:
    stub = Engines()
    server = await asyncio.start_server(stub.serve, "127.0.0.1", 0)
    stub.url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
    async with server:
        yield stub


async def no_wait(seconds: float) -> None:
    pass


async def read_page(client: EngineClient) -> Completion:
    return await client.complete(b"image", media_type="image/png", prompt="Read.")


async def test_later_requests_leave_a_draining_engine_for_one_that_serves() -> None:
    async with (
        engines() as stub,
        EngineClient(stub.url, "test/recogniser", sleep=no_wait) as client,
    ):
        # Two requests at once open two connections, one to each engine.
        await asyncio.gather(read_page(client), read_page(client))
        draining = stub.seen[0]
        stub.draining.add(draining)
        before = len(stub.seen)

        # One at a time, as the later regions of a parse are.
        answers = [await read_page(client) for _ in range(6)]

    assert [answer.text for answer in answers] == ["x"] * 6
    # The connection that answered 503 is not used again.
    assert stub.seen[before:].count(draining) <= 1


async def test_a_resend_goes_to_no_other_connection_kept_to_a_draining_engine() -> None:
    async with (
        engines() as stub,
        EngineClient(stub.url, "test/recogniser", sleep=no_wait) as client,
    ):
        # Eight connections are kept, and the engine at their end drains: more of
        # them than one request has attempts.
        await asyncio.gather(*(read_page(client) for _ in range(8)))
        stub.draining.update(range(1, stub.opened + 1))

        answer = await read_page(client)

    assert answer.attempts == 2


async def test_a_resend_after_a_broken_connection_goes_over_a_new_one() -> None:
    async with (
        engines() as stub,
        EngineClient(stub.url, "test/recogniser", sleep=no_wait) as client,
    ):
        await asyncio.gather(*(read_page(client) for _ in range(8)))
        stub.gone.update(range(1, stub.opened + 1))

        answer = await read_page(client)

    assert answer.attempts == 2


async def test_a_connection_a_resend_used_is_not_kept() -> None:
    async with (
        engines() as stub,
        EngineClient(stub.url, "test/recogniser", sleep=no_wait) as client,
    ):
        # Eight kept connections drain, so eight resends open eight more.
        await asyncio.gather(*(read_page(client) for _ in range(8)))
        stub.draining.update(range(1, stub.opened + 1))
        await asyncio.gather(*(read_page(client) for _ in range(8)))
        # A later request opens a connection of its own; then every engine reached
        # so far drains, those the resends reached among them.
        await read_page(client)
        stub.draining.update(range(1, stub.opened + 1))

        answer = await read_page(client)

    assert answer.attempts == 2
