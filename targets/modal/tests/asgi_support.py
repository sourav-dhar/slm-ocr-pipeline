"""One request to the Modal target's application, over ASGI."""

import asyncio

import httpx
from starlette.applications import Starlette


def send(
    app: Starlette,
    method: str,
    path: str,
    body: bytes = b"",
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    async def request() -> httpx.Response:
        transport = httpx.ASGITransport(app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://target"
        ) as client:
            return await client.request(method, path, content=body, headers=headers)

    return asyncio.run(request())
