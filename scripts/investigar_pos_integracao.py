"""Investiga pares V1 sem concordância usando metadados e identificadores locais.

O módulo é somente leitura no banco.  Não faz matching por nome, não cria uma
decisão MATCH e preserva cada par recebido no CSV, inclusive quando faltam
registros em uma das bases.
"""
from __future__ import annotations

import argparse
import csv
import json
import logging
import os
import re
import sys
import unicodedata
from collections import Counter, defaultdict
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

LOGGER = logging.getLogger("investigar_pos_integracao")
DEFAULT_INPUT = Path("resultados/investigacao_pos_integracao/editorial_2020")
DEFAULT_OUTPUT = Path("resultados/investigacao_pos_integracao/editorial_2020_metadados")
LATTES_COLUMNS = [
    "id", "lattes", "titulo", "ano", "revista", "doi", "issn",
    "titulo_periodico_ou_revista", "volume", "fasciculo", "serie",
    "pagina_inicial", "pagina_final", "titulo_normalizado_v2",
    "ano_normalizado", "doi_normalizado", "issn_normalizado",
    "periodico_normalizado",
]
DETAIL_LABELS = {
    "Número do DOI": "doi_dedicado", "URL do DOI": "url_doi", "URL": "url",
    "ISSN / Título do periódico": "issn_periodico", "Volume": "volume",
    "Fascículo": "fasciculo", "Série": "serie",
    "Número da página inicial": "pagina_inicial",
    "Número da página final": "pagina_final",
}
PLACEHOLDERS = {"", "-", "--", "n/a", "na", "não informado", "null", "none"}
DOI_RE = re.compile(r"(?i)(?:https?://(?:dx\.)?doi\.org/|doi\s*:\s*)?(10\.\d{4,9}/[-._;()/:a-z0-9]+)")
ISSN_RE = re.compile(r"(?<!\d)(\d{4})[- ]?(\d{3}[0-9Xx])(?!\d)")


def text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def is_missing(value: Any) -> bool:
    return text(value).casefold() in PLACEHOLDERS


def normalize_lattes(value: Any) -> str:
    """Preserva zeros e remove somente espaços."""
    value_text = text(value)
    return re.sub(r"\s+", "", value_text)


def validate_lattes(value: Any) -> str:
    normalized = normalize_lattes(value)
    if is_missing(normalized):
        return "AUSENTE"
    return "VALIDO" if re.fullmatch(r"[0-9]{16}", normalized) and len(set(normalized)) > 1 else "MALFORMADO"


def normalize_orcid(value: Any) -> str:
    value_text = text(value)
    candidate = value_text
    if re.match(r"(?i)^https?://orcid\.org/", candidate):
        candidate = re.sub(r"(?i)^https?://orcid\.org/", "", candidate).removesuffix("/")
    else:
        candidate = re.sub(r"(?i)^orcid\s*:\s*", "", candidate)
    match = re.fullmatch(r"(?i)([0-9]{4}-[0-9]{4}-[0-9]{4}-[0-9]{3}[0-9x]|[0-9]{15}[0-9x])", candidate)
    # Um valor inválido permanece visível; não é convertido em vazio ou ID válido.
    return match.group(1).replace("-", "").upper() if match else value_text


def validate_orcid(value: Any) -> str:
    normalized = normalize_orcid(value)
    if is_missing(value):
        return "AUSENTE"
    if not re.fullmatch(r"[0-9]{15}[0-9X]", normalized):
        return "MALFORMADO"
    total = 0
    for digit in normalized[:15]:
        total = (total + int(digit)) * 2
    check = (12 - total % 11) % 11
    expected = "X" if check == 10 else str(check)
    return "VALIDO" if normalized[-1].upper() == expected else "MALFORMADO"


def normalize_doi(value: Any) -> str:
    if is_missing(value):
        return ""
    value_text = text(value)
    match = DOI_RE.search(value_text)
    if not match:
        return ""
    return match.group(1).rstrip(".,;)]}>").casefold()


def occurrences(value: Any) -> list[Any]:
    return value if isinstance(value, list) else [value]


def extract_dois(fields: Mapping[str, Any]) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    for source, value in fields.items():
        for index, raw in enumerate(occurrences(value), 1):
            if is_missing(raw):
                continue
            seen = set()
            for match in DOI_RE.finditer(text(raw)):
                doi = match.group(1).rstrip(".,;)]}>").casefold()
                if doi and doi not in seen:
                    seen.add(doi)
                    found.append({"doi": doi, "source": source, "occurrence": index, "original": raw})
    return found


def doi_fields(fields: Mapping[str, Any], primary: str) -> dict[str, Any]:
    sources = extract_dois(fields)
    dois = sorted({item["doi"] for item in sources})
    primary_dois = {item["doi"] for item in sources if item["source"] == primary}
    statuses = []
    for source, value in fields.items():
        for index, raw in enumerate(occurrences(value), 1):
            status = "AUSENTE" if is_missing(raw) else "VALIDO" if normalize_doi(raw) else "MALFORMADO"
            # URL genérica sem indicação de DOI não é um DOI malformado.
            if source == "url" and status == "MALFORMADO" and not re.search(r"(?i)doi|10\.", text(raw)):
                status = "SEM_DOI"
            statuses.append({"source": source, "occurrence": index, "original": raw, "status": status})
    invalid = any(item["status"] == "MALFORMADO" for item in statuses)
    return {"doi_candidatos_normalizados": "|".join(dois), "doi_proveniencia": sources,
            "doi_fontes": "|".join(f"{x['source']}[{x['occurrence']}]={x['doi']}" for x in sources),
            "doi_campos_status": statuses, "doi_valor_invalido": invalid,
            "doi_status": "CONFLITANTE" if len(dois) > 1 else "VALIDO" if dois else "MALFORMADO" if invalid else "AUSENTE",
            "doi_conflitante": len(dois) > 1,
            "doi_recuperado_alternativo": bool(set(dois) - primary_dois),
            "doi_recuperado_sem_primario": bool(dois and not primary_dois)}


def normalize_issn(value: Any) -> str:
    if is_missing(value):
        return ""
    match = ISSN_RE.search(text(value))
    return f"{match.group(1)}-{match.group(2).upper()}" if match else ""


def normalize_title(value: Any) -> str:
    if is_missing(value):
        return ""
    result = unicodedata.normalize("NFKD", text(value))
    result = "".join(c for c in result if not unicodedata.combining(c)).casefold()
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", result)).strip()


def split_issn_periodico(value: Any) -> tuple[str, str]:
    raw = text(value)
    if is_missing(raw):
        return "", ""
    issn = normalize_issn(raw)
    if not issn:
        malformed = re.fullmatch(r"\(([^)]+)\)\s*(.*)", raw)
        if malformed:
            return malformed.group(1), malformed.group(2)
        prefixed = re.fullmatch(r"(?i)ISSN\s*[:=]?\s*(\S+)\s*(.*)", raw)
        if prefixed:
            return prefixed.group(1), prefixed.group(2).lstrip(" /-:")
        candidate, _, journal = raw.partition(" ")
        if re.match(r"^[0-9]{4}[- ]?", candidate):
            return candidate, journal.lstrip(" /-:")
    title = ISSN_RE.sub("", raw, count=1).strip(" -:()") if issn else raw
    return issn, title.strip()


def normalize_scalar(value: Any, kind: str) -> str:
    if kind == "doi":
        return normalize_doi(value)
    if kind == "issn":
        return normalize_issn(value)
    if kind == "title":
        return normalize_title(value)
    return text(value).casefold() if not is_missing(value) else ""


def compare_field(left: Any, right: Any, kind: str = "scalar") -> str:
    left_missing, right_missing = is_missing(left), is_missing(right)
    left_n, right_n = normalize_scalar(left, kind), normalize_scalar(right, kind)
    if (not left_missing and not left_n) or (not right_missing and not right_n):
        return "INVALIDO"
    if left_missing and right_missing:
        return "AUSENTE_AMBOS"
    if left_missing:
        return "AUSENTE_LATTES"
    if right_missing:
        return "AUSENTE_SUCUPIRA"
    return "IGUAL" if left_n == right_n else "DIFERENTE"


def read_csv(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8-sig") as handle:
        rows = list(csv.DictReader(handle))
    if not rows:
        raise ValueError(f"CSV vazio: {path}")
    return rows


def parse_int(value: Any, field: str) -> int:
    value_text = text(value)
    if re.fullmatch(r"[+-]?\d+", value_text):
        return int(value_text)
    if re.fullmatch(r"[+-]?\d+\.0+", value_text):
        return int(value_text.split(".", 1)[0])
    raise ValueError(f"{field} inválido: {value!r}")


def load_inputs(directory: Path) -> dict[str, list[dict[str, str]]]:
    names = ("artigos_sem_concordancia", "autores_lattes_sem_concordancia",
             "pares_sem_concordancia", "autores_sucupira_candidatos")
    data = {name: read_csv(directory / f"{name}.csv") for name in names}
    articles, pairs = data["artigos_sem_concordancia"], data["pares_sem_concordancia"]
    article_ids = {str(parse_int(row["id_artigo_lattes"], "id_artigo_lattes")) for row in articles}
    production_ids = {parse_int(row["id_producao"], "id_producao") for row in data["autores_sucupira_candidatos"]}
    pair_keys: set[tuple[str, int]] = set()
    for row in pairs:
        key = (str(parse_int(row["id_artigo_lattes"], "id_artigo_lattes")), parse_int(row["id_producao"], "id_producao"))
        if key in pair_keys:
            raise ValueError(f"par duplicado: {key}")
        pair_keys.add(key)
        if key[0] not in article_ids:
            raise ValueError(f"par referencia artigo ausente: {key[0]}")
        if key[1] not in production_ids:
            raise ValueError(f"par referencia produção ausente: {key[1]}")
    lattes_ids = {str(parse_int(row["id_artigo_lattes"], "id_artigo_lattes")) for row in data["autores_lattes_sem_concordancia"]}
    if not lattes_ids <= article_ids:
        raise ValueError("autores Lattes referenciam artigos ausentes")
    return data


def connect(prefix: str, application_name: str):
    import psycopg2
    values = {"host": os.getenv(f"{prefix}_HOST"), "port": os.getenv(f"{prefix}_PORT"),
              "dbname": os.getenv(f"{prefix}_DATABASE"), "user": os.getenv(f"{prefix}_USER"),
              "password": os.getenv(f"{prefix}_PASSWORD")}
    missing = [f"{prefix}_{key.upper()}" for key, val in values.items() if not val]
    if missing:
        raise RuntimeError("Variáveis ausentes: " + ", ".join(missing))
    return psycopg2.connect(**values, application_name=application_name,
                            options="-c default_transaction_read_only=on")


def rows_as_dict(cursor) -> list[dict[str, Any]]:
    columns = [desc[0] for desc in cursor.description]
    return [dict(zip(columns, row)) for row in cursor.fetchall()]


def fetch_batches(connection, query: str, values: Sequence[Any], batch_size: int = 1000) -> list[dict[str, Any]]:
    # A consulta é executada em lotes para manter o conjunto de parâmetros auditável.
    result: list[dict[str, Any]] = []
    for start in range(0, len(values), batch_size):
        with connection.cursor() as cursor:
            cursor.execute(query, (list(values[start:start + batch_size]),))
            result.extend(rows_as_dict(cursor))
    return result


def fetch_database(data: Mapping[str, list[dict[str, str]]]) -> dict[str, list[dict[str, Any]]]:
    from dotenv import load_dotenv
    load_dotenv()
    article_ids = [parse_int(row["id_artigo_lattes"], "id_artigo_lattes") for row in data["artigos_sem_concordancia"]]
    curriculum_ids = sorted({normalize_lattes(row["lattes"]) for row in data["artigos_sem_concordancia"]})
    production_ids = sorted({parse_int(row["id_producao"], "id_producao") for row in data["pares_sem_concordancia"]})
    lattes_conn = connect("POSTGRES", "investigar_pos_integracao_lattes")
    suc_conn = connect("POSTGRES_SUCUPIRA", "investigar_pos_integracao_sucupira")
    try:
        lattes = fetch_batches(lattes_conn, "SELECT " + ", ".join(LATTES_COLUMNS) +
            " FROM public.artigos_lattes_limpos WHERE id=ANY(%s)", article_ids)
        owners = fetch_batches(lattes_conn, "SELECT lattes, dados FROM public.curriculos_completos WHERE lattes=ANY(%s)", curriculum_ids)
        productions = fetch_batches(suc_conn, "SELECT id, ano, dados FROM public.producoes_completas WHERE id=ANY(%s)", production_ids)
        authors = fetch_batches(suc_conn, """SELECT ap.id_producao, ap.id_pessoa, ap.nome_autor, ap.ordem_autoria,
            pa.nome_pessoa, pa.lattes AS perfil_lattes, pa.orcid, pa.researcherid, pa.scopus
            FROM public.autores_producao ap LEFT JOIN public.perfis_autores pa ON pa.id_pessoa=ap.id_pessoa
            WHERE ap.id_producao=ANY(%s) ORDER BY ap.id_producao, ap.ordem_autoria NULLS LAST, ap.id_pessoa NULLS LAST""", production_ids)
        # As contagens de ambiguidade abrangem todos os perfis, não só o recorte.
        lattes_values = sorted({normalize_lattes(row.get("perfil_lattes")) for row in authors if validate_lattes(row.get("perfil_lattes")) == "VALIDO"})
        lattes_expr = "regexp_replace(lattes, '[[:space:]]', '', 'g')"
        ambiguity = fetch_batches(suc_conn, f"SELECT {lattes_expr} AS perfil_lattes, COUNT(DISTINCT id_pessoa) AS qtd_pessoas FROM public.perfis_autores WHERE {lattes_expr}=ANY(%s) GROUP BY {lattes_expr}", lattes_values) if lattes_values else []
        orcid_values = sorted({normalize_orcid(row.get("orcid")) for row in authors if validate_orcid(row.get("orcid")) == "VALIDO"})
        # O filtro aceita somente as mesmas formas reconhecidas pelo normalizador Python.
        orcid_body = r"([0-9]{4}-[0-9]{4}-[0-9]{4}-[0-9]{3}[0-9x]|[0-9]{15}[0-9x])"
        orcid_pattern = rf"^(https?://orcid[.]org/{orcid_body}/?|(orcid[[:space:]]*:[[:space:]]*)?{orcid_body})$"
        orcid_expr = "upper(replace(regexp_replace(regexp_replace(btrim(orcid), '^(https?://orcid[.]org/|orcid[[:space:]]*:[[:space:]]*)', '', 'i'), '/$', ''), '-', ''))"
        orcid_ambiguity = fetch_batches(suc_conn, f"SELECT {orcid_expr} AS orcid, COUNT(DISTINCT id_pessoa) AS qtd_pessoas FROM public.perfis_autores WHERE btrim(orcid) ~* '{orcid_pattern}' AND {orcid_expr}=ANY(%s) GROUP BY {orcid_expr}", orcid_values) if orcid_values else []
        return {"lattes": lattes, "owners": owners, "productions": productions, "authors": authors,
                "ambiguity": ambiguity, "orcid_ambiguity": orcid_ambiguity}
    finally:
        lattes_conn.close()
        suc_conn.close()


def owner_fields(row: Mapping[str, Any]) -> dict[str, Any]:
    dados = row.get("dados") if isinstance(row.get("dados"), dict) else {}
    gerais = dados.get("DADOS-GERAIS") if isinstance(dados.get("DADOS-GERAIS"), dict) else {}
    orcid = gerais.get("@ORCID-ID")
    return {"lattes": normalize_lattes(row.get("lattes")), "orcid_original": orcid,
            "orcid_normalizado": normalize_orcid(orcid), "orcid_status": validate_orcid(orcid),
            "nome_completo": gerais.get("@NOME-COMPLETO"),
            "nome_citacoes": gerais.get("@NOME-EM-CITACOES-BIBLIOGRAFICAS"),
            "estrutura_dados": "OK" if isinstance(row.get("dados"), dict) and isinstance(dados.get("DADOS-GERAIS"), dict) else "INESPERADA"}


def detail_fields(dados: Any) -> tuple[dict[str, Any], list[str]]:
    if not isinstance(dados, dict):
        return {}, ["dados_nao_objeto"]
    detail = dados.get("detalhamento")
    if not isinstance(detail, list):
        return {}, ["detalhamento_nao_array"]
    output: dict[str, Any] = {}
    warnings: list[str] = []
    values: defaultdict[str, list[Any]] = defaultdict(list)
    for item in detail:
        if not isinstance(item, dict):
            warnings.append("item_nao_objeto"); continue
        label = item.get("item")
        if not isinstance(label, str) or label not in DETAIL_LABELS:
            continue
        key = DETAIL_LABELS[label]
        values[key].append(item.get("valor"))
    for key, items in values.items():
        output[key] = items if len(items) > 1 else items[0]
        if len(items) > 1:
            warnings.append(f"rotulo_duplicado:{key}")
            if len({json.dumps(v, ensure_ascii=False, sort_keys=True) for v in items}) > 1:
                warnings.append(f"valores_conflitantes:{key}")
    return output, warnings


def publication_year(value: Any) -> tuple[int | None, str]:
    if is_missing(value):
        return None, "AUSENTE"
    raw = text(value)
    try:
        if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", raw):
            return date.fromisoformat(raw).year, "VALIDO"
        if re.fullmatch(r"[0-9]{2}/[0-9]{2}/[0-9]{4}", raw):
            return datetime.strptime(raw, "%d/%m/%Y").year, "VALIDO"
        if re.match(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}[T ]", raw):
            return datetime.fromisoformat(raw).year, "VALIDO"
    except ValueError:
        pass
    return None, "MALFORMADO"


def normalized_values(value: Any, kind: str = "scalar") -> tuple[str, bool]:
    values = sorted({normalize_scalar(v, kind) for v in occurrences(value) if not is_missing(v)})
    values = [v for v in values if v]
    # Sem escolha arbitrária do primeiro valor quando há conflito.
    return (values[0] if len(values) == 1 else ""), len(values) > 1


def issn_fields(values: Any) -> dict[str, Any]:
    raw_values = [v for v in occurrences(values) if not is_missing(v)]
    normalized, conflict = normalized_values(raw_values, "issn")
    invalid = any(not normalize_issn(v) for v in raw_values)
    return {"issn_normalizado": normalized, "issn_conflitante": conflict,
            "issn_valor_invalido": invalid,
            "issn_status": "CONFLITANTE" if conflict else "MALFORMADO" if invalid else "VALIDO" if normalized else "AUSENTE"}


def lattes_record(row: Mapping[str, Any]) -> dict[str, Any]:
    if "doi_proveniencia" in row:
        return dict(row)
    return {**row, "dados_original": dict(row),
            **doi_fields({key: row.get(key) for key in ("doi_normalizado", "doi")}, "doi_normalizado"),
            **issn_fields([row.get("issn_normalizado"), row.get("issn")])}


def production_record(row: Mapping[str, Any]) -> dict[str, Any]:
    dados = row.get("dados") if isinstance(row.get("dados"), dict) else {}
    detail, warnings = detail_fields(row.get("dados"))
    issn_journals = [split_issn_periodico(v) for v in occurrences(detail.get("issn_periodico"))]
    issns, journals = [v[0] for v in issn_journals], [v[1] for v in issn_journals]
    journal, journal_conflict = normalized_values(journals, "title")
    year, date_status = publication_year(dados.get("dataPublicacao"))
    json_id = dados.get("idProducao")
    if is_missing(json_id):
        id_consistency = "AUSENTE"
    else:
        try:
            id_consistency = "IGUAL" if parse_int(json_id, "idProducao") == parse_int(row.get("id"), "id") else "DIFERENTE"
        except ValueError:
            id_consistency = "INVALIDO"
    record = {"id": row.get("id"), "ano_relacional": row.get("ano"), "id_producao_json": json_id,
            "id_producao_consistencia": id_consistency,
            "nome_producao": dados.get("nomeProducao"), "ano_base": dados.get("anoBase"),
            "data_publicacao": dados.get("dataPublicacao"), "ano_publicacao": year, "data_publicacao_status": date_status,
            "dados_original": row.get("dados"),
            "detalhamento_proveniencia": [
                {"indice": index, "rotulo": item.get("item"), "valor": item.get("valor")}
                for index, item in enumerate(dados.get("detalhamento", [])) if isinstance(item, dict)
            ] if isinstance(dados.get("detalhamento"), list) else [],
            "estrutura_dados": "OK" if isinstance(row.get("dados"), dict) else "INESPERADA",
            "detalhamento_alertas": ";".join(warnings), **{f"original_{k}": v for k, v in detail.items()},
            "issn_original_extraido": issns[0] if len(issns) == 1 else issns, **issn_fields(issns),
            "periodico_original_extraido": journals[0] if len(journals) == 1 else journals,
            "periodico_normalizado": journal, "periodico_conflitante": journal_conflict,
            **doi_fields({key: detail.get(key) for key in ("doi_dedicado", "url_doi", "url")}, "doi_dedicado")}
    for key in ("volume", "fasciculo", "serie", "pagina_inicial", "pagina_final"):
        normalized, conflict = normalized_values(detail.get(key))
        suffix = "normalizada" if key.startswith("pagina_") else "normalizado"
        record[f"{key}_{suffix}"] = normalized
        record[f"{key}_conflitante"] = conflict
    return record


def pair_evidence(pairs: Iterable[Mapping[str, Any]], lattes: Mapping[str, Mapping[str, Any]], suc: Mapping[int, Mapping[str, Any]],
                  authors: Mapping[int, Sequence[Mapping[str, Any]]], owners: Mapping[str, Mapping[str, Any]]) -> list[dict[str, Any]]:
    result = []
    # Normaliza cada artigo uma única vez, independentemente do número de candidatos.
    prepared_lattes = {key: lattes_record(row) for key, row in lattes.items()}
    for pair in pairs:
        aid, pid = str(parse_int(pair["id_artigo_lattes"], "id_artigo_lattes")), parse_int(pair["id_producao"], "id_producao")
        left, right = prepared_lattes.get(aid), suc.get(pid)
        owner = owners.get(normalize_lattes(left.get("lattes"))) if left else None
        author_rows = authors.get(pid, [])
        lattes_id = normalize_lattes(left.get("lattes")) if left else ""
        owner_lattes_valid = bool(lattes_id and validate_lattes(lattes_id) == "VALIDO")
        owner_orcid = owner.get("orcid_normalizado", "") if owner and owner.get("orcid_status") == "VALIDO" else ""
        shared_lattes = shared_orcid = shared_both = False
        unique_lattes = unique_orcid = reliable_identity = False
        conflict_lattes = conflict_orcid = False
        shared_lattes_rows = 0
        for author in author_rows:
            author_lattes = normalize_lattes(author.get("perfil_lattes"))
            author_orcid = normalize_orcid(author.get("orcid"))
            lattes_valid = validate_lattes(author_lattes) == "VALIDO"
            orcid_valid = validate_orcid(author.get("orcid")) == "VALIDO"
            same_lattes = bool(owner_lattes_valid and lattes_valid and lattes_id == author_lattes)
            same_orcid = bool(owner_orcid and orcid_valid and owner_orcid == author_orcid)
            shared_lattes |= same_lattes
            shared_orcid |= same_orcid
            shared_both |= same_lattes and same_orcid
            shared_lattes_rows += same_lattes
            unique_l = same_lattes and not author.get("lattes_ambiguo_universo", False)
            unique_o = same_orcid and not author.get("orcid_ambiguo_universo", False)
            unique_lattes |= unique_l
            unique_orcid |= unique_o
            # Só há conflito cruzado quando um identificador ancora a mesma pessoa.
            conflict_o = bool(same_lattes and owner_orcid and orcid_valid and not same_orcid)
            conflict_l = bool(same_orcid and owner_lattes_valid and lattes_valid and not same_lattes)
            conflict_lattes |= conflict_l
            conflict_orcid |= conflict_o
            reliable_identity |= bool((unique_l or unique_o) and not (conflict_l or conflict_o))
        doi_left = set((left or {}).get("doi_candidatos_normalizados", "").split("|")) - {""}
        doi_right = set((right or {}).get("doi_candidatos_normalizados", "").split("|")) - {""}
        doi_conflict = any(row and row.get("doi_conflitante") for row in (left, right))
        doi_invalid = any(row and row.get("doi_status") == "MALFORMADO" for row in (left, right))
        issn_conflict = any(row and row.get("issn_conflitante") for row in (left, right))
        issn_invalid = any(row and row.get("issn_status") == "MALFORMADO" for row in (left, right))
        fields = {
            "doi": "CONFLITANTE" if doi_conflict else "INVALIDO" if doi_invalid else compare_field(next(iter(doi_left), None), next(iter(doi_right), None), "doi"),
            "issn": "CONFLITANTE" if issn_conflict else "INVALIDO" if issn_invalid else compare_field(left.get("issn_normalizado") if left else None, right.get("issn_normalizado") if right else None, "issn"),
            "periodico": "CONFLITANTE" if right and right.get("periodico_conflitante") else compare_field(left.get("periodico_normalizado") if left else None, right.get("periodico_normalizado") if right else None, "title"),
        }
        lattes_year = left.get("ano_normalizado") if left else None
        if is_missing(lattes_year) and left:
            lattes_year = left.get("ano")
        for label, key in (("publicacao", "ano_publicacao"), ("relacional", "ano_relacional"), ("referencia", "ano_base")):
            fields[f"ano_{label}"] = "INVALIDO" if label == "publicacao" and right and right.get("data_publicacao_status") == "MALFORMADO" else compare_field(lattes_year, right.get(key) if right else None)
        fields["ano"] = fields["ano_publicacao"]
        for key, left_key, right_key in (("volume", "volume", "volume_normalizado"), ("fasciculo", "fasciculo", "fasciculo_normalizado"),
                                         ("serie", "serie", "serie_normalizado"), ("pagina_inicial", "pagina_inicial", "pagina_inicial_normalizada"),
                                         ("pagina_final", "pagina_final", "pagina_final_normalizada")):
            fields[key] = "CONFLITANTE" if right and right.get(f"{key}_conflitante") else compare_field(left.get(left_key) if left else None, right.get(right_key) if right else None)
        bibliography = fields["doi"] == "IGUAL"
        journal = fields["issn"] == "IGUAL" and fields["periodico"] == "IGUAL"
        result.append({**pair, "metadado_lattes_encontrado": bool(left), "metadado_sucupira_encontrado": bool(right),
                       **{f"status_{key}": value for key, value in fields.items()},
                       "data_publicacao_status": right.get("data_publicacao_status") if right else "AUSENTE",
                       "doi_conflitante_lattes": bool(left and left.get("doi_conflitante")),
                       "doi_conflitante_sucupira": bool(right and right.get("doi_conflitante")),
                       "lattes_titular_status": validate_lattes(lattes_id),
                       "orcid_titular_status": owner.get("orcid_status") if owner else "AUSENTE",
                       "compartilha_lattes_titular": shared_lattes,
                       "compartilha_orcid_titular": shared_orcid,
                       "compartilha_lattes_e_orcid_titular": shared_both,
                       "compartilha_lattes_titular_nao_ambiguo": unique_lattes,
                       "compartilha_orcid_titular_nao_ambiguo": unique_orcid,
                       "conflito_lattes_titular": conflict_lattes, "conflito_orcid_titular": conflict_orcid,
                       "evidencia_bibliografica_forte": bibliography,
                       "evidencia_identidade_pesquisador": reliable_identity,
                       "evidencia_complementar_periodico": journal,
                       "evidencia_positiva": bibliography or reliable_identity,
                       "escopo_identidade": "TITULAR_CURRICULO_ENTRE_AUTORES_SUCUPIRA",
                       "qtd_autores_sucupira_com_lattes_titular": shared_lattes_rows,
                       "v1_status_autoria": pair.get("status_autoria")})
    return result


def write_csv(path: Path, rows: Sequence[Mapping[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    keys = sorted({key for row in rows for key in row}) if rows else ["sem_registros"]
    with path.open("x", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=keys)
        writer.writeheader()
        for row in rows:
            writer.writerow({key: json.dumps(sorted(value) if isinstance(value, set) else value, ensure_ascii=False) if isinstance(value, (dict, list, set)) else value for key, value in row.items()})


def summarize(pairs: Sequence[Mapping[str, Any]], articles: Sequence[Mapping[str, Any]], db: Mapping[str, Any], output: Path) -> dict[str, Any]:
    # Uma única passagem pelos pares; os contadores por artigo evitam buscas A*P
    # e comparações repetidas de dicionários para determinar evidência positiva.
    grouped: defaultdict[str, Counter[str]] = defaultdict(Counter)
    totals: Counter[str] = Counter()
    production_ids: set[str] = set()
    for row in pairs:
        aid = str(parse_int(row["id_artigo_lattes"], "id_artigo_lattes"))
        production_ids.add(str(parse_int(row["id_producao"], "id_producao")))
        flags = {"doi": row.get("status_doi") == "IGUAL",
                 "issn_periodico": row.get("status_issn") == "IGUAL" and row.get("status_periodico") == "IGUAL",
                 "lattes_titular": bool(row.get("compartilha_lattes_titular")),
                 "orcid_titular": bool(row.get("compartilha_orcid_titular")),
                 "lattes_e_orcid_titular": bool(row.get("compartilha_lattes_e_orcid_titular")),
                 "lattes_titular_nao_ambiguo": bool(row.get("compartilha_lattes_titular_nao_ambiguo")),
                 "orcid_titular_nao_ambiguo": bool(row.get("compartilha_orcid_titular_nao_ambiguo")),
                 "identidade_pesquisador": bool(row.get("evidencia_identidade_pesquisador")),
                 "conflito_lattes": bool(row.get("conflito_lattes_titular")),
                 "conflito_orcid": bool(row.get("conflito_orcid_titular"))}
        flags["evidencia_positiva"] = flags["doi"] or flags["identidade_pesquisador"]
        grouped[aid]["candidatos"] += 1
        for key, positive in flags.items():
            grouped[aid][key] += int(positive)
            totals[key] += int(positive)
    by_article = []
    article_ids = dict.fromkeys(str(parse_int(article["id_artigo_lattes"], "id_artigo_lattes")) for article in articles)
    for aid in article_ids:
        counts = grouped[aid]
        by_article.append({"id_artigo_lattes": aid, "qtd_candidatos": counts["candidatos"],
                           **{f"qtd_com_{key}": counts[key] for key in (
                               "doi", "issn_periodico", "lattes_titular", "orcid_titular", "lattes_e_orcid_titular",
                               "lattes_titular_nao_ambiguo", "orcid_titular_nao_ambiguo", "identidade_pesquisador", "evidencia_positiva")},
                           "qtd_sem_evidencia_positiva": counts["candidatos"] - counts["evidencia_positiva"]})
    write_csv(output / "resumo_por_artigo.csv", by_article)
    author_rows = db.get("authors", [])
    author_identifier_stats = {}
    researcher_identifier_stats = {}
    for field in ("lattes_status", "orcid_status"):
        author_identifier_stats[field] = dict(Counter(row.get(field) for row in author_rows))
        # Uma pessoa pode ter mais de um status em registros distintos; categorias se sobrepõem.
        ids_by_status: defaultdict[str, set[str]] = defaultdict(set)
        for row in author_rows:
            if not is_missing(row.get("id_pessoa")):
                ids_by_status[text(row.get(field))].add(text(row["id_pessoa"]))
        researcher_identifier_stats[field] = {status: len(ids) for status, ids in sorted(ids_by_status.items())}
    owner_identifier_stats = {
        "lattes_status": dict(Counter(validate_lattes(row.get("lattes")) for row in db.get("owners", []))),
        "orcid_status": dict(Counter(row.get("orcid_status") for row in db.get("owners", []))),
    }
    records = {"lattes": [lattes_record(r) for r in db.get("lattes", [])],
               "sucupira": [r if "doi_status" in r else production_record(r) for r in db.get("productions", [])]}
    expected = {"lattes": set(article_ids), "sucupira": production_ids}
    coverage = {}
    for side, rows in records.items():
        found_ids = {str(parse_int(r["id"], "id")) for r in rows}
        found = len(expected[side] & found_ids)
        coverage[side] = {"esperados": len(expected[side]), "encontrados": found,
                          "ausentes": len(expected[side] - found_ids),
                          "percentual": round(100 * found / len(expected[side]), 2) if expected[side] else None,
                          "doi_status": dict(Counter(r["doi_status"] for r in rows)),
                          "issn_status": dict(Counter(r["issn_status"] for r in rows))}
        fields = LATTES_COLUMNS if side == "lattes" else (
            "nome_producao", "ano_publicacao", "ano_relacional", "ano_base", "data_publicacao", "original_doi_dedicado", "original_url_doi", "original_url", "original_issn_periodico",
            "original_volume", "original_fasciculo", "original_serie", "original_pagina_inicial", "original_pagina_final")
        coverage_rows = [r["dados_original"] for r in rows] if side == "lattes" else rows
        coverage[side]["campos_presentes"] = {key: sum(any(not is_missing(v) for v in occurrences(r.get(key))) for r in coverage_rows) for key in fields}
        if side == "sucupira":
            coverage[side]["data_publicacao_status"] = dict(Counter(r["data_publicacao_status"] for r in rows))
    ambiguous = {}
    for kind, db_key, raw_key in (("lattes", "ambiguity", "perfil_lattes"), ("orcid", "orcid_ambiguity", "orcid")):
        normalize = normalize_lattes if kind == "lattes" else normalize_orcid
        ids = {normalize(r.get(raw_key)) for r in db.get(db_key, []) if int(r.get("qtd_pessoas") or 0) > 1}
        flagged = [r for r in author_rows if r.get(f"{kind}_ambiguo_universo")]
        ids.update(normalize(r.get(raw_key)) for r in flagged)
        ambiguous[kind] = {"identificadores_distintos": len(ids), "linhas_autoria": len(flagged),
                           "pesquisadores_distintos": len({text(r["id_pessoa"]) for r in flagged if not is_missing(r.get("id_pessoa"))})}
    evidence = {"matching_doi": totals["doi"], "matching_issn_periodico": totals["issn_periodico"],
                "sharing_owner_lattes": totals["lattes_titular"], "sharing_owner_orcid": totals["orcid_titular"],
                "bibliografica_forte": totals["doi"], "identidade_pesquisador": totals["identidade_pesquisador"],
                "complementar_periodico": totals["issn_periodico"], "qualquer_positiva": totals["evidencia_positiva"],
                "lattes_nao_ambiguo": totals["lattes_titular_nao_ambiguo"], "orcid_nao_ambiguo": totals["orcid_titular_nao_ambiguo"],
                "conflito_lattes": totals["conflito_lattes"], "conflito_orcid": totals["conflito_orcid"]}
    summary = {"pares": len(pairs), "pares_entrada": db.get("pares_entrada", len(pairs)),
               "pares_preservados": len(pairs) == db.get("pares_entrada", len(pairs)),
               "artigos": len(by_article), "evidencias_por_par": evidence,
               "artigos_com_evidencia_doi": sum(x["qtd_com_doi"] > 0 for x in by_article),
               "artigos_com_evidencia_issn_periodico": sum(x["qtd_com_issn_periodico"] > 0 for x in by_article),
               "artigos_com_evidencia_positiva": sum(x["qtd_com_evidencia_positiva"] > 0 for x in by_article),
               "artigos_sem_evidencia_positiva": sum(x["qtd_com_evidencia_positiva"] == 0 for x in by_article),
               "artigos_com_identidade_pesquisador": sum(x["qtd_com_identidade_pesquisador"] > 0 for x in by_article),
               "artigos_compartilham_lattes_valido": sum(x["qtd_com_lattes_titular"] > 0 for x in by_article),
               "artigos_compartilham_orcid_valido": sum(x["qtd_com_orcid_titular"] > 0 for x in by_article),
               "artigos_compartilham_lattes_e_orcid_validos": sum(x["qtd_com_lattes_e_orcid_titular"] > 0 for x in by_article),
               "artigos_compartilham_lattes_nao_ambiguo": sum(x["qtd_com_lattes_titular_nao_ambiguo"] > 0 for x in by_article),
               "artigos_compartilham_orcid_nao_ambiguo": sum(x["qtd_com_orcid_titular_nao_ambiguo"] > 0 for x in by_article),
               "cobertura_metadados": coverage,
               "doi_recuperacao": {side: {"por_campos_alternativos": sum(r["doi_recuperado_alternativo"] for r in rows),
                                          "sem_campo_primario_valido": sum(r["doi_recuperado_sem_primario"] for r in rows)} for side, rows in records.items()},
               "doi_conflitantes": {side: sum(r["doi_conflitante"] for r in rows) for side, rows in records.items()},
               "registros_retrieval": {key: len(value) for key, value in db.items() if isinstance(value, list)},
               "registros_ausentes": {side: values["ausentes"] for side, values in coverage.items()},
               "identificadores_titulares": owner_identifier_stats,
               "identificadores_autores_sucupira": author_identifier_stats,
               "linhas_autoria_sucupira": len(author_rows),
               "pesquisadores_distintos_sucupira": len({text(r["id_pessoa"]) for r in author_rows if not is_missing(r.get("id_pessoa"))}),
               "linhas_autoria_sem_id_pessoa": sum(is_missing(r.get("id_pessoa")) for r in author_rows),
               "identificadores_pesquisadores_distintos": researcher_identifier_stats,
               "identificadores_ambiguos_universo": ambiguous,
               "observacao": "Categorias de evidência se sobrepõem; não somar como matches únicos. ISSN/periódico é evidência complementar, não identidade de publicação. Identificadores do titular não comprovam igualdade de autoria."}
    with (output / "resumo_investigacao.json").open("x", encoding="utf-8") as handle:
        json.dump(summary, handle, ensure_ascii=False, indent=2)
    return summary


def run(input_dir: Path, output_dir: Path, dry_run: bool = False) -> dict[str, Any]:
    data = load_inputs(input_dir)
    workload = {"artigos": len(data["artigos_sem_concordancia"]), "pares": len(data["pares_sem_concordancia"]),
                "autores_lattes": len(data["autores_lattes_sem_concordancia"]), "autores_sucupira": len(data["autores_sucupira_candidatos"]),
                "curriculos": len({normalize_lattes(r["lattes"]) for r in data["artigos_sem_concordancia"]}),
                "producoes": len({parse_int(r["id_producao"], "id_producao") for r in data["pares_sem_concordancia"]})}
    if dry_run:
        LOGGER.info("dry-run: %s", workload)
        return workload
    if output_dir.exists() and any(output_dir.iterdir()):
        raise FileExistsError(f"diretório de saída não vazio: {output_dir}")
    db = fetch_database(data)
    lattes_rows = {str(parse_int(r.get("id"), "id")): lattes_record(r) for r in db["lattes"]}
    suc_rows = {parse_int(r.get("id"), "id"): production_record(r) for r in db["productions"]}
    owner_rows = [owner_fields(row) for row in db["owners"]]
    owners = {row["lattes"]: row for row in owner_rows}
    author_rows = []
    ambiguity = {normalize_lattes(r.get("perfil_lattes")): int(r.get("qtd_pessoas") or 0) for r in db["ambiguity"]}
    orcid_ambiguity = {normalize_orcid(r.get("orcid")): int(r.get("qtd_pessoas") or 0) for r in db.get("orcid_ambiguity", [])}
    authors_by_production: defaultdict[int, list[dict[str, Any]]] = defaultdict(list)
    for row in db["authors"]:
        prepared = {**row, "lattes_normalizado": normalize_lattes(row.get("perfil_lattes")), "lattes_status": validate_lattes(row.get("perfil_lattes")),
                    "orcid_normalizado": normalize_orcid(row.get("orcid")), "orcid_status": validate_orcid(row.get("orcid")),
                    "lattes_ambiguo_universo": ambiguity.get(normalize_lattes(row.get("perfil_lattes")), 0) > 1,
                    "orcid_ambiguo_universo": orcid_ambiguity.get(normalize_orcid(row.get("orcid")), 0) > 1}
        author_rows.append(prepared); authors_by_production[int(row["id_producao"])].append(prepared)
    pairs = pair_evidence(data["pares_sem_concordancia"], lattes_rows, suc_rows, authors_by_production, owners)
    source_pairs = data["pares_sem_concordancia"]
    if len(pairs) != len(source_pairs) or any(
        any(row.get(key) != value for key, value in source.items())
        for source, row in zip(source_pairs, pairs)
    ):
        raise ValueError("os pares ou campos de entrada não foram preservados integralmente")
    output_dir.mkdir(parents=True, exist_ok=True)
    write_csv(output_dir / "metadados_lattes.csv", list(lattes_rows.values()))
    write_csv(output_dir / "metadados_sucupira.csv", list(suc_rows.values()))
    write_csv(output_dir / "identificadores_titulares_lattes.csv", owner_rows)
    write_csv(output_dir / "identificadores_autores_sucupira.csv", author_rows)
    write_csv(output_dir / "evidencias_por_par.csv", pairs)
    return summarize(pairs, data["artigos_sem_concordancia"], {**db, "productions": list(suc_rows.values()),
                     "owners": owner_rows, "authors": author_rows, "pares_entrada": len(source_pairs)}, output_dir)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input-dir", type=Path, default=DEFAULT_INPUT)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--dry-run", action="store_true", help="valida CSVs e informa o workload sem conectar aos bancos")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        result = run(args.input_dir, args.output_dir, args.dry_run)
    except Exception as error:
        LOGGER.error("falha: %s", error)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
