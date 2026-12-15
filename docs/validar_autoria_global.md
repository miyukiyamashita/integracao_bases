# Validação global de autoria após integração

[`scripts/validar_autoria_global.py`](../scripts/validar_autoria_global.py) reutiliza diretamente normalização, preparação dos conjuntos e métricas de [`validar_autoria_matches.py`](../scripts/validar_autoria_matches.py). Não usa V2, comparação fuzzy, APIs externas ou escrita no PostgreSQL. A validação é descritiva: não aceita/rejeita MATCH nem modifica principal/secundário.

## Comandos

Execute na raiz do projeto, com a configuração `POSTGRES_*` e `POSTGRES_SUCUPIRA_*` existente. Os serviços/encaminhamentos locais precisam estar ativos. Cada execução nova exige um diretório **inexistente**.

```bash
# Prepara manifesto e confere contagens; não compara autorias.
.venv/bin/python scripts/validar_autoria_global.py --dry-run \
  --output-dir resultados/validacao_autoria_global/dry_run

# Benchmark de exatamente 1.200 grupos nos seis estratos.
.venv/bin/python scripts/validar_autoria_global.py --benchmark --batch-size 1000 \
  --output-dir resultados/validacao_autoria_global/benchmark

# Retoma a mesma execução, com os mesmos parâmetros e código.
.venv/bin/python scripts/validar_autoria_global.py --benchmark --batch-size 1000 \
  --output-dir resultados/validacao_autoria_global/benchmark --resume

# PRODUÇÃO: executar somente após aprovação do operador e avaliação do benchmark.
.venv/bin/python scripts/validar_autoria_global.py --execute-full --batch-size 1000 \
  --pair-export all --output-dir resultados/validacao_autoria_global/global

# Metadados opcionais, desligados na execução principal de autoria.
.venv/bin/python scripts/validar_autoria_global.py --benchmark --bibliography \
  --output-dir resultados/validacao_autoria_global/benchmark_bibliografico

# Testes locais com conexões simuladas.
.venv/bin/python -m unittest discover -s tests -p 'test_validar_autoria_global.py' -v
```

`--author-batch-size` (padrão 5.000) limita IDs por recuperação de autoria. `--batch-size` (padrão 1.000) limita grupos por checkpoint. `--pair-export all|positive|none` controla apenas o arquivo detalhado de pares; todos os candidatos são comparados, e os denominadores, estatísticas, fontes normalizadas e todos os empates permanecem auditáveis. Em `positive`, são exportados pares com pelo menos um autor comum. O padrão `all` é indicado para a primeira validação auditável. Nenhum modo é implícito: a CLI exige `--dry-run`, `--benchmark` ou `--execute-full`.

## Entradas, escala e reprodutibilidade

São usados os grupos MATCH de `integracao.matching_titulos`, todos os candidatos correspondentes de `integracao.validacao_matches` e cada ID de artigo de `integracao.camada2_pendentes_lattes`. A inspeção real dos índices encontrou somente a chave `id` na tabela de validação, sem índice por grupo. Por isso, três leituras sequenciais com cursores no servidor formam um manifesto SQLite local, com índices por grupo e IDs. Não há consultas PostgreSQL dentro dos laços de comparação de artigos/candidatos.

As quantidades esperadas são verificadas contra a população informada:

| Técnica/cardinalidade | Comparações individuais |
| --- | ---: |
| Exato, múltiplos | 6.948.543 |
| Exato, único | 1.357.945 |
| Dice, múltiplos | 227.591 |
| Dice, único | 168.931 |
| Contenção total, múltiplos | 756 |
| Contenção total, único | 991 |
| **Total** | **8.704.757** |

Também são exigidos 1.511.214 grupos, 3.449.809 artigos e 2.694.391 pares título/ano–produção. Mudanças legítimas na população exigem revisar explicitamente essas referências; não há adaptação silenciosa. Conferem-se as contagens declaradas por grupo, exatamente um principal, presença do principal original e consistência dos metadados dos candidatos.

As duas conexões usam `REPEATABLE READ`, somente leitura, por execução. Assinaturas de conteúdo por fonte combinam contagem e somas de dois hashes PostgreSQL de 64 bits com sementes diferentes. Incluem nomes originais, citações, ordem e IDs de autoria, além dos vínculos estruturais e IDs dos registros fonte. Não são apenas contagens nem timestamps. A retomada recalcula essas assinaturas; qualquer divergência recusa a execução. Elas também incluem registros de autoria fora do recorte, de forma conservadora. A versão do servidor e identidade da base entram na verificação. As assinaturas não são uma prova criptográfica contra adulteração intencional.

O manifesto local tem SHA-256 próprio, e código V1, extrator bibliográfico e pipeline têm hashes na configuração. A retomada confere configuração, código, fontes, integridade SQLite, manifesto local, sequência dos checkpoints e SHA-256 das partes comprometidas. Não imprime senhas nem dados de conexão. As bases são congeladas em snapshots separados; não existe snapshot distribuído atômico entre os dois PostgreSQL.

A autoria é recuperada em blocos pelas colunas indexadas `autores_artigo_limpos.id_artigo` e `autores_producao.id_producao`. Há verificação separada da existência de artigos/produções fonte: ausência de nomes é permitida e reportada; ausência do registro fonte interrompe explicitamente. O cache de nomes é limitado, e SQLite usa cache de 64 MiB e arquivos temporários em disco. Nenhuma lista global de 8,7 milhões de comparações é criada. Cada artigo é comparado separadamente; candidatos e resultados temporários ficam em disco, inclusive para grupos altamente ambíguos. Não há limite que corte grupos, candidatos ou empates.

## Semântica de autoria e ranking

`nome_coautor` é a fonte Lattes comparável; `nome_citacao` sozinho permanece insuficiente. O V1 normaliza nomes sem mudar a ordem de tokens ou fazer abreviações. Os conjuntos distintos produzem número de autores de cada lado, interseção, união, Dice, Jaccard, overlap e coberturas direcionais. As classes permanecem `AUTORIA_IDENTICA`, `AUTORIA_CONTIDA`, `AUTORIA_PARCIAL`, `SEM_AUTORES_COMUNS` e `AUTORIA_INSUFICIENTE`.

Conjuntos vazios produzem métricas `null`, não zero. Ranking denso usa frações racionais exatas, inclusive na ordenação SQLite, sem favorecer o principal. Todos os candidatos empatados no maior score avaliável ficam em `best_candidates`, inclusive empates em zero, marcados `positive=false`. Para preservar o V1, `best_positive_score` e `principal_among_best` referem-se somente a melhores positivos. `best_score`, `tied_best_evaluable_count` e `principal_among_best_evaluable` também descrevem casos de zero concordância. Os IDs empatados são linhas separadas, evitando listas de tamanho ilimitado dentro do resumo do artigo.

`secondary_strictly_better` exige principal avaliável e secundário com Dice estritamente maior, tratando zero como valor válido. Principal insuficiente com secundário positivo recebe `primary_unevaluable_secondary_positive`, separadamente. `insufficient_for_evaluation` significa que nenhum candidato foi avaliável; `partially_missing_authorship` indica pelo menos um candidato insuficiente. `no_positive_agreement` também pode ocorrer por falta de autoria. `all_evaluable_zero` exige pelo menos um candidato avaliável sem concordância positiva. **Zero concordância não prova falso MATCH.**

## Benchmark e tempos

O benchmark seleciona 1.200 grupos deterministicamente: inicialmente 200 por cada uma das seis combinações técnica/cardinalidade, redistribuindo vagas de estratos menores. Inclui até 20 grupos de maior carga por estrato para medir ambiguidade; os demais são ordenados por SHA-256 estável do título/ano. Todos os estratos precisam estar representados.

São registrados recuperação real dos bancos, preparação local dos conjuntos, comparação/ranking, serialização/compressão dos arquivos e tempos de parede. A preparação inicial inclui leitura global do manifesto e assinaturas completas de autoria; pode custar mais que as comparações do benchmark, mas evita varreduras remotas repetidas na execução global. `--ambiguous-threshold` (10.000 comparações por grupo) isola esses grupos em lotes próprios e informa separadamente recuperação, comparação e exportação. Os grupos continuam completos.

Logs por lote apresentam denominadores processados/esperados, tempo acumulado, comparações/s e ETA. O JSON estima comparação/exportação global ponderando pelos seis estratos e extrapola recuperação/preparação por artigo. São projeções indicativas: a inclusão deliberada de grupos extremos e a reutilização de produções entre lotes podem afetar a estimativa. `processing_seconds` soma medições dos lotes antes da confirmação final de cada checkpoint; `processing_wall_seconds_this_invocation` inclui o tempo de parede completo do processamento na invocação. Tempo de assinatura, preparação inicial, verificação final e pausas entre retomadas são apresentados separadamente.

## Saídas e denominadores

- `execution.sqlite`: manifesto, seleção, agregados, checkpoints transacionais e cache limitado ao lote atual.
- `execution_metadata.json`: configuração, hashes de código/fontes, plano global e plano selecionado.
- `checkpoint.json`: espelho legível do último checkpoint; a fonte de verdade é SQLite.
- `parts/000001/`, etc.: JSONL gzip incremental (`compresslevel=1`) de `pairs` quando solicitado, `articles`, `groups`, `candidates`, `author_sets`, `best_candidates` e `review` quando houver casos. Fontes e nomes normalizados ficam separados dos pares para reduzir repetição.
- `stratified_summary.jsonl`: técnica, cardinalidade, técnica/cardinalidade, ano Lattes, intervalo de similaridade, diferença de ano, cardinalidade reversa do principal e classificação. Campos `unit`, `dimension`, `value`, `classification`, `n` explicitam a unidade.
- `prioritized_review.jsonl.gz`: revisão global ordenada por prioridade, grupo e artigo. Prioridades: 1 secundário mais forte, principal insuficiente com secundário positivo ou DOI divergente/conflitante na etapa bibliográfica; 2 nenhum candidato avaliável; 3 melhores positivos empatados; 4 nenhuma concordância positiva; 5 autoria parcialmente ausente. São prioridades de revisão, sem rejeição automática.
- `execution_summary.json`: contagens finais esperadas/processadas, classificações, resultados por artigo, verificações de integridade, tempos por estrato e grupos ambíguos, throughput e projeção de duração global.

As unidades são `group` (título/ano), `article` (ID Lattes), `title_candidate_pair` (grupo–produção) e `individual_pair` (artigo–produção). Para técnica, cardinalidade e ano, os denominadores são aditivos dentro de cada unidade. A distribuição de classes por par individual é exclusiva. Artigos/grupos podem conter várias classes, diferenças de ano e cardinalidades reversas: suas células nessas dimensões representam presença e podem se sobrepor. Não some essas presenças como unidades únicas. `classification=ALL` é o denominador daquela célula. As unidades e dimensões diferentes nunca devem ser somadas entre si.

A cardinalidade reversa conta quantos grupos MATCH têm a mesma produção como principal original; é calculada no universo completo, mesmo no benchmark. O valor exato acompanha cada candidato/par; o agregado usa faixas `0`, `1`, `2-5`, `6-20`, `>20`. As faixas de similaridade são `[0,0.7)`, `[0.7,0.8)`, `[0.8,0.9)`, `[0.9,1.0)`, `1.0` e `missing`.

## Recuperação e integridade

Cada lote grava em diretório temporário exclusivo, fecha e sincroniza os arquivos, calcula hashes, publica a parte e confirma agregados e checkpoint em uma transação SQLite. Uma falha antes da confirmação não avança o cursor. Na retomada, uma parte publicada sem commit é movida para `uncommitted/`; a parte é refeita sem sobrescrever partes confirmadas. Diretórios temporários ocultos não são saídas comprometidas. Consumidores devem ler apenas as partes listadas na tabela `commits`, e não varrer diretórios de quarentena.

Chaves únicas dos artigos, candidatos e resultados temporários, intervalos de grupos disjuntos e conferências por lote evitam duplicação. A finalização exige igualdade de grupos, artigos, candidatos, comparações e denominadores dos agregados. Arquivos já confirmados são verificados por hash. Inconsistências interrompem a execução com erro.

Uma interrupção durante a **preparação inicial**, antes de `ready=true`, exige um novo diretório: essa fase não tem retomada parcial. Durante comparações, basta `--resume` com os mesmos argumentos. Não altere scripts entre interrupção e retomada. Espaço em disco é proporcional ao manifesto e aos arquivos de saída; memória é proporcional aos blocos e ao cache, sem crescer com a população inteira. Os snapshots de leitura permanecem abertos durante a execução e devem ser considerados na operação dos bancos.

## Bibliografia opcional

`--bibliography` habilita uma etapa adicional por lote e inclui suas fontes nas assinaturas. Reutiliza `lattes_record`, `production_record` e `compare_field` de [`investigar_pos_integracao.py`](../scripts/investigar_pos_integracao.py): DOI original/normalizado Lattes, todas as ocorrências relevantes Sucupira, conflitos, ISSN/periódico, publicação extraída de data válida, ano relacional, referência, volume, fascículo, série e páginas. Os metadados originais e proveniência ficam em `author_sets.metadata`, e as comparações bibliográficas em objeto separado dos pares e agregados próprios. Publicação não é substituída por `anoBase`. ISSN/periódico sozinho não determina identidade de publicação. Não são recuperados identificadores de titular/ORCID nessa execução de autoria por nomes, nem somados aos escores de autoria.

Para executar bibliografia depois do núcleo, use outro diretório com `--bibliography`; ela não é anexada a partes de uma execução já confirmada. Essa execução repete a autoria, preservando um protocolo simples e verificável. O benchmark inicial deve ser feito com bibliografia desligada.

## Evidência de validação em 14/12/2026

Foram executados e aprovados **78 testes**: 29 do pipeline global, 25 do V1 original e 24 do extrator pós-integração. Os testes globais incluem o fluxo completo de benchmark com 1.200 grupos e seis estratos em bancos simulados, processamento em blocos, autoria ausente/zero, preservação dos empates, agregados com denominadores diferentes, bibliografia opcional independente, mudanças de fontes/configuração, corrupção de arquivos, interrupções antes e depois da publicação de uma parte e retomada sem duplicar registros. As verificações do editor não indicaram erros nos dois novos arquivos Python.

A inspeção de esquemas, índices e rótulos de técnica foi executada nos bancos reais, em leitura. As tentativas seguintes de dry-run e benchmark real falharam **antes da preparação**, por timeout e depois conexão recusada em `localhost:5433`. Portanto, não houve validação global de produção, confirmação real dos quatro denominadores por este pipeline ou medição real de desempenho do benchmark. As consultas globais completas permanecem verificadas por revisão estática e conexões simuladas até o restabelecimento da conexão existente. Nenhum número de throughput simulado deve ser usado como estimativa de produção.
