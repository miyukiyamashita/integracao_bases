"""Audita a base extraída de matches Lattes--Sucupira.

Este script somente executa consultas de leitura. Ele não recria nem popula
``integracao.validacao_matches`` e não consulta o Elasticsearch.
"""

from __future__ import annotations

import argparse
import logging
import os
from contextlib import contextmanager
from typing import Any, Iterator

import psycopg2
from dotenv import load_dotenv


load_dotenv()

LOGGER = logging.getLogger("preparar_validacao_matches")
TABELA_VALIDACAO = "integracao.validacao_matches"
TABELA_TITULOS = "integracao.matching_titulos"
TABELA_PARES = "integracao.matching_pares_titulo"

EXPECTED_COUNTS = {
    "total": 2_694_391,
    "primary": 1_511_214,
    "secondary": 1_183_177,
    "titles": 1_511_214,
}


def conectar_postgresql():
    """Abre uma conexão com a sessão PostgreSQL explicitamente read-only."""
    required = (
        "POSTGRES_HOST",
        "POSTGRES_PORT",
        "POSTGRES_DATABASE",
        "POSTGRES_USER",
        "POSTGRES_PASSWORD",
    )
    missing = [name for name in required if not os.getenv(name)]
    if missing:
        raise RuntimeError(
            "Variáveis de conexão ausentes no ambiente/.env: "
            + ", ".join(missing)
        )

    return psycopg2.connect(
        host=os.environ["POSTGRES_HOST"],
        port=os.environ["POSTGRES_PORT"],
        database=os.environ["POSTGRES_DATABASE"],
        user=os.environ["POSTGRES_USER"],
        password=os.environ["POSTGRES_PASSWORD"],
        application_name="preparar_validacao_matches",
        options="-c default_transaction_read_only=on",
    )


@contextmanager
def cursor_readonly(connection) -> Iterator[Any]:
    cursor = connection.cursor()
    try:
        yield cursor
    finally:
        cursor.close()


def fetch_one(connection, query: str, parameters: tuple[Any, ...] = ()) -> Any:
    with cursor_readonly(connection) as cursor:
        cursor.execute(query, parameters)
        row = cursor.fetchone()
        return row[0] if row else None


def fetch_rows(connection, query: str, parameters: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
    with cursor_readonly(connection) as cursor:
        cursor.execute(query, parameters)
        return cursor.fetchall()


def log_expected(name: str, actual: int) -> None:
    expected = EXPECTED_COUNTS.get(name)
    if expected is None:
        return
    if actual == expected:
        LOGGER.info("  conferência %s: %s (esperado)", name, f"{actual:,}")
    else:
        LOGGER.warning(
            "  conferência %s: %s; referência informada: %s",
            name,
            f"{actual:,}",
            f"{expected:,}",
        )


def print_section(title: str) -> None:
    print(f"\n=== {title} ===")


def run_basic_counts(connection) -> None:
    print_section("Contagens básicas")
    rows = fetch_rows(
        connection,
        f"""
        SELECT
            COUNT(*) AS total,
            COUNT(*) FILTER (WHERE principal) AS primary_pairs,
            COUNT(*) FILTER (WHERE NOT principal) AS secondary_pairs,
            COUNT(DISTINCT (titulo_lattes, ano_lattes)) AS titles
        FROM {TABELA_VALIDACAO};
        """,
    )
    total, primary, secondary, titles = rows[0]
    for label, value in (
        ("total", total),
        ("primary", primary),
        ("secondary", secondary),
        ("titles", titles),
    ):
        print(f"{label}: {value:,}")
        log_expected(label, value)


def run_integrity_checks(connection) -> None:
    print_section("Integridade dos pares")
    primary_violations = fetch_one(
        connection,
        f"""
        SELECT COUNT(*)
        FROM (
            SELECT titulo_lattes, ano_lattes
            FROM {TABELA_VALIDACAO}
            GROUP BY titulo_lattes, ano_lattes
            HAVING COUNT(*) FILTER (WHERE principal) <> 1
        ) violations;
        """,
    )
    duplicate_groups, duplicate_rows = fetch_rows(
        connection,
        f"""
        SELECT COUNT(*), COALESCE(SUM(qtd - 1), 0)
        FROM (
            SELECT titulo_lattes, ano_lattes, id_producao, COUNT(*) AS qtd
            FROM {TABELA_VALIDACAO}
            GROUP BY titulo_lattes, ano_lattes, id_producao
            HAVING COUNT(*) > 1
        ) duplicates;
        """,
    )[0]
    missing_ids = fetch_one(
        connection,
        f"SELECT COUNT(*) FROM {TABELA_VALIDACAO} WHERE id_producao IS NULL OR btrim(id_producao) = '';",
    )
    missing_metadata, inconsistent_metadata = fetch_rows(
        connection,
        f"""
        SELECT
            COUNT(*) FILTER (
                WHERE titulo_lattes IS NULL OR ano_lattes IS NULL
                   OR ano_sucupira IS NULL OR etapa IS NULL OR regra IS NULL
                   OR classificacao IS NULL OR titulo_sucupira IS NULL
            ),
            COUNT(*) FILTER (
                WHERE diferenca_ano IS DISTINCT FROM (ano_sucupira - ano_lattes)
            )
        FROM {TABELA_VALIDACAO};
        """,
    )[0]
    print(f"combinações sem exatamente um primary: {primary_violations:,}")
    print(f"grupos duplicados (título/ano/produção): {duplicate_groups:,}")
    print(f"linhas excedentes em grupos duplicados: {duplicate_rows:,}")
    print(f"IDs Sucupira ausentes: {missing_ids:,}")
    print(f"linhas com metadados obrigatórios ausentes: {missing_metadata:,}")
    print(f"linhas com diferenca_ano inconsistente: {inconsistent_metadata:,}")


def run_metadata_checks(connection) -> None:
    print_section("Distribuições de matching")
    rows = fetch_rows(
        connection,
        f"""
        SELECT etapa, regra, COUNT(*)
        FROM {TABELA_VALIDACAO}
        GROUP BY etapa, regra
        ORDER BY etapa NULLS FIRST, regra NULLS FIRST;
        """,
    )
    print("etapa | regra | pares")
    for etapa, regra, count in rows:
        print(f"{etapa!s:>10} | {regra!s:>18} | {count:,}")

    inconsistent = fetch_one(
        connection,
        f"""
        SELECT COUNT(*)
        FROM (
            SELECT titulo_lattes, ano_lattes
            FROM {TABELA_VALIDACAO}
            GROUP BY titulo_lattes, ano_lattes
            HAVING COUNT(DISTINCT etapa) > 1
                OR COUNT(DISTINCT regra) > 1
                OR COUNT(DISTINCT classificacao) > 1
        ) metadata;
        """,
    )
    print(f"títulos com metadata de matching divergente entre pares: {inconsistent:,}")


def run_original_comparison(connection) -> None:
    print_section("Comparação com tabelas de origem")
    rows = fetch_rows(
        connection,
        f"""
        SELECT
            (SELECT COUNT(*) FROM {TABELA_TITULOS} WHERE classificacao = 'MATCH'),
            (SELECT COUNT(*)
             FROM {TABELA_TITULOS} t
             LEFT JOIN (
                 SELECT DISTINCT titulo_lattes, ano_lattes
                 FROM {TABELA_VALIDACAO}
             ) v USING (titulo_lattes, ano_lattes)
             WHERE t.classificacao = 'MATCH' AND v.titulo_lattes IS NULL),
            (SELECT COUNT(*) FROM {TABELA_PARES} p
             JOIN {TABELA_TITULOS} t USING (titulo_lattes, ano_lattes)
             WHERE t.classificacao = 'MATCH'),
            (SELECT COUNT(*) FROM {TABELA_VALIDACAO} v
             LEFT JOIN {TABELA_PARES} p USING (titulo_lattes, ano_lattes, id_producao)
             WHERE p.id_producao IS NULL),
            (SELECT COUNT(*)
             FROM {TABELA_VALIDACAO} v
             JOIN {TABELA_TITULOS} t USING (titulo_lattes, ano_lattes)
             WHERE v.etapa IS DISTINCT FROM t.etapa
                OR v.regra IS DISTINCT FROM t.regra
                OR v.classificacao IS DISTINCT FROM t.classificacao
                OR v.nota IS DISTINCT FROM t.nota
                OR v.score_elasticsearch IS DISTINCT FROM t.score_elasticsearch
                OR v.titulo_sucupira IS DISTINCT FROM t.titulo_sucupira
                OR v.qtd_ids_lattes IS DISTINCT FROM t.qtd_ids_lattes
                OR v.qtd_ids_sucupira IS DISTINCT FROM t.qtd_ids_sucupira
                OR v.versao_regras IS DISTINCT FROM t.versao_regras)
        """,
    )[0]
    (
        match_titles,
        missing_titles,
        source_pairs,
        missing_source_pairs,
        metadata_mismatches,
    ) = rows
    print(f"MATCH titles na matching_titulos: {match_titles:,}")
    print(f"MATCH titles da origem sem linha na validação: {missing_titles:,}")
    print(f"pares MATCH reconstruídos da origem: {source_pairs:,}")
    print(f"linhas da validação ausentes em matching_pares_titulo: {missing_source_pairs:,}")
    print(f"linhas com metadados divergentes da matching_titulos: {metadata_mismatches:,}")


def run_pair_statistics(connection, top_ambiguous: int) -> None:
    print_section("Estatísticas por título")
    one, multiple, percentage, average, maximum = fetch_rows(
        connection,
        f"""
        WITH counts AS (
            SELECT titulo_lattes, ano_lattes, COUNT(*) AS pairs
            FROM {TABELA_VALIDACAO}
            GROUP BY titulo_lattes, ano_lattes
        )
        SELECT
            COUNT(*) FILTER (WHERE pairs = 1),
            COUNT(*) FILTER (WHERE pairs > 1),
            100.0 * COUNT(*) FILTER (WHERE pairs > 1) / NULLIF(COUNT(*), 0),
            AVG(pairs),
            MAX(pairs)
        FROM counts;
        """,
    )[0]
    print(f"títulos com exatamente um par: {one:,}")
    print(f"títulos com múltiplos pares: {multiple:,}")
    print(f"percentual com múltiplos pares: {percentage:.2f}%")
    print(f"média de pares por título: {average:.2f}")
    print(f"máximo de pares por título: {maximum:,}")

    print("\nDistribuição de pares por título:")
    for pairs, titles in fetch_rows(
        connection,
        f"""
        SELECT pairs, COUNT(*)
        FROM (
            SELECT titulo_lattes, ano_lattes, COUNT(*) AS pairs
            FROM {TABELA_VALIDACAO}
            GROUP BY titulo_lattes, ano_lattes
        ) counts
        GROUP BY pairs
        ORDER BY pairs;
        """,
    ):
        print(f"  {pairs:>4} par(es): {titles:,} título(s)")

    print("\nTítulos mais ambíguos:")
    for title, year, pairs, sucupira_ids in fetch_rows(
        connection,
        f"""
        SELECT titulo_lattes, ano_lattes, COUNT(*), COUNT(DISTINCT id_producao)
        FROM {TABELA_VALIDACAO}
        GROUP BY titulo_lattes, ano_lattes
        HAVING COUNT(*) > 1
        ORDER BY COUNT(*) DESC, titulo_lattes
        LIMIT %s;
        """,
        (top_ambiguous,),
    ):
        print(f"  {year} | {pairs:>3} pares / {sucupira_ids:>3} produções | {title}")


def run_rule_statistics(connection) -> None:
    print_section("Pares primary/secondary por regra")
    for etapa, regra, primary, secondary in fetch_rows(
        connection,
        f"""
        SELECT etapa, regra,
               COUNT(*) FILTER (WHERE principal),
               COUNT(*) FILTER (WHERE NOT principal)
        FROM {TABELA_VALIDACAO}
        GROUP BY etapa, regra
        ORDER BY etapa, regra;
        """,
    ):
        print(f"{etapa} / {regra}: primary={primary:,}; secondary={secondary:,}")

    print("\nDistribuição de Dice (títulos fuzzy com regra dice; intervalos de 0,05):")
    for bucket, titles in fetch_rows(
        connection,
        f"""
        SELECT COALESCE(FLOOR(nota * 20) / 20.0, -1.0) AS bucket,
               COUNT(DISTINCT (titulo_lattes, ano_lattes))
        FROM {TABELA_VALIDACAO}
        WHERE etapa = 'fuzzy' AND regra = 'dice'
        GROUP BY bucket
        ORDER BY bucket;
        """,
    ):
        label = "NULL" if bucket == -1.0 else f"[{bucket:.2f}, {bucket + 0.05:.2f})"
        print(f"  {label}: {titles:,} título(s)")

    print("\nDistribuição de diferença de ano (pares):")
    for difference, pairs in fetch_rows(
        connection,
        f"""
        SELECT diferenca_ano, COUNT(*)
        FROM {TABELA_VALIDACAO}
        GROUP BY diferenca_ano
        ORDER BY diferenca_ano NULLS FIRST;
        """,
    ):
        print(f"  {difference!s:>4}: {pairs:,}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Audita integracao.validacao_matches sem alterar o banco."
    )
    parser.add_argument(
        "--skip-original-comparison",
        action="store_true",
        help="não consultar matching_titulos/matching_pares_titulo",
    )
    parser.add_argument(
        "--top-ambiguous",
        type=int,
        default=20,
        help="quantidade de títulos ambíguos exibidos (padrão: 20)",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if args.top_ambiguous < 1:
        raise ValueError("--top-ambiguous deve ser positivo")

    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    connection = None
    try:
        LOGGER.info("Conectando ao PostgreSQL em sessão somente leitura...")
        connection = conectar_postgresql()
        run_basic_counts(connection)
        run_integrity_checks(connection)
        run_metadata_checks(connection)
        if not args.skip_original_comparison:
            run_original_comparison(connection)
        run_pair_statistics(connection, args.top_ambiguous)
        run_rule_statistics(connection)
        LOGGER.info("Auditoria concluída.")
        return 0
    except (OSError, psycopg2.Error, RuntimeError, ValueError) as error:
        LOGGER.error("Falha na auditoria: %s", error)
        return 1
    finally:
        if connection is not None:
            connection.close()
            LOGGER.info("Conexão PostgreSQL encerrada.")


if __name__ == "__main__":
    raise SystemExit(main())
