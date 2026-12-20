"""A tiny MCP server over stdio for the client tests."""

import asyncio

import mcp.types as types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

server = Server("fake")


@server.list_tools()
async def list_tools():
    return [
        types.Tool(name="echo", description="Echo text back.",
                   inputSchema={"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}),
        types.Tool(name="add", description="Add two numbers.",
                   inputSchema={"type": "object", "properties": {"a": {"type": "number"}, "b": {"type": "number"}}}),
        types.Tool(name="boom", description="Always fails.", inputSchema={"type": "object", "properties": {}}),
    ]


@server.call_tool()
async def call_tool(name, arguments):
    if name == "echo":
        return [types.TextContent(type="text", text=f"echo: {arguments['text']}")]
    if name == "add":
        return [types.TextContent(type="text", text=str(arguments["a"] + arguments["b"]))]
    raise ValueError("kaboom")


async def main():
    async with stdio_server() as (r, w):
        await server.run(r, w, server.create_initialization_options())


asyncio.run(main())
