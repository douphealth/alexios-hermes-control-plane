"""Request-size limit that also covers bodies without Content-Length (chunked uploads).

The guard middleware rejects an oversized Content-Length up front; this ASGI layer counts the bytes
actually received and stops reading at the limit, so a chunked or lying client cannot stream an
unbounded body into memory. FastAPI re-raises an HTTPException raised while reading the body, so
the client gets a 413 through the normal error handler.
"""

from typing import Any

from fastapi import HTTPException

Message = dict[str, Any]


class BodyLimit:
    def __init__(self, app: Any, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Message, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        received = 0

        async def limited() -> Message:
            nonlocal received
            message: Message = await receive()
            if message.get("type") == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_bytes:
                    raise HTTPException(413, "Request body too large")
            return message

        await self.app(scope, limited, send)
