import os
import time
import warnings

import psycopg2
from dotenv import load_dotenv
from elasticsearch import Elasticsearch
from elasticsearch.helpers import streaming_bulk

load_dotenv()

INDEX_NAME = "sucupira_camada2_v1"

# Primeira carga experimental. Use None para carregar a base completa.
LIMITE_POR_ANO = None

# Documentos por requisição Bulk (e por leitura do cursor)
CHUNK_SIZE = 1_000

MAX_ERROS_IMPRESSOS = 10

VERIFICAR_CERTIFICADO = False


def exigir_env(nome):
    valor = os.getenv(nome)
    if not valor:
        raise RuntimeError(f"Variável de ambiente ausente: {nome}")
    return valor


def conectar_postgresql():
    print("Conectando ao PostgreSQL...")

    connection = psycopg2.connect(
        host=exigir_env("POSTGRES_HOST"),
        port=exigir_env("POSTGRES_PORT"),
        database=exigir_env("POSTGRES_DATABASE"),
        user=exigir_env("POSTGRES_USER"),
        password=exigir_env("POSTGRES_PASSWORD"),
    )

    print("PostgreSQL conectado!")
    return connection


def conectar_elasticsearch():
    print("Conectando ao Elasticsearch...")

    if not VERIFICAR_CERTIFICADO:
        warnings.filterwarnings("ignore", message=".*verify_certs=False.*")

    client = Elasticsearch(
        exigir_env("ELASTICSEARCH_URL"),
        basic_auth=(
            exigir_env("ELASTICSEARCH_USER"),
            exigir_env("ELASTICSEARCH_PASSWORD"),
        ),
        verify_certs=VERIFICAR_CERTIFICADO,
    )

    if not client.ping():
        raise RuntimeError("Não foi possível conectar ao Elasticsearch.")

    print("Elasticsearch conectado!")
    return client


def montar_consulta():
    base = """
        SELECT id_producao, titulo_normalizado_v2, ano_normalizado
        FROM integracao.camada2_pendentes_sucupira
        WHERE ano_normalizado BETWEEN 2013 AND 2024
          AND titulo_normalizado_v2 IS NOT NULL
          AND btrim(titulo_normalizado_v2) <> ''
    """

    if LIMITE_POR_ANO is None:
        return base + " ORDER BY id_producao", None

    sql = f"""
        SELECT id_producao, titulo_normalizado_v2, ano_normalizado
        FROM (
            SELECT id_producao, titulo_normalizado_v2, ano_normalizado,
                   row_number() OVER (
                       PARTITION BY ano_normalizado
                       ORDER BY md5(id_producao::text)
                   ) AS rn
            FROM ({base}) b
        ) t
        WHERE rn <= %s
        ORDER BY id_producao
    """
    return sql, (LIMITE_POR_ANO,)


def gerar_documentos(cursor):
    """
    Lê os registros do PostgreSQL em lotes e gera documentos para o
    Elasticsearch. O yield evita carregar tudo na memória.

    O _id é o id_producao, então reexecutar o script sobrescreve
    os mesmos documentos em vez de duplicá-los.
    """
    while True:
        registros = cursor.fetchmany(CHUNK_SIZE)

        if not registros:
            break

        for id_producao, titulo, ano in registros:
            yield {
                "_index": INDEX_NAME,
                "_id": str(id_producao),
                "_source": {
                    "id_producao": id_producao,
                    "titulo": titulo,
                    "ano": int(ano),
                },
            }


def indexar_sucupira():
    inicio = time.perf_counter()

    postgres = None
    cursor = None
    elasticsearch = None

    try:
        postgres = conectar_postgresql()
        elasticsearch = conectar_elasticsearch()

        if not elasticsearch.indices.exists(index=INDEX_NAME):
            raise RuntimeError(f"O índice '{INDEX_NAME}' não existe.")

        print(f"Índice '{INDEX_NAME}' encontrado!")

        antes = elasticsearch.count(index=INDEX_NAME)["count"]
        print(f"Documentos já presentes no índice: {antes:,}")

        # Cursor nomeado = server-side: o PostgreSQL entrega em lotes
        cursor = postgres.cursor(name="cursor_sucupira_camada2")

        sql, params = montar_consulta()
        cursor.execute(sql, params)

        planejados = f"{LIMITE_POR_ANO:,}" if LIMITE_POR_ANO else "todos"
        print(f"\nConsulta executada. Registros planejados: {planejados}")
        print("\nIniciando indexação...\n")

        sucessos = 0
        erros = 0

        for sucesso, resultado in streaming_bulk(
            elasticsearch,
            gerar_documentos(cursor),
            chunk_size=CHUNK_SIZE,
            max_chunk_bytes=50 * 1024 * 1024,
            max_retries=3,
            initial_backoff=2,
            max_backoff=30,
            raise_on_error=False,
            raise_on_exception=True,
            yield_ok=True,
        ):
            if sucesso:
                sucessos += 1
            else:
                erros += 1
                if erros <= MAX_ERROS_IMPRESSOS:
                    print(f"\nERRO AO INDEXAR DOCUMENTO: {resultado}")

            total = sucessos + erros

            if total % CHUNK_SIZE == 0:
                decorrido = time.perf_counter() - inicio
                velocidade = total / decorrido if decorrido > 0 else 0
                print(
                    f"Processados: {total:,} | "
                    f"Sucesso: {sucessos:,} | "
                    f"Erros: {erros:,} | "
                    f"Velocidade: {velocidade:,.2f} docs/s"
                )

        tempo_total = time.perf_counter() - inicio
        velocidade_media = sucessos / tempo_total if tempo_total > 0 else 0

        print("\n" + "=" * 60)
        print("RESULTADO DA INDEXAÇÃO")
        print("=" * 60)
        print(f"Documentos indexados : {sucessos:,}")
        print(f"Documentos com erro  : {erros:,}")
        print(f"Tempo total          : {tempo_total:.2f} segundos")
        print(f"Velocidade média     : {velocidade_media:,.2f} docs/s")

        elasticsearch.indices.refresh(index=INDEX_NAME)

        depois = elasticsearch.count(index=INDEX_NAME)["count"]
        print(f"\nDocumentos no Elasticsearch agora: {depois:,}")

        if depois != antes + sucessos:
            print(
                "Aviso: a contagem difere de (antes + indexados). "
                "Isso é esperado se o script já foi executado antes "
                "(mesmos _id sobrescritos)."
            )

        print("\nProcesso concluído.")

    finally:
        if cursor is not None:
            cursor.close()

        if postgres is not None:
            postgres.close()

        if elasticsearch is not None:
            elasticsearch.close()


if __name__ == "__main__":
    indexar_sucupira()