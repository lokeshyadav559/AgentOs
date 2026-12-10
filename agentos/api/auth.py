from __future__ import annotations
"""
Single-operator auth (§3.4, §20). Port of src/api/auth.ts.

UI: session cookie holding an HMAC-signed, expiring claim (never the raw
operator token). CLI: bearer operator token, or a signed token.
"""
import base64
import hashlib
import hmac
import json
import time

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from agentos.config import safe_equal

COOKIE_NAME = "agentos_session"
MAX_AGE = 60 * 60 * 24 * 30  # 30 days


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _sig(secret: str, body: str) -> str:
    return _b64(hmac.new(secret.encode(), body.encode(), hashlib.sha256).digest())


def sign_token(secret: str, max_age: int = MAX_AGE) -> str:
    body = _b64(json.dumps({"sub": "operator", "exp": int(time.time()) + max_age}).encode())
    return f"{body}.{_sig(secret, body)}"


def verify_token(secret: str, token: str | None) -> bool:
    if not token or token.count(".") != 1:
        return False
    body, sig = token.split(".")
    if not hmac.compare_digest(sig, _sig(secret, body)):
        return False
    try:
        claims = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    except ValueError:
        return False
    return claims.get("sub") == "operator" and claims.get("exp", 0) >= time.time()


def require_operator(request: Request) -> None:
    from agentos.config import load_config
    config = load_config()
    cookie = request.cookies.get(COOKIE_NAME)
    auth = request.headers.get("authorization", "")
    bearer = auth[7:].strip() if auth.lower().startswith("bearer ") else None
    if verify_token(config.secret, cookie) or verify_token(config.secret, bearer):
        return
    if bearer and safe_equal(bearer, config.operator_token):
        return
    raise HTTPException(status_code=401, detail="operator authentication required")


def set_session_cookie(response: JSONResponse, secret: str) -> None:
    response.set_cookie(COOKIE_NAME, sign_token(secret), httponly=True, samesite="lax",
                        secure=False, max_age=MAX_AGE, path="/")


def clear_session_cookie(response: JSONResponse) -> None:
    response.delete_cookie(COOKIE_NAME, path="/")
