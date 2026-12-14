"""Sigma REST API wrapper with automatic 401 retry + token refresh.

Python twin of sigma_rest.rb (P1 runtime-shrink: Ruby -> Python). Stdlib only
(urllib) — no third-party deps, matching the repo's "no Gemfile / no pip install"
contract.

WHAT ACTUALLY ENFORCES PARITY (corrected, issue #753). This docstring used to
claim "byte-for-byte behaviour parity ... enforced by test_sigma_rest.py and the
cross-impl parity harness". There is no cross-impl parity harness — the phrase
appeared nowhere but in this file and tableau_rest.py — and test_sigma_rest.py
never invokes ruby; it hand-encodes the Ruby module's observable behaviour in
Python. Two real guards exist:
  * tools/lint-twin-parity.rb — every public name in the .rb has a counterpart
    here (API surface, not behaviour).
  * test_sigma_rest.py — this module's behaviour against hand-written expectations.
Behavioural equivalence is NOT machine-checked. Treat a change to either twin as
a change to both.

DELIBERATE NON-PORT: `Sigma.list_entries` (sigma_rest.rb) has no twin here. Its
`nextPage`/`page` pagination is documented as WRONG for the columns endpoints,
which use nextPageToken/pageToken — see discover-columns.rb and
discover-warehouse-columns.rb, which hand-roll the loop for exactly that reason.
Port the endpoint-correct loop, not this function. Recorded in ALLOWED in
tools/lint-twin-parity.rb.

Sigma OAuth bearer tokens expire after ~1 hour; long runs outlive a single
token. This module provides:
  - refresh_token()        — invoke the browser-first dual-mode provider
  - auth_token()           — age-aware: re-mints automatically when the token
                             is older than TOKEN_TTL_SECONDS
  - request(method, path)  — catches 401, refreshes once, retries

Token-freshness semantics (field lesson: sessions repeatedly hit 401s at
~+25min-past-expiry because auth_token kept returning the stale env token):
  - A token minted by THIS process carries a minted-at stamp; when it ages past
    TOKEN_TTL_SECONDS (50 min), auth_token re-mints proactively.
  - The mint time is also surfaced as SIGMA_TOKEN_MINTED_AT (iso8601) so child
    processes inherit the token's AGE along with the token itself.
  - A token loaded from <WORK>/auth.json uses its mint metadata, with the
    file's mtime retained as a backward-compatible fallback.
  - A bare env SIGMA_API_TOKEN with no known age is honored as-is
    (age-unknown) — the request helper's 401 handler re-mints ONCE and
    retries, then fails loudly.

Required env: SIGMA_BASE_URL.
Optional env: SIGMA_API_TOKEN (initial token), browser-login keychain state,
SIGMA_CLIENT_ID / SIGMA_CLIENT_SECRET fallback, and SIGMA_AUTH_MODE.

Usage:
    import code_rep, sigma_rest
    wb = sigma_rest.request("get", f"/v2/workbooks/{id}")
    sigma_rest.request("post", code_rep.create_path(), body=json.dumps(code_rep.create_body(spec)))

All methods return parsed dict/list (or raw bytes for binary endpoints).
"""

import datetime as _dt
import json
import os
import re
import shlex
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

NEUTRAL_ENV = os.path.expanduser("~/.sigma-migration/env")
_NEUTRAL_LINE = re.compile(r"\A\s*(?:export\s+)?([A-Z_][A-Z0-9_]*)=(.*)\Z")

# Sigma bearer tokens live ~60 minutes. Any token older than this is treated
# as stale and re-minted proactively (50 min leaves a safety margin), so long
# phases stop tripping over mid-run 401s from a token that quietly expired.
TOKEN_TTL_SECONDS = 50 * 60


class SigmaError(Exception):
    pass


class SigmaAuthError(SigmaError):
    pass


# --- module state (mirrors the Ruby class ivars) ---------------------------
_token_mutex = threading.Lock()
_token_override = None
_minted_at = None  # epoch seconds when THIS process minted the current token
_refresh_inflight = False
_refresh_flight = None


def _iso_z(epoch):
    """Epoch seconds -> UTC iso8601 with Z suffix (matches Ruby's utc.iso8601)."""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def _parse_iso_epoch(ts):
    """iso8601 string -> epoch seconds, or None when unparseable."""
    try:
        return _dt.datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


_PROFILE_PINNED_KEYS = frozenset(
    ("SIGMA_BASE_URL", "SIGMA_CLIENT_ID", "SIGMA_CLIENT_SECRET", "SIGMA_API_TOKEN", "SIGMA_AUTH_MODE")
)


_AUTH_SETTINGS = {
    "SIGMA_BASE_URL", "SIGMA_API_TOKEN", "SIGMA_AUTH_MODE",
    "SIGMA_CLIENT_ID", "SIGMA_CLIENT_SECRET", "SIGMA_CLI_PROFILE",
    "SIGMA_CONNECTION_ID", "SIGMA_TOKEN_MINTED_AT", "SIGMA_AUTH_METHOD",
    "SIGMA_FOLDER_ID", "SIGMA_WRITE_CONNECTION_ID", "TABLEAU_SERVER_URL", "TABLEAU_PAT_NAME", "TABLEAU_PAT_SECRET",
    "TABLEAU_SITE_CONTENT_URL", "TABLEAU_API_VERSION", "TABLEAU_AUTH_TOKEN",
    "TABLEAU_SITE_ID",
}


def profile_is_explicit(env=None):
    """Only a profile marked by the settings loader can fall back to other credentials."""
    if env is None:
        env = os.environ
    profile = (env.get("SIGMA_CLI_PROFILE") or "").strip()
    return bool(profile) and profile != (env.get("SIGMA_CLI_PROFILE_FROM_FILE") or "").strip()


def _load_neutral_env(env=None):
    """Agent-neutral credential bootstrap. If SIGMA_CLIENT_ID is absent, load
    creds from ~/.sigma-migration/env (written by setup.rb). Existing env always
    wins (mirrors Ruby's `ENV[key] ||= raw` + the `.nil?` — not empty — guard).
    An explicit SIGMA_CLI_PROFILE (set before the file is read) chooses the org
    and its host, so the file's base URL / credentials / auth mode are skipped."""
    env = os.environ if env is None else env
    if "SIGMA_CLIENT_ID" in env or not os.path.exists(NEUTRAL_ENV):
        return
    # Explicit = set by the caller, not copied from the file by an earlier loader
    # (that loader records the value it copied in SIGMA_CLI_PROFILE_FROM_FILE).
    pinned = profile_is_explicit(env)
    with open(NEUTRAL_ENV, encoding="utf-8") as fh:
        for line in fh:
            m = _NEUTRAL_LINE.match(line.rstrip("\n"))
            if not m:
                continue
            key, raw = m.group(1), m.group(2).strip()
            if key not in _AUTH_SETTINGS:
                continue
            if pinned and key in _PROFILE_PINNED_KEYS:
                continue
            if len(raw) >= 2 and (
                (raw.startswith("'") and raw.endswith("'"))
                or (raw.startswith('"') and raw.endswith('"'))
            ):
                raw = raw[1:-1]
            if key == "SIGMA_CLI_PROFILE" and key not in env:
                # Tell a child token provider this profile came from the file.
                env["SIGMA_CLI_PROFILE_FROM_FILE"] = raw
            env.setdefault(key, raw)


def _load_auth_json(env=None, cwd=None):
    """File-based token handoff (shell-neutral). get_token.py writes
    <WORK>/auth.json = {"SIGMA_API_TOKEN": ..., "SIGMA_BASE_URL": ...}; read it
    when SIGMA_API_TOKEN is absent. Precedence: explicit env ALWAYS wins ->
    auth.json -> dual-mode provider refresh. A corrupt/BOM'd file must never
    wedge the run."""
    env = os.environ if env is None else env
    if "SIGMA_API_TOKEN" in env:
        return
    cwd = os.getcwd() if cwd is None else cwd
    candidates = [d for d in (env.get("SIGMA_WORKDIR"), cwd) if d]
    for d in candidates:
        p = os.path.join(d, "auth.json")
        if not os.path.exists(p):
            continue
        try:
            # utf-8-sig strips a UTF-8 BOM if present (Windows PowerShell writes one).
            with open(p, encoding="utf-8-sig") as fh:
                auth = json.load(fh)
        except (OSError, ValueError):
            return  # fall through to self-mint
        if auth.get("SIGMA_API_TOKEN"):
            env.setdefault("SIGMA_API_TOKEN", auth["SIGMA_API_TOKEN"])
            # Current providers include mint metadata. Older auth.json files do
            # not, so retain the file-mtime fallback for backward compatibility.
            minted_at = auth.get("SIGMA_TOKEN_MINTED_AT")
            if not minted_at and auth.get("SIGMA_AUTH_METHOD") != "sigma-cli":
                try:
                    minted_at = _iso_z(os.path.getmtime(p))
                except OSError:
                    minted_at = None
            if minted_at:
                env.setdefault("SIGMA_TOKEN_MINTED_AT", minted_at)
        if auth.get("SIGMA_BASE_URL"):
            env.setdefault("SIGMA_BASE_URL", auth["SIGMA_BASE_URL"])
        if auth.get("SIGMA_AUTH_METHOD"):
            env.setdefault("SIGMA_AUTH_METHOD", auth["SIGMA_AUTH_METHOD"])
        return


def bootstrap_credentials(env=None, cwd=None):
    """Run both credential-bootstrap steps. Called at import; tests call it
    explicitly after arranging env + a temp cwd."""
    _load_neutral_env(env)
    _load_auth_json(env, cwd)


_base_mutex = threading.Lock()


def base_url():
    """SIGMA_BASE_URL, or - for a user whose only credential is a signed-in
    Sigma CLI profile - the host the token provider reports for that profile.
    An explicit SIGMA_BASE_URL (env, ~/.sigma-migration/env, auth.json) always
    wins. A caller-supplied SIGMA_API_TOKEN with no base URL never triggers
    derivation: that token's host is unknown, and silently swapping it for the
    CLI's token could change identity."""
    v = os.environ.get("SIGMA_BASE_URL")
    if v:
        _validate_once(v)
        return v
    with _base_mutex:
        v = os.environ.get("SIGMA_BASE_URL")
        if v:
            _validate_once(v)
            return v
        if os.environ.get("SIGMA_API_TOKEN"):
            raise SigmaError("SIGMA_BASE_URL not set")
        refresh_token()  # stores the provider-reported base URL, validated
        v = os.environ.get("SIGMA_BASE_URL")
        if not v:
            raise SigmaError(
                "SIGMA_BASE_URL not set (the token provider did not report one; "
                "set it, or sign in with the Sigma CLI: sigma auth login)"
            )
        return v


def validate_base_url(base):
    """Security (A2): only transmit Sigma credentials to an https://
    sigmacomputing.com host. A poisoned SIGMA_BASE_URL would otherwise
    exfiltrate the client id/secret. Opt out (self-hosted/dev) with
    SIGMA_ALLOW_INSECURE_BASE_URL=1 (loud warning)."""
    if os.environ.get("SIGMA_ALLOW_INSECURE_BASE_URL") == "1":
        print(f"WARNING: SIGMA_ALLOW_INSECURE_BASE_URL=1 — skipping SIGMA_BASE_URL validation ({base})", file=sys.stderr)
        return
    p = urllib.parse.urlparse(base or "")
    host = (p.hostname or "").lower()
    if p.username is not None or p.password is not None or "\\" in base:
        raise SystemExit("FATAL: refusing ambiguous SIGMA_BASE_URL authority")
    if p.scheme != "https":
        raise SystemExit(f"FATAL: SIGMA_BASE_URL must use https:// (got '{base}') — refusing to send Sigma credentials.")
    if not (host == "sigmacomputing.com" or host.endswith(".sigmacomputing.com")):
        raise SystemExit(f"FATAL: SIGMA_BASE_URL host '{host}' is not a sigmacomputing.com host — refusing to send Sigma credentials. Set SIGMA_ALLOW_INSECURE_BASE_URL=1 to override (self-hosted/dev).")


_validated_bases = set()


def _validate_once(base):
    """A2 on the REQUEST path, not just the token exchange: a pre-minted
    SIGMA_API_TOKEN skips refresh_token(), so without this a poisoned
    SIGMA_BASE_URL would receive the bearer token unchecked. Once per base URL
    so the insecure-override warning isn't repeated on every call."""
    key = (base, os.environ.get("SIGMA_ALLOW_INSECURE_BASE_URL") == "1")
    if key not in _validated_bases:
        validate_base_url(base)
        _validated_bases.add(key)


def token_minted_at():
    """Epoch seconds when the current token was minted, if known. The in-memory
    stamp (set by refresh_token in this process) wins; else SIGMA_TOKEN_MINTED_AT
    (iso8601, set by a parent process's mint or by the auth.json bootstrap from
    mtime). None = age unknown."""
    if os.environ.get("SIGMA_AUTH_METHOD") == "sigma-cli":
        return None
    with _token_mutex:
        m = _minted_at
    if m:
        return m
    ts = os.environ.get("SIGMA_TOKEN_MINTED_AT")
    if not ts:
        return None
    return _parse_iso_epoch(ts)


def _token_stale():
    minted = token_minted_at()
    return minted is not None and (time.time() - minted) > TOKEN_TTL_SECONDS


def auth_token():
    """Return a token that is safe to use RIGHT NOW.
      - No token anywhere -> mint one.
      - Known mint time (this process minted it, a parent surfaced
        SIGMA_TOKEN_MINTED_AT, or auth.json's mtime) and age > TTL -> re-mint
        through the dual-mode provider.
      - Age unknown (bare env SIGMA_API_TOKEN) -> honored as-is; the request
        helper's 401 handler re-mints once and retries."""
    with _token_mutex:
        tok = _token_override
    tok = tok or os.environ.get("SIGMA_API_TOKEN")
    if not tok:
        return refresh_token()
    if _token_stale():
        return refresh_token()
    return tok


class _Resp:
    __slots__ = ("status", "body", "reason")

    def __init__(self, status, body, reason=""):
        self.status = status
        self.body = body if isinstance(body, (bytes, bytearray)) else str(body).encode()
        self.reason = reason


def _ssl_context():
    """TLS trust resolution (P1.4). Stock macOS/homebrew Python urllib often
    fails CERTIFICATE_VERIFY_FAILED where curl/Ruby succeed. Prefer the OS trust
    store (truststore), then certifi, then the stock verified context. NEVER
    silently downgrades: an unverified context is used ONLY when
    SIGMA_INSECURE_TLS is explicitly set, and it logs loudly."""
    if os.environ.get("SIGMA_INSECURE_TLS"):
        print("WARNING: SIGMA_INSECURE_TLS set — TLS certificate verification is "
              "DISABLED for Sigma requests. Do not use in production.", file=sys.stderr)
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx
    try:
        import truststore  # OS trust store; the faithful match for curl/Ruby reachability
        return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    except Exception:
        pass
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        pass
    return ssl.create_default_context()


class _SameOriginRedirect(urllib.request.HTTPRedirectHandler):
    """Only follow redirects within the origin that received the credential."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if _origin(req.full_url) != _origin(newurl):
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _origin(url):
    parsed = urllib.parse.urlsplit(url)
    return (parsed.scheme, parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80))


def _http_opener():
    """An opener with ONLY http(s) handlers. urllib's default opener also installs
    File/FTP/Data handlers, so a poisoned URL like file:///etc/passwd would read a
    local file; this one cannot, whatever URL it is handed."""
    op = urllib.request.OpenerDirector()
    for h in (urllib.request.HTTPSHandler(context=_ssl_context()),
              urllib.request.HTTPHandler(),
              urllib.request.HTTPDefaultErrorHandler(),
              _SameOriginRedirect(),
              urllib.request.HTTPErrorProcessor()):
        op.add_handler(h)
    return op


def _send(method, url, headers, body, timeout):
    """Low-level HTTP seam (tests monkeypatch this). Returns _Resp with a numeric
    status even for 4xx/5xx (urllib raises HTTPError on those — we normalise)."""
    scheme = urllib.parse.urlparse(url).scheme.lower()
    insecure = os.environ.get("SIGMA_ALLOW_INSECURE_BASE_URL") == "1"
    if scheme != "https" and not (scheme == "http" and insecure):
        raise SystemExit(f"FATAL: refusing non-https request URL (scheme '{scheme}') — only https:// Sigma API URLs are sent.")
    data = body.encode() if isinstance(body, str) else body
    req = urllib.request.Request(url, data=data, method=method.upper())
    for k, v in headers.items():
        req.add_header(k, v)
    try:
        with _http_opener().open(req, timeout=timeout) as resp:
            return _Resp(resp.status, resp.read(), getattr(resp, "reason", ""))
    except urllib.error.HTTPError as e:
        return _Resp(e.code, e.read(), e.reason)


def token_provider_result():
    """Invoke the canonical multi-source provider and parse its exports as data.

    The provider itself owns keychain refresh, the Sigma CLI source,
    client-credentials fallback, endpoint validation, and /v2/whoami verification.
    Shell output is never evaluated. SIGMA_BASE_URL is present in the result only
    when the provider derived it (Sigma CLI profile, no explicit base URL).
    """
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.environ.get("SIGMA_TOKEN_PROVIDER"),
        os.path.join(here, "..", "get_token.py"),
        os.path.join(here, "..", "vendor", "get_token.py"),
        os.path.join(here, "..", "scripts", "get_token.py"),
        os.path.join(here, "..", "..", "..", "sigma-api", "scripts", "get_token.py"),
    ]
    provider = next(
        (os.path.abspath(path) for path in candidates if path and os.path.isfile(path)),
        None,
    )
    if provider is None:
        raise SigmaAuthError("Sigma get_token.py provider not found")

    commands = []
    configured = os.environ.get("SIGMA_PYTHON")
    if configured:
        commands.append(shlex.split(configured, posix=os.name != "nt"))
    commands.extend([[sys.executable], ["python3"], ["python"], ["py", "-3"]])
    provider_args = [provider, "--print-export"]
    if os.environ.get("SIGMA_AUTH_METHOD") == "sigma-cli":
        provider_args.extend(["--auth-mode", "sigma-cli"])

    completed = None
    for command in commands:
        if not command:
            continue
        try:
            completed = subprocess.run(
                command + provider_args,
                capture_output=True,
                text=True,
                check=False,
            )
        except OSError:
            continue
        break
    if completed is None:
        raise SigmaAuthError("Python is unavailable; cannot refresh the Sigma token")
    if completed.returncode != 0:
        detail = completed.stderr.strip()
        suffix = f": {detail}" if detail else ""
        raise SigmaAuthError(f"Sigma token provider failed{suffix}")

    values = {}
    export_re = re.compile(
        r"\Aexport (SIGMA_API_TOKEN|SIGMA_TOKEN_MINTED_AT|SIGMA_AUTH_METHOD|SIGMA_BASE_URL)="
        r"([A-Za-z0-9._~+/=:-]+)\Z"
    )
    for line in completed.stdout.splitlines():
        match = export_re.fullmatch(line)
        if match:
            values[match.group(1)] = match.group(2)
    required = ["SIGMA_API_TOKEN", "SIGMA_AUTH_METHOD"]
    if values.get("SIGMA_AUTH_METHOD") != "sigma-cli":
        # Every method except the Sigma CLI (whose tokens have no known age)
        # must report when the token was minted.
        required.append("SIGMA_TOKEN_MINTED_AT")
    missing = [key for key in required if not values.get(key)]
    if missing:
        raise SigmaAuthError(f"Sigma token provider omitted {', '.join(missing)}")
    return values


def refresh_token():
    """Invoke the dual-mode provider and cache the new token.
    Concurrent callers share one completed mint or its error, never a stale token."""
    global _refresh_inflight, _refresh_flight, _token_override, _minted_at
    with _token_mutex:
        if _refresh_inflight:
            flight = _refresh_flight
            if flight["owner"] == threading.get_ident():
                raise SigmaAuthError("recursive token refresh")
            while not flight["done"]:
                flight["condition"].wait()
            if "error" in flight:
                raise flight["error"]
            return flight["token"]
        flight = {"owner": threading.get_ident(), "condition": threading.Condition(_token_mutex), "done": False}
        _refresh_flight = flight
        _refresh_inflight = True
    try:
        values = token_provider_result()
        tok = values["SIGMA_API_TOKEN"]
        minted_value = values.get("SIGMA_TOKEN_MINTED_AT")
        if not minted_value and values.get("SIGMA_AUTH_METHOD") != "sigma-cli":
            raise SigmaAuthError("Sigma token provider omitted SIGMA_TOKEN_MINTED_AT")
        minted_at = _parse_iso_epoch(minted_value) if minted_value else None
        if minted_value and minted_at is None:
            raise SigmaAuthError("Sigma token provider returned an invalid mint timestamp")
        # A base URL the provider derived (Sigma CLI profile) is validated with
        # the same host check as an explicit one, BEFORE anything is stored or
        # any request is made. An explicit SIGMA_BASE_URL is never overwritten.
        derived = values.get("SIGMA_BASE_URL")
        if derived and not os.environ.get("SIGMA_BASE_URL"):
            validate_base_url(derived)
            os.environ["SIGMA_BASE_URL"] = derived
        with _token_mutex:
            _token_override = tok
            _minted_at = minted_at
            if not minted_value:
                os.environ.pop("SIGMA_TOKEN_MINTED_AT", None)
            os.environ.update({k: v for k, v in values.items() if k != "SIGMA_BASE_URL"})
            flight["token"] = tok
        return tok
    except BaseException as error:
        # Propagate host-validation exits too, releasing all waiting callers.
        flight["error"] = error
        raise
    finally:
        with _token_mutex:
            flight["done"] = True
            _refresh_inflight = False
            flight["condition"].notify_all()


def request(method, path, body=None, content_type="application/json",
            accept="application/json", binary=False):
    base = base_url()
    _validate_once(base)
    url = f"{base}{path}"
    if method.lower() not in ("get", "post", "put", "patch", "delete"):
        raise ValueError(f"unsupported method {method}")
    attempts = 0
    while True:
        attempts += 1
        headers = {"Authorization": f"Bearer {auth_token()}", "Accept": accept}
        if body is not None:
            headers["Content-Type"] = content_type
        resp = _send(method, url, headers, body, 120)

        # Sigma returns 401 when the bearer expires. Refresh once and retry; on a
        # second 401, surface the error. Provider auth may be browser-only, so
        # the retry must not be gated on SIGMA_CLIENT_ID.
        if resp.status == 401 and attempts == 1:
            refresh_token()
            continue
        if not (200 <= resp.status < 300):
            raise SigmaError(f"{method.upper()} {path} -> {resp.status} {resp.reason}\n"
                             f"{resp.body.decode(errors='replace')}")
        if binary:
            return resp.body
        text = resp.body.decode(errors="replace")
        if accept != "application/json":
            return text
        return None if text == "" else json.loads(text)


bootstrap_credentials()
