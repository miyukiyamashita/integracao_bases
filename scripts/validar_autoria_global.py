"""Validação global descritiva de autoria V1, sem alterar decisões MATCH.

Manifesto SQLite local, autores em blocos, partes gzip atômicas e retomada
verificada. Nenhuma escrita é feita no PostgreSQL. Veja docs/validar_autoria_global.md.
"""
from __future__ import annotations

import argparse
import fcntl
import gzip
import hashlib
import json
import logging
import math
import os
import sqlite3
import sys
import time
import uuid
from collections import Counter, defaultdict
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timezone
from fractions import Fraction
from functools import lru_cache
from pathlib import Path

import validar_autoria_matches as v1
from investigar_pos_integracao import LATTES_COLUMNS, compare_field, is_missing, lattes_record, production_record

LOGGER = logging.getLogger("validar_autoria_global")
VERSION = "autoria-global-v1.0"
EXPECTED = {"groups": 1511214, "articles": 3449809, "candidate_pairs": 2694391, "comparisons": 8704757}
EXPECTED_STRATA = {"exato/multiple": 6948543, "exato/single": 1357945,
                   "dice/multiple": 227591, "dice/single": 168931,
                   "contencao_total/multiple": 756, "contencao_total/single": 991}
RULES = ("exato", "dice", "contencao_total")
GROUP_SQL = """SELECT titulo_lattes, ano_lattes, qtd_ids_lattes, qtd_ids_sucupira,
    etapa, regra, nota, id_producao_principal, versao_regras
    FROM integracao.matching_titulos WHERE classificacao='MATCH'"""
CANDIDATE_SQL = """SELECT v.titulo_lattes, v.ano_lattes, v.id, v.id_producao,
    v.ano_sucupira, v.diferenca_ano, v.principal, v.etapa, v.regra, v.nota, v.versao_regras
    FROM integracao.validacao_matches v JOIN integracao.matching_titulos t
      USING (titulo_lattes, ano_lattes) WHERE t.classificacao='MATCH'"""
ARTICLE_SQL = """SELECT a.titulo_normalizado_v2, a.ano_normalizado,
    a.id_artigo_lattes, a.lattes, a.titulo
    FROM integracao.camada2_pendentes_lattes a JOIN integracao.matching_titulos t
      ON t.titulo_lattes=a.titulo_normalizado_v2 AND t.ano_lattes=a.ano_normalizado
    WHERE t.classificacao='MATCH'"""


class IntegrityError(RuntimeError):
    pass


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def digest_file(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def atomic_json(path, value):
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        handle.write(canonical(value) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def stream_rows(connection, sql, parameters=(), size=5000):
    """Cursor no servidor: fetchmany limita a memória do cliente."""
    with connection.cursor(name="global_" + uuid.uuid4().hex) as cursor:
        cursor.itersize = size
        cursor.execute(sql, parameters)
        while rows := cursor.fetchmany(size):
            yield from rows


def source_fingerprints(lattes, sucupira, bibliography=False):
    """Checksums de conteúdo independentes da ordem; duas sementes de 64 bits.

    Incluem autores, não só contagens. Mudanças fora do recorte também invalidam
    a retomada, de forma conservadora. A versão PostgreSQL é verificada junto.
    """
    queries = [("groups", lattes, GROUP_SQL), ("candidates", lattes, CANDIDATE_SQL),
               ("articles", lattes, ARTICLE_SQL),
               ("authors_lattes", lattes, "SELECT id,id_artigo,nome_coautor,nome_citacao,ordem_autoria FROM public.autores_artigo_limpos"),
               ("authors_sucupira", sucupira, "SELECT id_producao,id_pessoa,nome_autor,ordem_autoria FROM public.autores_producao"),
               ("source_lattes", lattes, "SELECT id FROM public.artigos_lattes_limpos"),
               ("source_sucupira", sucupira, "SELECT id FROM public.producoes_completas")]
    if bibliography:
        queries += [("metadata_lattes", lattes, "SELECT " + ",".join(LATTES_COLUMNS) + " FROM public.artigos_lattes_limpos"),
                    ("metadata_sucupira", sucupira, "SELECT id,ano,dados FROM public.producoes_completas")]
    result = {}
    for name, connection, query in queries:
        started = time.perf_counter()
        row = v1.fetch_rows(connection, f"""SELECT COUNT(*),
            COALESCE(SUM(hashtextextended(s::text, 0)::numeric),0)::text,
            COALESCE(SUM(hashtextextended(s::text, 1)::numeric),0)::text
            FROM ({query}) s""")[0]
        result[name] = list(row)
        LOGGER.info("assinatura %s: %s registros em %.1fs", name, row[0], time.perf_counter() - started)
    result["database_identity"] = [hashlib.sha256(canonical(v1.fetch_rows(c,
        "SELECT current_database(), inet_server_addr()::text, inet_server_port(), current_setting('server_version_num')")).encode()).hexdigest() for c in (lattes, sucupira)]
    return result


def open_local(path):
    local = sqlite3.connect(path)
    local.row_factory = sqlite3.Row
    local.execute("PRAGMA foreign_keys=ON")
    local.execute("PRAGMA cache_size=-65536")
    local.execute("PRAGMA temp_store=FILE")
    local.create_collation("rational", lambda a, b: (Fraction(a) > Fraction(b)) - (Fraction(a) < Fraction(b)))
    return local


def initialize(local):
    local.executescript("""
        CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE groups(gid INTEGER PRIMARY KEY, title TEXT NOT NULL, year INTEGER NOT NULL,
            expected_a INTEGER, expected_c INTEGER, stage TEXT, technique TEXT, similarity REAL,
            primary_id INTEGER, rules_version TEXT, sample_key TEXT, na INTEGER DEFAULT 0,
            nc INTEGER DEFAULT 0, reverse_n INTEGER DEFAULT 0, selected INTEGER DEFAULT 1,
            UNIQUE(title,year));
        CREATE TABLE articles(aid INTEGER PRIMARY KEY, gid INTEGER NOT NULL REFERENCES groups,
            lattes TEXT, title TEXT);
        CREATE INDEX article_group ON articles(gid,aid);
        CREATE TABLE candidates(gid INTEGER NOT NULL REFERENCES groups, pid INTEGER NOT NULL,
            source_id INTEGER UNIQUE NOT NULL, year INTEGER, delta INTEGER, principal INTEGER,
            stage TEXT, technique TEXT, similarity REAL, rules_version TEXT, reverse_n INTEGER DEFAULT 0,
            PRIMARY KEY(gid,pid));
        CREATE INDEX candidate_primary ON candidates(pid) WHERE principal=1;
        CREATE TABLE commits(batch INTEGER PRIMARY KEY, last_gid INTEGER UNIQUE NOT NULL, manifest TEXT NOT NULL);
        CREATE TABLE aggregates(unit TEXT, dimension TEXT, value TEXT, classification TEXT, n INTEGER NOT NULL,
            PRIMARY KEY(unit,dimension,value,classification));
        CREATE TABLE auth(kind TEXT, id INTEGER, data TEXT NOT NULL, PRIMARY KEY(kind,id));
        CREATE TABLE work(pid INTEGER PRIMARY KEY, fraction TEXT COLLATE rational, data TEXT NOT NULL);
        CREATE TABLE review(priority INTEGER, gid INTEGER, aid INTEGER, data TEXT NOT NULL, PRIMARY KEY(gid,aid));
        CREATE INDEX review_priority ON review(priority,gid,aid);
    """)
    local.commit()


def set_meta(local, key, value):
    local.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (key, canonical(value)))


def get_meta(local, key):
    row = local.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row else None


def snapshot_inputs(local, lattes, size):
    """Três leituras sequenciais; índices locais substituem buscas remotas sem índice."""
    for row in stream_rows(lattes, GROUP_SQL + ' ORDER BY titulo_lattes COLLATE "C", ano_lattes', size=size):
        title, year, na, nc, stage, technique, similarity, primary, rules_version = row
        if technique not in RULES or na is None or nc is None or na < 1 or nc < 1:
            raise IntegrityError(f"grupo inválido: {title!r}/{year}, técnica={technique}")
        primary = v1.parse_production_id(primary)
        sample_key = hashlib.sha256(canonical([title, year]).encode()).hexdigest()
        local.execute("""INSERT INTO groups(title,year,expected_a,expected_c,stage,technique,similarity,
            primary_id,rules_version,sample_key) VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (title, year, na, nc, stage, technique, similarity, primary, rules_version, sample_key))
    local.commit()
    LOGGER.info("grupos armazenados; recuperando conjuntos completos de candidatos")
    for row in stream_rows(lattes, CANDIDATE_SQL, size=size):
        title, year, sid, pid, sy, delta, principal, stage, technique, similarity, rules_version = row
        pid = v1.parse_production_id(pid)
        if principal is None or sy is None or delta != sy - year:
            raise IntegrityError(f"candidato inconsistente: {sid}")
        local.execute("""INSERT INTO candidates(gid,pid,source_id,year,delta,principal,stage,technique,similarity,rules_version)
            SELECT gid,?,?,?,?,?,?,?,?,? FROM groups WHERE title=? AND year=?""",
            (pid, sid, sy, delta, bool(principal), stage, technique, similarity, rules_version, title, year))
    local.commit()
    LOGGER.info("candidatos armazenados; recuperando artigos individuais")
    for title, year, aid, lattes_id, original_title in stream_rows(lattes, ARTICLE_SQL, size=size):
        local.execute("INSERT INTO articles SELECT ?,gid,?,? FROM groups WHERE title=? AND year=?",
                      (v1.parse_production_id(aid), lattes_id, original_title, title, year))
    local.executescript("""
        UPDATE groups SET na=(SELECT COUNT(*) FROM articles a WHERE a.gid=groups.gid),
                          nc=(SELECT COUNT(*) FROM candidates c WHERE c.gid=groups.gid);
        CREATE TABLE reverse_counts AS SELECT pid,COUNT(*) n FROM candidates WHERE principal=1 GROUP BY pid;
        CREATE UNIQUE INDEX reverse_pid ON reverse_counts(pid);
        UPDATE candidates SET reverse_n=COALESCE((SELECT n FROM reverse_counts r WHERE r.pid=candidates.pid),0);
        UPDATE groups SET reverse_n=COALESCE((SELECT n FROM reverse_counts r WHERE r.pid=groups.primary_id),0);
    """)
    bad = local.execute("""SELECT gid FROM groups g WHERE na<>expected_a OR nc<>expected_c OR
        (SELECT COUNT(*) FROM candidates c WHERE c.gid=g.gid AND principal=1)<>1 OR
        NOT EXISTS(SELECT 1 FROM candidates c WHERE c.gid=g.gid AND c.pid=g.primary_id AND c.principal=1) OR
        EXISTS(SELECT 1 FROM candidates c WHERE c.gid=g.gid AND
            (c.stage IS NOT g.stage OR c.technique IS NOT g.technique OR c.similarity IS NOT g.similarity OR c.rules_version IS NOT g.rules_version)) LIMIT 1""").fetchone()
    if bad:
        raise IntegrityError(f"conjunto de entrada inconsistente no grupo {bad[0]}")
    local.commit()


def plan_counts(local, selected=False):
    where = "WHERE selected=1" if selected else ""
    row = local.execute(f"SELECT COUNT(*),COALESCE(SUM(na),0),COALESCE(SUM(nc),0),COALESCE(SUM(na*nc),0) FROM groups {where}").fetchone()
    strata = {f"{r[0]}/{r[1]}": {"groups": r[2], "articles": r[3], "candidate_pairs": r[4], "comparisons": r[5]}
              for r in local.execute(f"SELECT technique,CASE WHEN nc=1 THEN 'single' ELSE 'multiple' END,COUNT(*),SUM(na),SUM(nc),SUM(na*nc) FROM groups {where} GROUP BY 1,2")}
    return {**dict(zip(EXPECTED, row)), "strata": strata}


def verify_population(plan):
    for key, expected in EXPECTED.items():
        if plan[key] != expected:
            raise IntegrityError(f"população {key}: {plan[key]} != referência {expected}")
    if {key: value["comparisons"] for key, value in plan["strata"].items()} != EXPECTED_STRATA:
        raise IntegrityError("comparações dos seis estratos divergem da referência")


def select_benchmark(local, size=1200):
    """200 por estrato, com redistribuição de estratos pequenos, sem excluir nenhum.

    Até 20 maiores grupos de cada estrato são incluídos para medir ambiguidade;
    os demais são escolhidos pelo SHA-256 estável do título/ano.
    """
    strata = local.execute("SELECT technique,nc=1,COUNT(*) FROM groups GROUP BY 1,2 ORDER BY 1,2").fetchall()
    if len(strata) != 6 or sum(row[2] for row in strata) < size:
        raise IntegrityError("benchmark requer os seis estratos e pelo menos 1.200 grupos")
    quotas = [min(size // 6, row[2]) for row in strata]
    while sum(quotas) < size:
        for index, row in enumerate(strata):
            if quotas[index] < row[2] and sum(quotas) < size:
                quotas[index] += 1
    local.execute("UPDATE groups SET selected=0")
    for (technique, single, _), quota in zip(strata, quotas):
        parameters = (technique, single)
        local.execute("""UPDATE groups SET selected=1 WHERE gid IN (SELECT gid FROM groups
            WHERE technique=? AND (nc=1)=? ORDER BY na*nc DESC,gid LIMIT ?)""", (*parameters, min(20, quota)))
        local.execute("""UPDATE groups SET selected=1 WHERE gid IN (SELECT gid FROM groups
            WHERE technique=? AND (nc=1)=? AND selected=0 ORDER BY sample_key,gid LIMIT ?)""", (*parameters, quota - min(20, quota)))
    local.commit()


def local_input_digest(local):
    digest = hashlib.sha256()
    for table, order in (("groups", "gid"), ("articles", "aid"), ("candidates", "gid,pid")):
        digest.update(table.encode())
        for row in local.execute(f"SELECT * FROM {table} ORDER BY {order}"):
            digest.update((canonical(list(row)) + "\n").encode())
    return digest.hexdigest()


class PartWriter:
    def __init__(self, directory):
        self.directory = directory
        self.handles = {}
        self.counts = Counter()
        self.seconds = 0.0

    def write(self, name, row):
        started = time.perf_counter()
        if name not in self.handles:
            self.handles[name] = gzip.open(self.directory / (name + ".jsonl.gz"), "wt", encoding="utf-8", compresslevel=1)
        self.handles[name].write(canonical(row) + "\n")
        self.counts[name] += 1
        self.seconds += time.perf_counter() - started

    def close(self):
        started = time.perf_counter()
        for handle in self.handles.values():
            handle.close()
        self.handles.clear()
        self.seconds += time.perf_counter() - started


def stats_json(stats):
    data = asdict(stats)
    data["names"] = sorted(stats.names)
    return data


def fetch_authorship(local, lattes, sucupira, group_ids, size, writer, bibliography):
    retrieval_seconds = 0.0
    local.execute("DELETE FROM auth")
    marks = ",".join("?" for _ in group_ids)
    for kind, connection, sql, fetch, source in (
        ("lattes", lattes, f"SELECT aid FROM articles WHERE gid IN ({marks}) ORDER BY aid", v1.recuperar_autores_lattes, "public.artigos_lattes_limpos"),
        ("sucupira", sucupira, f"SELECT DISTINCT pid FROM candidates WHERE gid IN ({marks}) ORDER BY pid", v1.recuperar_autores_sucupira, "public.producoes_completas")):
        ids_cursor = local.execute(sql, group_ids)
        while batch := ids_cursor.fetchmany(size):
            ids = [row[0] for row in batch]
            retrieval_start = time.perf_counter()
            raw = fetch(connection, ids, size)
            found = {int(row[0]) for row in v1.fetch_rows(connection, f"SELECT id FROM {source} WHERE id=ANY(%s)", (ids,))}
            missing = set(ids) - found
            if missing:
                raise IntegrityError(f"registros fonte ausentes em {kind}: {len(missing)}; exemplos={sorted(missing)[:10]}")
            metadata = {}
            if bibliography:
                columns = LATTES_COLUMNS if kind == "lattes" else ["id", "ano", "dados"]
                for row in v1.fetch_rows(connection, "SELECT " + ",".join(columns) + f" FROM {source} WHERE id=ANY(%s)", (ids,)):
                    original = dict(zip(columns, row))
                    metadata[int(row[0])] = lattes_record(original) if kind == "lattes" else production_record(original)
            retrieval_seconds += time.perf_counter() - retrieval_start
            for identity in ids:
                rows = raw.get(identity, [])
                stats = v1.preparar_lattes_stats(rows) if kind == "lattes" else v1.preparar_sucupira_stats(rows)[0]
                data = {"stats": stats_json(stats), "metadata": metadata.get(identity)}
                local.execute("INSERT INTO auth VALUES (?,?,?)", (kind, identity, canonical(data)))
                writer.write("author_sets", {"side": kind, "id": identity, "original_rows": rows, **data})
    return retrieval_seconds


def similarity_interval(value):
    if value is None:
        return "missing"
    if not math.isfinite(value) or not 0 <= value <= 1:
        raise IntegrityError(f"similaridade fora do intervalo: {value}")
    for upper in (0.7, 0.8, 0.9, 1.0):
        if value < upper:
            lower = {0.7: 0, 0.8: 0.7, 0.9: 0.8, 1.0: 0.9}[upper]
            return f"[{lower},{upper})"
    return "1.0"


def reverse_interval(value):
    return "0" if value == 0 else "1" if value == 1 else "2-5" if value <= 5 else "6-20" if value <= 20 else ">20"


def dimensions(group, candidate):
    cardinality = "single" if group["nc"] == 1 else "multiple"
    return (("technique", group["technique"]), ("cardinality", cardinality),
            ("technique_cardinality", group["technique"] + "/" + cardinality),
            ("lattes_year", str(group["year"])), ("similarity_interval", similarity_interval(group["similarity"])),
            ("year_difference", str(candidate["delta"])),
            ("reverse_principal_cardinality", reverse_interval(candidate["reverse_n"])))


def bibliographic_evidence(left, right):
    fields = {}
    dois = [set((r or {}).get("doi_candidatos_normalizados", "").split("|")) - {""} for r in (left, right)]
    fields["doi"] = "CONFLITANTE" if any((r or {}).get("doi_conflitante") for r in (left, right)) else "INVALIDO" if any((r or {}).get("doi_status") == "MALFORMADO" for r in (left, right)) else compare_field(next(iter(dois[0]), None), next(iter(dois[1]), None), "doi")
    fields["issn"] = "CONFLITANTE" if any((r or {}).get("issn_conflitante") for r in (left, right)) else "INVALIDO" if any((r or {}).get("issn_status") == "MALFORMADO" for r in (left, right)) else compare_field((left or {}).get("issn_normalizado"), (right or {}).get("issn_normalizado"), "issn")
    fields["journal"] = "CONFLITANTE" if (right or {}).get("periodico_conflitante") else compare_field((left or {}).get("periodico_normalizado"), (right or {}).get("periodico_normalizado"), "title")
    for name, lk, rk in (("publication_year", "ano_normalizado", "ano_publicacao"), ("relational_year", "ano_normalizado", "ano_relacional"),
                         ("reference_year", "ano_normalizado", "ano_base"), ("volume", "volume", "volume_normalizado"),
                         ("issue", "fasciculo", "fasciculo_normalizado"), ("series", "serie", "serie_normalizado"),
                         ("first_page", "pagina_inicial", "pagina_inicial_normalizada"), ("last_page", "pagina_final", "pagina_final_normalizada")):
        left_value = (left or {}).get(lk)
        if lk == "ano_normalizado" and is_missing(left_value):
            left_value = (left or {}).get("ano")
        fields[name] = "CONFLITANTE" if (right or {}).get(lk + "_conflitante") else compare_field(left_value, (right or {}).get(rk))
    if (right or {}).get("data_publicacao_status") == "MALFORMADO":
        fields["publication_year"] = "INVALIDO"
    fields["publication_date_status"] = (right or {}).get("data_publicacao_status", "AUSENTE")
    return fields


def process_group(local, group, writer, aggregate, totals, get_auth, pair_export, bibliography):
    """No máximo um artigo e um candidato em comparação; staging/ranking em disco."""
    gid = group["gid"]
    group_cells = set()
    group_stats = Counter()
    candidate_digest = hashlib.sha256()
    for candidate in local.execute("SELECT * FROM candidates WHERE gid=? ORDER BY pid", (gid,)):
        candidate = dict(candidate)
        candidate_digest.update((canonical(candidate) + "\n").encode())
        writer.write("candidates", {"group_id": gid, **candidate})
        for dim, value in dimensions(group, candidate):
            aggregate[("title_candidate_pair", dim, value, "ALL")] += 1
    for article in local.execute("SELECT * FROM articles WHERE gid=? ORDER BY aid", (gid,)):
        aid = article["aid"]
        left = get_auth("lattes", aid)
        lnames = set(left["stats"]["names"])
        local.execute("DELETE FROM work")
        stats = Counter()
        article_cells = set()
        primary_score = best = best_secondary = None
        primary_status = None
        primary_rank = None
        for candidate in local.execute("SELECT * FROM candidates WHERE gid=? ORDER BY pid", (gid,)):
            right = get_auth("sucupira", candidate["pid"])
            rnames = set(right["stats"]["names"])
            metrics = v1.calcular_metricas_autoria(lnames, rnames)
            # A mesma fração exata do V1, reutilizando a interseção já calculada.
            score = Fraction(2 * metrics.common, len(lnames) + len(rnames)) if lnames and rnames else None
            if score is not None:
                best = score if best is None else max(best, score)
                if not candidate["principal"]:
                    best_secondary = score if best_secondary is None else max(best_secondary, score)
            if candidate["principal"]:
                primary_score, primary_status = score, metrics.status
            positive = metrics.common > 0
            stats[metrics.status] += 1
            stats["positive"] += positive
            stats["evaluable"] += score is not None
            cells = {(dim, value, "ALL") for dim, value in dimensions(group, candidate)}
            cells |= {(dim, value, metrics.status) for dim, value in dimensions(group, candidate)}
            cells.add(("authorship_classification", metrics.status, "ALL"))
            cells.add(("missing_lattes_authorship", str(not bool(lnames)), "ALL"))
            cells.add(("missing_sucupira_authorship", str(not bool(rnames)), "ALL"))
            for cell in cells:
                aggregate[("individual_pair", *cell)] += 1
            article_cells.update(cells)
            row = {"group_id": gid, "article_id": aid, "production_id": candidate["pid"],
                   "source_pair_id": candidate["source_id"], "principal_original": bool(candidate["principal"]),
                   "lattes_authors": len(lnames), "sucupira_authors": len(rnames),
                   "lattes_authorship_rows": left["stats"]["raw_count"], "sucupira_authorship_rows": right["stats"]["raw_count"],
                   "missing_lattes_authorship": not lnames, "missing_sucupira_authorship": not rnames,
                   "year_difference": candidate["delta"], "reverse_principal_count": candidate["reverse_n"], **asdict(metrics)}
            if bibliography:
                row["bibliography"] = bibliographic_evidence(left["metadata"], right["metadata"])
                stats["bibliographic_conflicts"] += row["bibliography"]["doi"] in ("CONFLITANTE", "DIFERENTE")
                for field, status in row["bibliography"].items():
                    aggregate[("individual_pair", "bibliography_" + field, status, "ALL")] += 1
            local.execute("INSERT INTO work VALUES (?,?,?)", (candidate["pid"], str(score) if score is not None else None, canonical(row)))
        if sum(stats[c] for c in ("AUTORIA_IDENTICA", "AUTORIA_CONTIDA", "AUTORIA_PARCIAL", "SEM_AUTORES_COMUNS", "AUTORIA_INSUFICIENTE")) != group["nc"]:
            raise IntegrityError(f"comparações incompletas no artigo {aid}")
        tied = 0
        primary_among_best = False
        for item in local.execute("""SELECT w.data,r.ranking FROM work w LEFT JOIN
            (SELECT pid,DENSE_RANK() OVER (ORDER BY fraction COLLATE rational DESC) ranking
             FROM work WHERE fraction IS NOT NULL) r USING(pid) ORDER BY w.pid"""):
            row = json.loads(item[0])
            score = Fraction(2 * row["common"], row["lattes_authors"] + row["sucupira_authors"]) if item[1] is not None else None
            is_best = best is not None and score == best
            tied += is_best
            row.update(ranking=item[1], best_evaluable=is_best, best_positive=bool(is_best and best > 0))
            if row["principal_original"]:
                primary_among_best, primary_rank = is_best, item[1]
            if is_best:
                writer.write("best_candidates", {"group_id": gid, "article_id": aid, "production_id": row["production_id"],
                             "dice_exact": str(best), "positive": best > 0, "principal_original": row["principal_original"]})
            if pair_export == "all" or (pair_export == "positive" and row["common"] > 0):
                writer.write("pairs", row)
        better = primary_score is not None and best_secondary is not None and best_secondary > primary_score
        unevaluable_positive = primary_score is None and best_secondary is not None and best_secondary > 0
        summary = {"group_id": gid, "article_id": aid, "lattes": article["lattes"], "candidate_count": group["nc"],
                   "lattes_stats": left["stats"], "classification_counts": {k: v for k, v in stats.items() if k.startswith("AUTORIA_") or k == "SEM_AUTORES_COMUNS"},
                   "evaluable_candidates": stats["evaluable"], "insufficient_candidates": group["nc"] - stats["evaluable"],
                   "positive_candidates": stats["positive"], "any_positive": bool(stats["positive"]),
                   "best_score": float(best) if best is not None else None, "best_score_exact": str(best) if best is not None else None,
                   "best_positive_score": float(best) if best is not None and best > 0 else None,
                   "tied_best_evaluable_count": tied, "tied_best_positive_count": tied if best is not None and best > 0 else 0,
                   "principal_id": group["primary_id"], "principal_score": float(primary_score) if primary_score is not None else None,
                   "principal_status": primary_status, "principal_rank": primary_rank,
                   "principal_among_best": bool(primary_among_best and best > 0),
                   "principal_among_best_evaluable": primary_among_best,
                   "secondary_strictly_better": better, "primary_unevaluable_secondary_positive": unevaluable_positive,
                   "insufficient_for_evaluation": not stats["evaluable"],
                   "partially_missing_authorship": stats["evaluable"] < group["nc"],
                   "no_positive_agreement": not stats["positive"],
                   "bibliography_evaluated": bibliography,
                   "bibliographic_conflict_candidates": stats["bibliographic_conflicts"],
                   "all_evaluable_zero": bool(stats["evaluable"] and not stats["positive"])}
        writer.write("articles", summary)
        outcome = "insufficient" if not stats["evaluable"] else "positive" if stats["positive"] else "evaluable_zero_with_missing" if stats["evaluable"] < group["nc"] else "evaluable_zero_complete"
        aggregate[("article", "evaluation_outcome", outcome, "ALL")] += 1
        # Prioridades explícitas; a ordenação global é exportada ao finalizar.
        priority = 1 if better or unevaluable_positive or stats["bibliographic_conflicts"] else 2 if not stats["evaluable"] else 3 if tied > 1 and best > 0 else 4 if not stats["positive"] else 5 if stats["evaluable"] < group["nc"] else None
        if priority is not None:
            review = {"priority": priority, "group_id": gid, "article_id": aid,
                      **{key: summary[key] for key in ("best_score", "principal_id", "principal_score", "principal_status", "secondary_strictly_better", "primary_unevaluable_secondary_positive", "insufficient_for_evaluation", "no_positive_agreement", "tied_best_positive_count", "bibliographic_conflict_candidates")}}
            writer.write("review", review)
            local.execute("INSERT INTO review VALUES (?,?,?,?)", (priority, gid, aid, canonical(review)))
        for flag in ("any_positive", "secondary_strictly_better", "primary_unevaluable_secondary_positive", "insufficient_for_evaluation", "partially_missing_authorship", "no_positive_agreement", "all_evaluable_zero", "principal_among_best"):
            group_stats[flag] += summary[flag]
            aggregate[("article", flag, str(summary[flag]), "ALL")] += 1
        for cell in article_cells:
            aggregate[("article", *cell)] += 1
        group_cells.update(article_cells)
        totals["articles"] += 1
        totals["comparisons"] += group["nc"]
    for cell in group_cells:
        aggregate[("group", *cell)] += 1
    totals["groups"] += 1
    totals["candidate_pairs"] += group["nc"]
    writer.write("groups", {**dict(group), "candidate_set_sha256": candidate_digest.hexdigest(), "article_indicators": dict(group_stats),
                            "comparisons": group["na"] * group["nc"]})


def config_signature(args):
    base = Path(__file__).parent
    return {"version": VERSION, "mode": "benchmark" if args.benchmark else "dry-run" if args.dry_run else "full",
            "runtime": {"python": sys.version, "sqlite": sqlite3.sqlite_version,
                        "psycopg2": v1.psycopg2.__version__, "methodology": v1.METHODOLOGY_VERSION},
            "batch_size": args.batch_size, "author_batch_size": args.author_batch_size,
            "pair_export": args.pair_export, "bibliography": args.bibliography,
            "ambiguous_threshold": args.ambiguous_threshold,
            "code": {name: digest_file(base / name) for name in ("validar_autoria_global.py", "validar_autoria_matches.py", "investigar_pos_integracao.py")}}


def verify_parts(local, out):
    previous_gid = previous_batch = 0
    for row in local.execute("SELECT batch,manifest FROM commits ORDER BY batch"):
        manifest = json.loads(row[1])
        last_gid = local.execute("SELECT last_gid FROM commits WHERE batch=?", (row[0],)).fetchone()[0]
        if row[0] != previous_batch + 1 or last_gid <= previous_gid:
            raise IntegrityError("sequência dos checkpoints inconsistente")
        counts = local.execute("SELECT COUNT(*),SUM(na),SUM(nc),SUM(na*nc) FROM groups WHERE selected=1 AND gid>? AND gid<=?", (previous_gid, last_gid)).fetchone()
        if dict(zip(EXPECTED, counts)) != manifest["totals"]:
            raise IntegrityError("checkpoint não preserva o intervalo de grupos")
        for name, expected in manifest["files"].items():
            path = out / "parts" / f"{row[0]:06d}" / name
            if not path.is_file() or digest_file(path) != expected:
                raise IntegrityError(f"parte ausente ou alterada: {path}")
        previous_batch, previous_gid = row[0], last_gid


def process_batches(local, lattes, sucupira, out, args):
    last = local.execute("SELECT COALESCE(MAX(last_gid),0),COUNT(*) FROM commits").fetchone()
    last_gid, batch_number = last
    expected = get_meta(local, "selected_plan")
    previous = execution_summary(local)
    completed = Counter(previous["processed"])
    elapsed_total = previous["processing_seconds"]
    while groups := local.execute("SELECT * FROM groups WHERE selected=1 AND gid>? ORDER BY gid LIMIT ?", (last_gid, args.batch_size)).fetchall():
        # Grupos muito ambíguos têm lote próprio: retrieval e export reais separados.
        for index, group in enumerate(groups):
            if group["na"] * group["nc"] >= args.ambiguous_threshold:
                groups = groups[:index] if index else groups[:1]
                break
        batch_number += 1
        pending = out / "parts" / (f".{batch_number:06d}-" + uuid.uuid4().hex)
        pending.mkdir(parents=True)
        writer = PartWriter(pending)
        aggregate = Counter()
        totals = Counter()
        group_timings = []
        started = time.perf_counter()
        try:
            retrieval = fetch_authorship(local, lattes, sucupira, [g["gid"] for g in groups], args.author_batch_size, writer, args.bibliography)
            preparation = time.perf_counter() - started - retrieval - writer.seconds

            @lru_cache(maxsize=args.author_batch_size)
            def get_auth(kind, identity):
                row = local.execute("SELECT data FROM auth WHERE kind=? AND id=?", (kind, identity)).fetchone()
                if row is None:
                    raise IntegrityError(f"cache de autoria incompleto: {kind}/{identity}")
                return json.loads(row[0])

            comparison_start = time.perf_counter()
            for group in groups:
                group_start = time.perf_counter()
                export_before = writer.seconds
                process_group(local, group, writer, aggregate, totals, get_auth, args.pair_export, args.bibliography)
                group_timings.append({"group_id": group["gid"], "stratum": group["technique"] + ("/single" if group["nc"] == 1 else "/multiple"),
                                      "comparisons": group["na"] * group["nc"], "highly_ambiguous": group["na"] * group["nc"] >= args.ambiguous_threshold,
                                      "comparison_seconds": time.perf_counter() - group_start - (writer.seconds - export_before),
                                      "export_seconds": writer.seconds - export_before,
                                      "comparison_and_export_seconds": time.perf_counter() - group_start})
            comparison_export = time.perf_counter() - comparison_start
            # Os timers de escrita medem serialização/compressão por chamada, abaixo.
            writer.close()
            for path in pending.iterdir():
                with path.open("rb") as handle:
                    os.fsync(handle.fileno())
            expected_batch = {"groups": len(groups), "articles": sum(g["na"] for g in groups),
                              "candidate_pairs": sum(g["nc"] for g in groups), "comparisons": sum(g["na"] * g["nc"] for g in groups)}
            if dict(totals) != expected_batch or writer.counts["articles"] != totals["articles"] or writer.counts["groups"] != totals["groups"] or writer.counts["candidates"] != totals["candidate_pairs"]:
                raise IntegrityError("denominadores ou exportação incompletos no lote")
            if args.pair_export == "all" and writer.counts["pairs"] != totals["comparisons"]:
                raise IntegrityError("saída por par incompleta")
            for key, n in aggregate.items():
                local.execute("INSERT INTO aggregates VALUES (?,?,?,?,?) ON CONFLICT(unit,dimension,value,classification) DO UPDATE SET n=n+excluded.n", (*key, n))
            manifest = {"totals": expected_batch, "rows": dict(writer.counts), "retrieval_seconds": retrieval,
                        "comparison_seconds": sum(g["comparison_seconds"] for g in group_timings),
                        "export_seconds": writer.seconds, "preparation_seconds": preparation,
                        "comparison_and_export_seconds": comparison_export, "group_timings": group_timings,
                        "processing_seconds": time.perf_counter() - started,
                        "files": {p.name: digest_file(p) for p in pending.iterdir()}}
            destination = out / "parts" / f"{batch_number:06d}"
            if destination.exists():
                quarantine = out / "uncommitted"
                quarantine.mkdir(exist_ok=True)
                destination.rename(quarantine / (destination.name + "-" + uuid.uuid4().hex))
            pending.rename(destination)
            directory_fd = os.open(out / "parts", os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
            last_gid = groups[-1]["gid"]
            local.execute("INSERT INTO commits VALUES (?,?,?)", (batch_number, last_gid, canonical(manifest)))
            local.commit()
            completed.update(expected_batch)
            elapsed_total += manifest["processing_seconds"]
            elapsed = elapsed_total
            done = completed["comparisons"]
            rate = done / elapsed if elapsed else 0
            LOGGER.info("lote %s: %s/%s grupos; %s/%s comparações; %.1fs; %.0f comp/s; ETA %.1f min",
                        batch_number, completed["groups"], expected["groups"], done, expected["comparisons"], elapsed, rate,
                        (expected["comparisons"] - done) / rate / 60 if rate else 0)
            atomic_json(out / "checkpoint.json", {"last_group_id": last_gid, "committed_batches": batch_number,
                        "processed": dict(completed), "processing_seconds": elapsed})
        except BaseException:
            writer.close()
            local.rollback()
            raise


def execution_summary(local):
    totals = Counter()
    retrieval = comparison_export = comparison = export = elapsed = preparation = 0.0
    high = {"groups": 0, "comparisons": 0, "comparison_and_export_seconds": 0.0,
            "retrieval_seconds": 0.0, "export_seconds": 0.0, "comparison_seconds": 0.0}
    strata = defaultdict(lambda: {"groups": 0, "comparisons": 0, "comparison_and_export_seconds": 0.0})
    for item in local.execute("SELECT manifest FROM commits ORDER BY batch"):
        manifest = json.loads(item[0])
        totals.update(manifest["totals"])
        retrieval += manifest["retrieval_seconds"]
        comparison_export += manifest["comparison_and_export_seconds"]
        comparison += manifest["comparison_seconds"]
        export += manifest["export_seconds"]
        elapsed += manifest["processing_seconds"]
        preparation += manifest["preparation_seconds"]
        for group in manifest["group_timings"]:
            target = strata[group["stratum"]]
            for key in ("groups", "comparisons", "comparison_and_export_seconds"):
                target[key] += 1 if key == "groups" else group[key]
            if group["highly_ambiguous"]:
                high["groups"] += 1
                high["comparisons"] += group["comparisons"]
                high["comparison_and_export_seconds"] += group["comparison_and_export_seconds"]
                high["comparison_seconds"] += group["comparison_seconds"]
                high["export_seconds"] += manifest["export_seconds"]
                high["retrieval_seconds"] += manifest["retrieval_seconds"]
    full = get_meta(local, "global_plan")
    estimates = {key: full["strata"][key]["comparisons"] * data["comparison_and_export_seconds"] / data["comparisons"]
                 for key, data in strata.items() if data["comparisons"]}
    return {"processed": {key: totals[key] for key in EXPECTED}, "retrieval_seconds": retrieval,
            "comparison_seconds": comparison, "export_seconds": export, "author_preparation_seconds": preparation,
            "comparison_and_export_seconds": comparison_export, "processing_seconds": elapsed,
            "throughput_comparisons_per_second": totals["comparisons"] / elapsed if elapsed else None,
            "highly_ambiguous": high, "strata_timings": dict(strata),
            "estimated_full_comparison_and_export_seconds": sum(estimates.values()) if len(estimates) == 6 else None,
            "estimated_full_processing_seconds": (sum(estimates.values()) + full["articles"] * (retrieval + preparation) / totals["articles"]) if len(estimates) == 6 and totals["articles"] else None}


def export_summaries(local, out):
    path = out / "stratified_summary.jsonl"
    temporary = path.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        for row in local.execute("SELECT * FROM aggregates ORDER BY unit,dimension,value,classification"):
            handle.write(canonical(dict(row)) + "\n")
    os.replace(temporary, path)
    target = out / "prioritized_review.jsonl.gz"
    temporary = target.with_suffix(".tmp")
    with gzip.open(temporary, "wt", encoding="utf-8", compresslevel=1) as handle:
        for row in local.execute("SELECT data FROM review ORDER BY priority,gid,aid"):
            handle.write(row[0] + "\n")
    os.replace(temporary, target)


def verify_aggregate_counts(local, expected):
    for unit, key in (("group", "groups"), ("article", "articles"), ("individual_pair", "comparisons"), ("title_candidate_pair", "candidate_pairs")):
        actual = local.execute("SELECT COALESCE(SUM(n),0) FROM aggregates WHERE unit=? AND dimension='technique' AND classification='ALL'", (unit,)).fetchone()[0]
        if actual != expected[key]:
            raise IntegrityError(f"denominador agregado {unit} inconsistente: {actual} != {expected[key]}")
    classified = local.execute("SELECT COALESCE(SUM(n),0) FROM aggregates WHERE unit='individual_pair' AND dimension='technique' AND classification<>'ALL'").fetchone()[0]
    if classified != expected["comparisons"]:
        raise IntegrityError("distribuição das classificações não cobre as comparações")


def execute(args, lattes, sucupira):
    out = args.output_dir.resolve()
    if not args.resume:
        out.mkdir(parents=True, exist_ok=False)
    elif not out.is_dir():
        raise IntegrityError("diretório inexistente para --resume")
    elif not (out / "execution.sqlite").is_file():
        raise IntegrityError("diretório sem manifesto de execução; retomada recusada sem alterar arquivos")
    with (out / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        local = open_local(out / "execution.sqlite")
        try:
            started = time.perf_counter()
            config = config_signature(args)
            if args.resume:
                if get_meta(local, "ready") is not True or get_meta(local, "config") != config:
                    raise IntegrityError("manifesto incompleto ou configuração/código divergente na retomada")
            else:
                initialize(local)
            fingerprints = source_fingerprints(lattes, sucupira, args.bibliography)
            if args.resume:
                if get_meta(local, "source_fingerprints") != fingerprints:
                    raise IntegrityError("fontes PostgreSQL alteradas; retomada recusada")
                if local.execute("PRAGMA quick_check").fetchone()[0] != "ok" or get_meta(local, "local_input_sha256") != local_input_digest(local):
                    raise IntegrityError("manifesto local alterado ou corrompido")
                verify_parts(local, out)
            else:
                snapshot_inputs(local, lattes, args.author_batch_size)
                plan = plan_counts(local)
                verify_population(plan)
                # Confere que nenhuma linha foi perdida por uma associação local.
                if [plan["groups"], plan["candidate_pairs"], plan["articles"]] != [fingerprints[k][0] for k in ("groups", "candidates", "articles")]:
                    raise IntegrityError("linhas perdidas no manifesto de entrada")
                if args.benchmark:
                    select_benchmark(local)
                set_meta(local, "global_plan", plan)
                set_meta(local, "selected_plan", plan_counts(local, True))
                set_meta(local, "source_fingerprints", fingerprints)
                set_meta(local, "config", config)
                set_meta(local, "local_input_sha256", local_input_digest(local))
                set_meta(local, "created_at", datetime.now(timezone.utc).isoformat())
                set_meta(local, "preparation_seconds", time.perf_counter() - started)
                set_meta(local, "ready", True)
                local.commit()
            metadata = {"config": config, "sources": fingerprints, "global_plan": get_meta(local, "global_plan"),
                        "selected_plan": get_meta(local, "selected_plan"), "preparation_seconds": get_meta(local, "preparation_seconds"),
                        "created_at": get_meta(local, "created_at"), "local_input_sha256": get_meta(local, "local_input_sha256")}
            atomic_json(out / "execution_metadata.json", metadata)
            if args.dry_run:
                atomic_json(out / "execution_summary.json", {"status": "dry-run", **metadata})
                return {"status": "dry-run", **metadata}
            processing_started = time.perf_counter()
            process_batches(local, lattes, sucupira, out, args)
            processing_wall_seconds = time.perf_counter() - processing_started
            result = execution_summary(local)
            if result["processed"] != {k: get_meta(local, "selected_plan")[k] for k in EXPECTED}:
                raise IntegrityError("totais finais divergentes do plano")
            export_summaries(local, out)
            verify_parts(local, out)
            verify_aggregate_counts(local, result["processed"])
            result.update(status="completed", mode=config["mode"], preparation_seconds=get_meta(local, "preparation_seconds"),
                          expected=get_meta(local, "selected_plan"), output_dir=str(out),
                          integrity={"expected_equals_processed": True, "missing_source_records": 0,
                                     "duplicate_comparison_keys": 0, "candidate_sets_preserved": True,
                                     "part_checksums_verified": True},
                          pair_classifications={r[0]: r[1] for r in local.execute("SELECT classification,SUM(n) FROM aggregates WHERE unit='individual_pair' AND dimension='technique' AND classification<>'ALL' GROUP BY classification")},
                          article_outcomes={r[0]: r[1] for r in local.execute("SELECT value,n FROM aggregates WHERE unit='article' AND dimension='evaluation_outcome'")},
                          elapsed_wall_seconds_this_invocation=time.perf_counter() - started,
                          processing_wall_seconds_this_invocation=processing_wall_seconds,
                          interpretation="Sem concordância não prova falso MATCH; autoria, bibliografia e identidade de publicação são evidências distintas.")
            atomic_json(out / "execution_summary.json", result)
            return result
        finally:
            local.close()


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--benchmark", action="store_true", help="1.200 grupos, seis estratos")
    mode.add_argument("--execute-full", action="store_true", help="somente após aprovação do operador")
    parser.add_argument("--batch-size", type=int, default=1000, help="grupos por checkpoint")
    parser.add_argument("--author-batch-size", type=int, default=5000, help="IDs por consulta de autoria")
    parser.add_argument("--ambiguous-threshold", type=int, default=10000, help="comparações por grupo para timing separado")
    parser.add_argument("--pair-export", choices=("all", "positive", "none"), default="all")
    parser.add_argument("--bibliography", action="store_true", help="metadados opcionais; desligado no núcleo de autoria")
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args(argv)
    if min(args.batch_size, args.author_batch_size, args.ambiguous_threshold) < 1:
        parser.error("tamanhos e limiar devem ser positivos")
    return args


def main(argv=None):
    args = parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    connections = ()
    try:
        connections = v1.conectar_bancos()
        for connection in connections:
            connection.set_session(isolation_level="REPEATABLE READ", readonly=True)
        result = execute(args, *connections)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (Exception, KeyboardInterrupt) as error:
        LOGGER.error("execução interrompida: %s", error)
        return 1
    finally:
        for connection in connections:
            connection.close()


if __name__ == "__main__":
    sys.exit(main())
