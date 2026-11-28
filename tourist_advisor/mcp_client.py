import asyncio
import sys
from datetime import timedelta

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from .services import ServiceError


async def request_tool(module, tool, arguments):
    params = StdioServerParameters(command=sys.executable, args=["-m", module])
    async with stdio_client(params) as (reader, writer):
        async with ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=60)) as session:
            await session.initialize()
            result = await session.call_tool(tool, arguments=arguments)
            if result.isError or not isinstance(result.structuredContent, dict):
                raise ServiceError(f"MCP-инструмент {tool} не вернул данные")
            return result.structuredContent


def call_tool(module, tool, **arguments):
    try:
        return asyncio.run(request_tool(module, tool, arguments))
    except (ExceptionGroup, OSError, TimeoutError, ServiceError) as exc:
        raise ServiceError(f"Не удалось получить данные через MCP-инструмент {tool}") from exc
