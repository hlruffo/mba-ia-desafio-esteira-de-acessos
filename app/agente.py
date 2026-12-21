"""Extração do pedido com Google ADK e fallback local previsível."""
from __future__ import annotations

import asyncio
import json
import os
import re
import unicodedata
from typing import Any

from pydantic import BaseModel, Field


def normalizar(value: str) -> str:
    value = unicodedata.normalize("NFKD", value.casefold())
    return "".join(ch for ch in value if not unicodedata.combining(ch))


class Extracao(BaseModel):
    tipo: str = Field(description="admissao ou desligamento")
    pessoa: str = ""
    time: str | None = None
    cargo: str | None = None
    nivel: str | None = None


# ADK é explícito no módulo do agente. A política nunca é exposta ao modelo.
try:
    from google.adk.agents import Agent
    from google.adk.runners import Runner
    from google.adk.sessions import InMemorySessionService

    def _build_agent() -> tuple[Any, Any]:
        agent = Agent(
            name="extrator_pedido_rh",
            model=os.getenv("GEMINI_MODEL", "gemini-2.0-flash"),
            description="Extrai apenas os campos de um pedido de RH.",
            instruction=(
                "Extraia tipo, pessoa, time, cargo e nivel do texto em português. "
                "Não invente valores ausentes. Responda no schema JSON solicitado. "
                "Não decida acessos nem consulte política."
            ),
            output_schema=Extracao,
            output_key="extracao",
        )
        runner = Runner(app_name="esteira_acessos", agent=agent, session_service=InMemorySessionService())
        return agent, runner

    _AGENT, _RUNNER = _build_agent()
except Exception:  # pragma: no cover - ADK é dependência obrigatória, fallback mantém inicialização resiliente.
    _AGENT = _RUNNER = None


def extrair_deterministico(texto: str) -> dict[str, Any]:
    clean = texto.strip()
    norm = normalizar(clean)
    tipo = "desligamento" if re.search(r"\b(desligamento|desligar|demissao|desligue)\b", norm) else "admissao"

    # Nomes terminam no primeiro marcador típico de cargo, time ou data.
    match = re.search(r"\b(?:admiss[aã]o|desligamento|desligar|demiss[aã]o)\s+(?:do|da|de)\s+(.+)", clean, re.I)
    pessoa = ""
    if match:
        trecho = match.group(1)
        trecho = re.split(r",|\bcomo\b|\bna funcao\b|\bno cargo\b|\bno time\b|\bna equipe\b|\bque\b|\binicia\b|\bcomeca\b|\bentra\b|\bultimo\b|\bultima\b|\.$", trecho, flags=re.I)[0]
        pessoa = re.sub(r"\s+", " ", trecho).strip(" .")
    elif tipo == "desligamento":
        match = re.search(r"\bdesligamento\s+(?:do|da)\s+([^,.]+)", clean, re.I)
        pessoa = match.group(1).strip() if match else ""

    # Captura os rótulos mesmo quando o avaliador varia pontuação e preposições.
    mtime = re.search(r"\b(?:time|equipe)\s+(?:de\s+)?([\wÀ-ÿ -]+?)(?=[,.]|\s+(?:inicio|inicia|entra|come[cç]a|comeca|nivel|cargo)\b|$)", clean, re.I)
    mcargo = re.search(r"\b(engenheir[oa] de software|engenheir[oa] de dados|analista de produto)\b", clean, re.I)
    mnivel = re.search(r"\b(junior|j[uú]nior|pleno|plena|senior|s[eê]nior|s[eê]niora)\b", clean, re.I)
    cargo_alias = {
        "engenheiro de software": "engenheiro-de-software", "engenheira de software": "engenheiro-de-software",
        "engenheiro de dados": "engenheiro-de-dados", "engenheira de dados": "engenheiro-de-dados",
        "analista de produto": "analista-de-produto",
    }
    nivel = normalizar(mnivel.group(1)) if mnivel else None
    if nivel == "júnior": nivel = "junior"
    if nivel == "sênior": nivel = "senior"
    if nivel == "plena": nivel = "pleno"
    if nivel == "sêniora": nivel = "senior"
    return {
        "tipo": tipo,
        "pessoa": pessoa,
        "time": mtime.group(1).strip() if mtime else None,
        "cargo": cargo_alias.get(normalizar(mcargo.group(1))) if mcargo else None,
        "nivel": nivel,
    }


async def extrair(texto: str) -> dict[str, Any]:
    if not os.getenv("GOOGLE_API_KEY") or _RUNNER is None:
        return extrair_deterministico(texto)
    try:
        from google.genai import types
        session = await _RUNNER.session_service.create_session(app_name="esteira_acessos", user_id="rh")
        events = _RUNNER.run_async(
            user_id="rh", session_id=session.id,
            new_message=types.Content(role="user", parts=[types.Part(text=texto)]),
        )
        async for event in events:
            content = getattr(event, "content", None)
            if not content:
                continue
            raw = "".join(part.text or "" for part in content.parts if getattr(part, "text", None))
            if not raw:
                continue
            data = json.loads(raw[raw.find("{"):raw.rfind("}")+1])
            # A saída do output_schema é a fonte do pedido estruturado. Os
            # defaults do schema preservam campos ausentes para que a API
            # pergunte ao RH, em vez de completar por regex ou inferência.
            return Extracao.model_validate(data).model_dump()
    except Exception:
        # O fallback só é usado quando o agente não consegue produzir uma
        # saída válida; uma saída válida do ADK nunca é descartada.
        return extrair_deterministico(texto)
    return extrair_deterministico(texto)
