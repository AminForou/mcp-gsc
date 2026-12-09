"""End-to-end check of an installed mcp-gsc server over real MCP stdio.

Needs no Google credentials: the server is started with an empty config dir and a
service-account path that does not exist, so every Google call fails at auth. What
this checks is the MCP surface itself: the handshake, the tool list and schemas,
that failures come back with isError set and the hand-written message, and that a
write dry run previews the request without touching Google.

Usage:
    python scripts/e2e_check.py /path/to/venv/bin/mcp-search-console
    python scripts/e2e_check.py uv run --directory /path/to/unpacked-mcpb gsc_server.py
"""
import asyncio
import json
import os
import sys
import tempfile

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

MIN_TOOLS = 21


async def run(server_cmd: str, server_args: list[str]) -> int:
    failures = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  ({detail})" if detail and not ok else ""))
        if not ok:
            failures.append(name)

    with tempfile.TemporaryDirectory() as config_dir:
        env = {
            **os.environ,
            "GSC_CONFIG_DIR": config_dir,
            "GSC_SKIP_OAUTH": "true",
            "GSC_CREDENTIALS_PATH": os.path.join(config_dir, "missing-key.json"),
            "GSC_ALLOW_DESTRUCTIVE": "false",
        }
        env.pop("GSC_OAUTH_CLIENT_SECRETS_FILE", None)
        params = StdioServerParameters(command=server_cmd, args=server_args, env=env)

        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                init = await session.initialize()
                check("handshake", init.serverInfo is not None)

                tools = (await session.list_tools()).tools
                names = {t.name for t in tools}
                check(f"at least {MIN_TOOLS} tools listed", len(tools) >= MIN_TOOLS, f"got {len(tools)}")
                check(
                    "every input schema is an object",
                    all(t.inputSchema.get("type") == "object" for t in tools),
                )

                async def expect_error(label, tool, args, contains):
                    if tool not in names:
                        check(label, False, f"tool {tool} missing")
                        return
                    result = await session.call_tool(tool, args)
                    text = result.content[0].text if result.content else ""
                    check(
                        label,
                        result.isError and contains in text and "Error executing tool" not in text,
                        f"isError={result.isError} text={text[:120]!r}",
                    )

                await expect_error(
                    "bad credentials path is an error naming the env var",
                    "list_properties", {}, "GSC_CREDENTIALS_PATH",
                )
                await expect_error(
                    "add_site blocked by safety guard",
                    "add_site", {"site_url": "https://example.com/"}, "Safety",
                )
                await expect_error(
                    "delete_site blocked by safety guard",
                    "delete_site", {"site_url": "https://example.com/"}, "Safety",
                )
                await expect_error(
                    "analytics failure is an error",
                    "get_search_analytics", {"site_url": "sc-domain:example.com"}, "Error",
                )
                await expect_error(
                    "batch inspection failure is an error",
                    "batch_url_inspection",
                    {"site_url": "sc-domain:example.com", "urls": "https://example.com/"},
                    "Error",
                )
                await expect_error(
                    "unknown manage_sitemaps action is an error",
                    "manage_sitemaps", {"site_url": "sc-domain:example.com", "action": "explode"},
                    "Invalid action",
                )

                caps = await session.call_tool("get_capabilities", {})
                check("get_capabilities succeeds without auth", not caps.isError)

                if "get_ai_performance" in names:
                    schemas = {t.name: set(t.inputSchema.get("properties", {})) for t in tools}
                    expected_params = {
                        "get_ai_performance": {"site_url", "dimensions", "search_type", "countries", "devices"},
                        "get_advanced_search_analytics": {"scope", "countries", "devices", "search_type"},
                        "compare_search_periods": {"scope", "countries", "devices", "search_type"},
                    }
                    for tool, params in expected_params.items():
                        check(f"{tool} schema has {', '.join(sorted(params))}",
                              params <= schemas.get(tool, set()),
                              f"missing {sorted(params - schemas.get(tool, set()))}")
                    platform = "sc-creator-profile:youtube.com/channel/abc"
                    for tool, args in (
                        ("get_sitemaps", {"site_url": platform}),
                        ("inspect_url_enhanced", {"site_url": platform, "page_url": "https://youtube.com/watch?v=1"}),
                        ("submit_sitemap", {"site_url": platform, "sitemap_url": "https://x/s.xml", "dry_run": True}),
                    ):
                        await expect_error(f"{tool} refuses a platform property",
                                           tool, args, "Not available for platform properties")
                    await expect_error("AI performance by query is a validation error",
                                       "get_ai_performance", {"site_url": "sc-domain:example.com", "dimensions": "query"},
                                       "grouped by query")
                    await expect_error("unknown search type is an error",
                                       "get_advanced_search_analytics",
                                       {"site_url": "sc-domain:example.com", "search_type": "shopping"},
                                       "WEB_MULTIMODAL")
                else:
                    print("SKIP  AI performance and platform property checks (not in this version)")

                delete_sitemap_tool = next((t for t in tools if t.name == "delete_sitemap"), None)
                if delete_sitemap_tool and "dry_run" in delete_sitemap_tool.inputSchema.get("properties", {}):
                    preview = await session.call_tool("delete_sitemap", {
                        "site_url": "sc-domain:example.com",
                        "sitemap_url": "https://example.com/sitemap.xml",
                        "dry_run": True,
                    })
                    text = preview.content[0].text if preview.content else ""
                    try:
                        data = json.loads(text)
                    except ValueError:
                        data = {}
                    check(
                        "delete_sitemap dry run previews without auth or the destructive flag",
                        not preview.isError and data.get("dry_run") is True
                        and data.get("request", {}).get("method") == "DELETE",
                        text[:200],
                    )
                else:
                    print("SKIP  delete_sitemap dry run (not in this version)")

    print(f"\n{len(failures)} failed" if failures else "\nall checks passed")
    return 1 if failures else 0


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    sys.exit(asyncio.run(run(sys.argv[1], sys.argv[2:])))
