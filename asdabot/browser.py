"""Browser-assisted login.

The user logs in through their own Chromium-based browser (dedicated
profile) launched with no automation flags — Cloudflare Turnstile rejects
logins while a CDP debugging port is open. Afterwards an invisible headless
instance reads the session cookies straight off the profile's disk.

The access JWT is already in SLAS.AUTH_TOKEN after login. We persist that
together with the refresh token instead of exchanging the refresh token
over a bare HTTP client (www.asda.com is Cloudflare-fronted and returns 403).
Later refreshes reuse this same Chrome profile so the request stays in-browser.
"""

from __future__ import annotations

import base64
import contextlib
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import httpx
from websockets.sync.client import connect

from asdabot.auth import AuthError, describe_http_failure, tokens_from_access_jwt
from asdabot.config import (
    ASDA_BASE,
    CHROME_PROFILE_DIR,
    FALLBACK_STORE_ID,
    PROFILE_API_KEY,
    PROFILE_API_URL,
    ensure_config_dir,
    load_account,
    save_account,
)

SESSION_COOKIE_NAMES = ("SLAS.AUTH_TOKEN", "SLAS.REFRESH_TOKEN", "ADB2C.AUTH_TOKEN")

MAC_BROWSERS = [
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
]
LINUX_BROWSERS = [
    "google-chrome",
    "google-chrome-stable",
    "chromium",
    "chromium-browser",
    "microsoft-edge",
    "brave-browser",
]
WINDOWS_BROWSERS = [
    r"Google\Chrome\Application\chrome.exe",
    r"Microsoft\Edge\Application\msedge.exe",
    r"BraveSoftware\Brave-Browser\Application\brave.exe",
]


def find_browser() -> str | None:
    """Locate an installed Chromium-based browser binary."""
    if sys.platform == "darwin":
        candidates = MAC_BROWSERS
    elif sys.platform == "win32":
        roots = [
            os.environ.get("PROGRAMFILES", r"C:\Program Files"),
            os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"),
            os.environ.get("LOCALAPPDATA", ""),
        ]
        candidates = [str(Path(root) / rel) for root in roots if root for rel in WINDOWS_BROWSERS]
    else:
        return next((path for name in LINUX_BROWSERS if (path := shutil.which(name))), None)
    return next((path for path in candidates if Path(path).exists()), None)


def require_browser() -> str:
    exe = find_browser()
    if not exe:
        raise RuntimeError(
            "No Chromium-based browser found. Install Chrome, Edge, Brave, or Chromium."
        )
    return exe


class CDP:
    """Minimal Chrome DevTools Protocol client over a synchronous websocket."""

    def __init__(self, ws_url: str):
        self.ws = connect(ws_url, max_size=16 * 1024 * 1024)
        self.msg_id = 0

    def call(self, method: str, params: dict | None = None, session_id: str | None = None) -> dict:
        self.msg_id += 1
        payload: dict = {"id": self.msg_id, "method": method, "params": params or {}}
        if session_id:
            payload["sessionId"] = session_id
        self.ws.send(json.dumps(payload))
        while True:
            msg = json.loads(self.ws.recv(timeout=30))
            if msg.get("id") == self.msg_id:
                if "error" in msg:
                    raise RuntimeError(f"CDP {method}: {msg['error'].get('message', msg['error'])}")
                return msg.get("result", {})

    def close(self):
        with contextlib.suppress(Exception):
            self.ws.close()


def _popen(*args: str) -> subprocess.Popen:
    exe = require_browser()
    CHROME_PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    # Fixed binary from the candidate list above, no shell, no user input.
    return subprocess.Popen(  # noqa: S603
        [
            exe,
            f"--user-data-dir={CHROME_PROFILE_DIR}",
            "--no-first-run",
            "--no-default-browser-check",
            *args,
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def _shutdown(proc: subprocess.Popen):
    """Stop the browser and its helper processes (they outlive the main process)."""
    if sys.platform == "win32":
        taskkill = Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / "System32" / "taskkill.exe"
        subprocess.run(  # noqa: S603
            [str(taskkill), "/pid", str(proc.pid), "/T", "/F"], capture_output=True, check=False
        )
        return
    proc.terminate()
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=5)
    with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGTERM)
    time.sleep(1)


def _connect_headless() -> tuple[subprocess.Popen, CDP]:
    """Start headless Chrome on the login profile and attach over CDP."""
    port_file = CHROME_PROFILE_DIR / "DevToolsActivePort"
    port_file.unlink(missing_ok=True)

    proc = _popen("--headless=new", "--remote-debugging-port=0", "about:blank")
    for _ in range(100):
        if port_file.exists() and len(port_file.read_text().splitlines()) >= 2:
            break
        time.sleep(0.2)
    else:
        proc.terminate()
        raise RuntimeError("Browser did not expose a DevTools port.")

    port, ws_path = port_file.read_text().splitlines()[:2]
    return proc, CDP(f"ws://127.0.0.1:{port}{ws_path}")


def _normalise_user_agent(user_agent: str) -> str:
    """Return the headed-browser UA when Chrome reports its headless variant."""
    return user_agent.replace("HeadlessChrome/", "Chrome/")


def _session_state() -> tuple[dict[str, str], str, str]:
    """Capture cookies and the bearer token ASDA sends from the login profile."""
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    proc = _popen(f"--remote-debugging-port={port}", ASDA_BASE)
    for _ in range(100):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list") as response:
                targets = json.load(response)
            page = next(
                target
                for target in targets
                if target.get("type") == "page"
                and target.get("url", "").startswith(ASDA_BASE)
            )
            break
        except (OSError, StopIteration):
            time.sleep(0.2)
    else:
        proc.terminate()
        raise RuntimeError("Browser did not expose an ASDA page target.")

    browser = CDP(page["webSocketDebuggerUrl"])
    try:
        browser.call("Network.enable")
        browser.call("Page.enable")
        browser.call("Page.reload", {"ignoreCache": True})

        access_token = ""
        user_agent = ""
        deadline = time.time() + 30
        while time.time() < deadline and not access_token:
            message = json.loads(browser.ws.recv(timeout=max(0.1, deadline - time.time())))
            if message.get("method") != "Network.requestWillBeSent":
                continue
            request = message.get("params", {}).get("request", {})
            if "/mobify/proxy/ghs-api/" not in request.get("url", ""):
                continue
            headers = {key.lower(): value for key, value in request.get("headers", {}).items()}
            authorization = str(headers.get("authorization") or "")
            if authorization.startswith("Bearer "):
                access_token = authorization.removeprefix("Bearer ")
                user_agent = _normalise_user_agent(str(headers.get("user-agent") or ""))

        if not access_token:
            raise AuthError("ASDA did not expose a fresh authenticated session.")
        raw = browser.call("Storage.getCookies").get("cookies", [])
        browser.call("Browser.close")
    finally:
        browser.close()
        with contextlib.suppress(Exception):
            proc.wait(timeout=10)

    cookies = {
        c["name"]: c["value"]
        for c in raw
        if c.get("domain", "").endswith("asda.com") and c["name"] in SESSION_COOKIE_NAMES
    }
    return cookies, access_token, user_agent


def _session_cookies() -> dict[str, str]:
    """Read ASDA session cookies (kept for callers of the existing helper)."""
    return _session_state()[0]


def refresh_tokens_in_browser(_refresh_token: str) -> dict:
    """Refresh through ASDA's session manager and return its rotated cookies."""
    proc, browser = _connect_headless()
    try:
        created = browser.call("Target.createTarget", {"url": ASDA_BASE})
        attached = browser.call(
            "Target.attachToTarget",
            {"targetId": created["targetId"], "flatten": True},
        )
        session = attached["sessionId"]
        browser.call("Page.enable", session_id=session)
        browser.call("Runtime.enable", session_id=session)
        time.sleep(2)
        script = (
            "(async () => {"
            " const resp = await fetch('/api/ghs/token-manager/refresh-session', {"
            "  method: 'POST',"
            "  headers: {'content-type': 'application/json'},"
            "  credentials: 'include',"
            " });"
            " return { status: resp.status, text: await resp.text() };"
            "})()"
        )
        result = browser.call(
            "Runtime.evaluate",
            {"expression": script, "awaitPromise": True, "returnByValue": True},
            session_id=session,
        )
        value = (result.get("result") or {}).get("value") or {}
        status = int(value.get("status") or 0)
        body = str(value.get("text") or "")
        if status >= 400 or status == 0:
            raise AuthError(describe_http_failure(status or 0, body))
        try:
            result = json.loads(body)
        except json.JSONDecodeError as exc:
            raise AuthError(describe_http_failure(status, body)) from exc
        if result.get("action") not in {"refreshed", "unchanged"}:
            raise AuthError("ASDA did not refresh the saved session. Run 'asdabot auth login'.")

        # The SLAS.AUTH_TOKEN cookie and the bearer sent by ASDA's page have
        # matching claims but different signatures. Read the page bearer from
        # ASDA's token manager instead of assuming the cookie is interchangeable.
        token_result = browser.call(
            "Runtime.evaluate",
            {
                "expression": (
                    "fetch('/api/ghs/token-manager/get-tokens?key=SLAS.AUTH_TOKEN',"
                    "{credentials:'include'}).then(r=>r.json())"
                ),
                "awaitPromise": True,
                "returnByValue": True,
            },
            session_id=session,
        )
        server_tokens = (token_result.get("result") or {}).get("value") or []
        access_token = str(server_tokens[0] if server_tokens else "").removeprefix("Bearer ")
        if not access_token:
            raise AuthError("ASDA did not expose a fresh authenticated session.")

        raw = browser.call("Storage.getCookies").get("cookies", [])
        cookies = {
            cookie["name"]: cookie["value"]
            for cookie in raw
            if cookie.get("domain", "").endswith("asda.com")
            and cookie["name"] in SESSION_COOKIE_NAMES
        }
        if not _is_logged_in(cookies):
            raise AuthError("ASDA refreshed to a guest session. Run 'asdabot auth login'.")
        return {
            "access_token": access_token,
            "refresh_token": cookies["SLAS.REFRESH_TOKEN"],
            "idp_access_token": cookies.get("ADB2C.AUTH_TOKEN", ""),
        }
    finally:
        with contextlib.suppress(Exception):
            browser.call("Browser.close")
        browser.close()
        with contextlib.suppress(Exception):
            proc.wait(timeout=10)


def _is_logged_in(cookies: dict[str, str]) -> bool:
    """True once the SLAS token belongs to a real customer.

    ASDA mints guest SLAS tokens (upn:Guest) on first page load, so cookie
    presence alone doesn't mean the user has logged in.
    """
    token = cookies.get("SLAS.AUTH_TOKEN", "")
    if not cookies.get("SLAS.REFRESH_TOKEN") or token.count(".") != 2:
        return False
    try:
        payload = json.loads(base64.urlsafe_b64decode(token.split(".")[1] + "=="))
    except (ValueError, json.JSONDecodeError):
        return False
    return "upn:Guest" not in payload.get("isb", "")


def _fetch_profile(adb2c_token: str) -> dict:
    """Fetch the ASDA customer profile (address, store) from the CRM API."""
    resp = httpx.get(
        PROFILE_API_URL,
        headers={
            "ocp-apim-subscription-key": PROFILE_API_KEY,
            "request_origin": "asdaNewCo_gi",
            "content-type": "application/json",
        },
        cookies={"ADB2C.AUTH_TOKEN": adb2c_token},
        timeout=15,
    )
    resp.raise_for_status()
    return resp.json()


def _extract_profile(profile_response: dict) -> tuple[str, dict]:
    """Pull (store_id, delivery address) from the CRM profile response."""
    info = profile_response.get("profile", {}).get("additionalInfo", {})
    addresses = profile_response.get("addresses", [])
    addr = next((a for a in addresses if a.get("default")), addresses[0] if addresses else None)
    if not addr or not addr.get("line1"):
        raise LookupError("No delivery address on the ASDA account.")

    return info.get("cnc_store_id", FALLBACK_STORE_ID), {
        "address1": addr.get("line1", ""),
        "address2": addr.get("line2", ""),
        "city": addr.get("city", ""),
        "postcode": addr.get("postcode", "").replace(" ", ""),
        "latitude": addr.get("latitude", ""),
        "longitude": addr.get("longitude", ""),
        "address_type": addr.get("addressType", "House"),
        "crm_address_id": addr.get("crmAddressId", ""),
        "first_name": info.get("firstName", ""),
        "last_name": info.get("lastName", ""),
    }


def browser_login() -> dict:
    """Log in via a clean browser session, then read the session off disk."""
    ensure_config_dir()

    print("Opening a browser window for ASDA login...")
    print("Log in to your ASDA account, keeping 'Keep me signed in' ticked.\n")
    proc = _popen(ASDA_BASE)
    input("Press Enter here once you've logged in... ")
    _shutdown(proc)

    print("Capturing your session...")
    cookies, access_token, user_agent = _session_state()
    cookies["SLAS.AUTH_TOKEN"] = access_token
    if not _is_logged_in(cookies):
        raise RuntimeError(
            "No login found. Log in with 'Keep me signed in' ticked, then try again."
        )

    account = load_account() or {}
    account["tokens"] = tokens_from_access_jwt(
        access_token,
        cookies["SLAS.REFRESH_TOKEN"],
        adb2c_token=cookies.get("ADB2C.AUTH_TOKEN", ""),
    )
    account["user_agent"] = user_agent
    save_account(account)

    adb2c = account["tokens"].get("adb2c_auth")
    if adb2c:
        try:
            profile = _fetch_profile(adb2c)
            account["store_id"], account["address"] = _extract_profile(profile)
            save_account(account)
        except Exception as e:
            print(f"Warning: couldn't fetch your delivery address ({e}). Keeping existing details.")
    else:
        print("Warning: no ADB2C token in the session; delivery address may be missing.")

    return account
