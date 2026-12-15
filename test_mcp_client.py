"""End-to-end MCP check: python test_mcp_client.py <MCP_URL> <AGENT_API_KEY>"""
import asyncio, sys
import httpx
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

url, key = sys.argv[1], sys.argv[2]

async def main():
    http = httpx.AsyncClient(headers={"Authorization": f"Bearer {key}"})
    async with Client(streamable_http_client(url, http_client=http)) as c:
        tools = await c.list_tools()
        print("tools:", [t.name for t in tools.tools])
        for name, args in [("get_sales_summary", {"days": 30}),
                           ("update_stock", {"sku": "SHT-001", "delta": 1}),
                           ("get_low_stock", {})]:
            r = await c.call_tool(name, args)
            text = r.content[0].text if r.content else ""
            print(name, "->", " ".join(text.split())[:150])
asyncio.run(main())
