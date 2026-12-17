"""
Steel Browser (https://github.com/steel-dev/steel-browser) sessions.

Steel runs Chrome somewhere else - in a Docker container you host, or on Steel
Cloud - and browser_control drives it over CDP with the playwright package this
project already uses. This module only creates, releases and addresses sessions.

Settings live in config/api_keys.json (environment variables win):

    browser_backend   "steel" makes Steel the default browser; anything else
                      keeps your own browser, and Steel is used only when asked
                      for by name
    steel_base_url    STEEL_BASE_URL   your self-hosted server
    steel_api_key     STEEL_API_KEY    Steel Cloud key

With neither a URL nor a key, a local server at http://localhost:3000 is used.

Command line:  python -m core.steel  status | on | off   (see --help)
"""
from __future__ import annotations

import os
import re
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

import requests

from memory.config_manager import load_api_keys, update_config

LOCAL_URL = "http://localhost:3000"
CLOUD_URL = "https://api.steel.dev"


class SteelError(RuntimeError):
    """A sentence the user can act on. Never contains the API key."""


def redact(text) -> str:
    """Playwright puts the whole websocket address, key included, in its errors."""
    return re.sub(r"(?i)\b(apiKey|token)=[^&\s\"']+", r"\1=***", str(text))


def _setting(env: str, key: str) -> str:
    return (os.environ.get(env) or str(load_api_keys().get(key) or "")).strip()


def is_default() -> bool:
    return str(load_api_keys().get("browser_backend", "")).lower() == "steel"


def base_url() -> str:
    url = _setting("STEEL_BASE_URL", "steel_base_url")
    if not url:
        url = CLOUD_URL if _setting("STEEL_API_KEY", "steel_api_key") else LOCAL_URL
    return url.rstrip("/")


def _is_cloud() -> bool:
    return urlsplit(base_url()).hostname == urlsplit(CLOUD_URL).hostname


def _post(path: str, body: dict) -> dict:
    url = base_url()
    headers = {}
    key = _setting("STEEL_API_KEY", "steel_api_key")
    if _is_cloud():
        if not key:
            raise SteelError("Steel Cloud needs an API key (steel_api_key)")
    if key:
        headers["steel-api-key"] = key

    with requests.Session() as http:
        # A system proxy cannot reach a server on this machine.
        if urlsplit(url).hostname in ("localhost", "127.0.0.1", "::1"):
            http.trust_env = False
        try:
            reply = http.post(url + path, json=body, headers=headers, timeout=30)
        except requests.RequestException as e:
            raise SteelError(
                f"the Steel server at {url} could not be reached "
                f"({type(e).__name__}) - is it running?") from None
    if not reply.ok:
        raise SteelError(f"Steel answered HTTP {reply.status_code}: "
                         f"{redact(reply.text)[:200]}")
    try:
        return reply.json()
    except ValueError:
        raise SteelError(f"{url} did not answer like a Steel server") from None


def create_session() -> dict:
    """Start a browser. A self-hosted server holds ONE session at a time, so
    this replaces whatever that server was already running."""
    data = _post("/v1/sessions", {})
    if not data.get("id"):
        raise SteelError("Steel did not return a session id")
    return data


def release_session(session_id: str) -> None:
    """Best effort - called while closing, where there is nobody to tell but
    the log. A cloud session left running keeps costing until it times out."""
    try:
        _post(f"/v1/sessions/{session_id}/release", {})
    except SteelError as e:
        print(f"[Steel] Could not release session {session_id}: {e}")


def cdp_url(session: dict) -> str:
    """The address playwright connects to."""
    if not _is_cloud():
        # Built from the address that just worked: the server's own answer says
        # "localhost" (or its DOMAIN setting), which is wrong from another machine.
        parts = urlsplit(base_url())
        scheme = "wss" if parts.scheme == "https" else "ws"
        return urlunsplit((scheme, parts.netloc, parts.path + "/", "", ""))

    url = session.get("websocketUrl") or "wss://connect.steel.dev"
    parts = urlsplit(url)
    query = parse_qs(parts.query)
    if not {"token", "apiKey"} & set(query):
        query["apiKey"] = [_setting("STEEL_API_KEY", "steel_api_key")]
        query.setdefault("sessionId", [session["id"]])
        url = urlunsplit(parts._replace(query=urlencode(query, doseq=True)))
    return url


def viewer_url(session: dict) -> str:
    """Where a person can watch the session."""
    if not _is_cloud():
        return base_url() + "/ui"
    return session.get("sessionViewerUrl") or ""


def _main() -> int:
    import argparse
    from getpass import getpass

    cli = argparse.ArgumentParser(prog="python -m core.steel",
                                  description="Set up Steel Browser.")
    cli.add_argument("command", choices=["status", "on", "off"],
                     help="on/off: use Steel by default. status: test the connection")
    cli.add_argument("--url", help="address of a self-hosted Steel server")
    cli.add_argument("--cloud", action="store_true",
                     help="use Steel Cloud; asks for the API key")
    args = cli.parse_args()

    if args.url:
        update_config(steel_base_url=args.url.strip())
    if args.cloud:
        update_config(steel_api_key=getpass("Steel API key: ").strip(),
                      steel_base_url="")
    if args.command != "status":
        update_config(browser_backend="steel" if args.command == "on" else "local")

    print(f"Default browser : {'Steel' if is_default() else 'your own'}")
    print(f"Steel server    : {base_url()}")
    if args.command == "status":
        print("Testing (on a self-hosted server this restarts its session)...")
        try:
            release_session(create_session()["id"])
        except SteelError as e:
            print(f"FAILED: {e}")
            return 1
        print("OK: a session was created and released.")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
