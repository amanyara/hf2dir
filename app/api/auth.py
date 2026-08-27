"""Authentication: verify the SSO/JWT gateway identity on /api requests.

The service is expected to run behind a gateway that authenticates the caller and
forwards a HS256-signed bearer token as ``Authorization: Bearer <jwt>``, whose
payload carries ``{"username": ...}``. AuthMiddleware guards every ``/api`` path;
the static UI, ``/`` and ``/healthz`` stay public.

For local / no-gateway runs set ``auth_enabled=False``: the ``X-Auth-Username``
header is then trusted (falling back to ``auth_dev_user``). That dev bypass is
deliberately ignored while ``auth_enabled`` is True, so an identity cannot be
forged by simply sending ``X-Auth-Username`` to an exposed port.
"""
from __future__ import annotations

import jwt
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

_AUTH_HEADER = "authorization"
_DEV_HEADER = "x-auth-username"


class AuthMiddleware(BaseHTTPMiddleware):
    """Populate ``request.state.username`` for /api calls, or reject with 401."""

    def __init__(self, app, *, enabled: bool, jwt_secret: str, dev_user: str):
        """Store the auth mode, HS256 secret, and dev username."""
        super().__init__(app)
        self._enabled = enabled
        self._jwt_secret = jwt_secret
        self._dev_user = dev_user

    async def dispatch(self, request: Request, call_next):
        """Guard /api paths; leave static assets, / and /healthz public."""
        if not request.url.path.startswith("/api"):
            return await call_next(request)

        if not self._enabled:
            request.state.username = (
                request.headers.get(_DEV_HEADER) or self._dev_user
            ).strip().lower()
            return await call_next(request)

        token = _bearer_token(request.headers.get(_AUTH_HEADER))
        if not token:
            return JSONResponse(
                {"detail": "unauthenticated: missing Authorization bearer token"},
                status_code=401,
            )
        try:
            payload = jwt.decode(token, self._jwt_secret, algorithms=["HS256"])
        except jwt.ExpiredSignatureError:
            return JSONResponse(
                {"detail": "authentication failed: token expired"}, status_code=401
            )
        except jwt.InvalidTokenError:
            return JSONResponse(
                {"detail": "authentication failed: invalid token"}, status_code=401
            )

        username = (payload.get("username") or "").strip().lower()
        if not username:
            return JSONResponse(
                {"detail": "authentication failed: token carries no username"},
                status_code=401,
            )
        request.state.username = username
        return await call_next(request)


def _bearer_token(header: str | None) -> str:
    """Extract the token from an ``Authorization`` header value.

    A bare token is accepted too: gateways differ on whether they prepend the
    scheme, and rejecting one of the two forms only produces puzzling 401s.
    """
    raw = (header or "").strip()
    if not raw:
        return ""
    scheme, _, rest = raw.partition(" ")
    if scheme.lower() == "bearer":
        return rest.strip()
    return raw


def current_username(request: Request) -> str:
    """FastAPI dependency: the authenticated caller's username."""
    username = getattr(request.state, "username", None)
    if not username:
        raise HTTPException(status_code=401, detail="unauthenticated")
    return username
