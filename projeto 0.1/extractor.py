"""
extractor.py — Núcleo de extração de texto via Playwright (Chromium headless).

Expõe duas funções públicas:
- extract_article(url, modo)  →  ExtractionResult  (Modo Sol e Modo Lua compartilham)
- extract_links(url)          →  list[str]          (Modo Lua: varredura de seção)

Configuração via variáveis de ambiente:
  PLAYWRIGHT_TIMEOUT_MS  (int,  default 30000)
  ARTICLE_SELECTOR       (str,  default "article")
  EXCLUDE_SELECTORS      (JSON, default '["header","footer","nav"]')
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from datetime import datetime, timezone
from dateutil import parser as dateutil_parser
from typing import Literal
from urllib.parse import urljoin, urlparse

import structlog
from playwright_stealth import Stealth

_stealth = Stealth()
from playwright.async_api import (
    Browser,
    BrowserContext,
    Page,
    Playwright,
    TimeoutError as PWTimeoutError,
    async_playwright,
)

from models import ExtractionResult, ImagemArtigo

log = structlog.get_logger(__name__)

# ── Configuração ──────────────────────────────────────────────────────────────

TIMEOUT_MS: int = int(os.getenv("PLAYWRIGHT_TIMEOUT_MS", "30000"))
ARTICLE_SELECTOR: str = os.getenv("ARTICLE_SELECTOR", "article")
EXCLUDE_SELECTORS: list[str] = json.loads(
    os.getenv("EXCLUDE_SELECTORS", '["header", "footer", "nav"]')
)
_MAX_RETRIES: int = 2
_RETRY_BACKOFF_S: float = 5.0


# ── Helpers internos ──────────────────────────────────────────────────────────

def _is_valid_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
        return parsed.scheme in {"http", "https"} and bool(parsed.netloc)
    except ValueError:
        return False


def date_from_url(url: str) -> datetime | None:
    """
    Tenta extrair a data de publicação diretamente da URL.
    Cobre os padrões mais comuns em portais brasileiros:
      /2026/04/20/  →  2026-04-20
      /20/04/2026/  →  2026-04-20
      -20-04-2026   →  2026-04-20
    Retorna datetime UTC ao meio-dia ou None se não encontrar.
    """
    patterns = [
        r"/(\d{4})/(\d{2})/(\d{2})/",   # /ano/mes/dia/
        r"/(\d{2})/(\d{2})/(\d{4})/",   # /dia/mes/ano/
        r"-(\d{2})-(\d{2})-(\d{4})",    # -dia-mes-ano
    ]
    for pat in patterns:
        m = re.search(pat, url)
        if not m:
            continue
        a, b, c = m.group(1), m.group(2), m.group(3)
        try:
            if len(a) == 4:             # ano/mes/dia
                return datetime(int(a), int(b), int(c), 12, 0, tzinfo=timezone.utc)
            else:                       # dia/mes/ano ou dia-mes-ano
                return datetime(int(c), int(b), int(a), 12, 0, tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


async def _remove_elements(page: Page, selectors: list[str]) -> None:
    """Remove elementos do DOM antes de capturar o innerText."""
    for selector in selectors:
        await page.evaluate(
            """
            (sel) => {
                document.querySelectorAll(sel).forEach(el => el.remove());
            }
            """,
            selector,
        )


_BLOCK_PATTERNS: list[str] = [
    "acesso bloqueado",
    "acesso ao site foi bloqueado",
    "padrões de navegação suspeitos",
    "just a moment",
    "checking your browser",
    "enable javascript and cookies",
    "cloudflare",
    "access denied",
    "403 forbidden",
    "verificando seu navegador",
    "verificando se você é humano",
    "datadome",
    "perimeter81",
    "bot protection",
    "captcha",
]


def _looks_like_block_page(text: str) -> bool:
    lower = text.lower()
    return any(pat in lower for pat in _BLOCK_PATTERNS) and len(text) < 2000


async def _extract_text_from_page(page: Page) -> str | None:
    """
    Aguarda o seletor principal, remove ruído e retorna o innerText limpo.
    Retorna None se o seletor não for encontrado dentro do timeout.
    """
    try:
        await page.wait_for_selector(ARTICLE_SELECTOR, timeout=TIMEOUT_MS)
    except PWTimeoutError:
        log.warning("selector_not_found", selector=ARTICLE_SELECTOR, url=page.url)
        pass

    await _remove_elements(page, EXCLUDE_SELECTORS)

    locator = page.locator(ARTICLE_SELECTOR).first
    count = await page.locator(ARTICLE_SELECTOR).count()

    if count == 0:
        text: str = await page.evaluate("document.body.innerText")
    else:
        text = await locator.inner_text()

    text = text.strip()
    if not text:
        return None

    if _looks_like_block_page(text):
        log.warning("block_page_detected", url=page.url, snippet=text[:120])
        return None

    return text


async def _extract_article_images(page: Page) -> list[ImagemArtigo]:
    """
    Coleta <img> dentro do ARTICLE_SELECTOR (ou body como fallback).
    Retorna dimensões naturais + alt; o renderer depois decide qual usar.
    """
    raw: list[dict] = await page.evaluate(
        """
        (selector) => {
            const root = document.querySelector(selector) || document.body;
            const imgs = [...root.querySelectorAll('img')];
            return imgs.map(el => ({
                url:     el.currentSrc || el.src || '',
                alt:     (el.getAttribute('alt')   || '').slice(0, 300),
                largura: el.naturalWidth  || el.width  || 0,
                altura:  el.naturalHeight || el.height || 0,
            })).filter(o => o.url && o.url.startsWith('http'));
        }
        """,
        ARTICLE_SELECTOR,
    )
    seen: set[str] = set()
    result: list[ImagemArtigo] = []
    for item in raw:
        if item["url"] in seen:
            continue
        seen.add(item["url"])
        result.append(ImagemArtigo(
            url=item["url"],
            alt=item.get("alt", ""),
            largura=int(item.get("largura") or 0),
            altura=int(item.get("altura") or 0),
        ))
    return result


async def _extract_published_date(page: Page) -> datetime | None:
    """
    Tenta extrair a data de publicação do artigo a partir de meta tags.
    Verifica em ordem: article:published_time, datePublished (JSON-LD), og:updated_time.
    Retorna datetime com tzinfo UTC ou None se não encontrar.
    """
    raw: str | None = await page.evaluate(
        """
        () => {
            const selectors = [
                'meta[property="article:published_time"]',
                'meta[name="article:published_time"]',
                'meta[property="og:updated_time"]',
                'meta[itemprop="datePublished"]',
                'time[datetime]',
            ];
            for (const sel of selectors) {
                const el = document.querySelector(sel);
                if (el) return el.getAttribute('content') || el.getAttribute('datetime');
            }
            // Tenta JSON-LD
            const scripts = document.querySelectorAll('script[type="application/ld+json"]');
            for (const s of scripts) {
                try {
                    const data = JSON.parse(s.textContent);
                    if (data.datePublished) return data.datePublished;
                } catch (_) {}
            }
            return null;
        }
        """
    )
    if not raw:
        return None
    try:
        dt = dateutil_parser.parse(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


# ── API pública ───────────────────────────────────────────────────────────────

async def extract_article(
    url: str,
    modo: Literal["sol", "lua"],
    playwright: Playwright | None = None,
) -> ExtractionResult:
    """
    Navega até `url`, extrai o innerText do artigo e retorna um ExtractionResult.

    Parâmetros
    ----------
    url        : URL canônica do artigo.
    modo       : 'sol' (event-driven) ou 'lua' (polling).
    playwright : instância Playwright já inicializada. Se None, cria uma temporária.
                 Passe uma instância gerenciada externamente para reuso de browser
                 em loops do Modo Lua.

    Retorna
    -------
    ExtractionResult com `texto` preenchido em caso de sucesso ou `erro` em falha.
    """
    if not _is_valid_url(url):
        return ExtractionResult(
            url=url,
            modo=modo,
            erro=f"URL inválida: {url!r}",
        )

    _own_playwright = playwright is None

    async def _run(pw: Playwright) -> ExtractionResult:
        browser: Browser = await pw.chromium.launch(
            headless=True,
            args=[
                "--no-sandbox",
                "--disable-setuid-sandbox",
                "--disable-dev-shm-usage",
                "--disable-gpu",
            ],
        )
        context: BrowserContext = await browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            viewport={"width": 1366, "height": 768},
            locale="pt-BR",
        )
        page: Page = await context.new_page()
        await _stealth.apply_stealth_async(page)
        page.set_default_timeout(TIMEOUT_MS)

        last_error: str | None = None

        for attempt in range(1, _MAX_RETRIES + 2):  # tentativas: 1, 2, 3
            try:
                log.info("navigating", url=url, modo=modo, attempt=attempt)
                await page.goto(url, wait_until="domcontentloaded", timeout=TIMEOUT_MS)
                # URL final após redirects (ex: Google News → artigo original)
                final_url = page.url or url
                texto = await _extract_text_from_page(page)
                publicado_em = date_from_url(final_url) or await _extract_published_date(page)
                # Captura imagens ANTES de fechar o browser; coleta ocorre após
                # o _remove_elements, então só sobram <img> do artigo.
                try:
                    imagens = await _extract_article_images(page)
                except Exception as exc:  # noqa: BLE001
                    log.warning("image_extraction_failed", url=final_url, error=str(exc))
                    imagens = []
                await browser.close()
                return ExtractionResult(
                    url=final_url,
                    modo=modo,
                    texto=texto,
                    publicado_em=publicado_em,
                    capturado_em=datetime.now(tz=timezone.utc),
                    imagens=imagens,
                )
            except PWTimeoutError as exc:
                last_error = f"TimeoutError (attempt {attempt}): {exc}"
                log.warning("timeout_error", url=url, attempt=attempt)
            except Exception as exc:  # noqa: BLE001
                last_error = f"{type(exc).__name__} (attempt {attempt}): {exc}"
                log.error("extraction_error", url=url, attempt=attempt, error=last_error)

            if attempt <= _MAX_RETRIES:
                await asyncio.sleep(_RETRY_BACKOFF_S)

        await browser.close()
        return ExtractionResult(
            url=url,
            modo=modo,
            capturado_em=datetime.now(tz=timezone.utc),
            erro=last_error,
        )

    if _own_playwright:
        async with async_playwright() as pw:
            return await _run(pw)
    else:
        return await _run(playwright)


async def extract_links(
    section_url: str,
    playwright: Playwright | None = None,
) -> list[str]:
    """
    Acessa uma URL de seção (ex: página de "Últimas Notícias") e retorna
    a lista de hrefs absolutos de artigos encontrados.

    Usa heurística: coleta todos os <a href> dentro de <article>, <main>
    ou <ul> com classe contendo 'list', 'news', 'noticias', 'posts'.
    """
    if not _is_valid_url(section_url):
        log.error("invalid_section_url", url=section_url)
        return []

    _own_playwright = playwright is None

    async def _run(pw: Playwright) -> list[str]:
        browser: Browser = await pw.chromium.launch(
            headless=True,
            args=[
                "--no-sandbox",
                "--disable-setuid-sandbox",
                "--disable-dev-shm-usage",
                "--disable-gpu",
            ],
        )
        context: BrowserContext = await browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            viewport={"width": 1366, "height": 768},
            locale="pt-BR",
        )
        page: Page = await context.new_page()
        await _stealth.apply_stealth_async(page)
        page.set_default_timeout(TIMEOUT_MS)

        try:
            await page.goto(section_url, wait_until="domcontentloaded", timeout=TIMEOUT_MS)
            # Aguarda JS renderizar o conteúdo (React/Next.js)
            try:
                await page.wait_for_load_state("networkidle", timeout=8000)
            except PWTimeoutError:
                pass  # continua mesmo se networkidle não estabilizar

            hrefs: list[str] = await page.evaluate(
                """
                () => {
                    const all = [...document.querySelectorAll('a[href]')];
                    return [...new Set(all.map(a => a.href))].filter(h => h.startsWith('http'));
                }
                """
            )
            base_host = urlparse(section_url).netloc
            section_path = urlparse(section_url).path.rstrip("/")

            filtered = []
            for h in hrefs:
                parsed = urlparse(h)
                if parsed.netloc != base_host:
                    continue
                path = parsed.path.rstrip("/")
                slug = path.rsplit("/", 1)[-1]

                # Deve estar sob o mesmo caminho de seção
                if not path.startswith(section_path):
                    continue
                # Slug mínimo de 15 chars
                if len(slug) < 15:
                    continue
                # Descarta páginas agregadoras do direcaoconcursos (-gc no final)
                if slug.endswith("-gc"):
                    continue
                # Descarta subcategorias de estado (/concursos/<estado>)
                if re.search(r"/concursos/[a-z-]+$", path):
                    continue

                filtered.append(h)

            log.info("links_extracted", section_url=section_url, total=len(hrefs), filtered=len(filtered))
            return filtered
        except Exception as exc:  # noqa: BLE001
            log.error("link_extraction_error", url=section_url, error=str(exc))
            return []
        finally:
            await browser.close()

    if _own_playwright:
        async with async_playwright() as pw:
            return await _run(pw)
    else:
        return await _run(playwright)
