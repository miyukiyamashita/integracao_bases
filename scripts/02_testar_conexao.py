import os

from dotenv import load_dotenv
from elasticsearch import Elasticsearch


load_dotenv()


ELASTICSEARCH_URL = os.getenv("ELASTICSEARCH_URL")
ELASTICSEARCH_USER = os.getenv("ELASTICSEARCH_USER")
ELASTICSEARCH_PASSWORD = os.getenv("ELASTICSEARCH_PASSWORD")


def main():
    print("Conectando ao Elasticsearch...")

    client = Elasticsearch(
        ELASTICSEARCH_URL,
        basic_auth=(
            ELASTICSEARCH_USER,
            ELASTICSEARCH_PASSWORD
        ),
        verify_certs=False
    )

    if client.ping():
        print("Conexão com Elasticsearch estabelecida!")

        info = client.info()

        print()
        print("Informações do servidor:")
        print(f"  Nome:    {info['name']}")
        print(f"  Versão:  {info['version']['number']}")
        print(f"  Cluster: {info['cluster_name']}")

    else:
        print("Não foi possível conectar ao Elasticsearch.")
        return

    index_name = "sucupira_camada2_v1"

    if client.indices.exists(index=index_name):
        print()
        print(f"Índice '{index_name}' encontrado!")
    else:
        print()
        print(f"Índice '{index_name}' não encontrado.")


if __name__ == "__main__":
    main()