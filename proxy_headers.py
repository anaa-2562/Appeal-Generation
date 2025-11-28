from typing import Iterable, Optional
from starlette.types import ASGIApp, Receive, Scope, Send

class ProxyHeadersMiddleware:
    def __init__(self, app: ASGIApp, trusted_hosts: Optional[Iterable[str]] = None):
        self.app = app
        self.trusted_hosts = list(trusted_hosts or [])

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        headers = dict(scope["headers"])
        client = scope.get("client")

        # Handle X-Forwarded-For
        x_forwarded_for = headers.get(b"x-forwarded-for")
        if x_forwarded_for:
            forwarded_for = x_forwarded_for.decode("latin-1").split(",")[0].strip()
            scope["client"] = (forwarded_for, client[1] if client else 0)

        # Handle X-Forwarded-Proto
        x_forwarded_proto = headers.get(b"x-forwarded-proto")
        if x_forwarded_proto:
            scope["scheme"] = x_forwarded_proto.decode("latin-1").split(",")[0].strip()

        await self.app(scope, receive, send)

