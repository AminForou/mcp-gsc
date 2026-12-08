# Google Search Console MCP Server for SEOs

A Model Context Protocol (MCP) server that connects [Google Search Console](https://search.google.com/search-console/about) (GSC) to AI assistants, allowing you to analyze your SEO data through natural language conversations. Works with **Claude Desktop**, **Cursor**, **Codex CLI**, **Gemini CLI**, **Antigravity**, and any other MCP-compatible client.

> **Skip setup, get more.** A more advanced hosted version: one-click sign-in, GA4, Google Ads, SERP lookups, keyword research, and a lot more. Works with Claude, ChatGPT, Cursor, Grok, and any other MCP client.
> → Add it directly to [**Claude**](https://claude.ai/directory/5f1bcc22-6374-49e4-82a9-c8f770985dd2) or [**ChatGPT**](https://chatgpt.com/plugins/plugin_asdk_app_6adc088ed3c481919403284712bb0a17), or [**learn more**](https://www.advancedgsc.com/mcp?utm_source=github&utm_medium=readme&utm_campaign=mcp-gsc&utm_content=hero-callout) about the hosted version for SEO professionals.

---

## What's New

### [0.6.0] - December 2026
- **AI Overviews and AI Mode performance.** The new `get_ai_performance` tool shows the clicks and impressions your site gets from Google's AI features next to your overall search totals, with the AI share of each. It covers Web, Web multimodal and Discover, and can break the numbers down by page, country, device or date. Google's AI data starts on May 18, 2026.
- **AI scope on existing reports.** `get_advanced_search_analytics` and `compare_search_periods` take `scope="generative_ai"` to limit any report to AI features, for example to compare AI traffic month over month.
- **Creator profiles.** YouTube, Instagram, TikTok and X profiles added to Search Console (`sc-creator-profile:` properties) now show the platform and handle in `list_properties`, and the search analytics tools work on them. Sitemap, URL inspection and add/delete tools explain that they don't apply to these properties instead of returning a Google API error.
- **New search types and list filters.** `search_type` accepts `WEB_MULTIMODAL` and `GOOGLE_NEWS`. The new `countries` and `devices` parameters take a comma-separated list, such as `countries="usa,can,gbr"`.
- **Fix for tools that make several API calls at once.** `diagnose_traffic_drop` could stall and fail with an SSL error because parallel calls shared one connection. Each call now gets its own.
- **Behavior change:** rows that Google reports without a position (AI features, Discover, Google News) return `position: null` instead of `0`. See the [Changelog](#changelog) for details.

See the full version history in the [Changelog](#changelog) below.

---

## What Can This Do?

**Property Management**
- See all your GSC properties in one place
- Get verification details and ownership information
- Add or remove properties from your account

**Search Analytics & Reporting**
- Discover which queries bring visitors to your site
- Track impressions, clicks, and click-through rates
- Analyze performance trends and compare time periods
- See how much traffic comes from AI Overviews and AI Mode
- Report on YouTube, Instagram, TikTok and X creator profiles added to Search Console
- Visualize data with charts created by your AI assistant

**URL Inspection & Indexing**
- Check if specific pages have indexing problems
- See when Google last crawled your pages
- Inspect multiple URLs at once to identify patterns

**Sitemap Management**
- View all sitemaps and their status
- Submit new sitemaps
- Check for errors or warnings

---

## Available Tools

| Tool | What It Does | What You Need to Provide |
|------|-------------|--------------------------|
| `get_capabilities` | Lists all tools and shows auth status — call this first if unsure | Nothing |
| `list_properties` | Shows all your GSC properties | Nothing |
| `get_site_details` | Details about a specific site | Site URL |
| `get_search_analytics` | Top queries and pages with clicks, impressions, CTR, position | Site URL, time period |
| `get_performance_overview` | Summary of site performance | Site URL, time period |
| `compare_search_periods` | Compare performance between two time periods | Site URL, two date ranges |
| `get_search_by_page_query` | Search terms driving traffic to a specific page | Site URL, page URL |
| `get_advanced_search_analytics` | Analytics with filters by country, device, query, page; `scope="generative_ai"` for AI features only | Site URL |
| `get_ai_performance` | Clicks and impressions from AI Overviews and AI Mode next to overall search, with the AI share, by page, country, device or date | Site URL |
| `diagnose_traffic_drop` | One-call drop diagnosis: totals change, the day clicks stepped down, top losing pages and queries, index check on the biggest losers | Site URL |
| `inspect_url_enhanced` | Detailed crawl/index status for a URL | Site URL, page URL |
| `batch_url_inspection` | Inspect up to 10 URLs at once | Site URL, list of URLs |
| `check_indexing_issues` | Check multiple URLs for indexing problems | Site URL, list of URLs |
| `get_sitemaps` | Lists all sitemaps for a site | Site URL |
| `list_sitemaps_enhanced` | Detailed sitemap info including errors and warnings | Site URL |
| `manage_sitemaps` | Submit or delete sitemaps | Site URL, action |
| `reauthenticate` | Re-run the OAuth browser login (switch accounts) | Nothing |

*Ask your AI assistant to "call get_capabilities" for the full list of all 23 tools.*

Analytics results also include two context fields:

- **`coverage`:** the total for the same dates and filters, and the share of it the returned rows carry. Google leaves anonymized queries out of the rows and limits how many rows a query returns, so the rows can add up to less than the total.
- **`freshness`:** `settled_through` (the last day Google has finished processing) and whether the window includes partial days. `compare_search_periods` adds a warning when only one period includes partial days.

---

<div align="center">
  <a href="https://www.advancedgsc.com/mcp?utm_source=github&utm_medium=readme&utm_campaign=mcp-gsc&utm_content=banner">
    <img src="assets/banner-1.jpg" alt="Skip setup — try the hosted MCP server with one-click Google sign-in. Works in ChatGPT and Claude web. Includes GA4 and advanced SEO tools." width="800" style="margin: 20px 0; border-radius: 8px;">
  </a>
</div>

---

## Getting Started

### Step 1 — Set Up Google API Credentials

You need credentials before configuring any client. Pick one method:

#### Option A — OAuth (Recommended — uses your own Google account)

1. Go to [Google Cloud Console](https://console.cloud.google.com/) and create or select a project
2. [Enable the Search Console API](https://console.cloud.google.com/apis/library/searchconsole.googleapis.com)
3. Go to [Credentials](https://console.cloud.google.com/apis/credentials) → Create Credentials → **OAuth client ID**
4. Configure the OAuth consent screen, select **Desktop app**, click Create
5. Download the JSON file — save it somewhere permanent (e.g. `~/Documents/client_secrets.json`)

On first use, a browser window will open asking you to sign in to your Google account. After that, the token is saved and no browser interaction is needed again.

Clients that inline file contents (`{file:...}`, e.g. OpenCode) pass the same JSON through `GSC_OAUTH_CLIENT_SECRETS` instead of a path.

#### Option B — Service Account (For automation or team use)

1. Go to [Google Cloud Console](https://console.cloud.google.com/) and create or select a project
2. [Enable the Search Console API](https://console.cloud.google.com/apis/library/searchconsole.googleapis.com)
3. Go to [Credentials](https://console.cloud.google.com/apis/credentials) → Create Credentials → **Service Account**
4. Go to the Keys tab → Add Key → Create new key → JSON → Download
5. Save the file somewhere permanent (e.g. `~/Documents/service_account.json`)
6. Add the service account email to your GSC property: Search Console → Settings → Users and permissions → Add user → Full access

#### 🎥 Watch the step-by-step setup tutorial for this section

<div align="center">
  <a href="https://www.youtube.com/watch?v=vhIOoD7B8Ow">
    <img src="assets/seo-mcp-install-video-1.jpg" alt="GSC MCP Server Installation Guide 2026" width="600" style="margin: 20px 0; border-radius: 8px;">
  </a>
</div>

*Updated 2026 — covers the full installation process using the new uvx method, from setting up your Google credentials to your first successful query.*

---

### Step 2 — Installation

#### Claude Desktop: one-click install

1. Download `mcp-search-console-<version>.mcpb` from the [latest release](https://github.com/AminForou/mcp-gsc/releases/latest).
2. Double-click it (or drag it into Claude Desktop, under **Settings > Extensions**).
3. In the install dialog, choose your OAuth client secrets file from Step 1, or a service account key. Leave **Allow add/delete tools** off unless you need them.

Claude Desktop installs the Python dependencies for you. On first use a browser window opens for Google sign-in. Using another client (Cursor, Claude Code, Windsurf)? Use Option A below.

#### Option A — uvx (Recommended)

No cloning, no Python installation, no virtual environments. `uvx` downloads and runs the server automatically and keeps it up to date.

**Install uv** — open Terminal and run all three commands in order:

```bash
# 1. Download and install
curl -LsSf https://astral.sh/uv/install.sh | sh

# 2. Activate in the current Terminal session
source $HOME/.local/bin/env

# 3. Make it permanent for all future sessions
echo 'source $HOME/.local/bin/env' >> ~/.zshrc
```

Verify:
```bash
uv --version
```

> **Why all three commands?** The installer puts `uv` in `~/.local/bin`, but your already-open Terminal session doesn't know about that folder yet. Step 2 activates it immediately. Step 3 ensures every future Terminal window has it automatically.

Now configure your AI client:

---

**Claude Desktop**

Config file: `~/Library/Application Support/Claude/claude_desktop_config.json`

OAuth:
```json
{
  "mcpServers": {
    "gscServer": {
      "command": "/FULL/PATH/TO/uvx",
      "args": ["mcp-search-console"],
      "env": {
        "GSC_OAUTH_CLIENT_SECRETS_FILE": "/full/path/to/client_secrets.json"
      }
    }
  }
}
```

Service Account:
```json
{
  "mcpServers": {
    "gscServer": {
      "command": "/FULL/PATH/TO/uvx",
      "args": ["mcp-search-console"],
      "env": {
        "GSC_CREDENTIALS_PATH": "/full/path/to/service_account.json",
        "GSC_SKIP_OAUTH": "true"
      }
    }
  }
}
```

---

**Cursor**

Config file: `~/.cursor/mcp.json`

OAuth:
```json
{
  "mcpServers": {
    "gscServer": {
      "command": "/FULL/PATH/TO/uvx",
      "args": ["mcp-search-console"],
      "env": {
        "GSC_OAUTH_CLIENT_SECRETS_FILE": "/full/path/to/client_secrets.json"
      }
    }
  }
}
```

---

**Codex CLI**

Config file: `~/.codex/config.toml`

OAuth:
```toml
[mcp_servers.gscServer]
command = "/FULL/PATH/TO/uvx"
args = ["mcp-search-console"]
enabled = true
env = { GSC_OAUTH_CLIENT_SECRETS_FILE = "/full/path/to/client_secrets.json" }
```

Service Account:
```toml
[mcp_servers.gscServer]
command = "/FULL/PATH/TO/uvx"
args = ["mcp-search-console"]
enabled = true
env = { GSC_CREDENTIALS_PATH = "/full/path/to/service_account.json", GSC_SKIP_OAUTH = "true" }
```

---

> **Finding your uvx path:** On macOS/Linux run `which uvx` in Terminal after installing uv (typically `/Users/YOUR_NAME/.local/bin/uvx`). On Windows, run `Get-Command uvx | Select-Object -ExpandProperty Source` in PowerShell (or `where uvx` in cmd) — it's usually `C:\Users\YOUR_NAME\.local\bin\uvx.exe`. Replace `/FULL/PATH/TO/uvx` in the configs above with that path.
>
> **Why the full path?** GUI apps like Claude Desktop and Cursor launch without reading your shell config (`~/.zshrc`), so they don't know about `~/.local/bin`. Using the full path guarantees it works regardless of how the app is launched. If you see a `spawn uvx ENOENT` error, this is the fix.

After saving the config, **fully quit the app (`Cmd+Q`) and reopen it**.

For OAuth: on first use, a browser window will open automatically for login. After that, the token is cached and you won't be asked again.

---

#### Option B — Clone (Advanced)

**Prefer a video walkthrough for this method?** The tutorial below covers the clone install path step by step — virtual environment setup, dependencies, and config:

<div align="center">
  <a href="https://youtu.be/PCWsK5BgSd0">
    <img src="assets/gsc-mcp-seo-video-2.jpg" alt="Google Search Console API Setup Tutorial" width="600" style="margin: 20px 0; border-radius: 8px;">
  </a>
</div>

Use this if you want to modify the code or run a specific local version. This method uses the video tutorial above for the credential setup steps.

> **Requires Python 3.11+.** This server will not start on Python 3.10 or older — and when it's launched by a GUI client like Claude Desktop, it fails silently (no tools appear and no log file is written). Check your version with `python --version`. If it's below 3.11, install [Python 3.11 or newer](https://www.python.org/downloads/) and recreate your virtual environment. The uvx method (Option A) avoids this entirely by managing the Python version for you, so it's the recommended path on Windows.

**Clone the repo:**
```bash
git clone https://github.com/AminForou/mcp-gsc.git
cd mcp-gsc
```

Or download the ZIP from the green Code button at the top of this page and unzip it.

**Set up the environment:**
```bash
uv venv .venv
uv pip install -r requirements.txt
```

**Configure your AI client** (Claude Desktop example):

OAuth:
```json
{
  "mcpServers": {
    "gscServer": {
      "command": "/full/path/to/mcp-gsc/.venv/bin/python",
      "args": ["/full/path/to/mcp-gsc/gsc_server.py"],
      "env": {
        "GSC_OAUTH_CLIENT_SECRETS_FILE": "/full/path/to/client_secrets.json"
      }
    }
  }
}
```

Service Account:
```json
{
  "mcpServers": {
    "gscServer": {
      "command": "/full/path/to/mcp-gsc/.venv/bin/python",
      "args": ["/full/path/to/mcp-gsc/gsc_server.py"],
      "env": {
        "GSC_CREDENTIALS_PATH": "/full/path/to/service_account.json",
        "GSC_SKIP_OAUTH": "true"
      }
    }
  }
}
```

Mac path examples:
- Python: `/Users/yourname/Documents/mcp-gsc/.venv/bin/python`
- Script: `/Users/yourname/Documents/mcp-gsc/gsc_server.py`

---

### Step 3 — Test

Ask your AI assistant: **"List my GSC properties"**

If you see your properties — it's working. If not, ask: **"Call get_capabilities"** to see auth status and diagnose the issue.

---

## Environment Variables Reference

| Variable | Required | Default | Description |
|---|---|---|---|
| `GSC_OAUTH_CLIENT_SECRETS` | OAuth only | — | OAuth client secrets JSON, supplied via file substitution: `{file:~/Documents/client_secrets.json}`. Needs client support. |
| `GSC_OAUTH_CLIENT_SECRETS_FILE` | OAuth only | — | Absolute path to your OAuth client secrets JSON. Always required when using `uvx`. `GSC_OAUTH_CLIENT_SECRETS` wins when both are set. |
| `GSC_CREDENTIALS_PATH` | Service account only | — | Absolute path to your service account JSON key. Always required when using `uvx`. |
| `GSC_CREDENTIALS` | No | — | The service account JSON key itself instead of a path, for clients that can inline a file (e.g. OpenCode's `{file:...}`). Wins over `GSC_CREDENTIALS_PATH` when both are set |
| `GSC_SKIP_OAUTH` | No | `false` | Set to `"true"` to force service account auth and skip OAuth entirely |
| `GSC_DATA_STATE` | No | `"all"` | `"all"` matches the GSC dashboard. `"final"` returns only confirmed data (2–3 day lag). |
| `GSC_ALLOW_DESTRUCTIVE` | No | `false` | Set to `"true"` to enable add/delete site and delete sitemap tools |
| `GSC_ALLOW_WRITE` | No | `false` | Set to `"true"` to enable `submit_sitemap` (requests the write scope) without enabling the add/delete tools. Implied by `GSC_ALLOW_DESTRUCTIVE=true` |
| `GSC_CREDENTIALS_PATH` file types | — | — | Besides service account keys, accepts any credentials file google-auth can load, e.g. the `impersonated_service_account` file written by `gcloud auth application-default login --impersonate-service-account=SA_EMAIL`. Useful when your organization blocks key creation (`iam.disableServiceAccountKeyCreation`) |
| Keyless / ADC fallback | — | — | When OAuth and explicit `GSC_CREDENTIALS*` options are absent, automatically falls back to Application Default Credentials (`google.auth.default`), supporting Workload Identity Federation, GCE/Cloud Run/GKE metadata, `GOOGLE_APPLICATION_CREDENTIALS`, and `gcloud auth application-default login` |

---

## Cursor Marketplace

One-click install available — search for `mcp-search-console` in the Cursor Marketplace.

After installing, configure your credentials (see Step 1 above) then use the bundled skills directly in Cursor Agent chat:

| Skill | How to invoke | What it does |
|---|---|---|
| `seo-weekly-report` | *"Run the SEO weekly report for example.com"* | Full 28-day performance summary with period-over-period comparison and top queries |
| `cannibalization-check` | *"Check for keyword cannibalization on example.com"* | Finds queries where multiple pages compete; recommends which to keep |
| `indexing-audit` | *"Audit indexing for my top pages"* | Batch-inspects top 20 pages and returns a prioritized fix list |
| `content-opportunities` | *"Find content opportunities for example.com"* | Surfaces position-11-20 queries with high impressions and low CTR |

---

## Sample Prompts

| Tool | Sample Prompt |
|------|--------------|
| `list_properties` | "List all my GSC properties and tell me which ones have the most pages indexed." |
| `get_search_analytics` | "Show me the top 20 search queries for mywebsite.com in the last 30 days, highlight any with CTR below 2%, and suggest title improvements." |
| `get_performance_overview` | "Create a visual performance overview of mywebsite.com for the last 28 days, identify any unusual drops or spikes, and explain possible causes." |
| `check_indexing_issues` | "Check these pages for indexing issues: mywebsite.com/product, mywebsite.com/services, mywebsite.com/about" |
| `inspect_url_enhanced` | "Do a comprehensive inspection of mywebsite.com/landing-page and give me actionable recommendations." |
| `compare_search_periods` | "Compare my site's performance between January and February. What queries improved the most?" |
| `get_advanced_search_analytics` | "Analyze queries with high impressions but positions below 10, filtered to mobile traffic in the US only." |
| `get_ai_performance` | "How much of my traffic comes from AI Overviews and AI Mode? Which pages get the most AI impressions?" |

---

## Troubleshooting

### `spawn uvx ENOENT` or `command not found: uvx`

Your AI client can't find `uvx`. Use the full path instead of just `uvx`:

```bash
# Find your full path (macOS/Linux):
which uvx
# Typically: /Users/YOUR_NAME/.local/bin/uvx
```

```powershell
# Find your full path (Windows PowerShell):
Get-Command uvx | Select-Object -ExpandProperty Source
# Typically: C:\Users\YOUR_NAME\.local\bin\uvx.exe
```

Replace `"command": "uvx"` with the full path (e.g. `"command": "/Users/YOUR_NAME/.local/bin/uvx"`) in your config.

### `uv --version` gives "command not found" right after installing

The installer updates `~/.local/bin` but your current Terminal session doesn't see it yet. Run:

```bash
source $HOME/.local/bin/env
```

Then add it permanently:
```bash
echo 'source $HOME/.local/bin/env' >> ~/.zshrc
```

### Authentication failed / credentials file not found

Make sure you are using the **absolute path** to your credentials file — not a relative path, not `~/`. Example:
```
/Users/yourname/Documents/client_secrets.json   ✅
~/Documents/client_secrets.json                 ✅
client_secrets.json                              ❌
```

If your client substitutes `{file:...}` with the file contents, pass the JSON through `GSC_OAUTH_CLIENT_SECRETS` instead of `GSC_OAUTH_CLIENT_SECRETS_FILE`.

### MCP only works in Claude Desktop app, not the website

The MCP server runs locally on your machine. It only works in the **Claude Desktop app** (downloaded from [claude.ai/download](https://claude.ai/download)), not in the claude.ai browser interface.

### AI Client Configuration Issues

1. Make sure all file paths in your config are correct absolute paths
2. Fully quit (`Cmd+Q`) and reopen the app after any config change — just closing the window is not enough
3. Ask your AI assistant to "call get_capabilities" — it will report the exact auth status and error

---

## Safety: Write and Destructive Operations

By default the server is read-only: it requests the `webmasters.readonly` scope and every tool that changes Search Console is disabled.

To submit sitemaps without enabling anything that deletes, set:

```json
"GSC_ALLOW_WRITE": "true"
```

To also enable `add_site`, `delete_site`, and `delete_sitemap` (this implies `GSC_ALLOW_WRITE`):

```json
"GSC_ALLOW_DESTRUCTIVE": "true"
```

Turning either flag on switches the server to the write scope, so you will be asked to sign in again once.

Every tool that changes Search Console (`add_site`, `delete_site`, `submit_sitemap`, `delete_sitemap`, and `manage_sitemaps` submit/delete) also has these safeguards:

- **Dry run:** pass `dry_run: true` to get the exact request (HTTP method and URL) without sending it. It works even when writes are disabled, so the assistant can show you the change before you turn them on.
- **Write log:** every attempt (sent, dry run, blocked, skipped, or failed) is appended as one JSON line to `writes.log`, in the same folder as `token.json` (`~/Library/Application Support/mcp-gsc/` on macOS, `~/.config/mcp-gsc/` on Linux, `%LOCALAPPDATA%\mcp-gsc\mcp-gsc\` on Windows, or `GSC_CONFIG_DIR`).
- **No repeat sitemap submits:** submitting the same sitemap again within 24 hours of a successful submit is skipped with a note, since Google recrawls on its own schedule. Pass `force: true` to send it anyway.

---

## Remote Deployment & Docker (Advanced)

The standard setup runs the server locally. This section is only for users who want to run it on a remote server or in a container.

### HTTP Transport

```bash
MCP_TRANSPORT=sse MCP_HOST=0.0.0.0 MCP_PORT=3001 python gsc_server.py
```

| Variable | Default | Description |
|---|---|---|
| `MCP_TRANSPORT` | `stdio` | Set to `sse` for network/remote use |
| `MCP_HOST` | `127.0.0.1` | Host to bind |
| `MCP_PORT` | `3001` | Port to bind |

> **Warning:** the HTTP transport has no authentication. With the default `MCP_HOST=127.0.0.1`, DNS-rebinding protection stays on, so web pages you visit cannot reach the server through your browser. Binding any other address (such as `0.0.0.0`) turns that protection off and lets anyone who can reach the port read your Search Console data, and use any write tools you have enabled. Only do this behind a firewall or an authenticating reverse proxy.

### Docker

```bash
docker build -t mcp-gsc .

docker run \
  -e MCP_TRANSPORT=sse \
  -e MCP_HOST=0.0.0.0 \
  -e MCP_PORT=3001 \
  -e GSC_CREDENTIALS_PATH=/app/credentials.json \
  -v /path/to/credentials.json:/app/credentials.json \
  -p 3001:3001 \
  mcp-gsc
```

---

## Related Tools

**[Advanced GSC Visualizer](https://www.advancedgsc.com/?utm_source=github&utm_medium=readme&utm_campaign=mcp-gsc&utm_content=related-tools)** — A Chrome extension (14,000+ users) with interactive charts, one-click export of up to 25,000 rows, keyword cannibalization detection, and an AI assistant — all directly inside Google Search Console. Built by the same author. [Install from the Chrome Web Store →](https://chromewebstore.google.com/detail/advanced-gsc-visualizer/cdiccpnglfpnclonhpchpaaoigfpieel)

---

## Contributing

Found a bug or have an idea for improvement? Open an issue or submit a pull request on GitHub.

Thanks to everyone who has reported issues and contributed fixes, including
[@patrickweh](https://github.com/patrickweh), [@remotesensei](https://github.com/remotesensei),
[@JKdreaming](https://github.com/JKdreaming), and [@kuldiph](https://github.com/kuldiph).

---

## License

MIT License. See the [LICENSE](LICENSE) file for details.

---

## Changelog

### [0.6.0] - December 2026

New:
- New `get_ai_performance` tool: clicks, impressions and CTR from Google's AI features (AI Overviews and AI Mode) next to the overall totals for the same dates, with `ai_share_clicks` and `ai_share_impressions`. Without `dimensions` it returns totals plus a `by_surface` breakdown for Web, Web multimodal and Discover. With `dimensions` (page, country, device, date) it returns joined rows and `coverage`. Takes `search_type`, `countries` and `devices`.
- `get_advanced_search_analytics` and `compare_search_periods` take `scope` (`overall` or `generative_ai`). Google reports AI data by page, country, device and date only, without queries or positions, so grouping or filtering by query or search appearance with the AI scope returns an error that says so. A date range before 2026-05-18, when Google's AI data starts, gets a note or warning.
- `compare_search_periods` takes `search_type`.
- `search_type` accepts `WEB_MULTIMODAL` and `GOOGLE_NEWS` (case-insensitive; `WEBMULTIMODAL` and `web multimodal` also work). Requests now send Google's `type` field instead of the deprecated `searchType`.
- `get_advanced_search_analytics`, `compare_search_periods` and `get_ai_performance` take `countries` (3-letter codes, such as `usa,can`) and `devices` (`DESKTOP`, `MOBILE`, `TABLET`), sent as Google's filter lists. Setting the same dimension in a filter and a list returns an error.
- Creator profiles (`sc-creator-profile:` properties for YouTube, Instagram, TikTok and X): `list_properties` and `get_site_details` return `property_type` (`domain`, `url_prefix` or `platform`), and for platforms `platform`, `handle` and `display_name` (such as "YouTube @handle"). Search analytics tools work on them. Sitemap, URL inspection, `add_site` and `delete_site` return a clear error for these properties, and `diagnose_traffic_drop` skips its index check with a note.

Fixes:
- API calls that run in parallel (`diagnose_traffic_drop`, `get_ai_performance`) each use their own HTTP connection. They shared one before, which is not thread-safe and could stall and fail with an SSL "record layer failure".

Behavior changes:
- Rows without a position (the AI scope, Discover, Google News) return `position: null` instead of `0`, and sorting by position puts them last.
- `get_advanced_search_analytics` returns `search_type` as the value sent to Google (such as `web` or `webMultimodal`) instead of echoing the input.

### [0.5.0] — December 2026

New:
- Analytics tools (`get_search_analytics`, `get_advanced_search_analytics`, `get_search_by_page_query`) return `coverage`: the total for the same dates and filters, from a query without dimensions, and the share of it the returned rows carry.
- `get_search_analytics`, `get_advanced_search_analytics`, `get_search_by_page_query`, `get_performance_overview`, and `compare_search_periods` return `freshness`: `settled_through` (the last day Google has finished processing) and whether the window includes partial days. `compare_search_periods` warns when only one period includes partial days.
- New `diagnose_traffic_drop` tool: compares the last `days` with the window before, finds the day clicks stepped down, lists the top losing pages and queries, and inspects the biggest losing pages.
- Claude Desktop extension (`.mcpb`), attached to each GitHub release.
- Write tools (`add_site`, `delete_site`, `submit_sitemap`, `delete_sitemap`, `manage_sitemaps`) take `dry_run`, which returns the exact request without sending it. Every attempt is appended to `writes.log` next to `token.json`. Submitting the same sitemap again within 24 hours is skipped unless `force=true`.
- `GSC_ALLOW_WRITE=true` enables `submit_sitemap` and requests the write scope without enabling `add_site`, `delete_site`, or `delete_sitemap`. `GSC_ALLOW_DESTRUCTIVE=true` still enables everything. The Claude Desktop extension has a matching toggle. (#71; thanks [@erickOz](https://github.com/erickOz))
- `GSC_CREDENTIALS` takes a service account JSON key directly, for clients that can inline a file (such as OpenCode's `{file:...}`). It wins over `GSC_CREDENTIALS_PATH`. (Fixes #63 via #65; thanks [@rozsazoltan](https://github.com/rozsazoltan))
- `GSC_OAUTH_CLIENT_SECRETS` takes the OAuth client secrets JSON directly. (Fixes #66 via #67; thanks [@rozsazoltan](https://github.com/rozsazoltan))
- `GSC_CREDENTIALS_PATH` accepts any credentials file google-auth can load, such as the keyless `impersonated_service_account` file from `gcloud auth application-default login --impersonate-service-account`. Useful when your organization blocks service account keys. (#72; thanks [@erickOz](https://github.com/erickOz); partly addresses #37)

Security:
- `token.json` is written as `0600` (owner only), atomically, and tokens left world-readable by older versions are tightened at startup. The default config folder is `0700` and `writes.log` is `0600`. (Fixes #70; thanks [@pzr21](https://github.com/pzr21))
- With `MCP_TRANSPORT=sse`, DNS-rebinding protection now stays on when `MCP_HOST` is a loopback address, so a web page cannot reach the server through your browser. It is turned off only for other hosts, with a startup warning. The README now says the HTTP transport has no authentication. (Fixes #68; thanks [@pzr21](https://github.com/pzr21))
- Error messages about a bad credential path are shortened, so a whole JSON key passed by mistake is not echoed into client logs. (#64; thanks [@rozsazoltan](https://github.com/rozsazoltan))

Fixes:
- `compare_search_periods`: an item missing from one period has a `null` position there and a `null` `position_diff`, instead of a placeholder position of 0 that turned dropped queries into ranking gains. Each item has a `status` (`both`, `new`, or `lost`). (Fixes #79; thanks [@michsko544](https://github.com/michsko544))
- `compare_search_periods` reads up to 25,000 rows per period (was 1,000) and reports `rows_capped` for each. Items missing from a period that hit the limit are counted in `beyond_row_limit_items` and kept out of the ranking, since their change is unknown. (Fixes #76; thanks [@michsko544](https://github.com/michsko544))
- `check_indexing_issues`: URLs that could not be inspected (quota, permission, or timeout errors) go to a new `inspection_failed` list and count, instead of being reported as not indexed. (Fixes #77; thanks [@michsko544](https://github.com/michsko544))
- `get_performance_overview`: the daily trend no longer drops the last day. The date range is inclusive, so it now asks for `days + 1` rows. (Fixes #75; thanks [@michsko544](https://github.com/michsko544))
- `get_search_by_page_query`: totals come from a query for the whole page instead of a sum of the returned rows, and a page whose queries are all anonymized returns those totals with empty `rows` and a note, instead of "no data". (Fixes #78; thanks [@michsko544](https://github.com/michsko544))

Breaking:
- `submit_sitemap` (and `manage_sitemaps` submit) now return an error unless `GSC_ALLOW_WRITE=true` or `GSC_ALLOW_DESTRUCTIVE=true`. Before, it was allowed without a flag but failed with a 403 on the default read-only scope.
- `get_sitemaps` renames `indexed_urls` to `submitted_urls`. The value was always the number of URLs submitted in the sitemap, not the number indexed. (Fixes #74; thanks [@michsko544](https://github.com/michsko544))

### [0.4.3] — December 2026
- Tool failures now return an MCP result with `isError: true` instead of a successful result whose text starts with "Error". The hand-written message is kept as is (no `Error executing tool <name>:` prefix). This covers API errors, 404 property guidance, invalid arguments, the URL batch limit, and the destructive-tool safety guard. Empty results ("no rows", "no sitemaps") stay successful. (Fixes #53; thanks [@kuldiph](https://github.com/kuldiph))
- `reauthenticate` no longer deletes the token before the new sign-in. It used to remove `token.json` first, so a missing OAuth client secrets file or an abandoned browser login left the user signed out. The token is now overwritten only after the flow succeeds.
- The test suite now uses a temporary `GSC_CONFIG_DIR`. Previously the `reauthenticate` error test deleted the developer's real token file on every run.

### [0.4.2] — November 2026
- Fixed OAuth for read-only tokens: the server now requests only the scope the enabled tools need (`webmasters.readonly` by default, the write scope only when `GSC_ALLOW_DESTRUCTIVE=true`) and loads an existing token with its granted scope, so a `webmasters.readonly` token refreshes instead of failing with `invalid_scope`. A failed refresh (or an unreadable token file) no longer deletes the token file — a transient error must not destroy a working credential. (Fixes #56; thanks [@christian-fastcorp](https://github.com/christian-fastcorp))
- Blocking `google-api-python-client` calls now run off the event loop via a worker thread (`_execute`), so a slow request no longer stalls other concurrent tool calls. (Fixes #52; thanks [@kuldiph](https://github.com/kuldiph))
- Fixed `get_advanced_search_analytics` pagination when `row_limit` exceeds the API cap of 25,000: `has_more` and `next_start_row` now use the effective capped limit instead of the requested one, so the next page is no longer dropped. (Fixes #62; thanks [@dajiaohuang](https://github.com/dajiaohuang))
- Optional tool arguments annotated `str | None = None` now accept an explicit `null` from clients that send the advertised default, instead of failing argument validation. (Fixes #58; thanks [@vishalhabib99](https://github.com/vishalhabib99))
- Raised the `mcp[cli]` dependency floor to `>=1.27.2` (keeping the `<2.0.0` cap from 0.3.3) to clear four published MCP SDK advisories. (Fixes #40; thanks [@prateekparshwa](https://github.com/prateekparshwa))

### [0.4.1] — September 2026
- `check_indexing_issues` now inspects URLs concurrently (same fix as #31), avoiding timeouts on full 10-URL batches against `sc-domain:*` properties. (Fixes #55; thanks [@kuldiph](https://github.com/kuldiph))
- Removed a leftover `orderBy` from `get_search_by_page_query` — a dead field the Search Analytics API ignores, matching the #54 cleanup. (Fixes #55; thanks [@kuldiph](https://github.com/kuldiph))

### [0.4.0] — September 2026
- Fixed rich-result issue reporting in `inspect_url_enhanced` and `batch_url_inspection` — issues are read from `detectedItems[].items[].issues[]` (`issueMessage`), the key the API actually returns, so problems are no longer silently dropped. (Fixes #46, #48; thanks [@patrickweh](https://github.com/patrickweh))
- `batch_url_inspection` now inspects URLs concurrently, so full 10-URL batches complete within the client timeout even on slower `sc-domain:*` properties. (Fixes #31; thanks [@remotesensei](https://github.com/remotesensei))
- `compare_search_periods` now computes deltas as Period 1 relative to Period 2 (Period 2 as the percentage baseline, positive = Period 1 better), with the direction documented. (Fixes #42; thanks [@JKdreaming](https://github.com/JKdreaming))
- `get_advanced_search_analytics` applies `sort_by`/`sort_direction` client-side instead of sending an `orderBy` the Search Analytics API ignores. (Fixes #54; thanks [@kuldiph](https://github.com/kuldiph))
- Replaced three bare `except:` clauses with `except Exception:` so `KeyboardInterrupt`/`SystemExit` are no longer swallowed. (Fixes #53; thanks [@kuldiph](https://github.com/kuldiph))
- **Breaking:** `batch_url_inspection` renames the per-URL `verdict` field to `index_verdict`.

### [0.3.3] — July 2026
- Pinned `mcp[cli]>=1.3.0,<2.0.0`. The `mcp` SDK 2.0.0 removed `mcp.server.fastmcp`, breaking all fresh `uvx` installs with `ModuleNotFoundError`. Capping below 2.0 restores working installs. (Fixes #41)

### [0.3.2] — April 2026
- **OAuth browser flow fixed for uvx** — removed `isatty` block that prevented the OAuth browser window from opening when running as an MCP subprocess on macOS. OAuth + `uvx` now works out of the box.
- **`get_capabilities` tool** — returns all available tools grouped by category plus live auth status in one call.
- **Better auth error messages** — all tools now explicitly tell you to call `reauthenticate` when credentials are missing or expired.
- **Improved `list_properties` description** — better semantic tool discovery in clients that use lazy tool loading.

### [0.3.1] — April 2026
- Fixed `list_properties` masking real auth errors; fail-fast on missing credentials.

### [0.3.0] — April 2026
- Cursor Marketplace plugin with 4 bundled SEO skills
- Stable token storage in platform user config dir (survives `uvx` upgrades)
- Structured JSON output for all data tools
- 39 unit tests

### [0.2.2] — April 2026
- Safety mode for destructive tools (disabled by default)
- HTTP/SSE transport for remote deployments
- Dockerfile

### [0.2.1] — March 2026
- `reauthenticate` tool for switching Google accounts
- Fixed sitemap TypeError crash
- Fixed domain property 404 errors

### [0.2.0] — March 2026
- `dataState: "all"` by default (matches GSC dashboard)
- Flexible `row_limit` parameter (up to 500)
- Multi-dimension filtering for advanced analytics

### [0.1.0] — March 2025
- 19 tools covering property management, search analytics, URL inspection, and sitemap management
- OAuth and service account authentication
