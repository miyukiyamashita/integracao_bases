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

try:
    from rapidfuzz import fuzz
    TEM_RAPIDFUZZ = True
except ImportError:
    TEM_RAPIDFUZZ = False


load_dotenv()

INDICE_ELASTICSEARCH = "sucupira_camada2_v1"

TAMANHO_AMOSTRA = 100

SEMENTE_AMOSTRA = "v1"

# Candidatos recuperados pelo Elasticsearch por título
NUM_CANDIDATOS = 100

ANO_TOLERANCIA = 1

METRICA = "dice"

# Correspondência mínima exigida (0 a 1)
THRESHOLD_CORRESPONDENCIA = 0.65

TAMANHO_RADICAL = 5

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


def buscar_amostra_lattes(postgres):
    query = """
        SELECT
            id_artigo_lattes,
            titulo_normalizado_v2,
            ano_normalizado,
            status_camada1
        FROM integracao.camada2_pendentes_lattes
        WHERE titulo_normalizado_v2 IS NOT NULL
          AND titulo_normalizado_v2 <> ''
          AND ano_normalizado BETWEEN 2014 AND 2023
          AND status_camada1 IN ('SEM_MATCH_DOI', 'PENDENTE')
        ORDER BY md5(id_artigo_lattes::text || %s)
        LIMIT %s;
    """

    print()
    print("Buscando amostra Lattes...")
    print(f"Tamanho solicitado: {TAMANHO_AMOSTRA} | semente: {SEMENTE_AMOSTRA}")

    cursor = postgres.cursor()
    inicio = time.perf_counter()

    cursor.execute(query, (SEMENTE_AMOSTRA, TAMANHO_AMOSTRA))
    registros = cursor.fetchall()

    tempo = time.perf_counter() - inicio
    cursor.close()

    print(f"Registros encontrados: {len(registros)}")
    print(f"Tempo da consulta: {tempo:.2f} segundos")

    return registros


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
                    "match": {
                        "titulo": {"query": titulo}
                    }
                },
            }
        },
    }

    resposta = elasticsearch.search(
        index=INDICE_ELASTICSEARCH,
        body=consulta,
    )

    return resposta["hits"]["hits"]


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


def similaridade_dice(titulo_lattes, titulo_sucupira):
    """Dice simétrico sobre radicais. Retorna (nota, em_comum, total_lattes)."""
    a = {radical(t) for t in obter_tokens(titulo_lattes)}
    b = {radical(t) for t in obter_tokens(titulo_sucupira)}

    if not a or not b:
        return 0.0, 0, len(a)

    em_comum = len(a & b)
    nota = 2 * em_comum / (len(a) + len(b))

    return nota, em_comum, len(a)


def similaridade_rapidfuzz(titulo_lattes, titulo_sucupira):
    """token_set_ratio (0 a 1). Retorna None se a lib não estiver instalada."""
    if not TEM_RAPIDFUZZ:
        return None

    a = " ".join(obter_tokens(titulo_lattes))
    b = " ".join(obter_tokens(titulo_sucupira))

    if not a or not b:
        return 0.0

    return fuzz.token_set_ratio(a, b) / 100


def avaliar_candidato(titulo_lattes, titulo_sucupira):
    """Calcula as duas métricas e devolve também a nota da métrica escolhida."""
    dice, em_comum, total_lattes = similaridade_dice(
        titulo_lattes, titulo_sucupira
    )
    rf = similaridade_rapidfuzz(titulo_lattes, titulo_sucupira)

    if METRICA == "rapidfuzz":
        nota = rf if rf is not None else 0.0
    else:
        nota = dice

    return {
        "nota": nota,
        "dice": dice,
        "rapidfuzz": rf,
        "termos_correspondentes": em_comum,
        "termos_lattes": total_lattes,
    }


CAMPOS = [
    "id_artigo_lattes",
    "titulo_lattes",
    "ano_lattes",
    "status_camada1",
    "id_producao",
    "titulo_sucupira",
    "ano_sucupira",
    "diferenca_ano",
    "score_elasticsearch",
    "nota_metrica",
    "dice",
    "rapidfuzz",
    "termos_correspondentes",
    "termos_lattes",
    "aceito",
]


def salvar_csv(nome_arquivo, linhas):
    os.makedirs(PASTA_RESULTADOS, exist_ok=True)
    caminho = os.path.join(PASTA_RESULTADOS, nome_arquivo)

    with open(caminho, mode="w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CAMPOS)
        writer.writeheader()
        writer.writerows(linhas)

    print(f"Salvo em: {caminho}")


def melhor_candidato_do_titulo(elasticsearch, registro):
    """Retorna (melhor_par_ou_None, qtd_candidatos) para um título Lattes."""
    id_lattes, titulo_lattes, ano_lattes, status = registro

    candidatos = buscar_candidatos(elasticsearch, titulo_lattes, ano_lattes)

    melhor = None

    for candidato in candidatos:
        fonte = candidato["_source"]
        av = avaliar_candidato(titulo_lattes, fonte["titulo"])
        dif_ano = abs(ano_lattes - fonte["ano"])

        par = {
            "id_artigo_lattes": id_lattes,
            "titulo_lattes": titulo_lattes,
            "ano_lattes": ano_lattes,
            "status_camada1": status,
            "id_producao": fonte["id_producao"],
            "titulo_sucupira": fonte["titulo"],
            "ano_sucupira": fonte["ano"],
            "diferenca_ano": dif_ano,
            "score_elasticsearch": candidato["_score"],
            "nota_metrica": av["nota"],
            "dice": av["dice"],
            "rapidfuzz": av["rapidfuzz"],
            "termos_correspondentes": av["termos_correspondentes"],
            "termos_lattes": av["termos_lattes"],
            "aceito": av["nota"] >= THRESHOLD_CORRESPONDENCIA,
        }

        # Maior nota vence; empate -> menor diferença de ano
        if (
            melhor is None
            or par["nota_metrica"] > melhor["nota_metrica"]
            or (
                par["nota_metrica"] == melhor["nota_metrica"]
                and par["diferenca_ano"] < melhor["diferenca_ano"]
            )
        ):
            melhor = par

    return melhor, len(candidatos)


def executar_experimento():
    postgres = None
    elasticsearch = None

    if METRICA == "rapidfuzz" and not TEM_RAPIDFUZZ:
        raise RuntimeError(
            "METRICA = 'rapidfuzz', mas a biblioteca não está instalada. "
            "Rode: pip install rapidfuzz"
        )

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

        print()
        print("=" * 65)
        print("INICIANDO EXPERIMENTO DE MATCHING")
        print("=" * 65)
        print(f"Métrica                 : {METRICA}")
        print(f"Threshold               : {THRESHOLD_CORRESPONDENCIA:.0%}")
        print(f"Candidatos por título   : {NUM_CANDIDATOS}")
        print(f"Tolerância de ano       : +-{ANO_TOLERANCIA}")

        melhores = []
        total_candidatos = 0
        sem_candidatos = 0

        inicio_total = time.perf_counter()

        for numero, registro in enumerate(registros, start=1):
            melhor, qtd = melhor_candidato_do_titulo(elasticsearch, registro)

            total_candidatos += qtd

            if melhor is None:
                sem_candidatos += 1
            else:
                melhores.append(melhor)

            if numero % 10 == 0:
                aceitos = sum(1 for m in melhores if m["aceito"])
                tempo = time.perf_counter() - inicio_total
                print(
                    f"Processados: {numero:3d}/{len(registros)} "
                    f"| Candidatos analisados: {total_candidatos:5d} "
                    f"| Títulos com match: {aceitos:3d} "
                    f"| Tempo: {tempo:.2f}s"
                )

        tempo_total = time.perf_counter() - inicio_total
        aceitos = [m for m in melhores if m["aceito"]]

        # Ordena do melhor para o pior para facilitar a análise manual
        melhores.sort(key=lambda m: m["nota_metrica"], reverse=True)
        aceitos.sort(key=lambda m: m["nota_metrica"], reverse=True)

        print()
        print("=" * 65)
        print("RESULTADO DO EXPERIMENTO")
        print("=" * 65)
        print(f"Títulos Lattes analisados        : {len(registros):,}")
        print(f"Títulos sem nenhum candidato     : {sem_candidatos:,}")
        print(f"Candidatos analisados (total)    : {total_candidatos:,}")
        print(
            f"Títulos com match >= {THRESHOLD_CORRESPONDENCIA:.0%}"
            f"       : {len(aceitos):,}"
        )
        print(f"Tempo total                      : {tempo_total:.2f} segundos")
        print(
            f"Tempo médio por título           : "
            f"{tempo_total / len(registros):.4f} segundos"
        )

        # Distribuição das melhores notas: ajuda a escolher o threshold
        print()
        print("Distribuição da melhor nota de cada título:")
        faixas = [(0.9, 1.01), (0.8, 0.9), (0.7, 0.8), (0.6, 0.7),
                  (0.5, 0.6), (0.4, 0.5), (0.0, 0.4)]
        for baixo, alto in faixas:
            qtd = sum(1 for m in melhores if baixo <= m["nota_metrica"] < alto)
            print(f"  {baixo:.0%} a {min(alto, 1.0):.0%} : {qtd}")

        print()
        print("=" * 65)
        print("CORRESPONDÊNCIAS ENCONTRADAS")
        print("=" * 65)

        if not aceitos:
            print()
            print("Nenhuma correspondência acima do threshold.")
        else:
            for r in aceitos:
                print()
                print(f"Lattes ID       : {r['id_artigo_lattes']}")
                print(f"Título Lattes   : {r['titulo_lattes']}")
                print(f"Ano Lattes      : {r['ano_lattes']}")
                print(f"-> Sucupira ID  : {r['id_producao']}")
                print(f"-> Título       : {r['titulo_sucupira']}")
                print(f"-> Ano          : {r['ano_sucupira']} "
                      f"(dif. {r['diferenca_ano']})")
                print(f"-> Nota ({METRICA}) : {r['nota_metrica']:.2%}")
                print(f"-> Score ES     : {r['score_elasticsearch']:.4f}")
                print("-" * 65)

        print()
        salvar_csv("melhores_pares_todos.csv", melhores)
        salvar_csv("matches_aceitos.csv", aceitos)

    finally:
        if postgres is not None:
            postgres.close()
            print("\nConexão PostgreSQL encerrada.")

        if elasticsearch is not None:
            elasticsearch.close()
            print("Conexão Elasticsearch encerrada.")


if __name__ == "__main__":
    executar_experimento()