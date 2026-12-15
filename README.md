# Integração Lattes–Sucupira

Repositório de pesquisa para integrar registros de artigos do Lattes e produções da Sucupira, preservando a origem dos candidatos e permitindo avaliar as correspondências por autoria e metadados bibliográficos. Nome previsto no GitHub: **`integracao-lattes-sucupira`**.

O Lattes organiza currículos e a produção declarada por pesquisadores. A Sucupira reúne informações da pós-graduação, incluindo produções e seus autores. As bases têm granularidades e representações diferentes; igualdade de título, nome ou periódico não constitui, isoladamente, prova de identidade de publicação ou pesquisador.

Este repositório publica **código, documentação e fixtures sintéticas**. Bases, credenciais, certificados, relatórios e resultados reais permanecem em armazenamento controlado pela equipe. Não há licença de dados implícita no compartilhamento do código; a equipe ainda deve definir licença de software e regras institucionais de acesso.

## Objetivos e estado atual

- Recuperar candidatos por título e ano, após a preparação das bases e a camada de DOI realizada fora deste repositório.
- Consolidar matching exato em SQL e recuperação aproximada de títulos no Elasticsearch, com Dice e contenção total.
- Preservar principal/secundários e expandir grupos para IDs individuais Lattes–Sucupira.
- Auditar a estrutura e avaliar autoria exata V1 e evidências bibliográficas separadamente das decisões originais.

O matching consolidado está em [matching_escala.py](scripts/matching_escala.py), com reprocessamento específico em [matching_escala_reprocessamento.py](scripts/matching_escala_reprocessamento.py). Os experimentos históricos são preservados com seus nomes originais. A validação exata de autoria V1 está disponível; **a autoria V2 está suspensa**. A validação global está implementada, mas **bloqueada por divergências de consistência das entradas ainda não resolvidas**. Testes simulados não comprovam a conclusão de uma avaliação global real. Os documentos de experimentos anteriores são preservados como registros históricos.

## Arquitetura

```mermaid
flowchart TD
    L[Dados Lattes autorizados] --> P[Preparação e normalização SQL externas]
    S[Dados Sucupira autorizados] --> P
    P --> D[Camada DOI e seleção de pendentes externas]
    D --> I[Pendentes individuais por ID]
    D --> G[Tabelas agrupadas por título e ano com arrays de IDs]
    I --> E[Indexação Sucupira no Elasticsearch]
    G --> X[Matching exato SQL]
    X --> F[Pendentes: Elasticsearch e Dice ou contenção]
    E --> F
    X --> M[Títulos e candidatos de integração]
    F --> M
    M --> A[Expansão para pares de IDs individuais]
    M --> V[Auditoria estrutural e validação exata de autoria V1]
    I --> V
    V --> B[Investigação bibliográfica e identificadores]
    M --> Q[Validação global: bloqueada por consistência das entradas]
```

Os blocos externos não têm implementação SQL completa distribuída aqui. A indexação atual grava documentos individuais; o contrato entre esses documentos, os grupos relacionais e a completude dos IDs precisa ser conferido pela equipe. Veja [pipeline técnico](docs/pipeline_integracao.md).

## Estrutura

```text
integracao-lattes-sucupira/
├── README.md
├── .env.example
├── .gitignore
├── requirements.txt
├── scripts/                    # nomes e caminhos originais preservados
├── tests/
│   └── fixtures/               # exemplos sintéticos, inclusive CSVs
├── docs/
│   ├── pipeline_integracao.md
│   ├── publicacao_github.md
│   └── ...                     # documentação existente de validações
└── resultados/                 # apenas local; não publicar
```

## Pré-requisitos

- Ambiente de referência inspecionado: **Python 3.12.14**. Não há matriz de compatibilidade certificada para outras versões. Autoria V2 usa recursos de Python moderno; o global utiliza `fcntl`, exigindo Linux/macOS ou ambiente POSIX equivalente, como WSL.
- PostgreSQL com as tabelas externas descritas abaixo. O código usa arrays, `unnest`, funções de janela e operações em lotes. O global utiliza `hashtextextended`; sua versão e o contrato das fontes devem ser confirmados pelo operador. Não há DDL completo de provisionamento nem versão mínima de servidor certificada.
- Elasticsearch com índice existente `sucupira_camada2_v1`. O cliente fixado é `elasticsearch==9.5.1`; isso não comprova a versão do servidor nem compatibilidade com todas as versões. Confirmar a matriz cliente/servidor usada pela equipe.
- Acesso autorizado aos dois PostgreSQL e ao Elasticsearch; eventuais túneis e certificados são fornecidos separadamente.
- Git funcional para a publicação. Nesta preparação, o Git do macOS não iniciou por falta das ferramentas de linha de comando; não foram instaladas ferramentas.

### Instalação e ambiente

Na raiz do projeto, em uma máquina de desenvolvimento autorizada:

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
cp .env.example .env
```

A instalação acima é uma instrução para o operador; esta preparação não instala nem atualiza pacotes. Edite o `.env` localmente, sem publicar seus valores. [`.env.example`](.env.example) contém somente placeholders e os nomes efetivamente consumidos pelo código.

`POSTGRES_*` aponta para o banco Lattes, que também deve expor as tabelas agrupadas de integração dos dois lados. `POSTGRES_SUCUPIRA_*` é usado pelas validações para autores, perfis e produções completas Sucupira. O indexador atual usa `POSTGRES_*`, não o segundo conjunto. Elasticsearch usa `ELASTICSEARCH_URL`, `ELASTICSEARCH_USER` e `ELASTICSEARCH_PASSWORD`. `PG_CONNECT_TIMEOUT` é opcional e específico do utilitário de codificação. Alterar constantes Python, como janelas anuais e limiares, é uma mudança de protocolo e deve ser registrada; não há variáveis `.env` implementadas para esses parâmetros.

As dependências diretas são `psycopg2-binary`, `python-dotenv`, `elasticsearch`, `urllib3`, `ftfy` e `rapidfuzz` (comparação opcional no experimento histórico 05). As dependências transitivas fixadas existentes foram mantidas; `wcwidth` acompanha `ftfy`. Os testes usam `unittest`, sem exigir pytest, pandas ou NumPy.

## Banco e índice necessários

| Objeto | Contrato consumido e responsabilidade |
| --- | --- |
| `public.nova_tabela_lattes`, `public.nova_tabela_sucupira` | Grupos com `titulo_normalizado_v2`, `ano_normalizado` e `ids` como array; preparação externa. Devem estar acessíveis pela conexão Lattes. |
| `integracao.camada2_pendentes_lattes` | IDs individuais `id_artigo_lattes`, `lattes`, `titulo`, `titulo_normalizado_v2`, `ano_normalizado`; preparação externa. |
| `integracao.camada2_pendentes_sucupira` | `id_producao`, `titulo_normalizado_v2`, `ano_normalizado`; fonte do indexador e de experimentos históricos. |
| `integracao.matching_titulos`, `matching_pares_titulo`, `matching_lattes_sucupira`, `matching_candidatos_es` | Criados pelo matching consolidado; decisões por grupo, candidatos, expansão e auditoria limitada de hits. |
| `integracao.validacao_matches` | Fonte externa das validações; [preparar_validacao_matches.py](scripts/preparar_validacao_matches.py) **audita**, não cria/popula essa tabela. |
| `public.autores_artigo_limpos`, `public.autores_producao` | Autoria por artigo/produção; ver colunas e índices no [contrato técnico](docs/pipeline_integracao.md#contratos-de-banco). |
| `public.artigos_lattes_limpos`, `public.curriculos_completos`, `public.producoes_completas`, `public.perfis_autores` | Metadados e identificadores usados pela investigação; não são provisionados pelos validadores. |
| `integracao.normalizar_titulo_v2` | Função externa referenciada pelo utilitário de correção de codificação. |

Os índices de origem `(titulo_normalizado_v2, ano_normalizado)` nas tabelas agrupadas e `(ano_normalizado, titulo_normalizado_v2)` no Lattes são criados pelo matching quando `CRIAR_INDICES=True`; o fuzzy também executa `ANALYZE`. Para validação em escala, são importantes os índices em `autores_artigo_limpos(id_artigo)` e `autores_producao(id_producao)`. Sua criação não faz parte dos validadores somente leitura. Não há migrations, views ou SQL completo da camada DOI/seleção de pendentes para reconstruir tudo a partir dos dados brutos.

## Execução: efeitos diferentes exigem permissões diferentes

Os comandos abaixo documentam a implementação; **não foram executados nesta preparação**. Rodar da raiz do projeto. Antes de executar tarefas com escrita, o operador deve revisar permissões, versões e backups.

### Indexação: lê PostgreSQL, escreve Elasticsearch

```bash
python scripts/04_indexar_sucupira.py
```

Exige índice já existente; não cria seu mapping. Lê pendentes Sucupira entre 2013–2024, em blocos de 1.000, e grava `id_producao`, `titulo`, `ano`, usando o ID da produção como `_id`. Reexecuções sobrescrevem documentos de mesmo ID e fazem `refresh`. Não deletam automaticamente documentos que deixaram a fonte. O mapping/analyzer inicial não é distribuído. **TLS é validado de forma insegura no código atual**, conforme a seção de segurança.

### Matching consolidado: escreve PostgreSQL

```bash
python scripts/matching_escala.py --etapa exato
python scripts/matching_escala.py --etapa fuzzy --lote 200
python scripts/matching_escala.py --etapa expandir
```

O padrão sem `--etapa` é `tudo`, com escrita. `--limite N` limita títulos fuzzy, não transforma a execução em dry-run. `--ano-min` e `--ano-max` alteram a janela Lattes, atualmente 2012–2025; a Sucupira está configurada em 2013–2024, com tolerância de ±1 ano. O fluxo exato usa igualdade do título normalizado e a tolerância anual. Não reprocessa grupos que já tenham entrada em `matching_titulos`.

O fuzzy recupera até 100 hits por título. A decisão usa **Dice simétrico** `2 × |A ∩ B| / (|A| + |B|)`, onde A e B são conjuntos dos primeiros cinco caracteres dos tokens normalizados, sem stopwords e tokens de um caractere. A normalização remove diacríticos e pontuação e colapsa espaços. Contenção total exige que o título menor seja uma sequência contígua no **início ou fim** do maior, com pelo menos seis palavras e proporção de palavras excedentes de até 0,40; aqui são usadas as palavras normalizadas completas, não os radicais do Dice.

| Classificação/regra | Comportamento atual |
| --- | --- |
| `MATCH` / `exato` | Título normalizado idêntico e ano dentro da tolerância; nota 1. |
| `MATCH` / `dice` | Dice ≥ 0,75. |
| `MATCH` / `contencao_total` | Vencedor atende à contenção e tem Dice < 0,75. |
| `REVISAO` | 0,50 ≤ Dice < 0,75, sem promoção pela contenção. |
| `SEM_MATCH` | Dice < 0,50 sem contenção, ou nenhum candidato utilizável. |
| `ERRO` | Falha de recuperação; tratamento e nova tentativa em execução posterior. |

Contenção, nota, diferença de ano, ano Sucupira, ID e título entram na seleção determinística do vencedor. Só o título vencedor tem IDs expandidos entre os hits retornados. Principal/secundários são proveniência da integração; não são pesos na validação de autoria. O consolidado grava até dez candidatos de auditoria por grupo, **não todos os hits**. Mais detalhes e diferenças de desempate entre exato/fuzzy estão no [pipeline técnico](docs/pipeline_integracao.md).

**Expansão e limpeza são destrutivas:** `--etapa expandir` trunca e reconstrói `matching_lattes_sucupira`. `--limpar` pede `SIM` e trunca as quatro tabelas de saída. Mesmo `--conferir CAMINHO.csv` chama preparação DDL antes da conferência; o programa de matching não oferece conexão explicitamente somente leitura em nenhum modo.

### Reprocessamento: substitui decisões existentes

```bash
python scripts/matching_escala_reprocessamento.py --etapa fuzzy \
  --reprocessar-titulo --titulo 'TITULO_NORMALIZADO_A_REVISAR' --ano 2020
```

Exige grupo já processado; substitui título, pares e candidatos em transação. Essa variante mantém janela Lattes 2014–2023 e lógica de execução própria; não é um simples alias do consolidado. A tabela expandida só fica sincronizada após reconstrução explícita, que também escreve e trunca. Não execute `--limpar` para simular reprocessamento pontual.

### Pós-integração: fontes PostgreSQL somente leitura

```bash
python scripts/preparar_validacao_matches.py
python scripts/validar_autoria_matches.py --titulo editorial --ano 2020 --dry-run
python scripts/validar_autoria_matches.py --titulo editorial --ano 2020 \
  --output-dir resultados/validacao_autoria/revisao_local
```

O auditador verifica estrutura e contagens; o V1 compara conjuntos de nomes **por artigo Lattes**, sem unir autores de IDs diferentes, com métricas Dice/Jaccard/overlap/coberturas e cinco classes de autoria. Nomes apenas de citação não entram no baseline exato. Autoria insuficiente não vira zero; zero concordância não prova falso MATCH. As execuções reais dependem de fontes externas e escrevem somente arquivos locais. Veja [V1](docs/validar_autoria_matches.md), [investigação bibliográfica](docs/investigar_pos_integracao.md) e [global](docs/validar_autoria_global.md).

```bash
# Somente arquivos locais: valida referências sem conectar aos bancos.
python scripts/investigar_pos_integracao.py \
  --input-dir tests/fixtures/pos_integracao --dry-run
```

A investigação completa exige quatro CSVs preparados externamente e lê metadados/identificadores locais. Mantém DOI conflitante/malformado, rótulos duplicados, proveniência e anos de publicação/referência separados. Identificadores do titular não equivalem a autoria completa; ISSN/periódico não prova identidade de publicação.

O global possui `--dry-run`, `--benchmark`, `--execute-full`, `--batch-size`, `--author-batch-size`, `--output-dir`, `--resume`, `--pair-export`, `--bibliography` e `--ambiguous-threshold`. Seu **dry-run acessa bancos e prepara manifesto**. Não há comando de execução global recomendado enquanto as divergências de entradas permanecerem abertas. A V2, descrita em [documentação histórica](docs/validar_autoria_matches_v2.md), não integra o procedimento consolidado.

## Verificações locais reproduzíveis

```bash
python -m compileall -q scripts tests
python -m unittest discover -s tests -v
python -m pip check
```

Essas verificações não executam os programas de integração. Descubra testes **apenas em `tests/`**: alguns scripts históricos, em especial [diaginostico_es.py](scripts/diaginostico_es.py), acessam serviços ao importar. Os testes usam mocks e arquivos temporários. Fixtures sintéticas acompanham o código; dois testes adicionais dos 23.220 pares só executam quando o recorte real está disponível localmente e são ignorados explicitamente em um clone limpo. Não se exige acesso a bases privadas para a suíte pública. Testar V2 em memória não retoma o experimento com bancos.

## Limitações e pendências de reprodução

- SQL completo da camada DOI, limpeza inicial, tabelas agrupadas/pendentes e extração `validacao_matches` não foi fornecido. Não é possível reproduzir a integração desde os dados brutos só com este clone.
- Mapping/analyzers e política de atualização completa do índice Elasticsearch precisam ser versionados pela equipe; a indexação existente é individual e a recuperação é limitada aos hits vistos.
- A janela do reprocessamento difere da janela atual do consolidado. Mudanças de regras exigem controle de versões e snapshots das entradas, não reaproveitamento indiscriminado de resultados antigos.
- Há contratos divergentes de diferença de ano: o matching grava valor absoluto; auditador/global esperam diferença assinada em determinadas verificações. Documenta-se o ponto a reconciliar, sem alterar a implementação nem atribuir a ele todas as divergências globais.
- Testes existentes se concentram nas validações. Não substituem ensaio controlado do matching com bancos/índice provisionados.
- Autoria V2 permanece suspensa; avaliação global permanece bloqueada. Nenhuma nova execução científica, conclusão global ou métrica de desempenho real foi produzida nesta preparação.

## Segurança e publicação

Clientes Elasticsearch existentes usam `verify_certs=False`, ou a constante equivalente falsa; vários suprimem avisos TLS. HTTPS sem verificação do certificado não autentica o servidor. O comportamento não foi alterado nesta tarefa. Não há suporte implementado a `ELASTICSEARCH_CA_CERTS` ou equivalente; adicionar uma variável fictícia não corrige o problema. A correção TLS deve ser uma mudança específica, revisada e testada antes de uso fora de ambiente autorizado.

Use contas de menor privilégio: validadores com leitura, matching com as permissões de escrita necessárias e credenciais Elasticsearch separadas. Não compartilhe `.env`, dados pessoais, nomes/identificadores de pesquisadores, certificados, dumps ou resultados reais em issues e anexos sem autorização institucional. Logs e erros também podem conter metadados das bases.

[`.gitignore`](.gitignore) preserva fixtures e exclui segredos/artefatos, mas **não retira arquivos já rastreados nem apaga histórico**. A auditoria encontrou CSVs de resultados no índice Git e em objetos de commits locais. **Não publicar o histórico atual diretamente.** A lista de arquivos aprováveis, achados e comandos para criar uma cópia limpa, sem apagar resultados locais, está em [publicação no GitHub](docs/publicacao_github.md). Nenhum commit, push ou repositório remoto foi criado nesta tarefa.
