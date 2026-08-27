"""Tests for AuthMiddleware."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import jwt

from app.api.auth import AuthMiddleware

_SECRET = "test-secret"


def _fake_request(path: str, headers: dict):
    """Build a minimal object exposing the attributes the middleware reads."""
    lower = {k.lower(): v for k, v in headers.items()}
    return SimpleNamespace(
        url=SimpleNamespace(path=path),
        headers=SimpleNamespace(get=lambda name, default=None: lower.get(name, default)),
        state=SimpleNamespace(),
    )


def _dispatch(*, enabled: bool, path: str, headers: dict):
    """Run AuthMiddleware.dispatch and return (request, response)."""
    mw = AuthMiddleware(
        app=None, enabled=enabled, jwt_secret=_SECRET, dev_user="devuser"
    )
    request = _fake_request(path, headers)

    async def call_next(req):
        """Sentinel downstream handler: echoes that the request passed."""
        return SimpleNamespace(passed=True, status_code=200)

    response = asyncio.run(mw.dispatch(request, call_next))
    return request, response


def _token(payload: dict) -> str:
    """Sign a HS256 token with the test secret."""
    return jwt.encode(payload, _SECRET, algorithm="HS256")


def test_valid_token_sets_username():
    token = _token({"username": "Alice"})
    request, response = _dispatch(
        enabled=True, path="/api/me", headers={"Authorization": f"Bearer {token}"}
    )
    assert getattr(response, "passed", False) is True
    assert request.state.username == "alice"


def test_bare_token_without_bearer_scheme_accepted():
    token = _token({"username": "alice"})
    request, response = _dispatch(
        enabled=True, path="/api/me", headers={"Authorization": token}
    )
    assert getattr(response, "passed", False) is True
    assert request.state.username == "alice"


def test_missing_token_rejected():
    _, response = _dispatch(enabled=True, path="/api/me", headers={})
    assert response.status_code == 401


def test_invalid_token_rejected():
    _, response = _dispatch(
        enabled=True, path="/api/me", headers={"Authorization": "Bearer not-a-jwt"}
    )
    assert response.status_code == 401


def test_expired_token_rejected():
    exp = datetime.now(tz=timezone.utc) - timedelta(hours=1)
    token = _token({"username": "alice", "exp": exp})
    _, response = _dispatch(
        enabled=True, path="/api/me", headers={"Authorization": f"Bearer {token}"}
    )
    assert response.status_code == 401


def test_dev_header_ignored_when_enabled():
    _, response = _dispatch(
        enabled=True, path="/api/me", headers={"X-Auth-Username": "spoofed"}
    )
    assert response.status_code == 401


def test_dev_header_trusted_when_disabled():
    request, response = _dispatch(
        enabled=False, path="/api/me", headers={"X-Auth-Username": "DevPerson"}
    )
    assert getattr(response, "passed", False) is True
    assert request.state.username == "devperson"


def test_dev_fallback_user_when_disabled():
    request, response = _dispatch(enabled=False, path="/api/me", headers={})
    assert getattr(response, "passed", False) is True
    assert request.state.username == "devuser"


def test_public_path_stays_open():
    _, response = _dispatch(enabled=True, path="/healthz", headers={})
    assert getattr(response, "passed", False) is True
