"""Cliente MCP usado como única fonte para consultas ao diretório Nimbus."""
from __future__ import annotations

import os
from contextlib import asynccontextmanager
from typing import Any

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client
from mcp.types import TextContent

MCP_URL = os.getenv("MCP_URL", "http://localhost:8765/mcp")


@asynccontextmanager
async def _session():
    async with streamablehttp_client(MCP_URL) as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            yield session


async def call_tool(name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """Lista as ferramentas e chama a ferramenta pedida pelo protocolo MCP."""
    async with _session() as session:
        tools = await session.list_tools()
        if name not in {tool.name for tool in tools.tools}:
            raise RuntimeError(f"Ferramenta MCP não publicada: {name}")
        result = await session.call_tool(name, arguments or {})
        if result.isError:
            raise RuntimeError(f"Erro na ferramenta MCP {name}")
        for content in result.content:
            if isinstance(content, TextContent):
                import json
                return json.loads(content.text)
        if result.structuredContent:
            return dict(result.structuredContent)
        raise RuntimeError(f"Resposta MCP sem conteúdo para {name}")


async def consultar_time(nome_ou_id: str) -> dict[str, Any]:
    return await call_tool("consultar_time", {"nome_ou_id": nome_ou_id})


async def listar_cargos() -> dict[str, Any]:
    return await call_tool("listar_cargos")


async def consultar_colaborador(nome_ou_email: str) -> dict[str, Any]:
    return await call_tool("consultar_colaborador", {"nome_ou_email": nome_ou_email})
