"""
main.py — Entrypoint do pipeline de ingestão (Fase 01).

Modos de execução:
  python main.py --url <url>          → Modo Sol (extração pontual via CLI)
  python main.py --daemon             → Modo Lua (scheduler) + bot Discord
  python main.py --daemon --no-discord → Modo Lua sem bot Discord

Ambos os modos usam Discord:
  Modo Sol  → usuário envia !extrair <url>, bot responde com o texto extraído.
  Modo Lua  → scheduler detecta artigo novo, bot posta automaticamente no canal.

O banco SQLite é inicializado em ambos os modos antes de qualquer operação.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import signal
import sys

import structlog
from dotenv import load_dotenv

load_dotenv()  # carrega .env antes de qualquer import que leia os.getenv

from database import init_db
from extractor import extract_article
from models import ExtractionResult
from scheduler import build_scheduler, lua_job

# ── Logging ───────────────────────────────────────────────────────────────────

import os

_LOG_LEVEL: str = os.getenv("LOG_LEVEL", "INFO").upper()

structlog.configure(
    wrapper_class=structlog.make_filtering_bound_logger(
        getattr(logging, _LOG_LEVEL, logging.INFO)
    ),
    processors=[
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.processors.add_log_level,
        structlog.processors.JSONRenderer(),
    ],
)

log = structlog.get_logger(__name__)


# ── Validação de configuração ─────────────────────────────────────────────────

def _fail(msg: str) -> None:
    log.error("env_validation_failed", reason=msg)
    sys.exit(1)


def _require_json_array(name: str, *, allow_empty: bool = True) -> None:
    raw = os.getenv(name, "[]" if allow_empty else None)
    if raw is None:
        _fail(f"{name} não definida no ambiente.")
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        _fail(f"{name} não é JSON válido ({exc}). Ex: {name}=[\"https://...\"]")
    if not isinstance(value, list):
        _fail(f"{name} precisa ser um JSON array, recebeu {type(value).__name__}.")


def _require_positive_int(name: str, default: str) -> None:
    raw = os.getenv(name, default)
    try:
        value = int(raw)
    except ValueError:
        _fail(f"{name} precisa ser inteiro (recebeu '{raw}').")
    if value <= 0:
        _fail(f"{name} precisa ser > 0 (recebeu {value}).")


def _validate_env(*, daemon: bool, enable_discord: bool) -> None:
    """Valida variáveis de ambiente no startup. Encerra com exit 1 em erro."""
    _require_json_array("WATCHED_URLS")
    _require_json_array("RSS_DOMAINS")
    _require_json_array("EXCLUDE_SELECTORS")
    _require_positive_int("POLL_INTERVAL_MINUTES", "15")
    _require_positive_int("PLAYWRIGHT_TIMEOUT_MS", "30000")

    if daemon and not os.getenv("GEMINI_API_KEY"):
        _fail("GEMINI_API_KEY é obrigatória em modo --daemon (usada pelo Fase 2/LLM via Gemini).")

    if daemon and enable_discord:
        if not os.getenv("DISCORD_TOKEN"):
            _fail("DISCORD_TOKEN é obrigatório em --daemon sem --no-discord.")
        if not os.getenv("DISCORD_CHANNEL_ID"):
            _fail("DISCORD_CHANNEL_ID é obrigatório em --daemon sem --no-discord.")


# ── Modo Sol — CLI ────────────────────────────────────────────────────────────

async def run_sol(url: str) -> None:
    await init_db()
    log.info("sol_start", url=url)

    from database import insert_result

    result: ExtractionResult = await extract_article(url, modo="sol")
    await insert_result(result)

    if result.success:
        print(result.texto)
        log.info("sol_success", url=url, chars=len(result.texto or ""))
    else:
        log.error("sol_failed", url=url, erro=result.erro)
        raise SystemExit(1)


# ── Modo Manual — texto livre, sem URL ────────────────────────────────────────

async def run_manual(texto: str) -> None:
    """Gera carrossel a partir de texto livre. LLM + renderiza, sem extrair URL."""
    import re as _re
    from llm_processor import processar_texto_noticia
    from image_renderer import render_slides

    await init_db()

    pseudo_url = f"manual://{int(asyncio.get_event_loop().time())}"
    log.info("manual_start", chars=len(texto))

    copy = await processar_texto_noticia(texto)
    log.info("manual_llm_done", orgao=copy.get("logo_orgao_tag"))

    slug = _re.sub(r"[^a-z0-9]", "_", pseudo_url.lower())[-50:]
    paths = await render_slides(copy, url_slug=slug, imagens=[])
    log.info("manual_render_done", paths=[str(p) for p in paths])
    print("Slides gerados:")
    for p in paths:
        print(" ", p)


async def run_manual_imagem(image_path: str) -> None:
    """Gera carrossel a partir de uma imagem (print/foto de notícia)."""
    import mimetypes as _mt
    import re as _re
    from pathlib import Path as _Path
    from llm_processor import processar_imagem_noticia
    from image_renderer import render_slides

    await init_db()

    p = _Path(image_path)
    if not p.exists():
        log.error("manual_imagem_not_found", path=image_path)
        raise SystemExit(f"Arquivo não encontrado: {image_path}")

    mime = _mt.guess_type(str(p))[0] or "image/jpeg"
    image_bytes = p.read_bytes()
    log.info("manual_imagem_start", path=str(p), bytes=len(image_bytes), mime=mime)

    copy = await processar_imagem_noticia(image_bytes, mime_type=mime)
    log.info("manual_imagem_llm_done", orgao=copy.get("logo_orgao_tag"))

    slug = _re.sub(r"[^a-z0-9]", "_", p.stem.lower())[-50:]
    paths = await render_slides(copy, url_slug=slug, imagens=[])
    log.info("manual_imagem_render_done", paths=[str(p) for p in paths])
    print("Slides gerados:")
    for x in paths:
        print(" ", x)


# ── Modo Lua — Daemon ─────────────────────────────────────────────────────────

async def run_daemon(enable_discord: bool = True) -> None:
    """
    Orquestra scheduler + bot Discord com graceful shutdown em SIGTERM/SIGINT.

    Por padrão, o primeiro lua_job só roda depois do primeiro tick do scheduler
    (POLL_INTERVAL_MINUTES). Para disparar imediatamente no startup (modo legado),
    defina LUA_RUN_ON_START=true no .env.
    """
    await init_db()
    log.info("daemon_started", discord_enabled=enable_discord)

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()

    def _handle_signal(signame: str) -> None:
        if not stop_event.is_set():
            log.info("signal_received", signal=signame)
            stop_event.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, _handle_signal, sig.name)

    async def on_new_result(result: ExtractionResult) -> None:
        log.info("downstream_ready", url=result.url, chars=len(result.texto or ""))
        if enable_discord:
            from discord_bot import post_lua_result
            await post_lua_result(result)

    scheduler = build_scheduler(on_new_result=on_new_result)
    scheduler.start()
    log.info("scheduler_started")

    if os.getenv("LUA_RUN_ON_START", "false").lower() in ("1", "true", "yes"):
        log.info("lua_kick_on_start")
        asyncio.create_task(lua_job(on_new_result=on_new_result))

    bot_task: asyncio.Task | None = None
    if enable_discord:
        from discord_bot import start_bot
        bot_task = asyncio.create_task(start_bot(), name="discord_bot")

    from asset_watcher import watch_assets
    watcher_task = asyncio.create_task(watch_assets(stop_event), name="asset_watcher")

    await stop_event.wait()
    log.info("shutdown_starting")

    # 1. Para scheduler de aceitar novos jobs e aguarda em-andamento (30s máx)
    try:
        await asyncio.wait_for(
            asyncio.to_thread(scheduler.shutdown, wait=True),
            timeout=30,
        )
        log.info("scheduler_shutdown_ok")
    except asyncio.TimeoutError:
        log.warning("scheduler_shutdown_timeout", forced=True)
        scheduler.shutdown(wait=False)

    # 2. Fecha bot Discord
    if enable_discord:
        from discord_bot import bot as _discord_bot, _thread_pool
        try:
            await asyncio.wait_for(_discord_bot.close(), timeout=10)
            log.info("discord_bot_closed")
        except asyncio.TimeoutError:
            log.warning("discord_bot_close_timeout")
        if bot_task and not bot_task.done():
            bot_task.cancel()
            try:
                await bot_task
            except (asyncio.CancelledError, Exception):
                pass

        # 3. Fecha thread pool (playwright/render) sem cancelar tasks em voo
        _thread_pool.shutdown(wait=True, cancel_futures=False)
        log.info("thread_pool_closed")

    if not watcher_task.done():
        watcher_task.cancel()
        try:
            await watcher_task
        except (asyncio.CancelledError, Exception):
            pass

    log.info("shutdown_complete")


# ── CLI ───────────────────────────────────────────────────────────────────────

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pipeline-fase1",
        description="Pipeline de ingestão de notícias — Fase 01",
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "--url",
        metavar="URL",
        help="Modo Sol: extrai o texto do artigo na URL informada.",
    )
    group.add_argument(
        "--manual",
        metavar="TEXTO",
        help="Modo Manual: gera carrossel a partir de texto livre, sem extrair URL.",
    )
    group.add_argument(
        "--manual-imagem",
        metavar="PATH",
        help="Modo Manual: gera carrossel a partir de uma imagem (print/foto de notícia).",
    )
    group.add_argument(
        "--daemon",
        action="store_true",
        help="Modo Lua: inicia o scheduler de polling em background.",
    )
    parser.add_argument(
        "--no-discord",
        action="store_true",
        default=False,
        help="(--daemon apenas) Desabilita o bot Discord.",
    )
    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()

    _validate_env(daemon=args.daemon, enable_discord=not args.no_discord)

    if args.url:
        asyncio.run(run_sol(args.url))
    elif args.manual:
        asyncio.run(run_manual(args.manual))
    elif args.manual_imagem:
        asyncio.run(run_manual_imagem(args.manual_imagem))
    elif args.daemon:
        asyncio.run(run_daemon(enable_discord=not args.no_discord))


if __name__ == "__main__":
    main()
