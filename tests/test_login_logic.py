"""Tests for asdabot's own login logic — token classification and profile mapping.

These guard the two pieces of pure logic that decide whether a login is real:
ASDA mints guest SLAS tokens on first page load (a live bug we shipped once),
and the CRM profile response must map cleanly onto the stored account.
"""

import base64
import json

import pytest

from asdabot.api import _headers
from asdabot.auth import (
    AuthError,
    describe_http_failure,
    get_api_user_agent,
    tokens_from_access_jwt,
)
from asdabot.browser import (
    _extract_profile,
    _is_logged_in,
    _normalise_user_agent,
    refresh_tokens_in_browser,
)


def make_jwt(isb: str, **extra) -> str:
    body = {"isb": isb, **extra}
    payload = base64.urlsafe_b64encode(json.dumps(body).encode()).decode().rstrip("=")
    return f"header.{payload}.signature"


def test_guest_session_is_not_a_login():
    cookies = {
        "SLAS.AUTH_TOKEN": make_jwt("uido:slas::upn:Guest::uidn:Guest User::gcid:abc::chid:ASD"),
        "SLAS.REFRESH_TOKEN": "a-refresh-token",
    }
    assert not _is_logged_in(cookies)


def test_registered_session_is_a_login():
    cookies = {
        "SLAS.AUTH_TOKEN": make_jwt("uido:azure_adb2c-signin-bjgs_prd::upn:1234::uidn:Mark"),
        "SLAS.REFRESH_TOKEN": "a-refresh-token",
    }
    assert _is_logged_in(cookies)


def test_missing_or_malformed_cookies_are_not_a_login():
    assert not _is_logged_in({})
    assert not _is_logged_in({"SLAS.AUTH_TOKEN": make_jwt("uido:azure_adb2c-signin::upn:1")})
    assert not _is_logged_in({"SLAS.AUTH_TOKEN": "not.a.jwt", "SLAS.REFRESH_TOKEN": "r"})


def test_extract_profile_maps_the_default_address():
    profile_response = {
        "profile": {
            "additionalInfo": {"cnc_store_id": "9999", "firstName": "Ada", "lastName": "Lovelace"}
        },
        "addresses": [
            {"line1": "1 Old Road", "city": "Testville", "default": False},
            {
                "line1": "123 Fictional Lane",
                "line2": "Unit 9",
                "city": "Exampleton",
                "postcode": "AA1 1AA",
                "latitude": "50.0",
                "longitude": "-5.0",
                "addressType": "House",
                "crmAddressId": "crm-1",
                "default": True,
            },
        ],
    }

    store_id, address = _extract_profile(profile_response)

    assert store_id == "9999"
    assert address["address1"] == "123 Fictional Lane"
    assert address["postcode"] == "AA11AA"  # slot APIs need the space stripped
    assert address["crm_address_id"] == "crm-1"
    assert address["first_name"] == "Ada"


def test_extract_profile_refuses_an_account_without_an_address():
    with pytest.raises(LookupError):
        _extract_profile({"profile": {}, "addresses": []})


def test_tokens_from_registered_jwt_without_httpx():
    token = make_jwt(
        "uido:azure_adb2c-signin-bjgs_prd::upn:1234::uidn:Mark::rcid:cust-99",
        sub="cc-slas::ecom::usid:shopper-1",
        exp=1_900_000_000,
    )
    stored = tokens_from_access_jwt(
        token, "refresh-xyz", adb2c_token="adb2c-1"  # noqa: S106 - synthetic test token
    )
    assert stored["slas_auth"] == f"Bearer {token}"
    assert stored["slas_refresh"] == "refresh-xyz"
    assert stored["customer_id"] == "cust-99"
    assert stored["usid"] == "shopper-1"
    assert stored["adb2c_auth"] == "adb2c-1"
    assert stored["expires_at"] == 1_900_000_000


def test_tokens_from_guest_jwt_rejected():
    token = make_jwt("uido:slas::upn:Guest::uidn:Guest User::gcid:abc::chid:ASD")
    with pytest.raises(AuthError, match="Guest"):
        tokens_from_access_jwt(token, "refresh-xyz")


def test_describe_http_failure_flags_cloudflare_html():
    msg = describe_http_failure(403, "<html>Attention Required! cloudflare</html>")
    assert "HTTP 403" in msg
    assert "Cloudflare" in msg
    assert "auth login" in msg
    assert "<html>" not in msg


def test_headless_user_agent_is_stored_as_headed_chrome():
    user_agent = (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) HeadlessChrome/151.0.0.0 Safari/537.36"
    )
    assert "HeadlessChrome" not in _normalise_user_agent(user_agent)
    assert "Chrome/151.0.0.0" in _normalise_user_agent(user_agent)


def test_api_user_agent_comes_from_saved_login(monkeypatch):
    monkeypatch.setattr(
        "asdabot.auth.load_account",
        lambda: {"user_agent": "Mozilla/5.0 Full Browser Identity"},
    )
    assert get_api_user_agent() == "Mozilla/5.0 Full Browser Identity"


def test_missing_api_user_agent_requires_fresh_login(monkeypatch):
    monkeypatch.setattr("asdabot.auth.load_account", lambda: {"tokens": {}})
    with pytest.raises(AuthError, match="browser identity"):
        get_api_user_agent()


def test_api_headers_preserve_browser_leading_order(monkeypatch):
    monkeypatch.setattr("asdabot.api.get_slas_bearer_token", lambda: "access-token")
    monkeypatch.setattr("asdabot.api.get_api_user_agent", lambda: "Full Browser Identity")
    headers = _headers()
    assert list(headers)[:3] == ["authorization", "Referer", "User-Agent"]


@pytest.mark.parametrize("action", ["refreshed", "unchanged"])
def test_browser_refresh_uses_asda_session_manager_and_reads_rotated_cookies(
    monkeypatch, action
):
    cookie_access = make_jwt(
        "uido:azure_adb2c-signin-bjgs_prd::upn:1234::uidn:Mark::rcid:cust-99",
        exp=1_900_000_000,
    )
    request_access = make_jwt(
        "uido:azure_adb2c-signin-bjgs_prd::upn:1234::uidn:Mark::rcid:cust-99",
        exp=1_900_000_000,
        jti="request-token",
    )

    class FakeProcess:
        def wait(self, timeout):
            return 0

    class FakeBrowser:
        def __init__(self):
            self.expressions = []

        def call(self, method, params=None, session_id=None):
            if method == "Target.createTarget":
                return {"targetId": "target-1"}
            if method == "Target.attachToTarget":
                return {"sessionId": "session-1"}
            if method == "Runtime.evaluate":
                self.expressions.append(params["expression"])
                if "get-tokens?key=SLAS.AUTH_TOKEN" in params["expression"]:
                    return {"result": {"value": [f"Bearer {request_access}"]}}
                return {
                    "result": {
                        "value": {
                            "status": 200,
                            "text": json.dumps(
                                {"action": action, "authType": "registered"}
                            ),
                        }
                    }
                }
            if method == "Storage.getCookies":
                return {
                    "cookies": [
                        {
                            "name": "SLAS.AUTH_TOKEN",
                            "value": cookie_access,
                            "domain": ".www.asda.com",
                        },
                        {
                            "name": "SLAS.REFRESH_TOKEN",
                            "value": "rotated-refresh",
                            "domain": ".asda.com",
                        },
                        {
                            "name": "ADB2C.AUTH_TOKEN",
                            "value": "rotated-idp",
                            "domain": ".asda.com",
                        },
                    ]
                }
            return {}

        def close(self):
            return None

    fake_browser = FakeBrowser()
    monkeypatch.setattr(
        "asdabot.browser._connect_headless", lambda: (FakeProcess(), fake_browser)
    )
    monkeypatch.setattr("asdabot.browser.time.sleep", lambda _: None)

    refreshed = refresh_tokens_in_browser("old-refresh")

    assert "/api/ghs/token-manager/refresh-session" in fake_browser.expressions[0]
    assert "/oauth2/token" not in fake_browser.expressions[0]
    assert "get-tokens?key=SLAS.AUTH_TOKEN" in fake_browser.expressions[1]
    assert refreshed["access_token"] == request_access
    assert refreshed["refresh_token"] == "rotated-refresh"  # noqa: S105 - synthetic
    assert refreshed["idp_access_token"] == "rotated-idp"  # noqa: S105 - synthetic
