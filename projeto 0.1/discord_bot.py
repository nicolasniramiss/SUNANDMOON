"""
discord_bot.py — Interface Discord para Modo Sol e Modo Lua.

Comandos:
  !extrair <url>  → Modo Sol: extrai, processa com LLM e entrega slides no canal
  !status         → Mostra status amigável do serviço sunandmoon
  !limpar         → Apaga mensagens do canal (requer permissão)

Modo Lua — postagem automática:
  post_lua_result(result) → chamada pelo scheduler; processa e posta slides

Requer variáveis de ambiente:
  DISCORD_TOKEN      — token do bot
  DISCORD_CHANNEL_ID — ID do canal de output (int)
"""

from __future__ import annotations

import asyncio
import os
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

import discord
import structlog
from discord.ext import commands

from database import insert_result, update_error, update_payload
from extractor import extract_article
from models import ExtractionResult

# Playwright não pode rodar no mesmo event loop do discord.py no WSL2.
# Extração e renderização de slides rodam em threads separadas com asyncio.run().
_thread_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="playwright")

# Mapeia message_id → metadados do post pendente de aprovação humana.
# Populado após envio dos slides; limpo após ação (✅ ❗ ❌).
_pending_posts: dict[int, dict] = {}

_REACT_APPROVE  = "✅"
_REACT_SCHEDULE = "❗"
_REACT_REJECT   = "❌"
_REACTIONS = (_REACT_APPROVE, _REACT_SCHEDULE, _REACT_REJECT)

log = structlog.get_logger(__name__)

DISCORD_TOKEN: str = os.getenv("DISCORD_TOKEN", "")
DISCORD_CHANNEL_IDS: list[int] = [
    int(x) for x in os.getenv("DISCORD_CHANNEL_ID", "0").split(",") if x.strip().isdigit()
]
DISCORD_CHANNEL_ID: int = DISCORD_CHANNEL_IDS[0] if DISCORD_CHANNEL_IDS else 0
DISCORD_IGNORED_CHANNEL_IDS: set[int] = {
    int(x) for x in os.getenv("DISCORD_IGNORED_CHANNEL_IDS", "1348009356440113204").split(",") if x.strip().isdigit()
}
SERVICE_NAME: str = os.getenv("SERVICE_NAME", "sunandmoon")

intents = discord.Intents.default()
intents.message_content = True

bot = commands.Bot(command_prefix="!", intents=intents)


# ── Helpers de thread ─────────────────────────────────────────────────────────

async def _extract_in_thread(url: str, modo: Literal["sol", "lua"]) -> ExtractionResult:
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(
        _thread_pool,
        lambda: asyncio.run(extract_article(url, modo=modo)),
    )


async def _render_slides_in_thread(
    copy: dict,
    url_slug: str,
    imagens: list | None = None,
    three_slides: bool = False,
    css_extra: str = "",
    bg_tag_override: str | None = None,
    documento_path_override: str | None = None,
    logo_path_override: str | None = None,
) -> list[Path]:
    from image_renderer import render_slides
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(
        _thread_pool,
        lambda: asyncio.run(render_slides(
            copy, url_slug,
            imagens=imagens,
            three_slides=three_slides,
            css_extra=css_extra,
            bg_tag_override=bg_tag_override,
            documento_path_override=documento_path_override,
            logo_path_override=logo_path_override,
        )),
    )


# ── Pipeline LLM + slides ─────────────────────────────────────────────────────

async def _process_and_post_slides(
    result: ExtractionResult,
    channel: discord.abc.Messageable,
    status_msg: discord.Message | None = None,
    pre_copy: dict | None = None,
    skip_dedup: bool = False,
    three_slides: bool = False,
) -> None:
    """Roda LLM + renderiza slides + posta no canal.

    Se `pre_copy` for fornecido (ex.: já gerado a partir de imagem multimodal),
    pula a Fase 2 e vai direto pro render.
    """
    from llm_processor import processar_texto_noticia, LLMProcessingError, verificar_duplicata
    from database import get_historico_recente

    async def _edit(text: str) -> None:
        if status_msg:
            try:
                await status_msg.edit(content=text)
            except Exception:
                pass

    # Deduplicação — compara com histórico antes de chamar o LLM principal
    if not skip_dedup and pre_copy is None and result.texto:
        try:
            historico = await get_historico_recente(limit=60, days=30)
            if historico:
                is_dup, sim, motivo = await asyncio.wait_for(
                    verificar_duplicata(result.texto, historico),
                    timeout=30,
                )
                if is_dup:
                    await _edit(
                        f"🔁 **Notícia duplicada** (similaridade {sim:.0%}) — descartada.\n"
                        f"Motivo: _{motivo}_"
                    )
                    log.info("dedup_blocked", url=result.url, similaridade=sim, motivo=motivo)
                    await update_error(result.url, f"dedup_blocked: {motivo}")
                    return
        except asyncio.TimeoutError:
            log.warning("dedup_timeout", url=result.url)
        except Exception as exc:
            log.warning("dedup_error", url=result.url, error=str(exc))

    # Fase 2 — LLM (pula se já temos copy pronta de imagem multimodal)
    if pre_copy is not None:
        copy = pre_copy
        log.info("llm_skipped_using_pre_copy", url=result.url)
    else:
        if not result.texto:
            await channel.send("⚠️ Texto extraído está vazio, nada a processar.")
            return
        await _edit("🤖 Processando com IA...")
        log.info("llm_start", url=result.url)
        try:
            copy = await asyncio.wait_for(
                processar_texto_noticia(result.texto),
                timeout=180,
            )
        except asyncio.TimeoutError:
            await _edit("❌ Timeout na API da IA (>180s). Tente novamente.")
            log.error("llm_timeout", url=result.url)
            await update_error(result.url, "llm_timeout")
            return
        except Exception as exc:
            await _edit(f"❌ Falha na IA: `{exc}`")
            log.error("llm_failed", url=result.url, error=str(exc))
            await update_error(result.url, f"llm_failed: {exc}")
            return

    log.info("llm_done", url=result.url)
    import json as _json
    await update_payload(result.url, _json.dumps(copy, ensure_ascii=False))

    # Validação pós-LLM: só publica SEFAZ, RFB, BACEN ou ISS
    tag = (copy.get("logo_orgao_tag") or "").lower()
    _ALLOWED_PREFIXES = ("sefaz_", "iss_")
    _ALLOWED_EXACT = {"receita_federal", "rfb", "bacen", "banco_central"}
    if not (tag.startswith(_ALLOWED_PREFIXES) or tag in _ALLOWED_EXACT):
        await _edit(f"🚫 Notícia fora do escopo fiscal (`{tag or 'sem tag'}`). Descartada.")
        log.info("skip_not_fiscal_tag", url=result.url, tag=tag)
        await update_error(result.url, f"skip_not_fiscal_tag: {tag}")
        return

    # Auto-detecta 3 slides: notícia longa (>800 chars) com card de dados completo
    if not three_slides:
        s2 = copy.get("slide_2", {})
        card_filled = sum(1 for k in ("status", "banca", "vagas", "cargo", "salario", "requisito") if s2.get(k))
        if card_filled >= 3 and len(result.texto or "") > 800:
            three_slides = True

    # Fase 3 — renderizar slides
    await _edit("🎨 Gerando slides...")
    slug = re.sub(r"[^a-z0-9]", "_", (result.url or "").lower())[-50:]
    try:
        paths = await asyncio.wait_for(
            _render_slides_in_thread(copy, slug, imagens=result.imagens, three_slides=three_slides),
            timeout=120,
        )
    except asyncio.TimeoutError:
        await _edit("❌ Timeout ao renderizar slides (>120s).")
        log.error("render_timeout", url=result.url)
        await update_error(result.url, "render_timeout")
        return
    except Exception as exc:
        await _edit(f"❌ Falha ao renderizar: `{exc}`")
        log.error("render_failed", url=result.url, error=str(exc))
        await update_error(result.url, f"render_failed: {exc}")
        return

    log.info("render_done", url=result.url, slides=len(paths))

    legenda = copy.get("legenda", "")
    files = [discord.File(str(p), filename=p.name) for p in paths]
    content = (
        f"📸 **Slides prontos** — `{result.url}`"
        + (f"\n\n**Legenda:**\n{legenda}" if legenda else "")
        + f"\n\n✅ Publicar agora  |  ❗ Agendar  |  ❌ Refazer"
    )

    if status_msg:
        try:
            await status_msg.delete()
        except Exception:
            pass

    post_msg = await channel.send(content=content, files=files)
    _pending_posts[post_msg.id] = {
        "copy":         copy,
        "paths":        paths,
        "slug":         slug,
        "result":       result,
        "legenda":      legenda,
        "channel":      channel,
        "three_slides": three_slides,
    }
    for emoji in _REACTIONS:
        await post_msg.add_reaction(emoji)

    log.info("slides_posted_discord", url=result.url, slides=len(paths))


# ── Eventos ───────────────────────────────────────────────────────────────────

@bot.event
async def on_ready() -> None:
    log.info("discord_bot_ready", user=str(bot.user))


# ── !status ───────────────────────────────────────────────────────────────────

@bot.command(name="status")
async def status_cmd(ctx: commands.Context) -> None:
    """!status — Mostra o estado do serviço de forma amigável."""
    # !status funciona em qualquer canal — sem restrição de canal

    proc = await asyncio.create_subprocess_shell(
        f"systemctl status {SERVICE_NAME} --no-pager -l 2>&1 | tail -40",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=10)
    except asyncio.TimeoutError:
        log.error("status_subprocess_timeout", service=SERVICE_NAME)
        try:
            proc.kill()
            await proc.wait()
        except Exception:
            pass
        await ctx.reply("⚠️ Timeout ao consultar o systemd (>10s). Tente novamente em instantes.")
        return
    raw = stdout.decode(errors="replace")

    if not raw.strip():
        await ctx.reply(f"❓ Sem resposta do serviço `{SERVICE_NAME}`. Verifique se o nome está correto.")
        return

    state_emoji = "❓"
    state_text = "Desconhecido"
    since = ""
    pid = ""
    memory = ""
    log_entries: list[str] = []

    # prefixo journald: "Apr 20 05:07:00 host process[pid]: "
    _journal_prefix = re.compile(r"^[A-Z][a-z]{2}\s+\d+\s+[\d:]+\s+\S+\s+\S+:\s*")

    for line in raw.splitlines():
        stripped = line.strip()
        low = stripped.lower()

        if "active:" in low:
            if "running" in low:
                state_emoji, state_text = "🟢", "Rodando normalmente"
            elif "failed" in low:
                state_emoji, state_text = "🔴", "Falhou"
            elif "inactive" in low:
                state_emoji, state_text = "⚫", "Inativo / parado"
            elif "activating" in low:
                state_emoji, state_text = "🟡", "Iniciando..."
            elif "deactivating" in low:
                state_emoji, state_text = "🟠", "Encerrando..."
            m = re.search(r"since\s+.+?(\d{4}-\d{2}-\d{2}\s+[\d:]+)[^;]*", stripped, re.IGNORECASE)
            if m:
                since = m.group(1)

        elif "main pid:" in low:
            m = re.search(r"main pid:\s*(\d+)", stripped, re.IGNORECASE)
            if m:
                pid = m.group(1)

        elif "memory:" in low:
            m = re.search(r"memory:\s*(.+)", stripped, re.IGNORECASE)
            if m:
                memory = m.group(1).strip()

        elif _journal_prefix.match(stripped):
            # linha de log — remove prefixo journald e parseia JSON se possível
            body = _journal_prefix.sub("", stripped).strip()
            entry = _parse_log_line(body)
            if entry:
                log_entries.append(entry)

    parts = [f"{state_emoji} **Sun & Moon** — {state_text}"]
    if since:
        parts.append(f"🕐 Em execução desde `{since}`")
    if pid:
        parts.append(f"⚙️ PID `{pid}`" + (f"  •  RAM `{memory}`" if memory else ""))
    if log_entries:
        recent = log_entries[-6:]
        parts.append("📋 **Últimas atividades:**\n" + "\n".join(f"• {e}" for e in recent))

    await ctx.reply("\n".join(parts))


def _parse_log_line(body: str) -> str | None:
    """Converte uma linha de log (JSON ou texto) em frase legível."""
    import json

    try:
        d = json.loads(body)
    except (json.JSONDecodeError, ValueError):
        # texto puro — retorna como está se não for vazio/ruído
        return body if len(body) > 5 else None

    event = d.get("event", "")
    level = d.get("level", "info")

    emoji = {"warning": "⚠️", "error": "❌", "critical": "🚨"}.get(level, "")

    # Traduz eventos conhecidos para frases amigáveis
    translations: dict[str, str] = {
        "rss_fetch":            "Buscando RSS de {domain}",
        "rss_fetched":          "RSS de {domain} — {count} artigos encontrados",
        "lua_scanning_rss":     "Monitorando {domain}",
        "navigating":           "Abrindo artigo: {url}",
        "selector_not_found":   "Conteúdo não encontrado em {url}",
        "article_extracted":    "Artigo extraído: {url} ({chars} chars)",
        "article_skipped":      "Artigo já visto: {url}",
        "lua_posted_discord":   "Slides postados no Discord: {url}",
        "llm_failed":           "Falha no LLM: {error}",
        "render_failed":        "Falha ao renderizar: {error}",
        "render_done":          "Slides gerados ({slides} slides)",
        "discord_bot_ready":    "Bot Discord conectado ({user})",
        "scheduler_started":    "Scheduler iniciado",
        "daemon_started":       "Serviço iniciado",
    }

    template = translations.get(event)
    if template:
        try:
            text = template.format(**d)
        except KeyError:
            text = event.replace("_", " ").capitalize()
        return f"{emoji} {text}".strip() if emoji else text

    # evento desconhecido — mostra event + campos relevantes
    extras = {k: v for k, v in d.items() if k not in ("event", "level", "timestamp") and isinstance(v, (str, int, float))}
    summary = event.replace("_", " ")
    if extras:
        summary += " — " + ", ".join(f"{k}: {v}" for k, v in list(extras.items())[:3])
    return f"{emoji} {summary}".strip() if emoji else summary


# ── !extrair (Modo Sol) ───────────────────────────────────────────────────────

@bot.command(name="extrair")
async def extrair(ctx: commands.Context, url: str = "") -> None:
    """!extrair <url> — Extrai artigo, processa e entrega os slides."""
    if ctx.channel.id in DISCORD_IGNORED_CHANNEL_IDS:
        return
    if DISCORD_CHANNEL_IDS and ctx.channel.id not in DISCORD_CHANNEL_IDS:
        return

    if not url:
        await ctx.reply("Uso: `!extrair <url>`")
        return

    msg = await ctx.reply("⏳ Extraindo artigo...")
    log.info("sol_triggered_discord", url=url)

    result: ExtractionResult = await _extract_in_thread(url, "sol")
    await insert_result(result)

    if not result.success:
        await msg.edit(content=f"❌ Falha na extração: `{result.erro}`")
        return

    await _process_and_post_slides(result, ctx.channel, status_msg=msg)


# ── !post_manual (Modo Sol manual — texto livre OU imagem anexada) ────────────

_IMAGE_MIMES = {"image/jpeg", "image/jpg", "image/png", "image/webp"}


@bot.command(name="post_manual")
async def post_manual(ctx: commands.Context, *, texto: str = "") -> None:
    """!post_manual <texto> | !post_manual + imagem anexada.

    Modos:
    - Texto: `!post_manual Concurso SEFAZ GO: provas em 17/05, faltam 24 dias.`
    - Imagem: anexa um print/foto da notícia e usa `!post_manual` (texto opcional).
    Pula a Fase 1 (extração) e o filtro de promoção.
    """
    if ctx.channel.id in DISCORD_IGNORED_CHANNEL_IDS:
        return
    if DISCORD_CHANNEL_IDS and ctx.channel.id not in DISCORD_CHANNEL_IDS:
        return

    image_attachment = next(
        (a for a in ctx.message.attachments if (a.content_type or "").lower() in _IMAGE_MIMES),
        None,
    )

    if not image_attachment and not texto.strip():
        await ctx.reply(
            "Uso: `!post_manual <texto>` ou `!post_manual` com **imagem anexada** "
            "(jpg/png/webp)."
        )
        return

    pseudo_url = f"manual://{int(asyncio.get_event_loop().time())}"

    # ── Caso A: imagem(ns) anexada(s) — pipeline multimodal ──────────────────
    if image_attachment:
        all_images = [a for a in ctx.message.attachments if (a.content_type or "").lower() in _IMAGE_MIMES]
        is_multi = len(all_images) > 1

        if is_multi:
            from llm_processor import processar_multiplas_imagens_noticia
            msg = await ctx.reply(f"⏳ Lendo {len(all_images)} imagens juntas e gerando carrossel...")
            log.info("sol_manual_multi_image_triggered", n=len(all_images))
            try:
                payloads: list[tuple[bytes, str]] = []
                for att in all_images:
                    payloads.append((
                        await att.read(),
                        (att.content_type or "image/jpeg"),
                    ))
            except Exception as exc:
                await msg.edit(content=f"❌ Falha ao baixar imagens: `{exc}`")
                return

            result = ExtractionResult(url=pseudo_url, modo="sol", texto=f"({len(all_images)} imagens)")
            await insert_result(result)

            try:
                copy = await asyncio.wait_for(
                    processar_multiplas_imagens_noticia(payloads),
                    timeout=240,
                )
            except asyncio.TimeoutError:
                await msg.edit(content="❌ Timeout na IA (>240s).")
                log.error("llm_multi_image_timeout")
                await update_error(pseudo_url, "llm_multi_image_timeout")
                return
            except Exception as exc:
                await msg.edit(content=f"❌ Falha na IA (multi-visão): `{exc}`")
                log.error("llm_multi_image_failed", error=str(exc))
                await update_error(pseudo_url, f"llm_multi_image_failed: {exc}")
                return

            await _process_and_post_slides(result, ctx.channel, status_msg=msg, pre_copy=copy, three_slides=True)
            return

        # Imagem única — fluxo original
        from llm_processor import processar_imagem_noticia
        msg = await ctx.reply("⏳ Lendo imagem e gerando carrossel...")
        log.info(
            "sol_manual_image_triggered",
            filename=image_attachment.filename,
            size=image_attachment.size,
            mime=image_attachment.content_type,
        )
        try:
            image_bytes = await image_attachment.read()
        except Exception as exc:
            await msg.edit(content=f"❌ Falha ao baixar imagem: `{exc}`")
            return

        result = ExtractionResult(url=pseudo_url, modo="sol", texto="(imagem)")
        await insert_result(result)

        try:
            copy = await asyncio.wait_for(
                processar_imagem_noticia(
                    image_bytes,
                    mime_type=(image_attachment.content_type or "image/jpeg"),
                ),
                timeout=180,
            )
        except asyncio.TimeoutError:
            await msg.edit(content="❌ Timeout na IA (>180s).")
            log.error("llm_image_timeout")
            await update_error(pseudo_url, "llm_image_timeout")
            return
        except Exception as exc:
            await msg.edit(content=f"❌ Falha na IA (visão): `{exc}`")
            log.error("llm_image_failed", error=str(exc))
            await update_error(pseudo_url, f"llm_image_failed: {exc}")
            return

        await _process_and_post_slides(result, ctx.channel, status_msg=msg, pre_copy=copy, three_slides=True)
        return

    # ── Caso B: texto livre — pipeline original ───────────────────────────────
    msg = await ctx.reply("⏳ Processando texto manual...")
    log.info("sol_manual_triggered_discord", chars=len(texto))

    result = ExtractionResult(url=pseudo_url, modo="sol", texto=texto)
    await insert_result(result)

    await _process_and_post_slides(result, ctx.channel, status_msg=msg, three_slides=True)


# ── !limpar ───────────────────────────────────────────────────────────────────

_BOT_COMMAND_PREFIXES = ("!extrair", "!status", "!limpar", "!post_manual")


def _should_delete(msg: discord.Message) -> bool:
    if msg.author.id == bot.user.id:
        return True
    return msg.content.strip().lower().startswith(_BOT_COMMAND_PREFIXES)


@bot.command(name="limpar")
@commands.has_permissions(manage_messages=True)
async def limpar(ctx: commands.Context) -> None:
    """!limpar — Apaga mensagens do bot e comandos enviados pelos usuários."""
    if ctx.channel.id in DISCORD_IGNORED_CHANNEL_IDS:
        return
    if DISCORD_CHANNEL_IDS and ctx.channel.id not in DISCORD_CHANNEL_IDS:
        return
    deleted = await ctx.channel.purge(limit=None, check=_should_delete)
    log.info("channel_purged", channel_id=ctx.channel.id, count=len(deleted))


@limpar.error
async def limpar_error(ctx: commands.Context, error: commands.CommandError) -> None:
    if isinstance(error, commands.MissingPermissions):
        await ctx.reply("Sem permissão para apagar mensagens.")


# ── Modo Lua — postagem automática ────────────────────────────────────────────

async def post_lua_result(result: ExtractionResult) -> None:
    """
    Chamada pelo scheduler quando o Modo Lua detecta artigo novo.
    Processa com LLM, renderiza slides e posta no canal configurado.
    """
    if not DISCORD_CHANNEL_IDS:
        log.warning("lua_post_skip", reason="DISCORD_CHANNEL_ID não configurado")
        return

    if not result.success:
        log.warning("lua_post_skip_failed", url=result.url, erro=result.erro)
        return

    log.info("lua_processing", url=result.url)
    for cid in DISCORD_CHANNEL_IDS:
        channel = bot.get_channel(cid)
        if channel is None:
            log.error("lua_post_channel_not_found", channel_id=cid)
            continue
        await _process_and_post_slides(result, channel, status_msg=None)


# ── Roteador de reações (✅ ❗ ❌) ────────────────────────────────────────────

async def _recover_post_data(message: discord.Message) -> dict | None:
    """Tenta reconstruir post_data a partir do banco quando não está em _pending_posts."""
    import re as _re
    m = _re.search(r"`((https?|manual)://[^`]+)`", message.content)
    if not m:
        return None
    url = m.group(1)
    slug = _re.sub(r"[^a-z0-9]", "_", url.lower())[-50:]

    import aiosqlite as _aiosqlite
    from database import DB_PATH
    import json as _json
    try:
        async with _aiosqlite.connect(DB_PATH) as db:
            db.row_factory = _aiosqlite.Row
            async with db.execute(
                "SELECT payload_json FROM processadas WHERE url = ?", (url,)
            ) as cur:
                row = await cur.fetchone()
    except Exception:
        return None
    if not row or not row["payload_json"]:
        return None

    from pathlib import Path as _Path
    from models import ExtractionResult
    out_dir = _Path("output") / slug
    paths = sorted(out_dir.glob("slide*.png")) if out_dir.exists() else []

    copy: dict = {}
    legenda = ""
    if row and row["payload_json"]:
        try:
            copy = _json.loads(row["payload_json"])
            legenda = copy.get("legenda", "")
        except Exception:
            pass

    if not paths and not copy:
        return None

    return {
        "copy":         copy,
        "paths":        paths,
        "slug":         slug,
        "result":       ExtractionResult(url=url),
        "legenda":      legenda,
        "channel":      message.channel,
        "three_slides": len(paths) >= 3,
        "_recovered":   True,
        "_has_copy":    bool(copy),
    }


@bot.event
async def on_reaction_add(reaction: discord.Reaction, user: discord.User | discord.Member) -> None:
    if user.bot:
        return
    if reaction.message.channel.id in DISCORD_IGNORED_CHANNEL_IDS:
        return
    post_data = _pending_posts.get(reaction.message.id)
    emoji = str(reaction.emoji)
    if emoji not in _REACTIONS:
        return
    if not post_data:
        if emoji == _REACT_REJECT:
            post_data = await _recover_post_data(reaction.message)
        if not post_data:
            return

    _pending_posts.pop(reaction.message.id, None)
    channel = reaction.message.channel

    if emoji == _REACT_APPROVE:
        await _handle_approve(user, post_data, channel)
    elif emoji == _REACT_SCHEDULE:
        await _handle_schedule(user, post_data, channel)
    elif emoji == _REACT_REJECT:
        await _handle_reject(user, post_data, channel)


@bot.event
async def on_raw_reaction_add(payload: discord.RawReactionActionEvent) -> None:
    """Captura reações em mensagens fora do cache (ex: posts anteriores ao restart)."""
    emoji_str = str(payload.emoji)
    log.info("raw_reaction", emoji=emoji_str, channel_id=payload.channel_id,
             message_id=payload.message_id, user_id=payload.user_id)

    if bot.user and payload.user_id == bot.user.id:
        return
    if emoji_str != _REACT_REJECT:
        return
    if payload.message_id in _pending_posts:
        return  # on_reaction_add já trata
    if payload.channel_id in DISCORD_IGNORED_CHANNEL_IDS:
        log.debug("raw_reaction_ignored_channel", channel_id=payload.channel_id)
        return

    channel = bot.get_channel(payload.channel_id)
    if channel is None:
        try:
            channel = await bot.fetch_channel(payload.channel_id)
        except Exception as exc:
            log.warning("raw_reaction_channel_fetch_failed", channel_id=payload.channel_id, error=str(exc))
            return

    try:
        message = await channel.fetch_message(payload.message_id)
    except Exception as exc:
        log.warning("raw_reaction_message_fetch_failed", message_id=payload.message_id, error=str(exc))
        return

    if not bot.user or message.author.id != bot.user.id:
        log.debug("raw_reaction_not_bot_message", author_id=message.author.id)
        return

    log.info("raw_reaction_recovering_post", message_id=payload.message_id)
    post_data = await _recover_post_data(message)
    if not post_data:
        log.warning("raw_reaction_recover_failed", message_id=payload.message_id)
        return

    user = bot.get_user(payload.user_id)
    if user is None:
        try:
            user = await bot.fetch_user(payload.user_id)
        except Exception:
            return
    await _handle_reject(user, post_data, channel)


async def _handle_approve(
    user: discord.User | discord.Member,
    post_data: dict,
    channel: discord.abc.Messageable,
) -> None:
    from instagram_poster import post_carousel, InstagramPostError
    msg = await channel.send(f"{user.mention} ⏳ Publicando no Instagram...")
    try:
        media_id = await asyncio.wait_for(
            post_carousel(post_data["paths"], post_data["legenda"]),
            timeout=120,
        )
        await msg.edit(content=f"{user.mention} ✅ Publicado! ID: `{media_id}`")
        log.info("instagram_approved_posted", media_id=media_id)
    except InstagramPostError as exc:
        await msg.edit(content=f"{user.mention} ❌ Falha na API do Instagram:\n```{exc}```")
        log.error("instagram_post_failed", error=str(exc))
    except asyncio.TimeoutError:
        await msg.edit(content=f"{user.mention} ❌ Timeout ao publicar (>120s).")
        log.error("instagram_post_timeout")


async def _handle_schedule(
    user: discord.User | discord.Member,
    post_data: dict,
    channel: discord.abc.Messageable,
) -> None:
    from instagram_poster import post_carousel, InstagramPostError
    ask = await channel.send(
        f"{user.mention} 📅 Informe a data e hora no formato:\n`DD/MM/YYYY HH:MM AM` ou `DD/MM/YYYY HH:MM PM`"
    )

    def _check(m: discord.Message) -> bool:
        return m.author.id == user.id and m.channel.id == channel.id

    try:
        reply = await bot.wait_for("message", check=_check, timeout=300)
    except asyncio.TimeoutError:
        await ask.edit(content=f"{user.mention} ⏰ Tempo esgotado. Use ❗ novamente para reagendar.")
        _pending_posts[ask.id] = post_data  # devolve ao pool
        return

    raw = reply.content.strip()
    scheduled_unix = _parse_schedule_dt(raw)
    if scheduled_unix is None:
        await channel.send(
            f"{user.mention} ⚠️ Formato inválido. Use: `DD/MM/YYYY HH:MM AM/PM`\nEx: `25/06/2026 10:30 AM`"
        )
        _pending_posts[ask.id] = post_data
        return

    msg = await channel.send(f"{user.mention} ⏳ Agendando para `{raw}`...")
    try:
        container_id = await asyncio.wait_for(
            post_carousel(post_data["paths"], post_data["legenda"], scheduled_unix=scheduled_unix),
            timeout=120,
        )
        await msg.edit(content=f"{user.mention} ❗ Agendado para `{raw}` — container `{container_id}`")
        log.info("instagram_scheduled_ok", container_id=container_id, dt=raw)
    except InstagramPostError as exc:
        await msg.edit(content=f"{user.mention} ❌ Falha ao agendar:\n```{exc}```")
        log.error("instagram_schedule_failed", error=str(exc))
    except asyncio.TimeoutError:
        await msg.edit(content=f"{user.mention} ❌ Timeout ao agendar (>120s).")


def _parse_schedule_dt(text: str) -> int | None:
    """Converte 'DD/MM/YYYY HH:MM AM/PM' em Unix timestamp. Retorna None se inválido."""
    m = re.match(
        r"(\d{1,2})/(\d{1,2})/(\d{4})\s+(\d{1,2}):(\d{2})\s*(AM|PM|am|pm)",
        text.strip(),
    )
    if not m:
        return None
    day, mon, year, hour, minute, period = m.groups()
    hour = int(hour)
    if period.upper() == "PM" and hour != 12:
        hour += 12
    elif period.upper() == "AM" and hour == 12:
        hour = 0
    try:
        dt = datetime(int(year), int(mon), int(day), hour, int(minute), tzinfo=timezone.utc)
        return int(dt.timestamp())
    except ValueError:
        return None


_FEEDBACK_CSS: dict[str, str] = {
    "fonte maior":      "body * { font-size: 110% !important; }",
    "texto pequeno":    "body * { font-size: 110% !important; }",
    "fonte menor":      "body * { font-size: 90% !important; }",
    "texto grande":     "body * { font-size: 90% !important; }",
    "mais espaçamento": "body { padding: 70px !important; }",
    "menos espaçamento":"body { padding: 30px !important; }",
    "apertado":         "body { padding: 70px !important; }",
}

_CARD_FIELD_MAP: dict[str, str] = {
    "status": "status", "banca": "banca", "vagas": "vagas",
    "salário": "salario", "salario": "salario",
    "cargo": "cargo", "requisito": "requisito",
}

_BG_MENU = (
    "`al` `am` `ba` `ce` `df` `es` `go` `ma` `mg` `ms` `mt` `pa` `pb` `pr`\n"
    "`rj` `rn` `ro` `ro2` `rr` `rs` `sc` `se` `sp` `to` `bacen` `receita_federal`"
)


async def _handle_reject(
    user: discord.User | discord.Member,
    post_data: dict,
    channel: discord.abc.Messageable,
) -> None:
    if post_data.get("_recovered") and not post_data.get("_has_copy"):
        await channel.send(
            f"{user.mention} ⚠️ Este post foi recuperado após restart mas o payload não foi salvo "
            f"(provavelmente falhou no LLM). Não é possível editar — use ✅ para aprovar/postar "
            f"ou reprocesse com `!extrair <url>`."
        )
        return
    menu = (
        f"{user.mention} ❌ **O que deseja corrigir?** Digite o número:\n\n"
        "`1` — Headline do slide 1 (título principal)\n"
        "`2` — Dados do card (status, salário, vagas, cargo…)\n"
        "`3` — Imagem/print do documento\n"
        "`4` — Background do slide 1 (UF ou enviar imagem)\n"
        "`5` — CTA\n"
        "`6` — Ajuste visual (fonte, espaçamento, texto cortado)\n"
        "`7` — Logo do órgão (enviar imagem)"
    )
    ask = await channel.send(menu)

    def _check(m: discord.Message) -> bool:
        return m.author.id == user.id and m.channel.id == channel.id

    try:
        reply = await bot.wait_for("message", check=_check, timeout=300)
    except asyncio.TimeoutError:
        await ask.edit(content=f"{user.mention} ⏰ Tempo esgotado.")
        return

    choice = reply.content.strip()
    choice_low = choice.lower()
    copy   = post_data["copy"]
    slug   = post_data["slug"]
    result = post_data["result"]
    three_slides            = post_data.get("three_slides", False)
    css_extra               = post_data.get("css_extra", "")
    bg_tag_override         = post_data.get("bg_tag_override")
    documento_path_override = post_data.get("documento_path_override")
    logo_path_override      = post_data.get("logo_path_override")
    label = choice  # descrição para o log/mensagem

    # Suporte a formato inline "N: conteúdo" ou "campo: conteúdo" em mensagem única
    _inline_key, _inline_val = "", ""
    if ":" in choice:
        _k, _, _v = choice.partition(":")
        _inline_key = _k.strip().lower()
        _inline_val = _v.strip()

    _HEADLINE_KEYS = {"1", "headline", "título", "titulo", "manchete"}

    # ── 1. Headline slide 1 ──────────────────────────────────────────────────
    if choice == "1" or _inline_key in _HEADLINE_KEYS or any(x in choice_low for x in ("headline", "título", "titulo", "manchete")):
        novo_titulo = _inline_val if (_inline_key in _HEADLINE_KEYS and _inline_val) else None
        if not novo_titulo:
            await channel.send(
                f"{user.mention} ✏️ Digite o novo título principal do slide 1:\n"
                f"_(ex: `CONCURSO SEFAZ CE CONFIRMADO`)_"
            )
            try:
                r = await bot.wait_for("message", check=_check, timeout=300)
            except asyncio.TimeoutError:
                await channel.send(f"{user.mention} ⏰ Tempo esgotado.")
                return
            novo_titulo = r.content.strip()
        copy.setdefault("slide_1", {})["titulo_evento"] = novo_titulo
        copy["slide_1"]["titulo_destaques"] = []
        label = f"headline → {novo_titulo}"

    # ── 2. Dados do card ─────────────────────────────────────────────────────
    elif choice == "2" or any(x in choice_low for x in ("card", "dados", "status", "salário", "salario", "vagas", "cargo", "banca")):
        await channel.send(
            f"{user.mention} ✏️ Digite os campos a alterar (um por linha ou separados por `|`):\n"
            f"_Campos: `status`, `banca`, `vagas`, `salario`, `cargo`, `requisito`_\n"
            f"_Ex: `status: Edital publicado | vagas: 150 | salario: R$ 22.000`_"
        )
        try:
            r = await bot.wait_for("message", check=_check, timeout=300)
        except asyncio.TimeoutError:
            await channel.send(f"{user.mention} ⏰ Tempo esgotado.")
            return
        partes = [p for seg in r.content.strip().splitlines() for p in seg.split("|")]
        changed = []
        for parte in partes:
            if ":" not in parte:
                continue
            field_raw, _, val = parte.partition(":")
            field = field_raw.strip().lower()
            val   = val.strip()
            canonical = _CARD_FIELD_MAP.get(field)
            if canonical:
                copy.setdefault("slide_2", {})[canonical] = val
                copy.setdefault("slide_3", {})[canonical] = val
                changed.append(f"{canonical}={val}")
        label = "dados: " + ", ".join(changed) if changed else "dados (sem alteração)"

    # ── 3. Imagem/print do documento ─────────────────────────────────────────
    elif choice == "3" or any(x in choice_low for x in ("imagem", "print", "documento", "foto", "anexo")):
        await channel.send(
            f"{user.mention} 📎 Envie a nova imagem do documento **anexada nesta mensagem**:"
        )
        try:
            r = await bot.wait_for("message", check=_check, timeout=300)
        except asyncio.TimeoutError:
            await channel.send(f"{user.mention} ⏰ Tempo esgotado.")
            return
        if not r.attachments:
            await channel.send(f"{user.mention} ❌ Nenhuma imagem anexada. Cancele e tente novamente.")
            return
        from pathlib import Path as _Path
        out_dir = _Path("output") / slug
        out_dir.mkdir(parents=True, exist_ok=True)
        att = r.attachments[0]
        ext = _Path(att.filename).suffix or ".jpg"
        dest = out_dir / f"documento_custom{ext}"
        await att.save(dest)
        documento_path_override = str(dest)
        label = f"documento → {att.filename}"

    # ── 4. Background slide 1 ────────────────────────────────────────────────
    elif choice == "4" or any(x in choice_low for x in ("background", "fundo", "bg", "cidade")):
        await channel.send(
            f"{user.mention} 🖼️ **Envie a imagem do background** anexada, "
            f"ou **digite a UF/tag**:\n{_BG_MENU}"
        )
        try:
            r = await bot.wait_for("message", check=_check, timeout=300)
        except asyncio.TimeoutError:
            await channel.send(f"{user.mention} ⏰ Tempo esgotado.")
            return
        if r.attachments:
            # Imagem enviada diretamente — salva em assets/backgrounds/
            from pathlib import Path as _Path
            att = r.attachments[0]
            ext = _Path(att.filename).suffix or ".jpg"
            dest = _Path("assets/backgrounds") / f"bg_upload_{slug}{ext}"
            await att.save(dest)
            bg_tag_override = str(dest)
            label = f"background → {att.filename}"
        else:
            raw = r.content.strip().lower()
            from background_registry import _REGISTRY as _BG_REGISTRY, _ASSETS_DIR as _BG_DIR
            test_tags = [raw, f"sefaz_{raw}", f"iss_{raw}"]
            found_tag = next((t for t in test_tags if t in _BG_REGISTRY), None)
            if found_tag:
                bg_tag_override = found_tag
            else:
                direct = _BG_DIR / f"bg_{raw}.jpg"
                bg_tag_override = str(direct) if direct.exists() else raw
            label = f"background → {bg_tag_override}"

    # ── 5. CTA ───────────────────────────────────────────────────────────────
    elif choice == "5" or "cta" in choice_low:
        novo_cta = _inline_val if (_inline_key in {"5", "cta"} and _inline_val) else None
        if not novo_cta:
            await channel.send(f"{user.mention} ✏️ Digite o novo texto do CTA:")
            try:
                r = await bot.wait_for("message", check=_check, timeout=300)
            except asyncio.TimeoutError:
                await channel.send(f"{user.mention} ⏰ Tempo esgotado.")
                return
            novo_cta = r.content.strip()
        copy.setdefault("slide_3", {})["cta_lead"] = novo_cta
        copy["slide_3"]["cta_corpo"] = ""
        copy["slide_3"]["cta_final"] = ""
        label = f"cta → {novo_cta[:40]}"

    # ── 6. Ajuste visual ─────────────────────────────────────────────────────
    elif choice == "6" or any(x in choice_low for x in _FEEDBACK_CSS):
        css_found = next((css for key, css in _FEEDBACK_CSS.items() if key in choice_low), None)
        if css_found:
            css_extra = css_found
        else:
            opts = " / ".join(f"`{k}`" for k in _FEEDBACK_CSS)
            await channel.send(
                f"{user.mention} 🎨 Qual ajuste visual? Digite uma das opções:\n{opts}"
            )
            try:
                r2 = await bot.wait_for("message", check=_check, timeout=300)
            except asyncio.TimeoutError:
                await channel.send(f"{user.mention} ⏰ Tempo esgotado.")
                return
            css_found = next((css for key, css in _FEEDBACK_CSS.items() if key in r2.content.lower()), None)
            if css_found:
                css_extra = css_found
        label = f"visual: {choice}"

    # ── 7. Logo do órgão ─────────────────────────────────────────────────────
    elif choice == "7" or any(x in choice_low for x in ("logo", "brasão", "brasao", "icone", "ícone")):
        await channel.send(
            f"{user.mention} 🏷️ **Envie a imagem do logo** anexada nesta mensagem\n"
            f"_(PNG ou JPG com fundo transparente ou branco)_"
        )
        try:
            r = await bot.wait_for("message", check=_check, timeout=300)
        except asyncio.TimeoutError:
            await channel.send(f"{user.mention} ⏰ Tempo esgotado.")
            return
        if not r.attachments:
            await channel.send(f"{user.mention} ❌ Nenhuma imagem anexada.")
            return
        from pathlib import Path as _Path
        att = r.attachments[0]
        ext = _Path(att.filename).suffix or ".png"
        dest = _Path("assets/logos") / f"logo_upload_{slug}{ext}"
        await att.save(dest)
        logo_path_override = str(dest)
        label = f"logo → {att.filename}"

    # ── Fallback ──────────────────────────────────────────────────────────────
    else:
        label = f"sem alteração reconhecida: {choice}"

    # ── Re-renderiza ─────────────────────────────────────────────────────────
    msg = await channel.send(f"{user.mention} 🎨 Re-renderizando com ajustes...")
    try:
        new_paths = await asyncio.wait_for(
            _render_slides_in_thread(
                copy, slug,
                imagens=result.imagens if result else None,
                three_slides=three_slides,
                css_extra=css_extra,
                bg_tag_override=bg_tag_override,
                documento_path_override=documento_path_override,
                logo_path_override=logo_path_override,
            ),
            timeout=120,
        )
    except Exception as exc:
        await msg.edit(content=f"{user.mention} ❌ Falha ao re-renderizar: `{exc}`")
        log.error("rerender_failed", error=str(exc))
        return

    legenda = copy.get("legenda", "")
    files   = [discord.File(str(p), filename=p.name) for p in new_paths]
    content = (
        f"{user.mention} ✏️ Slides corrigidos (`{label}`)"
        + (f"\n\n**Legenda:**\n{legenda}" if legenda else "")
        + f"\n\n✅ Publicar agora  |  ❗ Agendar  |  ❌ Refazer"
    )
    await msg.delete()
    new_msg = await channel.send(content=content, files=files)
    _pending_posts[new_msg.id] = {
        "copy":                    copy,
        "paths":                   new_paths,
        "slug":                    slug,
        "result":                  result,
        "legenda":                 legenda,
        "channel":                 channel,
        "three_slides":            post_data.get("three_slides", False),
        "css_extra":               css_extra,
        "bg_tag_override":         bg_tag_override,
        "documento_path_override": documento_path_override,
        "logo_path_override":      logo_path_override,
    }
    for emoji in _REACTIONS:
        await new_msg.add_reaction(emoji)
    log.info("rerender_posted", label=label)


# ── Inicialização ─────────────────────────────────────────────────────────────

async def start_bot() -> None:
    if not DISCORD_TOKEN:
        log.error("discord_token_missing", msg="DISCORD_TOKEN não definido. Bot não iniciado.")
        return
    await bot.start(DISCORD_TOKEN)
