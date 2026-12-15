import argparse
import csv
import os
import re
import time
import unicodedata

import urllib3
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

import psycopg2
from psycopg2.extras import execute_values
from dotenv import load_dotenv
from elasticsearch import Elasticsearch


load_dotenv()

INDICE_ELASTICSEARCH = "sucupira_camada2_v1"

TABELA_LATTES = "public.nova_tabela_lattes"
COL_IDS_LATTES = "ids"                     # precisa ser ARRAY
TABELA_SUCUPIRA = "public.nova_tabela_sucupira"
COL_IDS_SUCUPIRA = "ids"                   # precisa ser ARRAY

SCHEMA_SAIDA = "integracao"
T_TITULOS = f"{SCHEMA_SAIDA}.matching_titulos"
T_PARES = f"{SCHEMA_SAIDA}.matching_pares_titulo"
T_FINAL = f"{SCHEMA_SAIDA}.matching_lattes_sucupira"
T_CANDIDATOS = f"{SCHEMA_SAIDA}.matching_candidatos_es"


CRIAR_INDICES = True

ANO_MIN_LATTES = 2014
ANO_MAX_LATTES = 2023
ANO_MIN_SUCUPIRA = 2013
ANO_MAX_SUCUPIRA = 2024
ANO_TOLERANCIA = 1

NUM_CANDIDATOS = 100
TAMANHO_RADICAL = 5
TAMANHO_LOTE = 200                         # títulos por msearch

LIMIAR_MATCH = 0.75
LIMIAR_REVISAO = 0.50

USAR_CONTENCAO_TOTAL = True
CONTENCAO_MIN_PALAVRAS = 6
CONTENCAO_MAX_EXCEDENTE = 0.40

# Gravada em cada linha de matching_titulos, para saber com quais regras
# aquele resultado foi gerado.
VERSAO_REGRAS = (
    f"v1|match{LIMIAR_MATCH}|rev{LIMIAR_REVISAO}|tol{ANO_TOLERANCIA}"
    f"|cont{CONTENCAO_MIN_PALAVRAS}-{CONTENCAO_MAX_EXCEDENTE}"
    f"|rad{TAMANHO_RADICAL}"
)

STOPWORDS = {
    "a", "o", "as", "os", "um", "uma", "uns", "umas",
    "de", "da", "do", "das", "dos",
    "e",
    "em", "no", "na", "nos", "nas",
    "por", "para", "com", "sem",
    "sobre", "entre",
    "como",
    "ao", "aos",
    "pela", "pelo", "pelas", "pelos",
    "que", "se",
    "the", "an", "of", "and", "or", "in", "on", "for", "to",
    "with", "without", "from", "by", "as", "at", "is", "are",
    "this", "that",
}


def conectar_postgresql():
    print("Conectando ao PostgreSQL...")
    conexao = psycopg2.connect(
        host=os.getenv("POSTGRES_HOST"),
        port=os.getenv("POSTGRES_PORT"),
        database=os.getenv("POSTGRES_DATABASE"),
        user=os.getenv("POSTGRES_USER"),
        password=os.getenv("POSTGRES_PASSWORD"),
    )
    print("PostgreSQL conectado!")
    return conexao


def conectar_elasticsearch():
    print("Conectando ao Elasticsearch...")
    client = Elasticsearch(
        os.getenv("ELASTICSEARCH_URL"),
        basic_auth=(
            os.getenv("ELASTICSEARCH_USER"),
            os.getenv("ELASTICSEARCH_PASSWORD"),
        ),
        verify_certs=False,
    )
    if not client.ping():
        raise RuntimeError("Não foi possível conectar ao Elasticsearch.")
    print("Elasticsearch conectado!")
    return client


DDL = f"""
CREATE SCHEMA IF NOT EXISTS {SCHEMA_SAIDA};

CREATE TABLE IF NOT EXISTS {T_TITULOS} (
    titulo_lattes           text    NOT NULL,
    ano_lattes              integer NOT NULL,
    qtd_ids_lattes          integer,
    etapa                   text    NOT NULL,
    regra                   text    NOT NULL,
    classificacao           text    NOT NULL,
    nota                    double precision,
    titulo_sucupira         text,
    qtd_ids_sucupira        integer,
    id_producao_principal   text,
    ano_sucupira_principal  integer,
    score_elasticsearch     double precision,
    n_grupos_exatos         integer,
    versao_regras           text,
    processado_em           timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (titulo_lattes, ano_lattes)
);
CREATE INDEX IF NOT EXISTS idx_matching_titulos_classificacao
    ON {T_TITULOS} (classificacao);

CREATE TABLE IF NOT EXISTS {T_PARES} (
    titulo_lattes   text    NOT NULL,
    ano_lattes      integer NOT NULL,
    id_producao     text    NOT NULL,
    ano_sucupira    integer,
    diferenca_ano   integer,
    principal       boolean NOT NULL DEFAULT false,
    PRIMARY KEY (titulo_lattes, ano_lattes, id_producao)
);

CREATE TABLE IF NOT EXISTS {T_FINAL} (
    id_artigo_lattes  text    NOT NULL,
    id_producao       text    NOT NULL,
    titulo_lattes     text,
    ano_lattes        integer,
    ano_sucupira      integer,
    diferenca_ano     integer,
    etapa             text,
    regra             text,
    classificacao     text,
    nota              double precision,
    principal         boolean,
    versao_regras     text,
    PRIMARY KEY (id_artigo_lattes, id_producao)
);
CREATE TABLE IF NOT EXISTS {T_CANDIDATOS} (
    titulo_lattes text NOT NULL,
    ano_lattes integer NOT NULL,
    posicao integer NOT NULL,
    titulo_sucupira text NOT NULL,
    ano_sucupira integer NOT NULL,
    ids_sucupira text[] NOT NULL,
    nota double precision NOT NULL,
    score_elasticsearch double precision,
    contencao_total boolean NOT NULL,
    selecionado boolean NOT NULL DEFAULT false,
    versao_regras text NOT NULL,
    processado_em timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (titulo_lattes, ano_lattes, posicao)
);
CREATE INDEX IF NOT EXISTS idx_matching_candidatos_lattes
    ON {T_CANDIDATOS} (ano_lattes, titulo_lattes);
CREATE INDEX IF NOT EXISTS idx_matching_final_producao
    ON {T_FINAL} (id_producao);
"""


def preparar_banco(postgres):
    cursor = postgres.cursor()
    cursor.execute(DDL)
    postgres.commit()
    cursor.close()


def criar_indices_origem(postgres):
    if not CRIAR_INDICES:
        return
    print("Garantindo índices (título normalizado, ano) nas tabelas de origem...")
    cursor = postgres.cursor()
    for tabela, nome in (
        (TABELA_LATTES, "idx_nova_lattes_titulo_ano"),
        (TABELA_SUCUPIRA, "idx_nova_sucupira_titulo_ano"),
    ):
        inicio = time.perf_counter()
        cursor.execute(
            f"CREATE INDEX IF NOT EXISTS {nome} "
            f"ON {tabela} (titulo_normalizado_v2, ano_normalizado)"
        )
        postgres.commit()
        print(f"  {tabela}: ok ({time.perf_counter() - inicio:.1f}s)")
    cursor.close()


def limpar_resultados(postgres):
    resposta = input(
        f"Isso apaga TODO o conteúdo de {T_TITULOS}, {T_PARES}, {T_FINAL} e {T_CANDIDATOS}. "
        "Digite SIM para continuar: "
    )
    if resposta.strip() != "SIM":
        print("Cancelado.")
        return
    cursor = postgres.cursor()
    cursor.execute(f"TRUNCATE {T_TITULOS}, {T_PARES}, {T_FINAL}, {T_CANDIDATOS};")
    postgres.commit()
    cursor.close()
    print("Tabelas de resultado limpas.")


def lista_ids(valor):
    if valor is None:
        return []
    if isinstance(valor, (list, tuple)):
        return list(valor)
    return [valor]


def normalizar_texto(texto):
    if not texto:
        return ""
    texto = texto.lower()
    texto = unicodedata.normalize("NFKD", texto)
    texto = "".join(c for c in texto if not unicodedata.combining(c))
    texto = re.sub(r"[^a-z0-9\s]", " ", texto)
    texto = re.sub(r"\s+", " ", texto).strip()
    return texto


def obter_tokens(texto):
    return [
        t for t in normalizar_texto(texto).split()
        if t not in STOPWORDS and len(t) > 1
    ]


def radical(token):
    return token[:TAMANHO_RADICAL]


def similaridade(titulo_lattes, titulo_sucupira):
    """Dice simétrico sobre radicais. Retorna (nota, em_comum, total_lattes)."""
    a = {radical(t) for t in obter_tokens(titulo_lattes)}
    b = {radical(t) for t in obter_tokens(titulo_sucupira)}
    if not a or not b:
        return 0.0, 0, len(a)
    em_comum = len(a & b)
    return 2 * em_comum / (len(a) + len(b)), em_comum, len(a)


def contencao_total(titulo_a, titulo_b):
    """Título menor = sequência contígua no INÍCIO ou no FIM do maior."""
    pa = normalizar_texto(titulo_a).split()
    pb = normalizar_texto(titulo_b).split()
    curto, longo = (pa, pb) if len(pa) <= len(pb) else (pb, pa)

    if len(curto) < CONTENCAO_MIN_PALAVRAS:
        return False
    if (len(longo) - len(curto)) / len(longo) > CONTENCAO_MAX_EXCEDENTE:
        return False

    n = len(curto)
    return longo[:n] == curto or longo[-n:] == curto


def classificar(nota):
    if nota >= LIMIAR_MATCH:
        return "MATCH"
    if nota >= LIMIAR_REVISAO:
        return "REVISAO"
    return "SEM_MATCH"


def ordenar_pares(ano_lattes, pares):
    """Desempate: menor dif. de ano, menor ano da Sucupira, menor id (texto)."""
    return sorted(
        set(pares),
        key=lambda p: (abs(ano_lattes - p[1]), p[1], (0, int(p[0])) if str(p[0]).isdigit() else (1, str(p[0]))),
    )


SQL_TMP_EXATO = f"""
CREATE TEMP TABLE tmp_exato ON COMMIT DROP AS
SELECT
    c.titulo_lattes,
    c.ano_lattes,
    c.ano_sucupira,
    c.id_producao,
    abs(c.ano_lattes - c.ano_sucupira) AS diferenca_ano,
    row_number() OVER (
        PARTITION BY c.titulo_lattes, c.ano_lattes
        ORDER BY abs(c.ano_lattes - c.ano_sucupira), c.ano_sucupira, c.id_producao
    ) AS rn
FROM (
    SELECT
        l.titulo_normalizado_v2 AS titulo_lattes,
        l.ano_normalizado       AS ano_lattes,
        s.ano_normalizado       AS ano_sucupira,
        i.id::text              AS id_producao
    FROM {TABELA_LATTES} l
    JOIN {TABELA_SUCUPIRA} s
      ON s.titulo_normalizado_v2 = l.titulo_normalizado_v2
     AND s.ano_normalizado BETWEEN l.ano_normalizado - %(tol)s
                               AND l.ano_normalizado + %(tol)s
    CROSS JOIN LATERAL unnest(s.{COL_IDS_SUCUPIRA}) AS i(id)
    WHERE l.ano_normalizado = %(ano)s
      AND l.titulo_normalizado_v2 IS NOT NULL
      AND l.titulo_normalizado_v2 <> ''
      AND s.ano_normalizado BETWEEN %(smin)s AND %(smax)s
      AND NOT EXISTS (
          SELECT 1 FROM {T_TITULOS} t
          WHERE t.titulo_lattes = l.titulo_normalizado_v2
            AND t.ano_lattes = l.ano_normalizado
      )
) c;
"""

SQL_PARES_EXATO = f"""
INSERT INTO {T_PARES}
    (titulo_lattes, ano_lattes, id_producao, ano_sucupira, diferenca_ano, principal)
SELECT titulo_lattes, ano_lattes, id_producao, ano_sucupira, diferenca_ano, (rn = 1)
FROM tmp_exato
ON CONFLICT DO NOTHING;
"""

SQL_TITULOS_EXATO = f"""
INSERT INTO {T_TITULOS} (
    titulo_lattes, ano_lattes, qtd_ids_lattes, etapa, regra, classificacao,
    nota, titulo_sucupira, qtd_ids_sucupira, id_producao_principal,
    ano_sucupira_principal, n_grupos_exatos, versao_regras
)
SELECT
    g.titulo_lattes,
    g.ano_lattes,
    coalesce(cardinality(l.{COL_IDS_LATTES}), 0),
    'exato', 'exato', 'MATCH',
    1.0,
    g.titulo_lattes,
    g.qtd_ids_sucupira,
    p.id_producao,
    p.ano_sucupira,
    g.n_grupos,
    %(versao)s
FROM (
    SELECT titulo_lattes, ano_lattes,
           count(*) AS qtd_ids_sucupira,
           count(DISTINCT ano_sucupira) AS n_grupos
    FROM tmp_exato
    GROUP BY titulo_lattes, ano_lattes
) g
JOIN tmp_exato p
  ON p.titulo_lattes = g.titulo_lattes
 AND p.ano_lattes = g.ano_lattes
 AND p.rn = 1
JOIN {TABELA_LATTES} l
  ON l.titulo_normalizado_v2 = g.titulo_lattes
 AND l.ano_normalizado = g.ano_lattes
ON CONFLICT DO NOTHING;
"""

def executar_exato(postgres):
    print()
    print("Camada 1: match exato em SQL (um ano de Lattes por vez)...")
    cursor = postgres.cursor()
    total_titulos = 0

    for ano in range(ANO_MIN_LATTES, ANO_MAX_LATTES + 1):
        inicio = time.perf_counter()
        params = {
            "ano": ano,
            "tol": ANO_TOLERANCIA,
            "smin": ANO_MIN_SUCUPIRA,
            "smax": ANO_MAX_SUCUPIRA,
            "versao": VERSAO_REGRAS,
        }
        cursor.execute(SQL_TMP_EXATO, params)
        cursor.execute(SQL_PARES_EXATO)
        n_pares = cursor.rowcount
        cursor.execute(SQL_TITULOS_EXATO, params)
        n_titulos = cursor.rowcount
        postgres.commit()          # uma transação por ano

        total_titulos += n_titulos
        print(
            f"  {ano}: {n_titulos:,} títulos | {n_pares:,} pares "
            f"({time.perf_counter() - inicio:.1f}s)"
        )

    cursor.close()
    print(f"Match exato: {total_titulos:,} títulos gravados nesta execução.")


SQL_PENDENTES = f"""
FROM {TABELA_LATTES} l
WHERE l.titulo_normalizado_v2 IS NOT NULL
  AND l.titulo_normalizado_v2 <> ''
  AND l.ano_normalizado BETWEEN %(amin)s AND %(amax)s
  AND NOT EXISTS (
      SELECT 1 FROM {T_TITULOS} t
      WHERE t.titulo_lattes = l.titulo_normalizado_v2
        AND t.ano_lattes = l.ano_normalizado
        AND t.classificacao <> 'ERRO'
  )
  AND NOT EXISTS (
      SELECT 1 FROM tmp_erros_exec e
      WHERE e.titulo_lattes = l.titulo_normalizado_v2
        AND e.ano_lattes = l.ano_normalizado
  )
"""


def contar_pendentes(postgres):
    cursor = postgres.cursor()
    cursor.execute(
        "SELECT count(*) " + SQL_PENDENTES,
        {"amin": ANO_MIN_LATTES, "amax": ANO_MAX_LATTES},
    )
    total = cursor.fetchone()[0]
    cursor.close()
    return total


def buscar_pendentes(postgres, n):
    """Retorna [(titulo, ano, qtd_ids_lattes), ...]. Como os resultados são
    gravados a cada lote, a mesma consulta devolve sempre os próximos."""
    cursor = postgres.cursor()
    cursor.execute(
        f"SELECT l.titulo_normalizado_v2, l.ano_normalizado, "
        f"coalesce(cardinality(l.{COL_IDS_LATTES}), 0) "
        + SQL_PENDENTES
        + " ORDER BY l.ano_normalizado, l.titulo_normalizado_v2 LIMIT %(n)s",
        {"amin": ANO_MIN_LATTES, "amax": ANO_MAX_LATTES, "n": n},
    )
    registros = [(t, int(a), int(q)) for t, a, q in cursor.fetchall()]
    cursor.close()
    return registros


def consulta_es(titulo, ano):
    return {
        "size": NUM_CANDIDATOS,
        "_source": ["id_producao", "ids", "titulo", "ano"],
        "query": {
            "bool": {
                "filter": {
                    "range": {
                        "ano": {
                            "gte": ano - ANO_TOLERANCIA,
                            "lte": ano + ANO_TOLERANCIA,
                        }
                    }
                },
                "must": {"match": {"titulo": {"query": titulo}}},
            }
        },
    }


def buscar_lote_es(elasticsearch, registros):
    searches = []
    for titulo, ano, _ in registros:
        searches.append({"index": INDICE_ELASTICSEARCH})
        searches.append(consulta_es(titulo, ano))

    resposta = elasticsearch.options(request_timeout=180).msearch(
        searches=searches
    )
    return resposta["responses"]


def ids_do_documento(fonte):
    return lista_ids(fonte.get("ids")) or lista_ids(fonte.get("id_producao"))


def chave_id(valor):
    valor = str(valor)
    return (0, int(valor)) if valor.isdigit() else (1, valor)


def avaliar_candidatos(titulo_lattes, ano_lattes, candidatos):
    """Avalia e preserva os hits retornados; escolhe o vencedor deterministicamente."""
    avaliados = []
    for posicao, candidato in enumerate(candidatos):
        fonte = candidato.get("_source", {})
        titulo_s = fonte.get("titulo")
        ano_s = fonte.get("ano")
        if not titulo_s or ano_s is None:
            continue
        ano_s = int(ano_s)
        if abs(ano_lattes - ano_s) > ANO_TOLERANCIA:
            continue
        nota, _, _ = similaridade(titulo_lattes, titulo_s)
        cont_total = USAR_CONTENCAO_TOTAL and contencao_total(titulo_lattes, titulo_s)
        ids = [str(i) for i in ids_do_documento(fonte)]
        avaliados.append({
            "posicao": posicao, "titulo": titulo_s, "ano": ano_s,
            "ids": ids, "nota": nota, "contencao": cont_total,
            "score": candidato.get("_score"),
        })

    if not avaliados:
        return {
            "etapa": "fuzzy_sem_candidato", "regra": "dice",
            "classificacao": "SEM_MATCH", "nota": 0.0,
            "titulo_sucupira": None, "score": None, "pares": [],
            "candidatos": [],
        }

    # Contenção, Dice, diferença de ano, ano da Sucupira, menor ID e título.
    def criterio(c):
        menor_id = min((chave_id(i) for i in c["ids"]), default=(2, ""))
        return (-int(c["contencao"]), -c["nota"],
                abs(ano_lattes - c["ano"]), c["ano"], menor_id, c["titulo"])

    melhor = min(avaliados, key=criterio)
    nota = melhor["nota"]
    if melhor["contencao"] and nota < LIMIAR_MATCH:
        classificacao, regra = "MATCH", "contencao_total"
    else:
        classificacao, regra = classificar(nota), "dice"

    # Guarda todos os hits; só expande os IDs do título vencedor, nos anos válidos.
    for c in avaliados:
        c["selecionado"] = (c["titulo"] == melhor["titulo"])
    pares = []
    if classificacao in ("MATCH", "REVISAO"):
        for c in avaliados:
            if c["selecionado"]:
                pares.extend((i, c["ano"]) for i in c["ids"])
        pares = ordenar_pares(ano_lattes, pares)

    return {
        "etapa": "fuzzy", "regra": regra, "classificacao": classificacao,
        "nota": nota, "titulo_sucupira": melhor["titulo"],
        "score": melhor["score"], "pares": pares,
        "candidatos": avaliados,
    }


def resultado_erro():
    return {
        "etapa": "erro_es", "regra": "erro", "classificacao": "ERRO",
        "nota": 0.0, "titulo_sucupira": None, "score": None, "pares": [],
        "candidatos": [],
    }


def gravar_lote(postgres, registros, resultados):
    """Substitui pares/candidatos dos títulos reprocessados na mesma transação."""
    linhas_titulos, linhas_pares, linhas_candidatos = [], [], []
    for (titulo, ano, qtd_ids), r in zip(registros, resultados):
        pares = r["pares"]
        principal = pares[0] if pares else (None, None)
        linhas_titulos.append((
            titulo, ano, qtd_ids, r["etapa"], r["regra"], r["classificacao"],
            r["nota"], r["titulo_sucupira"], len(pares),
            str(principal[0]) if principal[0] is not None else None,
            principal[1], r["score"], None, VERSAO_REGRAS,
        ))
        for posicao, (id_producao, ano_s) in enumerate(pares):
            linhas_pares.append((titulo, ano, str(id_producao), ano_s,
                                 abs(ano - ano_s), posicao == 0))
        for c in r.get("candidatos", []):
            linhas_candidatos.append((
                titulo, ano, c["posicao"], c["titulo"], c["ano"], c["ids"],
                c["nota"], c["score"], c["contencao"], c["selecionado"],
                VERSAO_REGRAS,
            ))

    with postgres.cursor() as cursor:
        try:
            chaves = [(t, a) for t, a, _ in registros]
            execute_values(cursor, """
                DELETE FROM integracao.matching_pares_titulo p
                USING (VALUES %s) AS k(titulo, ano)
                WHERE p.titulo_lattes = k.titulo AND p.ano_lattes = k.ano
            """, chaves)
            execute_values(cursor, """
                DELETE FROM integracao.matching_candidatos_es c
                USING (VALUES %s) AS k(titulo, ano)
                WHERE c.titulo_lattes = k.titulo AND c.ano_lattes = k.ano
            """, chaves)
            if linhas_pares:
                execute_values(cursor, f"""
                    INSERT INTO {T_PARES}
                    (titulo_lattes, ano_lattes, id_producao, ano_sucupira,
                     diferenca_ano, principal) VALUES %s
                    ON CONFLICT DO NOTHING
                """, linhas_pares, page_size=1000)
            if linhas_candidatos:
                execute_values(cursor, f"""
                    INSERT INTO {T_CANDIDATOS}
                    (titulo_lattes, ano_lattes, posicao, titulo_sucupira,
                     ano_sucupira, ids_sucupira, nota, score_elasticsearch,
                     contencao_total, selecionado, versao_regras) VALUES %s
                """, linhas_candidatos, page_size=1000)
            execute_values(cursor, f"""
                INSERT INTO {T_TITULOS}
                (titulo_lattes, ano_lattes, qtd_ids_lattes, etapa, regra,
                 classificacao, nota, titulo_sucupira, qtd_ids_sucupira,
                 id_producao_principal, ano_sucupira_principal,
                 score_elasticsearch, n_grupos_exatos, versao_regras)
                VALUES %s
                ON CONFLICT (titulo_lattes, ano_lattes) DO UPDATE SET
                    qtd_ids_lattes = EXCLUDED.qtd_ids_lattes,
                    etapa = EXCLUDED.etapa, regra = EXCLUDED.regra,
                    classificacao = EXCLUDED.classificacao, nota = EXCLUDED.nota,
                    titulo_sucupira = EXCLUDED.titulo_sucupira,
                    qtd_ids_sucupira = EXCLUDED.qtd_ids_sucupira,
                    id_producao_principal = EXCLUDED.id_producao_principal,
                    ano_sucupira_principal = EXCLUDED.ano_sucupira_principal,
                    score_elasticsearch = EXCLUDED.score_elasticsearch,
                    n_grupos_exatos = EXCLUDED.n_grupos_exatos,
                    versao_regras = EXCLUDED.versao_regras,
                    processado_em = now()
            """, linhas_titulos, page_size=1000)
            erros = [(t, a) for (t, a, _), r in zip(registros, resultados)
                     if r["classificacao"] == "ERRO"]
            if erros:
                execute_values(cursor, """
                    INSERT INTO tmp_erros_exec (titulo_lattes, ano_lattes)
                    VALUES %s ON CONFLICT DO NOTHING
                """, erros)
            postgres.commit()
        except Exception:
            postgres.rollback()
            raise



def reprocessar_titulo(postgres, elasticsearch, titulo, ano):
    """Reprocessa somente um grupo Lattes existente; substituição atômica."""
    with postgres.cursor() as cursor:
        cursor.execute(f"""
            SELECT titulo_normalizado_v2, ano_normalizado,
                   coalesce(cardinality({COL_IDS_LATTES}), 0)
            FROM {TABELA_LATTES}
            WHERE titulo_normalizado_v2 = %s AND ano_normalizado = %s
        """, (titulo, ano))
        registro = cursor.fetchone()
        if registro is None:
            raise ValueError("Título/ano não encontrado em nova_tabela_lattes")
        cursor.execute(f"""
            SELECT classificacao, nota, id_producao_principal
            FROM {T_TITULOS}
            WHERE titulo_lattes = %s AND ano_lattes = %s
        """, (titulo, ano))
        anterior = cursor.fetchone()
        if anterior is None:
            raise ValueError("Título ainda não processado; use --etapa fuzzy")
        cursor.execute(f"""
            SELECT count(*) FROM {T_PARES}
            WHERE titulo_lattes = %s AND ano_lattes = %s
        """, (titulo, ano))
        pares_antes = cursor.fetchone()[0]
        cursor.execute(f"""
            SELECT count(*) FROM {T_CANDIDATOS}
            WHERE titulo_lattes = %s AND ano_lattes = %s
        """, (titulo, ano))
        candidatos_antes = cursor.fetchone()[0]
    postgres.commit()
    if not (ANO_MIN_LATTES <= ano <= ANO_MAX_LATTES):
        raise ValueError("Ano fora do intervalo configurado")
    print(f"Antes: {anterior} | pares={pares_antes} | candidatos={candidatos_antes}")
    respostas = buscar_lote_es(elasticsearch, [registro])
    if len(respostas) != 1 or 'error' in respostas[0] or 'hits' not in respostas[0]:
        raise RuntimeError(f"Falha na busca; resultado original preservado: {respostas}")
    resultado = avaliar_candidatos(titulo, ano, respostas[0]['hits']['hits'])
    # gravar_lote substitui pares, candidatos e título numa única transação.
    gravar_lote(postgres, [registro], [resultado])
    with postgres.cursor() as cursor:
        cursor.execute(f"""
            SELECT classificacao, nota, id_producao_principal
            FROM {T_TITULOS}
            WHERE titulo_lattes = %s AND ano_lattes = %s
        """, (titulo, ano))
        depois = cursor.fetchone()
        cursor.execute(f"""
            SELECT count(*), count(*) FILTER (WHERE principal)
            FROM {T_PARES}
            WHERE titulo_lattes = %s AND ano_lattes = %s
        """, (titulo, ano))
        pares_depois, principais = cursor.fetchone()
        cursor.execute(f"""
            SELECT count(*) FROM {T_CANDIDATOS}
            WHERE titulo_lattes = %s AND ano_lattes = %s
        """, (titulo, ano))
        candidatos_depois = cursor.fetchone()[0]
    postgres.commit()
    print(f"Depois: {depois} | pares={pares_depois} | candidatos={candidatos_depois} | principais={principais}")
    if depois[0] in ('MATCH', 'REVISAO') and principais != 1:
        raise RuntimeError("Inconsistência: resultado com correspondência sem exatamente um principal")
    if depois[0] == 'SEM_MATCH' and pares_depois != 0:
        raise RuntimeError("Inconsistência: SEM_MATCH com pares")
    print("Reprocessamento individual concluído.")


def executar_fuzzy(postgres, elasticsearch, tamanho_lote, limite):
    print()
    with postgres.cursor() as cursor:
        cursor.execute("""
            CREATE TEMP TABLE IF NOT EXISTS tmp_erros_exec (
                titulo_lattes text NOT NULL,
                ano_lattes integer NOT NULL,
                PRIMARY KEY (titulo_lattes, ano_lattes)
            ) ON COMMIT PRESERVE ROWS
        """)
    postgres.commit()
    pendentes = contar_pendentes(postgres)
    alvo = min(pendentes, limite) if limite else pendentes
    print(
        f"Camada 2: Elasticsearch + Dice | pendentes: {pendentes:,} | "
        f"nesta execução: {alvo:,} | lote: {tamanho_lote}"
    )

    feitos = 0
    inicio = time.perf_counter()

    while feitos < alvo:
        registros = buscar_pendentes(postgres, min(tamanho_lote, alvo - feitos))
        if not registros:
            break

        respostas = buscar_lote_es(elasticsearch, registros)

        com_erro = [r for r in respostas if "error" in r or "hits" not in r]
        if len(com_erro) == len(respostas):
            raise RuntimeError(
                f"Todas as consultas do lote falharam: {com_erro[0].get('error')}"
            )

        if len(respostas) != len(registros):
            raise RuntimeError("msearch retornou número inesperado de respostas")
        resultados = []
        for (titulo, ano, _), resp in zip(registros, respostas):
            if "error" in resp or "hits" not in resp:
                resultados.append(resultado_erro())
            else:
                resultados.append(
                    avaliar_candidatos(titulo, ano, resp["hits"]["hits"])
                )

        gravar_lote(postgres, registros, resultados)

        feitos += len(registros)
        decorrido = time.perf_counter() - inicio
        ritmo = feitos / decorrido
        faltam = (alvo - feitos) / ritmo if ritmo else 0
        print(
            f"  {feitos:,}/{alvo:,} ({feitos / alvo:.1%}) | "
            f"{ritmo:.1f} títulos/s | restam ~{faltam / 60:.1f} min"
            + (f" | {len(com_erro)} erros no lote" if com_erro else "")
        )

    print(f"Fuzzy: {feitos:,} títulos processados em "
          f"{(time.perf_counter() - inicio) / 60:.1f} min.")


SQL_EXPANDIR = f"""
INSERT INTO {T_FINAL} (
    id_artigo_lattes, id_producao, titulo_lattes, ano_lattes, ano_sucupira,
    diferenca_ano, etapa, regra, classificacao, nota, principal, versao_regras
)
SELECT
    u.id_lattes::text,
    p.id_producao,
    p.titulo_lattes,
    p.ano_lattes,
    p.ano_sucupira,
    p.diferenca_ano,
    t.etapa,
    t.regra,
    t.classificacao,
    t.nota,
    p.principal,
    t.versao_regras
FROM {T_PARES} p
JOIN {T_TITULOS} t
  ON t.titulo_lattes = p.titulo_lattes AND t.ano_lattes = p.ano_lattes
JOIN {TABELA_LATTES} l
  ON l.titulo_normalizado_v2 = p.titulo_lattes
 AND l.ano_normalizado = p.ano_lattes
CROSS JOIN LATERAL unnest(l.{COL_IDS_LATTES}) AS u(id_lattes)
ON CONFLICT DO NOTHING;
"""


def expandir(postgres):
    print()
    print(f"Expandindo para ids do Lattes em {T_FINAL}...")
    inicio = time.perf_counter()
    cursor = postgres.cursor()
    cursor.execute(f"TRUNCATE {T_FINAL};")      # reconstrução completa
    cursor.execute(SQL_EXPANDIR)
    linhas = cursor.rowcount
    postgres.commit()
    cursor.close()
    print(f"{linhas:,} linhas gravadas ({time.perf_counter() - inicio:.1f}s).")


def imprimir_resumo(postgres):
    cursor = postgres.cursor()

    cursor.execute(
        f"SELECT classificacao, count(*), coalesce(sum(qtd_ids_lattes), 0) "
        f"FROM {T_TITULOS} GROUP BY 1 ORDER BY 1"
    )
    por_classe = cursor.fetchall()
    total_titulos = sum(l[1] for l in por_classe)
    total_ids = sum(l[2] for l in por_classe)

    print()
    print("=" * 65)
    print("RESUMO (matching_titulos)")
    print("=" * 65)
    print(f"{'classificação':<16}{'títulos':>12}{'%':>8}{'ids Lattes':>14}")
    for classe, qtd, ids in por_classe:
        print(f"{classe:<16}{qtd:>12,}{qtd / total_titulos:>8.1%}{ids:>14,}")
    print(f"{'TOTAL':<16}{total_titulos:>12,}{'':>8}{total_ids:>14,}")

    cursor.execute(
        f"SELECT etapa, regra, classificacao, count(*) FROM {T_TITULOS} "
        f"GROUP BY 1, 2, 3 ORDER BY 1, 2, 3"
    )
    print()
    print("Por etapa / regra / classificação:")
    for etapa, regra, classe, qtd in cursor.fetchall():
        print(f"  {etapa:<22}{regra:<18}{classe:<11}{qtd:>10,}")

    cursor.execute(
        f"SELECT count(*) FROM {T_TITULOS} WHERE classificacao = 'ERRO'"
    )
    erros = cursor.fetchone()[0]
    if erros:
        print()
        print(
            f"ATENÇÃO: {erros:,} títulos com erro no Elasticsearch. "
            f"Eles serão automaticamente reprocessados na próxima execução da etapa fuzzy."
        )

    cursor.close()


def conferir_amostra(postgres, caminho_csv):
    """Compara o CSV do script de teste com o que ficou gravado em
    matching_titulos (mesmos títulos, mesmas regras => mesmo resultado)."""
    print()
    print(f"Conferindo com {caminho_csv}...")
    cursor = postgres.cursor()

    total = iguais = ausentes = 0
    divergencias = []

    with open(caminho_csv, encoding="utf-8-sig", newline="") as f:
        for linha in csv.DictReader(f):
            total += 1
            titulo = linha["titulo_lattes"]
            ano = int(linha["ano_lattes"])

            cursor.execute(
                f"SELECT classificacao, id_producao_principal FROM {T_TITULOS} "
                f"WHERE titulo_lattes = %s AND ano_lattes = %s",
                (titulo, ano),
            )
            achado = cursor.fetchone()

            if achado is None:
                ausentes += 1
                continue

            classe_csv = linha["classificacao"]
            id_csv = (linha.get("id_producao") or "").strip()
            id_csv = id_csv[:-2] if id_csv.endswith(".0") else id_csv

            if achado[0] == classe_csv and (
                classe_csv == "SEM_MATCH" or not id_csv or achado[1] == id_csv
            ):
                iguais += 1
            else:
                divergencias.append((titulo, classe_csv, achado[0], id_csv, achado[1]))

    cursor.close()
    print(f"  títulos no CSV      : {total}")
    print(f"  idênticos           : {iguais}")
    print(f"  ainda não processados: {ausentes}")
    print(f"  divergentes         : {len(divergencias)}")
    for titulo, c1, c2, i1, i2 in divergencias[:20]:
        print(f"    {titulo[:70]}\n      CSV: {c1} {i1} | tabela: {c2} {i2}")


def main():
    parser = argparse.ArgumentParser(description="Matching Lattes x Sucupira")
    parser.add_argument(
        "--etapa", choices=["exato", "fuzzy", "expandir", "tudo"],
        default="tudo",
    )
    parser.add_argument("--limite", type=int, default=None,
                        help="máximo de títulos na etapa fuzzy (para testes)")
    parser.add_argument("--lote", type=int, default=TAMANHO_LOTE)
    parser.add_argument("--conferir", metavar="CSV",
                        help="compara com o CSV do script de teste e sai")
    parser.add_argument("--limpar", action="store_true",
                        help="apaga as tabelas de resultado e sai")
    parser.add_argument("--reprocessar-titulo", action="store_true",
                        help="reprocessa somente um título já existente")
    parser.add_argument("--titulo", help="título normalizado exato do Lattes")
    parser.add_argument("--ano", type=int, help="ano do título Lattes")
    args = parser.parse_args()
    if args.reprocessar_titulo and (args.etapa != "fuzzy" or not args.titulo or args.ano is None):
        parser.error("--reprocessar-titulo exige --etapa fuzzy --titulo e --ano")


    postgres = None
    elasticsearch = None

    try:
        postgres = conectar_postgresql()
        preparar_banco(postgres)

        if args.limpar:
            limpar_resultados(postgres)
            return

        if args.conferir:
            conferir_amostra(postgres, args.conferir)
            return

        print(f"Versão das regras: {VERSAO_REGRAS}")

        if args.etapa in ("exato", "tudo"):
            criar_indices_origem(postgres)
            executar_exato(postgres)

        if args.etapa in ("fuzzy", "tudo"):
            elasticsearch = conectar_elasticsearch()
            if not elasticsearch.indices.exists(index=INDICE_ELASTICSEARCH):
                raise RuntimeError(
                    f"Índice '{INDICE_ELASTICSEARCH}' não encontrado."
                )
            if args.reprocessar_titulo:
                reprocessar_titulo(postgres, elasticsearch, args.titulo, args.ano)
            else:
                executar_fuzzy(postgres, elasticsearch, args.lote, args.limite)

        if args.etapa in ("expandir", "tudo"):
            expandir(postgres)

        imprimir_resumo(postgres)

    finally:
        if postgres is not None:
            postgres.close()
            print("\nConexão PostgreSQL encerrada.")
        if elasticsearch is not None:
            elasticsearch.close()
            print("Conexão Elasticsearch encerrada.")


if __name__ == "__main__":
    main()