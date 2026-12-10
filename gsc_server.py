from typing import Any, Dict, List, Optional
import asyncio
import logging
import os
import json
import sys
import shutil
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

# Fail loudly on unsupported Python. The mcp/FastMCP dependency requires 3.11+.
# On Python 3.10 or older the server dies during import, and when it is launched
# by a GUI client (e.g. Claude Desktop) that failure is silent — no tools appear
# and no log file is written, which is impossible to diagnose. See issue #19.
if sys.version_info < (3, 11):
    sys.exit(
        "mcp-gsc requires Python 3.11 or newer, but you are running "
        f"{sys.version_info.major}.{sys.version_info.minor}. "
        "Install Python 3.11+ (https://www.python.org/downloads/) and recreate "
        "your virtual environment, or use the uvx install method which manages "
        "the Python version for you."
    )

from platformdirs import user_config_dir

import google.auth
import google.auth.credentials
import google_auth_httplib2
from google.auth.transport.requests import Request
from google.oauth2 import service_account
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import build_http

# Suppress the noisy file_cache warning from google-api-python-client.
# Some MCP hosts (e.g. GitHub Copilot CLI) treat any stderr output as a
# fatal error, so this prevents false crashes.
logging.getLogger("googleapiclient.discovery_cache").setLevel(logging.ERROR)

# MCP
from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult, TextContent, ToolAnnotations

mcp = FastMCP("gsc-server")

# MCP tool annotations: clients use them to tell reads from writes. Reads change nothing in
# Search Console; the write tools are still gated by GSC_ALLOW_WRITE / GSC_ALLOW_DESTRUCTIVE.
READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True)
WRITE_ADDS = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True)
WRITE_DESTRUCTIVE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True)

def _expand_path(path: Optional[str]) -> Optional[str]:
    """Expand ``~`` and environment variables in a path, returning None for empty input.

    This lets users write ``GSC_CREDENTIALS_PATH=~/creds.json`` or
    ``GSC_CREDENTIALS_PATH=$HOME/creds.json`` without hitting silent lookup failures.
    """
    # An MCPB host leaves "${user_config.<key>}" in place when an optional field
    # has no value; that means "not set", not a file name.
    if not path or path.startswith("${user_config."):
        return None
    return os.path.expandvars(os.path.expanduser(path))


# Path to your service account JSON or user credentials JSON
# First check if GSC_CREDENTIALS_PATH environment variable is set
# Then try looking in the script directory and current working directory as fallbacks
GSC_CREDENTIALS_PATH = _expand_path(os.environ.get("GSC_CREDENTIALS_PATH"))
# Raw service account JSON, for hosts that inline file contents (e.g. OpenCode's
# {file:...}) instead of passing a path. Takes precedence over the file paths.
GSC_CREDENTIALS_JSON = os.environ.get("GSC_CREDENTIALS") or None
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
POSSIBLE_CREDENTIAL_PATHS = [
    GSC_CREDENTIALS_PATH,  # First try the environment variable if set
    os.path.join(SCRIPT_DIR, "service_account_credentials.json"),
    os.path.join(os.getcwd(), "service_account_credentials.json"),
    # Add any other potential paths here
]

# OAuth client secrets file path
OAUTH_CLIENT_SECRETS_FILE = _expand_path(os.environ.get("GSC_OAUTH_CLIENT_SECRETS_FILE"))
# Track whether the user explicitly set the env var (vs. using the SCRIPT_DIR fallback).
# Needed so get_gsc_service() can fail-fast when the explicit path is wrong, while
# leaving the fallback behavior unchanged for clone-install users.
GSC_OAUTH_CLIENT_SECRETS_FILE_EXPLICIT = OAUTH_CLIENT_SECRETS_FILE is not None
if not OAUTH_CLIENT_SECRETS_FILE:
    OAUTH_CLIENT_SECRETS_FILE = os.path.join(SCRIPT_DIR, "client_secrets.json")

# Raw OAuth client secrets JSON (alternative to the file path above).
# Lets hosts that inline file contents at config load time ({file:...} substitution)
# supply client secrets without a path. Wins when both are set.
GSC_OAUTH_CLIENT_SECRETS_JSON = os.environ.get("GSC_OAUTH_CLIENT_SECRETS") or None

# Token file path for storing OAuth tokens.
# Stored in the user config directory so it survives uvx updates (which replace SCRIPT_DIR).
# Override with GSC_CONFIG_DIR env var for Docker/power users.
_CONFIG_DIR_EXPLICIT = bool(os.environ.get("GSC_CONFIG_DIR"))
_CONFIG_DIR = os.environ.get("GSC_CONFIG_DIR") or user_config_dir("mcp-gsc")
os.makedirs(_CONFIG_DIR, mode=0o700, exist_ok=True)
TOKEN_FILE = os.path.join(_CONFIG_DIR, "token.json")
# One JSON line per attempted write (including dry runs and blocked calls).
WRITES_LOG = os.path.join(_CONFIG_DIR, "writes.log")


def _chmod_private(path: str, mode: int) -> None:
    """Best-effort permission tightening (a no-op beyond read-only on Windows)."""
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def _write_token(creds) -> None:
    """Save OAuth credentials readable by the current user only (issue #70).

    Written to a 0600 temp file and renamed over TOKEN_FILE, so the refresh token
    is never world-readable, not even briefly, and a crash cannot leave half a file.
    """
    tmp = TOKEN_FILE + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as token:
        token.write(creds.to_json())
    _chmod_private(tmp, 0o600)
    os.replace(tmp, TOKEN_FILE)


# Silently migrate token from old location (SCRIPT_DIR) on first run after upgrade.
# Existing users never need to re-authenticate.
_OLD_TOKEN = os.path.join(SCRIPT_DIR, "token.json")
if os.path.exists(_OLD_TOKEN) and not os.path.exists(TOKEN_FILE):
    shutil.move(_OLD_TOKEN, TOKEN_FILE)

# Tokens written by 0.4.x and earlier were created with the default umask (often 0644).
# A GSC_CONFIG_DIR may be a shared or mounted folder, so only our own default dir is chmodded.
if not _CONFIG_DIR_EXPLICIT:
    _chmod_private(_CONFIG_DIR, 0o700)
for _private_file in (TOKEN_FILE, WRITES_LOG):
    if os.path.exists(_private_file):
        _chmod_private(_private_file, 0o600)

# Environment variable to skip OAuth authentication
SKIP_OAUTH = os.environ.get("GSC_SKIP_OAUTH", "").lower() in ("true", "1", "yes")

# Safety flag for destructive operations (add_site, delete_site, delete_sitemap).
# Default is false — set GSC_ALLOW_DESTRUCTIVE=true to enable these tools.
ALLOW_DESTRUCTIVE = os.environ.get("GSC_ALLOW_DESTRUCTIVE", "false").lower() in ("true", "1", "yes")

# Non-destructive writes (submit_sitemap). Lets a deployment submit sitemaps without
# also enabling add_site/delete_site/delete_sitemap. GSC_ALLOW_DESTRUCTIVE implies it.
ALLOW_WRITE = ALLOW_DESTRUCTIVE or os.environ.get("GSC_ALLOW_WRITE", "false").lower() in ("true", "1", "yes")

# Data state for search analytics queries.
# "all"   → includes fresh/unconfirmed data, matches the GSC dashboard (default)
# "final" → only confirmed data, which lags 2-3 days behind the dashboard
_raw_data_state = os.environ.get("GSC_DATA_STATE", "all").lower().strip()
if _raw_data_state not in ("all", "final"):
    raise ValueError(
        f"Invalid GSC_DATA_STATE value '{_raw_data_state}'. "
        "Accepted values are 'all' (default, matches GSC dashboard) or 'final' (2-3 day lag)."
    )
DATA_STATE = _raw_data_state

# OAuth / service-account scopes.
# Read-only is the correct scope for the default tool set: GSC_ALLOW_DESTRUCTIVE
# defaults to false, so every enabled tool is a read. We only request the wider
# write scope when destructive tools are explicitly enabled. Requesting a scope
# wider than the one actually granted makes token refresh fail with invalid_scope
# (see issue #56), so keep this aligned with what the enabled tools really need.
READONLY_SCOPES = ["https://www.googleapis.com/auth/webmasters.readonly"]
WRITE_SCOPES = ["https://www.googleapis.com/auth/webmasters"]
SCOPES = WRITE_SCOPES if ALLOW_WRITE else READONLY_SCOPES

def _redact(value: str, limit: int = 120) -> str:
    """Shorten a value for error messages, so a mistyped or wrongly substituted
    credential (e.g. a whole service account JSON) is not echoed into client logs."""
    if len(value) <= limit:
        return value
    return f"{value[:limit]}... ({len(value)} chars)"


def _load_credentials_file(cred_path):
    """Load a credentials JSON file with the scopes the enabled tools need.

    Service account keys keep their usual path. Any other type that google-auth
    understands (impersonated_service_account from
    ``gcloud auth application-default login --impersonate-service-account``,
    authorized_user, external_account) is loaded with load_credentials_from_file,
    so organizations that block key creation (iam.disableServiceAccountKeyCreation)
    can still run the server as a service account without a downloadable key.
    """
    with open(cred_path) as f:
        cred_type = json.load(f).get("type")
    if cred_type == "service_account":
        return service_account.Credentials.from_service_account_file(cred_path, scopes=SCOPES)
    creds, _ = google.auth.load_credentials_from_file(cred_path, scopes=SCOPES)
    return creds


def get_gsc_service():
    """
    Returns an authorized Search Console service object.
    First tries OAuth authentication, then falls back to service account.
    """
    # Fail-fast if credential env vars are set but point to files that don't exist.
    # Without this, a typo'd or uvx-incompatible path would silently fall through to
    # SCRIPT_DIR/cwd fallbacks (which don't work under uvx) and emit a misleading
    # "file not found" error with no mention of the env var the user actually set.
    # We rely on the module-level captured values (GSC_CREDENTIALS_PATH,
    # GSC_OAUTH_CLIENT_SECRETS_FILE_EXPLICIT) rather than re-reading os.environ at
    # call time, because the env var may have been cleared by the caller after module
    # import (e.g. by test frameworks or MCP hosts that scope env vars narrowly).
    if GSC_CREDENTIALS_PATH and not GSC_CREDENTIALS_JSON and not os.path.exists(GSC_CREDENTIALS_PATH):
        raise FileNotFoundError(
            f"GSC_CREDENTIALS_PATH is set to {_redact(GSC_CREDENTIALS_PATH)!r} but the "
            f"file does not exist. "
            f"If running via uvx, this MUST be an absolute path to your service account "
            f"credentials JSON file — placing the file in your project folder is not "
            f"sufficient because uvx runs the code from an internal cache directory."
        )
    if GSC_OAUTH_CLIENT_SECRETS_FILE_EXPLICIT and not GSC_OAUTH_CLIENT_SECRETS_JSON and not os.path.exists(OAUTH_CLIENT_SECRETS_FILE):
        raise FileNotFoundError(
            f"GSC_OAUTH_CLIENT_SECRETS_FILE is set to {_redact(OAUTH_CLIENT_SECRETS_FILE)!r} "
            f"but the file does not exist. "
            f"If running via uvx, this MUST be an absolute path to your OAuth "
            f"client_secrets.json file."
        )

    # Try OAuth authentication first if not skipped
    if not SKIP_OAUTH:
        try:
            return get_gsc_service_oauth()
        except Exception as e:
            # If OAuth fails, try service account
            logging.warning("OAuth authentication failed: %s", e)
            pass
    
    # Try service account authentication
    if GSC_CREDENTIALS_JSON:
        try:
            creds = service_account.Credentials.from_service_account_info(
                json.loads(GSC_CREDENTIALS_JSON), scopes=SCOPES
            )
        except Exception as e:
            raise ValueError(
                "GSC_CREDENTIALS is set but does not contain a usable service account "
                f"JSON key: {_redact(str(e))}"
            ) from e
        return build("searchconsole", "v1", credentials=creds, cache_discovery=False)

    for cred_path in POSSIBLE_CREDENTIAL_PATHS:
        if cred_path and os.path.exists(cred_path):
            try:
                creds = _load_credentials_file(cred_path)
                return build("searchconsole", "v1", credentials=creds, cache_discovery=False)
            except Exception as e:
                continue  # Try the next path if this one fails
    
    # If we get here, none of the authentication methods worked.
    # Note: uvx users can't place files "in the script directory" because uvx runs
    # the code from ~/.cache/uv/archive-v0/<hash>/lib/python*/site-packages/ — an
    # internal cache they cannot reach. They must use env vars with absolute paths.
    raise FileNotFoundError(
        f"Authentication failed. Please either:\n"
        f"1. Set up OAuth by setting GSC_OAUTH_CLIENT_SECRETS_FILE to an absolute path, "
        f"or (for clone installs) placing a client_secrets.json file in the script "
        f"directory, then call the 'reauthenticate' tool to open a browser login window "
        f"and complete authentication, or\n"
        f"2. Set GSC_CREDENTIALS_PATH to an absolute path, or (for clone installs) "
        f"place a service account credentials file in one of these locations: "
        f"{', '.join([p for p in POSSIBLE_CREDENTIAL_PATHS[1:] if p])}\n"
        f"\n"
        f"If you installed via uvx, the 'script directory' is an internal uv cache "
        f"that you cannot access — you MUST use the environment variables with "
        f"absolute paths."
    )

def _make_oauth_flow():
    """
    Build the installed-app OAuth flow from GSC_OAUTH_CLIENT_SECRETS (inline JSON)
    or from the client secrets file. Inline JSON wins when both are set.
    """
    if GSC_OAUTH_CLIENT_SECRETS_JSON:
        try:
            return InstalledAppFlow.from_client_config(
                json.loads(GSC_OAUTH_CLIENT_SECRETS_JSON), SCOPES
            )
        except Exception as e:
            raise ValueError(
                f"GSC_OAUTH_CLIENT_SECRETS is set but does not contain usable OAuth "
                f"client secrets JSON: {e}"
            ) from e

    # Check if client secrets file exists
    if not os.path.exists(OAUTH_CLIENT_SECRETS_FILE):
        raise FileNotFoundError(
            f"OAuth client secrets file not found. Please place a client_secrets.json file in the script directory "
            f"or set the GSC_OAUTH_CLIENT_SECRETS_FILE environment variable."
        )

    return InstalledAppFlow.from_client_secrets_file(OAUTH_CLIENT_SECRETS_FILE, SCOPES)


def get_gsc_service_oauth():
    """
    Returns an authorized Search Console service object using OAuth.
    """
    creds = None
    
    # Check if token file exists
    if os.path.exists(TOKEN_FILE):
        try:
            # Load with the scopes stored in the token file (scopes=None) rather than
            # forcing SCOPES. If the token was granted webmasters.readonly, forcing the
            # wider write scope makes creds.refresh() request more than was granted and
            # Google rejects it with invalid_scope (issue #56).
            creds = Credentials.from_authorized_user_file(TOKEN_FILE)
        except Exception as e:
            # Token file is unreadable/corrupted. Don't delete the user's file — log it
            # and fall through to a new OAuth flow, which overwrites it on success.
            # Silently deleting destroys data a human may want to inspect or recover.
            logging.warning("Could not read token file %s: %s", TOKEN_FILE, e)
            creds = None
    
    # If credentials don't exist or are invalid, get new ones
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
                _write_token(creds)
            except Exception as e:
                # Refresh failed (revoked/expired refresh token, network error, or a
                # scope mismatch). Do NOT delete the token file — a transient failure
                # must not destroy a working credential (issue #56). Fall through to a
                # fresh OAuth flow, which overwrites the file on success; if that flow
                # can't run (headless / no client secrets) the original token is left
                # intact for debugging.
                logging.warning("Token refresh failed: %s", e)
                creds = None
        
        # Start new OAuth flow if we don't have valid credentials
        if not creds or not creds.valid:
            # Start OAuth flow — opens a browser window on macOS even from MCP subprocess.
            flow = _make_oauth_flow()
            creds = flow.run_local_server(port=0)
            _write_token(creds)
    
    # Build and return the service
    return build("searchconsole", "v1", credentials=creds, cache_discovery=False)


def _site_not_found_error(site_url: str) -> str:
    """Return a helpful message when a GSC property returns 404."""
    lines = [f"Property '{site_url}' not found (404). Possible causes:\n"]
    lines.append(
        "1. The site_url doesn't exactly match what is in GSC. "
        "Run list_properties to get the exact string to use."
    )
    if site_url.startswith("sc-domain:"):
        lines.append(
            "2. Domain properties require the service account to be explicitly added "
            "under GSC Settings > Users and permissions for that specific domain property. "
            "OAuth users must also have verified access to it."
        )
    else:
        lines.append(
            "2. If your property is a domain property (covers all subdomains), "
            "the correct format is 'sc-domain:example.com', not a full URL."
        )
    lines.append(
        "3. The authenticated account may not have access to this property."
    )
    return "\n".join(lines)


def _tool_error(message: str) -> CallToolResult:
    """Return a failed tool result that keeps the hand-written message.

    A plain ``return "Error: ..."`` is a successful MCP result (``isError`` false),
    so clients cannot tell a failure from data. Raising would set ``isError``, but
    FastMCP prefixes the text with ``Error executing tool <name>:``. Returning
    ``CallToolResult`` sets the flag and leaves the message unchanged.

    ``structuredContent`` matches the ``{"result": str}`` schema FastMCP builds
    from a ``-> str`` annotation, so result validation still passes.
    """
    return CallToolResult(
        content=[TextContent(type="text", text=message)],
        structuredContent={"result": message},
        isError=True,
    )


_API_ROOT = "https://searchconsole.googleapis.com/webmasters/v3"
RESUBMIT_WINDOW = timedelta(hours=24)


def _log_write(tool: str, args: Dict[str, Any], outcome: str, detail: Optional[str] = None) -> None:
    """Append one write attempt to WRITES_LOG as a JSON line. Never raises."""
    entry = {
        "time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "tool": tool,
        "args": args,
        "dry_run": outcome == "dry_run",
        "outcome": outcome,
    }
    if detail:
        entry["detail"] = detail[:500]
    try:
        fd = os.open(WRITES_LOG, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a") as f:
            f.write(json.dumps(entry) + "\n")
    except OSError:
        pass


def _last_sitemap_submit(site_url: str, sitemap_url: str) -> Optional[datetime]:
    """Time of the most recent successful submit of this sitemap in WRITES_LOG, if any."""
    try:
        with open(WRITES_LOG) as f:
            lines = deque(f, maxlen=5000)
    except OSError:
        return None
    for line in reversed(lines):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if (
            entry.get("tool") == "submit_sitemap"
            and entry.get("outcome") == "success"
            and entry.get("args", {}).get("site_url") == site_url
            and entry.get("args", {}).get("sitemap_url") == sitemap_url
        ):
            try:
                return datetime.fromisoformat(entry["time"])
            except (KeyError, ValueError):
                return None
    return None


async def _guarded_write(
    tool: str,
    args: Dict[str, Any],
    dry_run: bool,
    http_method: str,
    path: str,
    run,
    requires: str,
    blocked_message: str,
):
    """Shared dry-run, safety guard, and audit log for every tool that changes GSC.

    ``requires`` is "write" (GSC_ALLOW_WRITE or GSC_ALLOW_DESTRUCTIVE) or
    "destructive" (GSC_ALLOW_DESTRUCTIVE only). ``run`` is a zero-argument coroutine
    factory that performs the real call.
    """
    allowed = ALLOW_DESTRUCTIVE if requires == "destructive" else ALLOW_WRITE
    if dry_run:
        _log_write(tool, args, "dry_run")
        preview: Dict[str, Any] = {
            "dry_run": True,
            "tool": tool,
            "request": {"method": http_method, "url": f"{_API_ROOT}/{path}"},
            "note": "No API call was made. Call again with dry_run=false to send this request.",
        }
        if not allowed:
            flag = "GSC_ALLOW_DESTRUCTIVE=true" if requires == "destructive" else "GSC_ALLOW_WRITE=true"
            preview["note"] += f" Sending it also requires {flag}."
        return json.dumps(preview)
    if not allowed:
        _log_write(tool, args, "blocked")
        return _tool_error(blocked_message)
    result = await run()
    if isinstance(result, CallToolResult) and result.isError:
        _log_write(tool, args, "error", result.content[0].text)
    else:
        _log_write(tool, args, "success")
    return result


def _site_path(site_url: str) -> str:
    return f"sites/{quote(site_url, safe='')}"


def _sitemap_path(site_url: str, sitemap_url: str) -> str:
    return f"{_site_path(site_url)}/sitemaps/{quote(sitemap_url, safe='')}"


async def _execute(request):
    """Run a blocking googleapiclient request off the event loop.

    google-api-python-client is synchronous, so calling ``.execute()`` directly
    inside an async tool holds the event loop for the whole HTTPS round trip and
    blocks every other in-flight tool call. ``asyncio.to_thread`` hands it to a
    worker thread instead (the same mechanism the batch tools already use).

    The batch helpers (``_inspect_single_url`` / ``_check_indexing_single_url``)
    do NOT use this: they are synchronous functions already dispatched to worker
    threads, each building its own service instance.

    Tools run several of these at once against one service, and httplib2 connections
    are not thread-safe (concurrent requests on a shared one fail with SSL errors).
    Each call therefore gets its own connection, authorized with the same credentials.
    """
    credentials = getattr(getattr(request, "http", None), "credentials", None)
    if isinstance(credentials, google.auth.credentials.Credentials):
        http = google_auth_httplib2.AuthorizedHttp(credentials, http=build_http())
        return await asyncio.to_thread(request.execute, http=http)
    return await asyncio.to_thread(request.execute)


async def _query_with_total(service, site_url: str, request: dict):
    """Run a Search Analytics query and, when it has dimensions, its total.

    The total is the same request (dates, filters, search type, data state) with no
    dimensions, which is the number the Search Console dashboard shows. Returns
    ``(response, total_response)``; ``total_response`` is None for date-only
    queries, whose rows already add up to the total. Both calls run concurrently.
    """
    if all(d == "date" for d in request.get("dimensions", [])):
        return await _execute(service.searchanalytics().query(siteUrl=site_url, body=request)), None
    total_body = {k: v for k, v in request.items() if k not in ("dimensions", "rowLimit", "startRow")}
    return await asyncio.gather(
        _execute(service.searchanalytics().query(siteUrl=site_url, body=request)),
        _execute(service.searchanalytics().query(siteUrl=site_url, body=total_body)),
    )


def _coverage(rows: List[Dict[str, Any]], total_response: Optional[dict], dimensions: List[str]) -> Optional[Dict[str, Any]]:
    """Share of the true total that the returned rows carry.

    Google drops anonymized queries and caps rows, so summing rows undercounts,
    sometimes by most of the traffic. Agents should quote ``total_clicks`` and
    ``total_impressions`` as totals, never a sum of rows.
    """
    if total_response is None:
        return None
    total = (total_response.get("rows") or [{}])[0]
    total_clicks = total.get("clicks", 0)
    total_impressions = total.get("impressions", 0)
    row_clicks = sum(r.get("clicks", 0) for r in rows)
    row_impressions = sum(r.get("impressions", 0) for r in rows)
    note = (
        "Share of the total (same dates and filters) carried by the returned rows. "
        "Quote total_clicks/total_impressions as totals, not a sum of rows."
    )
    if "page" in dimensions:
        note += " impressions_share can exceed 1 when grouping by page, because impressions are then counted per page."
    return {
        "rows_clicks": row_clicks,
        "total_clicks": total_clicks,
        "clicks_share": round(row_clicks / total_clicks, 4) if total_clicks else None,
        "rows_impressions": row_impressions,
        "total_impressions": total_impressions,
        "impressions_share": round(row_impressions / total_impressions, 4) if total_impressions else None,
        "note": note,
    }


FRESHNESS_TTL_SECONDS = 600
_settled_cache: Dict[str, tuple] = {}


async def _settled_through(service, site_url: str) -> Optional[str]:
    """Last day (YYYY-MM-DD) Google has finished processing for this property.

    Google only fills ``metadata.firstIncompleteDate`` for date-grouped queries with
    ``dataState: all`` whose range reaches incomplete days, so this asks about the last
    10 days by date. If the field is missing, the latest date that ``dataState: final``
    returns is used instead. Cached per property; None if it cannot be determined.
    """
    cached = _settled_cache.get(site_url)
    if cached and time.monotonic() - cached[0] < FRESHNESS_TTL_SECONDS:
        return cached[1]
    today = datetime.now().date()
    body = {
        "startDate": (today - timedelta(days=10)).strftime("%Y-%m-%d"),
        "endDate": today.strftime("%Y-%m-%d"),
        "dimensions": ["date"],
        "rowLimit": 20,
        "dataState": "all",
    }
    settled = None
    try:
        response = await _execute(service.searchanalytics().query(siteUrl=site_url, body=body))
        first_incomplete = (response.get("metadata") or {}).get("firstIncompleteDate")
        if first_incomplete:
            settled = (datetime.strptime(first_incomplete, "%Y-%m-%d").date() - timedelta(days=1)).isoformat()
        else:
            final = await _execute(
                service.searchanalytics().query(siteUrl=site_url, body={**body, "dataState": "final"})
            )
            dates = []
            for row in final.get("rows") or []:
                try:
                    dates.append(datetime.strptime(row["keys"][0], "%Y-%m-%d").date())
                except (KeyError, IndexError, TypeError, ValueError):
                    continue
            settled = max(dates).isoformat() if dates else None
    except Exception:
        return None
    _settled_cache[site_url] = (time.monotonic(), settled)
    return settled


def _freshness(settled_through: Optional[str], data_state: str, end_date: str) -> Dict[str, Any]:
    """How much of a result window is still being processed by Google.

    With ``dataState: all`` (the default, matching the dashboard), days after
    ``settled_through`` are partial and their numbers will still rise.
    """
    if settled_through is None:
        unsettled = None
    else:
        unsettled = data_state == "all" and end_date > settled_through
    return {
        "data_state": data_state,
        "settled_through": settled_through,
        "window_includes_unsettled_days": unsettled,
    }


def _round_position(row: Dict[str, Any]) -> Optional[float]:
    """Average position rounded to 1 decimal, or None when Google returns none.

    AI performance (scope generativeAi), Discover and Google News rows have no
    position. Reporting 0 there would read as a perfect ranking.
    """
    position = row.get("position")
    return round(position, 1) if position is not None else None


def _norm_key(value: str) -> str:
    return value.lower().replace("_", "").replace("-", "").replace(" ", "")


# Search Analytics `type` values. Keys are normalised user input (_norm_key).
_SEARCH_TYPES = {
    "web": "web",
    "image": "image",
    "video": "video",
    "news": "news",
    "discover": "discover",
    "googlenews": "googleNews",
    "webmultimodal": "webMultimodal",
}
SEARCH_TYPE_OPTIONS = "WEB, IMAGE, VIDEO, NEWS, DISCOVER, GOOGLE_NEWS, WEB_MULTIMODAL"


def _resolve_search_type(value: Optional[str]) -> Optional[str]:
    """API ``type`` for a search type name (case, ``_``, ``-`` and spaces ignored), or None if unknown."""
    return _SEARCH_TYPES.get(_norm_key(value or "web"))


def _search_type_error(value: str) -> CallToolResult:
    return _tool_error(f"Unknown search_type '{value}'. Use one of: {SEARCH_TYPE_OPTIONS}.")


_SCOPES = {"overall": "overall", "generativeai": "generativeAi", "ai": "generativeAi"}


def _resolve_scope(value: Optional[str]) -> Optional[str]:
    """API ``scope`` for "overall" or "generative_ai" (also "generativeAi", "ai"), or None if unknown."""
    return _SCOPES.get(_norm_key(value or "overall"))


AI_DATA_START = "2026-05-18"  # first day of generative AI performance data
_AI_SEARCH_TYPES = ("web", "webMultimodal", "discover")
_AI_DIMENSIONS = ("page", "country", "device", "date")
_AI_FILTER_DIMENSIONS = ("page", "country", "device")
AI_NO_POSITION_NOTE = (
    "Google reports AI performance without average position and without queries, "
    "so there is no position or query data for AI features."
)


def _validate_ai_scope(api_type: str, dimensions: List[str], filters: List[Dict[str, Any]]) -> Optional[str]:
    """Error message for a request the generativeAi scope rejects, or None if it is valid."""
    if api_type not in _AI_SEARCH_TYPES:
        return (
            f"AI performance is only available for search types WEB, WEB_MULTIMODAL and DISCOVER, "
            f"not {api_type}."
        )
    bad_dimensions = [d for d in dimensions if d not in _AI_DIMENSIONS]
    if bad_dimensions:
        return (
            f"AI performance cannot be grouped by {', '.join(bad_dimensions)}. Google reports it by "
            f"page, country, device and date only (no queries), e.g. dimensions='page'."
        )
    bad_filters = sorted({str(f.get("dimension")) for f in filters if f.get("dimension") not in _AI_FILTER_DIMENSIONS})
    if bad_filters:
        return (
            f"AI performance cannot be filtered by {', '.join(bad_filters)}. "
            f"Filter by page, country or device instead."
        )
    return None


def _ai_date_note(start_date: str) -> Optional[str]:
    """Note for a window that starts before AI performance data exists."""
    if start_date < AI_DATA_START:
        return (
            f"AI performance data starts on {AI_DATA_START}. Days before that have no AI data, "
            f"so AI numbers here only cover {AI_DATA_START} onward."
        )
    return None


_DEVICES = ("DESKTOP", "MOBILE", "TABLET")


def _filter_group(
    filters: List[Dict[str, Any]], countries: Optional[str], devices: Optional[str]
) -> tuple:
    """One ``dimensionFilterGroups`` entry: AND ``filters`` plus OR lists of countries and devices.

    Returns ``(group or None, error or None)``. Google rejects a dimension that appears
    in both ``filters`` and ``filterLists``.
    """
    country_list = [c.strip().lower() for c in (countries or "").split(",") if c.strip()]
    device_list = [d.strip().upper() for d in (devices or "").split(",") if d.strip()]
    bad_countries = [c for c in country_list if len(c) != 3 or not c.isalpha()]
    if bad_countries:
        return None, (
            f"Invalid country code {', '.join(bad_countries)}. Countries use 3-letter ISO 3166-1 "
            f"alpha-3 codes, e.g. usa, gbr, can."
        )
    bad_devices = [d for d in device_list if d not in _DEVICES]
    if bad_devices:
        return None, f"Invalid device {', '.join(bad_devices)}. Use DESKTOP, MOBILE or TABLET."
    filter_lists = []
    if country_list:
        filter_lists.append({"dimension": "country", "expressions": country_list})
    if device_list:
        filter_lists.append({"dimension": "device", "expressions": device_list})
    clash = sorted({fl["dimension"] for fl in filter_lists} & {f.get("dimension") for f in filters})
    if clash:
        names = {"country": "countries", "device": "devices"}
        return None, (
            f"{' and '.join(clash)} is set both in a filter and in "
            f"{' and '.join(names[c] for c in clash)}. Use one or the other."
        )
    group: Dict[str, Any] = {}
    if filters:
        group["filters"] = filters
    if filter_lists:
        group["filterLists"] = filter_lists
    return (group or None), None


PLATFORM_PREFIX = "sc-creator-profile:"
_PLATFORM_NAMES = {"youtube": "YouTube", "instagram": "Instagram", "tiktok": "TikTok", "x": "X", "twitter": "X"}


def _is_platform_property(site_url: Optional[str]) -> bool:
    """True for a platform property (a YouTube, Instagram, TikTok or X profile)."""
    return (site_url or "").startswith(PLATFORM_PREFIX)


def _property_info(entry: Dict[str, Any]) -> Dict[str, Any]:
    """Property type, plus platform, handle and a readable name for platform properties.

    Uses the ``platformProperty`` object from sites.list / sites.get. The URL is not a
    reliable source: X profiles use twitter.com and YouTube uses a channel ID.
    """
    site_url = entry.get("siteUrl", "")
    platform_property = entry.get("platformProperty")
    if not platform_property and not _is_platform_property(site_url):
        return {"property_type": "domain" if site_url.startswith("sc-domain:") else "url_prefix"}
    platform_property = platform_property or {}
    raw_platform = platform_property.get("platform") or ""
    platform = _PLATFORM_NAMES.get(raw_platform.lower(), raw_platform or None)
    handle = platform_property.get("handle")
    label = f"@{handle}" if handle else site_url[len(PLATFORM_PREFIX):]
    return {
        "property_type": "platform",
        "platform": platform,
        "handle": handle,
        "display_name": f"{platform or 'Platform'} {label}",
    }


def _platform_guard(site_url: str, feature: str) -> Optional[CallToolResult]:
    """Tool error for a feature the API does not offer on platform properties, else None."""
    if not _is_platform_property(site_url):
        return None
    return _tool_error(
        f"Not available for platform properties (YouTube, Instagram, TikTok, X): {feature}. "
        f"{site_url} is a platform property. Search and AI performance work: use "
        f"get_search_analytics, get_performance_overview, get_advanced_search_analytics or "
        f"get_ai_performance."
    )


@mcp.tool(annotations=READ_ONLY)
async def get_capabilities() -> str:
    """
    Get a full list of all available tools, current auth status, and how to get started.
    ALWAYS call this first when asked what tools are available, what this server can do,
    or how to get started. Returns all tool names grouped by category in a single call —
    faster than searching individually. Also shows if authentication is needed.
    """
    # Check auth status
    try:
        get_gsc_service()
        auth_status = "✅ Authenticated — ready to use all tools."
    except Exception as e:
        auth_status = f"❌ Not authenticated — call the 'reauthenticate' tool first to open a browser login window.\nDetails: {e}"

    return f"""Google Search Console MCP Server

AUTH STATUS:
{auth_status}

GETTING STARTED:
1. If not authenticated, call the 'reauthenticate' tool to complete OAuth login.
2. Call 'list_properties' to see all your GSC sites and get the exact site_url for other tools.
3. Use any tool below with the site_url from step 2.

AVAILABLE TOOLS:

Authentication:
  - reauthenticate: Open browser OAuth login window. Call this if you see auth errors.

Properties:
  - list_properties: List all GSC properties you have access to (start here). Includes
    platform properties (YouTube, Instagram, TikTok, X profiles, "sc-creator-profile:..."),
    which support search and AI performance but not sitemaps or URL inspection.
  - get_site_details: Get verification and ownership details for a site

Analytics & Reporting:
  - get_search_analytics: Top queries and pages with clicks, impressions, CTR, position
  - get_performance_overview: Summary of site performance for a time period
  - get_ai_performance: Performance in AI Overviews, AI Mode and Discover AI features vs overall, by page, country, device or date
  - compare_search_periods: Compare performance between two time periods (also AI performance with scope=generative_ai)
  - get_search_by_page_query: Search terms driving traffic to a specific page
  - get_advanced_search_analytics: Advanced filtering by country, device, query, page; search types incl. WEB_MULTIMODAL; scope=generative_ai for AI features
  - diagnose_traffic_drop: One-call drop diagnosis: totals change, step-down day, losing pages/queries, index check

URL Inspection & Indexing:
  - inspect_url_enhanced: Detailed crawl/index status for a specific URL
  - batch_url_inspection: Inspect up to 10 URLs at once
  - check_indexing_issues: Check multiple URLs for indexing problems

Sitemaps:
  - get_sitemaps: List all sitemaps for a site
  - list_sitemaps_enhanced: Detailed sitemap info including errors and warnings
  - manage_sitemaps: Submit or delete sitemaps (submit requires GSC_ALLOW_WRITE=true; delete requires GSC_ALLOW_DESTRUCTIVE=true; dry_run works without either)

Destructive (disabled by default, set GSC_ALLOW_DESTRUCTIVE=true to enable):
  - add_site: Add a new property to GSC
  - delete_site: Remove a property from GSC
"""


@mcp.tool(annotations=READ_ONLY)
async def list_properties() -> str:
    """
    List all Google Search Console (GSC) properties and sites the user has access to.
    Use this to see all verified sites, domain properties, URL-prefix properties and
    platform properties (YouTube, Instagram, TikTok and X profiles) in the connected
    Google Search Console account. Always call this first to get the exact site_url
    needed for other tools.

    Each property has a property_type: domain, url_prefix or platform. Platform
    properties also carry platform, handle and display_name (e.g. "YouTube @name");
    their site_url starts with "sc-creator-profile:". They support search and AI
    performance, but not sitemaps or URL inspection.
    """
    try:
        service = get_gsc_service()
        site_list = await _execute(service.sites().list())
        sites = site_list.get("siteEntry", [])

        if not sites:
            return "No Search Console properties found."

        return json.dumps({
            "count": len(sites),
            "properties": [
                {
                    "site_url": site.get("siteUrl", "Unknown"),
                    "permission_level": site.get("permissionLevel", "Unknown"),
                    **_property_info(site),
                }
                for site in sites
            ],
        })
    except FileNotFoundError as e:
        return _tool_error(f"Error: {str(e)}")
    except Exception as e:
        return _tool_error(f"Error retrieving properties: {str(e)}")

@mcp.tool(annotations=WRITE_ADDS)
async def add_site(site_url: str, dry_run: bool = False) -> str:
    """
    Add a site to your Search Console properties.
    
    Args:
        site_url: The URL of the site to add (must be exact match e.g. https://example.com, or https://www.example.com, or https://subdomain.example.com/path/, for domain properties use format: sc-domain:example.com)
        dry_run: Return the exact request without sending it. Call with dry_run=true first and
                 confirm with the user before sending.
    """
    guard = _platform_guard(site_url, "adding properties through the API")
    if guard:
        return guard
    return await _guarded_write(
        "add_site", {"site_url": site_url}, dry_run, "PUT", _site_path(site_url),
        lambda: _add_site(site_url),
        requires="destructive",
        blocked_message=(
            "Safety: add_site is a destructive operation that modifies your GSC account. "
            "Set GSC_ALLOW_DESTRUCTIVE=true in your environment to enable add/delete tools."
        ),
    )


async def _add_site(site_url: str):
    try:
        service = get_gsc_service()
        
        # Add the site
        response = await _execute(service.sites().add(siteUrl=site_url))
        
        # Format the response
        result_lines = [f"Site {site_url} has been added to Search Console."]
        
        # Add permission level if available
        if "permissionLevel" in response:
            result_lines.append(f"Permission level: {response['permissionLevel']}")
        
        return "\n".join(result_lines)
    except HttpError as e:
        error_content = json.loads(e.content.decode('utf-8'))
        error_details = error_content.get('error', {})
        error_code = e.resp.status
        error_message = error_details.get('message', str(e))
        error_reason = error_details.get('errors', [{}])[0].get('reason', '')
        
        if error_code == 409:
            return f"Site {site_url} is already added to Search Console."
        elif error_code == 403:
            if error_reason == 'forbidden':
                return _tool_error(f"Error: You don't have permission to add this site. Please verify ownership first.")
            elif error_reason == 'quotaExceeded':
                return _tool_error(f"Error: API quota exceeded. Please try again later.")
            else:
                return _tool_error(f"Error: Permission denied. {error_message}")
        elif error_code == 400:
            if error_reason == 'invalidParameter':
                return _tool_error(f"Error: Invalid site URL format. Please check the URL format and try again.")
            else:
                return _tool_error(f"Error: Bad request. {error_message}")
        elif error_code == 401:
            return _tool_error(f"Error: Unauthorized. Please check your credentials.")
        elif error_code == 429:
            return _tool_error(f"Error: Too many requests. Please try again later.")
        elif error_code == 500:
            return _tool_error(f"Error: Internal server error from Google Search Console API. Please try again later.")
        elif error_code == 503:
            return _tool_error(f"Error: Service unavailable. Google Search Console API is currently down. Please try again later.")
        else:
            return _tool_error(f"Error adding site (HTTP {error_code}): {error_message}")
    except Exception as e:
        return _tool_error(f"Error adding site: {str(e)}")

@mcp.tool(annotations=WRITE_DESTRUCTIVE)
async def delete_site(site_url: str, dry_run: bool = False) -> str:
    """
    Remove a site from your Search Console properties.
    
    Args:
        site_url: The URL of the site to remove (must be exact match e.g. https://example.com, or https://www.example.com, or https://subdomain.example.com/path/, for domain properties use format: sc-domain:example.com)
        dry_run: Return the exact request without sending it. Call with dry_run=true first and
                 confirm with the user before sending.
    """
    guard = _platform_guard(site_url, "removing properties through the API")
    if guard:
        return guard
    return await _guarded_write(
        "delete_site", {"site_url": site_url}, dry_run, "DELETE", _site_path(site_url),
        lambda: _delete_site(site_url),
        requires="destructive",
        blocked_message=(
            "Safety: delete_site permanently removes a property from your GSC account. "
            "Set GSC_ALLOW_DESTRUCTIVE=true in your environment to enable add/delete tools."
        ),
    )


async def _delete_site(site_url: str):
    try:
        service = get_gsc_service()
        
        # Delete the site
        await _execute(service.sites().delete(siteUrl=site_url))
        
        return f"Site {site_url} has been removed from Search Console."
    except HttpError as e:
        error_content = json.loads(e.content.decode('utf-8'))
        error_details = error_content.get('error', {})
        error_code = e.resp.status
        error_message = error_details.get('message', str(e))
        error_reason = error_details.get('errors', [{}])[0].get('reason', '')
        
        if error_code == 404:
            return _tool_error(f"Site {site_url} was not found in Search Console.")
        elif error_code == 403:
            if error_reason == 'forbidden':
                return _tool_error(f"Error: You don't have permission to remove this site.")
            elif error_reason == 'quotaExceeded':
                return _tool_error(f"Error: API quota exceeded. Please try again later.")
            else:
                return _tool_error(f"Error: Permission denied. {error_message}")
        elif error_code == 400:
            if error_reason == 'invalidParameter':
                return _tool_error(f"Error: Invalid site URL format. Please check the URL format and try again.")
            else:
                return _tool_error(f"Error: Bad request. {error_message}")
        elif error_code == 401:
            return _tool_error(f"Error: Unauthorized. Please check your credentials.")
        elif error_code == 429:
            return _tool_error(f"Error: Too many requests. Please try again later.")
        elif error_code == 500:
            return _tool_error(f"Error: Internal server error from Google Search Console API. Please try again later.")
        elif error_code == 503:
            return _tool_error(f"Error: Service unavailable. Google Search Console API is currently down. Please try again later.")
        else:
            return _tool_error(f"Error removing site (HTTP {error_code}): {error_message}")
    except Exception as e:
        return _tool_error(f"Error removing site: {str(e)}")

@mcp.tool(annotations=READ_ONLY)
async def get_search_analytics(site_url: str, days: int = 28, dimensions: str = "query", row_limit: int = 20) -> str:
    """
    Get search analytics data for a specific property.
    
    Args:
        site_url: Exact GSC property URL from list_properties (e.g. "https://example.com/",
                  "sc-domain:example.com", or a platform property such as
                  "sc-creator-profile:youtube.com/channel/..."). Domain properties cover all subdomains — use the
                  domain property as site_url and filter by page to analyze a specific subdomain.
        days: Number of days to look back (default: 28)
        dimensions: Dimensions to group by (default: query). Options: query, page, device, country, date
                   You can provide multiple dimensions separated by comma (e.g., "query,page")
        row_limit: Number of rows to return (default: 20, max: 500). Use 5-20 for quick overviews,
                   50-200 for deeper analysis, up to 500 for comprehensive reports. For bulk exports
                   beyond 500 rows, use get_advanced_search_analytics which supports pagination.
    """
    try:
        service = get_gsc_service()
        
        # Calculate date range
        end_date = datetime.now().date()
        start_date = end_date - timedelta(days=days)
        
        # Parse dimensions
        dimension_list = [d.strip() for d in dimensions.split(",")]
        
        # Build request
        request = {
            "startDate": start_date.strftime("%Y-%m-%d"),
            "endDate": end_date.strftime("%Y-%m-%d"),
            "dimensions": dimension_list,
            "rowLimit": min(max(1, row_limit), 500),
            "dataState": DATA_STATE
        }
        
        (response, total_response), settled = await asyncio.gather(
            _query_with_total(service, site_url, request),
            _settled_through(service, site_url),
        )
        
        if not response.get("rows"):
            return f"No search analytics data found for {site_url} in the last {days} days."

        rows = []
        for row in response.get("rows", []):
            entry = {}
            for i, dim in enumerate(dimension_list):
                entry[dim] = row.get("keys", [])[i] if i < len(row.get("keys", [])) else None
            entry["clicks"] = row.get("clicks", 0)
            entry["impressions"] = row.get("impressions", 0)
            entry["ctr"] = round(row.get("ctr", 0), 4)
            entry["position"] = _round_position(row)
            rows.append(entry)

        result = {
            "site_url": site_url,
            "date_range": {
                "start": start_date.strftime("%Y-%m-%d"),
                "end": end_date.strftime("%Y-%m-%d"),
                "days": days,
            },
            "dimensions": dimension_list,
            "row_count": len(rows),
            "freshness": _freshness(settled, DATA_STATE, request["endDate"]),
        }
        coverage = _coverage(response["rows"], total_response, dimension_list)
        if coverage:
            result["coverage"] = coverage
        result["rows"] = rows
        return json.dumps(result)
    except Exception as e:
        if "404" in str(e):
            return _tool_error(_site_not_found_error(site_url))
        return _tool_error(f"Error retrieving search analytics: {str(e)}")

@mcp.tool(annotations=READ_ONLY)
async def get_site_details(site_url: str) -> str:
    """
    Get detailed information about a specific Search Console property.
    For platform properties it also returns platform, handle and display_name.
    
    Args:
        site_url: Exact GSC property URL from list_properties (e.g. "https://example.com/",
                  "sc-domain:example.com", or a platform property such as
                  "sc-creator-profile:youtube.com/channel/..."). Domain properties cover all subdomains — use the
                  domain property as site_url and filter by page to analyze a specific subdomain.
    """
    try:
        service = get_gsc_service()
        
        # Get site details
        site_info = await _execute(service.sites().get(siteUrl=site_url))
        
        result = {
            "site_url": site_url,
            "permission_level": site_info.get("permissionLevel", "Unknown"),
            **_property_info({"siteUrl": site_url, **site_info}),
        }

        if "siteVerificationInfo" in site_info:
            verify_info = site_info["siteVerificationInfo"]
            result["verification"] = {
                "state": verify_info.get("verificationState", "Unknown"),
                "verified_user": verify_info.get("verifiedUser"),
                "method": verify_info.get("verificationMethod"),
            }

        if "ownershipInfo" in site_info:
            owner_info = site_info["ownershipInfo"]
            result["ownership"] = {
                "owner": owner_info.get("owner", "Unknown"),
                "verification_method": owner_info.get("verificationMethod"),
            }

        return json.dumps(result)
    except Exception as e:
        return _tool_error(f"Error retrieving site details: {str(e)}")

@mcp.tool(annotations=READ_ONLY)
async def get_sitemaps(site_url: str) -> str:
    """
    List all sitemaps for a specific Search Console property.
    
    Args:
        site_url: Exact GSC property URL from list_properties (e.g. "https://example.com/" or
                  "sc-domain:example.com"). Domain properties cover all subdomains — use the
                  domain property as site_url and filter by page to analyze a specific subdomain.
    """
    guard = _platform_guard(site_url, "sitemaps")
    if guard:
        return guard
    try:
        service = get_gsc_service()
        
        # Get sitemaps list
        sitemaps = await _execute(service.sitemaps().list(siteUrl=site_url))
        
        if not sitemaps.get("sitemap"):
            return f"No sitemaps found for {site_url}."

        sitemap_list = []
        for sitemap in sitemaps.get("sitemap", []):
            last_downloaded = sitemap.get("lastDownloaded")
            if last_downloaded:
                try:
                    dt = datetime.fromisoformat(last_downloaded.replace("Z", "+00:00"))
                    last_downloaded = dt.strftime("%Y-%m-%d %H:%M")
                except Exception:
                    pass

            errors = int(sitemap.get("errors", 0))
            warnings = int(sitemap.get("warnings", 0))

            status = "Valid"
            if errors > 0:
                status = "Has errors"
            elif warnings > 0:
                status = "Has warnings"

            # The API stopped reporting an indexed count per sitemap; "submitted"
            # is the number of URLs listed in the sitemap, not how many are indexed.
            submitted_urls = None
            if "contents" in sitemap:
                for content in sitemap["contents"]:
                    if content.get("type") == "web":
                        submitted_urls = content.get("submitted")
                        break

            sitemap_list.append({
                "path": sitemap.get("path", "Unknown"),
                "last_downloaded": last_downloaded,
                "status": status,
                "submitted_urls": submitted_urls,
                "errors": errors,
                "warnings": warnings,
            })

        return json.dumps({
            "site_url": site_url,
            "count": len(sitemap_list),
            "sitemaps": sitemap_list,
        })
    except Exception as e:
        if "404" in str(e):
            return _tool_error(_site_not_found_error(site_url))
        return _tool_error(f"Error retrieving sitemaps: {str(e)}")

def _rich_results_summary(inspection: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Shape the richResultsResult of a URL inspection into a reportable summary.

    Shared by inspect_url_enhanced and batch_url_inspection so both tools report the
    same thing for the same page.

    Issues are nested under detectedItems[].items[].issues[] and the message key is
    "issueMessage". Reading a top-level "richResultsIssues" key -- which the API never
    returns -- made this list always empty, hiding every rich-result problem.
    """
    if "richResultsResult" not in inspection:
        return None

    rich = inspection["richResultsResult"]
    return {
        "verdict": rich.get("verdict", "UNKNOWN"),
        "detected_types": [
            item.get("richResultType", "Unknown")
            for item in rich.get("detectedItems", [])
        ],
        "issues": [
            {
                "type": detected.get("richResultType", "Unknown"),
                "item": item.get("name"),
                "severity": issue.get("severity"),
                "message": issue.get("issueMessage"),
            }
            for detected in rich.get("detectedItems", [])
            for item in detected.get("items", [])
            for issue in item.get("issues", [])
        ],
    }

@mcp.tool(annotations=READ_ONLY)
async def inspect_url_enhanced(site_url: str, page_url: str) -> str:
    """
    Enhanced URL inspection to check indexing status and rich results in Google.
    
    Args:
        site_url: Exact GSC property URL from list_properties (e.g. "https://example.com/" or
                  "sc-domain:example.com"). Domain properties cover all subdomains — use the
                  domain property as site_url and filter by page to analyze a specific subdomain.
        page_url: The specific URL to inspect
    """
    guard = _platform_guard(site_url, "URL inspection")
    if guard:
        return guard
    try:
        service = get_gsc_service()
        
        # Build request
        request = {
            "inspectionUrl": page_url,
            "siteUrl": site_url
        }
        
        # Execute request
        response = await _execute(service.urlInspection().index().inspect(body=request))
        
        if not response or "inspectionResult" not in response:
            return f"No inspection data found for {page_url}."

        inspection = response["inspectionResult"]
        index_status = inspection.get("indexStatusResult", {})

        last_crawled = None
        if "lastCrawlTime" in index_status:
            try:
                crawl_time = datetime.fromisoformat(index_status["lastCrawlTime"].replace("Z", "+00:00"))
                last_crawled = crawl_time.strftime("%Y-%m-%d %H:%M")
            except Exception:
                last_crawled = index_status["lastCrawlTime"]

        rich_results = _rich_results_summary(inspection)

        return json.dumps({
            "page_url": page_url,
            "site_url": site_url,
            "inspection_result_link": inspection.get("inspectionResultLink"),
            "verdict": index_status.get("verdict", "UNKNOWN"),
            "coverage_state": index_status.get("coverageState"),
            "last_crawled": last_crawled,
            "page_fetch_state": index_status.get("pageFetchState"),
            "robots_txt_state": index_status.get("robotsTxtState"),
            "indexing_state": index_status.get("indexingState"),
            "google_canonical": index_status.get("googleCanonical"),
            "user_canonical": index_status.get("userCanonical"),
            "crawled_as": index_status.get("crawledAs"),
            "referring_urls": index_status.get("referringUrls", [])[:5],
            "rich_results": rich_results,
        })
    except Exception as e:
        if "404" in str(e):
            return _tool_error(_site_not_found_error(site_url))
        return _tool_error(f"Error inspecting URL: {str(e)}")

# Max URLs inspected concurrently in batch_url_inspection. The URL Inspection API
# allows 600 queries/minute per site, so 10 in-flight is comfortably within limits.
_BATCH_INSPECTION_CONCURRENCY = 10


def _inspect_single_url(site_url: str, page_url: str) -> Dict[str, Any]:
    """Inspect one URL and shape the result into a row.

    Builds its own Search Console service so it is safe to run in a worker thread —
    google-api-python-client's underlying http transport is not thread-safe to share
    across threads. Never raises: failures are returned as an ``error`` row so one bad
    URL doesn't sink the whole batch.
    """
    try:
        service = get_gsc_service()
        request = {"inspectionUrl": page_url, "siteUrl": site_url}
        response = service.urlInspection().index().inspect(body=request).execute()

        if not response or "inspectionResult" not in response:
            return {"url": page_url, "error": "No inspection data found"}

        inspection = response["inspectionResult"]
        index_status = inspection.get("indexStatusResult", {})

        verdict = index_status.get("verdict", "UNKNOWN")
        coverage = index_status.get("coverageState", "Unknown")
        last_crawl = "Never"

        if "lastCrawlTime" in index_status:
            try:
                crawl_time = datetime.fromisoformat(index_status["lastCrawlTime"].replace('Z', '+00:00'))
                last_crawl = crawl_time.strftime('%Y-%m-%d')
            except Exception:
                last_crawl = index_status["lastCrawlTime"]

        # Rich results, in the same shape inspect_url_enhanced reports.
        return {
            "url": page_url,
            "index_verdict": verdict,
            "coverage_state": coverage,
            "last_crawled": last_crawl,
            "rich_results": _rich_results_summary(inspection),
        }
    except Exception as e:
        return {"url": page_url, "error": str(e)}


@mcp.tool(annotations=READ_ONLY)
async def batch_url_inspection(site_url: str, urls: str) -> str:
    """
    Inspect multiple URLs in batch (within API limits).

    URLs are inspected concurrently, so a full batch stays well under the MCP
    client's request timeout even on slower sc-domain:* properties.

    Args:
        site_url: Exact GSC property URL from list_properties (e.g. "https://example.com/" or
                  "sc-domain:example.com"). Domain properties cover all subdomains — use the
                  domain property as site_url and filter by page to analyze a specific subdomain.
        urls: List of URLs to inspect, one per line
    """
    guard = _platform_guard(site_url, "URL inspection")
    if guard:
        return guard
    try:
        # Validate auth once up front. This also refreshes the OAuth token a single
        # time so the concurrent workers below reuse it without racing on token.json.
        get_gsc_service()

        # Parse URLs
        url_list = [url.strip() for url in urls.split('\n') if url.strip()]

        if not url_list:
            return _tool_error("No URLs provided for inspection.")

        if len(url_list) > 10:
            return _tool_error(f"Too many URLs provided ({len(url_list)}). Please limit to 10 URLs per batch to avoid API quota issues.")

        # Inspect concurrently. The URL Inspection API is slow (especially on
        # sc-domain:* properties); running 10 URLs sequentially blew past the MCP
        # client's default 60s timeout (#31). google-api-python-client is blocking,
        # so each call runs in a worker thread with its own service instance.
        semaphore = asyncio.Semaphore(_BATCH_INSPECTION_CONCURRENCY)

        async def _run(page_url: str) -> Dict[str, Any]:
            async with semaphore:
                return await asyncio.to_thread(_inspect_single_url, site_url, page_url)

        # asyncio.gather preserves the order of url_list.
        results = await asyncio.gather(*[_run(u) for u in url_list])

        return json.dumps({
            "site_url": site_url,
            "count": len(results),
            "results": list(results),
        })

    except Exception as e:
        return _tool_error(f"Error performing batch inspection: {str(e)}")

def _check_indexing_single_url(site_url: str, page_url: str) -> Dict[str, Optional[str]]:
    """Inspect one URL and classify it into indexing-issue buckets.

    Builds its own service so it is safe to run in a worker thread. Never raises:
    failures are recorded under ``inspection_failed``, since a URL that could not be
    inspected is not known to be unindexed. Returns one string (or None) per
    category so the caller can aggregate results in input order.
    """
    result: Dict[str, Optional[str]] = {
        "inspection_failed": None,
        "not_indexed": None,
        "canonical_issues": None,
        "robots_blocked": None,
        "fetch_issues": None,
        "indexed": None,
    }
    try:
        service = get_gsc_service()
        request = {"inspectionUrl": page_url, "siteUrl": site_url}
        response = service.urlInspection().index().inspect(body=request).execute()

        if not response or "inspectionResult" not in response:
            result["inspection_failed"] = f"{page_url} - No inspection data found"
            return result

        inspection = response["inspectionResult"]
        index_status = inspection.get("indexStatusResult", {})

        verdict = index_status.get("verdict", "UNKNOWN")
        coverage = index_status.get("coverageState", "Unknown")

        if verdict != "PASS" or "not indexed" in coverage.lower() or "excluded" in coverage.lower():
            result["not_indexed"] = f"{page_url} - {coverage}"
        else:
            result["indexed"] = page_url

        google_canonical = index_status.get("googleCanonical", "")
        user_canonical = index_status.get("userCanonical", "")
        if google_canonical and user_canonical and google_canonical != user_canonical:
            result["canonical_issues"] = (
                f"{page_url} - Google chose: {google_canonical} instead of user-declared: {user_canonical}"
            )

        robots_state = index_status.get("robotsTxtState", "")
        if robots_state == "BLOCKED":
            result["robots_blocked"] = page_url

        fetch_state = index_status.get("pageFetchState", "")
        if fetch_state != "SUCCESSFUL":
            result["fetch_issues"] = f"{page_url} - {fetch_state}"
    except Exception as e:
        result["inspection_failed"] = f"{page_url} - Error: {str(e)}"
    return result


@mcp.tool(annotations=READ_ONLY)
async def check_indexing_issues(site_url: str, urls: str) -> str:
    """
    Check for specific indexing issues across multiple URLs.
    
    Args:
        site_url: Exact GSC property URL from list_properties (e.g. "https://example.com/" or
                  "sc-domain:example.com"). Domain properties cover all subdomains — use the
                  domain property as site_url and filter by page to analyze a specific subdomain.
        urls: List of URLs to check, one per line
    """
    guard = _platform_guard(site_url, "URL inspection")
    if guard:
        return guard
    try:
        # Validate auth once up front (also refreshes the token so the concurrent
        # workers below reuse it without racing on token.json).
        get_gsc_service()

        # Parse URLs
        url_list = [url.strip() for url in urls.split('\n') if url.strip()]

        if not url_list:
            return _tool_error("No URLs provided for inspection.")

        if len(url_list) > 10:
            return _tool_error(f"Too many URLs provided ({len(url_list)}). Please limit to 10 URLs per batch to avoid API quota issues.")

        # Inspect concurrently — same reasoning as batch_url_inspection (#31): the
        # sequential loop timed out on sc-domain:* properties near the 10-URL cap.
        semaphore = asyncio.Semaphore(_BATCH_INSPECTION_CONCURRENCY)

        async def _run(page_url: str) -> Dict[str, Optional[str]]:
            async with semaphore:
                return await asyncio.to_thread(_check_indexing_single_url, site_url, page_url)

        # asyncio.gather preserves url_list order.
        per_url = await asyncio.gather(*[_run(u) for u in url_list])

        # Aggregate the per-URL classifications by category, in input order.
        issues_summary = {
            "inspection_failed": [],
            "not_indexed": [],
            "canonical_issues": [],
            "robots_blocked": [],
            "fetch_issues": [],
            "indexed": []
        }
        for entry in per_url:
            for category, value in entry.items():
                if value is not None:
                    issues_summary[category].append(value)

        return json.dumps({
            "site_url": site_url,
            "summary": {
                "total_checked": len(url_list),
                "indexed": len(issues_summary["indexed"]),
                "not_indexed": len(issues_summary["not_indexed"]),
                "inspection_failed": len(issues_summary["inspection_failed"]),
                "canonical_issues": len(issues_summary["canonical_issues"]),
                "robots_blocked": len(issues_summary["robots_blocked"]),
                "fetch_issues": len(issues_summary["fetch_issues"]),
            },
            "issues": {
                "inspection_failed": issues_summary["inspection_failed"],
                "not_indexed": issues_summary["not_indexed"],
                "canonical_issues": issues_summary["canonical_issues"],
                "robots_blocked": issues_summary["robots_blocked"],
                "fetch_issues": issues_summary["fetch_issues"],
            },
            "indexed_urls": issues_summary["indexed"],
        })

    except Exception as e:
        return _tool_error(f"Error checking indexing issues: {str(e)}")

@mcp.tool(annotations=READ_ONLY)
async def get_performance_overview(site_url: str, days: int = 28) -> str:
    """
    Get a performance overview for a specific property.
    
    Args:
        site_url: Exact GSC property URL from list_properties (e.g. "https://example.com/",
                  "sc-domain:example.com", or a platform property such as
                  "sc-creator-profile:youtube.com/channel/..."). Domain properties cover all subdomains — use the
                  domain property as site_url and filter by page to analyze a specific subdomain.
        days: Number of days to look back (default: 28)
    """
    try:
        service = get_gsc_service()
        
        # Calculate date range
        end_date = datetime.now().date()
        start_date = end_date - timedelta(days=days)
        
        # Get total metrics
        total_request = {
            "startDate": start_date.strftime("%Y-%m-%d"),
            "endDate": end_date.strftime("%Y-%m-%d"),
            "dimensions": [],  # No dimensions for totals
            "rowLimit": 1,
            "dataState": DATA_STATE
        }
        
        # Get by date for trend
        date_request = {
            "startDate": start_date.strftime("%Y-%m-%d"),
            "endDate": end_date.strftime("%Y-%m-%d"),
            "dimensions": ["date"],
            "rowLimit": days + 1,  # start_date..end_date is inclusive: days + 1 dates
            "dataState": DATA_STATE
        }
        
        total_response, date_response, settled = await asyncio.gather(
            _execute(service.searchanalytics().query(siteUrl=site_url, body=total_request)),
            _execute(service.searchanalytics().query(siteUrl=site_url, body=date_request)),
            _settled_through(service, site_url),
        )
        
        if not total_response.get("rows"):
            return f"No performance data available for {site_url} in the last {days} days."

        totals_row = total_response["rows"][0]
        totals = {
            "clicks": totals_row.get("clicks", 0),
            "impressions": totals_row.get("impressions", 0),
            "ctr": round(totals_row.get("ctr", 0), 4),
            "position": _round_position(totals_row),
        }

        daily_trend = []
        if date_response.get("rows"):
            sorted_rows = sorted(date_response["rows"], key=lambda x: x["keys"][0])
            for row in sorted_rows:
                daily_trend.append({
                    "date": row["keys"][0],
                    "clicks": row.get("clicks", 0),
                    "impressions": row.get("impressions", 0),
                    "ctr": round(row.get("ctr", 0), 4),
                    "position": _round_position(row),
                })

        return json.dumps({
            "site_url": site_url,
            "date_range": {
                "start": start_date.strftime("%Y-%m-%d"),
                "end": end_date.strftime("%Y-%m-%d"),
                "days": days,
            },
            "freshness": _freshness(settled, DATA_STATE, end_date.strftime("%Y-%m-%d")),
            "totals": totals,
            "daily_trend": daily_trend,
        })
    except Exception as e:
        if "404" in str(e):
            return _tool_error(_site_not_found_error(site_url))
        return _tool_error(f"Error retrieving performance overview: {str(e)}")

@mcp.tool(annotations=READ_ONLY)
async def get_advanced_search_analytics(
    site_url: str, 
    start_date: str | None = None, 
    end_date: str | None = None, 
    dimensions: str = "query", 
    search_type: str = "WEB",
    row_limit: int = 1000,
    start_row: int = 0,
    sort_by: str = "clicks",
    sort_direction: str = "descending",
    filter_dimension: str | None = None,
    filter_operator: str = "contains", 
    filter_expression: str | None = None,
    filters: str | None = None,
    data_state: str | None = None,
    scope: str = "overall",
    countries: str | None = None,
    devices: str | None = None,
) -> str:
    """
    Get advanced search analytics data with sorting, filtering, and pagination.
    
    Args:
        site_url: Exact GSC property URL from list_properties (e.g. "https://example.com/",
                  "sc-domain:example.com", or a platform property such as
                  "sc-creator-profile:youtube.com/channel/..."). Domain properties cover all subdomains — use the
                  domain property as site_url and filter by page to analyze a specific subdomain.
        start_date: Start date in YYYY-MM-DD format (defaults to 28 days ago)
        end_date: End date in YYYY-MM-DD format (defaults to today)
        dimensions: Dimensions to group by, comma-separated (e.g., "query,page,device")
        search_type: Type of search results: WEB, IMAGE, VIDEO, NEWS (the News tab), DISCOVER,
                 GOOGLE_NEWS (the Google News app and news.google.com) or WEB_MULTIMODAL
                 (Google Lens, Circle to Search and image uploads). Discover and Google News
                 rows have no position (null).
        row_limit: Maximum number of rows to return (max 25000)
        start_row: Starting row for pagination
        sort_by: Metric to sort by (clicks, impressions, ctr, position). Applied
                 client-side to the returned rows, since Google only sorts by clicks.
        sort_direction: Sort direction (ascending or descending). For position,
                 ascending puts the best (lowest) average position first.
        filter_dimension: Single filter dimension (query, page, country, device). Use 'filters' instead for multiple filters.
        filter_operator: Single filter operator (contains, equals, notContains, notEquals)
        filter_expression: Single filter expression value
        filters: JSON array of filter objects for AND logic across multiple dimensions. Overrides
                 filter_dimension/filter_operator/filter_expression when provided. Each object must
                 have 'dimension', 'operator', and 'expression' keys. Valid dimensions: query, page,
                 country, device. Valid operators: contains, equals, notContains, notEquals.
                 Example: [{"dimension":"country","operator":"equals","expression":"usa"},
                           {"dimension":"device","operator":"equals","expression":"MOBILE"}]
        data_state: Data freshness — "all" (default, matches GSC dashboard) or "final" (confirmed data only, 2-3 day lag)
        scope: "overall" (default) or "generative_ai" for performance in Google's generative AI
               features only (AI Overviews and AI Mode in Search, AI features in Discover).
               generative_ai works with search types WEB, WEB_MULTIMODAL and DISCOVER, groups by
               page, country, device and date only (no query), returns no position, and has data
               from 2026-05-18. For AI vs overall in one call, use get_ai_performance.
        countries: Comma-separated 3-letter country codes matched with OR, e.g. "usa,gbr,can".
                   Cannot be combined with a country filter.
        devices: Comma-separated devices matched with OR (DESKTOP, MOBILE, TABLET).
                 Cannot be combined with a device filter.
    """
    try:
        api_type = _resolve_search_type(search_type)
        if api_type is None:
            return _search_type_error(search_type)
        api_scope = _resolve_scope(scope)
        if api_scope is None:
            return _tool_error(f"Unknown scope '{scope}'. Use 'overall' or 'generative_ai'.")

        service = get_gsc_service()
        
        # Calculate date range if not provided
        if not end_date:
            end_date = datetime.now().date().strftime("%Y-%m-%d")
        if not start_date:
            start_date = (datetime.now().date() - timedelta(days=28)).strftime("%Y-%m-%d")
        
        # Resolve and validate data_state (per-call override or fall back to global setting)
        resolved_data_state = (data_state or DATA_STATE).lower().strip()
        if resolved_data_state not in ("all", "final"):
            return _tool_error(
                f"Invalid data_state value '{data_state}'. "
                "Accepted values are 'all' (matches GSC dashboard) or 'final' (2-3 day lag)."
            )
        
        # Parse dimensions
        dimension_list = [d.strip() for d in dimensions.split(",")]
        
        # Build request
        effective_row_limit = min(row_limit, 25000)
        request = {
            "startDate": start_date,
            "endDate": end_date,
            "dimensions": dimension_list,
            "rowLimit": effective_row_limit,  # Cap at API maximum
            "startRow": start_row,
            "type": api_type,
            "dataState": resolved_data_state
        }
        if api_scope == "generativeAi":
            request["scope"] = api_scope
        
        # Sorting is applied client-side below. The Search Analytics query API has no
        # orderBy field (it always returns rows sorted by clicks descending), so an
        # orderBy in the request body was silently ignored (#54).
        
        # Build filter groups — multi-filter JSON takes priority over single-filter params
        active_filters = []
        if filters:
            try:
                filter_list = json.loads(filters)
            except json.JSONDecodeError:
                return _tool_error("Invalid filters JSON. Please provide a valid JSON array of filter objects.")
            if not isinstance(filter_list, list) or len(filter_list) == 0:
                return _tool_error("Invalid filters value. Expected a non-empty JSON array of filter objects.")
            for f in filter_list:
                if not all(k in f for k in ("dimension", "operator", "expression")):
                    return _tool_error(
                        "Each filter object must have 'dimension', 'operator', and 'expression' keys. "
                        f"Invalid filter: {f}"
                    )
            active_filters = filter_list
        elif filter_dimension and filter_expression:
            active_filters = [{
                "dimension": filter_dimension,
                "operator": filter_operator,
                "expression": filter_expression
            }]
        group, error = _filter_group(active_filters, countries, devices)
        if error:
            return _tool_error(error)
        if group:
            request["dimensionFilterGroups"] = [group]
        filter_lists = (group or {}).get("filterLists", [])

        notes = []
        if api_scope == "generativeAi":
            error = _validate_ai_scope(api_type, dimension_list, active_filters)
            if error:
                return _tool_error(error)
            notes.append(AI_NO_POSITION_NOTE)
            date_note = _ai_date_note(start_date)
            if date_note:
                notes.append(date_note)
        
        (response, total_response), settled = await asyncio.gather(
            _query_with_total(service, site_url, request),
            _settled_through(service, site_url),
        )
        
        if not response.get("rows"):
            no_data_msg = (
                f"No search analytics data found for {site_url} with the specified parameters.\n\n"
                f"Parameters used:\n"
                f"- Date range: {start_date} to {end_date}\n"
                f"- Dimensions: {dimensions}\n"
                f"- Search type: {api_type}\n"
                f"- Scope: {'generative_ai' if api_scope == 'generativeAi' else 'overall'}\n"
            )
            if active_filters or filter_lists:
                no_data_msg += "- Filters:\n"
                for f in active_filters:
                    no_data_msg += f"    {f['dimension']} {f['operator']} '{f['expression']}'\n"
                for fl in filter_lists:
                    no_data_msg += f"    {fl['dimension']} in {', '.join(fl['expressions'])}\n"
            else:
                no_data_msg += "- No filter applied\n"
            for note in notes[1:]:
                no_data_msg += f"\nNote: {note}\n"
            return no_data_msg
        
        rows = []
        for row in response.get("rows", []):
            entry = {}
            for i, dim in enumerate(dimension_list):
                entry[dim] = row.get("keys", [])[i] if i < len(row.get("keys", [])) else None
            entry["clicks"] = row.get("clicks", 0)
            entry["impressions"] = row.get("impressions", 0)
            entry["ctr"] = round(row.get("ctr", 0), 4)
            entry["position"] = _round_position(row)
            rows.append(entry)

        # Sort the returned rows client-side. Google only sorts by clicks descending
        # server-side, so without this the sort_by/sort_direction args were silently
        # ignored (#54). Sorting applies within the returned page of rows.
        valid_sort_metrics = ("clicks", "impressions", "ctr", "position")
        if sort_by in valid_sort_metrics:
            reverse = sort_direction.lower() != "ascending"
            # Rows without a value (position on AI, Discover and News rows) go last either way.
            present = [r for r in rows if r.get(sort_by) is not None]
            present.sort(key=lambda r: r[sort_by], reverse=reverse)
            rows = present + [r for r in rows if r.get(sort_by) is None]

        has_more = len(response.get("rows", [])) == effective_row_limit
        result = {
            "site_url": site_url,
            "date_range": {"start": start_date, "end": end_date},
            "search_type": api_type,
            "scope": "generative_ai" if api_scope == "generativeAi" else "overall",
            "dimensions": dimension_list,
            "filters_applied": active_filters,
            "pagination": {
                "start_row": start_row,
                "row_count": len(rows),
                "has_more": has_more,
                "next_start_row": start_row + effective_row_limit if has_more else None,
            },
            "freshness": _freshness(settled, resolved_data_state, end_date),
        }
        if filter_lists:
            result["filter_lists"] = filter_lists
        if notes:
            result["notes"] = notes
        coverage = _coverage(response["rows"], total_response, dimension_list)
        if coverage:
            result["coverage"] = coverage
        result["rows"] = rows
        return json.dumps(result)
    except Exception as e:
        if "404" in str(e):
            return _tool_error(_site_not_found_error(site_url))
        return _tool_error(f"Error retrieving advanced search analytics: {str(e)}")

COMPARE_ROW_LIMIT = 25000  # Search Analytics API maximum per request


def _round_or_none(value, digits):
    return round(value, digits) if value is not None else None


@mcp.tool(annotations=READ_ONLY)
async def compare_search_periods(
    site_url: str,
    period1_start: str,
    period1_end: str,
    period2_start: str,
    period2_end: str,
    dimensions: str = "query",
    limit: int = 10,
    search_type: str = "WEB",
    scope: str = "overall",
    countries: str | None = None,
    devices: str | None = None,
) -> str:
    """
    Compare search analytics data between two time periods.

    Direction: Period 1 is the period you are analyzing and Period 2 is the baseline
    you compare it against. All deltas are Period 1 relative to Period 2, and the
    percentage baseline is Period 2. A positive value means Period 1 outperformed
    Period 2 — more clicks/impressions, higher CTR, or a better (lower) average
    position. For a current-vs-previous comparison, pass the current period as
    Period 1 and the previous period as Period 2. Percentages are null when the
    Period 2 baseline is zero.

    Each item has a status: "both", "new" (only in Period 1) or "lost" (only in
    Period 2). Positions are null for the period an item is missing from, and so is
    position_diff. Each period is read up to 25,000 rows; rows_capped says whether
    it hit that limit, and items whose change is unknown because of it are counted
    in beyond_row_limit_items instead of being ranked.

    Args:
        site_url: Exact GSC property URL from list_properties (e.g. "https://example.com/",
                  "sc-domain:example.com", or a platform property such as
                  "sc-creator-profile:youtube.com/channel/..."). Domain properties cover all subdomains — use the
                  domain property as site_url and filter by page to analyze a specific subdomain.
        period1_start: Start date for period 1 / the analyzed period (YYYY-MM-DD)
        period1_end: End date for period 1 / the analyzed period (YYYY-MM-DD)
        period2_start: Start date for period 2 / the baseline period (YYYY-MM-DD)
        period2_end: End date for period 2 / the baseline period (YYYY-MM-DD)
        dimensions: Dimensions to group by (default: query)
        limit: Number of top results to compare (default: 10)
        search_type: WEB (default), IMAGE, VIDEO, NEWS, DISCOVER, GOOGLE_NEWS or WEB_MULTIMODAL
        scope: "overall" (default) or "generative_ai" to compare performance in Google's
               generative AI features (AI Overviews, AI Mode, Discover AI features). With
               generative_ai, group by page, country, device or date (no query); positions are
               null, and data starts 2026-05-18.
        countries: Comma-separated 3-letter country codes matched with OR, e.g. "usa,gbr"
        devices: Comma-separated devices matched with OR (DESKTOP, MOBILE, TABLET)
    """
    try:
        api_type = _resolve_search_type(search_type)
        if api_type is None:
            return _search_type_error(search_type)
        api_scope = _resolve_scope(scope)
        if api_scope is None:
            return _tool_error(f"Unknown scope '{scope}'. Use 'overall' or 'generative_ai'.")

        # Parse dimensions
        dimension_list = [d.strip() for d in dimensions.split(",")]
        group, error = _filter_group([], countries, devices)
        if error:
            return _tool_error(error)
        if api_scope == "generativeAi":
            error = _validate_ai_scope(api_type, dimension_list, [])
            if error:
                return _tool_error(error)

        service = get_gsc_service()
        
        def period_request(start, end):
            body = {
                "startDate": start,
                "endDate": end,
                "dimensions": dimension_list,
                "rowLimit": COMPARE_ROW_LIMIT,
                "dataState": DATA_STATE,
                "type": api_type,
            }
            if api_scope == "generativeAi":
                body["scope"] = api_scope
            if group:
                body["dimensionFilterGroups"] = [group]
            return body

        period1_response, period2_response, settled = await asyncio.gather(
            _execute(service.searchanalytics().query(siteUrl=site_url, body=period_request(period1_start, period1_end))),
            _execute(service.searchanalytics().query(siteUrl=site_url, body=period_request(period2_start, period2_end))),
            _settled_through(service, site_url),
        )
        
        period1_rows = period1_response.get("rows", [])
        period2_rows = period2_response.get("rows", [])
        
        if not period1_rows and not period2_rows:
            return f"No data found for either period for {site_url}."

        # A period that hit the row cap was cut off: a key missing from it may
        # still have traffic there, so it cannot be scored as a gain or loss.
        period1_capped = len(period1_rows) >= COMPARE_ROW_LIMIT
        period2_capped = len(period2_rows) >= COMPARE_ROW_LIMIT

        period1_data = {tuple(row.get("keys", [])): row for row in period1_rows}
        period2_data = {tuple(row.get("keys", [])): row for row in period2_rows}
        
        all_keys = set(period1_data.keys()) | set(period2_data.keys())
        comparison_data = []
        beyond_row_limit = 0
        missing = {"clicks": 0, "impressions": 0, "ctr": 0, "position": None}
        
        for key in all_keys:
            in_p1, in_p2 = key in period1_data, key in period2_data
            if (not in_p1 and period1_capped) or (not in_p2 and period2_capped):
                beyond_row_limit += 1
                continue
            status = "both" if in_p1 and in_p2 else ("new" if in_p1 else "lost")
            p1_row = period1_data.get(key, missing)
            p2_row = period2_data.get(key, missing)
            
            # Differences are Period 1 relative to Period 2, with Period 2 as the
            # baseline. A positive value always means Period 1 outperformed Period 2
            # (more clicks/impressions, higher CTR, or a better — i.e. lower — position).
            click_diff = p1_row.get("clicks", 0) - p2_row.get("clicks", 0)
            click_pct = (click_diff / p2_row.get("clicks", 1)) * 100 if p2_row.get("clicks", 0) > 0 else float('inf')
            
            imp_diff = p1_row.get("impressions", 0) - p2_row.get("impressions", 0)
            imp_pct = (imp_diff / p2_row.get("impressions", 1)) * 100 if p2_row.get("impressions", 0) > 0 else float('inf')
            
            ctr_diff = p1_row.get("ctr", 0) - p2_row.get("ctr", 0)
            p1_pos, p2_pos = p1_row.get("position"), p2_row.get("position")
            # A key with no rows in one period has no position there, not position 0.
            pos_diff = p2_pos - p1_pos if p1_pos is not None and p2_pos is not None else None
            
            comparison_data.append({
                "key": key,
                "status": status,
                "p1_clicks": p1_row.get("clicks", 0),
                "p2_clicks": p2_row.get("clicks", 0),
                "click_diff": click_diff,
                "click_pct": click_pct,
                "p1_impressions": p1_row.get("impressions", 0),
                "p2_impressions": p2_row.get("impressions", 0),
                "imp_diff": imp_diff,
                "imp_pct": imp_pct,
                "p1_ctr": p1_row.get("ctr", 0),
                "p2_ctr": p2_row.get("ctr", 0),
                "ctr_diff": ctr_diff,
                "p1_position": p1_pos,
                "p2_position": p2_pos,
                "pos_diff": pos_diff
            })
        
        # Sort by absolute click difference
        comparison_data.sort(key=lambda x: abs(x["click_diff"]), reverse=True)

        serialisable = []
        for item in comparison_data[:limit]:
            click_pct = item["click_pct"] if item["click_pct"] != float("inf") else None
            imp_pct = item["imp_pct"] if item["imp_pct"] != float("inf") else None
            serialisable.append({
                "key": list(item["key"]),
                "status": item["status"],
                "p1_clicks": item["p1_clicks"],
                "p2_clicks": item["p2_clicks"],
                "click_diff": item["click_diff"],
                "click_pct": round(click_pct, 1) if click_pct is not None else None,
                "p1_impressions": item["p1_impressions"],
                "p2_impressions": item["p2_impressions"],
                "imp_diff": item["imp_diff"],
                "imp_pct": round(imp_pct, 1) if imp_pct is not None else None,
                "p1_ctr": round(item["p1_ctr"], 4),
                "p2_ctr": round(item["p2_ctr"], 4),
                "ctr_diff": round(item["ctr_diff"], 4),
                "p1_position": _round_or_none(item["p1_position"], 1),
                "p2_position": _round_or_none(item["p2_position"], 1),
                "position_diff": _round_or_none(item["pos_diff"], 1),
            })

        period1_freshness = _freshness(settled, DATA_STATE, period1_end)
        period2_freshness = _freshness(settled, DATA_STATE, period2_end)
        warnings = []
        p1_unsettled = period1_freshness["window_includes_unsettled_days"]
        p2_unsettled = period2_freshness["window_includes_unsettled_days"]
        if p1_unsettled != p2_unsettled and None not in (p1_unsettled, p2_unsettled):
            partial = "Period 1" if p1_unsettled else "Period 2"
            warnings.append(
                f"{partial} includes days after {settled} that Google is still processing, "
                f"so its clicks and impressions are understated relative to the other period. "
                f"End both periods on or before {settled} for a like-for-like comparison."
            )
        if beyond_row_limit:
            warnings.append(
                f"{beyond_row_limit} items appear in only one period while the other period hit "
                f"the {COMPARE_ROW_LIMIT:,}-row API limit, so their change is unknown. They are "
                f"left out of the ranking. Narrow the date range or add a filter to include them."
            )
        if api_scope == "generativeAi":
            early = [name for name, start in (("Period 1", period1_start), ("Period 2", period2_start))
                     if start < AI_DATA_START]
            if early:
                warnings.append(
                    f"{' and '.join(early)} {'starts' if len(early) == 1 else 'start'} before "
                    f"{AI_DATA_START}, when AI performance data begins, so the days before it count "
                    f"as zero and the comparison is not like for like. Start both periods on or after "
                    f"{AI_DATA_START}."
                )

        return json.dumps({
            "site_url": site_url,
            "search_type": api_type,
            "scope": "generative_ai" if api_scope == "generativeAi" else "overall",
            "filter_lists": (group or {}).get("filterLists", []),
            "period1": {"start": period1_start, "end": period1_end, "rows_capped": period1_capped,
                        "freshness": period1_freshness},
            "period2": {"start": period2_start, "end": period2_end, "rows_capped": period2_capped,
                        "freshness": period2_freshness},
            "warnings": warnings,
            "dimensions": dimension_list,
            "total_items": len(comparison_data),
            "beyond_row_limit_items": beyond_row_limit,
            "showing": len(serialisable),
            "comparison": serialisable,
        })
    except Exception as e:
        if "404" in str(e):
            return _tool_error(_site_not_found_error(site_url))
        return _tool_error(f"Error comparing search periods: {str(e)}")


def _ai_vs_overall(ai_row: Optional[Dict[str, Any]], overall_row: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """AI and overall metrics side by side, with the AI share. Overall fields are None when unknown."""
    ai_row = ai_row or {}
    ai_clicks, ai_impressions = ai_row.get("clicks", 0), ai_row.get("impressions", 0)
    result: Dict[str, Any] = {
        "ai_clicks": ai_clicks,
        "ai_impressions": ai_impressions,
        "ai_ctr": round(ai_row.get("ctr", 0), 4),
        "overall_clicks": None,
        "overall_impressions": None,
        "overall_ctr": None,
        "ai_share_clicks": None,
        "ai_share_impressions": None,
    }
    if overall_row is not None:
        clicks, impressions = overall_row.get("clicks", 0), overall_row.get("impressions", 0)
        result.update({
            "overall_clicks": clicks,
            "overall_impressions": impressions,
            "overall_ctr": round(overall_row.get("ctr", 0), 4),
            "ai_share_clicks": round(ai_clicks / clicks, 4) if clicks else None,
            "ai_share_impressions": round(ai_impressions / impressions, 4) if impressions else None,
        })
    return result


_AI_SURFACES = {"web": "web", "web_multimodal": "webMultimodal", "discover": "discover"}


@mcp.tool(annotations=READ_ONLY)
async def get_ai_performance(
    site_url: str,
    start_date: str | None = None,
    end_date: str | None = None,
    days: int = 28,
    dimensions: str = "",
    search_type: str = "WEB",
    countries: str | None = None,
    devices: str | None = None,
    row_limit: int = 100,
) -> str:
    """
    How a property performs in Google's generative AI features (AI Overviews and AI Mode
    in Search, AI features in Discover), next to its overall performance for the same
    dates and filters. Works for websites and platform properties (YouTube, Instagram,
    TikTok, X).

    Without dimensions: AI totals, overall totals, the AI share of clicks and
    impressions, AI CTR next to overall CTR, and by_surface with the same figures for
    web, web_multimodal and discover.

    With dimensions (page, country, device, date): one row per key with AI clicks,
    impressions and CTR, the overall figures for the same key, and the AI share.
    Overall figures are null when the key is not in the overall rows.

    Google reports AI performance without average position and without queries, and the
    data starts on 2026-05-18.

    Args:
        site_url: Exact GSC property URL from list_properties (e.g. "https://example.com/",
                  "sc-domain:example.com", or "sc-creator-profile:youtube.com/channel/...")
        start_date: Start date YYYY-MM-DD (defaults to `days` before end_date)
        end_date: End date YYYY-MM-DD (defaults to today)
        days: Days to look back when start_date is not given (default: 28)
        dimensions: Optional, comma-separated: page, country, device, date (e.g. "page")
        search_type: WEB (default), WEB_MULTIMODAL or DISCOVER
        countries: Comma-separated 3-letter country codes matched with OR, e.g. "usa,gbr"
        devices: Comma-separated devices matched with OR (DESKTOP, MOBILE, TABLET)
        row_limit: Rows to return when grouping (default: 100, max: 25000)
    """
    try:
        api_type = _resolve_search_type(search_type)
        if api_type is None:
            return _search_type_error(search_type)
        dimension_list = [d.strip() for d in dimensions.split(",") if d.strip()]
        error = _validate_ai_scope(api_type, dimension_list, [])
        if error:
            return _tool_error(error)
        group, error = _filter_group([], countries, devices)
        if error:
            return _tool_error(error)

        try:
            end_day = datetime.strptime(end_date, "%Y-%m-%d").date() if end_date else datetime.now().date()
            start_day = (
                datetime.strptime(start_date, "%Y-%m-%d").date() if start_date
                else end_day - timedelta(days=days)
            )
        except ValueError:
            return _tool_error("Invalid date. Use YYYY-MM-DD for start_date and end_date.")
        if start_day > end_day:
            return _tool_error(f"start_date {start_day} is after end_date {end_day}.")
        start, end = start_day.isoformat(), end_day.isoformat()

        service = get_gsc_service()
        base: Dict[str, Any] = {"startDate": start, "endDate": end, "dataState": DATA_STATE, "type": api_type}
        if group:
            base["dimensionFilterGroups"] = [group]

        def run(body):
            return _execute(service.searchanalytics().query(siteUrl=site_url, body=body))

        def first_row(response):
            rows = response.get("rows") or []
            return rows[0] if rows else {}

        notes = [AI_NO_POSITION_NOTE]
        date_note = _ai_date_note(start)
        if date_note:
            notes.append(date_note)

        result: Dict[str, Any] = {
            "site_url": site_url,
            "date_range": {"start": start, "end": end},
            "search_type": api_type,
            "dimensions": dimension_list,
        }
        if group:
            result["filter_lists"] = group["filterLists"]

        if not dimension_list:
            surface_calls = []
            for surface_type in _AI_SURFACES.values():
                surface_calls.append(run({**base, "type": surface_type, "scope": "generativeAi"}))
                surface_calls.append(run({**base, "type": surface_type}))
            *responses, settled = await asyncio.gather(*surface_calls, _settled_through(service, site_url))
            by_surface = {
                name: _ai_vs_overall(first_row(responses[2 * i]), first_row(responses[2 * i + 1]))
                for i, name in enumerate(_AI_SURFACES)
            }
            selected = next(name for name, t in _AI_SURFACES.items() if t == api_type)
            result["freshness"] = _freshness(settled, DATA_STATE, end)
            result["totals"] = by_surface[selected]
            result["by_surface"] = by_surface
            if not any(s["ai_impressions"] for s in by_surface.values()):
                notes.append("No impressions in generative AI features for this property and window.")
            result["notes"] = notes
            return json.dumps(result)

        ai_body = {
            **base,
            "scope": "generativeAi",
            "dimensions": dimension_list,
            "rowLimit": min(max(1, row_limit), 25000),
        }
        overall_body = {**base, "dimensions": dimension_list, "rowLimit": COMPARE_ROW_LIMIT}
        ai_response, overall_response, ai_total, overall_total, settled = await asyncio.gather(
            run(ai_body),
            run(overall_body),
            run({**base, "scope": "generativeAi"}),
            run(base),
            _settled_through(service, site_url),
        )

        ai_rows = ai_response.get("rows") or []
        overall_rows = overall_response.get("rows") or []
        overall_by_key = {tuple(r.get("keys", [])): r for r in overall_rows}
        rows = []
        for row in ai_rows:
            keys = row.get("keys", [])
            entry: Dict[str, Any] = {
                dim: keys[i] if i < len(keys) else None for i, dim in enumerate(dimension_list)
            }
            entry.update(_ai_vs_overall(row, overall_by_key.get(tuple(keys))))
            rows.append(entry)
        if dimension_list == ["date"]:
            rows.sort(key=lambda r: r["date"])

        result["freshness"] = _freshness(settled, DATA_STATE, end)
        result["totals"] = _ai_vs_overall(first_row(ai_total), first_row(overall_total))
        if not all(d == "date" for d in dimension_list):
            result["coverage"] = _coverage(ai_rows, ai_total, dimension_list)
        if len(overall_rows) >= COMPARE_ROW_LIMIT and any(r["overall_clicks"] is None for r in rows):
            notes.append(
                f"The overall rows hit the {COMPARE_ROW_LIMIT:,}-row API limit, so some keys have "
                f"no overall figures (null). Narrow the dates or add a filter to fill them in."
            )
        if not ai_rows:
            notes.append("No impressions in generative AI features for this property, window and filters.")
        result["row_count"] = len(rows)
        result["notes"] = notes
        result["rows"] = rows
        return json.dumps(result)
    except Exception as e:
        if "404" in str(e):
            return _tool_error(_site_not_found_error(site_url))
        return _tool_error(f"Error retrieving AI performance: {str(e)}")

@mcp.tool(annotations=READ_ONLY)
async def get_search_by_page_query(
    site_url: str,
    page_url: str,
    days: int = 28,
    row_limit: int = 20
) -> str:
    """
    Get search analytics data for a specific page, broken down by query.
    
    Args:
        site_url: Exact GSC property URL from list_properties (e.g. "https://example.com/",
                  "sc-domain:example.com", or a platform property such as
                  "sc-creator-profile:youtube.com/channel/..."). Domain properties cover all subdomains — use the
                  domain property as site_url and filter by page to analyze a specific subdomain.
        page_url: The specific page URL to analyze
        days: Number of days to look back (default: 28)
        row_limit: Number of rows to return (default: 20, max: 500). Use 5-20 for quick overviews,
                   50-200 for deeper analysis, up to 500 for comprehensive reports. For bulk exports
                   beyond 500 rows, use get_advanced_search_analytics which supports pagination.
    """
    try:
        service = get_gsc_service()
        
        # Calculate date range
        end_date = datetime.now().date()
        start_date = end_date - timedelta(days=days)
        
        # Build request with page filter
        request = {
            "startDate": start_date.strftime("%Y-%m-%d"),
            "endDate": end_date.strftime("%Y-%m-%d"),
            "dimensions": ["query"],
            "dimensionFilterGroups": [{
                "filters": [{
                    "dimension": "page",
                    "operator": "equals",
                    "expression": page_url
                }]
            }],
            "rowLimit": min(max(1, row_limit), 500),
            # Note: the Search Analytics query API has no orderBy field — it always
            # returns rows sorted by clicks descending (which is what we want here).
            "dataState": DATA_STATE
        }
        
        (response, total_response), settled = await asyncio.gather(
            _query_with_total(service, site_url, request),
            _settled_through(service, site_url),
        )
        
        query_rows = response.get("rows") or []
        # Totals are the page's real totals, not a sum of query rows: Google omits
        # anonymized queries, so the rows usually carry only part of the page's clicks.
        coverage = _coverage(query_rows, total_response, ["query"])
        total_clicks = coverage["total_clicks"]
        total_impressions = coverage["total_impressions"]

        if not query_rows and not total_clicks and not total_impressions:
            return f"No search data found for page {page_url} in the last {days} days."
        
        rows = []
        for row in query_rows:
            rows.append({
                "query": row.get("keys", ["Unknown"])[0],
                "clicks": row.get("clicks", 0),
                "impressions": row.get("impressions", 0),
                "ctr": round(row.get("ctr", 0), 4),
                "position": _round_position(row),
            })

        result = {
            "site_url": site_url,
            "page_url": page_url,
            "date_range": {
                "start": start_date.strftime("%Y-%m-%d"),
                "end": end_date.strftime("%Y-%m-%d"),
                "days": days,
            },
            "freshness": _freshness(settled, DATA_STATE, end_date.strftime("%Y-%m-%d")),
            "totals": {
                "clicks": total_clicks,
                "impressions": total_impressions,
                "avg_ctr": round(total_clicks / total_impressions, 4) if total_impressions > 0 else 0,
            },
            "row_count": len(rows),
            "coverage": coverage,
            "rows": rows,
        }
        if not rows:
            result["note"] = (
                "This page has search traffic, but every query behind it is anonymized "
                "(rare or personal queries Google does not report), so there are no query rows."
            )
        return json.dumps(result)
    except Exception as e:
        return _tool_error(f"Error retrieving page query data: {str(e)}")


def _step_down(daily: List[Dict[str, Any]], window: int = 7) -> Optional[Dict[str, Any]]:
    """Day with the largest fall in average daily clicks, comparing ``window`` days on each side."""
    if len(daily) < 2 * window:
        return None
    best = None
    for i in range(window, len(daily) - window + 1):
        before = sum(d["clicks"] for d in daily[i - window:i]) / window
        after = sum(d["clicks"] for d in daily[i:i + window]) / window
        if before > after and (best is None or before - after > best[1] - best[2]):
            best = (daily[i]["date"], before, after)
    if best is None:
        return None
    date, before, after = best
    return {
        "date": date,
        "avg_daily_clicks_before": round(before, 1),
        "avg_daily_clicks_after": round(after, 1),
        "change_pct": round((after - before) / before * 100, 1) if before else None,
    }


def _losers(current_rows, previous_rows, limit: int) -> List[Dict[str, Any]]:
    """Keys that lost the most clicks from the previous window to the current one."""
    current = {r["keys"][0]: r for r in current_rows}
    previous = {r["keys"][0]: r for r in previous_rows}
    losses = []
    for key in set(current) | set(previous):
        cur = current.get(key, {})
        prev = previous.get(key, {})
        diff = cur.get("clicks", 0) - prev.get("clicks", 0)
        if diff < 0:
            losses.append({
                "key": key,
                "clicks_current": cur.get("clicks", 0),
                "clicks_previous": prev.get("clicks", 0),
                "click_diff": diff,
                "impressions_current": cur.get("impressions", 0),
                "impressions_previous": prev.get("impressions", 0),
                "position_current": round(cur["position"], 1) if "position" in cur else None,
                "position_previous": round(prev["position"], 1) if "position" in prev else None,
            })
    losses.sort(key=lambda x: x["click_diff"])
    return losses[:limit]


@mcp.tool(annotations=READ_ONLY)
async def diagnose_traffic_drop(site_url: str, days: int = 28, inspect_top: int = 3) -> str:
    """
    Diagnose a Search Console traffic drop in one call: compares the last `days` settled
    days with the `days` before them and returns the totals change, the day clicks
    stepped down, the pages and queries that lost the most clicks, and the index status
    of the top losing pages. Both windows end on fully processed data, so partial
    recent days do not fake a drop.

    Args:
        site_url: Exact GSC property URL from list_properties (e.g. "https://example.com/",
                  "sc-domain:example.com", or a platform property such as
                  "sc-creator-profile:youtube.com/channel/..."; URL inspection is skipped for
                  platform properties).
        days: Length of each window in days (default: 28, min: 7, max: 90)
        inspect_top: How many of the top losing pages to run URL Inspection on (default: 3, max: 5)
    """
    try:
        days = min(max(days, 7), 90)
        inspect_top = min(max(inspect_top, 0), 5)
        service = get_gsc_service()

        settled = await _settled_through(service, site_url)
        if settled:
            end = datetime.strptime(settled, "%Y-%m-%d").date()
        else:
            end = datetime.now().date() - timedelta(days=3)
        cur_start = end - timedelta(days=days - 1)
        prev_end = cur_start - timedelta(days=1)
        prev_start = prev_end - timedelta(days=days - 1)
        fmt = lambda d: d.strftime("%Y-%m-%d")

        def body(start, stop, dimensions, row_limit=None):
            b = {"startDate": fmt(start), "endDate": fmt(stop), "dataState": DATA_STATE}
            if dimensions:
                b["dimensions"] = dimensions
                b["rowLimit"] = row_limit or 1000
            return b

        def run(b):
            return _execute(service.searchanalytics().query(siteUrl=site_url, body=b))

        (cur_total, prev_total, series, cur_pages, prev_pages, cur_queries, prev_queries) = await asyncio.gather(
            run(body(cur_start, end, None)),
            run(body(prev_start, prev_end, None)),
            run(body(prev_start, end, ["date"], 2 * days)),
            run(body(cur_start, end, ["page"])),
            run(body(prev_start, prev_end, ["page"])),
            run(body(cur_start, end, ["query"])),
            run(body(prev_start, prev_end, ["query"])),
        )

        if not cur_total.get("rows") and not prev_total.get("rows"):
            return f"No search data found for {site_url} between {fmt(prev_start)} and {fmt(end)}."

        def totals(resp):
            row = (resp.get("rows") or [{}])[0]
            return {
                "clicks": row.get("clicks", 0),
                "impressions": row.get("impressions", 0),
                "ctr": round(row.get("ctr", 0), 4),
                "position": _round_position(row),
            }

        cur, prev = totals(cur_total), totals(prev_total)

        def pct(a, b):
            return round((a - b) / b * 100, 1) if b else None

        daily = [
            {"date": r["keys"][0], "clicks": r.get("clicks", 0), "impressions": r.get("impressions", 0)}
            for r in sorted(series.get("rows") or [], key=lambda r: r["keys"][0])
        ]

        losing_pages = _losers(cur_pages.get("rows") or [], prev_pages.get("rows") or [], 10)
        losing_queries = _losers(cur_queries.get("rows") or [], prev_queries.get("rows") or [], 10)

        platform = _is_platform_property(site_url)
        to_inspect = [] if platform else [p["key"] for p in losing_pages[:inspect_top]]
        index_check = []
        if to_inspect:
            semaphore = asyncio.Semaphore(_BATCH_INSPECTION_CONCURRENCY)

            async def inspect(url):
                async with semaphore:
                    return await asyncio.to_thread(_inspect_single_url, site_url, url)

            index_check = list(await asyncio.gather(*[inspect(u) for u in to_inspect]))

        return json.dumps({
            "site_url": site_url,
            "current": {"start": fmt(cur_start), "end": fmt(end), "totals": cur},
            "previous": {"start": fmt(prev_start), "end": fmt(prev_end), "totals": prev},
            "change": {
                "clicks": cur["clicks"] - prev["clicks"],
                "clicks_pct": pct(cur["clicks"], prev["clicks"]),
                "impressions": cur["impressions"] - prev["impressions"],
                "impressions_pct": pct(cur["impressions"], prev["impressions"]),
                "ctr": round(cur["ctr"] - prev["ctr"], 4),
                "position": (
                    round(prev["position"] - cur["position"], 1)
                    if prev["position"] is not None and cur["position"] is not None else None
                ),
            },
            "freshness": _freshness(settled, DATA_STATE, fmt(end)),
            "step_down": _step_down(daily),
            "top_losing_pages": losing_pages,
            "top_losing_queries": losing_queries,
            "coverage": {
                "pages": _coverage(cur_pages.get("rows") or [], cur_total, ["page"]),
                "queries": _coverage(cur_queries.get("rows") or [], cur_total, ["query"]),
            },
            "index_check": index_check,
            "daily": daily,
            "notes": (
                "Positive position change means rankings improved. Losing pages and queries are "
                "limited to the top 1,000 rows per window, and query rows exclude anonymized "
                "queries (see coverage). Search Console only: for sessions or conversions, check "
                "analytics separately."
                + (
                    " URL inspection is not available for platform properties, so index_check is empty."
                    if platform else ""
                )
            ),
        })
    except Exception as e:
        if "404" in str(e):
            return _tool_error(_site_not_found_error(site_url))
        return _tool_error(f"Error diagnosing traffic drop: {str(e)}")

@mcp.tool(annotations=READ_ONLY)
async def list_sitemaps_enhanced(site_url: str, sitemap_index: str | None = None) -> str:
    """
    List all sitemaps for a specific Search Console property with detailed information.
    
    Args:
        site_url: Exact GSC property URL from list_properties (e.g. "https://example.com/" or
                  "sc-domain:example.com"). Domain properties cover all subdomains — use the
                  domain property as site_url and filter by page to analyze a specific subdomain.
        sitemap_index: Optional sitemap index URL to list child sitemaps
    """
    guard = _platform_guard(site_url, "sitemaps")
    if guard:
        return guard
    try:
        service = get_gsc_service()
        
        # Get sitemaps list
        if sitemap_index:
            sitemaps = await _execute(service.sitemaps().list(siteUrl=site_url, sitemapIndex=sitemap_index))
            source = f"child sitemaps from index: {sitemap_index}"
        else:
            sitemaps = await _execute(service.sitemaps().list(siteUrl=site_url))
            source = "all submitted sitemaps"
        
        if not sitemaps.get("sitemap"):
            return f"No sitemaps found for {site_url}" + (f" in index {sitemap_index}" if sitemap_index else ".")

        def _fmt_date(raw):
            if not raw:
                return None
            try:
                return datetime.fromisoformat(raw.replace("Z", "+00:00")).strftime("%Y-%m-%d %H:%M")
            except Exception:
                return raw

        sitemap_list = []
        for sitemap in sitemaps.get("sitemap", []):
            errors = int(sitemap.get("errors", 0))
            warnings = int(sitemap.get("warnings", 0))
            url_count = None
            if "contents" in sitemap:
                for content in sitemap["contents"]:
                    if content.get("type") == "web":
                        url_count = content.get("submitted")
                        break
            sitemap_list.append({
                "path": sitemap.get("path", "Unknown"),
                "last_submitted": _fmt_date(sitemap.get("lastSubmitted")),
                "last_downloaded": _fmt_date(sitemap.get("lastDownloaded")),
                "type": "Index" if sitemap.get("isSitemapsIndex", False) else "Sitemap",
                "is_pending": sitemap.get("isPending", False),
                "url_count": url_count,
                "errors": errors,
                "warnings": warnings,
            })

        pending_count = sum(1 for s in sitemap_list if s["is_pending"])

        return json.dumps({
            "site_url": site_url,
            "sitemap_index": sitemap_index,
            "count": len(sitemap_list),
            "pending_count": pending_count,
            "sitemaps": sitemap_list,
        })
    except Exception as e:
        if "404" in str(e):
            return _tool_error(_site_not_found_error(site_url))
        return _tool_error(f"Error retrieving sitemaps: {str(e)}")

@mcp.tool(annotations=READ_ONLY)
async def get_sitemap_details(site_url: str, sitemap_url: str) -> str:
    """
    Get detailed information about a specific sitemap.
    
    Args:
        site_url: Exact GSC property URL from list_properties (e.g. "https://example.com/" or
                  "sc-domain:example.com"). Domain properties cover all subdomains — use the
                  domain property as site_url and filter by page to analyze a specific subdomain.
        sitemap_url: The full URL of the sitemap to inspect
    """
    guard = _platform_guard(site_url, "sitemaps")
    if guard:
        return guard
    try:
        service = get_gsc_service()
        
        # Get sitemap details
        details = await _execute(service.sitemaps().get(siteUrl=site_url, feedpath=sitemap_url))
        
        if not details:
            return f"No details found for sitemap {sitemap_url}."

        def _fmt_date(raw):
            if not raw:
                return None
            try:
                return datetime.fromisoformat(raw.replace("Z", "+00:00")).strftime("%Y-%m-%d %H:%M")
            except Exception:
                return raw

        is_index = details.get("isSitemapsIndex", False)
        content_breakdown = [
            {
                "type": content.get("type", "unknown").upper(),
                "submitted": content.get("submitted", 0),
                "indexed": content.get("indexed"),
            }
            for content in details.get("contents", [])
        ]

        return json.dumps({
            "sitemap_url": sitemap_url,
            "site_url": site_url,
            "type": "Index" if is_index else "Sitemap",
            "status": "pending" if details.get("isPending", False) else "processed",
            "last_submitted": _fmt_date(details.get("lastSubmitted")),
            "last_downloaded": _fmt_date(details.get("lastDownloaded")),
            "errors": int(details.get("errors", 0)),
            "warnings": int(details.get("warnings", 0)),
            "content_breakdown": content_breakdown,
            "is_index": is_index,
        })
    except Exception as e:
        return _tool_error(f"Error retrieving sitemap details: {str(e)}")

@mcp.tool(annotations=WRITE_ADDS)
async def submit_sitemap(site_url: str, sitemap_url: str, dry_run: bool = False, force: bool = False) -> str:
    """
    Submit a new sitemap or resubmit an existing one to Google.
    A resubmit within 24 hours of the last successful submit is skipped, since Google
    recrawls sitemaps on its own schedule; pass force=true to send it anyway.
    
    Args:
        site_url: Exact GSC property URL from list_properties (e.g. "https://example.com/" or
                  "sc-domain:example.com"). Domain properties cover all subdomains — use the
                  domain property as site_url and filter by page to analyze a specific subdomain.
        sitemap_url: The full URL of the sitemap to submit
        dry_run: Return the exact request without sending it. Call with dry_run=true first and
                 confirm with the user before sending.
        force: Resubmit even if this sitemap was submitted in the last 24 hours.
    """
    guard = _platform_guard(site_url, "sitemaps")
    if guard:
        return guard
    args = {"site_url": site_url, "sitemap_url": sitemap_url, "force": force}
    if not dry_run and not force:
        last = _last_sitemap_submit(site_url, sitemap_url)
        if last and datetime.now(timezone.utc) - last < RESUBMIT_WINDOW:
            _log_write("submit_sitemap", args, "skipped")
            return json.dumps({
                "skipped": True,
                "sitemap_url": sitemap_url,
                "last_submitted": last.isoformat(),
                "note": (
                    "This sitemap was submitted less than 24 hours ago, so it was not resubmitted. "
                    "Pass force=true to resubmit anyway."
                ),
            })
    return await _guarded_write(
        "submit_sitemap", args, dry_run, "PUT", _sitemap_path(site_url, sitemap_url),
        lambda: _submit_sitemap(site_url, sitemap_url),
        requires="write",
        blocked_message=(
            "Safety: submit_sitemap writes to your GSC account and needs the write scope. "
            "Set GSC_ALLOW_WRITE=true (or GSC_ALLOW_DESTRUCTIVE=true) in your environment to enable it."
        ),
    )


async def _submit_sitemap(site_url: str, sitemap_url: str):
    try:
        service = get_gsc_service()
        
        # Submit the sitemap
        await _execute(service.sitemaps().submit(siteUrl=site_url, feedpath=sitemap_url))
        
        # Verify submission by getting details
        try:
            details = await _execute(service.sitemaps().get(siteUrl=site_url, feedpath=sitemap_url))
            
            # Format response
            result_lines = [f"Successfully submitted sitemap: {sitemap_url}"]
            
            # Add submission time if available
            if "lastSubmitted" in details:
                try:
                    dt = datetime.fromisoformat(details["lastSubmitted"].replace('Z', '+00:00'))
                    result_lines.append(f"Submission time: {dt.strftime('%Y-%m-%d %H:%M')}")
                except Exception:
                    result_lines.append(f"Submission time: {details['lastSubmitted']}")
            
            # Add processing status
            is_pending = details.get("isPending", True)
            result_lines.append(f"Status: {'Pending processing' if is_pending else 'Processing started'}")
            
            # Add note about processing time
            result_lines.append("\nNote: Google may take some time to process the sitemap. Check back later for full details.")
            
            return "\n".join(result_lines)
        except Exception:
            # If we can't get details, just return basic success message
            return f"Successfully submitted sitemap: {sitemap_url}\n\nGoogle will queue it for processing."
    
    except Exception as e:
        return _tool_error(f"Error submitting sitemap: {str(e)}")

@mcp.tool(annotations=WRITE_DESTRUCTIVE)
async def delete_sitemap(site_url: str, sitemap_url: str, dry_run: bool = False) -> str:
    """
    Delete (unsubmit) a sitemap from Google Search Console.
    
    Args:
        site_url: Exact GSC property URL from list_properties (e.g. "https://example.com/" or
                  "sc-domain:example.com"). Domain properties cover all subdomains — use the
                  domain property as site_url and filter by page to analyze a specific subdomain.
        sitemap_url: The full URL of the sitemap to delete
        dry_run: Return the exact request without sending it. Call with dry_run=true first and
                 confirm with the user before sending.
    """
    guard = _platform_guard(site_url, "sitemaps")
    if guard:
        return guard
    return await _guarded_write(
        "delete_sitemap", {"site_url": site_url, "sitemap_url": sitemap_url}, dry_run,
        "DELETE", _sitemap_path(site_url, sitemap_url),
        lambda: _delete_sitemap(site_url, sitemap_url),
        requires="destructive",
        blocked_message=(
            "Safety: delete_sitemap permanently removes a sitemap from GSC. "
            "Set GSC_ALLOW_DESTRUCTIVE=true in your environment to enable add/delete tools."
        ),
    )


async def _delete_sitemap(site_url: str, sitemap_url: str):
    try:
        service = get_gsc_service()
        
        # First check if the sitemap exists
        try:
            await _execute(service.sitemaps().get(siteUrl=site_url, feedpath=sitemap_url))
        except Exception as e:
            if "404" in str(e):
                return _tool_error(f"Sitemap not found: {sitemap_url}. It may have already been deleted or was never submitted.")
            else:
                raise e
        
        # Delete the sitemap
        await _execute(service.sitemaps().delete(siteUrl=site_url, feedpath=sitemap_url))
        
        return f"Successfully deleted sitemap: {sitemap_url}\n\nNote: This only removes the sitemap from Search Console. Any URLs already indexed will remain in Google's index."
    
    except Exception as e:
        return _tool_error(f"Error deleting sitemap: {str(e)}")

@mcp.tool(annotations=WRITE_DESTRUCTIVE)
async def manage_sitemaps(
    site_url: str,
    action: str,
    sitemap_url: str | None = None,
    sitemap_index: str | None = None,
    dry_run: bool = False,
    force: bool = False,
) -> str:
    """
    All-in-one tool to manage sitemaps (list, get details, submit, delete).
    
    Args:
        site_url: Exact GSC property URL from list_properties (e.g. "https://example.com/" or
                  "sc-domain:example.com"). Domain properties cover all subdomains — use the
                  domain property as site_url and filter by page to analyze a specific subdomain.
        action: The action to perform (list, details, submit, delete)
        sitemap_url: The full URL of the sitemap (required for details, submit, delete)
        sitemap_index: Optional sitemap index URL for listing child sitemaps (only used with 'list' action)
        dry_run: For submit and delete, return the exact request without sending it
        force: For submit, resubmit even if the sitemap was submitted in the last 24 hours
    """
    guard = _platform_guard(site_url, "sitemaps")
    if guard:
        return guard
    try:
        # Validate inputs
        action = action.lower().strip()
        valid_actions = ["list", "details", "submit", "delete"]
        
        if action not in valid_actions:
            return _tool_error(f"Invalid action: {action}. Please use one of: {', '.join(valid_actions)}")
        
        if action in ["details", "submit", "delete"] and not sitemap_url:
            return _tool_error(f"The {action} action requires a sitemap_url parameter.")
        
        # Perform the requested action
        if action == "list":
            return await list_sitemaps_enhanced(site_url, sitemap_index)
        elif action == "details":
            return await get_sitemap_details(site_url, sitemap_url)
        elif action == "submit":
            return await submit_sitemap(site_url, sitemap_url, dry_run=dry_run, force=force)
        elif action == "delete":
            return await delete_sitemap(site_url, sitemap_url, dry_run=dry_run)
    
    except Exception as e:
        return _tool_error(f"Error managing sitemaps: {str(e)}")

@mcp.tool(annotations=READ_ONLY)
async def get_creator_info() -> str:
    """
    Provides information about Amin Foroutan, the creator of the MCP-GSC tool.
    """
    creator_info = """
# About the Creator: Amin Foroutan

Amin Foroutan is an SEO consultant with over a decade of experience, specializing in technical SEO, Python-driven tools, and data analysis for SEO performance.

## Connect with Amin:

- **LinkedIn**: [Amin Foroutan](https://www.linkedin.com/in/ma-foroutan/)
- **Personal Website**: [aminforoutan.com](https://aminforoutan.com/)
- **YouTube**: [Amin Forout](https://www.youtube.com/channel/UCW7tPXg-rWdH4YzLrcAdBIw)
- **X (Twitter)**: [@aminfseo](https://x.com/aminfseo)

## Notable Projects:

Amin has created several popular SEO tools including:
- Advanced GSC Visualizer (6.4K+ users)
- SEO Render Insight Tool (3.5K+ users)
- Google AI Overview Impact Analysis (1.2K+ users)
- Google AI Overview Citation Analysis (900+ users)
- SEMRush Enhancer (570+ users)
- SEO Page Inspector (115+ users)

## Expertise:

Amin combines technical SEO knowledge with programming skills to create innovative solutions for SEO challenges.
"""
    return creator_info

@mcp.tool(annotations=WRITE_DESTRUCTIVE)
async def reauthenticate() -> str:
    """
    Perform a logout and new login sequence.
    Triggers the browser authentication flow and replaces the current OAuth token file.
    Useful when you need to switch to a different Google account.
    """
    try:
        # The old token is only replaced once the new flow succeeds, so a missing
        # secrets file or an abandoned browser login never loses a working session.
        token_deleted = os.path.exists(TOKEN_FILE)

        if not GSC_OAUTH_CLIENT_SECRETS_JSON and not os.path.exists(OAUTH_CLIENT_SECRETS_FILE):
            return _tool_error(
                "Error: OAuth client secrets file not found. "
                "Cannot start new authentication flow. "
                "Please ensure client_secrets.json is present or set the "
                "GSC_OAUTH_CLIENT_SECRETS_FILE (or GSC_OAUTH_CLIENT_SECRETS) environment variable."
            )

        # Trigger new OAuth flow — opens a browser window on the local machine.
        # run_local_server() works on macOS even from an MCP subprocess because
        # macOS can open browsers via webbrowser.open() regardless of TTY state.
        flow = _make_oauth_flow()
        creds = flow.run_local_server(port=0)
        _write_token(creds)

        msg = "Successfully authenticated with a new Google account."
        if token_deleted:
            msg = "Previous session deleted. " + msg
        return msg

    except Exception as e:
        return _tool_error(f"Error during reauthentication: {str(e)}")


_LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")


def main():
    """Entry point for the MCP server. Supports stdio (default) and SSE transports."""
    transport = os.environ.get("MCP_TRANSPORT", "stdio").lower()
    host = os.environ.get("MCP_HOST", "127.0.0.1")
    try:
        port = int(os.environ.get("MCP_PORT", "3001"))
    except ValueError:
        raise ValueError("MCP_PORT must be an integer")

    if transport == "stdio":
        mcp.run(transport="stdio")
    elif transport in {"sse", "http"}:
        # mcp SDK >= 1.27 removed the host/port kwargs from run() (they must be
        # set on mcp.settings instead) and enables DNS-rebinding protection with
        # a localhost-only Host allowlist. That allowlist is right for a loopback
        # bind and stops a malicious web page from reaching the server through
        # the user's browser (issue #68), so it stays on. A non-loopback MCP_HOST
        # would get 421 for every request, so the check is turned off only for
        # the remote/Docker binding the operator opted into (issues #30, #33).
        mcp.settings.host = host
        mcp.settings.port = port
        if host not in _LOOPBACK_HOSTS:
            logging.warning(
                "MCP_HOST=%s is not a loopback address: DNS-rebinding protection is off and "
                "the server has no authentication. Anyone who can reach this port can read "
                "your Search Console data. Put it behind an authenticating proxy or a firewall.",
                host,
            )
            try:
                mcp.settings.transport_security.enable_dns_rebinding_protection = False
            except Exception:
                pass
        mcp.run(transport="sse")
    else:
        raise ValueError(
            f"Unknown MCP_TRANSPORT '{transport}'. "
            "Use 'stdio' (default) or 'sse'."
        )


if __name__ == "__main__":
    main()
