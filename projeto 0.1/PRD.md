# PRD — SunAndMoon

**Pipeline de ingestão e geração de conteúdo para a conta Instagram [@TUDOPARAFISCALECONTROLE](https://instagram.com/TUDOPARAFISCALECONTROLE).**

Transforma notícias sobre concursos públicos fiscais (SEFAZ, Receita Federal, BACEN, ISS municipais, etc.) em carrosséis prontos para publicação, com processamento automatizado via LLM e renderização via templates HTML.

---

## 1. Visão geral

**Entrada:** URLs de portais de concursos, feeds RSS do Google News, ou (futuro) texto direto / imagens.
**Saída:** 2-3 slides PNG (1080×1350) + legenda sugerida, postados automaticamente em canais Discord.

O sistema opera em dois modos:

| Modo | Disparo | Uso |
|---|---|---|
| **Sol** | Sob demanda — comando Discord `!extrair <url>` ou CLI `python main.py --url <url>` | Processar uma notícia específica no momento que o operador quiser |
| **Lua** | Daemon com scheduler (APScheduler, default 15min) | Varredura contínua de portais e RSS, deduplicação e publicação automática |

Ambos os modos compartilham o mesmo núcleo de extração, processamento e renderização.

---

## 2. Arquitetura

```
 ┌─────────────────────────────────────────────────────────────┐
 │                     Fontes de dados                          │
 │  ┌─────────────────┐            ┌─────────────────────────┐ │
 │  │ WATCHED_URLS    │            │ RSS_DOMAINS             │ │
 │  │ (Playwright)    │            │ (Google News RSS)       │ │
 │  └────────┬────────┘            └───────────┬─────────────┘ │
 └───────────┼────────────────────────────────┼────────────────┘
             │                                │
             └────────┬───────────────────────┘
                      ▼
            ┌──────────────────────┐
            │  Fase 1 — Ingestão   │  extractor.py + rss_reader.py
            │  Filtros fiscais     │  scheduler.py (Modo Lua)
            │  Dedupe (SQLite)     │  database.py
            └──────────┬───────────┘
                       ▼
            ┌──────────────────────┐
            │  Fase 2 — LLM        │  llm_processor.py
            │  Groq + Llama 3.3    │  (retry 3× backoff expo)
            │  JSON estruturado    │
            └──────────┬───────────┘
                       ▼
            ┌──────────────────────┐
            │  Fase 3 — Render     │  image_renderer.py
            │  Jinja2 → Playwright │  + 3 registries de assets
            │  2-3 PNGs            │
            └──────────┬───────────┘
                       ▼
            ┌──────────────────────┐
            │   Discord Bot        │  discord_bot.py
            │   !extrair (Sol)     │
            │   post_lua (Lua)     │
            └──────────────────────┘
```

---

## 3. Fase 1 — Ingestão

### 3.1 Fontes

- **`WATCHED_URLS`** — páginas de índice/listagem varridas via Playwright headless (Chromium com stealth). O extrator coleta `<a>` internos, filtra pelo tamanho mínimo de slug (15 chars), e abre cada artigo individualmente.
- **`RSS_DOMAINS`** — domínios buscados via Google News RSS (`https://news.google.com/rss/search?q=site:{domain}`). Usado para portais que bloqueiam Playwright direto (403/Cloudflare/DataDome).

### 3.2 Filtros aplicados em ordem

1. **Palavra-chave fiscal** — URL ou texto deve conter pelo menos uma de: `sefaz`, `secretaria da fazenda`, `receita federal`, `auditor-fiscal`, `banco central`, `bacen`, `iss `, `imposto sobre serviços`, `fiscal de tributos`, `analista tributário`, etc. Lista completa em [scheduler.py:44-52](scheduler.py#L44-L52) (`_FISCAL_KEYWORDS`).
2. **Data mínima** — via `MIN_DATE`. Extrai data tanto do path da URL (padrões `/YYYY/MM/DD/`, `/DD/MM/YYYY/`) quanto de meta tags (`article:published_time`, JSON-LD, `og:updated_time`). Artigos mais antigos são descartados.
3. **Deduplicação por URL** — `SELECT 1 FROM processadas WHERE url = ?` antes de baixar; e check adicional após redirects.
4. **Filtro fiscal pós-extração** — se o texto extraído não casa com `_FISCAL_KEYWORDS`, descarta mesmo que a URL tenha passado.

### 3.3 Extração (Playwright)

- `headless=True`, Chromium, `playwright-stealth` aplicado para contornar bot detection.
- `PLAYWRIGHT_TIMEOUT_MS` (default 30.000ms).
- 3 tentativas com backoff exponencial de 5s em erros transitórios.
- Detecção de bloqueio via padrões regex (Cloudflare, DataDome, CAPTCHA). Se detectado, marca falha (sem retry infinito).
- Seletor principal via `ARTICLE_SELECTOR` (default `article`); elementos de ruído removidos via `EXCLUDE_SELECTORS` (header, footer, nav, etc.).
- Fallback: se o seletor não casa, extrai `document.body.innerText` inteiro (aceitando ruído).

### 3.4 Schema do banco

Arquivo: `noticias.db` (caminho via `DB_PATH`). Migração in-place em `init_db()` — colunas novas são adicionadas sem dropar a tabela.

```sql
CREATE TABLE processadas (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  url          TEXT    NOT NULL UNIQUE,
  texto        TEXT,
  publicado_em DATETIME,                    -- da meta tag ou URL
  capturado_em DATETIME NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
  modo         TEXT    NOT NULL CHECK(modo IN ('sol', 'lua')),
  erro         TEXT,                        -- None em sucesso
  payload_json TEXT                         -- JSON gerado na Fase 2
);
CREATE INDEX idx_processadas_url ON processadas(url);
CREATE INDEX idx_processadas_capturado ON processadas(capturado_em);
```

| Coluna | Observações |
|---|---|
| `publicado_em` | Permite filtro temporal e ordenação por data de publicação real, não só de coleta |
| `erro` | Diagnóstico de falha — preenchido por `update_error()` após falhas de LLM/render; NULL em sucesso |
| `payload_json` | JSON retornado pela Fase 2 — permite reprocessar render sem refazer LLM, e auditar saídas do modelo |

### 3.5 Contrato — `ExtractionResult`

Dataclass em [models.py](models.py):

```python
@dataclass
class ExtractionResult:
    url: str
    modo: Literal["sol", "lua"]
    texto: str | None = None
    publicado_em: datetime | None = None
    capturado_em: datetime = field(default_factory=lambda: datetime.now(tz=timezone.utc))
    erro: str | None = None
    payload_json: str | None = None

    @property
    def success(self) -> bool:
        return self.erro is None and self.texto is not None
```

---

## 4. Fase 2 — Processamento LLM

### 4.1 Provedor atual

- **API:** Groq (`https://api.groq.com`) via `groq.AsyncGroq`.
- **Modelo:** `llama-3.3-70b-versatile`.
- **Key:** `GROQ_API_KEY` (obrigatória em modo daemon; validada no startup).

> Decisão pragmática. O PRD original (Fase 2, agora consolidado aqui) previa Claude Sonnet 4.6 via Anthropic, mas o projeto migrou para Groq pela tier gratuita e baixa latência. Trocar de volta para Anthropic é trivial (swap do client); o prompt é agnóstico.

### 4.2 Prompt

Prompt único, estático, definido em [llm_processor.py:25-105](llm_processor.py#L25-L105) (`SYSTEM_PROMPT`). Parâmetros: `max_tokens=1024`, `temperature=0.2`.

**Regras principais do prompt:**

- Retornar **apenas** o objeto JSON, sem markdown nem texto extra.
- Chaves de topo obrigatórias: `logo_orgao_tag`, `slide_1`, `slide_2`, `slide_3`, `legenda`.
- `slide_2.resumo` é **sempre** preenchido (regra forte).
- Para `status`, `banca`, `vagas`, `cargo`, `salario`, `requisito`:
  1. Extrair do texto se presente.
  2. Se o texto não tem, **mas for concurso consolidado conhecido** (SEFAZ qualquer estado, Receita Federal, BACEN, ISS de capitais), o modelo **pode** usar conhecimento histórico para preencher valores plausíveis (ex: "Auditor Fiscal — SEFAZ, salário histórico R$ 20-40k").
  3. Caso contrário, usar `null`.
- **Nunca** usar a string `"A definir"` — só `null`.
- `titulo_evento` deve descrever o **fato** (ex: "AUTORIZADO! 200 VAGAS CONFIRMADAS"), nunca genericamente ("NOVO CONCURSO").
- `logo_orgao_tag` em snake_case (`sefaz_ba`, `receita_federal`, `bacen`) — precisa casar com chave do `logo_registry.py`.

> **Divergência intencional em relação ao PRD original:** o PRD_Fase2 proibia o modelo de "inventar" dados. A versão atual permite preenchimento baseado em conhecimento histórico de editais consolidados. A decisão visa gerar slides mais ricos (que são o produto final) ao custo de aceitar dados plausíveis mas não extraídos. Para iterações na qualidade desses textos, ver seção 9 (Roadmap).

### 4.3 JSON de saída

```json
{
  "logo_orgao_tag": "sefaz_ba",
  "slide_1": {
    "orgao_nome": "SEFAZ BAHIA",
    "titulo_evento": "AUTORIZADO COM 200 VAGAS",
    "subtitulo": "Confira mais informações sobre o concurso:"
  },
  "slide_2": {
    "resumo": "A SEFAZ Bahia teve o concurso autorizado com 200 vagas para Auditor Fiscal e Agente de Tributos.",
    "status": "Autorizado",
    "banca": null,
    "vagas": "100 Auditor + 100 Agente = 200 vagas",
    "cargo": "Auditor Fiscal\nAgente de Tributos",
    "salario": "Auditor: até R$ 38,5k\nAgente: até R$ 27,5k",
    "requisito": "Nível Superior"
  },
  "slide_3": {
    "cta_texto": "Quer ser aprovado na SEFAZ Bahia?",
    "cta_acao": "não perca nenhuma atualização."
  },
  "legenda": "🚨 AUTORIZADO COM 200 VAGAS\n\nA SEFAZ Bahia...\n\n📌 Status: Autorizado\n...\n\n@TUDOPARAFISCALECONTROLE"
}
```

### 4.4 Retry e erros

Loop em [llm_processor.py](llm_processor.py): 3 tentativas com backoff exponencial (2s → 4s → 8s).

| Exceção | Retryable? |
|---|---|
| `APIConnectionError`, `APITimeoutError`, `RateLimitError`, `InternalServerError` | ✅ sim |
| `AuthenticationError`, `BadRequestError`, `NotFoundError`, `UnprocessableEntityError` | ❌ não (falha imediata) |

Ao final (sucesso ou falha total), o JSON validado é gravado via `update_payload(url, json)`, ou a mensagem de erro via `update_error(url, erro)`.

---

## 5. Fase 3 — Renderização de slides

### 5.1 Templates

Arquivos Jinja2 em [assets/templates/](assets/templates/):

- **`slide1.html`** — capa (background por órgão, logo, título do evento). Sempre gerado.
- **`slide2.html`** — resumo + CTA. Sempre gerado.
- **`slide3.html`** — card com detalhes (status, banca, vagas, cargo, salário, requisito). **Só gerado** se houver ≥3 campos preenchidos ([image_renderer.py:134-135](image_renderer.py#L134-L135)).

Dimensões fixas: **1080×1350px** (formato vertical Instagram). Renderização via Playwright `page.screenshot()`.

### 5.2 Registries de assets

Todos em snake_case, lookup por `logo_orgao_tag`:

| Registry | Arquivo | Cobertura | Fallback |
|---|---|---|---|
| **Logos** | [logo_registry.py](logo_registry.py) | 34 tags (27 SEFAZ + Receita/BACEN + 10 ISS municipais + aliases) | `logo_iss_default.jpg` |
| **Backgrounds** | [background_registry.py](background_registry.py) | 16 imagens (bandeiras/fundos por estado + federal) | `bg_federal.jpg` |
| **Carteiras** | [carteira_registry.py](carteira_registry.py) | Card de identificação funcional no slide 1 | `carteira_rfb_1.jpg`; BACEN explicitamente **não** exibe |

**Convenção de arquivo de logo:** `logo_<tag>.<ext>` (snake_case, ASCII, sem espaços). Para adicionar novo logo: salvar arquivo no padrão, adicionar entrada em `_REGISTRY`, verificar com `list_missing_logos()`. Detalhes em [assets/logos/NOMES_DOS_ARQUIVOS.md](assets/logos/NOMES_DOS_ARQUIVOS.md).

### 5.3 Fontes

Plus Jakarta Sans + Inter (400/700/800/900). **Embutidas em base64** no HTML em render time (`_font_face_css()`) para consistência visual sem depender de cache/network.

### 5.4 Truncamento defensivo

Limites por campo em [image_renderer.py](image_renderer.py) (`_TEXT_LIMITS`). Se o LLM ignorar as regras de tamanho do prompt, o renderer trunca em palavra completa, adiciona `…`, e loga warning (`event="render_text_truncated"`). Não falha — apenas ajusta.

| Campo | Limite |
|---|---|
| `orgao_nome` | 30 |
| `titulo_evento` | 45 |
| `resumo` | 280 |
| `cargo`, `salario` | 60 cada |
| `status`, `banca`, `vagas`, `requisito` | 40 cada |
| `cta_texto` | 60 |

### 5.5 Output

PNGs gravados em `output/<url_slug>/slide{1,2,3}.png`. O slug vem da URL (regex `[^a-z0-9]` → `_`, últimos 50 chars).

---

## 6. Integração Discord

### 6.1 Bot

- Framework: `discord.py 2.3.2` com `commands.Bot` e `intents.message_content = True`.
- Prefixo: `!`.
- `DISCORD_TOKEN` obrigatório em daemon com discord habilitado.
- `DISCORD_CHANNEL_ID` aceita **múltiplos IDs separados por vírgula** — modo Lua posta em todos, Modo Sol só aceita comandos em canais listados.

### 6.2 Comandos

| Comando | Canal permitido | O que faz |
|---|---|---|
| `!extrair <url>` | Canais em `DISCORD_CHANNEL_ID` | Modo Sol — extrai, processa (LLM), renderiza, envia slides + legenda |
| `!status` | Qualquer canal | Mostra estado amigável do serviço via `systemctl status` + parse do journald |
| `!limpar` | Canais em `DISCORD_CHANNEL_ID` | Apaga mensagens do bot e comandos no canal (requer permissão de mod) |

### 6.3 Modo Lua — postagem automática

Ao final do pipeline, `post_lua_result(result)` ([discord_bot.py:334](discord_bot.py#L334)) itera sobre `DISCORD_CHANNEL_IDS` e envia os slides + legenda em cada canal. Falhas silenciosas são logadas (ex: canal inválido).

### 6.4 Execução em thread separada

Playwright não roda no mesmo event loop do `discord.py` (conflito no WSL2). Extração e renderização são despachadas para um `ThreadPoolExecutor` de 4 workers ([discord_bot.py:36](discord_bot.py#L36)). Cada thread chama `asyncio.run()` com seu próprio loop.

---

## 7. Tech stack

### 7.1 Runtime

- **Python** 3.11+ (desenvolvido e testado em 3.12).
- **OS** Linux (Ubuntu 22.04 / WSL2).
- **Browser** Chromium (instalado via `playwright install chromium`).

### 7.2 Dependências

Ver [requirements.txt](requirements.txt). Versões exatas instaladas:

| Pacote | Versão | Função |
|---|---|---|
| `playwright` | 1.44.0 | Browser automation (extração + screenshot de slides) |
| `playwright-stealth` | 2.0.3 | Contorno de bot detection |
| `aiosqlite` | 0.20.0 | SQLite assíncrono |
| `apscheduler` | 3.10.4 | Scheduler do Modo Lua |
| `discord.py` | 2.3.2 | Bot Discord |
| `python-dotenv` | 1.0.1 | Carrega `.env` |
| `structlog` | 24.1.0 | Logging JSON estruturado |
| `python-dateutil` | 2.9.0 | Parse de datas |
| `feedparser` | 6.0.11 | RSS do Google News |
| `groq` | 1.2.0 | Cliente LLM |
| `jinja2` | 3.1.6 | Templates HTML dos slides |

### 7.3 Instalação

```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
playwright install chromium
playwright install-deps chromium    # libs de sistema no Ubuntu
cp .env.example .env                # editar com os valores reais
```

### 7.4 Estrutura de diretórios

```
projeto 0.1/
├── .env / .env.example
├── .venv/
├── PRD.md / CLAUDE.md              ← esta doc
├── requirements.txt
├── main.py                         ← entrypoint CLI + daemon
├── extractor.py                    ← Playwright + parsing
├── rss_reader.py                   ← Google News RSS
├── scheduler.py                    ← lua_job + APScheduler
├── discord_bot.py                  ← bot + comandos
├── llm_processor.py                ← Groq + prompt
├── image_renderer.py               ← Jinja2 + screenshot
├── database.py                     ← SQLite + migração
├── models.py                       ← ExtractionResult
├── logo_registry.py
├── background_registry.py
├── carteira_registry.py
├── assets/
│   ├── logos/        (logo_<tag>.<ext>)
│   ├── backgrounds/  (bg_<tag>.jpg)
│   ├── carteiras/
│   ├── fonts/        (Plus Jakarta + Inter TTF)
│   └── templates/    (slide1/2/3.html)
├── output/           (slides renderizados)
├── noticias.db       (runtime)
└── sunandmoon.service
```

---

## 8. Variáveis de ambiente

| Chave | Tipo | Default | Obrigatória | Uso |
|---|---|---|---|---|
| `GROQ_API_KEY` | str | — | ✅ em daemon | Autenticação Groq |
| `DISCORD_TOKEN` | str | — | ✅ em daemon c/ discord | Bot Discord |
| `DISCORD_CHANNEL_ID` | str (CSV de ints) | — | ✅ em daemon c/ discord | IDs dos canais (pode ser múltiplos) |
| `WATCHED_URLS` | JSON array | `[]` | não | URLs de índice varridas por Playwright |
| `RSS_DOMAINS` | JSON array | `[]` | não | Domínios buscados via Google News RSS |
| `POLL_INTERVAL_MINUTES` | int | `15` | não | Frequência do `lua_job` |
| `MIN_DATE` | str (YYYY-MM-DD) | hoje | não | Ignora artigos publicados antes dessa data |
| `LUA_RUN_ON_START` | bool | `false` | não | Se `true`, dispara `lua_job` imediatamente no boot (em vez de esperar o primeiro tick) |
| `PLAYWRIGHT_TIMEOUT_MS` | int | `30000` | não | Timeout de navegação |
| `ARTICLE_SELECTOR` | CSS selector | `article` | não | Seletor do elemento principal no extrator |
| `EXCLUDE_SELECTORS` | JSON array | `[]` | não | Seletores a remover antes de extrair texto |
| `DB_PATH` | str | `noticias.db` | não | Caminho do SQLite |
| `SERVICE_NAME` | str | `sunandmoon` | não | Nome do serviço systemd usado pelo `!status` |
| `LOG_LEVEL` | str | `INFO` | não | `DEBUG`/`INFO`/`WARNING`/`ERROR` |

**Validação no startup:** `main._validate_env()` falha com `sys.exit(1)` se alguma obrigatória estiver faltando ou se JSON/int estiverem malformados.

---

## 9. Operação

### 9.1 Systemd

Unit instalado em `/etc/systemd/system/sunandmoon.service` (cópia local em [sunandmoon.service](sunandmoon.service)). Aponta para o caminho real do projeto; `ExecStart` citado com aspas por conter espaço.

```ini
[Service]
Type=simple
User=nicolas
WorkingDirectory=/home/nicolas/projetos/projeto 0.1
ExecStart="/home/nicolas/projetos/projeto 0.1/start.sh"
Restart=on-failure
RestartSec=10
```

**Aplicar mudanças no unit:**

```bash
sudo cp "/home/nicolas/projetos/projeto 0.1/sunandmoon.service" /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl restart sunandmoon
systemctl status sunandmoon --no-pager
```

### 9.2 Logs

`structlog` JSON → stdout → journald. Consultar:

```bash
journalctl -u sunandmoon -f                           # tail ao vivo
journalctl -u sunandmoon --since "10 min ago"         # recente
journalctl -u sunandmoon -o cat | jq 'select(.level=="error")'   # só erros
```

Eventos importantes: `lua_scanning_section`, `lua_new_article`, `llm_retry`, `llm_failed`, `render_text_truncated`, `shutdown_starting`, `shutdown_complete`.

### 9.3 Graceful shutdown

`SIGTERM` (ou `systemctl stop`) dispara shutdown ordenado em [main.run_daemon](main.py):

1. Scheduler para de aceitar jobs novos e aguarda os em andamento (timeout 30s).
2. Bot Discord fecha conexão (`bot.close()`, timeout 10s).
3. `ThreadPoolExecutor` drena (sem cancelar — evita Chromium órfão).
4. Log final `shutdown_complete`.

### 9.4 Backup do DB antes de migrações

`init_db()` aplica migração in-place via `ALTER TABLE ADD COLUMN` — nunca drop. Mesmo assim, ao mudar schema significativo, copiar o DB primeiro:

```bash
cp noticias.db "noticias.db.bak.$(date +%s)"
```

---

## 10. Roadmap

Ordenado por valor percebido / custo. Nenhum implementado ainda.

### 10.1 Aceitar texto direto via Discord

**Caso de uso:** notícias recebidas em grupos de WhatsApp/Telegram, emails ou transcrição manual, onde não há URL. Também utilitário para reprocessar textos corrigidos à mão.

**Implementação esperada:**

- Novo comando `!texto <conteúdo>` (ou `!carrossel <conteúdo>`) em [discord_bot.py](discord_bot.py).
- Pula Fase 1 — chama direto `processar_texto_noticia(conteudo)` + `render_slides(copy, slug)`.
- Slug pode ser timestamp + hash curto do conteúdo: `texto_20260422_abc123`.
- Persistir no DB com `modo='sol'` e `url='texto://' + slug` (marcador sintético).
- Esforço estimado: 1 ciclo curto (~30-50 linhas).

### 10.2 Instagram — acompanhar perfis

**Caso de uso:** monitorar contas concorrentes/complementares (ex: outras páginas de concursos) e usar posts novos como trigger.

**Opções técnicas:**

- **Graph API (oficial)** — requer conta Business + revisão de permissões. Estável mas burocrática.
- **Instaloader / instagram_private_api (scraping)** — funciona sem aprovação, risco de bloqueio de conta.
- **IFTTT / Zapier como bridge** — Instagram → webhook → daemon. Menos integrado mas robusto.

**Integração:**

- Novo tipo de fonte: `INSTAGRAM_PROFILES` (lista de usernames).
- Módulo `instagram_reader.py` análogo ao `rss_reader.py`, com `fetch_profile_posts(username)` retornando tuplas `(post_id, caption, image_urls, published_at)`.
- Caption do post vira `texto_bruto` para a Fase 2.
- Como o texto do Instagram tende a ser curto e já formatado, pode valer criar uma **variante do prompt** específica.

### 10.3 Instagram — aceitar print/screenshot

**Caso de uso:** usuário envia imagem de notícia no Discord (print de site, foto de tela de TV, etc.) e o bot extrai texto e gera carrossel.

**Opções técnicas:**

- **Tesseract** (local, gratuito) — qualidade OK para prints limpos, ruim em foto com perspectiva.
- **Vision LLM** (Groq, Anthropic, OpenAI) — caro mas robusto; já temos cliente Groq.
- **Amazon Textract / Google Vision** — melhor qualidade, custo por chamada.

**Integração:**

- Hook em `on_message` do `discord.py` detecta attachment de imagem.
- Pipeline: download → OCR → `processar_texto_noticia(texto_ocr)` → render.
- Opcional: se o texto OCR for ruim (heurística de confiança ou tamanho), pedir para o usuário enviar o texto puro.

### 10.4 Melhorar geração de texto dos slides

Iteração contínua no prompt. Pontos de atenção:

- **Legenda** — hoje é template rígido. Experimentar tons (profissional, casual, urgente) e CTAs variados.
- **Few-shot examples** — incluir 2-3 exemplos de notícia + JSON esperado direto no prompt.
- **Validadores adicionais** — além da checagem de chaves, verificar que `titulo_evento` não é genérico ("NOVO CONCURSO"), que `resumo` tem no mínimo X palavras, etc.
- **A/B de prompts** — guardar `prompt_version` em `payload_json` para comparar saídas.
- **Truncamento inteligente** — hoje corta em palavra + `…`; poderia resumir via LLM de novo quando excede limite.

### 10.5 Variações de layout

- **Slides adicionais** — suporte para 4-5 slides em notícias muito densas (ex: edital publicado com múltiplos cargos detalhados).
- **Aspect ratios** — Reels (1080×1920) para teaser em vídeo, Feed (1080×1080) para quadrado.
- **A/B visual** — duas versões do slide 1 (com/sem carteira, cor diferente) e medir engajamento.

### 10.6 Reprocessamento

- Comando `!reprocessar <url>` que força rerun da Fase 2 e 3 sobre uma notícia já no DB (o `texto` fica preservado).
- Útil para regenerar slides após ajustes no prompt sem re-scraping.
- `payload_json` mantém histórico; adicionar coluna `payload_version` se quiser comparar.

---

## 11. Limitações conhecidas

- **Sem testes automatizados.** [test_links.py](test_links.py) é script de diagnóstico manual, não pytest.
- **Sem observabilidade externa.** Logs só em journald local. Sem Sentry/Grafana/métricas.
- **SQLite single-file.** Adequado à escala atual (~100 notícias/semana). Concorrência de escrita seria gargalo acima disso.
- **Layout fixo.** 1080×1350 vertical; não há variação automática de aspect ratio nem número de slides (ver Roadmap 10.5).
- **Discord é o único canal de saída.** Não posta direto no Instagram — operador ainda precisa baixar os PNGs e subir manualmente (ou via app de terceiros).
- **Prompt único, estático.** Não há variantes por tipo de órgão ou tipo de notícia. Esforço manual para iterar.
- **Prompt injection não tratado.** Texto bruto da notícia é injetado direto no prompt do LLM. Notícia hostil pode tentar influenciar o JSON de saída.
- **Não acompanha Instagram, não aceita texto direto, não faz OCR.** Ver Roadmap.

---

## 12. Referência rápida

| Quero... | Vou em... |
|---|---|
| Ajustar palavras-chave fiscais | [scheduler.py:44-52](scheduler.py#L44-L52) (`_FISCAL_KEYWORDS`) |
| Mudar o prompt do LLM | [llm_processor.py:25-105](llm_processor.py#L25-L105) (`SYSTEM_PROMPT`) |
| Ajustar limites de texto nos slides | [image_renderer.py](image_renderer.py) (`_TEXT_LIMITS`) |
| Adicionar logo novo | [logo_registry.py](logo_registry.py) + arquivo em [assets/logos/](assets/logos/) |
| Mudar layout de slide | [assets/templates/](assets/templates/) (HTML Jinja2 + CSS inline) |
| Adicionar portal ao modo Lua | `.env` → `WATCHED_URLS` (Playwright) ou `RSS_DOMAINS` (Google News) |
| Trocar provedor de LLM | [llm_processor.py](llm_processor.py) (client + modelo) |
| Ver estado do serviço | `systemctl status sunandmoon` ou `!status` no Discord |
| Ver notícia processada | `SELECT * FROM processadas WHERE url LIKE ...` em `noticias.db` |
