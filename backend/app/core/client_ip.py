"""The address of the visitor, for rate limits (never stored in clear text).

* Own server (Docker + Traefik): uvicorn rewrites `request.client` from `X-Forwarded-For`
  when the proxy is trusted (`FORWARDED_ALLOW_IPS` in compose.yml), so `request.client.host`
  is already the visitor.
* Vercel (the `VERCEL` env var is set): the function sits behind Vercel's edge, which sets
  the client address headers itself and overwrites values sent by the visitor. We read
  `x-vercel-forwarded-for`, then `x-real-ip`, then the first `x-forwarded-for` entry.
* Anywhere else the forwarded headers are ignored (a visitor could forge them).
"""

import os

from starlette.requests import Request

VERCEL_HEADERS = ("x-vercel-forwarded-for", "x-real-ip", "x-forwarded-for")


def get_client_ip(request: Request) -> str | None:
    if os.environ.get("VERCEL"):
        for name in VERCEL_HEADERS:
            value = request.headers.get(name)
            if value:
                first = value.split(",")[0].strip()
                if first:
                    return first
    return request.client.host if request.client else None
