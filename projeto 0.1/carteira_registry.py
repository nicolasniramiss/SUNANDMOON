"""
carteira_registry.py — Define qual imagem de carteira exibir no Slide 1.

A carteira aparece no segundo círculo do Slide 1 (canto inferior direito).
Regra: é selecionada pelo CARGO ("auditor" ou "agente"), não pelo órgão.
BACEN não exibe carteira.
"""

from __future__ import annotations

from pathlib import Path

_ASSETS_DIR = Path(__file__).parent / "assets" / "carteiras"

# Tags de órgãos que NÃO exibem carteira
_NO_CARTEIRA: set[str] = {"bacen"}

# Mapeamento cargo_tipo → arquivo de carteira
_CARGO_TIPO_REGISTRY: dict[str, str] = {
    "auditor": "carteira_auditor.jpg",
    "agente":  "carteira_agente.jpg",
}

_DEFAULT_CARGO = "auditor"


def get_carteira_path(tag: str, cargo_tipo: str | None = None) -> Path | None:
    """
    Retorna Path da imagem de carteira para o Slide 1, ou None se não aplicável.

    Args:
        tag:         logo_orgao_tag (ex: "sefaz_ce", "bacen", "iss_manaus")
        cargo_tipo:  "auditor" ou "agente". Se None ou desconhecido, usa "auditor".
    """
    if tag in _NO_CARTEIRA:
        return None

    if not (tag.startswith("sefaz_") or tag.startswith("iss_")
            or tag.startswith("set_") or tag == "receita_federal"):
        return None

    cargo = (cargo_tipo or _DEFAULT_CARGO).strip().lower()
    filename = _CARGO_TIPO_REGISTRY.get(cargo, _CARGO_TIPO_REGISTRY[_DEFAULT_CARGO])
    path = _ASSETS_DIR / filename

    if path.exists():
        return path

    # Fallback: se a carteira do cargo solicitado não existe, tenta a outra
    for alt_filename in _CARGO_TIPO_REGISTRY.values():
        alt_path = _ASSETS_DIR / alt_filename
        if alt_path.exists():
            import structlog
            structlog.get_logger().warning(
                "carteira_fallback_used",
                tag=tag, cargo_tipo=cargo,
                requested=filename, used=alt_filename,
            )
            return alt_path

    # Último fallback: arquivo legado
    legacy = _ASSETS_DIR / "carteira_rfb_2.jpg"
    if legacy.exists():
        return legacy

    import structlog
    structlog.get_logger().warning(
        "carteira_file_missing", tag=tag, cargo_tipo=cargo, path=str(path),
    )
    return None


def infer_cargo_tipo(cargo_str: str | None) -> str:
    """
    Infere "auditor" ou "agente" a partir do texto do cargo do JSON do LLM.
    Default: "auditor" (cargo mais comum em concursos fiscais).
    """
    if not cargo_str:
        return "auditor"
    s = cargo_str.lower()
    if "agente" in s:
        return "agente"
    return "auditor"
