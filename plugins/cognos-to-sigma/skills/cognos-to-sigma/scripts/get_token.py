#!/usr/bin/env python3
"""Mint and verify Sigma API tokens with browser-first multi-source authentication.

This stdlib-only provider is the protocol/runtime source of truth for Sigma
authentication. Callers should keep using a valid SIGMA_API_TOKEN they already
hold. When they need a new token, this provider resolves credentials in this
order:

  auto (default): browser keychain cache/refresh, then the Sigma CLI, then
                  client credentials
  browser:        browser keychain cache/refresh only
  sigma-cli:      the Sigma CLI (`sigma auth token`) only
  client-credentials: OAuth client credentials only

SIGMA_AUTH_MODE selects the mode; --auth-mode overrides it. Browser refresh
tokens are read from and written to the OS keychain only. They are never put in
auth.json or printed.

Sigma CLI source: the `sigma` binary must be the Sigma Computing CLI
(`sigma auth --help` mentions `token`; an unrelated tool can own that name).
The provider runs `sigma auth status` (noninteractive; never `auth login`) to
read the profile's Base URL and require `Auth: OK`, then `sigma auth token`,
which prints a bare JWT. SIGMA_CLI_PROFILE selects a profile (`-p`); unset uses
the CLI's default profile. When SIGMA_BASE_URL is set and the profile's host
differs, the CLI token is refused so a token minted for one org's host is never
sent to another. When SIGMA_BASE_URL is unset, the profile's Base URL is used
after the usual published-host validation.

Explicit profile exception: a SIGMA_CLI_PROFILE set in the process environment
by the caller (not read from ~/.sigma-migration/env) chooses the org. In auto
mode the browser keychain and client credentials are then skipped, the settings
file's SIGMA_BASE_URL / client credentials / API token / auth mode are not
loaded, and a Sigma CLI failure is an error rather than a fall-through. A
profile the settings-file loaders copied in is recorded in
SIGMA_CLI_PROFILE_FROM_FILE and keeps the normal order. An auth.json in
SIGMA_WORKDIR or the cwd is read by the REST clients before this provider and
still wins over the profile.

CLI compatibility:
  python3 scripts/get_token.py --workdir <DIR>  # writes auth.json (0600)
  python3 scripts/get_token.py --print-export   # shell export statements
  python3 scripts/get_token.py --print-token    # bare access token
"""

import argparse
import base64
import datetime
import getpass
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import NamedTuple, Optional


SIGMA_DOMAIN = "sigma" "computing.com"
PUBLISHED_API_HOSTS = frozenset(
    (
        f"aws-api.{SIGMA_DOMAIN}",
        f"api.us-a.aws.{SIGMA_DOMAIN}",
        f"api.ca.aws.{SIGMA_DOMAIN}",
        f"api.eu.aws.{SIGMA_DOMAIN}",
        f"api.au.aws.{SIGMA_DOMAIN}",
        f"api.uk.aws.{SIGMA_DOMAIN}",
        f"api.us.azure.{SIGMA_DOMAIN}",
        f"api.eu.azure.{SIGMA_DOMAIN}",
        f"api.ca.azure.{SIGMA_DOMAIN}",
        f"api.uk.azure.{SIGMA_DOMAIN}",
        f"api.au.azure.{SIGMA_DOMAIN}",
        f"api.{SIGMA_DOMAIN}",
        f"api.sa.gcp.{SIGMA_DOMAIN}",
    )
)
AUTH_MODES = ("auto", "browser", "sigma-cli", "client-credentials")
SIGMA_CLI_TIMEOUT = 30
_JWT_RE = re.compile(r"^[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$")
_CLI_PROFILE_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._@ ()-]{0,127}$")
_CLI_BASE_RE = re.compile(
    r"^[ \t]*(?:Base URL|API host):[ \t]*(\S+)[ \t]*$", re.MULTILINE
)
_CLI_AUTH_RE = re.compile(r"^[ \t]*Auth:[ \t]*(.*?)[ \t]*$", re.MULTILINE)
_BEARER_RE = re.compile(r"^[A-Za-z0-9._~+/=-]+$")
_MINTED_AT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
_NEUTRAL_ENV = os.path.expanduser("~/.sigma-migration/env")
_NEUTRAL_KEYS = frozenset(
    (
        "SIGMA_BASE_URL",
        "SIGMA_CLIENT_ID",
        "SIGMA_CLIENT_SECRET",
        "SIGMA_AUTH_MODE",
        "SIGMA_CLI_PROFILE",
    )
)
# Keys that choose an org, a host or a credential. When SIGMA_CLI_PROFILE was set
# explicitly in the process environment the profile chooses the org, so the
# settings file must not supply any of these (it may describe another org).
_PROFILE_PINNED_KEYS = frozenset(
    (
        "SIGMA_BASE_URL",
        "SIGMA_CLIENT_ID",
        "SIGMA_CLIENT_SECRET",
        "SIGMA_API_TOKEN",
        "SIGMA_AUTH_MODE",
    )
)
# Set (to the profile name it loaded) by every settings-file loader that copies
# SIGMA_CLI_PROFILE from the file, so a child provider does not mistake that
# profile for an explicit choice. A profile that differs from the marker's value
# was set by the caller after the load, so it is explicit.
_PROFILE_FROM_FILE_VAR = "SIGMA_CLI_PROFILE_FROM_FILE"


def _profile_is_explicit():
    """Only a loader that supplied the profile can mark it as inherited."""
    profile = os.environ.get("SIGMA_CLI_PROFILE", "").strip()
    return bool(profile) and profile != os.environ.get(_PROFILE_FROM_FILE_VAR, "").strip()


class TokenProviderError(RuntimeError):
    """A token could not be minted safely."""


class SecurityError(TokenProviderError):
    """Untrusted host or unsafe token data."""


class _RejectRedirects(urllib.request.HTTPRedirectHandler):
    """Keep bearer credentials on the explicitly validated API origin."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class BrowserUnavailable(TokenProviderError):
    """No usable browser-keychain session is available."""

    def __init__(self, message, warn=False):
        super().__init__(message)
        self.warn = warn


class SigmaCliUnavailable(TokenProviderError):
    """The Sigma CLI cannot supply a token (absent, signed out, or refused).

    ``warn`` marks cases where a real Sigma CLI is present but unusable, so auto
    mode tells the user why it moved on to the next source."""

    def __init__(self, message, warn=False, host=None):
        super().__init__(message)
        self.warn = warn
        self.host = host


class TokenResult(NamedTuple):
    base_url: str
    token: str
    minted_at: Optional[str]
    auth_method: str


def _load_neutral_env(path=None):
    """Load missing non-token settings written by migration setup helpers."""
    env_path = path or _NEUTRAL_ENV
    if not os.path.isfile(env_path):
        return
    pinned = _profile_is_explicit()
    with open(env_path, encoding="utf-8") as handle:
        for raw_line in handle:
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[7:].strip()
            if "=" not in line:
                continue
            key, raw_value = line.split("=", 1)
            key = key.strip()
            if key not in _NEUTRAL_KEYS or os.environ.get(key):
                continue
            if pinned and key in _PROFILE_PINNED_KEYS:
                continue
            try:
                values = shlex.split(raw_value, posix=True)
            except ValueError as exc:
                raise TokenProviderError(
                    f"{env_path}: invalid shell quoting for {key}"
                ) from exc
            if len(values) != 1:
                raise TokenProviderError(
                    f"{env_path}: {key} must contain one literal value"
                )
            os.environ[key] = values[0]
            if key == "SIGMA_CLI_PROFILE":
                os.environ[_PROFILE_FROM_FILE_VAR] = values[0]


def _iso_z(timestamp=None):
    if timestamp is None:
        timestamp = time.time()
    value = datetime.datetime.fromtimestamp(timestamp, datetime.timezone.utc)
    return value.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _validate_minted_at(value, fallback_timestamp):
    if value and _MINTED_AT_RE.fullmatch(value):
        return value
    return _iso_z(fallback_timestamp)


def _validate_access_token(token):
    if not isinstance(token, str) or not token:
        raise TokenProviderError("token response did not contain access_token")
    if not _BEARER_RE.fullmatch(token):
        raise SecurityError(
            "token contains unexpected characters; refusing to cache or emit it"
        )
    return token


def _assert_sigma_url(url, label="OAuth endpoint", base_url=False):
    """Validate an HTTPS Sigma URL and return a normalized base URL if asked."""
    try:
        parsed = urllib.parse.urlsplit(url)
    except (TypeError, ValueError) as exc:
        raise SecurityError(f"{label} is not a valid URL") from exc

    host = (parsed.hostname or "").lower().rstrip(".")
    if parsed.scheme.lower() != "https":
        raise SecurityError(f"{label} must use https://")
    if parsed.username is not None or parsed.password is not None:
        raise SecurityError(f"{label} must not contain user information")
    if not (host == SIGMA_DOMAIN or host.endswith("." + SIGMA_DOMAIN)):
        raise SecurityError(
            f"refusing {label} on non-Sigma host: {host or '<none>'}"
        )
    if base_url and host not in PUBLISHED_API_HOSTS:
        raise SecurityError(
            f"SIGMA_BASE_URL host is not a published Sigma API host: {host}"
        )
    try:
        port = parsed.port
    except ValueError as exc:
        raise SecurityError(f"{label} contains an invalid port") from exc
    if port not in (None, 443):
        raise SecurityError(f"{label} must not use a non-HTTPS port")

    if base_url:
        if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
            raise SecurityError(
                "SIGMA_BASE_URL must be the API origin without a path, query, or fragment"
            )
        return f"https://{host}"
    return url


def _ssl_context():
    """Use system trust when available; all fallbacks still verify TLS."""
    import ssl
    try:
        import truststore
        return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    except (ImportError, NotImplementedError, OSError):
        pass
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except (ImportError, OSError):
        return ssl.create_default_context()


def _https_opener():
    """An opener with proxy and HTTPS (plus error/redirect processing) handlers.
    urllib's default opener also installs file, FTP, data and plain-HTTP
    handlers, so a URL that slipped past validation could read a local file;
    this one cannot open anything but https."""
    opener = urllib.request.OpenerDirector()
    for handler in (urllib.request.ProxyHandler(),
                    urllib.request.HTTPSHandler(context=_ssl_context()),
                    urllib.request.HTTPDefaultErrorHandler(),
                    urllib.request.HTTPRedirectHandler(),
                    urllib.request.HTTPErrorProcessor()):
        opener.add_handler(handler)
    return opener


def _open_https(req, timeout):
    """The only network seam for token requests (tests patch this)."""
    return _https_opener().open(req, timeout=timeout)


def _json_response(req, failure_prefix):
    # Defense in depth below the URL validators: refuse any non-https URL
    # here too, and never fall back to urllib.request.urlopen.
    if urllib.parse.urlsplit(req.full_url).scheme.lower() != "https":
        raise SecurityError(f"{failure_prefix}: refusing a non-https token endpoint")
    try:
        with _open_https(req, timeout=30) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as exc:
        raise TokenProviderError(
            f"{failure_prefix}: server returned {exc.code} {exc.reason}"
        ) from exc
    except urllib.error.URLError as exc:
        raise TokenProviderError(
            f"{failure_prefix}: could not reach endpoint: {exc.reason}"
        ) from exc
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as exc:
        raise TokenProviderError(
            f"{failure_prefix}: response was not valid JSON"
        ) from exc


def _verify_token(result):
    """Require a non-redirecting, JSON /v2/whoami response before success."""
    req = urllib.request.Request(
        f"{result.base_url}/v2/whoami",
        headers={
            "Authorization": f"Bearer {result.token}",
            "Accept": "application/json",
        },
        method="GET",
    )
    opener = urllib.request.build_opener(_RejectRedirects(), urllib.request.HTTPSHandler(context=_ssl_context()))
    try:
        with opener.open(req, timeout=30) as resp:
            payload = json.load(resp)
    except urllib.error.HTTPError as exc:
        if 300 <= exc.code < 400:
            raise TokenProviderError(
                "token verification failed: GET /v2/whoami refused "
                f"HTTP {exc.code} redirect"
            ) from exc
        raise TokenProviderError(
            "token verification failed: GET /v2/whoami returned "
            f"HTTP {exc.code}"
        ) from exc
    except urllib.error.URLError as exc:
        raise TokenProviderError(
            "token verification failed: could not reach GET /v2/whoami"
        ) from exc
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as exc:
        raise TokenProviderError(
            "token verification failed: GET /v2/whoami response was not "
            "valid JSON"
        ) from exc

    if not isinstance(payload, dict):
        raise TokenProviderError(
            "token verification failed: GET /v2/whoami response was not "
            "a JSON object"
        )
    return result


def _mint_client_credentials(base, client_id, client_secret, now=None):
    if not client_id or not client_secret:
        raise TokenProviderError(
            "client-credentials auth requires both SIGMA_CLIENT_ID and "
            "SIGMA_CLIENT_SECRET"
        )
    if client_secret == client_id:
        raise TokenProviderError(
            "SIGMA_CLIENT_SECRET is identical to SIGMA_CLIENT_ID; the secret is "
            "a separate value shown when the API key is created"
        )

    _assert_sigma_url(base, "SIGMA_BASE_URL", base_url=True)
    credentials = base64.b64encode(
        f"{client_id}:{client_secret}".encode("utf-8")
    ).decode("ascii")
    req = urllib.request.Request(
        f"{base}/v2/auth/token",
        data=b"grant_type=client_credentials",
        headers={
            "Authorization": f"Basic {credentials}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        method="POST",
    )
    payload = _json_response(req, "client-credentials token exchange failed")
    token = _validate_access_token(payload.get("access_token"))
    return TokenResult(
        base, token, _iso_z(time.time() if now is None else now), "client-credentials"
    )


def _keychain_backend(platform=None):
    """Return the native keychain backend for this platform, if installed."""
    platform = sys.platform if platform is None else platform
    if platform == "darwin" and shutil.which("security"):
        return "macos"
    if platform.startswith("linux") and shutil.which("secret-tool"):
        return "libsecret"
    return None


# macOS Keychain access deliberately goes through /usr/bin/security, not the
# Security framework (ctypes). An item created by SecKeychainAddGenericPassword
# gets a default ACL that trusts only the creating binary, so a different
# python3 (e.g. after a Homebrew upgrade) or the `security` CLI could not read
# it silently: it needs a GUI prompt, or fails (exit 128) under an agent, SSH or
# CI. Items created by /usr/bin/security trust /usr/bin/security, so every
# reader works regardless of which interpreter wrote them. To keep the secret
# off the process argument list, writes feed the command to `security -i` on
# stdin instead of passing `-w <value>` in argv.
#
# SECURITY BOUNDARY: `security -i` does NOT reject an over-long stdin line. At
# 4096 characters it splits the line and runs the remainder as a SEPARATE
# command (probe: 'A'*4094 + ' zztail' printed `unknown command "zztail"`). A
# quoted value ending in `" ; <cmd>` could therefore execute <cmd>. This cap is
# what prevents that: it bounds the FULL command line sent (verb, flags,
# account, service and value), not just the value, and must stay below 4095.
# Real Sigma tokens are far under it (access token 1415 chars, refresh token
# 289 chars measured), so there is no reason to raise it.
_SECURITY_LINE_MAX = 4000
_SECURITY_BIN = "/usr/bin/security"

# Why the last _macos_set refused (a short, value-free sentence), or None.
_last_refusal = None


def _refuse(name, reason):
    """Record and print (stderr, one line) why an item was refused. Never the value."""
    global _last_refusal
    _last_refusal = f"keychain item sigma-api:{name} not stored: {reason}"
    print(_last_refusal, file=sys.stderr)
    return False


def _unsupported_class(text):
    """Name the character class that makes text unrepresentable, never its content."""
    if any(ch in "\r\n" for ch in text):
        return "newline or carriage return"
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text):
        return "control characters"
    return "non-ASCII characters"


def _security_quote(text):
    """Quote text as one double-quoted `security -i` token, or return None.

    Inside double quotes `security -i` only treats backslash and double quote
    specially (backslash escapes either); spaces, ', $, ` and # are literal.
    Only printable ASCII is accepted: a newline would end the command, and
    `find-generic-password -w` prints values with control or non-ASCII bytes
    as hex, so they could not round-trip.
    """
    if not all(" " <= ch <= "~" for ch in text):
        return None
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _macos_set(name, value):
    global _last_refusal
    _last_refusal = None
    account = _security_quote(getpass.getuser())
    service = _security_quote(f"sigma-api:{name}")
    secret = _security_quote(value)
    if account is None or service is None:
        return _refuse(name, "account or item name has unsupported characters")
    if secret is None:
        return _refuse(name, f"value has unsupported characters ({_unsupported_class(value)}; "
                             f"length {len(value)})")
    line = f"add-generic-password -U -a {account} -s {service} -w {secret}\n"
    if len(line) > _SECURITY_LINE_MAX:
        return _refuse(name, f"value too long (length {len(value)}; the quoted command line "
                             f"would be {len(line)} characters, limit {_SECURITY_LINE_MAX})")
    proc = subprocess.run(
        [_SECURITY_BIN, "-i"], input=line, capture_output=True, text=True, check=False
    )
    # `security -i` can report a failed inner command only on stderr.
    return proc.returncode == 0 and "returned" not in proc.stderr


def _kc_get(backend, name):
    try:
        if backend == "macos":
            proc = subprocess.run(
                [
                    _SECURITY_BIN,
                    "find-generic-password",
                    "-a",
                    getpass.getuser(),
                    "-s",
                    f"sigma-api:{name}",
                    "-w",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
        else:
            proc = subprocess.run(
                ["secret-tool", "lookup", "service", "sigma-api", "key", name],
                capture_output=True,
                text=True,
                check=False,
            )
    except OSError:
        return ""
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _kc_set(backend, name, value):
    try:
        if backend == "macos":
            return _macos_set(name, value)
        else:
            proc = subprocess.run(
                [
                    "secret-tool",
                    "store",
                    "--label",
                    f"sigma-api {name}",
                    "service",
                    "sigma-api",
                    "key",
                    name,
                ],
                input=value,
                capture_output=True,
                text=True,
                check=False,
            )
    except OSError:
        return False
    return proc.returncode == 0


def _cache_access_token(backend, token, minted_at, expiry):
    """Commit expiry last so a partial keychain write can never bless old data."""
    if not _kc_set(backend, "access-token", token):
        return False
    if not _kc_set(backend, "access-minted-at", minted_at):
        return False
    return _kc_set(backend, "access-expiry", str(expiry))


def _mint_browser_refresh(base, now=None):
    """Return a browser TokenResult or raise BrowserUnavailable."""
    backend = _keychain_backend()
    if backend is None:
        raise BrowserUnavailable(
            "no supported OS keychain is available "
            "(macOS security or Linux secret-tool)"
        )

    refresh = _kc_get(backend, "refresh-token")
    if not refresh:
        raise BrowserUnavailable(
            "no browser-login refresh token was found in the OS keychain"
        )

    now_value = time.time() if now is None else now
    now_epoch = int(now_value)
    cached = _kc_get(backend, "access-token")
    expiry = _kc_get(backend, "access-expiry")
    if cached and expiry.isdigit() and int(expiry) > now_epoch:
        token = _validate_access_token(cached)
        minted_at = _validate_minted_at(
            _kc_get(backend, "access-minted-at"), now_value
        )
        return TokenResult(base, token, minted_at, "browser")

    client_id = _kc_get(backend, "client-id")
    token_url = _kc_get(backend, "token-url")
    if not client_id or not token_url:
        raise BrowserUnavailable(
            "stored browser login is incomplete; re-run browser-login.sh",
            warn=True,
        )
    _assert_sigma_url(token_url, "stored browser token endpoint")

    body = urllib.parse.urlencode(
        {
            "grant_type": "refresh_token",
            "refresh_token": refresh,
            "client_id": client_id,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        token_url,
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        payload = _json_response(req, "browser token refresh failed")
    except SecurityError:
        raise
    except TokenProviderError as exc:
        raise BrowserUnavailable(
            f"{exc}; re-run browser-login.sh if the refresh token expired",
            warn=True,
        ) from exc

    try:
        token = _validate_access_token(payload.get("access_token"))
    except SecurityError:
        raise
    except TokenProviderError as exc:
        raise BrowserUnavailable(
            f"browser token refresh failed: {exc}; re-run browser-login.sh",
            warn=True,
        ) from exc
    minted_at = _iso_z(now_value)
    try:
        expires_in = int(payload.get("expires_in") or 3600)
    except (TypeError, ValueError):
        expires_in = 3600
    cache_expiry = now_epoch + max(0, expires_in - 60)

    # Rotating refresh tokens may be single-use. Persist the replacement before
    # returning the access token; silently keeping the spent token would make
    # the next refresh fail with no recoverable credential.
    new_refresh = payload.get("refresh_token")
    if new_refresh and new_refresh != refresh:
        if not isinstance(new_refresh, str) or not _kc_set(
            backend, "refresh-token", new_refresh
        ):
            reason = f" ({_last_refusal})" if _last_refusal else ""
            raise BrowserUnavailable(
                "the refresh token rotated but its replacement could not be "
                f"stored safely{reason}; re-run browser-login.sh",
                warn=True,
            )

    # A refused/failed cache write is non-fatal; _macos_set already said why on stderr.
    _cache_access_token(backend, token, minted_at, cache_expiry)
    return TokenResult(base, token, minted_at, "browser")


def _cli_run(argv):
    """Run one Sigma CLI command: argv list (no shell), no stdin, bounded time.

    Returns (returncode, stdout, stderr) as text. Output is never logged here;
    callers must not echo it because `auth token` prints a bearer token."""
    try:
        # Not injectable: argv is a list (no shell), argv[0] comes from
        # shutil.which and was verified via `auth --help`, and SIGMA_CLI_PROFILE
        # is regex-validated and cannot start with '-'.
        proc = subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-tainted-env-args.dangerous-subprocess-use-tainted-env-args
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=SIGMA_CLI_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise SigmaCliUnavailable(
            f"`sigma auth {argv[2]}` timed out after {SIGMA_CLI_TIMEOUT}s", warn=True
        ) from exc
    except OSError as exc:
        raise SigmaCliUnavailable(
            f"could not run the Sigma CLI: {exc.strerror or exc}"
        ) from exc
    return (
        proc.returncode,
        proc.stdout.decode("utf-8", "replace"),
        proc.stderr.decode("utf-8", "replace"),
    )


def _mint_sigma_cli(configured_base=None, now=None):
    """Return a Sigma CLI TokenResult or raise SigmaCliUnavailable.

    Never invokes `sigma auth login` (interactive) and never prints the token."""
    binary = shutil.which("sigma")
    if binary is None:
        raise SigmaCliUnavailable("the Sigma CLI (`sigma`) is not on PATH")

    profile = os.environ.get("SIGMA_CLI_PROFILE", "").strip()
    if profile and not _CLI_PROFILE_RE.fullmatch(profile):
        raise TokenProviderError(
            "SIGMA_CLI_PROFILE must be a profile name (letters, digits, "
            "'.', '_', '@', '-', spaces, parentheses; not starting with '-')"
        )
    profile_args = ["-p", profile] if profile else []

    code, out, err = _cli_run([binary, "auth", "--help"])
    if code != 0 or not re.search(r"\btoken\b", out + err):
        raise SigmaCliUnavailable(
            "`sigma` on PATH is not the Sigma Computing CLI "
            "(`sigma auth --help` failed or does not list `token`)"
        )

    login_hint = "run `sigma auth login` in an interactive terminal"
    code, out, err = _cli_run([binary, "auth", "status"] + profile_args)
    report = f"{out}\n{err}"
    if code != 0:
        raise SigmaCliUnavailable(
            f"`sigma auth status` failed (exit {code}); {login_hint}", warn=True
        )
    auth_line = _CLI_AUTH_RE.search(report)
    if not auth_line or not auth_line.group(1).upper().startswith("OK"):
        raise SigmaCliUnavailable(
            f"the Sigma CLI profile is not authenticated; {login_hint}", warn=True
        )
    base_line = _CLI_BASE_RE.search(report)
    if not base_line:
        raise SigmaCliUnavailable(
            "Sigma CLI profile Base URL was not reported by `sigma auth status`; "
            "refusing a token with no known host",
            warn=True,
        )
    reported = base_line.group(1)
    # CLI v1.2.5+ prints `API host:` with a bare host; older CLIs print a full `Base URL:`.
    if "://" not in reported:
        reported = "https://" + reported
    try:
        cli_base = _assert_sigma_url(
            reported, "Sigma CLI profile Base URL", base_url=True
        )
    except SecurityError as exc:
        raise SigmaCliUnavailable(
            f"Sigma CLI profile Base URL refused: {exc}", warn=True
        ) from exc
    if configured_base and configured_base != cli_base:
        raise SigmaCliUnavailable(
            f"Sigma CLI profile Base URL ({urllib.parse.urlsplit(cli_base).hostname}) "
            f"differs from SIGMA_BASE_URL ({urllib.parse.urlsplit(configured_base).hostname}); "
            "refusing to use a token minted for a different host. Select the "
            "matching profile with SIGMA_CLI_PROFILE or unset SIGMA_BASE_URL",
            warn=True,
            host=urllib.parse.urlsplit(cli_base).hostname,
        )

    code, out, _err = _cli_run([binary, "auth", "token"] + profile_args)
    if code != 0:
        raise SigmaCliUnavailable(
            f"`sigma auth token` failed (exit {code}); {login_hint}",
            warn=True,
            host=urllib.parse.urlsplit(cli_base).hostname,
        )
    token = out.strip()
    if not _JWT_RE.fullmatch(token):
        raise SigmaCliUnavailable(
            "Sigma CLI `auth token` output was not a JWT; refusing it", warn=True
        )
    token = _validate_access_token(token)
    # The CLI owns token lifetime and does not report when this token was minted.
    return TokenResult(cli_base, token, None, "sigma-cli")


def _resolve_auth_mode(cli_mode=None):
    mode = cli_mode or os.environ.get("SIGMA_AUTH_MODE", "auto")
    if mode not in AUTH_MODES:
        raise TokenProviderError(
            "SIGMA_AUTH_MODE must be one of: auto, browser, sigma-cli, "
            "client-credentials"
        )
    return mode


def _explicit_profile_error(profile, exc, base_value):
    """Error for an explicitly chosen SIGMA_CLI_PROFILE the CLI could not serve."""
    profile_host = getattr(exc, "host", None) or "unknown"
    base_host = (
        urllib.parse.urlsplit(base_value).hostname if base_value else None
    ) or "unset"
    return TokenProviderError(
        f"Sigma CLI profile {profile!r} was chosen explicitly (SIGMA_CLI_PROFILE), "
        f"so no other credential source is used: {exc}. Profile host: "
        f"{profile_host}; SIGMA_BASE_URL host: {base_host}. Fix the profile "
        "(`sigma auth login`), unset SIGMA_BASE_URL, or unset SIGMA_CLI_PROFILE "
        "to use another source"
    )


def mint_token(auth_mode=None):
    # Decided before the settings file is read: an explicit profile pins the org.
    pinned = _profile_is_explicit()
    _load_neutral_env()
    base_value = os.environ.get("SIGMA_BASE_URL")
    mode = _resolve_auth_mode(auth_mode)
    base = None
    if base_value:
        base = _assert_sigma_url(base_value, "SIGMA_BASE_URL", base_url=True)
    elif mode not in ("auto", "sigma-cli"):
        raise TokenProviderError(
            "SIGMA_BASE_URL is not set; set it to your Sigma cloud API host"
        )

    browser_error = None
    if mode in ("auto", "browser") and not (pinned and mode == "auto"):
        if base is None:
            # Auto without a base URL: only the Sigma CLI can supply one.
            browser_error = BrowserUnavailable("SIGMA_BASE_URL is not set")
        else:
            try:
                result = _mint_browser_refresh(base)
            except SecurityError:
                raise
            except BrowserUnavailable as exc:
                if mode == "browser":
                    raise TokenProviderError(
                        f"browser auth unavailable: {exc}"
                    ) from exc
                browser_error = exc
            else:
                return _verify_token(result)

    if mode in ("auto", "sigma-cli"):
        try:
            result = _mint_sigma_cli(base)
        except SigmaCliUnavailable as exc:
            if pinned:
                raise _explicit_profile_error(
                    os.environ.get("SIGMA_CLI_PROFILE", "").strip(), exc, base_value
                ) from exc
            if mode == "sigma-cli":
                raise TokenProviderError(
                    f"Sigma CLI auth unavailable: {exc}"
                ) from exc
            if exc.warn:
                print(
                    f"Sigma CLI auth unavailable ({exc}); trying the next source.",
                    file=sys.stderr,
                )
        else:
            return _verify_token(result)

    if base is None:
        raise TokenProviderError(
            "SIGMA_BASE_URL is not set; set it to your Sigma cloud API host "
            "(a signed-in Sigma CLI supplies it: `sigma auth login`)"
        )

    client_id = os.environ.get("SIGMA_CLIENT_ID")
    client_secret = os.environ.get("SIGMA_CLIENT_SECRET")
    if mode == "client-credentials" or client_id or client_secret:
        if browser_error is not None and browser_error.warn:
            print(
                f"Browser auth unavailable ({browser_error}); "
                "falling back to client credentials.",
                file=sys.stderr,
            )
        result = _mint_client_credentials(base, client_id, client_secret)
        return _verify_token(result)

    raise TokenProviderError(
        "no Sigma authentication is available: run browser-login.sh once, "
        "sign in with the Sigma CLI (`sigma auth login`), or set both "
        "SIGMA_CLIENT_ID and SIGMA_CLIENT_SECRET"
    )


def _write_auth_json(workdir, result):
    os.makedirs(workdir, exist_ok=True)
    auth_path = os.path.join(workdir, "auth.json")
    payload = {
        "SIGMA_API_TOKEN": result.token,
        "SIGMA_BASE_URL": result.base_url,
        "SIGMA_AUTH_METHOD": result.auth_method,
    }
    if result.minted_at:
        payload["SIGMA_TOKEN_MINTED_AT"] = result.minted_at

    fd, temp_path = tempfile.mkstemp(prefix=".auth.json.", dir=workdir)
    try:
        try:
            os.chmod(temp_path, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
        os.replace(temp_path, auth_path)
        try:
            os.chmod(auth_path, 0o600)
        except OSError:
            pass
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise
    return auth_path


def _print_exports(result):
    if result.base_url and not os.environ.get("SIGMA_BASE_URL"):
        # The host came from the Sigma CLI profile; hand it to eval callers.
        print(f"export SIGMA_BASE_URL={result.base_url}")
    print(f"export SIGMA_API_TOKEN={result.token}")
    if result.minted_at:
        print(f"export SIGMA_TOKEN_MINTED_AT={result.minted_at}")
    else:
        print("unset SIGMA_TOKEN_MINTED_AT")
    print(f"export SIGMA_AUTH_METHOD={result.auth_method}")


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Mint a Sigma bearer token (browser, then Sigma CLI, then client credentials)."
    )
    parser.add_argument("--workdir", help="write <WORKDIR>/auth.json (mode 0600)")
    parser.add_argument(
        "--print-export",
        action="store_true",
        help="print shell export statements (eval compatibility)",
    )
    parser.add_argument(
        "--print-token", action="store_true", help="print the bare access token"
    )
    parser.add_argument(
        "--auth-mode",
        choices=AUTH_MODES,
        help="override SIGMA_AUTH_MODE (auto, browser, sigma-cli, client-credentials)",
    )
    keychain_items = ("client-id", "token-url", "refresh-token", "access-token", "access-minted-at", "access-expiry")
    keychain = parser.add_mutually_exclusive_group()
    keychain.add_argument("--store-macos-item", choices=keychain_items, help=argparse.SUPPRESS)
    keychain.add_argument("--refresh-browser-session", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.store_macos_item:
        return 0 if sys.platform == "darwin" and _kc_set("macos", args.store_macos_item, sys.stdin.read()) else 1

    try:
        if args.refresh_browser_session and not os.environ.get("SIGMA_BASE_URL"):
            # The standalone refresh helper also supports an existing keychain-only session.
            result = _mint_browser_refresh("")
        else:
            result = mint_token("browser" if args.refresh_browser_session else args.auth_mode)
        wrote = False
        if args.workdir:
            auth_path = _write_auth_json(args.workdir, result)
            print(
                f"wrote {auth_path} (Sigma access token; refresh token remains "
                "in the OS keychain)",
                file=sys.stderr,
            )
            wrote = True

        if args.print_export:
            _print_exports(result)
        elif args.print_token:
            print(result.token)
        elif not wrote:
            _print_exports(result)
        return 0
    except TokenProviderError as exc:
        print(f"FATAL: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
