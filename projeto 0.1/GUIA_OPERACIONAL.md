# Guia Operacional — Sun & Moon
### Pipeline de automação de conteúdo para Instagram @TUDOPARAFISCALECONTROLE

---

## O que é

Sistema que monitora portais de notícias sobre **concursos públicos fiscais** (SEFAZ, ISS, Receita Federal, BACEN), processa o conteúdo com Inteligência Artificial e gera carrosséis prontos para o Instagram — com aprovação humana via Discord antes de publicar.

---

## Fluxo geral

```
FONTE DE NOTÍCIA
      ↓
  Extração do conteúdo
      ↓
  Processamento com IA (gera título, resumo, legenda)
      ↓
  Renderização dos slides (PNG 1080×1350)
      ↓
  Discord → Aprovação humana (✅ ❗ ❌)
      ↓
  Publicação no Instagram
```

---

## Modos de operação

### 🌙 Modo Lua — Automático (daemon)
Roda em segundo plano, 24/7. A cada **15 minutos** varre automaticamente todas as fontes configuradas e envia os slides para aprovação no Discord.

### ☀️ Modo Sol — Manual
Acionado por comando no Discord. Você fornece a fonte (URL, texto ou imagem) e o pipeline roda na hora.

---

## Gatilhos disponíveis

### 1. Site de notícia (URL)
Você passa um link de artigo diretamente. O sistema acessa a página, extrai o texto e processa.

**Como usar:**
```
!extrair https://www.estrategiaconcursos.com.br/blog/concurso-sefaz-ce-autorizado
```

**Quando usar:** quando você encontrou uma notícia específica e quer gerar o carrossel na hora.

---

### 2. Scraping automático (Modo Lua)
O sistema varre automaticamente sites de notícias e portais de bancas a cada 15 minutos, sem intervenção manual.

**Fontes monitoradas:**

| Tipo | Fontes |
|---|---|
| Portais de notícias | Estratégia Concursos, Gran Cursos, Direção Concursos, Folha Dirigida, QConcursos, JC Concursos, PC i Concursos, Concursos no Brasil, Degrau Cultural |
| Bancas organizadoras | CEBRASPE, FGV, FCC, VUNESP, CESGRANRIO, IBFC |
| Órgãos federais | Banco Central (BACEN), Receita Federal |
| Buscas temáticas | "concurso sefaz", "edital auditor fiscal", "concurso receita federal", "concurso bacen", e outras 10+ queries |

**Quando usar:** sempre está ativo. Não precisa fazer nada — os slides chegam automaticamente no Discord.

---

### 3. Imagem (print de notícia)
Você anexa uma imagem (print de tela, foto de jornal, screenshot) no Discord e o sistema lê o texto da imagem com visão computacional.

**Como usar:**
```
!post_manual
```
↑ Anexar a imagem(ns) junto com o comando.

**Suporta:** JPG, PNG, WEBP

**Múltiplas imagens:** você pode anexar até 10 imagens da mesma notícia de uma vez. O sistema analisa todas juntas como contexto único.

**Quando usar:** quando a notícia está num print de celular, story do Instagram, ou qualquer formato visual.

---

### 4. Texto livre
Você digita ou cola o texto da notícia diretamente no Discord, sem precisar de URL ou imagem.

**Como usar:**
```
!post_manual Concurso SEFAZ GO: edital publicado com 150 vagas para Auditor Fiscal, salário de R$ 25 mil. Inscrições até 30/05/2026.
```

**Quando usar:** quando você tem a informação mas não tem o link — ex.: recebeu no WhatsApp, viu num grupo, leu num PDF.

---

## Glossário de comandos Discord

### `!extrair <url>`
Aciona o pipeline completo a partir de uma URL.

- Acessa a página via navegador
- Extrai o texto do artigo
- Processa com IA
- Renderiza os slides
- Envia para aprovação com as reações ✅ ❗ ❌

**Exemplo:**
```
!extrair https://jcconcursos.com.br/noticia/concurso-bacen-2026
```

---

### `!post_manual <texto ou imagem>`
Aciona o pipeline sem precisar de URL.

**Variante texto:**
```
!post_manual BACEN solicita 300 vagas para novo concurso em 2026.
```

**Variante imagem:** enviar o comando com uma ou mais imagens anexadas.

**Variante multi-imagem:** anexar várias imagens da mesma notícia — o sistema combina o contexto de todas.

---

### `!status`
Mostra o estado atual do serviço em linguagem simples.

Exibe:
- Se o sistema está rodando ou parado
- Há quanto tempo está ativo
- Uso de memória
- Últimas atividades registradas

```
!status
```

---

### `!limpar`
Apaga todas as mensagens do bot e os comandos enviados no canal.

Requer permissão de **Gerenciar Mensagens** no Discord.

```
!limpar
```

---

## Glossário de reações

Após o bot enviar os slides no Discord, três reações aparecem na mensagem. Clique na reação desejada:

---

### ✅ Publicar agora
Publica o carrossel imediatamente no Instagram `@tudoparafiscalecontrole`.

**O que acontece:**
1. O bot sobe os slides para o servidor
2. Cria o carrossel via API do Instagram
3. Publica na hora
4. Confirma com o ID da publicação

---

### ❗ Agendar
Agenda a publicação para uma data e hora específica.

**O que acontece:**
1. O bot pergunta a data e hora
2. Você responde no formato: `DD/MM/YYYY HH:MM AM` ou `DD/MM/YYYY HH:MM PM`
3. O bot agenda via API do Instagram
4. Confirma com o ID do agendamento

**Exemplo de resposta:**
```
25/06/2026 10:30 AM
```

---

### ❌ Refazer
Solicita correção nos slides antes de publicar.

**O que acontece:**
1. O bot pergunta o que deseja corrigir
2. Você descreve o problema
3. O bot aplica a correção e re-renderiza
4. Novos slides aparecem com as reações ✅ ❗ ❌ novamente

**Exemplos de feedback aceitos:**

| Você digita | Efeito |
|---|---|
| `fonte maior` | Aumenta o tamanho do texto |
| `fonte menor` | Reduz o tamanho do texto |
| `texto cortado` | Reduz o conteúdo para caber no slide |
| `mais espaçamento` | Aumenta o espaço interno do slide |
| `menos espaçamento` | Reduz o espaço interno |
| `mudar cta` | Pede novo texto para o CTA e re-renderiza |

---

## Filtros automáticos

O sistema descarta automaticamente conteúdo que não é relevante para o perfil:

| Filtro | O que bloqueia |
|---|---|
| **Escopo fiscal** | Notícias fora de SEFAZ, ISS, Receita Federal ou BACEN |
| **Duplicatas** | Notícias já publicadas nos últimos 30 dias (verificação por IA) |
| **Propaganda** | Publi-posts e anúncios de cursos preparatórios |
| **Data mínima** | Artigos publicados antes de 20/04/2026 |
| **Concursos arquivados** | Órgãos sem concurso ativo no momento |

---

## Glossário de termos

| Termo | Significado |
|---|---|
| **Modo Lua** | Modo automático — daemon que roda 24/7 |
| **Modo Sol** | Modo manual — acionado por comando no Discord |
| **Carrossel** | Conjunto de slides PNG prontos para o Instagram |
| **Slide 1** | Capa — background da cidade, logo do órgão e manchete |
| **Slide 2** | Mini notícia — trecho do artigo ou documento original |
| **Slide 3** | Card de dados — status, banca, vagas, salário, cargo + CTA |
| **CTA** | Call to Action — texto de engajamento no final do carrossel |
| **Tag do órgão** | Identificador interno do concurso (ex: `sefaz_ce`, `bacen`, `iss_belem`) |
| **Pipeline** | Sequência completa: extração → IA → slides → Discord → Instagram |
| **Legenda** | Texto do post do Instagram gerado automaticamente pela IA |
| **Scraping** | Processo de acessar e extrair texto de sites automaticamente |
| **RSS** | Feed de notícias usado para monitorar portais que bloqueiam acesso direto |
| **Dedup** | Deduplicação — verificação se a notícia já foi publicada |
| **Long-lived token** | Token de autenticação do Instagram com validade de 60 dias |

---

## Observações importantes

- O token do Instagram expira em **60 dias** e precisa ser renovado manualmente.
- O sistema só publica conteúdo que passou pela aprovação humana (✅ ou ❗).
- Concursos fora do escopo fiscal (ex: concursos de polícia, tribunais) são descartados automaticamente.
- Qualquer slide pode ser corrigido quantas vezes quiser antes de publicar, usando ❌.
