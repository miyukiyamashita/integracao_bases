import os

import psycopg2
from dotenv import load_dotenv


load_dotenv()


POSTGRES_HOST = os.getenv("POSTGRES_HOST")
POSTGRES_PORT = os.getenv("POSTGRES_PORT")
POSTGRES_DATABASE = os.getenv("POSTGRES_DATABASE")
POSTGRES_USER = os.getenv("POSTGRES_USER")
POSTGRES_PASSWORD = os.getenv("POSTGRES_PASSWORD")


def main():
    print("Conectando ao PostgreSQL...")

    try:
        connection = psycopg2.connect(
            host=POSTGRES_HOST,
            port=POSTGRES_PORT,
            database=POSTGRES_DATABASE,
            user=POSTGRES_USER,
            password=POSTGRES_PASSWORD
        )

        print("Conexão com PostgreSQL estabelecida!")

        cursor = connection.cursor()

        cursor.execute("""
            SELECT
                COUNT(*)
            FROM integracao.camada2_pendentes_sucupira;
        """)

        quantidade = cursor.fetchone()[0]

        print()
        print("Informações da Camada 2:")
        print(f"  Registros Sucupira: {quantidade:,}")

        cursor.close()
        connection.close()

        print()
        print("Conexão encerrada corretamente.")

    except Exception as error:
        print("Erro ao conectar ao PostgreSQL:")
        print(error)


if __name__ == "__main__":
    main()