# Pipeline técnico Lattes–Sucupira

Este inventário descreve o código existente, sem executar consultas ou alterar algoritmos. Os scripts conservam os nomes e caminhos originais. O [README](../README.md) apresenta o fluxo e os comandos principais; os procedimentos experimentais anteriores continuam em seus documentos próprios.

## Escopo e ordem de execução

1. Obter autorização de uso das bases, definir snapshots e preparar os dados/DOIs/pendentes com SQL externo ainda não distribuído.
2. Disponibilizar tabelas agrupadas de ambos os lados na conexão `POSTGRES_*` e os vínculos de IDs individuais para validação.
3. Provisionar índice e mapping Elasticsearch fora deste repositório; executar a carga Sucupira somente após conferir o contrato dos documentos.
4. Executar matching consolidado: exato → fuzzy dos pendentes → expansão dos grupos para IDs individuais.
5. Gerar externamente a extração `integracao.validacao_matches`; o auditador existente não faz essa geração.
6. Auditar a estrutura; validar autoria exata V1 em seleções controladas; investigar bibliografia/identificadores separadamente.
7. Resolver as divergências de consistência das entradas antes de autorizar a validação global. A V2 de autoria segue suspensa.

Não há um comando único que implemente todas as etapas, nem migrations que criem todas as fontes. A numeração histórica dos arquivos não implica que todos devam ser executados em sequência.

## Contratos de banco

São **contratos consumidos pelo código**, não uma proposta de novo schema. Tipos/constraints completos e SQL de preparação devem ser fornecidos pelo responsável pelos snapshots.

| Banco/conexão | Objeto | Colunas consumidas / uso |
| --- | --- | --- |
| `POSTGRES_*` | `public.nova_tabela_lattes` | `titulo_normalizado_v2`, `ano_normalizado`, `ids` array: grupos Lattes a integrar. |
| `POSTGRES_*` | `public.nova_tabela_sucupira` | Mesmas três colunas: grupos Sucupira para igualdade exata e correções. A presença nesta conexão não é providenciada pelos scripts. |
| `POSTGRES_*` | `integracao.camada2_pendentes_lattes` | `id_artigo_lattes`, `lattes`, `titulo`, `titulo_normalizado_v2`, `ano_normalizado`; alguns experimentos consultam também status da camada inicial conforme sua configuração. |
| `POSTGRES_*` | `integracao.camada2_pendentes_sucupira` | `id_producao`, `titulo_normalizado_v2`, `ano_normalizado`: indexação e matching exato histórico. |
| `POSTGRES_*` | `integracao.validacao_matches` | `id`, `titulo_lattes`, `ano_lattes`, `id_producao`, `ano_sucupira`, `diferenca_ano`, `principal`, `etapa`, `regra`, `nota`; auditoria também usa `classificacao`, `score_elasticsearch`, `titulo_sucupira`, quantidades de IDs e `versao_regras`. |
| `POSTGRES_*` | `public.autores_artigo_limpos` | `id`, `id_artigo`, `nome_coautor`, `nome_citacao`, `ordem_autoria`. Os conjuntos comparáveis são por `id_artigo`. |
| `POSTGRES_SUCUPIRA_*` | `public.autores_producao` | `id_producao`, `id_pessoa`, `nome_autor`, `ordem_autoria`. |
| `POSTGRES_*` | `public.artigos_lattes_limpos` | `id`, `lattes`, `titulo`, `ano`, `revista`, `doi`, `issn`, `titulo_periodico_ou_revista`, `volume`, `fasciculo`, `serie`, `pagina_inicial`, `pagina_final`, `titulo_normalizado_v2`, `ano_normalizado`, `doi_normalizado`, `issn_normalizado`, `periodico_normalizado`. |
| `POSTGRES_*` | `public.curriculos_completos` | `lattes`, `dados` JSON, incluindo `DADOS-GERAIS` com ORCID e nomes do titular. |
| `POSTGRES_SUCUPIRA_*` | `public.producoes_completas` | `id`, `ano`, `dados` JSON, incluindo `idProducao`, `nomeProducao`, `dataPublicacao`, `anoBase`, `detalhamento`. |
| `POSTGRES_SUCUPIRA_*` | `public.perfis_autores` | `id_pessoa`, `nome_pessoa`, `lattes`, `orcid`, `researcherid`, `scopus`; ambiguidades de IDs são contadas globalmente. |
| `POSTGRES_*` | `integracao.normalizar_titulo_v2` | Função SQL referenciada pela correção de codificação; implementação externa. |

O matching cria em `integracao`:

| Saída | Chave e finalidade |
| --- | --- |
| `matching_titulos` | `(titulo_lattes, ano_lattes)`; classificação, regra, nota, quantidades, título/ID/ano principal Sucupira, versão e data de processamento. |
| `matching_pares_titulo` | `(titulo_lattes, ano_lattes, id_producao)`; ano Sucupira, diferença anual e indicador principal. |
| `matching_lattes_sucupira` | `(id_artigo_lattes, id_producao)`; expansão dos arrays e proveniência das decisões. |
| `matching_candidatos_es` | `(titulo_lattes, ano_lattes, posicao)`; título/ano, IDs vistos, nota, score ES, contenção, seleção e versão. No consolidado são gravados no máximo dez hits de auditoria por grupo. |

Índices criados pelo matching, quando `CRIAR_INDICES=True`: `idx_nova_lattes_titulo_ano`, `idx_nova_sucupira_titulo_ano`, `idx_nova_lattes_ano_titulo` no consolidado; índices de classificação, auditoria de candidatos e produção no resultado expandido constam de seu DDL. O fuzzy consolidado faz `ANALYZE` das tabelas envolvidas. Os índices de autoria em `id_artigo`/`id_producao` são pré-requisitos de desempenho, não provisionados pelos validadores.

O global usa SQLite local justamente para evitar consultas repetidas por grupo quando falta índice adequado na extração de validação. SQLite local não se confunde com escrita no PostgreSQL.

## Produção consolidada

### [04_indexar_sucupira.py](../scripts/04_indexar_sucupira.py)

Entrada: pendentes Sucupira na conexão Lattes (`POSTGRES_*`), 2013–2024. Dependências: psycopg2, dotenv, Elasticsearch e helpers de bulk. Não oferece parâmetros CLI; as opções são constantes do arquivo. `LIMITE_POR_ANO=None` significa todos os registros elegíveis, e `CHUNK_SIZE=1000` controla leitura/bulk.

Saída: documentos do índice **já existente** `sucupira_camada2_v1`, com `id_producao`, `titulo`, `ano`; `_id` é a produção. PostgreSQL só é lido; Elasticsearch é escrito/atualizado e recebe `refresh`. A carga não cria índice/mapping e não remove documentos obsoletos. Registros de mesmo ID são sobrescritos.

O consumidor aceita `_source.ids` ou `_source.id_producao`. A carga distribuída, porém, publica registros individuais. Um grupo com muitos documentos pode ter apenas parte de seus IDs nos primeiros 100 hits; agrupar hits localmente não recupera IDs nunca retornados. O contrato de completude deve ser definido/validado antes de reutilizar decisões de experimentos como prova de cobertura global.

### [matching_escala.py](../scripts/matching_escala.py)

Entradas: tabelas agrupadas de ambos os lados e índice ES. Dependências: psycopg2/execute_values, dotenv, Elasticsearch, urllib3. Ordem: cria schema/tabelas de saída → exato → fuzzy → expansão, conforme `--etapa`. Todos os modos do programa chamam DDL de preparação antes de `--conferir` ou `--limpar`; não é um programa somente leitura.

Parâmetros reais: `--etapa exato|fuzzy|expandir|tudo`, `--limite`, `--lote`, `--conferir CSV`, `--limpar`, `--ano-min`, `--ano-max`. Padrão: `tudo`; lote 200. Janelas atuais: Lattes 2012–2025, Sucupira 2013–2024, ±1 ano. Lotes de ES são divididos em fatias de 50, com quatro trabalhadores. Não existe `--dry-run`.

**Exato:** igualdade de `titulo_normalizado_v2` e tolerância anual. SQL expande os arrays de IDs Sucupira, escolhe principal por diferença anual absoluta, menor ano e ID convertido em texto na ordenação SQL; nota 1 e regra `exato`. Grupos já presentes em `matching_titulos` não são selecionados novamente.

**Fuzzy de títulos:** pendentes sem decisão final, ou com `ERRO`, são recuperados por Elasticsearch e avaliados em Python. O consolidado usa paginação por chave `(ano, título)` durante a execução e tabela temporária de erros para não repetir imediatamente o mesmo grupo com falha. Não é fuzzy de autoria.

Normalização: minúsculas, NFKD, remoção de diacríticos, caracteres fora de `a-z0-9` viram espaços, espaços colapsados. Dice usa conjuntos de radicais de cinco caracteres de tokens sem stopwords e com comprimento >1. Conjuntos vazios retornam zero. Contenção usa todas as palavras normalizadas, pelo menos seis no título menor, menor como prefixo/sufixo contíguo do maior e fração excedente ≤0,40.

A seleção do candidato prioriza contenção, Dice, diferença anual, ano Sucupira, menor ID numérico quando possível e título. Contenção só muda a regra para `contencao_total` se a nota do vencedor estiver abaixo de 0,75. Nos demais casos aplicam-se limiares 0,75/0,50 para MATCH/REVISAO/SEM_MATCH. Falhas são `ERRO`; ausência de candidato utilizável é `SEM_MATCH`. O score ES é recuperação/proveniência, não o Dice decisório.

Só IDs dos hits com o título vencedor são pareados. Os pares são ordenados por diferença anual, menor ano e ID numérico quando possível; o primeiro é principal. Não confundir esse desempate Python com a ordenação textual do SQL exato. A auditoria no banco guarda o vencedor e candidatos de maior nota, limitados a dez no consolidado.

Efeitos: cria tabelas/índices e temporárias; exato insere; fuzzy remove pares/candidatos anteriores do grupo, insere candidatos/pares e faz upsert do título, com commit por lote. `--etapa expandir` **trunca** o resultado individual e o reconstrói por `unnest` dos IDs Lattes. `--limpar` pede `SIM` e trunca todas as saídas. `--limite` não evita escrita.

### [matching_escala_reprocessamento.py](../scripts/matching_escala_reprocessamento.py)

Variante operacional separada, com dependências/fontes/saídas similares, mas janela Lattes 2014–2023 e implementação própria. Não deve ser tratada como cópia idêntica do consolidado atual. Além das etapas, aceita `--reprocessar-titulo --titulo TEXTO --ano ANO`, obrigatoriamente com `--etapa fuzzy`. Não oferece `--ano-min`/`--ano-max`.

O reprocessamento pontual exige título/ano existente, consulta ES e substitui título, pares e candidatos em uma transação. Não favorece decisões antigas nem preserva o resultado anterior como nova versão histórica por conta própria: o operador deve manter snapshot externo. Não reconstrói automaticamente a tabela individual; a expansão posterior é explícita e destrutiva. Também contém `--limpar` e preparação DDL. Saída adicional: resumo no console.

## Utilitário de preparação com escrita

### [corrige_codificacao.py](../scripts/corrige_codificacao.py)

Analisa mojibake com `ftfy`, confronta fonte e grupos, pode mover IDs entre grupos e criar backup/logs SQL. Dependências: ftfy/wcwidth, psycopg2, dotenv e a função externa `integracao.normalizar_titulo_v2`. Configuração Lattes está preenchida; o lado Sucupira tem campos `TODO` e exige definição pelo responsável, não fornecida nesta preparação.

Opções: `--lado lattes|sucupira`, `--diagnostico`, `--aplicar`, `--sem-deteccao`, `--sem-ganho`, `--forcar`, `--exemplos`, `--timeout-lock`. Usa também `PG_CONNECT_TIMEOUT` (padrão 15 segundos).

**Não é somente leitura nem no diagnóstico:** `main` chama `criar_log` antes de testar `--diagnostico`. O caminho sem `--aplicar` cria/preenche log de correções e pode garantir índice/calcular tabelas temporárias; apenas a movimentação dos grupos depende de `--aplicar` e confirmação `SIM`. A aplicação usa locks, backup, INSERT/UPDATE/DELETE dos grupos e marcação do log. A origem Sucupira está incompleta; não há comando de correção Sucupira pronto a recomendar. O texto de ajuda “não altera nada” não cobre a criação de log que precede o diagnóstico.

## Experimentos históricos e diagnóstico

Não são testes unitários, não integram o fluxo de produção por padrão e podem acessar bancos/ES e gravar CSVs. Nos experimentos abaixo, PostgreSQL/ES são usados para leitura, embora nem todas as conexões imponham modo read-only no servidor. CSVs antigos podem ser sobrescritos pelos caminhos fixados no código.

| Script | Finalidade, entradas e saídas | Dependências / efeitos |
| --- | --- | --- |
| [02_testar_conexao.py](../scripts/02_testar_conexao.py) | Ping, informações do ES e existência do índice; sem parâmetros. | dotenv/ES; consulta serviço, não indexa. |
| [03_testar_postgresql.py](../scripts/03_testar_postgresql.py) | Conta pendentes Sucupira em `POSTGRES_*`; sem parâmetros. | dotenv/psycopg2; SELECT, não prepara tabelas. |
| [diaginostico_es.py](../scripts/diaginostico_es.py) | Contagem, mapping, agregação por ano e buscas por títulos de amostra; sem parâmetros. Nome original preservado. | dotenv/ES/urllib3; **executa consultas no import** e imprime metadados reais. Não importar em auditorias/testes gerais. |
| [05_testar_matching.py](../scripts/05_testar_matching.py) | Amostra de 100 artigos Lattes pendentes, busca ES, comparação de Dice e RapidFuzz opcional; limiar histórico 0,65. Saídas CSV em `resultados/`. | dotenv/psycopg2/ES/urllib3; rapidfuzz opcional, sem escrita SQL/ES. Sem CLI; constantes controlam o ensaio. |
| [06_testar_matchingV2.py](../scripts/06_testar_matchingV2.py) | Amostra individual de 100; exato em pendentes Sucupira e fuzzy por radicais, limiares 0,75/0,50; CSVs locais. | dotenv/psycopg2/ES/urllib3; sem escrita SQL/ES. Sugestão de índice em comentário não é DDL executado. |
| [07_testar_matchingv3.py](../scripts/07_testar_matchingv3.py) | Amostra de 100 grupos de `nova_tabela_lattes`; exato em pendentes Sucupira, fuzzy e expansão experimental; CSVs. | Mesmas dependências; leitura remota, sem CLI. |
| [08_matchingV2.py](../scripts/08_matchingV2.py) | Amostra de 100 grupos, exato entre tabelas agrupadas, fuzzy e contenção total; CSVs de decisões/pares. Não é autoria V2. | Mesmas dependências; leitura remota, configuração por constantes. |
| [teste_recuperacao.py](../scripts/teste_recuperacao.py) | Compara 100 hits vs 200 agrupados localmente, amostra de grupos já processados; `--amostra`, `--lote`, `--saida`. | Reutiliza `matching_escala`, biblioteca padrão e clientes dele; PostgreSQL explicitamente readonly, ES consulta; CSV de comparação. |
| [teste_recuperacao_1000.py](../scripts/teste_recuperacao_1000.py) | Mesmo objetivo com amostra padrão 1.000, lote 20 e tempos; mesmos parâmetros. | Leitura PG/ES e CSV; alerta que IDs agrupados são apenas os vistos nos hits. |
| [teste_recuperacao_anos.py](../scripts/teste_recuperacao_anos.py) | Amostra pendente estratificada por ano; `--amostra`, `--lote`, `--ano-inicio`, `--ano-fim`, `--saida`; exige divisão exata da amostra entre anos e disponibilidade em cada estrato. | Leitura PG/ES e CSV; não altera decisões. |

As amostras históricas usam sementes/ordenação documentadas em suas constantes, com janelas em geral 2014–2023. Não aplicar seus parâmetros implicitamente ao consolidado atual. Todos os clientes ES mantêm a configuração TLS existente, com validação desativada.

## Pós-integração e autoria

### [preparar_validacao_matches.py](../scripts/preparar_validacao_matches.py)

Apesar do nome, audita tabelas existentes somente com leitura PostgreSQL e não popula `validacao_matches`. Dependências: psycopg2/dotenv. Entradas: validação, títulos e, por padrão, pares de origem. Saída: contagens e avisos no console. `--skip-original-comparison` omite a comparação com fontes; `--top-ambiguous` controla a listagem. As contagens de referência são informadas no código, não resultados certificados para toda nova base. Passar na auditoria estrutural não equivale a comprovar identidade bibliográfica/autoria.

### [validar_autoria_matches.py](../scripts/validar_autoria_matches.py) — V1 exato

Entradas: grupos MATCH, candidatos completos e cada ID Lattes recuperado dos pendentes; autores das duas bases por conexões separadas. Dependências: psycopg2/dotenv e biblioteca padrão. Seleção por `--titulo` com `--ano`, ou `--top-ambiguous`; também `--dry-run`, `--batch-size`, `--max-comparisons`, `--output-dir`, `--verbose`. Limite padrão de 100.000 comparações.

Conjuntos por artigo; `nome_coautor` comparável, citação isolada excluída. Classes: `AUTORIA_IDENTICA`, `AUTORIA_CONTIDA`, `AUTORIA_PARCIAL`, `SEM_AUTORES_COMUNS`, `AUTORIA_INSUFICIENTE`. Métricas e ranking positivo racional não usam proveniência principal como peso. Fontes PostgreSQL read-only; CSVs e JSON em diretório local novo. Seu dry-run consulta fontes para estimar carga. [Método e formato detalhados](validar_autoria_matches.md).

### [validar_autoria_matches_v2.py](../scripts/validar_autoria_matches_v2.py) — experimental, suspenso

Preservado para histórico e testes sintéticos, não recomendado para novas execuções científicas. Inclui representações e estratégias de nomes, abreviação/aproximação e alinhamento experimental. Não substituir o baseline V1 por esse comportamento ao interpretar validações consolidadas. Dependências diretas externas continuam psycopg2/dotenv; algoritmos auxiliares estão no arquivo, não exigem instalar bibliotecas fuzzy adicionais.

Entradas similares ao V1 e configuração JSON opcional. CLI existente: seleção de grupo, dry-run, saída/lotes/limite, `--config`, `--matching-profile`, `--compare-baseline`, `--audit-seed`, além de verbose. Leitura PG e saídas locais. Nenhum comando operacional é recomendado enquanto suspenso. [Documentação histórica preservada](validar_autoria_matches_v2.md).

### [investigar_pos_integracao.py](../scripts/investigar_pos_integracao.py) — bibliografia e identificadores

Entradas: quatro CSVs (`artigos_sem_concordancia`, `autores_lattes_sem_concordancia`, `pares_sem_concordancia`, `autores_sucupira_candidatos`), preparados fora do script; metadados/JSON/perfis em ambas as bases. CLI: `--input-dir`, `--output-dir`, `--dry-run`. Dry-run **não conecta aos bancos**; a execução completa faz SELECT em conexões read-only, sem APIs externas.

Saídas: metadados originais/normalizados, proveniência das extrações, identificação de titulares/autores, evidências por par e resumos CSV/JSON. Mantém valores duplicados, DOI malformado/conflitante e estados ausentes separados. Não favorece Lattes globalmente ambíguo; ORCID tem validação conservadora e checksum. Data válida determina publicação; referência/ano relacional não a substituem. Diretório não vazio é recusado. [Detalhamento preservado](investigar_pos_integracao.md).

### [validar_autoria_global.py](../scripts/validar_autoria_global.py) — bloqueado por consistência das entradas

Reutiliza a autoria exata V1, sem fuzzy de nomes. Entradas: população MATCH, candidatos completos, vínculos individuais e autores. Dependências: psycopg2/dotenv por V1, biblioteca padrão incluindo SQLite e `fcntl` POSIX; extrator bibliográfico local quando solicitado. Saídas locais: manifesto SQLite, partes JSONL gzip, checkpoints, resumos por artigo/grupo/estrato, prioridades de revisão e metadados de execução. Fontes PG em `REPEATABLE READ` e modo read-only; nenhuma escrita PG.

Implementa modos dry-run, benchmark de 1.200 grupos e execução completa explícita, parâmetros de lote, exportação opcional por par, bibliografia opcional e retomada com assinaturas. Não carrega todas as comparações em memória. Todos os empates são preservados; ausência de autores não vira prova de falso match. O preparo inicial não tem retomada parcial; os lotes têm.

**Estado atual:** bloqueado por discrepâncias de consistência das entradas não resolvidas, conforme situação informada pela equipe. Não execute produção nem ajuste contagens de referência apenas para passar nos checks. As contagens fixadas no código são um contrato esperado, não evidência de execução concluída. O [documento existente](validar_autoria_global.md) registra testes e falhas de conexão anteriores; não é certificado de consistência atual.

Um ponto de contrato verificável por leitura do código: matching consolidado/pontual grava `diferenca_ano` absoluta, enquanto o auditador estrutural e o global verificam diferença assinada (`ano_sucupira - ano_lattes`). Também se deve conferir a relação entre quantidades declaradas nos grupos, arrays deduplicados e registros individuais pendentes. Esses são pontos a investigar, **não um diagnóstico confirmado de todas as discrepâncias**. Não foram alterados nem consultados bancos nesta preparação.

## Testes e reprodução sem dados privados

As quatro suítes em [tests/](../tests/) usam `unittest`. Fontes remotas são simuladas; saídas de teste ficam em diretórios temporários. [Fixtures](../tests/fixtures/README.md) incluem contrato sintético de nomes V2 e quatro CSVs sintéticos da investigação. Os dois testes extras que exigem o recorte real de 23.220 pares são opcionais quando esse recorte não acompanha o clone; os demais testes não devem depender dele. Os scripts de experimentos em `scripts/` não fazem parte da descoberta de testes.

SQL de preparação, snapshots, mapping ES, permissões, versão das bases e parâmetros efetivamente utilizados precisam ser arquivados pela equipe para reproduzir um experimento científico. Um clone com testes aprovados demonstra comportamento local do software, não recomputa automaticamente resultados publicados nem resolve a camada DOI ausente.

## Dependências, TLS e efeitos não óbvios

As versões do [requirements.txt](../requirements.txt) refletem o ambiente instalado inspecionado, não uma certificação de combinação de servidores. `ftfy` é usado pelo corretor e requer `wcwidth`; `rapidfuzz` só aparece no ensaio histórico 05. Não há uso de pandas/NumPy que justifique adicioná-los. Nenhum pacote foi instalado ou atualizado nesta tarefa.

Leitura de `.env` ao importar módulos não é uma consulta ao banco, mas importar [diaginostico_es.py](../scripts/diaginostico_es.py) efetivamente consulta ES. O índice atual não é recriado pelo indexador; já a tabela expandida é truncada pelo matching. Preparação DDL ocorre mesmo no modo de conferência do matching e no diagnóstico do corretor. A distinção de efeitos deve orientar as credenciais de cada comando.

TLS ES está com `verify_certs=False` ou constante falsa, frequentemente com avisos suprimidos. Nenhuma variável de CA está implementada. A situação foi documentada, sem alterar o runtime. [Publicação e auditoria de segurança](publicacao_github.md) tratam dados rastreados, histórico, exclusões e comandos que só devem ser usados após aprovação.
