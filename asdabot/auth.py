"""Authentication — token management and automatic refresh."""

from __future__ import annotations

import base64
import json
import time

from asdabot.config import SFCC_ORG, SFCC_PROXY_BASE, load_account, save_account

SLAS_CLIENT_ID = "e68ca36d-6516-4704-b705-06b74f85ef2e"
TOKEN_REFRESH_URL = f"{SFCC_PROXY_BASE}/shopper/auth/v1/organizations/{SFCC_ORG}/oauth2/token"
_DEFAULT_REFRESH_TTL = 90 * 86400


class AuthError(Exception):
    """Raised when authentication is missing or invalid."""


def require_account() -> dict:
    """Load account or raise AuthError if not logged in."""
    account = load_account()
    if not account:
        raise AuthError("Not logged in. Run 'asdabot auth login' first.")
    return account


def decode_jwt_payload(token: str) -> dict:
    """Decode a JWT payload without verifying the signature."""
    raw = token.removeprefix("Bearer ").strip()
    parts = raw.split(".")
    if len(parts) != 3:
        raise AuthError("Access token is not a JWT")
    try:
        return json.loads(base64.urlsafe_b64decode(parts[1] + "=="))
    except (ValueError, json.JSONDecodeError) as exc:
        raise AuthError("Access token payload is not valid JSON") from exc


def parse_isb(isb: str) -> dict[str, str]:
    """Split a SLAS `isb` claim (`key:value::key:value`)."""
    fields: dict[str, str] = {}
    for chunk in isb.split("::"):
        if ":" in chunk:
            key, _, value = chunk.partition(":")
            fields[key] = value
    return fields


def usid_from_sub(sub: str) -> str:
    fields = parse_isb(sub) if "::" in sub else {}
    if fields.get("usid"):
        return fields["usid"]
    if sub:
        return sub.rsplit(":", 1)[-1]
    return ""


def tokens_from_access_jwt(
    access_token: str,
    refresh_token: str,
    *,
    adb2c_token: str = "",
    refresh_expires_in: float | None = None,
) -> dict:
    """Build the stored token map from cookies / a SLAS token response."""
    access = access_token.removeprefix("Bearer ").strip()
    payload = decode_jwt_payload(access)
    isb = str(payload.get("isb") or "")
    if "upn:Guest" in isb:
        raise AuthError("Guest session. Run 'asdabot auth login' and sign in.")
    fields = parse_isb(isb)
    now = time.time()
    refresh_ttl = float(refresh_expires_in) if refresh_expires_in else _DEFAULT_REFRESH_TTL
    return {
        "slas_auth": f"Bearer {access}",
        "slas_refresh": refresh_token,
        "customer_id": fields.get("rcid") or fields.get("gcid") or "",
        "usid": usid_from_sub(str(payload.get("sub") or "")),
        "adb2c_auth": adb2c_token,
        "expires_at": float(payload.get("exp") or 0),
        "refresh_expires_at": now + refresh_ttl,
    }


def apply_token_response(account: dict, data: dict) -> dict:
    """Write a SLAS /token JSON body onto the account and persist it."""
    extra = tokens_from_access_jwt(
        data["access_token"],
        data["refresh_token"],
        adb2c_token=str(data.get("idp_access_token") or ""),
        refresh_expires_in=data.get("refresh_token_expires_in"),
    )
    if data.get("customer_id"):
        extra["customer_id"] = data["customer_id"]
    if data.get("usid"):
        extra["usid"] = data["usid"]
    if data.get("expires_in"):
        extra["expires_at"] = time.time() + float(data["expires_in"])
    account["tokens"] = extra
    save_account(account)
    return account


def describe_http_failure(status: int, body: str) -> str:
    """Explain a failed token HTTP response without dumping a Cloudflare page."""
    text = body or ""
    lowered = text.lower()
    cloudflare = (
        "<html" in lowered or "cloudflare" in lowered or "attention required" in lowered
    )
    extra = " Cloudflare blocked the request." if cloudflare else ""
    detail = ""
    if text and not cloudflare:
        detail = f" {text[:160].replace(chr(10), ' ')}"
    return (
        f"ASDA rejected the session (HTTP {status}).{extra} "
        f"Run 'asdabot auth login' to start a new one.{detail}"
    )


def refresh_tokens() -> dict:
    """Refresh SLAS tokens via the existing Chrome profile. Returns updated account."""
    account = require_account()
    refresh_token = account.get("tokens", {}).get("slas_refresh")
    if not refresh_token:
        raise AuthError("No refresh token. Run 'asdabot auth login' first.")
    from asdabot.browser import refresh_tokens_in_browser

    data = refresh_tokens_in_browser(refresh_token)
    return apply_token_response(account, data)


def ensure_valid_tokens() -> dict:
    """Return valid account, refreshing tokens if expired."""
    account = require_account()
    tokens = account.get("tokens", {})
    if tokens.get("slas_auth") and time.time() <= (tokens.get("expires_at", 0) - 60):
        return account
    return refresh_tokens()


def get_slas_bearer_token() -> str:
    """Get a valid SLAS bearer token, refreshing if needed."""
    tokens = ensure_valid_tokens().get("tokens", {})
    return tokens.get("slas_auth", "").removeprefix("Bearer ")


def get_customer_id() -> str:
    return ensure_valid_tokens().get("tokens", {}).get("customer_id", "")


def get_api_user_agent() -> str:
    """Return the browser identity captured at login for ASDA's protected API."""
    user_agent = str(require_account().get("user_agent") or "")
    if not user_agent:
        raise AuthError(
            "Login session is missing its browser identity. Run 'asdabot auth login' again."
        )
    return user_agent
