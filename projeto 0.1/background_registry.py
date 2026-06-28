"""
background_registry.py — Mapeamento de logo_orgao_tag → background JPG do estado.

Convenção: backgrounds são organizados por UF (`bg_<uf>.jpg`), exceto os federais
fiscais que têm arquivo próprio com logo/identidade aparente (`bg_receita_federal.jpg`,
`bg_bacen.jpg`).
"""

from __future__ import annotations

import json
from pathlib import Path

_ASSETS_DIR     = Path(__file__).parent / "assets" / "backgrounds"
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
    # SEFAZs estaduais
    "sefaz_al":  "bg_al.jpg",
    "sefaz_am":  "bg_am.jpg",
    "sefaz_ba":  "bg_ba.jpg",
    "sefaz_ce":  "bg_ce.jpg",
    "sefaz_df":  "bg_df.jpg",
    "sefaz_es":  "bg_es.jpg",
    "sefaz_go":  "bg_go.jpg",
    "sefaz_ma":  "bg_ma.jpg",
    "sefaz_mg":  "bg_mg.jpg",
    "sefaz_ms":  "bg_ms.jpg",
    "sefaz_mt":  "bg_mt.jpg",
    "sefaz_pa":  "bg_pa.jpg",
    "sefaz_pr":  "bg_pr.jpg",
    "sefaz_rj":  "bg_rj.jpg",
    "sefaz_rr":  "bg_rr.jpg",
    "sefaz_rs":  "bg_rs.jpg",
    "sefaz_sc":  "bg_sc.jpg",
    "sefaz_se":  "bg_se.jpg",
    "sefaz_sp":  "bg_sp.jpg",
    "sefaz_to":  "bg_to.jpg",
    "set_rn":    "bg_rn.jpg",
    # Federal
    "receita_federal": "bg_receita_federal.jpg",
    "bacen":           "bg_bacen.jpg",
    "banco_central":   "bg_bacen.jpg",
    # Municipais / ISS
    "iss_goiania":      "bg_go.jpg",
    "iss_joao_pessoa":  "bg_pb.jpg",
    "iss_manaus":       "bg_am.jpg",
    "iss_niteroi":      "bg_rj.jpg",
    "iss_porto_alegre": "bg_rs.jpg",
    "iss_porto_velho":  "bg_ro.jpg",
    "pref_florianopolis": "bg_sc.jpg",
    "pref_goiania":     "bg_go.jpg",
    "pref_joao_pessoa": "bg_pb.jpg",
    "pref_manaus":      "bg_am.jpg",
    "pref_porto_alegre":"bg_rs.jpg",
    "pref_porto_velho": "bg_ro.jpg",
}

# Usado quando a tag não está no registry. bg_receita_federal.jpg sempre existe
# (único arquivo garantido). Quando aparece, é sinal de que a tag é nova e
# precisa ser mapeada explicitamente — ver list_missing_backgrounds().
_FALLBACK = "bg_receita_federal.jpg"


def get_background_path(tag: str) -> Path:
    overrides = _load_overrides()
    filename = _REGISTRY.get(tag) or overrides.get(tag) or _FALLBACK
    path = _ASSETS_DIR / filename
    if not path.exists():
        import structlog
        structlog.get_logger().warning("background_file_missing", tag=tag, path=str(path))
    return path


def list_missing_backgrounds() -> list[str]:
    seen: set[str] = set()
    missing = []
    for tag, filename in _REGISTRY.items():
        if filename not in seen and not (_ASSETS_DIR / filename).exists():
            missing.append(filename)
            seen.add(filename)
    return missing
