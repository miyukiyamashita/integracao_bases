# Preparação para publicação no GitHub

Destino previsto: **`integracao-lattes-sucupira`**, para compartilhamento com a equipe acadêmica. Não foi criado repositório remoto, commit ou push nesta preparação. Nenhum arquivo de dados local foi apagado; o índice e o histórico Git existentes não foram alterados.

## Escopo dos arquivos preparados

- Criados: [README](../README.md), [modelo de ambiente](../.env.example), [pipeline técnico](pipeline_integracao.md), este documento, [explicação das fixtures](../tests/fixtures/README.md) e quatro [CSVs sintéticos](../tests/fixtures/pos_integracao/).
- Atualizados: [exclusões Git](../.gitignore), [dependências](../requirements.txt) e [testes da investigação](../tests/test_investigar_pos_integracao.py).
- Todos os 19 scripts foram preservados, sem renomear/mover ou alterar algoritmos/decisões. Os quatro documentos anteriores de validação foram preservados.
- Os dois testes dependentes do recorte privado só são ignorados se seus quatro CSVs locais não existirem. Foi acrescentado um teste de referências/exportação com fixtures sintéticas para o clone público.
- Foram adicionados `ftfy==6.3.1`, `rapidfuzz==3.14.6` e `wcwidth==0.9.2`, correspondentes ao ambiente instalado. As versões existentes foram mantidas. Não foi feita instalação/atualização de pacotes.

## Achados Git e segurança

O executável `/usr/bin/git` não iniciou, solicitando as ferramentas de linha de comando do macOS. Não foram instaladas ferramentas. Como alternativa somente leitura, foram decodificados o índice Git v2 e objetos soltos/empacotados com a biblioteca padrão Python; as identidades dos objetos foram verificadas por SHA-1. Isso permite inspecionar conteúdo e rastreamento, mas **não substitui a verificação final nativa de `git status`, refs publicáveis e `git check-ignore`**.

Achados no início desta preparação:

- Branch indicada por HEAD: `main`; já existe um remoto chamado `origin`, que não foi alterado. Sua URL e valores de configuração não são reproduzidos neste documento.
- O índice contém 21 arquivos: dois arquivos de configuração, oito scripts históricos e **11 CSVs em `resultados/`**. As versões de trabalho desses arquivos coincidiam com o índice antes das alterações desta tarefa.
- Os 11 CSVs rastreados são `matches_aceitos.csv`, `matching_100_lattes.csv`, `matching_100_lattes_50.csv`, `matching_100_lattes_65.csv`, `matching_100_lattes_70.csv`, `matching_100_lattes_v2.csv`, `melhores_pares_todos.csv`, `pares_candidatos.csv`, `resultado_matching_todos.csv`, `resultado_todos.csv` e `revisao_manual.csv`, todos sob `resultados/`.
- Foram verificados 210 objetos e identificados 37 commits locais, **incluindo objetos de commits não necessariamente alcançáveis pela branch atual**. Suas árvores incluem também CSVs de comparações e saídas de autoria/investigação. Não se presume que todos esses commits tenham sido publicados ou sejam alcançáveis por HEAD.
- Não foram encontrados caminhos `.env`/chaves privadas nas árvores de commits examinadas, padrões pesquisados de tokens GitHub, chaves AWS, cabeçalhos de chave privada ou URLs com usuário/senha, nem reutilização dos valores secretos do `.env` atual nesses objetos e nos fontes/documentos/configuração examinados. Nenhum valor de credencial foi impresso.
- `.env`, ambiente virtual e resultados reais existem apenas como insumos locais nesta tarefa. Ausência de padrões conhecidos **não garante ausência de todos os segredos ou dados pessoais**. CSVs com títulos, autores e identificadores são dados de pesquisa e não fazem parte do conjunto publicável.

**Bloqueio de publicação direta:** adicionar regras ao `.gitignore` não retira arquivos do índice nem elimina dados de commits antigos. Não usar `git add .`, `git push --all`, `git push --mirror` ou um push do histórico atual. Apenas remover resultados do próximo commit também deixaria versões antigas no histórico.

A recomendação é preparar, após aprovação, **outro diretório sem `.git` nem dados**, com os arquivos permitidos abaixo, e iniciar um histórico novo. Isso preserva o repositório original, seus experimentos e o remoto atual. Saneamento do histórico antigo ou rotação de credenciais, se uma exposição vier a ser confirmada, seriam tarefas separadas; nenhuma reescrita foi feita aqui.

TLS Elasticsearch permanece inseguro no runtime: `verify_certs=False` ou constante equivalente falsa e, em vários clientes, supressão de warnings. Não se adicionou variável fictícia de CA ao modelo. Não há certificação de segurança do transporte enquanto esse comportamento persistir. Logs de diagnóstico podem revelar títulos, autores ou endereços de infraestrutura mesmo sem senha.

## Arquivos adequados ao commit inicial

Conjunto permitido, sujeito à revisão da equipe:

```text
.gitignore
.env.example
README.md
requirements.txt
scripts/*.py                              # 19 scripts auditados
docs/pipeline_integracao.md
docs/publicacao_github.md
docs/investigar_pos_integracao.md
docs/validar_autoria_global.md
docs/validar_autoria_matches.md
docs/validar_autoria_matches_v2.md
tests/test_investigar_pos_integracao.py
tests/test_validar_autoria_global.py
tests/test_validar_autoria_matches.py
tests/test_validar_autoria_matches_v2.py
tests/fixtures/README.md
tests/fixtures/autoria_v2_name_contract.json
tests/fixtures/pos_integracao/artigos_sem_concordancia.csv
tests/fixtures/pos_integracao/autores_lattes_sem_concordancia.csv
tests/fixtures/pos_integracao/autores_sucupira_candidatos.csv
tests/fixtures/pos_integracao/pares_sem_concordancia.csv
```

Não incluir `.env`, `.venv`, certificados/chaves, `.git` antigo, caches, logs, bancos SQLite/checkpoints, CSVs reais da raiz ou qualquer conteúdo de `resultados/`. O contrato JSON V2 já existente e os novos CSVs sintéticos são mantidos, sem copiar dados de pesquisadores para fixtures.

Mensagem recomendada:

```text
chore: prepara pipeline Lattes–Sucupira para compartilhamento acadêmico
```

## Pré-requisitos ainda ausentes

- SQL/migrations completos da camada DOI, preparação/limpeza inicial, pendentes, tabelas agrupadas e extração `validacao_matches`.
- Mapping/analyzers e procedimento de provisionamento inicial do índice ES; conferência de completude de IDs individuais versus grupos recuperados.
- Resolução das divergências de consistência das entradas da validação global, incluindo os contratos de diferença de ano; não contornar os checks.
- Ajuste TLS em tarefa específica, com teste da infraestrutura; versões de servidor certificadas, política de credenciais e permissões por papel.
- Licença de software, política de dados, responsáveis pela manutenção e permissões do time no GitHub. Não foram inventados nomes institucionais, licenças ou acordos de acesso.
- Git funcional para concluir verificações nativas e, depois de aprovação, publicar.

## Publicação após aprovação explícita

Estes comandos são **instruções, não ações executadas**. Executar em shell POSIX a partir da raiz atual. O Git precisa estar funcional e com identidade do responsável configurada; a equipe deve aprovar os arquivos e definir `GITHUB_OWNER`. Crie previamente no GitHub um repositório **privado e vazio**, sem README inicial, com o nome `integracao-lattes-sucupira`, na conta/organização autorizada. Não é necessário reutilizar o remoto atual.

### 1. Cópia limpa sem histórico ou resultados

```bash
# O nome de destino deve estar livre; não sobrescreva outra preparação.
publish_dir="../integracao-lattes-sucupira"
if [ -e "$publish_dir" ]; then
  echo "Destino já existe; escolha outro diretório vazio e revise antes de continuar."
else
  mkdir "$publish_dir"
  cp .gitignore .env.example README.md requirements.txt "$publish_dir/"
  rsync -a --exclude='__pycache__/' --include='*/' --include='*.py' --exclude='*' scripts/ "$publish_dir/scripts/"
  rsync -a --exclude='__pycache__/' --include='*/' --include='*.md' --exclude='*' docs/ "$publish_dir/docs/"
  rsync -a --exclude='__pycache__/' --include='*/' --include='*.py' --include='*.md' --include='*.json' \
    --include='*.csv' --exclude='*' tests/ "$publish_dir/tests/"
fi
```

Se o destino já existir ou qualquer cópia falhar, **pare aqui**; não prossiga com um destino antigo/parcial. O comando não copia `.git`, `.env`, resultados ou ambientes virtuais. As seleções de tipos pressupõem o inventário auditado; confirme que nenhum dado real novo foi colocado em `tests/fixtures/` antes de copiar.

### 2. Verificação nativa e commit inicial na cópia

```bash
cd "$publish_dir"
git init -b main
git check-ignore -v --no-index .env .venv/bin/python resultados/exemplo.csv \
  exemplo.csv execution.sqlite checkpoint.json certs/http_ca.crt

# Estes arquivos DEVEM ficar sem saída e retornar status 1 (não ignorados).
git check-ignore -v --no-index .env.example README.md \
  tests/fixtures/autoria_v2_name_contract.json \
  tests/fixtures/pos_integracao/pares_sem_concordancia.csv

# Conferir novamente os testes com o Python 3.12 e dependências instaladas.
# Não execute os scripts de integração para testar a cópia.
python -m unittest discover -s tests -v
git add -- .gitignore .env.example README.md requirements.txt scripts docs tests
git diff --cached --check
git diff --cached --name-only
git status --short
git ls-files -- resultados .env .venv
```

A última consulta deve produzir saída vazia. Confira que apenas os CSVs sintéticos de fixtures foram selecionados. Revise o diff completo localmente antes do commit; não cole seu conteúdo em chats/issues se tiver dúvidas sobre segredos. Se houver qualquer falha de testes ou dado inesperado, não faça commit/push.

```bash
git commit -m "chore: prepara pipeline Lattes–Sucupira para compartilhamento acadêmico"
```

### 3. Remoto novo e push

Substitua o placeholder pelo usuário/organização autorizado; a chave SSH deve estar configurada por quem publica. Não use URL contendo token/senha.

```bash
GITHUB_OWNER="SUBSTITUA_PELO_USUARIO_OU_ORGANIZACAO"
git remote add origin "git@github.com:${GITHUB_OWNER}/integracao-lattes-sucupira.git"
git push -u origin main
```

Esses comandos criam/publicam apenas o histórico novo da cópia. Não executar push do diretório original. A concessão de acesso aos membros da equipe é uma etapa administrativa posterior e não foi realizada nesta tarefa.

## Verificações realizadas nesta preparação

Verificações executadas em **15/12/2026**, sem consultas de integração, indexação, validação científica de produção ou APIs externas:

| Verificação | Resultado efetivamente observado |
| --- | --- |
| Sintaxe dos 19 scripts e quatro arquivos de teste | 23 arquivos compilados em memória, sem importar/rodar programas de integração. |
| Suíte no projeto local | 117 testes, todos aprovados, em 4,402 s; os dois testes de recorte local também executaram com bancos simulados. |
| Cópia temporária com apenas os 39 arquivos permitidos | 117 testes descobertos: 115 aprovados e dois ignorados explicitamente pela ausência do recorte privado, em 1,852 s. Sem `.env`, `.git` ou `resultados/` na cópia. |
| Consistência do ambiente | `python -m pip check`: `No broken requirements found.`; os 15 pins do requirements coincidem com versões já instaladas. Não foi testada uma reinstalação a partir da rede. |
| Modelo de ambiente | Todas as atribuições ativas usam placeholders; nenhum valor real copiado. |
| Segurança dos arquivos permitidos | Nenhum dos padrões de segredo pesquisados ou valores secretos atuais encontrado nos 39 arquivos. |
| Exclusões | 41 casos de inclusão/exclusão verificados estaticamente, incluindo `.env.example`, resultados, SQLite, certificados e fixtures CSV. **`git check-ignore` nativo pendente** por indisponibilidade do Git. |
| Links Markdown locais | Nenhum destino inexistente no README e documentos de `docs/`. |
| Diagnósticos do editor no teste alterado | Nenhum erro reportado. |

A inspeção de histórico por objetos está descrita acima; não se alega execução bem-sucedida de `git status`, `git log` ou `git check-ignore`. O conjunto de 39 arquivos é uma lista de publicação proposta; não foi colocado no índice. A cópia temporária usada para testes foi descartada automaticamente e não é o novo repositório de publicação.
