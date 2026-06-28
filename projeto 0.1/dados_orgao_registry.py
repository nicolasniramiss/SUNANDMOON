"""
dados_orgao_registry.py — Banco de dados factual por órgão (vagas, salário, banca,
status, escolaridade) mantido pelo cliente em um Google Doc.

O doc é fetchado em runtime via URL de export público (`?export=txt`), parseado
em seções por concurso, e indexado por `logo_orgao_tag`. Usado pelo
`llm_processor` como fonte de verdade pros campos do card cinza, complementando
o texto da notícia.

Fluxo:
  1. _fetch_doc()         — baixa texto do Google Doc com TTL cache (memória + disco).
  2. _parse_sections(txt) — segmenta por heading de concurso, separa ATIVOS/ARQUIVADOS.
  3. get_dados_orgao(tag) — retorna o trecho do órgão (ou None se desconhecido).
  4. is_arquivado(tag)    — True se o órgão está em ARQUIVADOS (LLM deve rejeitar).
"""

from __future__ import annotations

import os
import re
import time
import unicodedata
from pathlib import Path

import httpx
import structlog

log = structlog.get_logger()

_DEFAULT_DOC_URL = (
    "https://docs.google.com/document/d/"
    "1JAw_s-0UMJPnNbBAfdRXQQcCtRuIOhM2tAQguqagiY8/export?format=txt"
)
_DOC_URL = os.getenv("DADOS_ORGAOS_DOC_URL", _DEFAULT_DOC_URL)
_TTL_SEC = int(os.getenv("DADOS_ORGAOS_TTL_SEC", "21600"))  # 6h default
_CACHE_FILE = Path(__file__).parent / "assets" / "dados_orgaos_cache.txt"

# Cache em memória — invalida sections/arquivados quando texto muda.
_cache: dict = {"text": None, "fetched_at": 0.0, "sections": None, "arquivados": None}

# Marcador de início de bloco ARQUIVADOS no doc.
_ARQUIVADOS_RE = re.compile(r"^ARQUIVADOS\s*$", re.MULTILINE)

# Linha que indica início de uma seção de concurso (Status:, Previsão:, Situação:
# com sufixos opcionais como "Status do Concurso:" ou "Status / Previsão:").
_SECTION_MARKER_RE = re.compile(
    r"\n\s*(?:Status|Previsão|Situação)[^:\n]{0,40}:",
    re.IGNORECASE,
)

# Validador do heading de uma seção: linha curta começando com palavra-chave de
# órgão e sem ":" (que indicaria chave:valor).
_HEADING_RE = re.compile(
    r"^\s*(?:SEFAZ|SEFA|SEFIN|ISS|RFB|BACEN|RECEITA|CONCURSO)\b[^:]{0,70}$",
    re.IGNORECASE,
)


def _strip_accents(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", s) if unicodedata.category(c) != "Mn")


def _normalize_heading(heading: str) -> str:
    """Converte um heading do doc em logo_orgao_tag (snake_case ASCII)."""
    h = heading.strip()
    # Remove sufixos parentéticos: "ISS CURITIBA (PR)" → "ISS CURITIBA"
    h = re.sub(r"\s*\([^)]*\)", "", h).strip()
    h = _strip_accents(h).lower()
    h = re.sub(r"\s+", "_", h)
    h = re.sub(r"[^a-z0-9_]", "", h)
    # Colapsa underscores múltiplos (ex: hífen virou nada entre 2 _)
    h = re.sub(r"_+", "_", h).strip("_")
    # Mapeamentos especiais (heading do doc → tag canônico do logo_registry)
    aliases = {
        "concurso_nacional_unificado_area_fiscal": "cnu",
        "concurso_nacional_unificado": "cnu",
        "sefa_pa": "sefaz_pa",  # doc usa "Sefa PA"; registry usa "sefaz_pa"
        "concurso_xxxx": "",    # template — ignora
    }
    return aliases.get(h, h)


def _find_heading_for(text: str, marker_start: int) -> str | None:
    """Volta até ~800 chars antes do marcador procurando linha que pareça heading."""
    chunk = text[max(0, marker_start - 800):marker_start]
    for line in reversed(chunk.split("\n")):
        line = line.strip()
        if line and _HEADING_RE.match(line):
            return line
    return None


def _parse_sections(text: str) -> tuple[dict[str, str], set[str]]:
    """
    Retorna ({tag: trecho_do_orgao}, {tags_arquivados}).

    Trecho é o slice do doc desde o heading até o próximo heading. Tags
    arquivadas vêm do bloco abaixo de 'ARQUIVADOS' no doc — ainda têm conteúdo
    parseado (pode ser útil pra debug), mas são marcadas como off-topic.
    """
    arq_match = _ARQUIVADOS_RE.search(text)
    split_idx = arq_match.start() if arq_match else len(text)

    def _scan(segment: str, base_offset: int) -> list[tuple[str, int]]:
        """[(tag, start_idx_no_texto_original), ...] em ordem de aparição."""
        found: list[tuple[str, int, str]] = []  # (tag, start, heading)
        seen_tags = set()
        for m in _SECTION_MARKER_RE.finditer(segment):
            heading = _find_heading_for(segment, m.start())
            if not heading:
                continue
            tag = _normalize_heading(heading)
            if not tag or tag in seen_tags:
                continue
            seen_tags.add(tag)
            # Posição do heading no segmento (procura linha exata)
            h_pos = segment.rfind(heading, 0, m.start())
            if h_pos < 0:
                h_pos = m.start()
            found.append((tag, base_offset + h_pos, heading))
        return [(tag, pos) for tag, pos, _ in found]

    ativos_segment = text[:split_idx]
    arquivados_segment = text[split_idx:]

    ativos_marks = _scan(ativos_segment, 0)
    arquivados_marks = _scan(arquivados_segment, split_idx)

    all_marks = ativos_marks + arquivados_marks
    all_marks.sort(key=lambda t: t[1])

    # Cada seção vai do seu start até o start do próximo
    sections: dict[str, str] = {}
    for i, (tag, start) in enumerate(all_marks):
        end = all_marks[i + 1][1] if i + 1 < len(all_marks) else len(text)
        # Limita o trecho final ao início da zona ARQUIVADOS pra ativos
        if start < split_idx and end > split_idx:
            end = split_idx
        sections[tag] = text[start:end].strip()

    arquivados_tags = {tag for tag, _ in arquivados_marks}
    return sections, arquivados_tags


def _fetch_doc(force_refresh: bool = False) -> str:
    """Baixa o texto do doc (com TTL cache em memória + fallback offline em disco)."""
    now = time.time()
    if not force_refresh and _cache["text"] and (now - _cache["fetched_at"]) < _TTL_SEC:
        return _cache["text"]
    try:
        r = httpx.get(_DOC_URL, timeout=15.0, follow_redirects=True)
        r.raise_for_status()
        text = r.text
        _cache["text"] = text
        _cache["fetched_at"] = now
        _cache["sections"] = None
        _cache["arquivados"] = None
        try:
            _CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
            _CACHE_FILE.write_text(text, encoding="utf-8")
        except Exception as exc:  # noqa: BLE001
            log.warning("dados_orgaos_cache_write_falhou", error=str(exc))
        log.info("dados_orgaos_fetched", chars=len(text))
        return text
    except Exception as exc:  # noqa: BLE001
        log.warning("dados_orgaos_fetch_falhou", error=str(exc))
        if _CACHE_FILE.exists():
            log.info("dados_orgaos_usando_cache_offline")
            text = _CACHE_FILE.read_text(encoding="utf-8")
            _cache["text"] = text
            _cache["fetched_at"] = now  # evita re-tentativas em rajada
            _cache["sections"] = None
            _cache["arquivados"] = None
            return text
        raise


def _ensure_parsed() -> tuple[dict[str, str], set[str]]:
    """Garante que sections/arquivados estão computados a partir do texto atual."""
    if _cache["sections"] is None or _cache["arquivados"] is None:
        text = _fetch_doc()
        sections, arquivados = _parse_sections(text)
        _cache["sections"] = sections
        _cache["arquivados"] = arquivados
        log.info("dados_orgaos_parsed", total=len(sections), arquivados=len(arquivados))
    return _cache["sections"], _cache["arquivados"]


def get_dados_orgao(tag: str) -> str | None:
    """Retorna o trecho factual do órgão, ou None se desconhecido."""
    if not tag:
        return None
    sections, _ = _ensure_parsed()
    return sections.get(tag)


def is_arquivado(tag: str) -> bool:
    """True se o órgão está na seção ARQUIVADOS (concurso descontinuado)."""
    if not tag:
        return False
    _, arquivados = _ensure_parsed()
    return tag in arquivados


def list_known_tags() -> list[str]:
    """Tags reconhecidas no doc — útil pra heurística de matching."""
    sections, _ = _ensure_parsed()
    return sorted(sections.keys())


# Variantes UF por extenso pra melhorar matching no texto da notícia
# (ex: "Sefaz Ceará" → sefaz_ce). Cobre apenas SEFAZ — ISS/RFB/BACEN são casados
# pelo nome direto sem ambiguidade.
_UF_FULL_VARIANTS: dict[str, tuple[str, ...]] = {
    "sefaz_ac": ("sefaz acre",),
    "sefaz_al": ("sefaz alagoas",),
    "sefaz_ap": ("sefaz amapa",),
    "sefaz_am": ("sefaz amazonas",),
    "sefaz_ba": ("sefaz bahia",),
    "sefaz_ce": ("sefaz ceara",),
    "sefaz_df": ("sefaz distrito federal",),
    "sefaz_es": ("sefaz espirito santo",),
    "sefaz_go": ("sefaz goias",),
    "sefaz_ma": ("sefaz maranhao",),
    "sefaz_mg": ("sefaz minas gerais",),
    "sefaz_ms": ("sefaz mato grosso do sul",),
    "sefaz_mt": ("sefaz mato grosso",),
    "sefaz_pa": ("sefaz para", "sefa para"),
    "sefaz_pb": ("sefaz paraiba",),
    "sefaz_pe": ("sefaz pernambuco",),
    "sefaz_pi": ("sefaz piaui",),
    "sefaz_pr": ("sefaz parana",),
    "sefaz_rj": ("sefaz rio de janeiro",),
    "sefaz_rn": ("sefaz rio grande do norte",),
    "sefaz_ro": ("sefin rondonia",),
    "sefaz_rr": ("sefaz roraima",),
    "sefaz_rs": ("sefaz rio grande do sul",),
    "sefaz_sc": ("sefaz santa catarina",),
    "sefaz_se": ("sefaz sergipe",),
    "sefaz_sp": ("sefaz sao paulo",),
    "sefaz_to": ("sefaz tocantins",),
    "sefin_ro": ("sefin rondonia",),
    "receita_federal": ("rfb", "receita federal"),
    "bacen": ("banco central",),
}


def _variants_for_tag(tag: str) -> list[str]:
    """Variantes textuais (já em ASCII lowercase) pra uma tag — pra buscar no texto."""
    base = tag.replace("_", " ")
    out = {base}
    for v in _UF_FULL_VARIANTS.get(tag, ()):
        out.add(v)
    return list(out)


def match_tag_from_text(texto: str, url: str = "") -> str | None:
    """
    Heurística: procura no texto + URL o nome de algum órgão conhecido.
    Retorna a tag com mais ocorrências; em empate, a tag mais longa (mais específica).

    Sem match → None (LLM segue sem injeção de DADOS_DO_ORGAO).
    """
    if not texto and not url:
        return None
    haystack = _strip_accents(f"{texto} {url}").lower()

    # Considera tags do doc + tags do logo_registry (cobre órgãos sem seção no doc).
    try:
        from logo_registry import _REGISTRY as _LOGO_REGISTRY
    except Exception:  # noqa: BLE001
        _LOGO_REGISTRY = {}
    candidatos = set(_LOGO_REGISTRY.keys()) | set(list_known_tags())

    scored: list[tuple[int, int, str]] = []
    for tag in candidatos:
        for variant in _variants_for_tag(tag):
            # Word-boundary pra evitar match dentro de slugs/base64 ruidosos
            # (ex: URL do Google News tinha "rfb" no meio de uma string base64).
            pattern = r"\b" + re.escape(variant) + r"\b"
            count = len(re.findall(pattern, haystack))
            if count > 0:
                scored.append((count, len(variant), tag))
                break
    if not scored:
        return None
    scored.sort(reverse=True)
    return scored[0][2]


def refresh() -> None:
    """Força re-fetch (ignora TTL). Útil pra testes ou comando manual."""
    _fetch_doc(force_refresh=True)
    _ensure_parsed()
