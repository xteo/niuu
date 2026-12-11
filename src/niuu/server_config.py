"""How Forge's root server runs uvicorn (LEX-3153)."""

from __future__ import annotations

import uvicorn


def uvicorn_config(app: object, *, host: str, port: int) -> uvicorn.Config:
    """The uvicorn configuration Forge's root server runs with.

    ``proxy_headers=False``: uvicorn otherwise replaces a loopback caller's address
    with whatever its ``X-Forwarded-For`` says, so any local process could pass as an
    owner's tailnet device to sender trust (LEX-3153). The peer must be the socket's.
    """
    return uvicorn.Config(
        app,
        host=host,
        port=port,
        log_level="warning",
        access_log=False,
        proxy_headers=False,
    )
