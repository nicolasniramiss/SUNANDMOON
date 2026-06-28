"""
asset_watcher.py — Monitora assets/logos/ e assets/backgrounds/ para novos arquivos.

Comportamento:
  - A cada POLL_INTERVAL segundos escaneia os dois diretórios.
  - Arquivos que seguem a convenção de nome são registrados direto:
      logo_<tag>.<ext>   → logos/overrides.json  { tag: filename }
      bg_<key>.<ext>     → backgrounds/overrides.json  { key: filename }
  - Arquivos sem padrão (ex: logo_upload_xxx.png do Discord) são enviados ao
    modelo de visão (OpenRouter) para identificação do órgão.
  - Arquivos não reconhecidos ficam registados como "pendentes" no log.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
from pathlib import Path

import structlog

log = structlog.get_logger(__name__)

_LOGOS_DIR       = Path(__file__).parent / "assets" / "logos"
_BACKGROUNDS_DIR = Path(__file__).parent / "assets" / "backgrounds"
_LOGOS_OVR       = _LOGOS_DIR       / "overrides.json"
_BACKGROUNDS_OVR = _BACKGROUNDS_DIR / "overrides.json"

_ALLOWED_EXTS  = {".jpg", ".jpeg", ".png", ".webp"}
_POLL_INTERVAL = 60  # segundos

# Tags canônicas conhecidas (para validar resposta do LLM)
_KNOWN_PREFIXES = ("sefaz_", "iss_", "pref_", "smf_", "set_")
_KNOWN_EXACT    = {"receita_federal", "rfb", "bacen", "banco_central"}


# ── registry helpers ──────────────────────────────────────────────────────────

def _read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text()) if path.exists() else {}
    except Exception:
        return {}


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2))


def _registered_files() -> set[str]:
    """Retorna o conjunto de todos os filenames já mapeados nos registries."""
    from logo_registry import _REGISTRY as _LOGO_REG
    from background_registry import _REGISTRY as _BG_REG
    known: set[str] = set()
    known.update(_LOGO_REG.values())
    known.update(_BG_REG.values())
    known.update(_read_json(_LOGOS_OVR).values())
    known.update(_read_json(_BACKGROUNDS_OVR).values())
    return known


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9_]", "_", text.lower()).strip("_")


# ── detecção por nome ─────────────────────────────────────────────────────────

def _detect_from_name(filename: str) -> tuple[str, str] | None:
    """
    Tenta extrair (tipo, tag/key) do nome do arquivo.
    Retorna None se o nome não segue a convenção.
    """
    stem = Path(filename).stem.lower()
    if stem.startswith("logo_"):
        tag = stem[5:]
        if tag and not tag.startswith("upload"):
            return ("logo", tag)
    if stem.startswith("bg_"):
        key = stem[3:]
        if key and not key.startswith("upload"):
            return ("background", key)
    return None


# ── detecção por visão ────────────────────────────────────────────────────────

_LOGO_VISION_PROMPT = """\
Esta é a logo de um órgão público brasileiro de área fiscal/tributária.
Identifique qual órgão é e retorne SOMENTE o slug no padrão do sistema, sem nenhum texto adicional.

Padrões válidos:
- sefaz_XX  (onde XX = UF em minúsculas, ex: sefaz_pb, sefaz_go)
- iss_cidade (ex: iss_recife, iss_manaus)
- pref_cidade (ex: pref_fortaleza)
- receita_federal
- bacen

Se não conseguir identificar com certeza, retorne exatamente: unknown
"""

_BG_VISION_PROMPT = """\
Esta é uma foto de uma cidade ou estado brasileiro, usada como background de slide.
Identifique o estado brasileiro mostrado e retorne SOMENTE a sigla UF em minúsculas (2 letras), sem nenhum texto adicional.
Ex: sp, rj, mg, ba, go, ro

Se não conseguir identificar, retorne exatamente: unknown
"""


async def _identify_via_vision(path: Path, asset_type: str) -> str | None:
    """Usa OpenRouter vision para identificar o órgão/UF de uma imagem. Retorna tag ou None."""
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        return None

    try:
        from openai import AsyncOpenAI
        client = AsyncOpenAI(api_key=api_key, base_url="https://generativelanguage.googleapis.com/v1beta/openai/")

        import mimetypes
        mime = mimetypes.guess_type(str(path))[0] or "image/jpeg"
        b64  = base64.b64encode(path.read_bytes()).decode()
        data_uri = f"data:{mime};base64,{b64}"

        prompt = _LOGO_VISION_PROMPT if asset_type == "logo" else _BG_VISION_PROMPT

        response = await asyncio.wait_for(
            client.chat.completions.create(
                model=os.getenv("LLM_MODEL", "meta-llama/llama-3.3-70b-instruct"),
                messages=[{
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": data_uri}},
                        {"type": "text", "text": prompt},
                    ],
                }],
                max_tokens=30,
                temperature=0,
            ),
            timeout=30,
        )
        raw = response.choices[0].message.content.strip().lower()
        raw = re.sub(r"[^a-z0-9_]", "", raw)
        return None if raw == "unknown" or not raw else raw

    except Exception as exc:
        log.warning("asset_watcher_vision_failed", path=str(path), error=str(exc))
        return None


def _is_valid_tag(tag: str, asset_type: str) -> bool:
    if asset_type == "logo":
        return (
            any(tag.startswith(p) for p in _KNOWN_PREFIXES)
            or tag in _KNOWN_EXACT
        )
    return bool(re.match(r"^[a-z]{2}$", tag)) or tag in ("receita_federal", "bacen", "bacen2")


# ── loop principal ────────────────────────────────────────────────────────────

async def watch_assets(stop_event: asyncio.Event) -> None:
    """Corre em background no daemon. Para quando stop_event é sinalizado."""
    log.info("asset_watcher_started", interval=_POLL_INTERVAL)

    while not stop_event.is_set():
        try:
            await _scan_once()
        except Exception as exc:
            log.error("asset_watcher_scan_error", error=str(exc))

        try:
            await asyncio.wait_for(stop_event.wait(), timeout=_POLL_INTERVAL)
        except asyncio.TimeoutError:
            pass  # timeout normal — próximo scan


async def _scan_once() -> None:
    registered = _registered_files()

    for asset_type, directory, ovr_path in (
        ("logo",       _LOGOS_DIR,       _LOGOS_OVR),
        ("background", _BACKGROUNDS_DIR, _BACKGROUNDS_OVR),
    ):
        if not directory.exists():
            continue

        for f in directory.iterdir():
            if f.suffix.lower() not in _ALLOWED_EXTS:
                continue
            if f.name in registered:
                continue  # já mapeado

            log.info("asset_watcher_new_file", file=f.name, type=asset_type)

            # 1. Tenta pelo nome
            detected = _detect_from_name(f.name)
            if detected:
                _, key = detected
                _register(ovr_path, key, f.name, asset_type, method="name")
                registered.add(f.name)
                continue

            # 2. Tenta por visão
            tag = await _identify_via_vision(f, asset_type)
            if tag and _is_valid_tag(tag, asset_type):
                _register(ovr_path, tag, f.name, asset_type, method="vision")
                registered.add(f.name)
            else:
                log.warning(
                    "asset_watcher_unrecognized",
                    file=f.name,
                    type=asset_type,
                    vision_result=tag,
                    hint="Faça upload via /assets com a tag correta.",
                )


def _register(ovr_path: Path, key: str, filename: str, asset_type: str, method: str) -> None:
    overrides = _read_json(ovr_path)
    if overrides.get(key) == filename:
        return  # já registrado, não regrava
    overrides[key] = filename
    _write_json(ovr_path, overrides)
    log.info(
        "asset_watcher_registered",
        key=key,
        file=filename,
        type=asset_type,
        method=method,
    )
