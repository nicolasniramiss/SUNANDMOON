"""
test_links.py — Diagnóstico de extract_links nos portais monitorados.

Uso:
    python test_links.py
"""

import asyncio
from urllib.parse import urlparse
from playwright.async_api import async_playwright
from extractor import date_from_url, TIMEOUT_MS

WATCHED_URLS = [
    "https://www.estrategia.com/blog",
    "https://www.direcaoconcursos.com.br/noticias",
    "https://blog.grancursosonline.com.br",
    "https://www.folhadirigida.com.br/noticias",
    "https://folha.qconcursos.com/",
]


async def raw_links(section_url: str) -> list[str]:
    """Coleta TODOS os hrefs internos da página sem filtro de slug."""
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-setuid-sandbox",
                  "--disable-dev-shm-usage", "--disable-gpu"],
        )
        page = await browser.new_page()
        page.set_default_timeout(TIMEOUT_MS)
        await page.goto(section_url, wait_until="domcontentloaded", timeout=TIMEOUT_MS)

        base_host = urlparse(section_url).netloc
        hrefs: list[str] = await page.evaluate(
            """
            () => {
                const all = [...document.querySelectorAll('a[href]')];
                return [...new Set(all.map(a => a.href))].filter(h => h.startsWith('http'));
            }
            """
        )
        await browser.close()
        return [h for h in hrefs if urlparse(h).netloc == base_host]


async def main() -> None:
    for section_url in WATCHED_URLS:
        print(f"\n{'='*60}")
        print(f"SEÇÃO: {section_url}")
        print("="*60)

        links = await raw_links(section_url)

        if not links:
            print("  ⚠ Nenhum link interno encontrado.")
            continue

        print(f"  Total de links internos: {len(links)}\n")

        # Agrupa por slug length para entender a distribuição
        for link in sorted(links, key=lambda h: len(urlparse(h).path.rstrip("/").rsplit("/", 1)[-1]), reverse=True)[:30]:
            path = urlparse(link).path.rstrip("/")
            slug = path.rsplit("/", 1)[-1]
            data = date_from_url(link)
            data_str = data.date().isoformat() if data else ""
            print(f"  slug={len(slug):>3}chars | {data_str:<12} | {link}")


if __name__ == "__main__":
    asyncio.run(main())
