# Validação de matches por autoria

O script `scripts/validar_autoria_matches.py` é uma etapa experimental e somente leitura. Ele reconstrói, por grupo de título normalizado/ano, os artigos Lattes e as produções Sucupira associadas em `integracao.validacao_matches`, e compara cada par individualmente. Não consulta Elasticsearch e não depende de `integracao.matching_lattes_sucupira`.

## Configuração

As variáveis `POSTGRES_HOST`, `POSTGRES_PORT`, `POSTGRES_USER` e `POSTGRES_PASSWORD` são reutilizadas para o banco Lattes; `POSTGRES_DATABASE` deve apontar para `tarrafadb_lattes`. O banco Sucupira usa as variáveis `POSTGRES_SUCUPIRA_HOST`, `POSTGRES_SUCUPIRA_PORT`, `POSTGRES_SUCUPIRA_DATABASE`, `POSTGRES_SUCUPIRA_USER` e `POSTGRES_SUCUPIRA_PASSWORD`, com `POSTGRES_DATABASE_SUCUPIRA` não suportado de propósito para evitar ambiguidade. Nenhum valor de `.env` é impresso. As duas conexões usam `default_transaction_read_only=on`.

## Execução

```bash
.venv/bin/python scripts/validar_autoria_matches.py --titulo editorial --ano 2020
.venv/bin/python scripts/validar_autoria_matches.py --titulo editorial --ano 2020 --output-dir resultados/validacao_autoria/editorial_2020
.venv/bin/python scripts/validar_autoria_matches.py --top-ambiguous 20 --dry-run
```

Há limite padrão de 100.000 comparações; use `--max-comparisons` explicitamente para uma carga maior. `--batch-size` controla o tamanho dos lotes de IDs usados nas consultas de autoria. Uma seleção específica ou `--top-ambiguous` é obrigatória. Diretórios existentes não são sobrescritos: um sufixo numérico é criado.

## Método

`nome_coautor` é a única fonte do baseline Lattes. `nome_citacao` é preservado e marcado como `somente_nome_citacao`, sem entrar no conjunto comparável. Nomes são normalizados com Unicode NFKD, remoção de diacríticos, `casefold`, conversão de pontuação em espaços e colapso de whitespace; partículas e ordem dos tokens são preservadas. Não há matching fuzzy nem inferência por `id_pessoa`.

Os conjuntos distintos de nomes válidos produzem interseção, Jaccard, Dice, overlap e coberturas direcionais. Conjunto vazio resulta em `AUTORIA_INSUFICIENTE`, com métricas vazias, nunca zero. As demais classes são `AUTORIA_IDENTICA`, `AUTORIA_CONTIDA`, `AUTORIA_PARCIAL` e `SEM_AUTORES_COMUNS`.

O ranking é independente para cada artigo Lattes, usa Dice em fração racional, ranking denso e `id_producao` somente como ordenação determinística. Só candidatos com autoria suficiente entram no ranking; melhor candidato só existe para score positivo. Empates não são resolvidos arbitrariamente.

## Saída e limitações

São gerados `autoria_lattes.csv`, `autoria_sucupira.csv`, `validacao_autoria_pares.csv`, `resumo_validacao_autoria.csv` e `resumo_experimento.json`. Os CSVs preservam registros sem autoria e os nomes originais. A validação é descritiva: não substitui primary/secondary, não impõe correspondência um-para-um e não prova identidade de publicação. Divergências entre contagens esperadas de `matching_titulos` e registros recuperados devem ser avaliadas pelo operador.
