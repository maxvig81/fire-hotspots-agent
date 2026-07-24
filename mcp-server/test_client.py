"""Smoke-test the running MCP server over streamable HTTP."""
import asyncio
import os

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

URL = os.environ.get("MCP_URL", "http://127.0.0.1:8000/mcp")
HEADERS = {"X-Tunnel-Skip-AntiPhishing-Page": "true"}


async def main() -> None:
    async with streamablehttp_client(URL, headers=HEADERS) as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()

            tools = await session.list_tools()
            print("TOOLS:")
            for t in tools.tools:
                ui = (t.meta or {}).get("ui") if t.meta else None
                print(f"  - {t.name}  ui={ui}")

            res = await session.list_resources()
            print("RESOURCES:", [(str(r.uri), r.mimeType) for r in res.resources])

            content = await session.read_resource("ui://fires/fire-map.html")
            html = content.contents[0]
            print("RESOURCE mime:", html.mimeType, "len:", len(html.text))
            print("  outline inlined:", '"rings"' in html.text)

            summary = await session.call_tool("get_fire_summary", {})
            print("SUMMARY structured:", summary.structuredContent)

            mp = await session.call_tool("show_fire_map", {"satellite": "Terra"})
            sc = mp.structuredContent or {}
            print("MAP count:", sc.get("count"), "first pt:", (sc.get("points") or [None])[0])
            print("MAP text:", mp.content[0].text[:120])

            lst = await session.call_tool("list_fire_hotspots", {"date": "2026-07-23", "limit": 3})
            print("LIST returned:", (lst.structuredContent or {}).get("returned"))


if __name__ == "__main__":
    asyncio.run(main())
