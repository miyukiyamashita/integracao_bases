import os
import csv
import re
import time
import unicodedata

import urllib3
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

import psycopg2
from dotenv import load_dotenv
from elasticsearch import Elasticsearch


load_dotenv()

INDICE_ELASTICSEARCH = "sucupira_camada2_v1"

# Tabela do Lattes: um registro por título normalizado + ano, com os ids
# dos artigos que têm aquele título.
TABELA_LATTES = "public.nova_tabela_lattes"
COL_IDS_LATTES = "ids"
COL_STATUS = None
STATUS_ACEITOS = ("SEM_MATCH_DOI", "PENDENTE")

# Camada 1 (match exato): agora usa a tabela DEDUPLICADA da Sucupira
# (um registro por título normalizado + ano, com array de ids).
# A versão anterior consultava integracao.camada2_pendentes_sucupira
# (um registro por id_producao), o que gerava candidatos repetidos.
# >>> CONFIRA se COL_IDS_SUCUPIRA guarda os mesmos id_producao do índice.
TABELA_SUCUPIRA_EXATO = "public.nova_tabela_sucupira"
COL_IDS_SUCUPIRA = "ids"

TAMANHO_AMOSTRA = 100
SEMENTE_AMOSTRA = "v1"

ANO_MIN_LATTES = 2014
ANO_MAX_LATTES = 2023
ANO_MIN_SUCUPIRA = 2013
ANO_MAX_SUCUPIRA = 2024
ANO_TOLERANCIA = 1

USAR_MATCH_EXATO = True

NUM_CANDIDATOS = 100
TAMANHO_RADICAL = 5

LIMIAR_MATCH = 0.75
LIMIAR_REVISAO = 0.50

# Regra de contenção total: um título é uma sequência CONTÍGUA de palavras
# no início ou no fim do outro (ex.: título + nome do periódico no final).
# Candidatos assim viram MATCH mesmo com nota Dice abaixo do limiar.
USAR_CONTENCAO_TOTAL = True
CONTENCAO_MIN_PALAVRAS = 6       # mínimo de palavras do título menor
CONTENCAO_MAX_EXCEDENTE = 0.40   # máx. fração de palavras extras no maior

PASTA_RESULTADOS = "resultados"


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

# Um registro por título Lattes (+ano). Os ids da Sucupira ficam todos em
# ids_sucupira; id_producao é o PRINCIPAL (ver ordenar_pares).
CAMPOS = [
    "ids_artigo_lattes",
    "qtd_ids",
    "titulo_lattes",
    "ano_lattes",
    "etapa",
    "regra",
    "classificacao",
    "nota",
    "id_producao",
    "ids_sucupira",
    "qtd_ids_sucupira",
    "titulo_sucupira",
    "ano_sucupira",
    "diferenca_ano",
    "score_elasticsearch",
    "termos_correspondentes",
    "termos_lattes",
    "contencao",
    "n_grupos_exatos",
]

# Um registro por par (título Lattes, id da Sucupira): guarda TODOS os
# candidatos de MATCH e REVISAO, com o principal marcado.
CAMPOS_PARES = [
    "titulo_lattes",
    "ano_lattes",
    "id_producao",
    "ano_sucupira",
    "diferenca_ano",
    "etapa",
    "regra",
    "classificacao",
    "nota",
    "principal",
]


def conectar_postgresql():
    print("Conectando ao PostgreSQL...")

    connection = psycopg2.connect(
        host=os.getenv("POSTGRES_HOST"),
        port=os.getenv("POSTGRES_PORT"),
        database=os.getenv("POSTGRES_DATABASE"),
        user=os.getenv("POSTGRES_USER"),
        password=os.getenv("POSTGRES_PASSWORD"),
    )

    print("PostgreSQL conectado!")
    return connection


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


def lista_ids(valor):
    """A coluna de ids pode ser array (lista) ou um id único."""
    if valor is None:
        return []
    if isinstance(valor, (list, tuple)):
        return list(valor)
    return [valor]


def montar_consulta_amostra():
    filtro_status = ""
    if COL_STATUS:
        lista = ", ".join(f"'{s}'" for s in STATUS_ACEITOS)
        filtro_status = f"AND {COL_STATUS} IN ({lista})"

    return f"""
        SELECT
            {COL_IDS_LATTES},
            titulo_normalizado_v2,
            ano_normalizado
        FROM {TABELA_LATTES}
        WHERE titulo_normalizado_v2 IS NOT NULL
          AND titulo_normalizado_v2 <> ''
          AND ano_normalizado BETWEEN %s AND %s
          {filtro_status}
        ORDER BY md5(titulo_normalizado_v2 || ano_normalizado::text || %s)
        LIMIT %s;
    """


def buscar_amostra_lattes(postgres):
    """Retorna registros (ids_lista, titulo, ano), um por título+ano."""
    print()
    print("Buscando amostra Lattes...")
    print(f"Tabela: {TABELA_LATTES}")
    print(
        f"Tamanho: {TAMANHO_AMOSTRA} títulos | semente: {SEMENTE_AMOSTRA} | "
        f"anos: {ANO_MIN_LATTES}-{ANO_MAX_LATTES}"
    )

    cursor = postgres.cursor()
    inicio = time.perf_counter()

    cursor.execute(
        montar_consulta_amostra(),
        (ANO_MIN_LATTES, ANO_MAX_LATTES, SEMENTE_AMOSTRA, TAMANHO_AMOSTRA),
    )

    registros = [
        (lista_ids(ids), titulo, int(ano))
        for ids, titulo, ano in cursor.fetchall()
    ]

    tempo = time.perf_counter() - inicio
    cursor.close()

    total_ids = sum(len(r[0]) for r in registros)
    print(
        f"Títulos encontrados: {len(registros)} "
        f"(representam {total_ids} ids de artigos) ({tempo:.2f}s)"
    )

    return registros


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
    tokens = normalizar_texto(texto).split()

    return [
        token
        for token in tokens
        if token not in STOPWORDS and len(token) > 1
    ]


def radical(token):
    return token[:TAMANHO_RADICAL]


def similaridade(titulo_lattes, titulo_sucupira):
    """
    Dice simétrico sobre radicais dos tokens.
    Retorna (nota, termos_em_comum, total_termos_lattes, contencao).

    contencao (pista, não decide nada): conjunto de radicais de um título
    contido no do outro. A regra que PROMOVE a MATCH é contencao_total().
    """
    a = {radical(t) for t in obter_tokens(titulo_lattes)}
    b = {radical(t) for t in obter_tokens(titulo_sucupira)}

    if not a or not b:
        return 0.0, 0, len(a), False

    em_comum = len(a & b)
    nota = 2 * em_comum / (len(a) + len(b))
    contencao = min(len(a), len(b)) >= 2 and (a <= b or b <= a)

    return nota, em_comum, len(a), contencao


def contencao_total(titulo_a, titulo_b):
    """
    True quando o título menor é uma sequência contígua de palavras no
    INÍCIO ou no FIM do maior (ex.: título + nome do periódico).
    Usa todas as palavras (inclusive stopwords) para ser estrita.
    """
    pa = normalizar_texto(titulo_a).split()
    pb = normalizar_texto(titulo_b).split()

    curto, longo = (pa, pb) if len(pa) <= len(pb) else (pb, pa)

    if len(curto) < CONTENCAO_MIN_PALAVRAS:
        return False

    excedente = (len(longo) - len(curto)) / len(longo)
    if excedente > CONTENCAO_MAX_EXCEDENTE:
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
    """
    Regra de desempate. Recebe pares (id_producao, ano_sucupira) e devolve
    a lista ordenada; o primeiro é o PRINCIPAL:
      1) menor diferença de ano em relação ao Lattes
      2) menor ano da Sucupira
      3) menor id_producao (só para o resultado ser estável)
    Todos os pares são guardados; o desempate só define o principal.
    """
    unicos = set(pares)
    return sorted(
        unicos,
        key=lambda p: (abs(ano_lattes - p[1]), p[1], str(p[0])),
    )


def montar_linha(registro, etapa, nota, regra, classificacao=None,
                 pares=None, par=None, **extra):
    ids, titulo_lattes, ano_lattes = registro

    linha = {
        "ids_artigo_lattes": ";".join(str(i) for i in ids),
        "qtd_ids": len(ids),
        "titulo_lattes": titulo_lattes,
        "ano_lattes": ano_lattes,
        "etapa": etapa,
        "regra": regra,
        "classificacao": classificacao or classificar(nota),
        "nota": nota,
        "id_producao": None,
        "ids_sucupira": None,
        "qtd_ids_sucupira": 0,
        "titulo_sucupira": None,
        "ano_sucupira": None,
        "diferenca_ano": None,
        "score_elasticsearch": None,
        "termos_correspondentes": None,
        "termos_lattes": None,
        "contencao": None,
        "n_grupos_exatos": None,
        "_pares": [],
    }

    if pares:
        ordenados = ordenar_pares(ano_lattes, pares)
        id_principal, ano_principal = ordenados[0]
        linha["id_producao"] = id_principal
        linha["ano_sucupira"] = ano_principal
        linha["diferenca_ano"] = abs(ano_lattes - ano_principal)
        linha["ids_sucupira"] = ";".join(str(p[0]) for p in ordenados)
        linha["qtd_ids_sucupira"] = len(ordenados)
        linha["_pares"] = ordenados

    if par:
        linha.update(par)

    linha.update(extra)
    return linha


def carregar_exatos(postgres, registros):
    """
    Uma única consulta traz, da tabela deduplicada da Sucupira, todos os
    grupos (título normalizado + ano) iguais a algum título da amostra.
    Retorna {titulo: [(ano, [ids...]), ...]}.
    """
    titulos = list({r[1] for r in registros})

    sql = f"""
        SELECT titulo_normalizado_v2, ano_normalizado, {COL_IDS_SUCUPIRA}
        FROM {TABELA_SUCUPIRA_EXATO}
        WHERE titulo_normalizado_v2 = ANY(%s)
          AND ano_normalizado BETWEEN %s AND %s
    """

    cursor = postgres.cursor()
    cursor.execute(sql, (titulos, ANO_MIN_SUCUPIRA, ANO_MAX_SUCUPIRA))

    por_titulo = {}
    for titulo, ano, ids in cursor.fetchall():
        por_titulo.setdefault(titulo, []).append((int(ano), lista_ids(ids)))

    cursor.close()
    return por_titulo


def resolver_exato(registro, por_titulo):
    _, titulo_lattes, ano_lattes = registro

    grupos = [
        (ano, ids)
        for ano, ids in por_titulo.get(titulo_lattes, [])
        if abs(ano_lattes - ano) <= ANO_TOLERANCIA and ids
    ]

    if not grupos:
        return None

    # TODOS os ids de TODOS os grupos dentro da tolerância são guardados
    pares = [(i, ano) for ano, ids in grupos for i in ids]

    n_termos = len(obter_tokens(titulo_lattes))

    par = {
        "titulo_sucupira": titulo_lattes,
        "termos_correspondentes": n_termos,
        "termos_lattes": n_termos,
        "contencao": True,
        "n_grupos_exatos": len(grupos),
    }

    return montar_linha(
        registro,
        etapa="exato",
        nota=1.0,
        regra="exato",
        pares=pares,
        par=par,
    )


def buscar_candidatos(elasticsearch, titulo, ano):
    consulta = {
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
                "must": {
                    "match": {"titulo": {"query": titulo}}
                },
            }
        },
    }

    resposta = elasticsearch.search(
        index=INDICE_ELASTICSEARCH,
        body=consulta,
    )

    return resposta["hits"]["hits"]


def ids_do_documento(fonte):
    """Funciona com índice por id_producao (v1) e por título+ano (ids)."""
    return lista_ids(fonte.get("ids")) or lista_ids(fonte.get("id_producao"))


def resolver_fuzzy(elasticsearch, registro):
    _, titulo_lattes, ano_lattes = registro

    candidatos = buscar_candidatos(elasticsearch, titulo_lattes, ano_lattes)

    melhor = None

    for candidato in candidatos:
        fonte = candidato["_source"]
        nota, em_comum, total, contencao = similaridade(
            titulo_lattes, fonte["titulo"]
        )
        cont_total = (
            USAR_CONTENCAO_TOTAL
            and contencao_total(titulo_lattes, fonte["titulo"])
        )
        dif_ano = abs(ano_lattes - fonte["ano"])

        # Contenção total vence; depois maior nota; depois menor dif. de ano
        chave = (cont_total, nota, -dif_ano)

        if melhor is None or chave > melhor["chave"]:
            melhor = {
                "chave": chave,
                "nota": nota,
                "cont_total": cont_total,
                "par": {
                    "titulo_sucupira": fonte["titulo"],
                    "score_elasticsearch": candidato["_score"],
                    "termos_correspondentes": em_comum,
                    "termos_lattes": total,
                    "contencao": contencao,
                },
            }

    if melhor is None:
        linha = montar_linha(
            registro, etapa="fuzzy_sem_candidato", nota=0.0, regra="dice"
        )
        return linha, 0

    # Guarda todos os ids de todos os documentos com o título vencedor
    # (no índice por id_producao o mesmo título aparece várias vezes).
    titulo_vencedor = melhor["par"]["titulo_sucupira"]
    pares = []
    for candidato in candidatos:
        fonte = candidato["_source"]
        if fonte["titulo"] == titulo_vencedor:
            pares.extend((i, fonte["ano"]) for i in ids_do_documento(fonte))

    nota = melhor["nota"]
    if melhor["cont_total"] and nota < LIMIAR_MATCH:
        classificacao, regra = "MATCH", "contencao_total"
    else:
        classificacao, regra = classificar(nota), "dice"

    linha = montar_linha(
        registro,
        etapa="fuzzy",
        nota=nota,
        regra=regra,
        classificacao=classificacao,
        pares=pares,
        par=melhor["par"],
    )

    return linha, len(candidatos)


def salvar_csv(nome_arquivo, linhas, campos):
    os.makedirs(PASTA_RESULTADOS, exist_ok=True)
    caminho = os.path.join(PASTA_RESULTADOS, nome_arquivo)

    with open(caminho, mode="w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=campos, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(linhas)

    print(f"Salvo em: {caminho} ({len(linhas)} linhas)")


def montar_linhas_pares(linhas):
    """Uma linha por par (título Lattes, id Sucupira) de MATCH e REVISAO."""
    saida = []
    for l in linhas:
        if l["classificacao"] not in ("MATCH", "REVISAO"):
            continue
        for id_producao, ano in l["_pares"]:
            saida.append({
                "titulo_lattes": l["titulo_lattes"],
                "ano_lattes": l["ano_lattes"],
                "id_producao": id_producao,
                "ano_sucupira": ano,
                "diferenca_ano": abs(l["ano_lattes"] - ano),
                "etapa": l["etapa"],
                "regra": l["regra"],
                "classificacao": l["classificacao"],
                "nota": l["nota"],
                "principal": id_producao == l["id_producao"],
            })
    return saida


def imprimir_resumo(linhas, tempos, total_candidatos):
    total = len(linhas)
    por_classe = {"MATCH": 0, "REVISAO": 0, "SEM_MATCH": 0}
    ids_por_classe = {"MATCH": 0, "REVISAO": 0, "SEM_MATCH": 0}
    por_etapa = {}
    por_regra = {}

    for linha in linhas:
        por_classe[linha["classificacao"]] += 1
        ids_por_classe[linha["classificacao"]] += linha["qtd_ids"]
        por_etapa[linha["etapa"]] = por_etapa.get(linha["etapa"], 0) + 1
        chave = (linha["regra"], linha["classificacao"])
        por_regra[chave] = por_regra.get(chave, 0) + 1

    total_ids = sum(ids_por_classe.values())

    print()
    print("=" * 65)
    print("RESULTADO DO EXPERIMENTO")
    print("=" * 65)
    print(f"Títulos únicos analisados : {total}")
    print(f"Ids de artigos representados: {total_ids}")
    print(f"Limiar MATCH              : {LIMIAR_MATCH:.0%}")
    print(f"Faixa de REVISÃO          : {LIMIAR_REVISAO:.0%} a {LIMIAR_MATCH:.0%}")
    print()
    print(f"{'':<26}{'títulos':>8}{'ids':>8}")
    for classe in ("MATCH", "REVISAO", "SEM_MATCH"):
        print(
            f"{classe:<26}{por_classe[classe]:>8}{ids_por_classe[classe]:>8}"
        )
    print()
    print("Por etapa (títulos):")
    for etapa, qtd in sorted(por_etapa.items()):
        print(f"  {etapa:<22}: {qtd}")
    print()
    print("Por regra e classificação (títulos):")
    for (regra, classe), qtd in sorted(por_regra.items()):
        print(f"  {regra:<18}{classe:<11}: {qtd}")

    # Diagnóstico da camada exata: por que há mais de um candidato?
    exatos = [l for l in linhas if l["etapa"] == "exato"]
    varios_anos = [l for l in exatos if l["n_grupos_exatos"] > 1]
    so_ids = [
        l for l in exatos
        if l["n_grupos_exatos"] == 1 and l["qtd_ids_sucupira"] > 1
    ]
    print()
    print("Camada exata (tabela deduplicada da Sucupira):")
    print(f"  títulos com match exato                    : {len(exatos)}")
    print(f"  com mais de um ANO dentro da tolerância    : {len(varios_anos)}")
    print(f"  mesmo ano, mas vários id_producao          : {len(so_ids)}")

    print()
    print(f"Candidatos analisados (ES): {total_candidatos:,}")
    print(f"Tempo camada exata        : {tempos['exato']:.2f}s")
    print(f"Tempo camada fuzzy        : {tempos['fuzzy']:.2f}s")

    print()
    print("Distribuição da nota de cada título:")
    faixas = [(0.9, 1.01), (0.75, 0.9), (0.6, 0.75),
              (0.5, 0.6), (0.4, 0.5), (0.0, 0.4)]
    for baixo, alto in faixas:
        qtd = sum(1 for l in linhas if baixo <= l["nota"] < alto)
        print(f"  {baixo:.0%} a {min(alto, 1.0):.0%} : {qtd}")

    revisao = [l for l in linhas if l["classificacao"] == "REVISAO"]

    print()
    print("=" * 65)
    print("PARES PARA REVISÃO MANUAL")
    print("=" * 65)

    if not revisao:
        print("Nenhum par na faixa de revisão.")

    for r in revisao:
        print()
        print(f"Lattes    : {r['titulo_lattes']} ({r['ano_lattes']})")
        print(f"Sucupira  : {r['titulo_sucupira']} ({r['ano_sucupira']})")
        print(
            f"Nota      : {r['nota']:.0%} | "
            f"contenção de título: {'sim' if r['contencao'] else 'não'}"
        )
        print("-" * 65)


def executar_experimento():
    postgres = None
    elasticsearch = None

    try:
        postgres = conectar_postgresql()
        elasticsearch = conectar_elasticsearch()

        if not elasticsearch.indices.exists(index=INDICE_ELASTICSEARCH):
            raise RuntimeError(
                f"Índice '{INDICE_ELASTICSEARCH}' não encontrado."
            )

        print(f"Índice '{INDICE_ELASTICSEARCH}' encontrado!")

        registros = buscar_amostra_lattes(postgres)

        if not registros:
            print("Nenhum registro encontrado.")
            return

        tempos = {"exato": 0.0, "fuzzy": 0.0}
        resolvidos = {}          # (titulo, ano) -> linha
        pendentes = list(registros)

        if USAR_MATCH_EXATO:
            print()
            print("Camada 1: match exato (título normalizado + ano)...")
            inicio = time.perf_counter()

            por_titulo = carregar_exatos(postgres, registros)
            pendentes = []

            for registro in registros:
                linha = resolver_exato(registro, por_titulo)
                if linha is None:
                    pendentes.append(registro)
                else:
                    resolvidos[(registro[1], registro[2])] = linha

            tempos["exato"] = time.perf_counter() - inicio
            print(
                f"Resolvidos por match exato: {len(resolvidos)} "
                f"de {len(registros)} | restam {len(pendentes)}"
            )

        print()
        print(f"Camada 2: Elasticsearch + Dice ({len(pendentes)} títulos)...")
        inicio = time.perf_counter()
        total_candidatos = 0

        for numero, registro in enumerate(pendentes, start=1):
            linha, qtd = resolver_fuzzy(elasticsearch, registro)
            resolvidos[(registro[1], registro[2])] = linha
            total_candidatos += qtd

            if numero % 10 == 0:
                print(f"  Processados: {numero}/{len(pendentes)}")

        tempos["fuzzy"] = time.perf_counter() - inicio

        linhas = [resolvidos[(r[1], r[2])] for r in registros]
        ordem = {"MATCH": 0, "REVISAO": 1, "SEM_MATCH": 2}
        linhas.sort(key=lambda l: (ordem[l["classificacao"]], -l["nota"]))

        imprimir_resumo(linhas, tempos, total_candidatos)

        print()
        salvar_csv("resultado_matching_todos.csv", linhas, CAMPOS)
        salvar_csv(
            "matches_aceitos.csv",
            [l for l in linhas if l["classificacao"] == "MATCH"],
            CAMPOS,
        )
        salvar_csv(
            "revisao_manual.csv",
            [l for l in linhas if l["classificacao"] == "REVISAO"],
            CAMPOS,
        )
        salvar_csv(
            "pares_candidatos.csv",
            montar_linhas_pares(linhas),
            CAMPOS_PARES,
        )

    finally:
        if postgres is not None:
            postgres.close()
            print("\nConexão PostgreSQL encerrada.")

        if elasticsearch is not None:
            elasticsearch.close()
            print("Conexão Elasticsearch encerrada.")


if __name__ == "__main__":
    executar_experimento()