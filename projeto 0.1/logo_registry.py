"""
logo_registry.py — Mapeamento de logo_orgao_tag → caminho de arquivo de logo.

Convenção de nomes em assets/logos/: logo_<tag>.<ext>
  - tag: snake_case, ASCII, casa com a chave canônica do registry
  - ext: jpg ou png (preserva o formato original do asset)
  - exemplos: logo_sefaz_ba.jpg, logo_iss_curitiba.png, logo_receita_federal.png

Para adicionar um logo novo:
  1. Salve o arquivo em assets/logos/ usando o padrão acima.
  2. Adicione uma entrada em _REGISTRY mapeando a tag para o nome do arquivo.
  3. Rode list_missing_logos() para verificar.
"""

from __future__ import annotations

import json
from pathlib import Path

_ASSETS_DIR    = Path(__file__).parent / "assets" / "logos"
_OVERRIDES_FILE = _ASSETS_DIR / "overrides.json"
_overrides_mtime: float = -1
_overrides_cache: dict  = {}


def _load_overrides() -> dict:
    """Lê overrides.json apenas quando o arquivo muda (cache por mtime)."""
    global _overrides_mtime, _overrides_cache
    try:
        mtime = _OVERRIDES_FILE.stat().st_mtime
        if mtime != _overrides_mtime:
            _overrides_cache = json.loads(_OVERRIDES_FILE.read_text())
            _overrides_mtime = mtime
    except FileNotFoundError:
        _overrides_cache = {}
    except Exception:
        pass
    return _overrides_cache

_REGISTRY: dict[str, str] = {
    # SEFAZ estaduais
    "sefaz_al":  "logo_sefaz_al.jpg",
    "sefaz_ba":  "logo_sefaz_ba.jpg",
    "sefaz_ce":  "logo_sefaz_ce.png",
    "sefaz_df":  "logo_sefaz_df.jpg",
    "sefaz_es":  "logo_sefaz_es.jpg",
    "sefaz_go":  "logo_sefaz_go.jpg",
    "sefaz_ma":  "logo_sefaz_ma.png",
    "sefaz_mg":  "logo_sefaz_mg.jpg",
    "sefaz_ms":  "logo_sefaz_ms.png",
    "sefaz_mt":  "logo_sefaz_mt.png",
    "sefaz_pa":  "logo_iss_default.jpg",  # sem logo dedicado — usa fallback
    "sefaz_pr":  "logo_sefaz_pr.jpg",
    "sefaz_rj":  "logo_iss_default.jpg",  # sem logo dedicado — usa fallback
    "sefaz_rn":  "logo_sefaz_rn.jpg",
    "sefaz_rr":  "logo_sefaz_rr.png",
    "sefaz_rs":  "logo_sefaz_rs.png",
    "sefaz_sc":  "logo_sefaz_sc.jpg",
    "sefaz_se":  "logo_sefaz_se.jpg",
    "sefaz_sp":  "logo_sefaz_sp.jpg",
    "sefaz_to":  "logo_sefaz_to.jpg",
    "set_rn":    "logo_sefaz_rn.jpg",     # SET-RN compartilha logo com SEFAZ-RN

    # Federal
    "receita_federal": "logo_receita_federal.png",
    "bacen":           "logo_bacen.png",
    "banco_central":   "logo_bacen.png",  # alias

    # ISS municipais
    "iss_goiania":        "logo_iss_goiania.jpg",
    "iss_joao_pessoa":    "logo_iss_joao_pessoa.jpg",
    "iss_manaus":         "logo_iss_manaus.jpg",
    "iss_niteroi":        "logo_iss_niteroi.jpg",
    "iss_porto_velho":    "logo_iss_porto_velho.jpg",
    "iss_florianopolis":  "logo_iss_florianopolis.jpg",
    "iss_belem":          "logo_iss_belem.png",
    "iss_sao_luis":       "logo_iss_sao_luis.png",
    "iss_curitiba":       "logo_iss_curitiba.png",
    "iss_itajai":         "logo_iss_itajai.jpg",
    "smf_municipal":      "logo_iss_default.jpg",       # alias genérico
    "pref_florianopolis": "logo_iss_florianopolis.jpg", # alias
}

_FALLBACK = "logo_iss_default.jpg"


def get_logo_path(tag: str) -> Path:
    overrides = _load_overrides()
    filename = _REGISTRY.get(tag) or overrides.get(tag)
    if filename is None:
        import structlog
        structlog.get_logger().warning("logo_tag_not_found", tag=tag, fallback=_FALLBACK)
        filename = _FALLBACK

    path = _ASSETS_DIR / filename
    if not path.exists():
        import structlog
        structlog.get_logger().warning("logo_file_missing", path=str(path))

    return path


def list_missing_logos() -> list[str]:
    missing = []
    for tag, filename in _REGISTRY.items():
        if not (_ASSETS_DIR / filename).exists():
            missing.append(tag)
    return missing
