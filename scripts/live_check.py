"""Live read-only checklist against a real Search Console property over MCP stdio.

Uses your saved OAuth token (or GSC_CREDENTIALS_PATH). Sends no writes: write
tools are only called with dry_run=true, or without it only on versions whose
write guard blocks the call, and GSC_ALLOW_WRITE / GSC_ALLOW_DESTRUCTIVE are forced off.

Usage:
    python scripts/live_check.py SITE_URL /path/to/mcp-search-console [args...]
    python scripts/live_check.py sc-domain:example.com uv run --directory . mcp-search-console
"""
import asyncio
import json
import os
import sys
from datetime import date, timedelta

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def run(site: str, server_cmd: str, server_args: list[str]) -> int:
    failures = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  ({detail})" if detail else ""))
        if not ok:
            failures.append(name)

    env = {**os.environ, "GSC_ALLOW_DESTRUCTIVE": "false", "GSC_ALLOW_WRITE": "false"}
    params = StdioServerParameters(command=server_cmd, args=server_args, env=env)
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = (await session.list_tools()).tools
            names = {t.name for t in tools}
            supports_dry_run = {
                t.name for t in tools if "dry_run" in t.inputSchema.get("properties", {})
            }

            async def call(tool, args):
                result = await session.call_tool(tool, args)
                text = result.content[0].text if result.content else ""
                try:
                    return result, json.loads(text)
                except ValueError:
                    return result, text

            res, data = await call("list_properties", {})
            check("list_properties includes the site", not res.isError and site in json.dumps(data))
            properties = data.get("properties", []) if isinstance(data, dict) else []

            res, data = await call("get_search_analytics", {"site_url": site, "dimensions": "query"})
            ok = not res.isError and isinstance(data, dict)
            check("get_search_analytics by query", ok, "" if ok else str(data)[:200])
            if ok:
                cov, fresh = data.get("coverage"), data.get("freshness")
                check("  coverage present", cov is not None,
                      f"clicks_share={cov and cov['clicks_share']} total_clicks={cov and cov['total_clicks']}")
                check("  freshness present", fresh is not None, json.dumps(fresh))

            res, data = await call("get_search_analytics", {"site_url": site, "dimensions": "page"})
            top_page = data["rows"][0]["page"] if isinstance(data, dict) and data.get("rows") else None
            if isinstance(data, dict) and data.get("coverage"):
                check("get_search_analytics by page has the per-page note",
                      "per page" in data["coverage"]["note"],
                      f"impressions_share={data['coverage']['impressions_share']}")
            else:
                check("get_search_analytics by page", False, str(data)[:200])

            res, data = await call("get_advanced_search_analytics", {
                "site_url": site, "dimensions": "query", "filter_dimension": "country",
                "filter_operator": "equals", "filter_expression": "usa", "row_limit": 50,
            })
            check("get_advanced_search_analytics with country filter",
                  not res.isError and (isinstance(data, str) or "freshness" in data),
                  str(data)[:120] if isinstance(data, str) else f"coverage={data.get('coverage', {}).get('clicks_share')}")

            res, data = await call("get_performance_overview", {"site_url": site, "days": 28})
            check("get_performance_overview", not res.isError and isinstance(data, dict) and "freshness" in data,
                  json.dumps(data.get("freshness")) if isinstance(data, dict) else str(data)[:200])

            today = date.today()
            p1 = (today - timedelta(days=6), today)
            p2 = (today - timedelta(days=13), today - timedelta(days=7))
            res, data = await call("compare_search_periods", {
                "site_url": site,
                "period1_start": p1[0].isoformat(), "period1_end": p1[1].isoformat(),
                "period2_start": p2[0].isoformat(), "period2_end": p2[1].isoformat(),
            })
            check("compare_search_periods warns that only period 1 is partial",
                  not res.isError and isinstance(data, dict) and len(data.get("warnings", [])) == 1,
                  (data.get("warnings") or ["none"])[0][:160] if isinstance(data, dict) else str(data)[:200])
            if isinstance(data, dict) and "rows_capped" in data.get("period1", {}):
                items = data.get("comparison", [])
                check("  compare reports rows_capped and null positions for one-sided items",
                      all(i["position_diff"] is None for i in items if i["status"] != "both"),
                      f"rows_capped={data['period1']['rows_capped']}/{data['period2']['rows_capped']} "
                      f"statuses={sorted({i['status'] for i in items})} "
                      f"beyond_row_limit={data.get('beyond_row_limit_items')}")

            if top_page:
                res, data = await call("get_search_by_page_query", {"site_url": site, "page_url": top_page})
                ok = not res.isError and isinstance(data, dict)
                check("get_search_by_page_query on the top page", ok,
                      f"totals.clicks={data['totals']['clicks']} "
                      f"rows carry {data.get('coverage', {}).get('clicks_share')}"
                      if ok else str(data)[:200])
                res, data = await call("inspect_url_enhanced", {"site_url": site, "page_url": top_page})
                check("inspect_url_enhanced on the top page", not res.isError, str(data)[:100])
                outside = "https://not-a-real-site-xyz.com/page"
                res, data = await call("check_indexing_issues", {"site_url": site, "urls": f"{top_page}\n{outside}"})
                if isinstance(data, dict) and "inspection_failed" in data.get("summary", {}):
                    check("check_indexing_issues puts an uninspectable URL in inspection_failed",
                          data["summary"]["inspection_failed"] == 1
                          and data["issues"]["inspection_failed"][0].startswith(outside),
                          json.dumps(data["summary"]))

            if "diagnose_traffic_drop" in names:
                res, data = await call("diagnose_traffic_drop", {"site_url": site, "days": 28})
                ok = not res.isError and isinstance(data, dict)
                check("diagnose_traffic_drop", ok,
                      f"window {data['current']['start']}..{data['current']['end']}, "
                      f"clicks {data['change']['clicks_pct']}%, step_down={data['step_down']}, "
                      f"losing_pages={len(data['top_losing_pages'])}, inspected={len(data['index_check'])}"
                      if ok else str(data)[:200])

            res, data = await call("list_sitemaps_enhanced", {"site_url": site})
            check("list_sitemaps_enhanced", not res.isError, str(data)[:100])

            sitemap = f"https://{site.removeprefix('sc-domain:').rstrip('/').split('://')[-1]}/sitemap.xml"
            for tool in ("submit_sitemap", "delete_sitemap"):
                if tool not in supports_dry_run:
                    # Older versions ignore an unknown dry_run argument and would send the write.
                    print(f"SKIP  {tool} dry run (not in this version; not called)")
                    continue
                res, data = await call(tool, {"site_url": site, "sitemap_url": sitemap, "dry_run": True})
                check(f"{tool} dry run sends nothing",
                      not res.isError and isinstance(data, dict) and data.get("dry_run") is True,
                      str(data)[:160])

            res, caps = await call("get_capabilities", {})
            if "GSC_ALLOW_WRITE" in str(caps):
                # Only versions with the write guard: earlier ones would send the submit.
                res, data = await call("submit_sitemap", {"site_url": site, "sitemap_url": sitemap})
                check("submit_sitemap without GSC_ALLOW_WRITE is an isError result",
                      res.isError and "GSC_ALLOW_WRITE" in str(data), str(data)[:120])
            else:
                print("SKIP  submit_sitemap write guard (not in this version; not called)")

            if "get_ai_performance" in names:
                res, data = await call("get_ai_performance", {"site_url": site})
                ok = not res.isError and isinstance(data, dict) and "totals" in data
                check("get_ai_performance totals", ok, json.dumps(data.get("totals")) if ok else str(data)[:200])
                if ok:
                    check("  by_surface covers web, web_multimodal, discover",
                          set(data.get("by_surface", {})) == {"web", "web_multimodal", "discover"})
                res, data = await call("get_ai_performance", {"site_url": site, "dimensions": "page", "row_limit": 25})
                ok = not res.isError and isinstance(data, dict)
                check("get_ai_performance by page has no position field",
                      ok and '"position"' not in json.dumps(data.get("rows", [])),
                      f"rows={data.get('row_count')} coverage={data.get('coverage', {}).get('clicks_share')}"
                      if ok else str(data)[:200])
                res, data = await call("get_advanced_search_analytics", {
                    "site_url": site, "dimensions": "query", "scope": "generative_ai",
                })
                check("AI scope grouped by query is a validation error",
                      res.isError and "grouped by query" in str(data), str(data)[:120])
                res, data = await call("get_advanced_search_analytics", {
                    "site_url": site, "dimensions": "page", "scope": "generative_ai",
                    "countries": "usa,gbr,can", "row_limit": 25,
                })
                check("AI scope with countries: positions are null",
                      not res.isError and (isinstance(data, str)
                                           or all(r["position"] is None for r in data.get("rows", []))),
                      str(data)[:120] if isinstance(data, str) else f"rows={len(data.get('rows', []))}")
                res, data = await call("get_advanced_search_analytics", {
                    "site_url": site, "dimensions": "page", "search_type": "WEB_MULTIMODAL", "row_limit": 5,
                })
                check("WEB_MULTIMODAL search type", not res.isError
                      and (isinstance(data, str) or data.get("search_type") == "webMultimodal"), str(data)[:120])

                platforms = [p for p in properties if p.get("property_type") == "platform"]
                if platforms:
                    check("platform properties have a display_name",
                          all(p.get("display_name") for p in platforms),
                          ", ".join(p.get("display_name") or "?" for p in platforms))
                    platform_url = platforms[0]["site_url"]
                    res, data = await call("get_sitemaps", {"site_url": platform_url})
                    check("get_sitemaps on a platform property gives the platform message",
                          res.isError and "Not available for platform properties" in str(data), str(data)[:120])
                    res, data = await call("get_search_analytics", {"site_url": platform_url, "dimensions": "page"})
                    check("get_search_analytics on a platform property", not res.isError, str(data)[:120])
                else:
                    print("SKIP  platform property checks (none on this account)")
            else:
                print("SKIP  AI performance and platform property checks (not in this version)")

            res, data = await call("get_search_analytics", {"site_url": "sc-domain:not-a-real-site-xyz.com"})
            check("unknown property is an isError result", res.isError, str(data)[:120])

    print(f"\n{len(failures)} failed" if failures else "\nall live checks passed")
    return 1 if failures else 0


if __name__ == "__main__":
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    sys.exit(asyncio.run(run(sys.argv[1], sys.argv[2], sys.argv[3:])))
