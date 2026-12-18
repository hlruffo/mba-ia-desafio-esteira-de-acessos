"""API FastAPI da esteira de acessos."""
from __future__ import annotations

import asyncio
import json
import os
import re
import unicodedata
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env")

# Configuração ambiental precisa existir antes que os adaptadores leiam seus defaults.
from app import agente, mcp_client, store, sistemas

POLICY = json.loads((ROOT / "dados" / "politica.json").read_text(encoding="utf-8"))


@asynccontextmanager
async def lifespan(_: FastAPI):
    client = httpx.AsyncClient(timeout=httpx.Timeout(5.0, connect=2.0))
    sistemas.set_client(client)
    yield
    await client.aclose()


app = FastAPI(title="Esteira de acessos Nimbus", lifespan=lifespan)


class PedidoBody(BaseModel):
    texto: str = Field(min_length=1)


class RespostaBody(BaseModel):
    pendencia_id: str
    resposta: dict[str, Any]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _norm(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", value.casefold())
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def _email(name: str) -> str:
    parts = re.findall(r"[\wÀ-ÿ]+", name, flags=re.UNICODE)
    if len(parts) < 2:
        return ""
    def slug(v: str) -> str:
        return _norm(v).replace(" ", "")
    return f"{slug(parts[0])}.{slug(parts[-1])}@nimbus.dev"


def _view(record: dict[str, Any]) -> dict[str, Any]:
    return {"pedido_id": record["id"], "situacao": record["situacao"], "pendencia": record["pendencia"], "pedido": record["pedido"], "acessos": record["acessos"]}


def _question(field: str, person: str) -> str:
    label = {"time": "time", "cargo": "cargo", "nivel": "nível", "pessoa": "pessoa"}[field]
    return f"Qual é {('a' if field in ('pessoa','pessoa') else 'o')} {label} de {person}?" if field != "pessoa" else "Qual é o nome completo da pessoa?"


def _create_pending(record: dict[str, Any], field: str, message: str) -> None:
    pending = {"id": str(uuid.uuid4()), "tipo": "dado_faltante", "campo": field, "mensagem": message}
    record["situacao"], record["pendencia"] = "aguardando_resposta", pending
    store.atualizar(record["id"], situacao=record["situacao"], pendencia=pending, pedido=record["pedido"])
    store.trilhar(record["id"], "pergunta_rh", pending)


async def _validate(record: dict[str, Any]) -> str | None:
    pedido = record["pedido"]
    if not pedido.get("pessoa"):
        return "pessoa"
    if pedido["tipo"] == "desligamento":
        person = await mcp_client.consultar_colaborador(pedido["pessoa"])
        if not person.get("encontrado"):
            return "pessoa"
        pedido["pessoa"] = person["nome"]
        pedido["email"] = person["email"]
        pedido["time"] = person["time"]
        pedido["cargo"] = person["cargo"]
        pedido["nivel"] = person["nivel"]
        return None
    person = await mcp_client.consultar_colaborador(pedido["pessoa"])
    if person.get("encontrado") and person.get("situacao") == "ativo":
        record["situacao"] = "falhou"
        store.atualizar(record["id"], situacao="falhou")
        store.trilhar(record["id"], "validacao", {"erro": "pessoa já ativa no diretório"})
        return None
    if not pedido.get("time"):
        return "time"
    team = await mcp_client.consultar_time(pedido["time"])
    if not team.get("encontrado"):
        return "time"
    pedido["time"] = team["id"]
    pedido["gestor"] = team["gestor"]
    if not pedido.get("cargo"):
        return "cargo"
    cargos = await mcp_client.listar_cargos()
    cargo_lookup = {_norm(c["id"]): c["id"] for c in cargos["cargos"]}
    cargo_lookup.update({_norm(c["nome"]): c["id"] for c in cargos["cargos"]})
    cargo_id = cargo_lookup.get(_norm(pedido["cargo"]))
    if not cargo_id:
        return "cargo"
    pedido["cargo"] = cargo_id
    if not pedido.get("nivel"):
        return "nivel"
    niveis = {_norm(n): n for n in cargos["niveis"]}
    nivel = niveis.get(_norm(pedido["nivel"]))
    if not nivel:
        return "nivel"
    pedido["nivel"] = nivel
    pedido["email"] = _email(pedido["pessoa"])
    return None


def _parse_answer(record: dict[str, Any], answer: dict[str, Any]) -> str | None:
    field = record["pendencia"]["campo"]
    text = str(answer.get("texto", "")).strip()
    if field == "pessoa":
        record["pedido"]["pessoa"] = text
    elif field == "time":
        cleaned = re.sub(r"^(?:e\s+)?(?:é|e)\s+(?:do|da)\s+(?:time|equipe)\s+(?:de\s+)?", "", text, flags=re.I)
        cleaned = re.sub(r"^(?:time|equipe)\s+(?:de\s+)?", "", cleaned, flags=re.I)
        record["pedido"]["time"] = cleaned.strip(" .,!?")
    elif field == "cargo":
        record["pedido"]["cargo"] = re.sub(r"^(?:o\s+)?cargo\s+(?:é|e)\s+", "", text, flags=re.I).strip(" .,!?")
    elif field == "nivel":
        record["pedido"]["nivel"] = re.sub(r"^(?:o\s+)?nível\s+(?:é|e)\s+", "", text, flags=re.I).strip(" .,!?")
    else:
        return ""
    return field


def _resources(record: dict[str, Any]) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    pedido = record["pedido"]
    all_access = {"email": False, "times_github": [], "canais": [], "papeis_nuvem": []}
    for block in (POLICY.get("todos", {}), POLICY.get("por_time", {}).get(pedido["time"], {}), POLICY.get("por_nivel", {}).get(pedido["nivel"], {})):
        all_access["email"] = all_access["email"] or bool(block.get("email", False))
        for key in ("times_github", "canais", "papeis_nuvem"):
            all_access[key] = list(dict.fromkeys(all_access[key] + block.get(key, [])))
    sensitive = POLICY.get("sensiveis", {})
    resources: list[dict[str, str]] = []
    if all_access["email"]:
        resources.append({"tipo": "email", "email": pedido["email"], "valor": "conta"})
    for name in all_access["times_github"]:
        resources.append({"tipo": "github", "email": pedido["email"], "valor": name})
    for name in all_access["canais"]:
        resources.append({"tipo": "chat", "email": pedido["email"], "valor": name})
    for name in all_access["papeis_nuvem"]:
        resources.append({"tipo": "nuvem", "email": pedido["email"], "valor": name})
    sensitive_by_type = {"github": "times_github", "nuvem": "papeis_nuvem"}
    sens = [r for r in resources if r["valor"] in sensitive.get(sensitive_by_type.get(r["tipo"], r["tipo"]), [])]
    return [r for r in resources if r not in sens], sens


async def _provision(record: dict[str, Any], resources: list[dict[str, str]], verb: str) -> None:
    processed = set(record.get("processed") or [])
    async def one(resource: dict[str, str]) -> None:
        key = json.dumps(resource, sort_keys=True)
        if key in processed:
            return
        result = await (sistemas.criar(resource) if verb == "criar" else sistemas.remover(resource))
        accesses = record["acessos"]
        target = "criados" if verb == "criar" else "revogados"
        accesses[target].append({**resource, **result})
        processed.add(key)
        store.atualizar(record["id"], acessos=accesses, processed=sorted(processed))
        store.trilhar(record["id"], f"recurso_{verb}", result)
    with sistemas.auditar(record["id"]):
        await asyncio.gather(*(one(resource) for resource in resources))


async def _continue(record: dict[str, Any]) -> None:
    if record["pedido"]["tipo"] == "desligamento":
        # Política dá a lista finita de alvos; status do diretório fornece o email da pessoa.
        email = record["pedido"]["email"]
        blocks = [POLICY.get("todos", {})] + list(POLICY.get("por_time", {}).values()) + list(POLICY.get("por_nivel", {}).values())
        resources = [{"tipo": "email", "email": email, "valor": "conta"}]
        github = dict.fromkeys(value for block in blocks for value in block.get("times_github", []))
        channels = dict.fromkeys(value for block in blocks for value in block.get("canais", []))
        roles = dict.fromkeys(value for block in blocks for value in block.get("papeis_nuvem", []))
        resources += [{"tipo": "github", "email": email, "valor": value} for value in github]
        resources += [{"tipo": "chat", "email": email, "valor": value} for value in channels]
        resources += [{"tipo": "nuvem", "email": email, "valor": value} for value in roles]
        await _provision(record, resources, "remover")
        record["situacao"] = "concluido"
    else:
        ordinary, sensitive = _resources(record)
        await _provision(record, ordinary, "criar")
        if sensitive and record.get("decisao_gestor") is None:
            pending = {
                "id": str(uuid.uuid4()), "tipo": "aprovacao", "gestor": record["pedido"]["gestor"],
                "acessos": sensitive,
            }
            record["situacao"], record["pendencia"] = "aguardando_resposta", pending
            store.atualizar(record["id"], situacao=record["situacao"], pendencia=pending, pedido=record["pedido"], acessos=record["acessos"], processed=record["processed"])
            store.trilhar(record["id"], "pendencia_aprovacao", pending)
            return
        if sensitive and record.get("decisao_gestor") is True:
            await _provision(record, sensitive, "criar")
        record["situacao"] = "concluido"
    record["pendencia"] = None
    store.atualizar(record["id"], situacao=record["situacao"], pendencia=None, acessos=record["acessos"], processed=record["processed"])
    store.trilhar(record["id"], "pedido_concluido", {"tipo": record["pedido"]["tipo"]})


@app.post("/pedidos", status_code=201)
async def abrir_pedido(body: PedidoBody) -> dict[str, Any]:
    extraction = await agente.extrair(body.texto)
    pedido = {k: extraction.get(k) for k in ("tipo", "pessoa", "time", "cargo", "nivel")}
    record: dict[str, Any] = {
        "id": str(uuid.uuid4()), "texto": body.texto, "situacao": "processando", "pedido": pedido,
        "pendencia": None, "acessos": {"criados": [], "revogados": []}, "processed": [],
        "resposta_usada": None, "criado_em": _now(), "atualizado_em": _now(), "decisao_gestor": None,
    }
    store.criar(record)
    store.trilhar(record["id"], "pedido_extraido", {**pedido, "agente": "google-adk" if os.getenv("GOOGLE_API_KEY") else "fallback-deterministico"})
    try:
        missing = await _validate(record)
        if missing:
            _create_pending(record, missing, _question(missing, pedido.get("pessoa") or "a pessoa"))
        elif record["situacao"] != "falhou":
            store.atualizar(record["id"], pedido=record["pedido"])
            store.trilhar(record["id"], "pedido_validado", record["pedido"])
            await _continue(record)
    except Exception as exc:
        record["situacao"] = "falhou"
        store.atualizar(record["id"], situacao="falhou", pedido=record["pedido"])
        store.trilhar(record["id"], "erro", {"mensagem": str(exc)})
    return _view(record)


@app.post("/pedidos/{pedido_id}/respostas")
async def responder_pedido(pedido_id: str, body: RespostaBody) -> dict[str, Any]:
    record = store.obter(pedido_id)
    if not record:
        raise HTTPException(status_code=404, detail="Pedido não encontrado")
    if not record["pendencia"] or record["pendencia"]["id"] != body.pendencia_id or record.get("resposta_usada") == body.pendencia_id:
        raise HTTPException(status_code=409, detail="Pendência inexistente ou já respondida")
    store.trilhar(pedido_id, "resposta_rh", {"pendencia_id": body.pendencia_id, "resposta": body.resposta})
    if record["pendencia"]["tipo"] == "aprovacao":
        approved = body.resposta.get("aprovado")
        if not isinstance(approved, bool):
            raise HTTPException(status_code=422, detail="A resposta de aprovação exige aprovado booleano")
        record["decisao_gestor"] = approved
        store.trilhar(pedido_id, "decisao_gestor", {"gestor": record["pendencia"]["gestor"], "aprovado": approved})
        record["resposta_usada"] = body.pendencia_id
        record["pendencia"] = None
        record["situacao"] = "processando"
        store.atualizar(pedido_id, decisao_gestor=json.dumps(approved), resposta_usada=record["resposta_usada"], pendencia=None, situacao="processando")
        # Registro relido precisa reconstruir a decisão booleana.
        record["decisao_gestor"] = approved
        try:
            await _continue(record)
        except Exception as exc:
            record["situacao"] = "falhou"
            store.atualizar(pedido_id, situacao="falhou")
            store.trilhar(pedido_id, "erro", {"mensagem": str(exc)})
        return _view(record)

    _parse_answer(record, body.resposta)
    record["pendencia"] = None
    record["situacao"] = "processando"
    store.atualizar(pedido_id, pendencia=None, situacao="processando", pedido=record["pedido"])
    try:
        missing = await _validate(record)
        if missing:
            _create_pending(record, missing, _question(missing, record["pedido"].get("pessoa") or "a pessoa"))
        elif record["situacao"] != "falhou":
            store.atualizar(pedido_id, pedido=record["pedido"])
            store.trilhar(pedido_id, "pedido_validado", record["pedido"])
            await _continue(record)
    except Exception as exc:
        record["situacao"] = "falhou"
        store.atualizar(pedido_id, situacao="falhou")
        store.trilhar(pedido_id, "erro", {"mensagem": str(exc)})
    return _view(record)


@app.get("/pedidos/{pedido_id}")
async def consultar_pedido(pedido_id: str) -> dict[str, Any]:
    record = store.obter(pedido_id)
    if not record:
        raise HTTPException(status_code=404, detail="Pedido não encontrado")
    return _view(record)


@app.get("/pedidos/{pedido_id}/trilha")
async def consultar_trilha(pedido_id: str) -> list[dict[str, Any]]:
    if not store.obter(pedido_id):
        raise HTTPException(status_code=404, detail="Pedido não encontrado")
    return store.listar_trilha(pedido_id)


def main() -> None:
    import uvicorn
    uvicorn.run("app.main:app", host="0.0.0.0", port=8000, reload=False)
