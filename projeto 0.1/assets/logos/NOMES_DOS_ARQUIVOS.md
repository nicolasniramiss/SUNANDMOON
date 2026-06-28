# Convenção de nomes para logos

**Padrão:** `logo_<tag>.<ext>`

- `tag`: snake_case ASCII, deve casar com a chave registrada em `logo_registry.py`
- `ext`: `jpg` ou `png` (preserva o formato original do asset — não converter)

## Para adicionar um logo novo

1. Salve o arquivo em `assets/logos/` seguindo o padrão (sem espaços, acentos ou sufixos numéricos).
2. Adicione uma entrada em `_REGISTRY` em `../../logo_registry.py` mapeando a tag canônica para o nome do arquivo.
3. Verifique:

```bash
cd "<raiz do projeto>"
python -c "from logo_registry import list_missing_logos; print(list_missing_logos())"
```

A saída deve ser `[]`.

## Tags hoje cobertas (canônicas + aliases)

Veja `_REGISTRY` em `logo_registry.py`. Resumo:

- **SEFAZ estaduais:** AL, BA, CE, DF, ES, GO, MA, MG, MS, MT, PR, RN, RR, RS, SC, SE, SP, TO (PA e RJ usam fallback)
- **Federal:** Receita Federal, BACEN (com alias `banco_central`)
- **ISS municipais:** Belém, Curitiba, Florianópolis, Goiânia, Itajaí, João Pessoa, Manaus, Niterói, Porto Velho, São Luís
- **Aliases:** `set_rn` → SEFAZ RN, `smf_municipal` → fallback genérico, `pref_florianopolis` → ISS Florianópolis

## Fallback

Quando uma tag não existe ou o arquivo está faltando, o registry retorna `logo_iss_default.jpg`.
