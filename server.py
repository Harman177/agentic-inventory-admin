"""MCP server for the Agentic Inventory Admin.

Every tool calls the backend's /agent/v1 API as the *calling agent*, so the
backend's scope checks, rate limits and audit log apply unchanged. The MCP layer
adds no privileges of its own.

Auth
  * Remote (streamable-http): each client must send `Authorization: Bearer <agent api key>`.
    The key is exchanged at the backend (/agent/login) for a short-lived scoped JWT.
    Missing/invalid keys get 401 before any MCP message is processed.
  * Local (stdio): set AGENT_API_KEY in the environment.

Run
  python server.py                 # stdio
  python server.py --http          # streamable HTTP on :8765/mcp
"""
import contextvars
import os
import sys
import time

import httpx
from mcp.server.mcpserver import MCPServer

BACKEND = os.getenv("BACKEND_URL", "http://127.0.0.1:8000").rstrip("/")
_current_key: contextvars.ContextVar[str | None] = contextvars.ContextVar("agent_key", default=None)
_tokens: dict[str, tuple[str, float]] = {}  # api_key -> (jwt, expiry)

mcp = MCPServer(
    "agentic-inventory",
    instructions="Tools for reading and managing a D2C brand's catalog, inventory and sales. "
                 "All actions run with the permissions of the API key you authenticated with.",
)


def _key() -> str:
    key = _current_key.get() or os.getenv("AGENT_API_KEY")
    if not key:
        raise PermissionError("No agent API key supplied")
    return key


def _token(key: str) -> str:
    tok = _tokens.get(key)
    if tok and tok[1] > time.time() + 30:
        return tok[0]
    r = httpx.post(f"{BACKEND}/agent/login", json={"api_key": key, "client": "mcp"}, timeout=20)
    if r.status_code != 200:
        raise PermissionError("Backend rejected the agent API key")
    d = r.json()
    _tokens[key] = (d["access_token"], time.time() + d["expires_in"])
    return d["access_token"]


def _call(method: str, path: str, **kw):
    r = httpx.request(method, f"{BACKEND}{path}",
                      headers={"Authorization": f"Bearer {_token(_key())}"}, timeout=30, **kw)
    if r.status_code == 403:
        d = r.json()
        return {"error": "forbidden", "message": f"Your agent key lacks the '{d.get('required_scope')}' permission."}
    if r.status_code >= 400:
        try:
            return {"error": r.json().get("detail") or r.json()}
        except Exception:
            return {"error": r.text[:300]}
    return r.json()


@mcp.tool()
def list_products(category: str | None = None, search: str | None = None, limit: int = 25) -> dict:
    """List catalog products, optionally filtered by category or free-text search."""
    params = {k: v for k, v in {"category": category, "q": search, "limit": min(limit, 100)}.items() if v is not None}
    return _call("GET", "/agent/v1/catalog", params=params)


@mcp.tool()
def get_product(sku: str) -> dict:
    """Get full details for one product by SKU (e.g. SHT-001)."""
    return _call("GET", f"/agent/v1/products/{sku}")


@mcp.tool()
def get_inventory(limit: int = 50) -> dict:
    """Stock levels for products, including a low_stock flag."""
    return _call("GET", "/agent/v1/inventory", params={"limit": min(limit, 200)})


@mcp.tool()
def get_low_stock() -> dict:
    """Products at or below their reorder level."""
    return _call("GET", "/agent/v1/inventory/low-stock")


@mcp.tool()
def update_stock(sku: str, quantity: int | None = None, delta: int | None = None) -> dict:
    """Set stock to `quantity`, or change it by `delta` (negative to reduce). Needs inventory:write."""
    if quantity is None and delta is None:
        return {"error": "Provide quantity or delta"}
    body = {k: v for k, v in {"quantity": quantity, "delta": delta}.items() if v is not None}
    return _call("PATCH", f"/agent/v1/inventory/{sku}", json=body)


@mcp.tool()
def get_sales_summary(days: int = 30) -> dict:
    """Revenue, units and order count for the last N days."""
    return _call("GET", "/agent/v1/sales/summary", params={"days": days})


@mcp.tool()
def build_dashboard(metric: str = "revenue", group_by: str = "category", chart: str = "bar",
                    days: int = 30, limit: int = 12) -> dict:
    """Chart-ready data. metric: revenue|units|stock_value|stock_units|low_stock_count|product_count;
    group_by: category|product|day|channel; chart: bar|line|pie|table."""
    return _call("POST", "/agent/v1/dashboard", json={"metric": metric, "group_by": group_by,
                                                       "chart": chart, "days": days, "limit": limit})


class BearerAuth:
    """ASGI middleware: require an agent API key, validate it with the backend."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"] == "/health":
            if scope["type"] == "http":
                return await _json(send, 200, b'{"status":"ok"}')
            return await self.app(scope, receive, send)
        auth = dict(scope["headers"]).get(b"authorization", b"").decode()
        key = auth[7:] if auth.lower().startswith("bearer ") else ""
        try:
            if not key:
                raise PermissionError
            _token(key)
        except Exception:
            return await _json(send, 401, b'{"error":"unauthorized","detail":"Send Authorization: Bearer <agent api key>"}',
                               [(b"www-authenticate", b"Bearer")])
        reset = _current_key.set(key)
        try:
            await self.app(scope, receive, send)
        finally:
            _current_key.reset(reset)


async def _json(send, status, body, extra=()):
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json"), *extra]})
    await send({"type": "http.response.body", "body": body})


def http_app():
    return BearerAuth(mcp.streamable_http_app(stateless_http=True, host="0.0.0.0"))


if __name__ == "__main__":
    if "--http" in sys.argv:
        import uvicorn
        uvicorn.run(http_app(), host="0.0.0.0", port=int(os.getenv("PORT", "8765")))
    else:
        mcp.run()
