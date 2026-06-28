"""
rss_reader.py — Coleta de artigos via Google News RSS.

Usado para sites que bloqueiam Playwright (403/Cloudflare).
O Google News RSS é público, retorna artigos com data nativa
e redireciona para a URL original do portal.

Funções públicas:
    fetch_rss_links(domain)  -> por site específico (site:domain)
    fetch_rss_query(query)   -> por busca livre (ex: "concurso sefaz")
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import quote_plus, urlparse

import feedparser
import structlog

log = structlog.get_logger(__name__)

_GNEWS_BASE = "https://news.google.com/rss/search?q={q}&hl=pt-BR&gl=BR&ceid=BR:pt-419"


def _resolve_google_url(google_url: str) -> str:
    """
    O Google News retorna URLs próprias (articles/...) que redirecionam
    para o artigo original. Retorna a URL como está — o Playwright vai
    seguir o redirect automaticamente ao extrair o texto.
    """
    return google_url


def _parse_date(entry: feedparser.FeedParserDict) -> datetime | None:
    try:
        if hasattr(entry, "published"):
            return parsedate_to_datetime(entry.published).astimezone(timezone.utc)
    except Exception:
        pass
    return None


async def _fetch(q: str, label: str) -> list[tuple[str, datetime | None]]:
    feed_url = _GNEWS_BASE.format(q=quote_plus(q))
    log.info("rss_fetch", feed_url=feed_url, label=label)

    feed = await asyncio.to_thread(feedparser.parse, feed_url)

    if feed.bozo and not feed.entries:
        log.error("rss_parse_error", label=label, error=str(feed.bozo_exception))
        return []

    results: list[tuple[str, datetime | None]] = []
    for entry in feed.entries:
        url: str = entry.get("link", "")
        if not url:
            continue
        results.append((url, _parse_date(entry)))

    log.info("rss_fetched", label=label, count=len(results))
    return results


async def fetch_rss_links(domain: str) -> list[tuple[str, datetime | None]]:
    """Busca por domínio específico (site:domain)."""
    return await _fetch(f"site:{domain}", domain)


async def fetch_rss_query(query: str) -> list[tuple[str, datetime | None]]:
    """Busca livre no Google News (ex: 'concurso sefaz', 'edital receita federal')."""
    return await _fetch(query, query)
