"""HTTP boundaries shared by the FastAPI and remote MCP facades."""

from __future__ import annotations

import asyncio

from starlette.responses import JSONResponse

from .db import schema_ready


class ServiceRuntime:
    """Serve minimal probes outside auth and drain only pools owned by the app."""

    def __init__(self, app, *, pool, owns_pool: bool):
        self.app = app
        self.pool = pool
        self.owns_pool = owns_pool

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            try:
                return await self.app(scope, receive, send)
            finally:
                if self.owns_pool:
                    await asyncio.to_thread(self.pool.close)
        if scope["type"] == "http" and scope["method"] == "GET":
            path = scope["path"]
            if path in {"/livez", "/readyz"}:
                ready = path == "/livez" or await asyncio.to_thread(
                    schema_ready, self.pool
                )
                response = JSONResponse(
                    {"ok": ready},
                    status_code=200 if ready else 503,
                    headers={"Cache-Control": "no-store"},
                )
                return await response(scope, receive, send)
        return await self.app(scope, receive, send)
