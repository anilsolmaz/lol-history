"""Shared HS256 JWT SSO authentication compatible with anilsolmaz.com subdomains."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
from typing import Any

from fastapi import Request

AUTH_COOKIE_NAME = "as_auth_token"


def get_jwt_secret() -> str:
    return (os.environ.get("JWT_SECRET") or "").strip()


def get_admin_user() -> str:
    return (os.environ.get("ADMIN_USER") or "").strip()


def get_admin_password() -> str:
    return (os.environ.get("ADMIN_PASSWORD") or "").strip()


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("utf-8").rstrip("=")


def _b64url_decode(s: str) -> bytes:
    pad = "=" * (4 - (len(s) % 4)) if len(s) % 4 != 0 else ""
    return base64.urlsafe_b64decode(s + pad)


def create_auth_token(user: dict[str, Any], expires_in_sec: int = 30 * 24 * 60 * 60) -> str:
    secret = get_jwt_secret()
    if not secret:
        raise RuntimeError("JWT_SECRET is not configured")
    header = {"alg": "HS256", "typ": "JWT"}
    now = int(time.time())
    payload = {**user, "iat": now, "exp": now + expires_in_sec}

    h_b64 = _b64url_encode(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    p_b64 = _b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    sig_input = f"{h_b64}.{p_b64}".encode("utf-8")
    sig = hmac.new(secret.encode("utf-8"), sig_input, hashlib.sha256).digest()
    return f"{h_b64}.{p_b64}.{_b64url_encode(sig)}"


def verify_auth_token(token: str | None) -> dict[str, Any] | None:
    secret = get_jwt_secret()
    if not secret or not token or not isinstance(token, str):
        return None
    parts = token.split(".")
    if len(parts) != 3:
        return None
    h_b64, p_b64, s_b64 = parts
    try:
        sig_input = f"{h_b64}.{p_b64}".encode("utf-8")
        expected = hmac.new(secret.encode("utf-8"), sig_input, hashlib.sha256).digest()
        if not hmac.compare_digest(_b64url_encode(expected), s_b64):
            return None
        payload = json.loads(_b64url_decode(p_b64).decode("utf-8"))
        if payload.get("exp") and int(payload["exp"]) < int(time.time()):
            return None
        if payload.get("username") and payload.get("role") == "admin":
            return {"username": payload["username"], "role": payload["role"]}
    except Exception:
        return None
    return None


def get_current_admin(request: Request) -> dict[str, Any] | None:
    token = request.cookies.get(AUTH_COOKIE_NAME)
    if token:
        user = verify_auth_token(token)
        if user:
            return user

    auth_header = request.headers.get("authorization", "")
    if auth_header.lower().startswith("bearer "):
        return verify_auth_token(auth_header[7:].strip())

    return None
