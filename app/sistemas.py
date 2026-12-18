"""Adaptadores idempotentes aos quatro serviços HTTP da Nimbus."""
from __future__ import annotations

import asyncio
import contextvars
from contextlib import contextmanager
import hashlib
import os
from typing import Any, Awaitable, Callable
from urllib.parse import quote

import httpx

BASE = os.getenv("NIMBUS_URL", "http://localhost:8100").rstrip("/")
_client: httpx.AsyncClient | None = None
_locks: dict[str, asyncio.Lock] = {}
_audit_id: contextvars.ContextVar[str | None] = contextvars.ContextVar("audit_id", default=None)


@contextmanager
def auditar(pedido_id: str):
    token = _audit_id.set(pedido_id)
    try:
        yield
    finally:
        _audit_id.reset(token)


def set_client(client: httpx.AsyncClient) -> None:
    global _client
    _client = client


def _lock(resource: str) -> asyncio.Lock:
    return _locks.setdefault(resource, asyncio.Lock())


def _url(path: str) -> str:
    return f"{BASE}{path}"


async def _request(method: str, path: str, **kwargs: Any) -> httpx.Response:
    global _client
    client = _client
    if client is None:
        client = httpx.AsyncClient(timeout=httpx.Timeout(5.0, connect=2.0))
        _client = client
    try:
        response = await client.request(method, _url(path), **kwargs)
        pedido_id = _audit_id.get()
        if pedido_id:
            from app.store import trilhar
            trilhar(pedido_id, "chamada_sistema", {"metodo": method, "rota": path, "status": response.status_code, "resultado": response.text[:500]})
        return response
    except Exception as exc:
        pedido_id = _audit_id.get()
        if pedido_id:
            from app.store import trilhar
            trilhar(pedido_id, "chamada_sistema", {"metodo": method, "rota": path, "erro": str(exc)})
        raise


async def _json(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
    response = await _request(method, path, **kwargs)
    response.raise_for_status()
    return response.json()


def _quote(value: str) -> str:
    return quote(value, safe="")


async def criar(recurso: dict[str, str]) -> dict[str, Any]:
    kind, email, value = recurso["tipo"], recurso["email"], recurso["valor"]
    key = f"{kind}:{email}:{value}"
    async with _lock(key):
        last: Any = None
        for attempt in range(20):
            try:
                exists = await _exists(kind, email, value)
                if exists:
                    return {"resultado": "ja_existia", "recurso": recurso}
                if kind == "email":
                    response = await _request("POST", "/email/contas", json={"email": email})
                elif kind == "github":
                    response = await _request("PUT", f"/github/times/{_quote(value)}/membros/{_quote(email)}")
                elif kind == "chat":
                    digest = hashlib.sha256(key.encode()).hexdigest()
                    response = await _request("POST", f"/chat/canais/{_quote(value)}/membros", json={"email": email}, headers={"Idempotency-Key": digest})
                else:
                    response = await _request("POST", "/nuvem/papeis", json={"email": email, "papel": value})
                if response.status_code in (200, 201, 204):
                    # A confirmação fecha a janela de respostas ambíguas antes de marcar como concluído.
                    if await _exists(kind, email, value):
                        return {"resultado": "criado", "recurso": recurso}
                elif response.status_code == 409 and await _exists(kind, email, value):
                    return {"resultado": "ja_existia", "recurso": recurso}
                elif response.status_code >= 500:
                    # Na nuvem, 504 pode significar que gravou. Conferir antes de qualquer repetição.
                    if await _exists(kind, email, value):
                        return {"resultado": "criado_apos_resposta_ambigua", "recurso": recurso}
                    last = f"HTTP {response.status_code}: {response.text}"
                else:
                    response.raise_for_status()
            except (httpx.TimeoutException, httpx.NetworkError, httpx.HTTPStatusError) as exc:
                last = str(exc)
                try:
                    if await _exists(kind, email, value):
                        return {"resultado": "confirmado_apos_timeout", "recurso": recurso}
                except Exception as check_error:
                    last = f"{last}; consulta de reconciliação: {check_error}"
            await asyncio.sleep(min(0.15 * (attempt + 1), 1.0))
        raise RuntimeError(f"Não foi possível criar {key}: {last}")


async def _exists(kind: str, email: str, value: str) -> bool:
    if kind == "email":
        data = await _json("GET", "/email/contas")
        return email in data.get("contas", [])
    if kind == "github":
        data = await _json("GET", f"/github/times/{_quote(value)}/membros")
        return email in data.get("membros", [])
    if kind == "chat":
        data = await _json("GET", f"/chat/canais/{_quote(value)}/membros")
        return any(row.get("email") == email for row in data.get("registros", []))
    data = await _json("GET", "/nuvem/papeis", params={"email": email})
    return any(row.get("email") == email and row.get("papel") == value for row in data.get("atribuicoes", []))


async def remover(recurso: dict[str, str]) -> dict[str, Any]:
    kind, email, value = recurso["tipo"], recurso["email"], recurso["valor"]
    key = f"remove:{kind}:{email}:{value}"
    async with _lock(key):
        last: Any = None
        for attempt in range(20):
            try:
                # Reconcilia antes de remover; repetição de DELETE é segura em todas as rotas.
                exists = await _exists(kind, email, value)
                if not exists:
                    return {"resultado": "ja_removido", "recurso": recurso}
                if kind == "email":
                    response = await _request("DELETE", f"/email/contas/{_quote(email)}")
                elif kind == "github":
                    response = await _request("DELETE", f"/github/times/{_quote(value)}/membros/{_quote(email)}")
                elif kind == "chat":
                    response = await _request("DELETE", f"/chat/canais/{_quote(value)}/membros/{_quote(email)}")
                else:
                    data = await _json("GET", "/nuvem/papeis", params={"email": email})
                    ids = [r["id"] for r in data.get("atribuicoes", []) if r.get("papel") == value]
                    for assignment_id in ids:
                        await _request("DELETE", f"/nuvem/papeis/{_quote(assignment_id)}")
                    response = None
                if response is not None and response.status_code >= 500:
                    last = f"HTTP {response.status_code}"
                elif not await _exists(kind, email, value):
                    return {"resultado": "removido", "recurso": recurso}
            except (httpx.TimeoutException, httpx.NetworkError, httpx.HTTPStatusError) as exc:
                last = str(exc)
                try:
                    if not await _exists(kind, email, value):
                        return {"resultado": "confirmado_apos_timeout", "recurso": recurso}
                except Exception:
                    pass
            await asyncio.sleep(min(0.15 * (attempt + 1), 1.0))
        raise RuntimeError(f"Não foi possível remover {key}: {last}")
