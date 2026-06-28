"""
image_renderer.py — Fase 03: renderiza slides HTML via Playwright e salva PNGs.

Recebe o dict da Fase 02 (+ lista opcional de imagens do artigo) e gera 2 slides:
  output/<url_slug>/slide1.png   ← capa
  output/<url_slug>/slide2.png   ← conteúdo (documento/resumo OU card de dados)
"""

from __future__ import annotations

import asyncio
import base64
import mimetypes
import re
from dataclasses import asdict, is_dataclass
from pathlib import Path
from typing import Any, Sequence

import httpx
from jinja2 import Environment, FileSystemLoader
from playwright.async_api import async_playwright

from background_registry import get_background_path
from carteira_registry import get_carteira_path, infer_cargo_tipo
from logo_registry import get_logo_path

import structlog

log = structlog.get_logger()

_TEMPLATES_DIR = Path(__file__).parent / "assets" / "templates"
_OUTPUT_DIR    = Path(__file__).parent / "output"
_SLIDE_W       = 1080
_SLIDE_H       = 1350

# Limites defensivos de tamanho por campo para evitar overflow no template.
# O LLM ocasionalmente ignora as regras do prompt — truncamos aqui com warning,
# sem falhar, para não bloquear o post.
_TEXT_LIMITS: dict[str, int] = {
    "orgao_nome":        30,
    "titulo_evento":     60,
    "titulo_azul":       40,
    "subtitulo_preto":   60,
    "texto_explicativo": 260,
    "resumo":            260,
    "cargo":             80,
    "salario":           80,
    "status":            40,
    "banca":             40,
    "vagas":             40,
    "requisito":         60,
    "cta_lead":          80,
    "cta_corpo":        180,
    "cta_final":         60,
}


def _truncate(text: str | None, field: str) -> str | None:
    """Trunca em palavra inteira ao limite do campo; loga warning; None passa inalterado."""
    if text is None:
        return None
    max_chars = _TEXT_LIMITS.get(field)
    if max_chars is None or len(text) <= max_chars:
        return text
    cut = text[:max_chars].rsplit(" ", 1)[0] or text[:max_chars]
    truncated = cut.rstrip() + "…"
    log.warning(
        "render_text_truncated",
        field=field,
        original_chars=len(text),
        truncated_to=len(truncated),
    )
    return truncated


_jinja = Environment(loader=FileSystemLoader(str(_TEMPLATES_DIR)), autoescape=False)


# Injetado no Playwright após set_content. Aplica zoom proporcional num
# WRAPPER interno (não no body) para que o conteúdo SEMPRE caiba no slide:
# encolhe quando transborda (até MIN_ZOOM) e amplia quando sobra espaço
# (até MAX_ZOOM). Escala fontes, imagens e paddings juntos.
#
# Truque: o wrapper recebe `zoom: factor` e `width: 100/factor %`. Com
# isso, wrapper visual = body width (não estoura horizontalmente).
#
# MIN_ZOOM (0.78) é piso pra não destruir legibilidade — abaixo disso o
# truncamento defensivo em _TEXT_LIMITS deveria ter pego o overflow antes.
_AUTO_ZOOM_JS = r"""
(async () => {
  await document.fonts.ready;
  const SLIDE_H = 1350;
  const MAX_ZOOM = 1.31;
  const MIN_ZOOM = 0.72;
  const ZOOM_IN_THRESHOLD = 1.04;   // só amplia se ganho > 4%
  // Margem de segurança no zoom-out: encolhe se conteúdo passa de 98% do
  // espaço disponível. Sem essa folga, casos limite (rawFactor ~0.97)
  // ficavam no limbo e o CTA do rodapé era clipado.
  const SAFETY_RATIO = 0.98;
  const body = document.body;
  body.style.overflow = 'hidden';

  const children = Array.from(body.children).filter(el => el.tagName !== 'SCRIPT');
  if (!children.length) return;

  const wrapper = document.createElement('div');
  wrapper.style.cssText = (
    'display: flex;' +
    'flex-direction: column;' +
    'align-items: center;' +
    'width: 100%;' +
    'box-sizing: border-box;'
  );
  children.forEach(c => wrapper.appendChild(c));
  body.appendChild(wrapper);

  const cs = getComputedStyle(body);
  const padY = parseFloat(cs.paddingTop) + parseFloat(cs.paddingBottom);
  const availH = SLIDE_H - padY;
  const contentHeight = wrapper.offsetHeight;
  if (!contentHeight) return;

  const targetH = availH * SAFETY_RATIO;
  let factor;
  if (contentHeight > targetH) {
    factor = Math.max(MIN_ZOOM, targetH / contentHeight);
  } else if ((availH / contentHeight) > ZOOM_IN_THRESHOLD) {
    factor = Math.min(MAX_ZOOM, targetH / contentHeight);
  } else {
    // Sem zoom — define altura mínima do wrapper para o spacer funcionar.
    wrapper.style.minHeight = availH + 'px';
    return;
  }

  // No Chrome, offsetHeight (e getBoundingClientRect) retornam altura LAYOUT
  // pré-zoom — então altura visual real = layoutH * factor. O reflow em
  // width 100/factor% pode aumentar layoutH (quebras a mais com fonte maior),
  // por isso medimos APÓS aplicar e iteramos reduzindo factor se estourou.
  const apply = (f) => {
    wrapper.style.width = (100 / f) + '%';
    wrapper.style.zoom = f;
    return wrapper.offsetHeight;
  };

  for (let i = 0; i < 5; i++) {
    const layoutH = apply(factor);
    const visualH = layoutH * factor;
    if (visualH <= availH) break;
    // Reduz factor proporcionalmente ao excesso, com SAFETY pra não voltar a estourar.
    const next = Math.max(MIN_ZOOM, factor * (targetH / visualH));
    if (Math.abs(next - factor) < 0.005) break;
    factor = next;
  }

  // Define altura mínima do wrapper em coordenadas de layout (pré-zoom) para
  // que filhos com flex:1 (spacer) expandam e empurrem o CTA para o rodapé.
  wrapper.style.minHeight = (availH / factor) + 'px';
})();
"""

_CHROMIUM_ARGS = [
    "--no-sandbox",
    "--disable-setuid-sandbox",
    "--disable-dev-shm-usage",
    "--disable-gpu",
]


def _slug(tag: str) -> str:
    return re.sub(r"[^a-z0-9_]", "_", tag.lower())


def _b64(path: Path) -> str:
    mime = mimetypes.guess_type(str(path))[0] or "image/jpeg"
    data = base64.b64encode(path.read_bytes()).decode()
    return f"data:{mime};base64,{data}"


def _b64_bytes(data: bytes, mime: str = "image/jpeg") -> str:
    return f"data:{mime};base64,{base64.b64encode(data).decode()}"


def _font_face_css() -> str:
    """Gera @font-face CSS com Plus Jakarta Sans e Inter em base64 para embed offline."""
    fonts_dir = Path(__file__).parent / "assets" / "fonts"
    rules = []
    specs = [
        ("PlusJakartaSans-Regular.ttf",   "Plus Jakarta Sans", 400, "normal"),
        ("PlusJakartaSans-Bold.ttf",       "Plus Jakarta Sans", 700, "normal"),
        ("PlusJakartaSans-ExtraBold.ttf",  "Plus Jakarta Sans", 800, "normal"),
        ("PlusJakartaSans-ExtraBold.ttf",  "Plus Jakarta Sans", 900, "normal"),
        ("Inter-Regular.ttf",              "Inter",             400, "normal"),
        ("Inter-Bold.ttf",                 "Inter",             700, "normal"),
        ("Inter-ExtraBold.ttf",            "Inter",             800, "normal"),
        ("Inter-Black.ttf",                "Inter",             900, "normal"),
    ]
    for filename, family, weight, style in specs:
        p = fonts_dir / filename
        if p.exists():
            data = base64.b64encode(p.read_bytes()).decode()
            rules.append(
                f"@font-face {{font-family:'{family}';font-weight:{weight};"
                f"font-style:{style};src:url('data:font/truetype;base64,{data}') format('truetype');}}"
            )
    return "\n".join(rules)


# ── Seleção e download do documento ilustrativo ─────────────────────────────

_DOC_KEYWORDS = (
    "portaria", "edital", "ofício", "oficio", "decreto", "resoluç", "resolucao",
    "documento", "diário oficial", "diario oficial", "comunicado", "resposta",
    "autorizaç", "autorizacao",
)


def _score_imagem(img: dict[str, Any]) -> int:
    """Pontua uma imagem do artigo pela chance de ser um documento útil."""
    url = (img.get("url") or "").lower()
    alt = (img.get("alt") or "").lower()
    w   = int(img.get("largura") or 0)
    h   = int(img.get("altura")  or 0)

    # Descarta ícones pequenos
    if w and h and (w < 300 or h < 300):
        return -1

    score = 0
    # Rejeita banners ultra-wide
    if w and h:
        ratio = max(w, h) / max(min(w, h), 1)
        if ratio > 2.5:
            return -1
        # Quase quadrada / retrato: melhor pra card de documento
        if 0.6 <= (w / max(h, 1)) <= 1.4:
            score += 10
        # Tamanho absoluto — mais pixels = mais provável ser a imagem principal
        score += min((w * h) // 100_000, 50)

    for kw in _DOC_KEYWORDS:
        if kw in alt:
            score += 40
        if kw in url:
            score += 20

    # Penaliza thumbnails de autor/avatar
    for bad in ("avatar", "author", "logo", "icon", "sprite", "placeholder"):
        if bad in url or bad in alt:
            score -= 30

    return score


def _pick_best_imagem(imagens: Sequence[Any]) -> dict[str, Any] | None:
    """
    Recebe lista de ImagemArtigo (dataclass) ou dicts e retorna a melhor candidata
    para usar como "documento do artigo". None se nenhuma for boa.
    """
    normalized: list[dict[str, Any]] = []
    for item in imagens or []:
        if is_dataclass(item):
            normalized.append(asdict(item))
        elif isinstance(item, dict):
            normalized.append(item)

    scored = [(img, _score_imagem(img)) for img in normalized]
    scored = [(img, s) for img, s in scored if s >= 0]
    if not scored:
        return None
    scored.sort(key=lambda t: t[1], reverse=True)
    best, score = scored[0]
    log.info("documento_imagem_escolhida", url=best.get("url"), score=score, total=len(normalized))
    return best


def _download_imagem(url: str, dest: Path, timeout: float = 10.0) -> Path | None:
    """Baixa a imagem do URL para `dest`. Retorna o path ou None em caso de falha."""
    try:
        with httpx.Client(timeout=timeout, follow_redirects=True) as client:
            r = client.get(url, headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
                ),
            })
            r.raise_for_status()
            dest.write_bytes(r.content)
            return dest
    except Exception as exc:  # noqa: BLE001
        log.warning("documento_download_falhou", url=url, error=str(exc))
        return None


# ── Highlight helpers ───────────────────────────────────────────────────────

def _escape_html(s: str) -> str:
    return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


_HIGHLIGHT_CLASS_BY_COR = {
    "amarelo":  "title-highlight",
    "vermelho": "title-highlight-vermelho",
    "azul":     "title-highlight-azul",
}


def _highlight_keywords(text: str, keywords: Sequence[str], css_class: str = "title-highlight") -> str:
    """
    Envolve cada keyword (case-insensitive) em <span class="{css_class}">.
    Retorna HTML seguro. Texto fora das keywords é escapado.
    """
    if not text:
        return ""
    if not keywords:
        return _escape_html(text)

    # Ordena por tamanho decrescente pra evitar match parcial (ex: "ED" antes de "EDITAL")
    kws = sorted({k.strip() for k in keywords if k and k.strip()},
                 key=len, reverse=True)
    if not kws:
        return _escape_html(text)

    pattern = re.compile("(" + "|".join(re.escape(k) for k in kws) + ")", re.IGNORECASE)
    out: list[str] = []
    last = 0
    for m in pattern.finditer(text):
        out.append(_escape_html(text[last:m.start()]))
        out.append(f'<span class="{css_class}">{_escape_html(m.group(0))}</span>')
        last = m.end()
    out.append(_escape_html(text[last:]))
    return "".join(out)


def _render_bold(text: str | None) -> str:
    """Converte marcadores **negrito** em <strong> e escapa o resto."""
    if text is None:
        return ""
    parts = re.split(r"\*\*(.+?)\*\*", text)
    out: list[str] = []
    for i, part in enumerate(parts):
        if i % 2 == 0:
            out.append(_escape_html(part))
        else:
            out.append(f"<strong>{_escape_html(part)}</strong>")
    return "".join(out)


async def render_slides(
    copy: dict[str, Any],
    url_slug: str = "",
    imagens: Sequence[Any] | None = None,
    three_slides: bool = False,
    css_extra: str = "",
    bg_tag_override: str | None = None,
    documento_path_override: str | None = None,
    logo_path_override: str | None = None,
) -> list[Path]:
    """
    Renderiza 2 slides (capa + conteúdo) e retorna lista de Paths dos PNGs.

    Args:
        copy:     dict retornado por processar_texto_noticia()
        url_slug: identificador único do artigo (usado no nome da pasta de saída)
        imagens:  imagens coletadas pelo extractor (lista de ImagemArtigo ou dicts).
        bg_tag_override:        tag alternativa para o background do slide 1
        documento_path_override: caminho local de imagem para usar como documento
    """
    tag      = copy.get("logo_orgao_tag", "sefaz_go")
    s1       = copy.get("slide_1", {}) or {}
    s2       = copy.get("slide_2", {}) or {}
    s3       = copy.get("slide_3", {}) or {}

    cargo_tipo     = (s2.get("cargo_tipo") or infer_cargo_tipo(s2.get("cargo")))
    if logo_path_override:
        _lp = Path(logo_path_override)
        logo_path = _lp if _lp.exists() else get_logo_path(tag)
    else:
        logo_path  = get_logo_path(tag)
    if bg_tag_override:
        _bg_candidate = Path(bg_tag_override)
        bg_path = _bg_candidate if _bg_candidate.exists() else get_background_path(bg_tag_override)
    else:
        bg_path = get_background_path(tag)
    carteira_path  = get_carteira_path(tag, cargo_tipo)

    out_dir = _OUTPUT_DIR / (_slug(url_slug) or _slug(tag))
    out_dir.mkdir(parents=True, exist_ok=True)

    logger = log.bind(tag=tag, out_dir=str(out_dir))
    logger.info("render_start")

    font_css = _font_face_css()
    if css_extra:
        font_css += f"\n{css_extra}"

    # ── Documento do artigo (opcional) ──────────────────────────────────────
    documento_data_uri: str | None = None
    if documento_path_override:
        local_override = Path(documento_path_override)
        if local_override.exists():
            documento_data_uri = _b64(local_override)
    else:
        best = _pick_best_imagem(imagens or [])
        if best:
            local = _download_imagem(best["url"], out_dir / "documento.jpg")
            if local and local.exists():
                documento_data_uri = _b64(local)

    # Segundo círculo do slide 1: SEMPRE usa a carteira (auditor/agente).
    # Documento da notícia continua sendo baixado e usado no card cinza do slide 2.
    segundo_circulo = None
    if carteira_path and carteira_path.exists():
        segundo_circulo = _b64(carteira_path)

    # ── Preparação dos campos ───────────────────────────────────────────────
    orgao_nome    = _truncate(s1.get("orgao_nome", tag.upper()), "orgao_nome") or ""
    titulo_evento = _truncate(s1.get("titulo_evento", ""), "titulo_evento") or ""
    destaques_extra = s1.get("titulo_destaques") or []
    destaque_cor    = (s1.get("destaque_cor") or "amarelo").lower()
    highlight_class = _HIGHLIGHT_CLASS_BY_COR.get(destaque_cor, "title-highlight")

    # Slide 1: destaca órgão (sempre amarelo) + palavras-chave (cor escolhida pelo LLM)
    titulo_evento_html = _highlight_keywords(titulo_evento, destaques_extra, highlight_class)
    orgao_nome_html    = _highlight_keywords(orgao_nome, [orgao_nome], "title-highlight")

    logo_b64 = _b64(logo_path) if logo_path.exists() else ""

    ctx_slide1 = {
        "bg_path":            _b64(bg_path) if bg_path.exists() else "",
        "logo_path":          logo_b64,
        "documento_circle":   segundo_circulo,
        "orgao_nome_html":    orgao_nome_html,
        "titulo_evento_html": titulo_evento_html,
        "font_css":           font_css,
    }

    def _field(val: Any, field_name: str) -> str | None:
        """Retorna None para null/None/'A definir'/string vazia — oculta o campo no template.
        Trunca a string ao limite do campo (ver _TEXT_LIMITS)."""
        if val is None or str(val).strip().lower() in ("", "null", "a definir"):
            return None
        return _truncate(str(val).strip(), field_name)

    card_fields = {
        "status":   _field(s2.get("status"),   "status"),
        "banca":    _field(s2.get("banca"),    "banca"),
        "vagas":    _field(s2.get("vagas"),    "vagas"),
        "cargo":    _field(s2.get("cargo"),    "cargo"),
        "salario":  _field(s2.get("salario"),  "salario"),
        "requisito":_field(s2.get("requisito"),"requisito"),
    }
    _filled_count = sum(1 for v in card_fields.values() if v is not None)
    has_card = _filled_count >= 3

    titulo_azul       = _truncate(s2.get("titulo_azul") or f"CONCURSO {orgao_nome}", "titulo_azul")
    subtitulo_preto   = _truncate(s2.get("subtitulo_preto") or titulo_evento, "subtitulo_preto")
    texto_explicativo = _truncate(s2.get("texto_explicativo") or s2.get("resumo") or "", "texto_explicativo")

    # CTA — suporta dois estilos sorteados pelo prompt: "curto" (cta_corpo vazio,
    # 1 frase com pergunta) ou "longo" (3 partes com dor do aluno).
    cta_lead_raw  = s3.get("cta_lead")  or f"Quer ser aprovado na **{orgao_nome}**? **Siga o perfil** e não perca nenhuma atualização."
    cta_corpo_raw = s3.get("cta_corpo") or ""
    cta_final_raw = s3.get("cta_final") or ""

    cta_parts = [_render_bold(cta_lead_raw)]
    if cta_corpo_raw.strip():
        cta_parts.append(_escape_html(cta_corpo_raw))
    if cta_final_raw.strip():
        cta_parts.append(_render_bold(cta_final_raw))
    cta_html = " ".join(cta_parts)

    texto_explicativo_html = _render_bold(texto_explicativo or "")

    # ── Contexto dos slides de conteúdo ─────────────────────────────────────
    ctx_slide2 = {
        "logo_path":              logo_b64,
        "titulo_azul":            titulo_azul,
        "subtitulo_preto":        subtitulo_preto,
        "texto_explicativo_html": texto_explicativo_html,
        "documento_img":          documento_data_uri,
        "resumo_html":            _render_bold(s2.get("resumo") or texto_explicativo or ""),
        "cta_html":               cta_html,
        "font_css":               font_css,
    }

    ctx_slide3 = {
        "logo_path":              logo_b64,
        "titulo_azul":            titulo_azul,
        "subtitulo_preto":        subtitulo_preto,
        "texto_explicativo_html": texto_explicativo_html,
        "cta_html":               cta_html,
        "font_css":               font_css,
        **card_fields,
    }

    html_slide1 = _jinja.get_template("slide1.html").render(**ctx_slide1)

    # three_slides=True (multi-imagem): capa + texto + card
    # Padrão: 2 slides — capa + conteúdo único
    if three_slides:
        html_s2 = _jinja.get_template("slide2.html").render(**ctx_slide2)
        html_s3 = _jinja.get_template("slide3.html").render(**ctx_slide3, show_texto=False)
        slides_to_render = [
            ("slide1", html_slide1),
            ("slide2", html_s2),
            ("slide3", html_s3),
        ]
    elif has_card:
        html_slide_conteudo = _jinja.get_template("slide3.html").render(**ctx_slide3)
        slides_to_render = [
            ("slide1", html_slide1),
            ("slide2", html_slide_conteudo),
        ]
    else:
        html_slide_conteudo = _jinja.get_template("slide2.html").render(**ctx_slide2)
        slides_to_render = [
            ("slide1", html_slide1),
            ("slide2", html_slide_conteudo),
        ]

    paths: list[Path] = []

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(args=_CHROMIUM_ARGS, headless=True)
        page    = await browser.new_page(viewport={"width": _SLIDE_W, "height": _SLIDE_H})

        for name, html in slides_to_render:
            await page.set_content(html, wait_until="networkidle")
            # Slides de conteúdo (slide2/slide3) têm altura variável — aplica
            # zoom proporcional pra preencher o slide quando sobra espaço,
            # escalando fontes, imagens e paddings juntos.
            if name in ("slide2", "slide3"):
                await page.evaluate(_AUTO_ZOOM_JS)
            out_path = out_dir / f"{name}.png"
            await page.screenshot(path=str(out_path), full_page=False)
            paths.append(out_path)
            logger.info("slide_rendered", slide=name, path=str(out_path))

        await browser.close()

    logger.info("render_done", slides=len(paths), has_card=has_card, has_documento=bool(documento_data_uri))
    return paths
