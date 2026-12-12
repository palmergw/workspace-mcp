"""e2e.py URL TOKEN QUERIES N — N MCP clients at once, each searching its share of the queries in store 'b'.
The server's audit log has each search's own time (ms) and phases; e2e.sh reads them."""
import asyncio
import json
import sys
import time

import httpx2 as httpx
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.types import Implementation
url, tok, qs, n = sys.argv[1], sys.argv[2], json.load(open(sys.argv[3])), int(sys.argv[4])
async def agent(i, lat):
    http = httpx.AsyncClient(headers={"Authorization": f"Bearer {tok}"}, timeout=120)
    async with Client(streamable_http_client(url, http_client=http), client_info=Implementation(name="bench", version="1")) as s:
        for q, _ in qs[i::n]:
            t = time.perf_counter(); r = await s.call_tool("search", {"query": q, "stores": ["b"]}); lat.append(time.perf_counter() - t)
            assert not r.is_error, r.content
async def main():
    lat = []
    await asyncio.gather(*(agent(i, lat) for i in range(n)))
    lat.sort(); print(f"{n} clients: client-side median {lat[len(lat)//2]*1000:.0f} ms, p90 {lat[int(len(lat)*.9)]*1000:.0f} ms")
asyncio.run(main())
