# CLAUDE.md — SunAndMoon

Orientação rápida para agentes de IA e colaboradores novos. **Para visão completa do produto, arquitetura, roadmap e limitações, ler [PRD.md](PRD.md).** Este arquivo cobre só o mínimo operacional.

---

## O que é

Pipeline Python que varre portais de notícias sobre concursos públicos fiscais, processa com LLM e gera carrosséis PNG prontos para Instagram, publicando automaticamente em canais Discord. Conta alvo: [@TUDOPARAFISCALECONTROLE](https://instagram.com/TUDOPARAFISCALECONTROLE).

Três fases: **Ingestão** (Playwright + RSS) → **LLM** (Groq/Llama) → **Renderização** (Jinja2 + Playwright screenshot).
Dois modos: **Sol** (sob demanda) e **Lua** (daemon, 15min).

---

## Como rodar

Sempre via `.venv/bin/python` (não `python` do sistema):

```bash
# Modo Sol — extrai e processa uma URL específica (pipeline completo termina no Discord se bot rodando)
.venv/bin/python main.py --url "https://portal/noticia"

# Modo Lua — daemon com scheduler + bot Discord (uso em produção via systemd)
.venv/bin/python main.py --daemon

# Modo Lua sem bot (útil para testar o scheduler isoladamente)
.venv/bin/python main.py --daemon --no-discord
```

Em produção o daemon roda via `systemd`:

```bash
systemctl status sunandmoon
sudo systemctl restart sunandmoon      # aplica mudanças no .env ou no código
journalctl -u sunandmoon -f            # tail dos logs
```

---

## Arquivos-chave

| Arquivo | Propósito |
|---|---|
| [main.py](main.py) | Entrypoint CLI + orquestração do daemon (graceful shutdown, validação de env) |
| [extractor.py](extractor.py) | Playwright + stealth + parsing de data; `extract_article`, `extract_links` |
| [rss_reader.py](rss_reader.py) | Google News RSS — fallback para portais que bloqueiam Playwright |
| [scheduler.py](scheduler.py) | `lua_job` + APScheduler; filtros fiscais; orquestra fontes → DB → callback |
| [discord_bot.py](discord_bot.py) | Bot Discord; comandos `!extrair`, `!status`, `!limpar`; `post_lua_result` |
| [llm_processor.py](llm_processor.py) | Cliente Groq + `SYSTEM_PROMPT` + parsing/validação do JSON |
| [image_renderer.py](image_renderer.py) | Jinja2 + Playwright screenshot 1080×1350; truncamento defensivo |
| [database.py](database.py) | SQLite async + migração in-place + `update_payload`/`update_error` |
| [models.py](models.py) | `ExtractionResult` (dataclass compartilhado) |
| [logo_registry.py](logo_registry.py) | Mapa `logo_orgao_tag` → arquivo (convenção `logo_<tag>.<ext>`) |
| [background_registry.py](background_registry.py) / [carteira_registry.py](carteira_registry.py) | Idem para fundos e cards de identificação |

---

## Convenções importantes

Coisas que surpreendem quem entra no projeto:

- **Playwright não pode rodar no mesmo event loop do `discord.py`** — conflito no WSL2. Por isso existe o `_thread_pool` em [discord_bot.py:36](discord_bot.py#L36): extração e renderização rodam em threads separadas com seu próprio `asyncio.run()`.
- **Logs são `structlog` JSON, nunca `print`** no core. Formato é consumido pelo `!status` do Discord (parse JSON → frase amigável em [discord_bot.py:_parse_log_line](discord_bot.py)).
- **`load_dotenv()` tem que vir ANTES dos imports que leem `os.getenv` em tempo de módulo.** Ver topo de [main.py](main.py). Quebrar essa ordem faz variáveis aparecerem como `None`.
- **Logos seguem `logo_<tag>.<ext>`** em [assets/logos/](assets/logos/). Nomes não-conformes **não são detectados** pelo `list_missing_logos()`; viram órfãos. Detalhes em [assets/logos/NOMES_DOS_ARQUIVOS.md](assets/logos/NOMES_DOS_ARQUIVOS.md).
- **`init_db()` aplica migração in-place** (`ALTER TABLE ADD COLUMN` para colunas faltantes). Sempre chamar `init_db()` após mudar o schema.
- **Não usar `"A definir"` em nenhum lugar** — convenção do prompt é `null` para campos desconhecidos. Slide 3 só é gerado se ≥3 campos preenchidos.
- **`insert_result` usa `INSERT OR IGNORE`** — duplicatas são silenciosas por design (dedupe por `url UNIQUE`). Não confundir com "falhou".
- **Caminho do projeto tem espaço** (`projeto 0.1`). Scripts e systemd unit citam com aspas. Evitar `cd $PWD` sem aspas.

---

## Variáveis de ambiente críticas

Todas no `.env` (ver [.env.example](.env.example) para template e [PRD.md §8](PRD.md#8-variáveis-de-ambiente) para tabela completa).

- `GROQ_API_KEY` — obrigatória em daemon. Sem ela, `main._validate_env()` sai com código 1.
- `DISCORD_TOKEN` + `DISCORD_CHANNEL_ID` — obrigatórios em daemon com bot.
- `WATCHED_URLS`, `RSS_DOMAINS` — JSON arrays. Fontes do Modo Lua.
- `MIN_DATE` — YYYY-MM-DD. Corta artigos antigos.
- `LUA_RUN_ON_START` — default `false`. Se `true`, dispara `lua_job` imediatamente no boot em vez de aguardar o primeiro tick do scheduler.

---

## Como testar mudanças

Não há suíte pytest. Fluxo manual:

```bash
# Logos — confirmar zero missing
.venv/bin/python -c "from logo_registry import list_missing_logos; print(list_missing_logos())"

# Smoke test do pipeline completo (Fase 1 → 2 → 3, com Discord se bot ativo)
.venv/bin/python main.py --url "<url-real-de-notícia-fiscal>"

# Ver registro persistido
.venv/bin/python -c "
import sqlite3
c = sqlite3.connect('noticias.db')
for r in c.execute('SELECT id, url, modo, erro, length(payload_json) FROM processadas ORDER BY id DESC LIMIT 3'):
    print(r)
"

# Validação de env (sem subir o daemon)
.venv/bin/python main.py --daemon --no-discord    # falha rápido se algo estiver errado no .env

# Estado em produção
systemctl status sunandmoon --no-pager
journalctl -u sunandmoon --since "30 min ago" | jq 'select(.level=="error")'
```

Mudanças de layout (templates HTML) dá pra testar sem LLM: gerar um dict mock e chamar `render_slides(mock, "teste_slug")` direto.

---

## Onde estão as coisas fora do repo

- **Secrets:** [.env](.env) (permissão 664 — secrets ficam expostos a outros users locais; ver limitação em [PRD.md §11](PRD.md#11-limitações-conhecidas)).
- **Unit systemd instalado:** `/etc/systemd/system/sunandmoon.service` (root owns). Cópia local em [sunandmoon.service](sunandmoon.service).
- **Slides renderizados:** `output/<url_slug>/slide{1,2,3}.png`.
- **Banco:** `noticias.db` (na raiz do projeto).
- **Backups:** `noticias.db.bak.<timestamp>` são criados manualmente antes de migrações.

---

## Instruções para agentes de IA

1. **Leia [PRD.md](PRD.md)** antes de mudanças fora de bugfix trivial — muito contexto de decisão mora lá (escolha de Groq, regra "pode usar conhecimento histórico" no prompt, por que slide 3 é condicional, etc.).
2. **Prefira `Edit` sobre `Write`** — arquivos têm nuances (ordem de imports, comentários embutidos) que não valem reescrever por completo.
3. **Nunca adicione dependência sem pinar em [requirements.txt](requirements.txt).** A instalação limpa precisa funcionar.
4. **Use `structlog` para logs** — nunca `print`. O `!status` depende do formato JSON.
5. **Não quebre a ordem `load_dotenv()` antes dos imports** em `main.py`.
6. **Ao mudar schema do DB**, adicionar a coluna em `_EXPECTED_COLUMNS` em [database.py](database.py) para que a migração in-place funcione em bancos antigos.
7. **Logos/backgrounds/carteiras novos** — arquivo no padrão `<tipo>_<tag>.<ext>`, entrada no registry correspondente, verificar com `list_missing_*`.
8. **Não remover o symlink** `/home/nicolas/projetos/sunandmoon` sem conferir que nada externo ao projeto aponta pra ele — o systemd unit atual já usa o caminho real, mas pode haver crons/scripts do usuário referenciando.
9. **Produção está rodando.** Mudanças que afetam o daemon (schema, env, código de fluxo) exigem `sudo systemctl restart sunandmoon` depois de aplicar. Sempre avisar o usuário antes.
10. **Para mudanças de escopo** (features novas), atualizar o Roadmap em [PRD.md §10](PRD.md#10-roadmap) em vez de criar docs paralelos.
