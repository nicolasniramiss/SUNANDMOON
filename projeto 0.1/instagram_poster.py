"""
instagram_poster.py — Fase 04: publicação e agendamento via Instagram Graph API.

Funções públicas:
    post_carousel(paths, caption, scheduled_unix=None) → media_id publicado ou container_id agendado
    get_ig_account_id(token) → descobre o IG Business Account ID pelo token
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import httpx
import structlog

log = structlog.get_logger(__name__)

_GRAPH_BASE = "https://graph.facebook.com/v21.0"
_PROJECT_ROOT = Path(__file__).parent


class InstagramPostError(Exception):
    pass


def _cfg() -> tuple[str, str, str]:
    token   = os.getenv("INSTAGRAM_ACCESS_TOKEN", "")
    ig_id   = os.getenv("INSTAGRAM_ACCOUNT_ID", "")
    base    = os.getenv("INSTAGRAM_PUBLIC_BASE_URL", "").rstrip("/")
    missing = [k for k, v in [("INSTAGRAM_ACCESS_TOKEN", token), ("INSTAGRAM_ACCOUNT_ID", ig_id), ("INSTAGRAM_PUBLIC_BASE_URL", base)] if not v]
    if missing:
        raise EnvironmentError(f"Variáveis ausentes no .env: {missing}")
    return token, ig_id, base


def _path_to_url(p: Path, base_url: str) -> str:
    try:
        rel = p.relative_to(_PROJECT_ROOT)
    except ValueError:
        rel = Path("output") / p.name
    return f"{base_url}/{rel}"


async def _post(path: str, params: dict) -> dict:
    url = f"{_GRAPH_BASE}/{path}"
    async with httpx.AsyncClient(timeout=60) as client:
        r = await client.post(url, params=params)
    if r.status_code != 200:
        raise InstagramPostError(f"API erro {r.status_code}: {r.text[:300]}")
    data = r.json()
    if "error" in data:
        raise InstagramPostError(f"Graph API: {data['error'].get('message', data)}")
    return data


async def _create_item_container(ig_id: str, image_url: str, token: str) -> str:
    data = await _post(f"{ig_id}/media", {
        "image_url": image_url,
        "is_carousel_item": "true",
        "access_token": token,
    })
    return data["id"]


async def _create_carousel_container(
    ig_id: str,
    children: list[str],
    caption: str,
    token: str,
    scheduled_unix: int | None = None,
) -> str:
    params: dict = {
        "media_type": "CAROUSEL",
        "children": ",".join(children),
        "caption": caption,
        "access_token": token,
    }
    if scheduled_unix:
        params["published"] = "false"
        params["scheduled_publish_time"] = str(scheduled_unix)
    data = await _post(f"{ig_id}/media", params)
    return data["id"]


async def _publish(ig_id: str, creation_id: str, token: str) -> str:
    data = await _post(f"{ig_id}/media_publish", {
        "creation_id": creation_id,
        "access_token": token,
    })
    return data["id"]


async def post_carousel(
    paths: list[Path],
    caption: str,
    scheduled_unix: int | None = None,
) -> str:
    """
    Posta um carrossel no Instagram.
    Se scheduled_unix for informado, agenda a publicação (não publica imediatamente).
    Retorna o ID da mídia publicada (ou container_id se agendada).
    """
    token, ig_id, base_url = _cfg()
    image_urls = [_path_to_url(p, base_url) for p in paths]

    log.info("instagram_upload_start", n=len(image_urls), scheduled=bool(scheduled_unix))

    children: list[str] = []
    for url in image_urls:
        container_id = await _create_item_container(ig_id, url, token)
        log.info("instagram_item_container_created", container_id=container_id, url=url)
        children.append(container_id)
        await asyncio.sleep(1)

    carousel_id = await _create_carousel_container(ig_id, children, caption, token, scheduled_unix)
    log.info("instagram_carousel_container_created", carousel_id=carousel_id)

    if scheduled_unix:
        log.info("instagram_scheduled", carousel_id=carousel_id, unix=scheduled_unix)
        return carousel_id

    media_id = await _publish(ig_id, carousel_id, token)
    log.info("instagram_published", media_id=media_id)
    return media_id


async def get_ig_account_id(token: str) -> str:
    """Descobre o instagram_business_account_id vinculado ao token."""
    async with httpx.AsyncClient(timeout=15) as client:
        r = await client.get(f"{_GRAPH_BASE}/me/accounts", params={"access_token": token, "fields": "instagram_business_account"})
    data = r.json()
    for page in data.get("data", []):
        ig = page.get("instagram_business_account", {})
        if ig.get("id"):
            return ig["id"]
    raise InstagramPostError("Nenhum Instagram Business Account vinculado encontrado.")
