"""Validação experimental de correspondências Lattes--Sucupira por autoria.

O script é deliberadamente somente leitura. A comparação é feita no nível de
cada artigo Lattes e de cada produção Sucupira de um grupo título/ano.
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import os
import re
import time
import unicodedata
from collections import Counter, defaultdict
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, Sequence

import psycopg2
from dotenv import load_dotenv


load_dotenv()
LOGGER = logging.getLogger("validar_autoria_matches")
METHODOLOGY_VERSION = "autoria-v1"
DEFAULT_MAX_COMPARISONS = 100_000
INT64_MIN, INT64_MAX = -(2**63), 2**63 - 1

T_VALIDACAO = "integracao.validacao_matches"
T_TITULOS = "integracao.matching_titulos"
T_LATTES = "integracao.camada2_pendentes_lattes"
T_AUTORES_LATTES = "public.autores_artigo_limpos"
T_AUTORES_SUCUPIRA = "public.autores_producao"


@dataclass(frozen=True)
class Grupo:
    titulo: str
    ano: int
    qtd_lattes_esperada: int | None
    qtd_sucupira_esperada: int | None


@dataclass
class AutorStats:
    raw_count: int = 0
    valid_count: int = 0
    distinct_count: int = 0
    duplicate_count: int = 0
    missing_count: int = 0
    citation_only_count: int = 0
    names: set[str] = field(default_factory=set)


@dataclass(frozen=True)
class Metrics:
    common: int
    union: int
    jaccard: float | None
    dice: float | None
    overlap: float | None
    coverage_lattes: float | None
    coverage_sucupira: float | None
    status: str
    intersection: tuple[str, ...]


@dataclass
class CandidateResult:
    production_id: int
    original: Mapping[str, Any]
    metrics: Metrics
    ranking: int | None = None
    dice_exact: Fraction | None = None


def normalizar_nome(nome: str | None) -> str | None:
    """Normaliza deterministicamente um nome, sem reordenar ou abreviar tokens."""
    if nome is None:
        return None
    texto = str(nome).strip()
    if not texto:
        return None
    texto = unicodedata.normalize("NFKD", texto)
    texto = "".join(c for c in texto if not unicodedata.combining(c))
    texto = texto.casefold()
    # Pontuação vira espaço para não concatenar tokens separados.
    texto = re.sub(r"[^\w\s]", " ", texto, flags=re.UNICODE)
    texto = re.sub(r"_+", " ", texto)
    return re.sub(r"\s+", " ", texto).strip() or None


def classificar_autoria(a: set[str], b: set[str]) -> str:
    if not a or not b:
        return "AUTORIA_INSUFICIENTE"
    comum = a & b
    if a == b:
        return "AUTORIA_IDENTICA"
    if a < b or b < a:
        return "AUTORIA_CONTIDA"
    if comum:
        return "AUTORIA_PARCIAL"
    return "SEM_AUTORES_COMUNS"


def calcular_metricas_autoria(a: set[str], b: set[str]) -> Metrics:
    """Calcula métricas apenas quando os dois conjuntos têm autores válidos."""
    inter = tuple(sorted(a & b))
    common = len(inter)
    union = len(a | b)
    status = classificar_autoria(a, b)
    if not a or not b:
        return Metrics(common, union, None, None, None, None, None, status, inter)
    return Metrics(
        common,
        union,
        common / union,
        (2 * common) / (len(a) + len(b)),
        common / min(len(a), len(b)),
        common / len(a),
        common / len(b),
        status,
        inter,
    )


def dice_fraction(a: set[str], b: set[str]) -> Fraction | None:
    if not a or not b:
        return None
    return Fraction(2 * len(a & b), len(a) + len(b))


def ranquear_candidatos(candidates: Sequence[CandidateResult]) -> tuple[list[CandidateResult], Fraction | None, list[int]]:
    """Atribui ranking denso por Dice; candidatos insuficientes não são ranqueados."""
    comparable = [c for c in candidates if c.metrics.dice is not None]
    comparable.sort(key=lambda c: (-(c.dice_exact or Fraction(0)), c.production_id))
    previous: Fraction | None = None
    rank = 0
    for candidate in comparable:
        score = candidate.dice_exact
        if score != previous:
            rank += 1
            previous = score
        candidate.ranking = rank
    best_positive = max((c.dice_exact for c in comparable if c.metrics.common > 0), default=None)
    best_ids = [c.production_id for c in comparable if best_positive is not None and c.dice_exact == best_positive]
    return comparable, best_positive, best_ids


def parse_production_id(value: Any) -> int:
    """Converte um id textual em bigint válido sem fazer cast na coluna SQL."""
    text = str(value).strip() if value is not None else ""
    if not re.fullmatch(r"[+-]?\d+", text):
        raise ValueError(f"id_producao inválido: {value!r}")
    number = int(text)
    if not INT64_MIN <= number <= INT64_MAX:
        raise ValueError(f"id_producao fora do intervalo bigint: {value!r}")
    return number


def _rank_candidates(candidates: Sequence[CandidateResult]) -> tuple[list[CandidateResult], Fraction | None, list[int]]:
    """Versão interna que preserva a fração Dice exata em cada candidato."""
    comparable = [c for c in candidates if c.metrics.dice is not None]
    comparable.sort(key=lambda c: (-(c.dice_exact or Fraction(0)), c.production_id))
    previous: Fraction | None = None
    rank = 0
    for candidate in comparable:
        score = candidate.dice_exact
        if score != previous:
            rank += 1
            previous = score
        candidate.ranking = rank
    best = max((c.dice_exact for c in comparable if c.metrics.common > 0), default=None)
    ids = [c.production_id for c in comparable if best is not None and c.dice_exact == best]
    return comparable, best, ids


def avaliar_indicadores_secundarios(
    primary: CandidateResult | None,
    candidates: Sequence[CandidateResult],
) -> tuple[bool, bool]:
    """Calcula os indicadores de superioridade sem tratar zero como ausente."""
    primary_score = primary.dice_exact if primary is not None else None
    secondary_scores = [
        candidate.dice_exact
        for candidate in candidates
        if not candidate.original["principal"] and candidate.dice_exact is not None
    ]
    best_secondary = max(secondary_scores, default=None)
    secondary_positive = any(score > 0 for score in secondary_scores)
    strictly_better = (
        primary_score is not None
        and best_secondary is not None
        and best_secondary > primary_score
    )
    unevaluable_primary_positive_secondary = primary_score is None and secondary_positive
    return strictly_better, unevaluable_primary_positive_secondary


def _parametros_conexao_postgresql(prefix: str) -> dict[str, str]:
    """Converte a configuração de ambiente em argumentos do psycopg2."""
    env_prefixes = {
        "POSTGRES": "POSTGRES",
        "POSTGRES_SUCUPIRA": "POSTGRES_SUCUPIRA",
    }
    try:
        env_prefix = env_prefixes[prefix]
    except KeyError as error:
        raise ValueError(f"Prefixo de conexão não suportado: {prefix!r}") from error

    values = {
        "host": os.getenv(f"{env_prefix}_HOST"),
        "port": os.getenv(f"{env_prefix}_PORT"),
        "dbname": os.getenv(f"{env_prefix}_DATABASE"),
        "user": os.getenv(f"{env_prefix}_USER"),
        "password": os.getenv(f"{env_prefix}_PASSWORD"),
    }
    missing = [
        f"{env_prefix}_{suffix}"
        for suffix, value in (
            ("HOST", values["host"]),
            ("PORT", values["port"]),
            ("DATABASE", values["dbname"]),
            ("USER", values["user"]),
            ("PASSWORD", values["password"]),
        )
        if not value
    ]
    if missing:
        raise RuntimeError("Variáveis de conexão ausentes no ambiente/.env: " + ", ".join(missing))
    return {key: value for key, value in values.items() if value is not None}


def conectar_postgresql(prefix: str = "POSTGRES", application_name: str = "validar_autoria_matches"):
    """Abre uma conexão read-only usando POSTGRES_* ou POSTGRES_SUCUPIRA_*.

    Para Lattes, POSTGRES_* é o fallback compatível com os scripts existentes.
    """
    return psycopg2.connect(
        **_parametros_conexao_postgresql(prefix),
        application_name=application_name,
        options="-c default_transaction_read_only=on",
    )


def conectar_bancos() -> tuple[Any, Any]:
    """Abre Lattes e Sucupira e desfaz a primeira abertura se a segunda falhar."""
    lattes = conectar_postgresql("POSTGRES", "validar_autoria_matches_lattes")
    try:
        sucupira = conectar_postgresql("POSTGRES_SUCUPIRA", "validar_autoria_matches_sucupira")
    except Exception:
        lattes.close()
        raise
    return lattes, sucupira


@contextmanager
def cursor(connection) -> Iterator[Any]:
    cur = connection.cursor()
    try:
        yield cur
    finally:
        cur.close()


def selecionar_grupos(connection, titulo: str | None, ano: int | None, top: int | None) -> list[Grupo]:
    if titulo is not None:
        rows = fetch_rows(connection, f"""SELECT t.titulo_lattes, t.ano_lattes, t.qtd_ids_lattes, t.qtd_ids_sucupira
            FROM {T_TITULOS} t WHERE t.classificacao = 'MATCH' AND t.titulo_lattes = %s AND t.ano_lattes = %s""", (titulo, ano))
    else:
        rows = fetch_rows(connection, f"""SELECT v.titulo_lattes, v.ano_lattes,
            MAX(t.qtd_ids_lattes), COUNT(DISTINCT v.id_producao)
            FROM {T_VALIDACAO} v JOIN {T_TITULOS} t USING (titulo_lattes, ano_lattes)
            WHERE t.classificacao = 'MATCH'
            GROUP BY v.titulo_lattes, v.ano_lattes
            ORDER BY COUNT(DISTINCT v.id_producao) DESC, v.titulo_lattes, v.ano_lattes
            LIMIT %s""", (top,))
    return [Grupo(row[0], int(row[1]), row[2], row[3]) for row in rows]


def fetch_rows(connection, query: str, parameters: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
    with cursor(connection) as cur:
        cur.execute(query, parameters)
        return cur.fetchall()


def recuperar_artigos_lattes(connection, group: Grupo) -> list[dict[str, Any]]:
    rows = fetch_rows(connection, f"""SELECT id_artigo_lattes, lattes, titulo
        FROM {T_LATTES} WHERE titulo_normalizado_v2 = %s AND ano_normalizado = %s
        ORDER BY id_artigo_lattes""", (group.titulo, group.ano))
    return [dict(id_artigo_lattes=r[0], lattes=r[1], titulo=r[2]) for r in rows]


def recuperar_candidatos_sucupira(connection, group: Grupo) -> list[dict[str, Any]]:
    rows = fetch_rows(connection, f"""SELECT id, id_producao, ano_sucupira, diferenca_ano,
        principal, etapa, regra, nota
        FROM {T_VALIDACAO} WHERE titulo_lattes = %s AND ano_lattes = %s
        ORDER BY principal DESC, id_producao""", (group.titulo, group.ano))
    result = []
    for row in rows:
        try:
            production_id = parse_production_id(row[1])
        except ValueError as error:
            LOGGER.warning("%s; grupo=%r/%s", error, group.titulo, group.ano)
            continue
        result.append(dict(id_par_validacao=row[0], id_producao=production_id, ano_sucupira=row[2], diferenca_ano=row[3], principal=row[4], etapa=row[5], regra=row[6], nota=row[7]))
    return result


def recuperar_autores_lattes(connection, article_ids: Sequence[int], batch_size: int = 5000) -> dict[int, list[dict[str, Any]]]:
    result: dict[int, list[dict[str, Any]]] = defaultdict(list)
    if not article_ids:
        return result
    for start in range(0, len(article_ids), batch_size):
        rows = fetch_rows(connection, f"""SELECT id, id_artigo, nome_coautor, nome_citacao, ordem_autoria
            FROM {T_AUTORES_LATTES} WHERE id_artigo = ANY(%s) ORDER BY id_artigo, ordem_autoria NULLS LAST, id""", (list(article_ids[start:start + batch_size]),))
        for row in rows:
            result[int(row[1])].append(dict(id=row[0], nome_coautor=row[2], nome_citacao=row[3], ordem_autoria=row[4]))
    return result


def recuperar_autores_sucupira(connection, production_ids: Sequence[int], batch_size: int = 5000) -> dict[int, list[dict[str, Any]]]:
    result: dict[int, list[dict[str, Any]]] = defaultdict(list)
    if not production_ids:
        return result
    for start in range(0, len(production_ids), batch_size):
        rows = fetch_rows(connection, f"""SELECT id_producao, id_pessoa, nome_autor, ordem_autoria
            FROM {T_AUTORES_SUCUPIRA} WHERE id_producao = ANY(%s) ORDER BY id_producao, ordem_autoria NULLS LAST, id_pessoa""", (list(production_ids[start:start + batch_size]),))
        for row in rows:
            result[int(row[0])].append(dict(id_pessoa=row[1], nome_autor=row[2], ordem_autoria=row[3]))
    return result


def preparar_lattes_stats(rows: Sequence[Mapping[str, Any]]) -> AutorStats:
    stats = AutorStats(raw_count=len(rows))
    names: list[str] = []
    for row in rows:
        full = normalizar_nome(row.get("nome_coautor"))
        citation = normalizar_nome(row.get("nome_citacao"))
        if full:
            names.append(full)
        elif citation:
            stats.citation_only_count += 1
            stats.missing_count += 1
        else:
            stats.missing_count += 1
    stats.valid_count = len(names)
    stats.names = set(names)
    stats.distinct_count = len(stats.names)
    stats.duplicate_count = stats.valid_count - stats.distinct_count
    return stats


def preparar_sucupira_stats(rows: Sequence[Mapping[str, Any]]) -> tuple[AutorStats, int, int]:
    stats = AutorStats(raw_count=len(rows))
    names: list[str] = []
    person_names: dict[int, set[str]] = defaultdict(set)
    name_people: dict[str, set[int]] = defaultdict(set)
    for row in rows:
        name = normalizar_nome(row.get("nome_autor"))
        if not name:
            stats.missing_count += 1
            continue
        names.append(name)
        if row.get("id_pessoa") is not None:
            person_names[int(row["id_pessoa"])].add(name)
            name_people[name].add(int(row["id_pessoa"]))
    stats.valid_count = len(names)
    stats.names = set(names)
    stats.distinct_count = len(stats.names)
    stats.duplicate_count = stats.valid_count - stats.distinct_count
    return stats, sum(len(names) > 1 for names in person_names.values()), sum(len(people) > 1 for people in name_people.values())


def metric_row(a: set[str], b: set[str]) -> Metrics:
    return calcular_metricas_autoria(a, b)


def json_array(values: Iterable[str]) -> str:
    return json.dumps(list(values), ensure_ascii=False)


def output_directory(requested: str | None) -> Path:
    base = Path(requested) if requested else Path("resultados/validacao_autoria") / datetime.now().strftime("%Y%m%d_%H%M%S")
    candidate = base
    index = 1
    while candidate.exists():
        candidate = Path(f"{base}_{index:02d}")
        index += 1
    candidate.mkdir(parents=True, exist_ok=False)
    return candidate


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Valida matches Lattes--Sucupira por autoria, somente leitura.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--titulo")
    mode.add_argument("--top-ambiguous", type=int)
    parser.add_argument("--ano", type=int, help="obrigatório com --titulo")
    parser.add_argument("--output-dir")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--batch-size", type=int, default=5000)
    parser.add_argument("--max-comparisons", type=int, default=DEFAULT_MAX_COMPARISONS)
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)
    if args.titulo is not None and args.ano is None:
        parser.error("--ano é obrigatório com --titulo")
    if args.titulo is None and args.ano is not None:
        parser.error("--ano só pode ser usado com --titulo")
    if args.top_ambiguous is not None and args.top_ambiguous < 1:
        parser.error("--top-ambiguous deve ser positivo")
    if args.batch_size < 1 or args.max_comparisons < 1:
        parser.error("--batch-size e --max-comparisons devem ser positivos")
    return args


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(levelname)s: %(message)s")
    started = time.perf_counter()
    lattes = sucupira = None
    try:
        LOGGER.info("Conectando aos bancos em sessões somente leitura...")
        lattes, sucupira = conectar_bancos()
        groups = selecionar_grupos(lattes, args.titulo, args.ano, args.top_ambiguous)
        if not groups:
            raise RuntimeError("Nenhum grupo MATCH encontrado para a seleção informada.")
        estimates = []
        for group in groups:
            articles = recuperar_artigos_lattes(lattes, group)
            candidates = recuperar_candidatos_sucupira(lattes, group)
            estimates.append((group, len(articles), len(candidates), len(articles) * len(candidates)))
        total_expected = sum(item[3] for item in estimates)
        print(f"\n=== VALIDAÇÃO DE CORRESPONDÊNCIAS POR AUTORIA ===\n\nGrupos selecionados: {len(groups)}\nComparações estimadas: {total_expected:,}")
        if total_expected > args.max_comparisons:
            raise RuntimeError(f"carga estimada ({total_expected:,}) excede --max-comparisons ({args.max_comparisons:,}); nada foi processado")
        if args.dry_run:
            for group, n_articles, n_candidates, comparisons in estimates:
                print(f"  {group.titulo!r}/{group.ano}: {n_articles:,} artigos × {n_candidates:,} produções = {comparisons:,}")
            print("\nDry-run: nenhuma comparação nem arquivo detalhado foi gerado.")
            return 0
        out = output_directory(args.output_dir)
        result = executar_experimento(lattes, sucupira, estimates, out, args.batch_size)
        result["processing_seconds"] = round(time.perf_counter() - started, 3)
        (out / "resumo_experimento.json").write_text(json.dumps(result, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
        imprimir_resumo(result, out)
        return 0
    except (OSError, psycopg2.Error, RuntimeError, ValueError) as error:
        LOGGER.error("Falha na validação: %s", error)
        return 1
    finally:
        for connection in (lattes, sucupira):
            if connection is not None:
                connection.close()


def executar_experimento(lattes, sucupira, estimates, out: Path, batch_size: int) -> dict[str, Any]:
    # Esta função é mantida abaixo da CLI para deixar o fluxo de seleção explícito.
    lattes_csv = out / "autoria_lattes.csv"
    suc_csv = out / "autoria_sucupira.csv"
    pairs_csv = out / "validacao_autoria_pares.csv"
    summary_csv = out / "resumo_validacao_autoria.csv"
    lattes_fields = ["titulo_lattes", "ano_lattes", "id_artigo_lattes", "lattes", "id_registro_autoria", "nome_coautor_original", "nome_citacao_original", "nome_normalizado", "ordem_autoria", "nome_valido", "somente_nome_citacao"]
    suc_fields = ["titulo_lattes", "ano_lattes", "id_producao", "principal_original", "id_pessoa", "nome_autor_original", "nome_normalizado", "ordem_autoria", "nome_valido"]
    pair_fields = ["id_par_validacao", "titulo_lattes", "ano_lattes", "id_artigo_lattes", "id_producao", "ano_sucupira", "diferenca_ano", "principal_original", "etapa", "regra", "nota_matching_titulo", "qtd_registros_autoria_lattes", "qtd_registros_autoria_sucupira", "qtd_autores_lattes", "qtd_autores_sucupira", "qtd_autores_comuns", "autores_comuns", "jaccard_autoria", "dice_autoria", "overlap_autoria", "cobertura_lattes", "cobertura_sucupira", "status_autoria", "ranking_autoria", "melhor_candidato_autoria"]
    summary_fields = ["titulo_lattes", "ano_lattes", "id_artigo_lattes", "lattes", "qtd_registros_autoria_lattes", "qtd_autores_lattes", "qtd_autores_lattes_distintos", "qtd_autores_lattes_duplicados", "qtd_autores_lattes_invalidos", "somente_nome_citacao", "qtd_candidatos", "qtd_candidatos_avaliados", "qtd_candidatos_insuficientes", "qtd_candidatos_comuns_positivos", "id_producao_principal", "status_principal", "dice_principal", "ranking_principal", "melhor_dice", "qtd_empates_melhor_positivo", "ids_melhores_candidatos", "principal_entre_melhores", "secundario_estritamente_melhor", "principal_sem_autoria_e_secundario_positivo", "sem_concordancia_positiva", "sem_candidato_avaliavel"]
    distributions = Counter(); primary_dist = Counter(); secondary_dist = Counter(); summary_rows = []
    warnings: list[str] = []
    stats_total = {"lattes_raw": 0, "lattes_valid": 0, "lattes_distinct": 0, "sucupira_raw": 0, "sucupira_valid": 0, "sucupira_distinct": 0, "sucupira_conflict_person_names": 0, "sucupira_conflict_name_people": 0}
    comparisons = 0; primary_pairs = secondary_pairs = 0; better_secondary = primary_best = tied = no_positive = no_auth = unevaluable_positive_secondary = 0
    with lattes_csv.open("w", newline="", encoding="utf-8") as lf, suc_csv.open("w", newline="", encoding="utf-8") as sf, pairs_csv.open("w", newline="", encoding="utf-8") as pf, summary_csv.open("w", newline="", encoding="utf-8") as rf:
        lw, sw, pw, rw = (csv.DictWriter(f, fieldnames=fields) for f, fields in ((lf, lattes_fields), (sf, suc_fields), (pf, pair_fields), (rf, summary_fields)))
        for writer in (lw, sw, pw, rw): writer.writeheader()
        for group, _, _, _ in estimates:
            articles = recuperar_artigos_lattes(lattes, group); candidates = recuperar_candidatos_sucupira(lattes, group)
            article_ids = [int(a["id_artigo_lattes"]) for a in articles]
            production_ids = [c["id_producao"] for c in candidates]
            if group.qtd_lattes_esperada is not None and len(articles) != group.qtd_lattes_esperada:
                warnings.append(f"{group.titulo}/{group.ano}: artigos Lattes recuperados={len(articles)}, esperado={group.qtd_lattes_esperada}")
            if group.qtd_sucupira_esperada is not None and len(candidates) != group.qtd_sucupira_esperada:
                warnings.append(f"{group.titulo}/{group.ano}: produções Sucupira recuperadas={len(candidates)}, esperado={group.qtd_sucupira_esperada}")
            l_auth = recuperar_autores_lattes(lattes, article_ids, batch_size); s_auth = recuperar_autores_sucupira(sucupira, production_ids, batch_size)
            candidate_names: dict[int, set[str]] = {}; candidate_stats: dict[int, AutorStats] = {}
            for candidate in candidates:
                rows = s_auth.get(candidate["id_producao"], []); st, conflict_a, conflict_b = preparar_sucupira_stats(rows); candidate_names[candidate["id_producao"]] = st.names; candidate_stats[candidate["id_producao"]] = st
                stats_total["sucupira_raw"] += st.raw_count; stats_total["sucupira_valid"] += st.valid_count; stats_total["sucupira_distinct"] += st.distinct_count; stats_total["sucupira_conflict_person_names"] += conflict_a; stats_total["sucupira_conflict_name_people"] += conflict_b
                for row in rows:
                    name = normalizar_nome(row.get("nome_autor")); sw.writerow({"titulo_lattes": group.titulo, "ano_lattes": group.ano, "id_producao": candidate["id_producao"], "principal_original": candidate["principal"], "id_pessoa": row.get("id_pessoa"), "nome_autor_original": row.get("nome_autor"), "nome_normalizado": name, "ordem_autoria": row.get("ordem_autoria"), "nome_valido": bool(name)})
                if not rows: sw.writerow({"titulo_lattes": group.titulo, "ano_lattes": group.ano, "id_producao": candidate["id_producao"], "principal_original": candidate["principal"], "nome_valido": False})
            for article in articles:
                aid = int(article["id_artigo_lattes"]); rows = l_auth.get(aid, []); st = preparar_lattes_stats(rows); stats_total["lattes_raw"] += st.raw_count; stats_total["lattes_valid"] += st.valid_count; stats_total["lattes_distinct"] += st.distinct_count
                for row in rows or [dict(id=None, nome_coautor=None, nome_citacao=None, ordem_autoria=None)]:
                    full = normalizar_nome(row.get("nome_coautor")); citation = normalizar_nome(row.get("nome_citacao")); lw.writerow({"titulo_lattes": group.titulo, "ano_lattes": group.ano, "id_artigo_lattes": aid, "lattes": article.get("lattes"), "id_registro_autoria": row.get("id"), "nome_coautor_original": row.get("nome_coautor"), "nome_citacao_original": row.get("nome_citacao"), "nome_normalizado": full, "ordem_autoria": row.get("ordem_autoria"), "nome_valido": bool(full), "somente_nome_citacao": bool(not full and citation)})
                results = []
                for candidate in candidates:
                    metrics = metric_row(st.names, candidate_names[candidate["id_producao"]])
                    cr = CandidateResult(candidate["id_producao"], candidate, metrics, dice_exact=dice_fraction(st.names, candidate_names[candidate["id_producao"]]))
                    results.append(cr)
                comparable, best, best_ids = _rank_candidates(results); by_id = {c.production_id: c for c in results}; primary = next((c for c in results if c.original["principal"]), None); secondary_strictly_better, unevaluable_primary_positive_secondary = avaliar_indicadores_secundarios(primary, results); primary_evaluable = bool(primary and primary.dice_exact is not None)
                if primary and primary.metrics.status: primary_dist[primary.metrics.status] += 1
                for c in results:
                    distributions[c.metrics.status] += 1
                    if c.original["principal"]:
                        primary_pairs += 1
                    else:
                        secondary_pairs += 1
                        secondary_dist[c.metrics.status] += 1
                    comparisons += 1
                if primary and best is not None and primary.production_id in best_ids: primary_best += 1
                if best_ids and len(best_ids) > 1: tied += 1
                if not best_ids: no_positive += 1
                if not comparable: no_auth += 1
                if secondary_strictly_better: better_secondary += 1
                if unevaluable_primary_positive_secondary: unevaluable_positive_secondary += 1
                for c in results:
                    m = c.metrics; pw.writerow({"id_par_validacao": c.original["id_par_validacao"], "titulo_lattes": group.titulo, "ano_lattes": group.ano, "id_artigo_lattes": aid, "id_producao": c.production_id, "ano_sucupira": c.original["ano_sucupira"], "diferenca_ano": c.original["diferenca_ano"], "principal_original": c.original["principal"], "etapa": c.original["etapa"], "regra": c.original["regra"], "nota_matching_titulo": c.original["nota"], "qtd_registros_autoria_lattes": st.raw_count, "qtd_registros_autoria_sucupira": candidate_stats[c.production_id].raw_count, "qtd_autores_lattes": st.distinct_count, "qtd_autores_sucupira": candidate_stats[c.production_id].distinct_count, "qtd_autores_comuns": m.common, "autores_comuns": json_array(m.intersection), "jaccard_autoria": m.jaccard, "dice_autoria": m.dice, "overlap_autoria": m.overlap, "cobertura_lattes": m.coverage_lattes, "cobertura_sucupira": m.coverage_sucupira, "status_autoria": m.status, "ranking_autoria": c.ranking, "melhor_candidato_autoria": c.production_id in best_ids})
                primary_result = primary
                summary_rows.append({"titulo_lattes": group.titulo, "ano_lattes": group.ano, "id_artigo_lattes": aid, "lattes": article.get("lattes"), "qtd_registros_autoria_lattes": st.raw_count, "qtd_autores_lattes": st.valid_count, "qtd_autores_lattes_distintos": st.distinct_count, "qtd_autores_lattes_duplicados": st.duplicate_count, "qtd_autores_lattes_invalidos": st.missing_count, "somente_nome_citacao": st.citation_only_count, "qtd_candidatos": len(results), "qtd_candidatos_avaliados": len(comparable), "qtd_candidatos_insuficientes": len(results)-len(comparable), "qtd_candidatos_comuns_positivos": sum(c.metrics.common > 0 for c in results), "id_producao_principal": primary.production_id if primary else None, "status_principal": primary.metrics.status if primary else "AUTORIA_INSUFICIENTE", "dice_principal": primary.metrics.dice if primary else None, "ranking_principal": primary.ranking if primary else None, "melhor_dice": float(best) if best is not None else None, "qtd_empates_melhor_positivo": len(best_ids), "ids_melhores_candidatos": json_array(map(str, best_ids)), "principal_entre_melhores": bool(primary and primary.production_id in best_ids), "secundario_estritamente_melhor": secondary_strictly_better, "principal_sem_autoria_e_secundario_positivo": unevaluable_primary_positive_secondary, "sem_concordancia_positiva": not bool(best_ids), "sem_candidato_avaliavel": not bool(comparable)})
        for row in summary_rows: rw.writerow(row)
    return {"execution_timestamp": datetime.now(timezone.utc).isoformat(), "methodology_version": METHODOLOGY_VERSION, "selected_groups": [{"titulo_lattes": g.titulo, "ano_lattes": g.ano, "qtd_ids_lattes_esperada": g.qtd_lattes_esperada, "qtd_ids_sucupira_esperada": g.qtd_sucupira_esperada, "qtd_artigos": a, "qtd_producoes": c, "comparisons_expected": n} for g, a, c, n in estimates], "comparisons_expected": sum(x[3] for x in estimates), "comparisons_actual": comparisons, "primary_comparisons": primary_pairs, "secondary_comparisons": secondary_pairs, "authorship_statistics": stats_total, "classification_distribution_pairs": distributions, "classification_distribution_primary": primary_dist, "classification_distribution_secondary": secondary_dist, "articles_primary_among_best": primary_best, "articles_secondary_strictly_better": better_secondary, "articles_unevaluable_primary_positive_secondary": unevaluable_positive_secondary, "articles_tied_best": tied, "articles_without_positive_agreement": no_positive, "articles_without_sufficient_authorship": no_auth, "warnings": warnings, "output_files": {p.name: str(p) for p in out.iterdir()}}


def imprimir_resumo(result: Mapping[str, Any], out: Path) -> None:
    print(f"\n=== Recuperação dos registros ===\nComparações esperadas: {result['comparisons_expected']:,}\nComparações realizadas: {result['comparisons_actual']:,}")
    print("\n=== Classificação por autoria ===")
    for key, value in result["classification_distribution_pairs"].items(): print(f"{key}: {value:,}")
    print(f"\n=== Análise dos pares principais ===\nPrincipal entre os melhores candidatos: {result['articles_primary_among_best']:,}\nSecundário com maior concordância: {result['articles_secondary_strictly_better']:,}\nPrincipal sem autoria avaliável e secundário positivo: {result['articles_unevaluable_primary_positive_secondary']:,}\nEmpates entre melhores candidatos: {result['articles_tied_best']:,}\nSem concordância positiva: {result['articles_without_positive_agreement']:,}")
    print(f"\n=== Arquivos gerados ===\n{out}")


if __name__ == "__main__":
    raise SystemExit(main())
