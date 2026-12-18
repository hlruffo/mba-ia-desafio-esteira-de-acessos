"""Persistência SQLite para pedidos e trilhas, inclusive durante espera humana."""
from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any

DB_PATH = Path(os.getenv("ESTEIRA_DB", "var/esteira.sqlite3"))


def _db() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("""CREATE TABLE IF NOT EXISTS pedidos (
        id TEXT PRIMARY KEY, texto TEXT NOT NULL, situacao TEXT NOT NULL,
        pedido TEXT, pendencia TEXT, acessos TEXT NOT NULL, processed TEXT NOT NULL DEFAULT '[]',
        resposta_usada TEXT, decisao_gestor TEXT, criado_em TEXT NOT NULL, atualizado_em TEXT NOT NULL
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS trilha (
        seq INTEGER PRIMARY KEY AUTOINCREMENT, pedido_id TEXT NOT NULL,
        horario TEXT NOT NULL, etapa TEXT NOT NULL, detalhe TEXT NOT NULL
    )""")
    columns = {row[1] for row in conn.execute("PRAGMA table_info(pedidos)")}
    if "decisao_gestor" not in columns:
        conn.execute("ALTER TABLE pedidos ADD COLUMN decisao_gestor TEXT")
    conn.commit()
    return conn


def criar(record: dict[str, Any]) -> None:
    with _db() as db:
        db.execute("INSERT INTO pedidos (id,texto,situacao,pedido,pendencia,acessos,processed,resposta_usada,criado_em,atualizado_em) VALUES (?,?,?,?,?,?,?,?,?,?)", (
            record["id"], record["texto"], record["situacao"], _dump(record.get("pedido")),
            _dump(record.get("pendencia")), _dump(record.get("acessos", {"criados": [], "revogados": []})),
            _dump(record.get("processed", [])), record.get("resposta_usada"), record["criado_em"], record["atualizado_em"],
        ))


def _dump(value: Any) -> str | None:
    return None if value is None else json.dumps(value, ensure_ascii=False)


def obter(pedido_id: str) -> dict[str, Any] | None:
    with _db() as db:
        row = db.execute("SELECT * FROM pedidos WHERE id=?", (pedido_id,)).fetchone()
    if row is None:
        return None
    result = dict(row)
    for field in ("pedido", "pendencia", "acessos", "processed"):
        result[field] = json.loads(result[field]) if result[field] is not None else None
    return result


def atualizar(pedido_id: str, **fields: Any) -> None:
    mapping = {"pedido": "pedido", "pendencia": "pendencia", "acessos": "acessos", "processed": "processed"}
    now = __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat()
    assignments, values = [], []
    for key, value in fields.items():
        assignments.append(f"{mapping.get(key, key)}=?")
        values.append(_dump(value) if key in mapping else value)
    assignments.append("atualizado_em=?")
    values.extend([now, pedido_id])
    with _db() as db:
        db.execute(f"UPDATE pedidos SET {', '.join(assignments)} WHERE id=?", values)


def trilhar(pedido_id: str, etapa: str, detalhe: Any) -> None:
    from datetime import datetime, timezone
    with _db() as db:
        db.execute("INSERT INTO trilha(pedido_id, horario, etapa, detalhe) VALUES(?,?,?,?)", (
            pedido_id, datetime.now(timezone.utc).isoformat(timespec="milliseconds"), etapa, _dump(detalhe) or "null",
        ))


def listar_trilha(pedido_id: str) -> list[dict[str, Any]]:
    with _db() as db:
        rows = db.execute("SELECT horario, etapa, detalhe FROM trilha WHERE pedido_id=? ORDER BY seq", (pedido_id,)).fetchall()
    return [{**dict(row), "detalhe": json.loads(row["detalhe"])} for row in rows]
