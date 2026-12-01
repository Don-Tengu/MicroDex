"""ChatGPT subscription login using the public Codex OAuth client.

Credentials belong to Microdex, independently of both Codex and SuperGrok.
JWT claims are decoded only as metadata from tokens obtained from the fixed
HTTPS token endpoint; they never select an authorization server.
"""

import base64
import errno
import fcntl
import json
import math
import os
import secrets
import stat
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from microdex.oauth import OAuthError, callback_html, make_pkce

CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
ISSUER = "https://auth.openai.com"
AUTHORIZE_URL = f"{ISSUER}/oauth/authorize"
TOKEN_URL = f"{ISSUER}/oauth/token"
SCOPE = "openid profile email offline_access api.connectors.read api.connectors.invoke"
CALLBACK_PATH = "/auth/callback"
CALLBACK_PORTS = (1455, 1457)
REFRESH_SKEW_SECONDS = 300
LOGIN_TIMEOUT_SECONDS = 300
_TOKEN_LOCK = threading.RLock()


@dataclass(frozen=True)
class OpenAIAuth:
    access_token: str = field(repr=False)
    refresh_token: str = field(repr=False)
    id_token: str = field(repr=False)
    account_id: str
    expires_at: float


class _CallbackRejected(OAuthError):
    """A matching callback completed without a usable authorization code."""


def auth_path() -> Path:
    override = os.environ.get("MICRODEX_OPENAI_AUTH_FILE")
    return Path(override).expanduser() if override else Path.home() / ".microdex" / "openai_auth.json"


def has_login() -> bool:
    """Check for a saved login without reading or refreshing its credentials."""

    return auth_path().is_file()


@contextmanager
def _auth_lock(target: Path) -> Iterator[None]:
    """Serialize rotation across worker threads and separate Microdex processes."""

    with _TOKEN_LOCK:
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock = target.with_name(target.name + ".lock")
        descriptor = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise OAuthError("The OpenAI credential lock must be a regular file.")
            os.fchmod(descriptor, 0o600)
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            yield
        finally:
            os.close(descriptor)


def _save_auth(auth: OpenAIAuth, target: Path) -> Path:
    """Atomically replace a private token file while holding its rotation lock."""

    temporary = target.with_name(target.name + ".tmp")
    temporary.unlink(missing_ok=True)
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            json.dump({"issuer": ISSUER, "client_id": CLIENT_ID, **asdict(auth)}, output)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
    return target


def _load_auth(target: Path) -> OpenAIAuth:
    try:
        descriptor = os.open(target, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError as exc:
        raise OAuthError("No ChatGPT login. Run `microdex login --provider openai`.") from exc
    try:
        with os.fdopen(descriptor, "r", encoding="utf-8") as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
                raise OAuthError("OpenAI credentials must be a private regular file (mode 600).")
            saved = json.load(source)
        if not isinstance(saved, dict) or saved.get("issuer") != ISSUER or saved.get("client_id") != CLIENT_ID:
            raise ValueError("Unexpected credential authority")
        strings = ("access_token", "refresh_token", "account_id")
        if any(not isinstance(saved.get(name), str) or not saved[name] for name in strings):
            raise ValueError("Incomplete credentials")
        expires_at = saved.get("expires_at")
        if isinstance(expires_at, bool) or not isinstance(expires_at, (float, int)) or not math.isfinite(expires_at):
            raise ValueError("Invalid token expiry")
        auth = OpenAIAuth(
            access_token=saved["access_token"],
            refresh_token=saved["refresh_token"],
            id_token=saved.get("id_token", ""),
            account_id=saved["account_id"],
            expires_at=float(expires_at),
        )
        _validate_account_id(auth.account_id)
        if not isinstance(auth.id_token, str):
            raise ValueError("Invalid ID token")
        return auth
    except (ValueError, TypeError, UnicodeError) as exc:
        raise OAuthError("Saved OpenAI login is unreadable. Run `microdex login --provider openai` again.") from exc


def delete_auth() -> bool:
    target = auth_path()
    if not target.exists():
        return False
    with _auth_lock(target):
        if not target.exists():
            return False
        target.unlink()
    return True


def current_auth(
    force_refresh: bool = False,
    *,
    rejected_access_token: str | None = None,
) -> OpenAIAuth:
    """Resolve credentials, rotating before expiry or after a rejected request.

    A caller retrying a 401 passes its rejected token so a concurrent refresh
    can be reused instead of rotating the same refresh token twice.
    """

    target = auth_path()
    try:
        with _auth_lock(target):
            saved = _load_auth(target)
            fresh = saved.expires_at - time.time() > REFRESH_SKEW_SECONDS
            already_rotated = rejected_access_token is not None and saved.access_token != rejected_access_token
            if fresh and (not force_refresh or already_rotated):
                return saved
            body = _post_token(
                {"grant_type": "refresh_token", "client_id": CLIENT_ID, "refresh_token": saved.refresh_token},
                as_json=True,
            )
            refreshed = _auth_from_response(body, previous=saved)
            _save_auth(refreshed, target)
            return refreshed
    except OSError as exc:
        raise OAuthError("Could not read or update the private OpenAI credential file.") from exc


def authorize_url(*, challenge: str, state: str, redirect_uri: str) -> str:
    return AUTHORIZE_URL + "?" + urlencode(
        {
            "response_type": "code",
            "client_id": CLIENT_ID,
            "redirect_uri": redirect_uri,
            "scope": SCOPE,
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "id_token_add_organizations": "true",
            "codex_cli_simplified_flow": "true",
            "originator": "microdex",
        }
    )


def parse_callback(path: str, expected_state: str) -> str:
    parsed = urlsplit(path)
    if parsed.scheme or parsed.netloc or parsed.path != CALLBACK_PATH or parsed.fragment:
        raise OAuthError("Unexpected OpenAI callback URL.")
    query = parse_qs(parsed.query, keep_blank_values=True, max_num_fields=20)
    states = query.get("state", [])
    if len(states) != 1 or not secrets.compare_digest(states[0].encode(), expected_state.encode()):
        raise OAuthError("OpenAI login state did not match.")
    if "error" in query:
        raise _CallbackRejected("OpenAI sign-in was declined or could not be completed. Retry login.")
    codes = query.get("code", [])
    if len(codes) != 1 or not codes[0]:
        raise _CallbackRejected("OpenAI callback did not include one authorization code.")
    return codes[0]


def login() -> Path:
    """Open a browser and receive the registered PKCE loopback callback."""

    verifier, challenge = make_pkce()
    state = secrets.token_urlsafe(32)
    accepted: dict[str, str] = {}
    rejected: list[OAuthError] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if urlsplit(self.path).path != CALLBACK_PATH:
                _write_html(self, 404, "Not found")
                return
            try:
                code = parse_callback(self.path, state)
            except _CallbackRejected as exc:
                rejected.append(exc)
                _write_html(self, 400, str(exc))
                return
            except (OAuthError, ValueError) as exc:
                _write_html(self, 400, str(exc))
                return
            accepted["code"] = code
            _write_html(self, 200, "Authorization received. Return to the terminal to finish signing in.")

        def log_message(self, fmt: str, *args: object) -> None:
            # Authorization codes must never appear in request logs.
            return

    class CallbackServer(HTTPServer):
        def get_request(self):
            connection, address = super().get_request()
            connection.settimeout(5)
            return connection, address

    server: HTTPServer | None = None
    for port in CALLBACK_PORTS:
        try:
            server = CallbackServer(("127.0.0.1", port), Handler)
            break
        except OSError as exc:
            if exc.errno != errno.EADDRINUSE:
                raise OAuthError("Could not bind the local OpenAI login callback server.") from exc
    if server is None:
        raise OAuthError("OpenAI login ports 1455 and 1457 are busy. Close the other login and retry.")
    redirect_uri = f"http://127.0.0.1:{server.server_port}{CALLBACK_PATH}"
    url = authorize_url(challenge=challenge, state=state, redirect_uri=redirect_uri)
    print("Opening the browser to sign in with ChatGPT.", file=sys.stderr)
    print(f"If it does not open, visit:\n{url}", file=sys.stderr)
    server.timeout = 0.5
    try:
        try:
            webbrowser.open(url)
        except (webbrowser.Error, OSError):
            pass
        deadline = time.monotonic() + LOGIN_TIMEOUT_SECONDS
        while "code" not in accepted and not rejected:
            if time.monotonic() >= deadline:
                raise OAuthError("OpenAI login timed out. Run `microdex login --provider openai` again.")
            server.handle_request()
    finally:
        server.server_close()
    if rejected:
        raise rejected[0]
    body = _post_token(
        {
            "grant_type": "authorization_code",
            "client_id": CLIENT_ID,
            "code": accepted["code"],
            "redirect_uri": redirect_uri,
            "code_verifier": verifier,
        }
    )
    auth = _auth_from_response(body)
    target = auth_path()
    try:
        with _auth_lock(target):
            return _save_auth(auth, target)
    except OSError as exc:
        raise OAuthError("Could not save the private OpenAI credential file.") from exc


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Never forward an authorization code or refresh token to another URL.
        return None


def _post_token(fields: dict[str, str], *, as_json: bool = False) -> dict:
    body = json.dumps(fields).encode() if as_json else urlencode(fields).encode()
    request = urllib.request.Request(
        TOKEN_URL,
        data=body,
        method="POST",
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json" if as_json else "application/x-www-form-urlencoded",
        },
    )
    try:
        opener = urllib.request.build_opener(_NoRedirect())
        with opener.open(request, timeout=30) as response:
            payload = json.loads(response.read(1024 * 1024).decode())
    except urllib.error.HTTPError as exc:
        # The response may include credentials; report only status, never its body.
        message = f"OpenAI token request failed (HTTP {exc.code})."
        if exc.code in {400, 401, 403}:
            message += " Run `microdex login --provider openai` again."
        raise OAuthError(message) from exc
    except (OSError, ValueError, UnicodeError) as exc:
        raise OAuthError("OpenAI token request failed. Check your connection and retry.") from exc
    if not isinstance(payload, dict) or "error" in payload:
        raise OAuthError("OpenAI returned an invalid token response. Retry login.")
    return payload


def _jwt_claims(token: str) -> dict:
    try:
        parts = token.split(".")
        if len(parts) != 3:
            return {}
        payload = base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4))
        value = json.loads(payload)
        return value if isinstance(value, dict) else {}
    except (ValueError, UnicodeError):
        return {}


def _validate_account_id(account_id: str) -> None:
    if not account_id or any(ord(ch) <= 32 or ord(ch) >= 127 for ch in account_id):
        raise OAuthError("OpenAI tokens did not include a valid ChatGPT account id. Retry login.")


def _auth_from_response(body: Mapping, *, previous: OpenAIAuth | None = None) -> OpenAIAuth:
    access = body.get("access_token")
    refresh = body.get("refresh_token") or (previous.refresh_token if previous else "")
    identity = body.get("id_token") or (previous.id_token if previous else "")
    if not isinstance(access, str) or not access or not isinstance(refresh, str) or not refresh:
        raise OAuthError("OpenAI token response did not include access and refresh tokens.")
    if not isinstance(identity, str):
        raise OAuthError("OpenAI returned an invalid ID token.")
    account_ids: set[str] = set()
    access_claims = _jwt_claims(access)
    for claims in (_jwt_claims(identity), access_claims):
        auth_claims = claims.get("https://api.openai.com/auth", {})
        account = auth_claims.get("chatgpt_account_id") if isinstance(auth_claims, dict) else None
        if isinstance(account, str) and account:
            account_ids.add(account)
    if previous is not None:
        account_ids.add(previous.account_id)
    if len(account_ids) != 1:
        raise OAuthError("OpenAI tokens did not identify one ChatGPT account. Retry login.")
    account_id = account_ids.pop()
    _validate_account_id(account_id)
    now = time.time()
    expirations: list[float] = []
    for value, relative in ((body.get("expires_in"), True), (access_claims.get("exp"), False)):
        if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0:
            expirations.append(now + value if relative else float(value))
    if not expirations:
        raise OAuthError("OpenAI token response did not include a valid expiry.")
    return OpenAIAuth(access, refresh, identity, account_id, min(expirations))


def _write_html(handler: BaseHTTPRequestHandler, status: int, message: str) -> None:
    body = callback_html(message).encode()
    handler.send_response(status)
    handler.send_header("Content-Type", "text/html; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Referrer-Policy", "no-referrer")
    handler.end_headers()
    handler.wfile.write(body)
