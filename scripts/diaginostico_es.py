import os
import json
import urllib3
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

from dotenv import load_dotenv
from elasticsearch import Elasticsearch

load_dotenv()

INDICE = "sucupira_camada2_v1"

es = Elasticsearch(
    os.getenv("ELASTICSEARCH_URL"),
    basic_auth=(
        os.getenv("ELASTICSEARCH_USER"),
        os.getenv("ELASTICSEARCH_PASSWORD"),
    ),
    verify_certs=False,
)

print("=" * 60)
print("1) TOTAL DE DOCUMENTOS NO ÍNDICE")
print("=" * 60)
print(es.count(index=INDICE)["count"])

print()
print("=" * 60)
print("2) MAPPING DOS CAMPOS 'titulo' E 'ano'")
print("=" * 60)
mapping = es.indices.get_mapping(index=INDICE)
props = list(mapping.values())[0]["mappings"]["properties"]
for campo in ("titulo", "ano"):
    print(campo, "->", json.dumps(props.get(campo), ensure_ascii=False))

print()
print("=" * 60)
print("3) DOCUMENTOS POR ANO (cobertura do índice)")
print("=" * 60)
try:
    r = es.search(
        index=INDICE,
        size=0,
        aggs={"anos": {"terms": {"field": "ano", "size": 100,
                                   "order": {"_key": "asc"}}}},
    )
    for b in r["aggregations"]["anos"]["buckets"]:
        print(b["key"], b["doc_count"])
except Exception as e:
    print("Agregação falhou (campo 'ano' pode ser text):", e)

print()
print("=" * 60)
print("4) TESTE: buscar 5 documentos pelo PRÓPRIO título")
print("=" * 60)
amostra = es.search(
    index=INDICE,
    size=5,
    query={"match_all": {}},
    _source=["id_producao", "titulo", "ano"],
)["hits"]["hits"]

for doc in amostra:
    titulo = doc["_source"]["titulo"]
    ano = doc["_source"]["ano"]
    print()
    print("Título:", titulo)
    print("Ano (valor e tipo):", repr(ano), type(ano).__name__)

    sem_filtro = es.search(
        index=INDICE,
        size=5,
        query={"match": {"titulo": {"query": titulo}}},
    )["hits"]["total"]["value"]

    try:
        com_filtro = es.search(
            index=INDICE,
            size=5,
            query={"bool": {
                "filter": {"range": {"ano": {"gte": int(ano) - 1,
                                               "lte": int(ano) + 1}}},
                "must": {"match": {"titulo": {"query": titulo}}},
            }},
        )["hits"]["total"]["value"]
    except Exception as e:
        com_filtro = f"erro: {e}"

    print("Hits SEM filtro de ano:", sem_filtro)
    print("Hits COM filtro de ano:", com_filtro)

es.close()