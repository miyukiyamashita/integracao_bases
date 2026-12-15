import csv
import json
import sys
import unittest
from contextlib import redirect_stdout
from fractions import Fraction
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch


sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
from validar_autoria_matches import (  # noqa: E402
    CandidateResult,
    Grupo,
    Metrics,
    calcular_metricas_autoria,
    classificar_autoria,
    conectar_bancos,
    conectar_postgresql,
    dice_fraction,
    normalizar_nome,
    parse_production_id,
    preparar_lattes_stats,
    ranquear_candidatos,
    _parametros_conexao_postgresql,
    avaliar_indicadores_secundarios,
    executar_experimento,
    imprimir_resumo,
)


class NormalizacaoTest(unittest.TestCase):
    def test_acento_case_whitespace_and_punctuation(self):
        self.assertEqual(normalizar_nome("  João   da SILVA  "), "joao da silva")
        self.assertEqual(normalizar_nome("Ana, Paula-Souza"), "ana paula souza")
        self.assertEqual(normalizar_nome("A.B"), "a b")

    def test_null_and_empty(self):
        self.assertIsNone(normalizar_nome(None))
        self.assertIsNone(normalizar_nome(" \t"))


class AutoriaMetricsTest(unittest.TestCase):
    def test_classifications(self):
        self.assertEqual(classificar_autoria({"a", "b"}, {"a", "b"}), "AUTORIA_IDENTICA")
        self.assertEqual(classificar_autoria({"a"}, {"a", "b"}), "AUTORIA_CONTIDA")
        self.assertEqual(classificar_autoria({"a", "b"}, {"a", "c"}), "AUTORIA_PARCIAL")
        self.assertEqual(classificar_autoria({"a"}, {"b"}), "SEM_AUTORES_COMUNS")
        self.assertEqual(classificar_autoria(set(), {"b"}), "AUTORIA_INSUFICIENTE")

    def test_metrics_and_intersection(self):
        metrics = calcular_metricas_autoria({"a", "b"}, {"b", "c"})
        self.assertEqual(metrics.common, 1)
        self.assertEqual(metrics.intersection, ("b",))
        self.assertAlmostEqual(metrics.jaccard, 1 / 3)
        self.assertAlmostEqual(metrics.dice, 0.5)
        self.assertAlmostEqual(metrics.overlap, 0.5)
        self.assertAlmostEqual(metrics.coverage_lattes, 0.5)
        self.assertAlmostEqual(metrics.coverage_sucupira, 0.5)

    def test_empty_set_metrics_are_null(self):
        metrics = calcular_metricas_autoria(set(), {"a"})
        self.assertIsNone(metrics.dice)
        self.assertEqual(metrics.status, "AUTORIA_INSUFICIENTE")

    def test_duplicate_baseline_is_set_based(self):
        metrics = calcular_metricas_autoria({"ana", "ana"}, {"ana"})
        self.assertEqual(metrics.common, 1)
        self.assertEqual(metrics.status, "AUTORIA_IDENTICA")

    def test_citation_only_is_not_in_baseline_set(self):
        stats = preparar_lattes_stats([
            {"nome_coautor": None, "nome_citacao": "J. Silva"},
            {"nome_coautor": "Ana Lima", "nome_citacao": None},
        ])
        self.assertEqual(stats.names, {"ana lima"})
        self.assertEqual(stats.citation_only_count, 1)
        self.assertEqual(stats.valid_count, 1)

    def test_article_sets_are_independent_by_construction(self):
        article_one = preparar_lattes_stats([{"nome_coautor": "Ana Lima"}])
        article_two = preparar_lattes_stats([{"nome_coautor": "Bruno Costa"}])
        self.assertEqual(article_one.names, {"ana lima"})
        self.assertEqual(article_two.names, {"bruno costa"})


class RankingTest(unittest.TestCase):
    def candidate(self, production_id, left, right):
        metrics = calcular_metricas_autoria(left, right)
        return CandidateResult(production_id, {"principal": production_id == 1}, metrics, dice_exact=dice_fraction(left, right))

    def test_dense_ties_and_no_arbitrary_best_on_zero(self):
        candidates = [self.candidate(2, {"a"}, {"a", "b"}), self.candidate(1, {"a"}, {"a", "b"})]
        ranked, best, best_ids = ranquear_candidatos(candidates)
        self.assertEqual(best, Fraction(2, 3))
        self.assertEqual(best_ids, [1, 2])
        self.assertEqual([candidate.ranking for candidate in ranked], [1, 1])

        zero = [self.candidate(3, {"a"}, {"b"})]
        _, best_zero, ids_zero = ranquear_candidatos(zero)
        self.assertIsNone(best_zero)
        self.assertEqual(ids_zero, [])

    def test_secondary_can_be_strictly_better(self):
        primary = self.candidate(1, {"a", "b"}, {"a", "c"})
        secondary = self.candidate(2, {"a", "b"}, {"a", "b"})
        self.assertGreater(secondary.dice_exact, primary.dice_exact)


class IdentifierTest(unittest.TestCase):
    def test_valid_and_invalid_bigint_identifiers(self):
        self.assertEqual(parse_production_id("31200507"), 31200507)
        with self.assertRaises(ValueError):
            parse_production_id("not-an-id")
        with self.assertRaises(ValueError):
            parse_production_id(str(2**63))


class ConnectionConfigurationTest(unittest.TestCase):
    def setUp(self):
        self.environment = {
            "POSTGRES_HOST": "lattes-host",
            "POSTGRES_PORT": "5432",
            "POSTGRES_DATABASE": "lattes-db",
            "POSTGRES_USER": "lattes-user",
            "POSTGRES_PASSWORD": "lattes-password",
            "POSTGRES_SUCUPIRA_HOST": "sucupira-host",
            "POSTGRES_SUCUPIRA_PORT": "5433",
            "POSTGRES_SUCUPIRA_DATABASE": "sucupira-db",
            "POSTGRES_SUCUPIRA_USER": "sucupira-user",
            "POSTGRES_SUCUPIRA_PASSWORD": "sucupira-password",
        }

    def test_lattes_environment_is_mapped_to_psycopg2_names(self):
        with patch.dict("os.environ", self.environment, clear=True):
            self.assertEqual(
                _parametros_conexao_postgresql("POSTGRES"),
                {
                    "host": "lattes-host",
                    "port": "5432",
                    "dbname": "lattes-db",
                    "user": "lattes-user",
                    "password": "lattes-password",
                },
            )

    def test_sucupira_connection_uses_its_environment_variables(self):
        with patch.dict("os.environ", self.environment, clear=True), patch(
            "validar_autoria_matches.psycopg2.connect"
        ) as connect:
            conectar_postgresql("POSTGRES_SUCUPIRA", "test-sucupira")

        connect.assert_called_once_with(
            host="sucupira-host",
            port="5433",
            dbname="sucupira-db",
            user="sucupira-user",
            password="sucupira-password",
            application_name="test-sucupira",
            options="-c default_transaction_read_only=on",
        )

    def test_missing_connection_parameter_is_rejected_before_connecting(self):
        environment = {
            key: value
            for key, value in self.environment.items()
            if key != "POSTGRES_SUCUPIRA_PASSWORD"
        }
        with patch.dict("os.environ", environment, clear=True), patch(
            "validar_autoria_matches.psycopg2.connect"
        ) as connect:
            with self.assertRaisesRegex(RuntimeError, "POSTGRES_SUCUPIRA_PASSWORD"):
                conectar_postgresql("POSTGRES_SUCUPIRA")
        connect.assert_not_called()

    def test_first_connection_is_closed_if_second_connection_fails(self):
        lattes = Mock()
        with patch(
            "validar_autoria_matches.conectar_postgresql",
            side_effect=[lattes, RuntimeError("second connection failed")],
        ):
            with self.assertRaisesRegex(RuntimeError, "second connection failed"):
                conectar_bancos()
        lattes.close.assert_called_once_with()


class SecondarySuperiorityTest(unittest.TestCase):
    def candidate(self, production_id, primary, dice):
        common = int(dice is not None and dice > 0)
        metrics = Metrics(
            common=common,
            union=2,
            jaccard=float(dice) if dice is not None else None,
            dice=float(dice) if dice is not None else None,
            overlap=float(dice) if dice is not None else None,
            coverage_lattes=float(dice) if dice is not None else None,
            coverage_sucupira=float(dice) if dice is not None else None,
            status="AUTORIA_PARCIAL" if common else "SEM_AUTORES_COMUNS",
            intersection=("autor",) if common else (),
        )
        exact = Fraction(str(dice)) if dice is not None else None
        return CandidateResult(production_id, {"principal": primary}, metrics, dice_exact=exact)

    def assert_strictly_better(self, primary_score, secondary_score, expected):
        primary = self.candidate(1, True, primary_score)
        secondary = self.candidate(2, False, secondary_score)
        result = avaliar_indicadores_secundarios(primary, [primary, secondary])
        self.assertEqual(result, (expected, False))

    def test_zero_primary_and_positive_secondary(self):
        self.assert_strictly_better(0.0, 0.4, True)

    def test_zero_primary_and_zero_secondary(self):
        self.assert_strictly_better(0.0, 0.0, False)

    def test_positive_secondary_is_strictly_better(self):
        self.assert_strictly_better(0.4, 0.6, True)

    def test_lower_secondary_is_not_strictly_better(self):
        self.assert_strictly_better(0.6, 0.4, False)

    def test_equal_scores_are_not_strictly_better(self):
        self.assert_strictly_better(0.6, 0.6, False)

    def test_unevaluable_primary_uses_separate_indicator(self):
        primary = self.candidate(1, True, None)
        secondary = self.candidate(2, False, 0.6)
        self.assertEqual(
            avaliar_indicadores_secundarios(primary, [primary, secondary]),
            (False, True),
        )

    def test_unavailable_secondary_scores_are_not_strictly_better(self):
        primary = self.candidate(1, True, 0.4)
        secondary = self.candidate(2, False, None)
        self.assertEqual(
            avaliar_indicadores_secundarios(primary, [primary, secondary]),
            (False, False),
        )

    def test_no_secondary_candidates(self):
        primary = self.candidate(1, True, 0.4)
        self.assertEqual(avaliar_indicadores_secundarios(primary, [primary]), (False, False))

    def test_exact_rational_tie_remains_a_tie(self):
        primary = self.candidate(1, True, 0.6)
        secondary = self.candidate(2, False, 0.6)
        self.assertEqual(primary.dice_exact, Fraction(3, 5))
        self.assertEqual(secondary.dice_exact, Fraction(3, 5))
        self.assertEqual(avaliar_indicadores_secundarios(primary, [primary, secondary]), (False, False))

    def test_aggregate_is_propagated_to_csv_json_and_terminal_summary(self):
        group = Grupo("editorial", 2020, 1, 2)
        candidates = [
            {"id_par_validacao": 1, "id_producao": 1, "ano_sucupira": 2020, "diferenca_ano": 0, "principal": True, "etapa": "x", "regra": "x", "nota": 1.0},
            {"id_par_validacao": 2, "id_producao": 2, "ano_sucupira": 2020, "diferenca_ano": 0, "principal": False, "etapa": "x", "regra": "x", "nota": 1.0},
        ]
        with TemporaryDirectory() as directory, patch(
            "validar_autoria_matches.recuperar_artigos_lattes",
            return_value=[{"id_artigo_lattes": 3286, "lattes": "L", "titulo": "editorial"}],
        ), patch(
            "validar_autoria_matches.recuperar_candidatos_sucupira",
            return_value=candidates,
        ), patch(
            "validar_autoria_matches.recuperar_autores_lattes",
            return_value={3286: [{"id": 1, "nome_coautor": "Ana Silva", "nome_citacao": None, "ordem_autoria": 1}]},
        ), patch(
            "validar_autoria_matches.recuperar_autores_sucupira",
            return_value={1: [{"id_pessoa": 1, "nome_autor": "Bruno Costa", "ordem_autoria": 1}], 2: [{"id_pessoa": 2, "nome_autor": "Ana Silva", "ordem_autoria": 1}]},
        ):
            output = StringIO()
            with redirect_stdout(output):
                result = executar_experimento(Mock(), Mock(), [(group, 1, 2, 2)], Path(directory), 10)
                imprimir_resumo(result, Path(directory))

            with (Path(directory) / "resumo_validacao_autoria.csv").open(newline="", encoding="utf-8") as file:
                summary_row = next(csv.DictReader(file))
            json_result = json.loads(json.dumps(result, default=str))

        self.assertEqual(result["articles_secondary_strictly_better"], 1)
        self.assertEqual(summary_row["secundario_estritamente_melhor"], "True")
        self.assertEqual(json_result["articles_secondary_strictly_better"], 1)
        self.assertIn("Secundário com maior concordância: 1", output.getvalue())


if __name__ == "__main__":
    unittest.main()
