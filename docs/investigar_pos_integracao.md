# Investigação pós-integração bibliográfica e de identificadores

O script [`scripts/investigar_pos_integracao.py`](../scripts/investigar_pos_integracao.py) é um experimento independente do V1/V2. Ele lê os quatro CSVs de `resultados/investigacao_pos_integracao/editorial_2020/`, valida IDs, unicidade e referências, e preserva os 23.220 pares originais.

## Regras

- As consultas PostgreSQL são somente leitura, usam `POSTGRES_*` para Lattes e `POSTGRES_SUCUPIRA_*` para Sucupira, com `default_transaction_read_only=on` e `ANY(%s)` em lotes. IDs de artigos e produções são inteiros; IDs de currículos permanecem strings com zeros iniciais. A conversão de `9223372036854775807.0` não passa por `float`.
- Na base Lattes, ambos os campos `doi` e `doi_normalizado` são inspecionados. Na Sucupira, são inspecionadas todas as ocorrências de Número do DOI, URL do DOI e URL. Candidatos distintos ficam em `doi_candidatos_normalizados`; conflitos em qualquer base geram `CONFLITANTE` no par, sem evidência bibliográfica forte.
- `doi_campos_status` diferencia valores ausentes, válidos e malformados por ocorrência. URL genérica sem indicação de DOI recebe `SEM_DOI`. `doi_valor_invalido` sinaliza um campo malformado mesmo quando outro recupera um candidato válido. DOI e ISSN malformados não viram simplesmente ausentes na comparação.
- `detalhamento` é interpretado pelo rótulo `item`. Rótulos repetidos preservam **todos** os valores, inclusive repetições iguais, em listas `original_*`; valores distintos geram `valores_conflitantes:*`. Campos bibliográficos complementares com valores normalizados distintos recebem `CONFLITANTE`, sem escolher o primeiro. JSON inesperado e itens inválidos viram alertas.
- `dados_original` preserva o registro relacional Lattes ou o JSON Sucupira completo. `detalhamento_proveniencia` guarda rótulos, valores e índices originais (base zero); `doi_proveniencia` guarda fonte, ocorrência por campo (base um), valor original e DOI extraído.
- ISSN, periódico, volume, fascículo, série e páginas mantêm valores originais e normalizados. Fascículo e série nunca são combinados. ISSN é validado pelo formato, sem consulta externa ou certificação do periódico.
- `ano_publicacao` vem somente de `dataPublicacao` válida: data ISO, data/hora ISO ou `DD/MM/AAAA`. `data_publicacao_status` diferencia `AUSENTE`, `MALFORMADO` e `VALIDO`. Ano isolado não é data. Não há substituição por `anoBase` nem pelo ano relacional.
- Os pares mantêm `status_ano_publicacao`, `status_ano_relacional` e `status_ano_referencia`, comparando separadamente o ano Lattes com a data de publicação, `producoes_completas.ano` e `anoBase`. `status_ano` é um alias da comparação de **publicação**, para compatibilidade.
- ORCID só aceita formato compacto, hifenizado, URL `http(s)://orcid.org/` ou prefixo `ORCID:` reconhecido, sempre com checksum válido e `X` final maiúsculo. Caracteres arbitrários não são removidos. Valores malformados permanecem identificáveis; placeholders conhecidos são ausentes. Lattes deve ter 16 dígitos, preservando zeros iniciais; sequências de um único dígito, inclusive todos zeros, são rejeitadas.
- Lattes do currículo é comparado somente com Lattes dos autores Sucupira; ORCID válido é comparado separadamente. O escopo é `TITULAR_CURRICULO_ENTRE_AUTORES_SUCUPIRA`, sem atribuir identificadores aos coautores Lattes ou comprovar igualdade das listas de autoria. ResearcherID e Scopus são exportados, não usados para inferência.
- `compartilha_*_titular` registra compartilhamento válido; `compartilha_*_titular_nao_ambiguo` exclui identificadores associados a mais de um `id_pessoa` em **todos** os perfis Sucupira. As consultas globais agrupam variantes normalizadas de Lattes e ORCID, sem limitar a contagem ao recorte.
- `conflito_orcid_titular` sinaliza ORCID válido diferente no autor que compartilha Lattes; `conflito_lattes_titular` sinaliza Lattes válido diferente no autor que compartilha ORCID. Outros coautores com IDs diferentes não geram conflito por si só. Identidade confiável exige um identificador compartilhado não ambíguo e ausência de conflito cruzado na linha que sustenta a evidência.
- ORCID/Lattes ausentes não são discordância. Não há nomes aproximados, pesos, limiares ou decisão final MATCH.

## Interpretação das evidências e do resumo

- `evidencia_bibliografica_forte`: DOI válido concordante e sem conflito de DOI em qualquer base.
- `evidencia_identidade_pesquisador`: identidade confiável do titular encontrada entre os autores Sucupira. Não determina identidade da publicação nem igualdade de autoria.
- `evidencia_complementar_periodico`: ISSN e periódico concordantes. **Sozinha, não indica identidade da publicação e não entra em evidência positiva.**
- `evidencia_positiva`: união de evidência bibliográfica forte e identidade confiável. Um par pode ter ambas, mas conta uma vez nessa união. Não é classificação MATCH.

O resumo informa cobertura de registros e preenchimento de campos por base; DOI recuperado fora do campo primário (Lattes: `doi_normalizado`; Sucupira: Número do DOI), inclusive recuperação sem primário válido; conflitos de DOI por registro de cada base; datas ausentes/malformadas; identificadores globais ambíguos e artigos distintos com compartilhamento de Lattes, ORCID ou ambos na mesma linha de autoria. A recuperação alternativa inclui candidatos adicionais conflitantes, apresentados separadamente das concordâncias.

As quantidades de linhas de autoria e de pesquisadores distintos por `id_pessoa` são separadas. Status de identificadores são contados por linha e por pesquisador; um pesquisador pode aparecer em mais de uma categoria se seus registros diferirem. Os totais de artigos com e sem evidência positiva incluem artigos sem candidatos. Os nomes legados `matching_doi` e `matching_issn_periodico` são apenas contadores de concordância, sem decisão MATCH.

## Saídas

O diretório padrão `resultados/investigacao_pos_integracao/editorial_2020_metadados/` não é sobrescrito quando já contém arquivos. Cada arquivo também é aberto em modo de criação exclusiva. São produzidos metadados Lattes/Sucupira, identificadores de titulares e autores, `evidencias_por_par.csv`, `resumo_por_artigo.csv` e `resumo_investigacao.json`. Todos os CSVs usam a união das chaves de todas as linhas, em ordem alfabética, e estruturas complexas são serializadas em JSON.

O script verifica contagem, ordem e campos originais dos pares antes da exportação. `pares_entrada`, `pares` e `pares_preservados` permitem conferir a contagem no resumo. Os 23.220 pares do recorte atual são preservados mesmo sem metadados; essa quantidade não é fixada no código, permitindo outros recortes. O resumo agrupa os pares uma única vez por artigo, sem varrer toda a lista para cada artigo nem procurar dicionários em listas de evidências positivas. As categorias de evidência se sobrepõem e não devem ser somadas como matches únicos.

## Validação local sem bancos

```bash
python -m unittest discover -s tests -p 'test_investigar_pos_integracao.py' -v
python scripts/investigar_pos_integracao.py --dry-run
```

Os testes de regressão em [`tests/test_investigar_pos_integracao.py`](../tests/test_investigar_pos_integracao.py) verificam parâmetros SQL inteiros por cursor simulado, bigint, validação conservadora, duplicatas e proveniência, conflitos/ambiguidade de identificadores, anos separados, colunas heterogêneas e totais sobrepostos. A exportação dos 23.220 pares é testada com recuperação de banco simulada e saída temporária, incluindo recusa de sobrescrita. Isso não valida a execução ou o plano das consultas no PostgreSQL real; essa parte permanece sujeita à revisão estática até a execução autorizada pelo operador.

## Execução

```bash
python scripts/investigar_pos_integracao.py --dry-run
python scripts/investigar_pos_integracao.py --output-dir resultados/investigacao_pos_integracao/editorial_2020_metadados
```

O segundo comando é a investigação completa e deve ser executado somente após revisão do operador. O script não consulta OpenAlex, ORCID ou qualquer API externa e não altera objetos do banco.
