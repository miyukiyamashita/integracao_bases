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
# >>> CONFIRA o schema e os nomes das colunas (veja a consulta de
# >>> information_schema enviada junto com este script).
TABELA_LATTES = "public.nova_tabela_lattes"
COL_IDS_LATTES = "ids"   # coluna com o(s) id(s) do título
                                       # (lista/array ou um id único)
COL_STATUS = None                      # ex.: "status_camada1" se a tabela
                                       # tiver essa coluna; None = sem filtro
STATUS_ACEITOS = ("SEM_MATCH_DOI", "PENDENTE")

# Tabela da Sucupira usada na camada de match exato
TABELA_SUCUPIRA_EXATO = "integracao.camada2_pendentes_sucupira"

TAMANHO_AMOSTRA = 100             # número de TÍTULOS únicos sorteados
SEMENTE_AMOSTRA = "v1"            # mesma semente = mesma amostra

ANO_MIN_LATTES = 2014
ANO_MAX_LATTES = 2023
ANO_MIN_SUCUPIRA = 2013
ANO_MAX_SUCUPIRA = 2024
ANO_TOLERANCIA = 1

# Camada 1: match exato (título normalizado idêntico + ano +-tolerância)
USAR_MATCH_EXATO = True

# Camada 2: Elasticsearch (recuperação) + Dice sobre radicais (decisão)
NUM_CANDIDATOS = 100
TAMANHO_RADICAL = 5

# Classificação pela nota (0 a 1):
#   nota >= LIMIAR_MATCH                        -> MATCH (aceito automaticamente)
#   LIMIAR_REVISAO <= nota < LIMIAR_MATCH       -> REVISAO (conferência manual)
#   nota < LIMIAR_REVISAO                       -> SEM_MATCH
LIMIAR_MATCH = 0.75
LIMIAR_REVISAO = 0.50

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

CAMPOS = [
    "ids_artigo_lattes",
    "qtd_ids",
    "titulo_lattes",
    "ano_lattes",
    "etapa",
    "classificacao",
    "nota",
    "id_producao",
    "titulo_sucupira",
    "ano_sucupira",
    "diferenca_ano",
    "score_elasticsearch",
    "termos_correspondentes",
    "termos_lattes",
    "contencao",
    "n_candidatos_exatos",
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

    contencao = True quando um título está inteiramente contido no outro
    (ex.: título com subtítulo cortado). Serve de pista na revisão manual.
    """
    a = {radical(t) for t in obter_tokens(titulo_lattes)}
    b = {radical(t) for t in obter_tokens(titulo_sucupira)}

    if not a or not b:
        return 0.0, 0, len(a), False

    em_comum = len(a & b)
    nota = 2 * em_comum / (len(a) + len(b))
    contencao = min(len(a), len(b)) >= 2 and (a <= b or b <= a)

    return nota, em_comum, len(a), contencao


def classificar(nota):
    if nota >= LIMIAR_MATCH:
        return "MATCH"
    if nota >= LIMIAR_REVISAO:
        return "REVISAO"
    return "SEM_MATCH"


def montar_linha(registro, etapa, nota, par=None, **extra):
    ids, titulo_lattes, ano_lattes = registro

    linha = {
        "ids_artigo_lattes": ";".join(str(i) for i in ids),
        "qtd_ids": len(ids),
        "titulo_lattes": titulo_lattes,
        "ano_lattes": ano_lattes,
        "etapa": etapa,
        "classificacao": classificar(nota),
        "nota": nota,
        "id_producao": None,
        "titulo_sucupira": None,
        "ano_sucupira": None,
        "diferenca_ano": None,
        "score_elasticsearch": None,
        "termos_correspondentes": None,
        "termos_lattes": None,
        "contencao": None,
        "n_candidatos_exatos": None,
    }

    if par is not None:
        linha.update(par)
        linha["diferenca_ano"] = abs(ano_lattes - par["ano_sucupira"])

    linha.update(extra)
    return linha


def carregar_exatos(postgres, registros):
    """
    Uma única consulta traz todas as produções da Sucupira cujo título
    normalizado é igual a algum título da amostra. Se a tabela ficar lenta,
    crie um índice em (titulo_normalizado_v2, ano_normalizado).
    """
    titulos = list({r[1] for r in registros})

    sql = f"""
        SELECT id_producao, titulo_normalizado_v2, ano_normalizado
        FROM {TABELA_SUCUPIRA_EXATO}
        WHERE titulo_normalizado_v2 = ANY(%s)
          AND ano_normalizado BETWEEN %s AND %s
    """

    cursor = postgres.cursor()
    cursor.execute(sql, (titulos, ANO_MIN_SUCUPIRA, ANO_MAX_SUCUPIRA))

    por_titulo = {}
    for id_producao, titulo, ano in cursor.fetchall():
        por_titulo.setdefault(titulo, []).append((id_producao, int(ano)))

    cursor.close()
    return por_titulo


def resolver_exato(registro, por_titulo):
    _, titulo_lattes, ano_lattes = registro

    candidatos = [
        (abs(ano_lattes - ano), id_producao, ano)
        for id_producao, ano in por_titulo.get(titulo_lattes, [])
        if abs(ano_lattes - ano) <= ANO_TOLERANCIA
    ]

    if not candidatos:
        return None

    # menor diferença de ano; depois menor id (resultado estável)
    candidatos.sort(key=lambda c: (c[0], str(c[1])))
    _, id_producao, ano_sucupira = candidatos[0]

    n_termos = len(obter_tokens(titulo_lattes))

    par = {
        "id_producao": id_producao,
        "titulo_sucupira": titulo_lattes,
        "ano_sucupira": ano_sucupira,
        "termos_correspondentes": n_termos,
        "termos_lattes": n_termos,
        "contencao": True,
    }

    return montar_linha(
        registro,
        etapa="exato",
        nota=1.0,
        par=par,
        n_candidatos_exatos=len(candidatos),
    )


def buscar_candidatos(elasticsearch, titulo, ano):
    consulta = {
        "size": NUM_CANDIDATOS,
        "_source": ["id_producao", "titulo", "ano"],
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


def resolver_fuzzy(elasticsearch, registro):
    _, titulo_lattes, ano_lattes = registro

    candidatos = buscar_candidatos(elasticsearch, titulo_lattes, ano_lattes)

    melhor = None

    for candidato in candidatos:
        fonte = candidato["_source"]
        nota, em_comum, total, contencao = similaridade(
            titulo_lattes, fonte["titulo"]
        )
        dif_ano = abs(ano_lattes - fonte["ano"])

        # Maior nota vence; empate -> menor diferença de ano
        if (
            melhor is None
            or nota > melhor["nota"]
            or (nota == melhor["nota"] and dif_ano < melhor["dif_ano"])
        ):
            melhor = {
                "nota": nota,
                "dif_ano": dif_ano,
                "par": {
                    "id_producao": fonte["id_producao"],
                    "titulo_sucupira": fonte["titulo"],
                    "ano_sucupira": fonte["ano"],
                    "score_elasticsearch": candidato["_score"],
                    "termos_correspondentes": em_comum,
                    "termos_lattes": total,
                    "contencao": contencao,
                },
            }

    if melhor is None:
        return montar_linha(registro, etapa="fuzzy_sem_candidato", nota=0.0), 0

    linha = montar_linha(
        registro,
        etapa="fuzzy",
        nota=melhor["nota"],
        par=melhor["par"],
    )

    return linha, len(candidatos)


def salvar_csv(nome_arquivo, linhas):
    os.makedirs(PASTA_RESULTADOS, exist_ok=True)
    caminho = os.path.join(PASTA_RESULTADOS, nome_arquivo)

    with open(caminho, mode="w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=CAMPOS)
        writer.writeheader()
        writer.writerows(linhas)

    print(f"Salvo em: {caminho} ({len(linhas)} linhas)")


def imprimir_resumo(linhas, tempos, total_candidatos):
    total = len(linhas)
    por_classe = {"MATCH": 0, "REVISAO": 0, "SEM_MATCH": 0}
    ids_por_classe = {"MATCH": 0, "REVISAO": 0, "SEM_MATCH": 0}
    por_etapa = {}

    for linha in linhas:
        por_classe[linha["classificacao"]] += 1
        ids_por_classe[linha["classificacao"]] += linha["qtd_ids"]
        por_etapa[linha["etapa"]] = por_etapa.get(linha["etapa"], 0) + 1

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
        salvar_csv("resultado_todos.csv", linhas)
        salvar_csv(
            "matches_aceitos.csv",
            [l for l in linhas if l["classificacao"] == "MATCH"],
        )
        salvar_csv(
            "revisao_manual.csv",
            [l for l in linhas if l["classificacao"] == "REVISAO"],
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