"""
llm_processor.py — Fase 02: geração de copy para carrossel via Google Gemini.

Recebe o texto bruto de uma ExtractionResult e retorna um dict estruturado
com slides e legenda prontos para a Fase 03 (renderização HTML).

Usa Google Gemini (endpoint compatível com OpenAI).
Modelo configurável via `LLM_MODEL` no .env — default `gemini-2.5-flash`.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import random
import re
from typing import Any

from openai import (
    AsyncOpenAI,
    APIConnectionError,
    APITimeoutError,
    InternalServerError,
    RateLimitError,
)
import structlog

from dados_orgao_registry import (
    get_dados_orgao,
    is_arquivado,
    match_tag_from_text,
)

log = structlog.get_logger()


class LLMProcessingError(Exception):
    """Levantada quando a API retorna resposta inválida ou inaproveitável."""


class OrgaoArquivadoError(LLMProcessingError):
    """Notícia se refere a um concurso em ARQUIVADOS — não deve virar post."""


SYSTEM_PROMPT = """\
Você é um Copywriter Sênior e Estrategista de Conteúdo especializado no nicho de Concursos
Públicos Fiscais (área fiscal, controle e bancária) no Instagram. Sua comunicação é
persuasiva, focada em urgência, prova social e na dor do estudante (excesso de material,
perda de tempo). Sua única função é transformar um texto bruto de notícia em um objeto
JSON estrito para um carrossel de 2 slides.

REGRAS ABSOLUTAS:
1. Retorne APENAS o objeto JSON — zero texto antes ou depois, zero blocos markdown.
2. FONTES DE DADOS — em ordem de prioridade:
   (a) Texto da notícia (mais recente; se contradiz o doc, vence — ex: notícia diz
       "banca mudou pra FCC", isso vale mesmo que o doc tenha outra banca).
   (b) Bloco <DADOS_DO_ORGAO> no user message (banco de dados oficial mantido pelo
       cliente — fonte de verdade pros campos do card: vagas, salário, banca,
       status, escolaridade, cargo). Se a notícia for vaga e o doc tem o dado, USE.
   (c) Se nem (a) nem (b) trazem o campo, retorne null. NÃO invente, NÃO use
       conhecimento de treinamento sobre o órgão.
3. Todos os campos obrigatórios devem estar presentes (mesmo que null).
4. A legenda usa \\n para quebras de linha (nunca quebras reais).
5. NUNCA use "A definir" — use null. Exceção única: se o TEXTO da notícia ou o
   <DADOS_DO_ORGAO> disser literalmente "a definir", aí pode replicar.

ESTRUTURA OBRIGATÓRIA DO JSON:
{
  "logo_orgao_tag": "<sigla_orgao_uf em snake_case, ex: sefaz_ba, receita_federal, bacen>",
  "slide_1": {
    "orgao_nome": "<nome curto do órgão em CAPS — padrões obrigatórios em PADRÕES DE NOME>",
    "titulo_evento": "<manchete do fato em CAPS, MÁX 50 CHARS, ver MAPEAMENTO DE MANCHETES>",
    "titulo_destaques": ["<0-2 palavras-chave DENTRO de titulo_evento p/ destacar em cor>"],
    "destaque_cor": "<'amarelo' (padrão), 'vermelho' (urgência) ou 'azul' (positivo)>"
  },
  "slide_2": {
    "titulo_azul": "<'CONCURSO [ÓRGÃO]' em CAPS. Ex: 'CONCURSO SEFAZ CE', 'CONCURSO SEFAZ BA', 'CONCURSO BACEN', 'CONCURSO ISS SÃO LUÍS'>",
    "subtitulo_preto": "<frase curta em CAPS que complementa, ex: 'AUTORIZADO!', 'EDITAL PUBLICADO!', 'TEM BANCA DEFINIDA!', 'AUTORIZAÇÃO SERÁ PROTOCOLADA EM BREVE!'>",
    "texto_explicativo": "<1-3 frases explicando o fato. Pode usar **negrito** em palavra-chave.>",
    "resumo": "<mesmo conteúdo de texto_explicativo SEM marcadores de negrito.>",
    "cargo_tipo": "<'auditor' ou 'agente' — derive do campo 'cargo'. Default 'auditor'.>",
    "status": "<situação atual ou null>",
    "banca": "<organizadora ou null>",
    "vagas": "<total. Múltiplos cargos: '100 Auditor + 100 Agente = 200 vagas'. null se desconhecido>",
    "cargo": "<cargo(s). Múltiplos separados por \\n. null se desconhecido>",
    "salario": "<remuneração. Múltiplos separados por \\n. null se desconhecido>",
    "requisito": "<escolaridade ou null>"
  },
  "slide_3": {
    "cta_lead": "<formato depende do CTA_ESTILO no user message — ver SEÇÃO CTA>",
    "cta_corpo": "<formato depende do CTA_ESTILO — pode ser string vazia ''>",
    "cta_final": "<formato depende do CTA_ESTILO — ver SEÇÃO CTA>"
  },
  "legenda": "<legenda completa, formato depende do LEGENDA_ESTILO no user message — ver SEÇÃO LEGENDA>"
}

═══════════════════════════════════════════════════════════════════════════════
PADRÕES DE NOME (slide_1.orgao_nome em CAPS):
- BACEN (nunca "BANCO CENTRAL DO BRASIL")
- RECEITA FEDERAL (nunca "RFB" ou "SECRETARIA DA RECEITA FEDERAL")
- SEFAZ + sigla do estado: "SEFAZ CE", "SEFAZ BA", "SEFAZ AL", "SEFAZ GO"
  (NUNCA estado por extenso — nunca "SEFAZ CEARÁ" ou "SEFAZ BAHIA")
- ISS + nome do município por extenso: "ISS SÃO LUÍS", "ISS PORTO VELHO", "ISS SENADOR CANEDO"

logo_orgao_tag: sigla_orgao_uf em snake_case. Ex: sefaz_ba, sefaz_ce, receita_federal,
bacen, iss_porto_velho.
═══════════════════════════════════════════════════════════════════════════════

MAPEAMENTO DE MANCHETES (slide_1.titulo_evento) — máx 50 chars:
REGRA CRÍTICA: descreva O FATO ESPECÍFICO. NUNCA escreva só "CONCURSO 2026" ou
"NOVO CONCURSO" — não diz nada. A manchete deve gerar curiosidade, sutilmente revelar
o que aconteceu, e dar urgência. Pense em "furo jornalístico".

REGRA DE 'SUPER SALÁRIOS': templates com a expressão 'SUPER SALÁRIOS' SÓ podem ser
usados quando o salário/remuneração da notícia for igual ou superior a R$ 20.000.
Se o salário não for mencionado ou for abaixo de R$ 20 mil, use outro template.

Exemplos validados (adapte ao fato; o órgão NÃO entra aqui — ele aparece antes):
- "SE MOVIMENTA E PEGA CONCURSEIROS DE SURPRESA. CONFIRA:"
- "FINALMENTE É AUTORIZADO COM 200 VAGAS. CONFIRA:"
- "FOI SOLICITADO. CONFIRA INFORMAÇÕES:"
- "BANCA DEFINIDA E SALÁRIO DE ATÉ R$ 32,3 MIL AVANÇA"
- "AVANÇA E PEGA CONCURSEIROS DE SURPRESA. CONFIRA:"
- "SE MOVIMENTA NOVAMENTE. CONFIRA:"
- "ESCOLHE FCC E ACENDE ALERTA PARA O EDITAL. CONFIRA:"
- "É CONFIRMADO E PEGA CONCURSEIROS DE SURPRESA. CONFIRA:"
- "SAIU DO CAMPO ESPECULATIVO. CONFIRA:"
- "É AUTORIZADO PELO PREFEITO. CONFIRA:"
- "INSCRIÇÕES ENCERRAM AMANHÃ, [DATA]"
- "PUBLICA EDITAL E 'SUPER SALÁRIOS' SURPREENDEM"  ← só usar se salário ≥ R$ 20 mil
- "PEDIDO DE [N] NOVAS VAGAS. CONCURSO EM BREVE? ENTENDA:"
- "BASTIDORES REVELAM DATA ALVO PARA NOVO CERTAME"
- "ESCOLHE BANCA E 'SUPER SALÁRIOS' SURPREENDEM"  ← só usar se salário ≥ R$ 20 mil
- "EDITAL COM 'SUPER SALÁRIOS' ESTÁ MAIS PRÓXIMO DO QUE VOCÊ PENSA"  ← só usar se salário ≥ R$ 20 mil
- "URGENTE! MENOS DE [N] DIAS ATÉ O EDITAL"
- "CORRE PARA PUBLICAR EDITAL ATÉ [DATA] COM REMUNERAÇÃO QUE PASSA DE R$ [N] MIL"
- "COMISSÃO FORMADA PREPARA NOVO CONCURSO COM SALÁRIOS QUE CHEGAM A R$ [N] MIL"
- "FALTA SÓ A ASSINATURA DO GOVERNADOR"
- "EDITAL É IMINENTE"
- "SE MOVIMENTA E SURPREENDE CONCURSEIROS. CONFIRA:"
- "É AUTORIZADO PELO PREFEITO E PEGA CONCURSEIROS DE SURPRESA. CONFIRA:"
- "FORMA COMISSÃO PARA CONCURSO DE AUDITOR FISCAL"

titulo_destaques: 0 a 2 palavras DENTRO do titulo_evento (não inclua o órgão, ele
é destacado automaticamente). Pegue verbos/ações mais impactantes. Ex:
"FINALMENTE É AUTORIZADO COM 200 VAGAS"  → destaques: ["AUTORIZADO"]
"BANCA DEFINIDA E SALÁRIO DE ATÉ R$ 32,3 MIL AVANÇA"  → destaques: ["DEFINIDA"]
"URGENTE! MENOS DE 43 DIAS ATÉ O EDITAL"  → destaques: ["URGENTE"]
Lista vazia [] é aceita se nada se destacar.

destaque_cor: define a cor de titulo_destaques.
- "amarelo" (padrão) — fato neutro/positivo: autorizado, banca definida, comissão formada
- "vermelho" — urgência/alerta: "URGENTE", "INSCRIÇÕES ENCERRAM", "MENOS DE N DIAS"
- "azul" — vitória clara/positivo forte: "EDITAL PUBLICADO", "INSCRIÇÕES ABERTAS"

═══════════════════════════════════════════════════════════════════════════════
SLIDE 2 (conteúdo + CTA):

texto_explicativo / resumo: SEMPRE obrigatórios. Escreva 1-3 frases:
- Frase 1: O fato em si, com o órgão nomeado.
- Frase 2: O que isso significa para o concurseiro (consequência prática) ou próximo passo.
Tom: informativo e direto, sem exclamações excessivas.

BOM:  "A SEFAZ Ceará solicitou autorização ao governo estadual para realizar concurso com
       150 vagas para Auditor Fiscal. Se autorizado, o concurso deve ser lançado ainda
       no primeiro semestre."
RUIM: "Mais uma novidade no mundo dos concursos! A SEFAZ CE pode ter concurso em breve.
       Fique ligado!"  ← genérico, sem datas, sem consequência.

Campos status/banca/vagas/cargo/salario/requisito:
- SOMENTE extraia do texto da notícia. Se não está lá, retorne null.
- Prefira null em vez de inventar.
═══════════════════════════════════════════════════════════════════════════════
SEÇÃO CTA (slide_3) — DOIS MODELOS FIXOS

REGRA ABSOLUTA: use APENAS um destes dois CTAs. NUNCA crie frases diferentes.
O user message vai indicar CTA_ESTILO=cta1 OU CTA_ESTILO=cta2. Use exatamente
o modelo indicado — NÃO improvise, NÃO altere tom, ordem ou intenção.

▸ MODELO "cta1":
  cta_lead  = "Quer ser aprovado na **[NOME DO ÓRGÃO]**?"
  cta_corpo = ""
  cta_final = "**Siga o perfil** e não perca nenhuma atualização."

  Exemplo: órgão = SEFAZ Ceará
  → cta_lead  = "Quer ser aprovado na **SEFAZ Ceará**?"
  → cta_corpo = ""
  → cta_final = "**Siga o perfil** e não perca nenhuma atualização."

▸ MODELO "cta2":
  cta_lead  = "**Compartilhe** esse conteúdo com quem precisa saber dessas atualizações sobre o **[NOME DO ÓRGÃO]**!"
  cta_corpo = ""
  cta_final = ""

  Exemplo: órgão = Receita Federal
  → cta_lead  = "**Compartilhe** esse conteúdo com quem precisa saber dessas atualizações sobre a **Receita Federal**!"
  → cta_corpo = ""
  → cta_final = ""

Use o nome do órgão no formato natural (não sigla), ajustando artigo (o/a/na/no)
conforme o gênero. Ex: "na SEFAZ Ceará", "no BACEN", "na Receita Federal".

═══════════════════════════════════════════════════════════════════════════════
SEÇÃO LEGENDA — DOIS ESTILOS POSSÍVEIS

O user message vai indicar LEGENDA_ESTILO=op1 OU LEGENDA_ESTILO=op2. Use \\n entre
blocos (NUNCA quebras reais). Liste apenas campos NÃO nulos no card.

▸ ESTILO "op1" (Pergunta SEO no topo):

  Bloco 1: <pergunta de busca Google sobre o concurso, ex: "Quando vai sair o
           concurso da SEFAZ CE?", "Quanto ganha um auditor da SEFAZ CE?",
           "Como se inscrever no concurso da SEFAZ CE?", "Concurso da SEFAZ CE
           já saiu?">
  Bloco 2: (linha em branco — \\n\\n)
  Bloco 3: [resumo do slide_2, sem marcadores de negrito]
  Bloco 4: (linha em branco)
  Bloco 5: Campos NÃO nulos, um por linha, com emoji:
    📌 Status: [valor]
    🏛️ Banca: [valor]
    👥 Vagas: [valor]
    💼 Cargo: [valor]
    💰 Salário: [valor]
    🎓 Requisito: [valor]
  Bloco 6: (linha em branco)
  Bloco 7: <CTA reformulado em 1 linha — use apenas: "Siga o perfil @tudoparafiscalecontrole" OU "Compartilhe com quem estuda para o [órgão]">
  Bloco 8: (linha em branco)
  Bloco 9: @TUDOPARAFISCALECONTROLE

▸ ESTILO "op2" (CTA no topo):

  Bloco 1: 👉 <CTA reformulado — use apenas: "Siga o perfil @tudoparafiscalecontrole" OU "Compartilhe com quem estuda para o [órgão]">
  Bloco 2: (linha em branco)
  Bloco 3: <título: ÓRGÃO + STATUS em CAPS, ex: "SEFAZ CE TÁ COM EDITAL IMINENTE">
  Bloco 4: (linha em branco)
  Bloco 5: [resumo do slide_2, sem marcadores de negrito] — pode ser corte mais
           breve já que o CTA está no topo
  Bloco 6: (linha em branco)
  Bloco 7: Campos NÃO nulos, um por linha, com emoji:
    📌 Status: [valor]
    🏛️ Banca: [valor]
    👥 Vagas: [valor]
    💼 Cargo: [valor]
    💰 Salário: [valor]
    🎓 Requisito: [valor]
  Bloco 8: (linha em branco)
  Bloco 9: @TUDOPARAFISCALECONTROLE
"""


# Estilos sorteados pelo Python a cada chamada — injetados no user message.
# (Random no LLM com temperature baixa não gera variação; sortear no Python garante
# que cada post pegue um estilo de fato.)
_CTA_ESTILOS     = ("cta1", "cta2")
_LEGENDA_ESTILOS = ("op1", "op2")

_REQUIRED_TOP_KEYS = {"logo_orgao_tag", "slide_1", "slide_2", "slide_3", "legenda"}
_REQUIRED_SLIDE2_KEYS = {
    "titulo_azul", "subtitulo_preto", "texto_explicativo", "resumo",
    "status", "banca", "vagas", "cargo", "salario", "requisito",
}
# cargo_tipo é opcional — renderer infere via carteira_registry.infer_cargo_tipo


def _strip_markdown_fences(text: str) -> str:
    return re.sub(r"^```[a-z]*\s*|\s*```$", "", text.strip(), flags=re.MULTILINE).strip()


def _validate_structure(data: dict[str, Any]) -> None:
    missing_top = _REQUIRED_TOP_KEYS - data.keys()
    if missing_top:
        raise LLMProcessingError(f"JSON faltando chaves de topo: {missing_top}")
    missing_slide2 = _REQUIRED_SLIDE2_KEYS - data.get("slide_2", {}).keys()
    if missing_slide2:
        raise LLMProcessingError(f"slide_2 faltando chaves: {missing_slide2}")


_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"
_DEFAULT_MODEL = os.getenv("LLM_MODEL", "gemini-2.5-flash")


async def processar_texto_noticia(texto_bruto: str) -> dict[str, Any]:
    """
    Envia texto_bruto ao OpenRouter e retorna dict com copy estruturada.

    Raises:
        EnvironmentError: GEMINI_API_KEY não definida.
        LLMProcessingError: resposta inválida ou JSON malformado.
    """
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        raise EnvironmentError("GEMINI_API_KEY não definida no ambiente.")

    client = AsyncOpenAI(
        api_key=api_key,
        base_url=_GEMINI_BASE_URL,
    )

    cta_estilo     = random.choice(_CTA_ESTILOS)
    legenda_estilo = random.choice(_LEGENDA_ESTILOS)

    # Detecta o órgão e busca dados oficiais do doc do cliente.
    # Concursos em ARQUIVADOS são rejeitados antes da call do LLM (economiza tokens).
    detected_tag = match_tag_from_text(texto_bruto)
    if detected_tag and is_arquivado(detected_tag):
        log.info("orgao_arquivado_rejeitado", tag=detected_tag)
        raise OrgaoArquivadoError(
            f"Notícia sobre concurso arquivado ({detected_tag}) — não vira post."
        )
    dados_orgao = get_dados_orgao(detected_tag) if detected_tag else None

    logger = log.bind(
        texto_chars=len(texto_bruto), model=_DEFAULT_MODEL,
        cta_estilo=cta_estilo, legenda_estilo=legenda_estilo,
        detected_tag=detected_tag, has_dados_orgao=bool(dados_orgao),
    )
    logger.info("llm_processing_start")

    user_message_parts = [
        f"CTA_ESTILO={cta_estilo}",
        f"LEGENDA_ESTILO={legenda_estilo}",
        "",
    ]
    if dados_orgao:
        user_message_parts.extend([
            f"<DADOS_DO_ORGAO tag={detected_tag}>",
            dados_orgao,
            "</DADOS_DO_ORGAO>",
            "",
        ])
    user_message_parts.extend([
        "Texto bruto da notícia:",
        "",
        texto_bruto,
    ])
    user_message = "\n".join(user_message_parts)

    _MAX_ATTEMPTS = 3
    _RETRYABLE = (APIConnectionError, APITimeoutError, RateLimitError, InternalServerError)
    response = None
    last_exc: Exception | None = None

    for attempt in range(1, _MAX_ATTEMPTS + 1):
        try:
            response = await client.chat.completions.create(
                model=_DEFAULT_MODEL,
                messages=[
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": user_message},
                ],
                max_tokens=2048,
                temperature=0.2,
                response_format={"type": "json_object"},
            )
            break
        except _RETRYABLE as exc:
            last_exc = exc
            if attempt == _MAX_ATTEMPTS:
                logger.error("llm_api_error", error=str(exc), attempt=attempt, final=True)
                raise LLMProcessingError(f"Falha na chamada à API Gemini após {attempt} tentativas: {exc}") from exc
            backoff_s = 2 ** attempt  # 2s, 4s
            logger.warning("llm_retry", attempt=attempt, error=str(exc), backoff_s=backoff_s)
            await asyncio.sleep(backoff_s)
        except Exception as exc:
            logger.error("llm_api_error", error=str(exc), retryable=False)
            raise LLMProcessingError(f"Falha na chamada à API Gemini: {exc}") from exc

    assert response is not None

    raw_text: str = response.choices[0].message.content or ""
    usage = response.usage
    logger.info(
        "llm_response_received",
        output_chars=len(raw_text),
        prompt_tokens=getattr(usage, "prompt_tokens", None),
        completion_tokens=getattr(usage, "completion_tokens", None),
    )

    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError:
        cleaned = _strip_markdown_fences(raw_text)
        try:
            data = json.loads(cleaned)
        except json.JSONDecodeError as exc:
            logger.error("llm_json_parse_failed", raw=raw_text[:300])
            raise LLMProcessingError(f"Resposta não é JSON válido: {exc}") from exc

    _validate_structure(data)
    logger.info("llm_processing_done", orgao=data.get("logo_orgao_tag"))
    return data


async def processar_multiplas_imagens_noticia(
    imagens: list[tuple[bytes, str]],
) -> dict[str, Any]:
    """
    Variante multi-imagem: recebe N prints/fotos da MESMA notícia e retorna
    o dict do carrossel analisando todos juntos como contexto único.

    Args:
        imagens: lista de (image_bytes, mime_type) — ordem de envio pelo usuário.

    Raises:
        EnvironmentError: GEMINI_API_KEY não definida.
        LLMProcessingError: resposta inválida ou JSON malformado.
        ValueError: lista vazia.
    """
    if not imagens:
        raise ValueError("Lista de imagens vazia.")

    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        raise EnvironmentError("GEMINI_API_KEY não definida no ambiente.")

    client = AsyncOpenAI(
        api_key=api_key,
        base_url=_GEMINI_BASE_URL,
        default_headers={
            "HTTP-Referer": "https://instagram.com/TUDOPARAFISCALECONTROLE",
            "X-Title": "SunAndMoon",
        },
    )

    cta_estilo     = random.choice(_CTA_ESTILOS)
    legenda_estilo = random.choice(_LEGENDA_ESTILOS)

    logger = log.bind(
        n_imagens=len(imagens), model=_DEFAULT_MODEL,
        cta_estilo=cta_estilo, legenda_estilo=legenda_estilo,
    )
    logger.info("llm_multi_image_processing_start")

    # Monta o bloco de texto com instruções de análise multi-imagem
    user_text = (
        f"CTA_ESTILO={cta_estilo}\n"
        f"LEGENDA_ESTILO={legenda_estilo}\n\n"
        f"Você receberá {len(imagens)} imagem(ns) relacionadas à mesma notícia. "
        "Analise TODAS as imagens juntas e trate-as como parte de um único contexto. "
        "Regras obrigatórias:\n"
        "- Nunca analisar apenas uma imagem isoladamente\n"
        "- Cada imagem pode conter parte da informação — combine textos, prints e manchetes\n"
        "- Cruzar informações entre as imagens; evitar repetir informações duplicadas\n"
        "- Identificar o tema central em comum e entender a ordem lógica dos acontecimentos\n"
        "- Extrair contexto completo antes de gerar o JSON\n\n"
        "Com base em TODAS as imagens acima, gere o JSON do carrossel seguindo "
        "as regras do system prompt. Se as imagens não contiverem notícia fiscal "
        "relevante, retorne logo_orgao_tag='desconhecido' e demais campos null."
    )

    # Constrói o array de content com o texto + todas as imagens
    content: list[dict] = [{"type": "text", "text": user_text}]
    for img_bytes, mime in imagens:
        b64 = base64.b64encode(img_bytes).decode("ascii")
        content.append({
            "type": "image_url",
            "image_url": {"url": f"data:{mime};base64,{b64}"},
        })

    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user",   "content": content},
    ]

    _MAX_ATTEMPTS = 3
    _RETRYABLE = (APIConnectionError, APITimeoutError, RateLimitError, InternalServerError)
    response = None

    for attempt in range(1, _MAX_ATTEMPTS + 1):
        try:
            response = await client.chat.completions.create(
                model=_DEFAULT_MODEL,
                messages=messages,
                max_tokens=4096,
                temperature=0.2,
                response_format={"type": "json_object"},
            )
            break
        except _RETRYABLE as exc:
            if attempt == _MAX_ATTEMPTS:
                logger.error("llm_api_error", error=str(exc), attempt=attempt, final=True)
                raise LLMProcessingError(f"Falha na API após {attempt} tentativas: {exc}") from exc
            backoff_s = 2 ** attempt
            logger.warning("llm_retry", attempt=attempt, error=str(exc), backoff_s=backoff_s)
            await asyncio.sleep(backoff_s)
        except Exception as exc:
            logger.error("llm_api_error", error=str(exc), retryable=False)
            raise LLMProcessingError(f"Falha na API: {exc}") from exc

    assert response is not None
    raw_text: str = response.choices[0].message.content or ""
    usage = response.usage
    logger.info(
        "llm_multi_image_response_received",
        output_chars=len(raw_text),
        prompt_tokens=getattr(usage, "prompt_tokens", None),
        completion_tokens=getattr(usage, "completion_tokens", None),
    )

    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError:
        cleaned = _strip_markdown_fences(raw_text)
        try:
            data = json.loads(cleaned)
        except json.JSONDecodeError as exc:
            logger.error("llm_json_parse_failed", raw=raw_text[:300])
            raise LLMProcessingError(f"Resposta não é JSON válido: {exc}") from exc

    _validate_structure(data)
    logger.info("llm_multi_image_processing_done", orgao=data.get("logo_orgao_tag"))
    return data


async def processar_imagem_noticia(
    image_bytes: bytes,
    mime_type: str = "image/jpeg",
) -> dict[str, Any]:
    """
    Variante multimodal de processar_texto_noticia: aceita uma imagem (print de
    notícia, screenshot, foto de jornal) e retorna o dict do carrossel.

    O modelo de visão extrai o texto E gera o JSON na mesma chamada — não há
    etapa separada de OCR. Reusa o SYSTEM_PROMPT e os estilos sorteados.

    Args:
        image_bytes:  conteúdo binário da imagem
        mime_type:    "image/jpeg", "image/png", "image/webp"

    Raises:
        EnvironmentError: GEMINI_API_KEY não definida.
        LLMProcessingError: resposta inválida ou JSON malformado.
    """
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        raise EnvironmentError("GEMINI_API_KEY não definida no ambiente.")

    client = AsyncOpenAI(
        api_key=api_key,
        base_url=_GEMINI_BASE_URL,
        default_headers={
            "HTTP-Referer": "https://instagram.com/TUDOPARAFISCALECONTROLE",
            "X-Title": "SunAndMoon",
        },
    )

    cta_estilo     = random.choice(_CTA_ESTILOS)
    legenda_estilo = random.choice(_LEGENDA_ESTILOS)

    logger = log.bind(
        image_bytes=len(image_bytes), mime_type=mime_type, model=_DEFAULT_MODEL,
        cta_estilo=cta_estilo, legenda_estilo=legenda_estilo,
    )
    logger.info("llm_image_processing_start")

    image_b64 = base64.b64encode(image_bytes).decode("ascii")
    data_url  = f"data:{mime_type};base64,{image_b64}"

    user_text = (
        f"CTA_ESTILO={cta_estilo}\n"
        f"LEGENDA_ESTILO={legenda_estilo}\n\n"
        "A imagem abaixo é um print/foto/screenshot de uma notícia sobre concurso "
        "público fiscal (SEFAZ, ISS, Receita Federal ou BACEN). Leia todo o texto "
        "visível na imagem e gere o JSON do carrossel seguindo as regras do system "
        "prompt. Se a imagem não contiver notícia fiscal relevante, retorne um JSON "
        "com logo_orgao_tag='desconhecido' e os demais campos null."
    )

    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user",   "content": [
            {"type": "text",      "text": user_text},
            {"type": "image_url", "image_url": {"url": data_url}},
        ]},
    ]

    _MAX_ATTEMPTS = 3
    _RETRYABLE = (APIConnectionError, APITimeoutError, RateLimitError, InternalServerError)
    response = None

    for attempt in range(1, _MAX_ATTEMPTS + 1):
        try:
            response = await client.chat.completions.create(
                model=_DEFAULT_MODEL,
                messages=messages,
                max_tokens=4096,
                temperature=0.2,
                response_format={"type": "json_object"},
            )
            break
        except _RETRYABLE as exc:
            if attempt == _MAX_ATTEMPTS:
                logger.error("llm_api_error", error=str(exc), attempt=attempt, final=True)
                raise LLMProcessingError(f"Falha na API após {attempt} tentativas: {exc}") from exc
            backoff_s = 2 ** attempt
            logger.warning("llm_retry", attempt=attempt, error=str(exc), backoff_s=backoff_s)
            await asyncio.sleep(backoff_s)
        except Exception as exc:
            logger.error("llm_api_error", error=str(exc), retryable=False)
            raise LLMProcessingError(f"Falha na API: {exc}") from exc

    assert response is not None
    raw_text: str = response.choices[0].message.content or ""
    usage = response.usage
    logger.info(
        "llm_image_response_received",
        output_chars=len(raw_text),
        prompt_tokens=getattr(usage, "prompt_tokens", None),
        completion_tokens=getattr(usage, "completion_tokens", None),
    )

    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError:
        cleaned = _strip_markdown_fences(raw_text)
        try:
            data = json.loads(cleaned)
        except json.JSONDecodeError as exc:
            logger.error("llm_json_parse_failed", raw=raw_text[:300])
            raise LLMProcessingError(f"Resposta não é JSON válido: {exc}") from exc

    _validate_structure(data)
    logger.info("llm_image_processing_done", orgao=data.get("logo_orgao_tag"))
    return data


_DEDUP_PROMPT = """\
Você é um sistema de detecção de notícias duplicadas.

Sua função NÃO é escrever notícias.
Sua função é identificar se uma notícia já foi processada anteriormente.

Regras:
- Considere manchetes diferentes sobre o mesmo evento como possível duplicata
- Compare contexto, pessoas, local, data e assunto
- Ignore pequenas mudanças de texto
- Identifique reescritas da mesma notícia de portais diferentes
- Permita notícias parecidas APENAS se forem eventos realmente diferentes
- Seja conservador: prefira bloquear do que deixar duplicata passar

Critérios de duplicidade:
- Mesmo acontecimento principal
- Mesmas pessoas ou órgão envolvido
- Mesmo local
- Mesma data ou período
- Mesma narrativa central
- Fatos equivalentes mesmo com linguagem diferente

Retorne APENAS o objeto JSON, sem texto adicional:
{"duplicada": true|false, "similaridade": 0.0-1.0, "motivo": "<razão curta>", "acao": "ignorar"|"publicar"}
"""


async def verificar_duplicata(
    texto_novo: str,
    historico: list[dict],
) -> tuple[bool, float, str]:
    """
    Verifica se o texto_novo já foi publicado com base no histórico recente.

    Retorna (is_duplicata, similaridade, motivo).
    Em caso de erro da API, retorna (False, 0.0, '') — falha aberta.
    """
    if not historico:
        return False, 0.0, ""

    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        return False, 0.0, ""

    client = AsyncOpenAI(
        api_key=api_key,
        base_url=_GEMINI_BASE_URL,
        default_headers={
            "HTTP-Referer": "https://instagram.com/TUDOPARAFISCALECONTROLE",
            "X-Title": "SunAndMoon",
        },
    )

    # Formata histórico como lista numerada compacta para o LLM
    historico_fmt = "\n".join(
        f"{i+1}. [{h['data'][:10]}] {h['orgao'].upper()} — {h['titulo']} {h['subtitulo']} | {h['resumo']}"
        for i, h in enumerate(historico)
    )

    user_msg = (
        f"<HISTORICO_PUBLICADO>\n{historico_fmt}\n</HISTORICO_PUBLICADO>\n\n"
        f"<NOTICIA_NOVA>\n{texto_novo[:3000]}\n</NOTICIA_NOVA>\n\n"
        "A notícia nova já foi publicada? Retorne apenas o JSON."
    )

    try:
        resp = await client.chat.completions.create(
            model=_DEFAULT_MODEL,
            messages=[
                {"role": "system", "content": _DEDUP_PROMPT},
                {"role": "user",   "content": user_msg},
            ],
            max_tokens=120,
            temperature=0,
            response_format={"type": "json_object"},
        )
        raw = (resp.choices[0].message.content or "").strip()
        data = json.loads(_strip_markdown_fences(raw))
        is_dup    = bool(data.get("duplicada", False))
        sim       = float(data.get("similaridade", 0.0))
        motivo    = str(data.get("motivo", ""))[:200]
        log.info("dedup_check", duplicada=is_dup, similaridade=sim, motivo=motivo)
        return is_dup, sim, motivo
    except Exception as exc:
        log.warning("dedup_check_falhou", error=str(exc))
        return False, 0.0, ""


_PROMOCAO_PROMPT = """\
Você é um classificador binário. Lê um texto de notícia sobre concursos e decide
se ele é PROPAGANDA/PROMOÇÃO de cursos preparatórios (Estratégia Concursos ou
Gran Cursos), em vez de informação factual sobre o concurso em si.

Critérios:
- "promo" → texto cuja função principal é elogiar, promover ou vender cursos
  do Estratégia/Gran. Inclui reviews de curso, anúncios de promoção, "venha
  estudar com a gente", publi-posts pagos.
- "factual" → texto que informa sobre o concurso (autorização, edital, banca,
  vagas, salário, prazo), MESMO que cite Estratégia ou Gran como fonte ou autor.

Na dúvida, responda "factual".

Responda APENAS com JSON: {"classe": "promo"|"factual", "motivo": "<curto>"}
"""


async def is_promocao_concorrente(texto: str) -> tuple[bool, str]:
    """
    Classifica se um texto de notícia é apenas promoção/elogio dos cursos
    Estratégia ou Gran (e portanto deve ser pulado pelo pipeline).

    Retorna (True, motivo) se for promo, (False, '') se for factual.
    Em qualquer erro (API, parse), retorna (False, '') — falha aberta para
    não bloquear o pipeline por uma classificação que não saiu.
    """
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        return False, ""

    client = AsyncOpenAI(
        api_key=api_key,
        base_url=_GEMINI_BASE_URL,
        default_headers={
            "HTTP-Referer": "https://instagram.com/TUDOPARAFISCALECONTROLE",
            "X-Title": "SunAndMoon",
        },
    )

    try:
        resp = await client.chat.completions.create(
            model=_DEFAULT_MODEL,
            messages=[
                {"role": "system", "content": _PROMOCAO_PROMPT},
                {"role": "user",   "content": texto[:4000]},
            ],
            max_tokens=80,
            temperature=0,
            response_format={"type": "json_object"},
        )
        raw = (resp.choices[0].message.content or "").strip()
        data = json.loads(_strip_markdown_fences(raw))
        is_promo = (data.get("classe", "factual") == "promo")
        motivo   = str(data.get("motivo", ""))[:200]
        if is_promo:
            log.info("filtro_promocao_bloqueou", motivo=motivo)
        return is_promo, motivo
    except Exception as exc:  # noqa: BLE001
        log.warning("filtro_promocao_falhou", error=str(exc))
        return False, ""
