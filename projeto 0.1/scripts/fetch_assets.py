"""
fetch_assets.py — baixa e processa logos/backgrounds dos órgãos fiscais.

Para cada tag, consulta ASSETS (lista abaixo) e grava:
  assets/logos/logo_<tag>.png        (PNG com transparência, ~800px no maior lado)
  assets/backgrounds/bg_<tag>.jpg    (JPG 1080x1350, cortado centralizado)

Uso:
    .venv/bin/python scripts/fetch_assets.py [--only tag1,tag2]
"""

from __future__ import annotations

import argparse
import io
import sys
from pathlib import Path

import cairosvg
import requests
from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
LOGOS_DIR = ROOT / "assets" / "logos"
BG_DIR = ROOT / "assets" / "backgrounds"
BG_SIZE = (1080, 1350)
LOGO_MAX = 800

# (tag, kind, url, nota)
ASSETS: list[tuple[str, str, str, str]] = [
    # --- teste piloto ---
    ("sefaz_ba",        "logo", "https://upload.wikimedia.org/wikipedia/commons/1/12/Bras%C3%A3o_do_estado_da_Bahia.svg", "Brasão Bahia"),
    ("sefaz_ba",        "bg",   "https://upload.wikimedia.org/wikipedia/commons/7/7c/Elevador_Lacerda%2C_Salvador%2C_Bahia_10.jpg", "Elevador Lacerda"),
    ("receita_federal", "bg",   "https://upload.wikimedia.org/wikipedia/commons/e/ea/Pr%C3%A9dio_da_Receita_Federal.JPG", "Sede RFB"),
    ("iss_goiania",     "bg",   "https://upload.wikimedia.org/wikipedia/commons/1/11/Monumento_%C3%A0s_Tr%C3%AAs_Ra%C3%A7as.jpg", "Monumento às Três Raças"),
]

HEADERS = {"User-Agent": "Mozilla/5.0 (fetch-assets-script)"}


def _download(url: str) -> bytes:
    r = requests.get(url, headers=HEADERS, timeout=30)
    r.raise_for_status()
    return r.content


def _process_bg(data: bytes, out_path: Path) -> tuple[int, int]:
    """Corta para BG_SIZE (1080x1350) mantendo o centro da imagem."""
    img = Image.open(io.BytesIO(data)).convert("RGB")
    tw, th = BG_SIZE
    sw, sh = img.size
    # Redimensiona preservando aspect ratio para cobrir a área alvo
    scale = max(tw / sw, th / sh)
    new_size = (round(sw * scale), round(sh * scale))
    img = img.resize(new_size, Image.LANCZOS)
    # Corta centralizado
    left = (img.width - tw) // 2
    top = (img.height - th) // 2
    img = img.crop((left, top, left + tw, top + th))
    img.save(out_path, "JPEG", quality=90, optimize=True)
    return img.size


def _process_logo(data: bytes, url: str, out_path: Path) -> tuple[int, int]:
    """Converte SVG → PNG ou apenas redimensiona PNG/JPG pra LOGO_MAX no maior lado."""
    if url.lower().endswith(".svg"):
        png_bytes = cairosvg.svg2png(bytestring=data, output_width=LOGO_MAX)
        img = Image.open(io.BytesIO(png_bytes)).convert("RGBA")
    else:
        img = Image.open(io.BytesIO(data)).convert("RGBA")
    # Redimensiona para no máximo LOGO_MAX no maior lado
    w, h = img.size
    if max(w, h) > LOGO_MAX:
        scale = LOGO_MAX / max(w, h)
        img = img.resize((round(w * scale), round(h * scale)), Image.LANCZOS)
    img.save(out_path, "PNG", optimize=True)
    return img.size


def run(only: set[str] | None = None) -> None:
    LOGOS_DIR.mkdir(parents=True, exist_ok=True)
    BG_DIR.mkdir(parents=True, exist_ok=True)

    ok = fail = skipped = 0
    for tag, kind, url, nota in ASSETS:
        if only and tag not in only:
            skipped += 1
            continue
        try:
            print(f"▶ {tag:20} {kind:5} {nota}")
            data = _download(url)
            if kind == "logo":
                out = LOGOS_DIR / f"logo_{tag}.png"
                size = _process_logo(data, url, out)
            elif kind == "bg":
                out = BG_DIR / f"bg_{tag}.jpg"
                size = _process_bg(data, out)
            else:
                print(f"  ⚠ kind desconhecido: {kind}")
                fail += 1
                continue
            print(f"  ✓ {out.name}  {size[0]}x{size[1]}  {out.stat().st_size//1024}KB")
            ok += 1
        except Exception as exc:
            print(f"  ✗ erro: {type(exc).__name__}: {exc}")
            fail += 1

    print(f"\nResumo: {ok} ok, {fail} falhas, {skipped} pulados.")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", help="lista de tags separadas por vírgula")
    args = ap.parse_args()
    only = set(args.only.split(",")) if args.only else None
    run(only)
