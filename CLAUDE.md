# CLAUDE.md

Context for AI coding assistants (Claude, Cursor, Copilot, etc.) working in this repo.

## What this is

MCP server that connects Google Search Console to AI assistants.
Single file: `gsc_server.py` (~1,670 lines). Built with FastMCP — no custom framework.

## Running locally

```bash
uv sync
uv run python gsc_server.py
```

## Auth

Two modes, tried in order:

1. **OAuth (default):** Place `client_secrets.json` in the repo root. On first run, a browser window opens for Google login. Token saved to `token.json` (gitignored), auto-refreshes when expired.
2. **Service account:** Set `GSC_CREDENTIALS_PATH` to the path of your service account JSON key file.

Set `GSC_SKIP_OAUTH=true` to force service account mode and skip OAuth entirely.

## Key environment variables

| Variable | Default | Description |
|---|---|---|
| `MCP_TRANSPORT` | `stdio` | Set to `sse` for remote/Docker/network use |
| `MCP_HOST` | `127.0.0.1` | Host to bind when `MCP_TRANSPORT=sse` |
| `MCP_PORT` | `3001` | Port to bind when `MCP_TRANSPORT=sse` |
| `GSC_DATA_STATE` | `all` | `all` = matches GSC dashboard; `final` = confirmed data only (2–3 day lag) |
| `GSC_ALLOW_DESTRUCTIVE` | `false` | Set `true` to enable `add_site`, `delete_site`, `delete_sitemap` (implies `GSC_ALLOW_WRITE`) |
| `GSC_ALLOW_WRITE` | `false` | Set `true` to enable `submit_sitemap` and request the write scope |
| `GSC_CREDENTIALS_PATH` | — | Path to service account JSON key file |
| `GSC_CREDENTIALS` | — | Raw service account JSON (alternative to the path; wins when both are set) |
| `GSC_OAUTH_CLIENT_SECRETS_FILE` | `client_secrets.json` | Path to OAuth client secrets file |
| `GSC_OAUTH_CLIENT_SECRETS` | — | Raw OAuth client secrets JSON (alternative to the file; wins when both are set) |
| `GSC_SKIP_OAUTH` | `false` | Set `true` to skip OAuth and use service account only |

## Adding a new tool

1. Add an `@mcp.tool()` decorated async function anywhere in `gsc_server.py`
2. Use `get_gsc_service()` for auth — it handles OAuth and service account automatically
3. Run the API call as `await _execute(request)`, never `request.execute()`.
   `google-api-python-client` is synchronous, so a bare `.execute()` inside an
   async tool holds the event loop for the whole HTTPS round trip and blocks
   every other tool call. `_execute` hands it to a worker thread via
   `asyncio.to_thread`. The exception is a *synchronous* helper that a tool
   already dispatches to a worker thread — `_inspect_single_url` and
   `_check_indexing_single_url` call `.execute()` directly and should keep doing
   so, since `await` is not valid in a `def`.
4. Return `json.dumps(result)` not formatted text strings (LLMs work better with structured data)
5. On failure, `return _tool_error(message)`. That sets MCP `isError` and keeps the
   message as written. Do not `return f"Error: ..."` (clients treat that as success)
   and do not `raise` (FastMCP prefixes the text with `Error executing tool <name>:`).
   Empty results ("no rows", "no sitemaps") stay plain strings. They are successful queries.

```python
@mcp.tool()
async def my_new_tool(site_url: str) -> str:
    """One-line description shown to the AI as the tool's purpose."""
    try:
        service = get_gsc_service()
        result = await _execute(service.someApi().someMethod(siteUrl=site_url))
        return json.dumps(result)
    except Exception as e:
        if "404" in str(e):
            return _tool_error(_site_not_found_error(site_url))
        return _tool_error(f"Error: {str(e)}")
```

Tools that change Search Console (add/delete site, submit/delete sitemap) take
`dry_run: bool = False` and go through `_guarded_write(...)`, which handles the dry-run
preview, the `GSC_ALLOW_WRITE` / `GSC_ALLOW_DESTRUCTIVE` guard (`requires="write"` or
`"destructive"`), and the `writes.log` audit line (next to
`TOKEN_FILE`). Put the real API call in a private `_name()` coroutine and pass it in.

## Running tests

```bash
pytest test_gsc_server.py -v
```

No credentials needed — all Google API calls are mocked with `unittest.mock`.

## Docker

```bash
docker build -t mcp-gsc .
docker run -e MCP_TRANSPORT=sse -e MCP_PORT=3001 \
  -v /path/to/client_secrets.json:/app/client_secrets.json \
  -p 3001:3001 mcp-gsc
```
