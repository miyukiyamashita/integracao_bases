import gzip
import json
import sqlite3
import stat
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
import validar_autoria_global as global_v1


class FakeCursor:
    def __init__(self, database):
        self.database = database
        self.rows = []
        self.position = 0

    def execute(self, sql, parameters=()):
        self.database.calls.append((sql, parameters))
        self.position = 0
        if sql.startswith(global_v1.GROUP_SQL):
            self.rows = sorted(self.database.groups)
        elif sql == global_v1.CANDIDATE_SQL:
            self.rows = self.database.candidates
        elif sql == global_v1.ARTICLE_SQL:
            self.rows = self.database.articles
        elif "FROM public.autores_artigo_limpos" in sql:
            self.rows = [row for row in self.database.la if row[1] in parameters[0]]
        elif "FROM public.autores_producao" in sql:
            self.rows = [row for row in self.database.sa if row[0] in parameters[0]]
        elif "SELECT id FROM public.artigos_lattes_limpos" in sql:
            self.rows = [(identity,) for identity in parameters[0] if identity not in self.database.missing]
        elif "SELECT id FROM public.producoes_completas" in sql:
            self.rows = [(identity,) for identity in parameters[0] if identity not in self.database.missing]
        elif sql.startswith("SELECT " + ",".join(global_v1.LATTES_COLUMNS)):
            self.rows = [tuple({"id": identity, "ano_normalizado": 2020, "doi": "10.1000/a"}.get(key) for key in global_v1.LATTES_COLUMNS) for identity in parameters[0]]
        elif sql.startswith("SELECT id,ano,dados FROM public.producoes_completas"):
            self.rows = [(identity, 2020, {"dataPublicacao": "2020-01-01", "detalhamento": [{"item": "Número do DOI", "valor": "10.1000/b"}]}) for identity in parameters[0]]
        else:
            raise AssertionError(f"unexpected SQL: {sql}")

    def fetchmany(self, size):
        rows = self.rows[self.position:self.position + size]
        self.position += len(rows)
        return rows

    def fetchall(self):
        return self.rows

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


class FakeDatabase:
    def __init__(self, group_count=2):
        self.groups = [(f"title{i:04d}", 2020, 2, 2, "exato", "exato", 1.0, str(i * 10 + 1), "test") for i in range(group_count)]
        self.candidates = [(g[0], g[1], i * 10 + offset, str(i * 10 + offset), 2020, 0, offset == 1, "exato", "exato", 1.0, "test")
                           for i, g in enumerate(self.groups) for offset in (1, 2)]
        self.articles = [(g[0], g[1], i * 10 + offset, "0094621110371744", "original") for i, g in enumerate(self.groups) for offset in (1, 2)]
        self.la = [(i, article[2], "Ana Silva" if article[2] % 10 == 1 else "Bruno Costa", None, 1) for i, article in enumerate(self.articles)]
        self.sa = [(row[3] and int(row[3]), i, "Ana Silva", 1) for i, row in enumerate(self.candidates)]
        self.calls = []
        self.missing = set()

    def cursor(self, **_):
        return FakeCursor(self)


def read_parts(output, name):
    rows = []
    for path in sorted((output / "parts").glob(f"[0-9]*/{name}.jsonl.gz")):
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            rows.extend(json.loads(line) for line in handle)
    return rows


class GlobalTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.database = FakeDatabase()
        self.reference = {"groups": 2, "articles": 4, "candidate_pairs": 4, "comparisons": 8}
        self.fingerprints = {"groups": [2], "candidates": [4], "articles": [4], "authors": ["fixed"]}
        self.patchers = [patch.object(global_v1, "source_fingerprints", return_value=self.fingerprints),
                         patch.object(global_v1, "EXPECTED", self.reference),
                         patch.object(global_v1, "EXPECTED_STRATA", {"exato/multiple": 8})]
        for patcher in self.patchers:
            patcher.start()
        self.addCleanup(self.temporary.cleanup)
        for patcher in self.patchers:
            self.addCleanup(patcher.stop)

    def args(self, *extra):
        return global_v1.parse_args(["--execute-full", "--batch-size", "1", "--author-batch-size", "2", "--output-dir", str(self.root / "run"), *extra])

    def run_pipeline(self, *extra):
        return global_v1.execute(self.args(*extra), self.database, self.database)

    def test_bulk_batches_independent_articles_all_ties_and_provenance(self):
        summary = self.run_pipeline()
        output = self.root / "run"
        pairs = read_parts(output, "pairs")
        articles = read_parts(output, "articles")
        self.assertEqual(summary["processed"], self.reference)
        self.assertEqual(len({(r["article_id"], r["production_id"]) for r in pairs}), 8)
        self.assertEqual([r["status"] for r in pairs if r["article_id"] == 1], ["AUTORIA_IDENTICA"] * 2)
        self.assertEqual([r["status"] for r in pairs if r["article_id"] == 2], ["SEM_AUTORES_COMUNS"] * 2)
        self.assertEqual(articles[0]["tied_best_positive_count"], 2)
        self.assertTrue(articles[0]["principal_among_best"])
        self.assertEqual(len(read_parts(output, "best_candidates")), 8)
        self.assertEqual({r["ranking"] for r in pairs}, {1})
        self.assertEqual(len(read_parts(output, "candidates")), 4)
        author_queries = [(sql, params) for sql, params in self.database.calls if "FROM public.autores_" in sql]
        self.assertEqual(len(author_queries), 4)
        self.assertTrue(all("ANY(%s)" in sql and len(params[0]) == 2 for sql, params in author_queries))

    def test_zero_agreement_is_evaluable_and_has_no_positive_best(self):
        self.database.sa = [(pid, person, "Outra Pessoa", order) for pid, person, _, order in self.database.sa]
        self.run_pipeline()
        article = read_parts(self.root / "run", "articles")[0]
        self.assertEqual(article["best_score"], 0)
        self.assertEqual(article["tied_best_evaluable_count"], 2)
        self.assertEqual(article["tied_best_positive_count"], 0)
        self.assertFalse(article["insufficient_for_evaluation"])
        self.assertFalse(article["principal_among_best"])
        self.assertTrue(article["all_evaluable_zero"])
        self.assertNotIn("false_match", article)

    def test_missing_authorship_is_not_zero_and_citation_only_stays_excluded(self):
        self.database.la = [(i, aid, None, "A. Silva", order) for i, aid, _, _, order in self.database.la]
        self.run_pipeline()
        for row in read_parts(self.root / "run", "pairs"):
            self.assertEqual(row["status"], "AUTORIA_INSUFICIENTE")
            self.assertIsNone(row["dice"])
            self.assertIsNone(row["ranking"])
        self.assertTrue(all(r["insufficient_for_evaluation"] for r in read_parts(self.root / "run", "articles")))

    def test_secondary_beats_zero_primary_without_provenance_bias(self):
        self.database.sa = [(pid, person, "Outra Pessoa" if pid % 10 == 1 else "Ana Silva", order) for pid, person, _, order in self.database.sa]
        self.run_pipeline()
        first = read_parts(self.root / "run", "articles")[0]
        self.assertTrue(first["secondary_strictly_better"])
        self.assertEqual(first["principal_score"], 0)
        self.assertFalse(first["principal_among_best"])

    def test_missing_primary_positive_secondary_is_separate(self):
        self.database.sa = [row for row in self.database.sa if row[0] % 10 == 2]
        self.run_pipeline()
        first = read_parts(self.root / "run", "articles")[0]
        self.assertFalse(first["secondary_strictly_better"])
        self.assertTrue(first["primary_unevaluable_secondary_positive"])
        self.assertTrue(first["partially_missing_authorship"])

    def test_aggregate_denominators_and_classification_memberships(self):
        self.run_pipeline()
        with (self.root / "run" / "stratified_summary.jsonl").open() as handle:
            rows = [json.loads(line) for line in handle]
        actual = {r["unit"]: r["n"] for r in rows if r["dimension"] == "technique" and r["classification"] == "ALL"}
        self.assertEqual(actual, {"group": 2, "article": 4, "individual_pair": 8, "title_candidate_pair": 4})
        with gzip.open(self.root / "run" / "prioritized_review.jsonl.gz", "rt") as handle:
            priorities = [json.loads(line)["priority"] for line in handle]
        self.assertEqual(priorities, sorted(priorities))

    def test_resume_rolls_back_uncommitted_batch_and_preserves_committed_outputs(self):
        original = global_v1.process_group

        def fail_second(local, group, *args):
            original(local, group, *args)
            if group["gid"] == 2:
                raise RuntimeError("simulated interruption")

        with patch.object(global_v1, "process_group", side_effect=fail_second):
            with self.assertRaisesRegex(RuntimeError, "simulated"):
                self.run_pipeline()
        first_path = self.root / "run" / "parts" / "000001" / "pairs.jsonl.gz"
        original_hash = global_v1.digest_file(first_path)
        result = self.run_pipeline("--resume")
        self.assertEqual(result["processed"], self.reference)
        self.assertEqual(global_v1.digest_file(first_path), original_hash)
        self.assertEqual(len(read_parts(self.root / "run", "pairs")), 8)
        self.assertEqual(len(read_parts(self.root / "run", "articles")), 4)

    def test_resume_completed_is_idempotent(self):
        first = self.run_pipeline()
        second = self.run_pipeline("--resume")
        self.assertEqual(first["processed"], second["processed"])
        self.assertEqual(len(read_parts(self.root / "run", "pairs")), 8)

    def test_resume_quarantines_published_part_without_checkpoint(self):
        real_fsync = global_v1.os.fsync
        interrupted = False

        def fail_after_publication(fd):
            nonlocal interrupted
            if stat.S_ISDIR(global_v1.os.fstat(fd).st_mode) and not interrupted:
                interrupted = True
                raise OSError("interrupted after publication")
            return real_fsync(fd)

        with patch.object(global_v1.os, "fsync", side_effect=fail_after_publication):
            with self.assertRaisesRegex(OSError, "after publication"):
                self.run_pipeline()
        self.assertTrue((self.root / "run" / "parts" / "000001").is_dir())
        result = self.run_pipeline("--resume")
        self.assertEqual(result["processed"], self.reference)
        self.assertEqual(len(read_parts(self.root / "run", "pairs")), 8)
        self.assertEqual(len(list((self.root / "run" / "uncommitted").iterdir())), 1)

    def test_resume_rejects_source_change(self):
        self.run_pipeline()
        with patch.object(global_v1, "source_fingerprints", return_value={**self.fingerprints, "authors": ["changed"]}):
            with self.assertRaisesRegex(global_v1.IntegrityError, "fontes PostgreSQL"):
                self.run_pipeline("--resume")

    def test_resume_rejects_configuration_change(self):
        self.run_pipeline()
        with self.assertRaisesRegex(global_v1.IntegrityError, "configuração"):
            self.run_pipeline("--resume", "--batch-size", "2")

    def test_resume_rejects_corrupted_output(self):
        self.run_pipeline()
        target = self.root / "run" / "parts" / "000001" / "pairs.jsonl.gz"
        target.write_bytes(b"corrupt")
        with self.assertRaisesRegex(global_v1.IntegrityError, "parte ausente ou alterada"):
            self.run_pipeline("--resume")

    def test_resume_rejects_changed_local_manifest(self):
        self.run_pipeline()
        with sqlite3.connect(self.root / "run" / "execution.sqlite") as local:
            local.execute("UPDATE articles SET lattes='changed' WHERE aid=1")
        with self.assertRaisesRegex(global_v1.IntegrityError, "manifesto local"):
            self.run_pipeline("--resume")

    def test_missing_source_record_fails_instead_of_becoming_missing_authors(self):
        self.database.missing.add(1)
        with self.assertRaisesRegex(global_v1.IntegrityError, "fonte ausentes"):
            self.run_pipeline()

    def test_duplicates_and_incomplete_candidate_sets_fail(self):
        self.database.candidates.append(self.database.candidates[0])
        with self.assertRaises(sqlite3.IntegrityError):
            self.run_pipeline()

    def test_invalid_ids_fail_instead_of_silently_skipping(self):
        row = list(self.database.candidates[0])
        row[3] = "bad-id"
        self.database.candidates[0] = tuple(row)
        with self.assertRaisesRegex(ValueError, "id_producao"):
            self.run_pipeline()

    def test_missing_candidate_fails_expected_count_check(self):
        self.database.candidates.pop()
        with self.assertRaisesRegex(global_v1.IntegrityError, "conjunto de entrada"):
            self.run_pipeline()

    def test_no_pair_export_preserves_all_aggregate_and_tie_counts(self):
        result = self.run_pipeline("--pair-export", "none")
        self.assertEqual(result["processed"], self.reference)
        self.assertEqual(read_parts(self.root / "run", "pairs"), [])
        self.assertEqual(len(read_parts(self.root / "run", "best_candidates")), 8)

    def test_no_implicit_full_run_and_no_overwrite(self):
        with self.assertRaises(SystemExit), redirect_stderr(StringIO()):
            global_v1.parse_args(["--output-dir", "unused"])
        self.run_pipeline()
        with self.assertRaises(FileExistsError):
            self.run_pipeline()

    def test_resume_does_not_modify_directory_from_another_experiment(self):
        output = self.root / "run"
        output.mkdir()
        previous = output / "previous.json"
        previous.write_text('{"preserve":true}')
        with self.assertRaisesRegex(global_v1.IntegrityError, "sem manifesto"):
            self.run_pipeline("--resume")
        self.assertEqual(list(output.iterdir()), [previous])
        self.assertEqual(previous.read_text(), '{"preserve":true}')

    def test_optional_bibliography_stays_separate_and_preserves_conflicts(self):
        left = global_v1.lattes_record({"doi": "10.1000/a", "doi_normalizado": "10.1000/b", "ano_normalizado": 2020})
        right = global_v1.production_record({"ano": 2019, "dados": {"anoBase": 2018, "dataPublicacao": "2020-02-29", "detalhamento": []}})
        evidence = global_v1.bibliographic_evidence(left, right)
        self.assertEqual(evidence["doi"], "CONFLITANTE")
        self.assertEqual(evidence["publication_year"], "IGUAL")
        self.assertEqual(evidence["relational_year"], "DIFERENTE")
        self.assertEqual(evidence["reference_year"], "DIFERENTE")
        self.assertNotIn("status_autoria", evidence)

    def test_optional_bibliography_pipeline_prioritizes_conflicts_without_changing_authorship(self):
        result = self.run_pipeline("--bibliography")
        self.assertEqual(result["pair_classifications"], {"AUTORIA_IDENTICA": 4, "SEM_AUTORES_COMUNS": 4})
        pairs = read_parts(self.root / "run", "pairs")
        self.assertTrue(all(row["bibliography"]["doi"] == "DIFERENTE" for row in pairs))
        self.assertTrue(all(row["priority"] == 1 for row in read_parts(self.root / "run", "review")))

    def test_fraction_ranking_is_exact_even_when_float_scores_collide(self):
        with global_v1.open_local(self.root / "fraction.sqlite") as local:
            local.execute("CREATE TABLE scores(value TEXT COLLATE rational)")
            local.executemany("INSERT INTO scores VALUES (?)", [("9007199254740992/9007199254740993",), ("1",)])
            self.assertEqual(local.execute("SELECT value FROM scores ORDER BY value DESC").fetchone()[0], "1")

    def test_high_ambiguity_is_processed_in_isolated_batches_with_separate_timings(self):
        result = self.run_pipeline("--batch-size", "2", "--ambiguous-threshold", "4")
        self.assertEqual(result["processed"], self.reference)
        self.assertEqual(result["highly_ambiguous"]["groups"], 2)
        self.assertEqual(result["highly_ambiguous"]["comparisons"], 8)
        for key in ("retrieval_seconds", "comparison_seconds", "export_seconds"):
            self.assertGreaterEqual(result[key], 0)
            self.assertGreaterEqual(result["highly_ambiguous"][key], 0)
        with sqlite3.connect(self.root / "run" / "execution.sqlite") as local:
            self.assertEqual(local.execute("SELECT COUNT(*) FROM commits").fetchone()[0], 2)

    def test_positive_only_pair_export_does_not_change_denominators(self):
        result = self.run_pipeline("--pair-export", "positive")
        self.assertEqual(result["processed"], self.reference)
        self.assertEqual(len(read_parts(self.root / "run", "pairs")), 4)
        self.assertEqual(result["pair_classifications"], {"AUTORIA_IDENTICA": 4, "SEM_AUTORES_COMUNS": 4})

    def test_reverse_principal_cardinality_uses_all_groups(self):
        row = list(self.database.groups[1])
        row[7] = "1"
        self.database.groups[1] = tuple(row)
        row = list(self.database.candidates[2])
        row[3] = "1"
        self.database.candidates[2] = tuple(row)
        self.run_pipeline()
        principals = [r for r in read_parts(self.root / "run", "pairs") if r["principal_original"]]
        self.assertTrue(all(row["reverse_principal_count"] == 2 for row in principals))

    def test_altered_aggregate_denominators_fail_explicitly(self):
        self.run_pipeline()
        with global_v1.open_local(self.root / "run" / "execution.sqlite") as local:
            local.execute("UPDATE aggregates SET n=n+1 WHERE unit='article' AND dimension='technique' AND classification='ALL'")
            with self.assertRaisesRegex(global_v1.IntegrityError, "denominador"):
                global_v1.verify_aggregate_counts(local, self.reference)

    def test_benchmark_deterministic_stratification_and_quota_redistribution(self):
        with global_v1.open_local(self.root / "sample.sqlite") as local:
            global_v1.initialize(local)
            for technique in global_v1.RULES:
                for single in (True, False):
                    for index in range(10 if technique == "contencao_total" else 400):
                        key = f"{technique}-{single}-{index}"
                        local.execute("INSERT INTO groups(title,year,technique,na,nc,sample_key) VALUES (?,2020,?,1,?,?)", (key, technique, 1 if single else 2, key))
            global_v1.select_benchmark(local)
            first = [r[0] for r in local.execute("SELECT gid FROM groups WHERE selected=1 ORDER BY gid")]
            plan = global_v1.plan_counts(local, True)
            self.assertEqual(plan["groups"], 1200)
            self.assertEqual(len(plan["strata"]), 6)
            self.assertEqual(plan["strata"]["contencao_total/multiple"]["groups"], 10)
            global_v1.select_benchmark(local)
            self.assertEqual(first, [r[0] for r in local.execute("SELECT gid FROM groups WHERE selected=1 ORDER BY gid")])

    def test_end_to_end_benchmark_of_1200_groups_with_simulated_databases(self):
        database = FakeDatabase(1200)
        for index, original in enumerate(database.groups):
            group = list(original)
            group[3] = 1 if index % 2 == 0 else 2
            group[5] = global_v1.RULES[index // 400]
            group[4] = "exato" if group[5] == "exato" else "fuzzy"
            database.groups[index] = tuple(group)
        candidates = []
        for original in database.candidates:
            candidate = list(original)
            index = (int(candidate[3]) - 1) // 10
            group = database.groups[index]
            if group[3] == 1 and int(candidate[3]) % 10 == 2:
                continue
            candidate[7:9] = group[4:6]
            candidates.append(tuple(candidate))
        database.candidates = candidates
        self.reference.update(groups=1200, articles=2400, candidate_pairs=1800, comparisons=3600)
        fingerprints = {"groups": [1200], "articles": [2400], "candidates": [1800]}
        strata = {f"{technique}/{card}": 400 if card == "single" else 800 for technique in global_v1.RULES for card in ("single", "multiple")}
        args = global_v1.parse_args(["--benchmark", "--batch-size", "400", "--pair-export", "none", "--output-dir", str(self.root / "benchmark")])
        with patch.object(global_v1, "source_fingerprints", return_value=fingerprints), patch.object(global_v1, "EXPECTED_STRATA", strata):
            result = global_v1.execute(args, database, database)
        self.assertEqual(result["processed"], self.reference)
        self.assertEqual(len(result["strata_timings"]), 6)
        self.assertEqual(result["expected"]["groups"], 1200)
        self.assertIsNotNone(result["estimated_full_processing_seconds"])
        self.assertTrue(result["integrity"]["candidate_sets_preserved"])


if __name__ == "__main__":
    unittest.main()
