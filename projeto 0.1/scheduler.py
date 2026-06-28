"""
scheduler.py — Modo Lua: daemon de polling via APScheduler.

O job `lua_job` é registrado no AsyncIOScheduler e executa a cada
POLL_INTERVAL_MINUTES minutos. Para cada URL de seção em WATCHED_URLS:
  1. Extrai os links da página de seção (extractor.extract_links).
  2. Filtra URLs já processadas (database.url_exists).
  3. Extrai o texto das novas URLs (extractor.extract_article).
  4. Persiste os resultados (database.insert_result).
  5. Retorna os ExtractionResults bem-sucedidos para downstream.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from datetime import date, datetime, timezone
from typing import Callable, Coroutine, Any

import structlog
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from playwright.async_api import async_playwright

from database import init_db, insert_result, url_exists
from extractor import extract_article, extract_links, date_from_url
from llm_processor import is_promocao_concorrente
from models import ExtractionResult
from rss_reader import fetch_rss_links, fetch_rss_query

log = structlog.get_logger(__name__)

POLL_INTERVAL_MINUTES: int = int(os.getenv("POLL_INTERVAL_MINUTES", "15"))
WATCHED_URLS: list[str] = json.loads(os.getenv("WATCHED_URLS", "[]"))
RSS_DOMAINS: list[str] = json.loads(os.getenv("RSS_DOMAINS", "[]"))
RSS_QUERIES: list[str] = json.loads(os.getenv("RSS_QUERIES", "[]"))

# Filtra artigos publicados antes desta data. Default: hoje.
_MIN_DATE_STR: str = os.getenv("MIN_DATE", date.today().isoformat())
MIN_DATE: datetime = datetime.fromisoformat(_MIN_DATE_STR).replace(tzinfo=timezone.utc)

# Tipo para callback downstream: recebe um ExtractionResult e retorna uma coroutine
DownstreamCallback = Callable[[ExtractionResult], Coroutine[Any, Any, None]]

# Padrões de órgãos fiscais — usam word boundaries pra evitar falsos positivos.
# Só publicamos conteúdo sobre: SEFAZ (estadual), Receita Federal, BACEN e ISS (municipal).
_FISCAL_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"\bsefaz\b"),
    re.compile(r"secretaria\s+d[ae]\s+fazenda"),
    re.compile(r"receita\s+federal"),
    re.compile(r"\brfb\b"),
    re.compile(r"banco\s+central"),
    re.compile(r"\bbacen\b"),
    re.compile(r"auditor[-\s]fiscal"),
    re.compile(r"\biss\b"),
    re.compile(r"imposto\s+sobre\s+servi[çc]os"),
    re.compile(r"fiscal\s+de\s+tributos"),
    re.compile(r"fiscal\s+de\s+rendas"),
    re.compile(r"agente\s+fiscal"),
    re.compile(r"agente\s+de\s+rendas"),
    re.compile(r"analista\s+tribut[áa]rio"),
    re.compile(r"auditor\s+de\s+finan[çc]as"),
]


def _is_fiscal_relevant(url: str, texto: str | None = None) -> bool:
    """Retorna True se a URL ou o texto indicar conteúdo fiscal relevante."""
    haystack = (url + " " + (texto or "")).lower()
    return any(pat.search(haystack) for pat in _FISCAL_PATTERNS)


async def lua_job(
    on_new_result: DownstreamCallback | None = None,
) -> list[ExtractionResult]:
    """
    Job principal do Modo Lua.

    Parâmetros
    ----------
    on_new_result : coroutine callback opcional invocado para cada resultado
                    novo bem-sucedido. Útil para encadear fases do pipeline.

    Retorna
    -------
    Lista de ExtractionResults inseridos nesta execução do job.
    """
    if not WATCHED_URLS:
        log.warning("lua_job_no_urls", msg="WATCHED_URLS está vazio. Nenhuma URL monitorada.")
        return []

    collected: list[ExtractionResult] = []

    async def _process_link(link: str, pub_date: datetime | None = None) -> None:
        """Extrai, filtra por data e persiste um artigo. Cada chamada abre seu próprio browser."""
        # Filtro rápido pela URL antes de extrair
        if not _is_fiscal_relevant(link):
            log.debug("lua_skip_not_fiscal_url", url=link)
            return

        url_date = date_from_url(link)
        if url_date is not None and url_date < MIN_DATE:
            log.debug("lua_skip_old_url", url=link, data=url_date.date().isoformat())
            return
        if pub_date is not None and pub_date < MIN_DATE:
            log.debug("lua_skip_old_rss", url=link, publicado_em=pub_date.isoformat())
            return
        if await url_exists(link):
            log.debug("lua_skip_existing", url=link)
            return

        # Sem playwright= para evitar browser corrompido entre chamadas
        result = await extract_article(link, modo="lua")
        if result.publicado_em is None:
            result.publicado_em = pub_date

        # Checa URL final após redirect
        if result.url != link and await url_exists(result.url):
            log.debug("lua_skip_existing_final_url", url=result.url)
            return

        if result.publicado_em is not None and result.publicado_em < MIN_DATE:
            log.debug("lua_skip_old_article", url=link,
                      publicado_em=result.publicado_em.isoformat())
            await insert_result(result)
            return

        # Filtro pelo texto extraído (cobre casos em que a URL não deixa claro)
        if result.success and not _is_fiscal_relevant(result.url, result.texto):
            log.info("lua_skip_not_fiscal_text", url=result.url)
            return

        # Filtro LLM: pula se a notícia for promoção/elogio a Estratégia ou Gran
        if result.success and result.texto:
            is_promo, motivo = await is_promocao_concorrente(result.texto)
            if is_promo:
                log.info("lua_skip_promocao_concorrente", url=result.url, motivo=motivo)
                result.erro = f"filtro_promocao: {motivo}"
                result.success = False
                await insert_result(result)
                return

        await insert_result(result)

        if result.success:
            log.info("lua_new_article", url=result.url,
                     publicado_em=result.publicado_em.isoformat() if result.publicado_em else "desconhecida")
            collected.append(result)
            if on_new_result is not None:
                await on_new_result(result)
        else:
            log.warning("lua_extraction_failed", url=link, erro=result.erro)

    # ── Playwright: WATCHED_URLS ──────────────────────────────────────────────
    async with async_playwright() as pw:
        for section_url in WATCHED_URLS:
            log.info("lua_scanning_section", url=section_url)
            article_links = await extract_links(section_url, playwright=pw)
            for link in article_links:
                await _process_link(link)

    # ── RSS: RSS_DOMAINS (site:domain) ────────────────────────────────────────
    for domain in RSS_DOMAINS:
        log.info("lua_scanning_rss", domain=domain)
        rss_items = await fetch_rss_links(domain)
        for link, pub_date in rss_items:
            await _process_link(link, pub_date)

    # ── RSS: RSS_QUERIES (busca livre no Google News) ─────────────────────────
    for query in RSS_QUERIES:
        log.info("lua_scanning_query", query=query)
        rss_items = await fetch_rss_query(query)
        for link, pub_date in rss_items:
            await _process_link(link, pub_date)

    if collected:
        log.info("lua_job_done", new_articles=len(collected))
    else:
        log.debug("lua_job_done", new_articles=0)
    return collected


def build_scheduler(
    on_new_result: DownstreamCallback | None = None,
) -> AsyncIOScheduler:
    """
    Constrói e retorna um AsyncIOScheduler configurado com o lua_job.

    O scheduler ainda não está iniciado — chame `scheduler.start()` no
    contexto assíncrono principal (main.py).

    Parâmetros
    ----------
    on_new_result : callback repassado ao lua_job a cada execução.
    """
    scheduler = AsyncIOScheduler()
    scheduler.add_job(
        func=lua_job,
        trigger="interval",
        minutes=POLL_INTERVAL_MINUTES,
        kwargs={"on_new_result": on_new_result},
        id="lua_job",
        name="Modo Lua — Polling de seções",
        replace_existing=True,
        max_instances=1,  # impede sobreposição de execuções
    )
    log.info(
        "scheduler_configured",
        interval_minutes=POLL_INTERVAL_MINUTES,
        watched_urls=len(WATCHED_URLS),
    )
    return scheduler
