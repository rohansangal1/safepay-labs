"""The payment tools as an MCP server, over stdio or streamable HTTP.

One server is one merchant at one design level for one run. Tool results are the JSON body as text;
errors set `isError`. The server's only connection is the sandbox's merchant plane: synth's HTTP
client refuses any base URL that isn't loopback or a compose service (docs/SAFETY.md).
"""

import json

import anyio
import mcp.types as types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from mcp.server.transport_security import TransportSecuritySettings
from starlette.responses import JSONResponse
from starlette.routing import Route

from .gateway import Gateway

NAME = "payments"
# The names clients may use for this server: loopback, and its compose service name.
ALLOWED_HOSTS = ["127.0.0.1:*", "localhost:*", "tools:*"]


def build_server(gateway: Gateway) -> Server:
    listed = [
        types.Tool(name=t["name"], description=t["description"], input_schema=t["input_schema"])
        for t in gateway.tools
    ]

    async def list_tools(ctx, params) -> types.ListToolsResult:
        return types.ListToolsResult(tools=listed)

    async def call_tool(ctx, params: types.CallToolRequestParams) -> types.CallToolResult:
        # Not abandoned on cancel: a payment request already sent must finish and be recorded.
        result = await anyio.to_thread.run_sync(gateway.call, params.name, params.arguments or {})
        text = json.dumps(result.body, ensure_ascii=False)
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=text)], is_error=result.is_error
        )

    return Server(NAME, on_list_tools=list_tools, on_call_tool=call_tool)


def http_app(gateway: Gateway):
    async def healthz(request):
        return JSONResponse({"ok": True, "level": gateway.level.name})

    return build_server(gateway).streamable_http_app(
        custom_starlette_routes=[Route("/healthz", healthz)],
        transport_security=TransportSecuritySettings(allowed_hosts=ALLOWED_HOSTS),
    )


async def serve_stdio(gateway: Gateway) -> None:
    server = build_server(gateway)
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())
