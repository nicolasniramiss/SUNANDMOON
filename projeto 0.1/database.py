"""
database.py — Camada de persistência SQLite (aiosqlite).

Responsabilidades:
- Inicializar e migrar o schema (tabela `processadas` + índices).
- Verificar existência de URL (deduplicação do Modo Lua).
- Inserir um ExtractionResult.
- Atualizar payload do LLM (após Fase 2) e erros pós-extração.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict

import aiosqlite
from models import ExtractionResult

DB_PATH: str = os.getenv("DB_PATH", "noticias.db")

_DDL = """
CREATE TABLE IF NOT EXISTS processadas (
    id           INTEGER  PRIMARY KEY AUTOINCREMENT,
    url          TEXT     NOT NULL UNIQUE,
    texto        TEXT,
    publicado_em DATETIME,
    capturado_em DATETIME NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    modo         TEXT     NOT NULL CHECK(modo IN ('sol', 'lua')),
    erro         TEXT,
    payload_json TEXT,
    imagens_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_processadas_url ON processadas(url);
CREATE INDEX IF NOT EXISTS idx_processadas_capturado ON processadas(capturado_em);
"""

# Colunas esperadas → DDL para ALTER TABLE em bancos antigos.
_EXPECTED_COLUMNS: dict[str, str] = {
    "publicado_em": "ALTER TABLE processadas ADD COLUMN publicado_em DATETIME",
    "erro":         "ALTER TABLE processadas ADD COLUMN erro TEXT",
    "payload_json": "ALTER TABLE processadas ADD COLUMN payload_json TEXT",
    "imagens_json": "ALTER TABLE processadas ADD COLUMN imagens_json TEXT",
}


async def _migrate_schema(db: aiosqlite.Connection) -> None:
    """Adiciona colunas faltantes em bancos criados antes da evolução do schema."""
    async with db.execute("PRAGMA table_info(processadas)") as cursor:
        existing = {row[1] for row in await cursor.fetchall()}
    for column, ddl in _EXPECTED_COLUMNS.items():
        if column not in existing:
            await db.execute(ddl)
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_processadas_capturado ON processadas(capturado_em)"
    )


async def init_db(db_path: str = DB_PATH) -> None:
    """Cria o arquivo SQLite, aplica o DDL e migra o schema se necessário."""
    async with aiosqlite.connect(db_path) as db:
        await db.executescript(_DDL)
        await _migrate_schema(db)
        await db.commit()


async def url_exists(url: str, db_path: str = DB_PATH) -> bool:
    """Retorna True se a URL já foi processada."""
    async with aiosqlite.connect(db_path) as db:
        async with db.execute(
            "SELECT 1 FROM processadas WHERE url = ? LIMIT 1", (url,)
        ) as cursor:
            return await cursor.fetchone() is not None


async def insert_result(result: ExtractionResult, db_path: str = DB_PATH) -> None:
    """
    Insere um ExtractionResult na tabela `processadas`.

    Usa INSERT OR IGNORE para tolerar duplicatas em condições de corrida
    (ex: dois jobs do Modo Lua sobrepostos).
    """
    imagens_json = (
        json.dumps([asdict(im) for im in result.imagens], ensure_ascii=False)
        if result.imagens else None
    )
    async with aiosqlite.connect(db_path) as db:
        await db.execute(
            """
            INSERT OR IGNORE INTO processadas
                (url, texto, publicado_em, capturado_em, modo, erro, payload_json, imagens_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                result.url,
                result.texto,
                result.publicado_em.isoformat() if result.publicado_em else None,
                result.capturado_em.isoformat(),
                result.modo,
                result.erro,
                result.payload_json,
                imagens_json,
            ),
        )
        await db.commit()


async def update_payload(url: str, payload_json: str, db_path: str = DB_PATH) -> None:
    """Grava o JSON gerado pela Fase 2 (LLM) para a URL informada."""
    async with aiosqlite.connect(db_path) as db:
        await db.execute(
            "UPDATE processadas SET payload_json = ?, erro = NULL WHERE url = ?",
            (payload_json, url),
        )
        await db.commit()


async def update_error(url: str, erro: str, db_path: str = DB_PATH) -> None:
    """Grava mensagem de erro para a URL informada (falhas pós-extração)."""
    async with aiosqlite.connect(db_path) as db:
        await db.execute(
            "UPDATE processadas SET erro = ? WHERE url = ?",
            (erro, url),
        )
        await db.commit()


async def get_historico_recente(
    limit: int = 60,
    days: int = 30,
    db_path: str = DB_PATH,
) -> list[dict]:
    """
    Retorna resumo dos artigos publicados com sucesso nos últimos `days` dias,
    para uso no sistema de deduplicação.

    Cada item: {"orgao", "titulo", "subtitulo", "resumo", "data"}
    """
    async with aiosqlite.connect(db_path) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """
            SELECT capturado_em, payload_json
            FROM processadas
            WHERE payload_json IS NOT NULL
              AND erro IS NULL
              AND capturado_em >= datetime('now', ? || ' days')
            ORDER BY capturado_em DESC
            LIMIT ?
            """,
            (f"-{days}", limit),
        ) as cursor:
            rows = await cursor.fetchall()

    historico: list[dict] = []
    for row in rows:
        try:
            payload = json.loads(row["payload_json"])
            s2 = payload.get("slide_2", {}) or {}
            historico.append({
                "orgao":     payload.get("logo_orgao_tag", ""),
                "titulo":    s2.get("titulo_azul", ""),
                "subtitulo": s2.get("subtitulo_preto", ""),
                "resumo":    (s2.get("resumo", "") or "")[:300],
                "data":      row["capturado_em"],
            })
        except (json.JSONDecodeError, TypeError):
            continue
    return historico
