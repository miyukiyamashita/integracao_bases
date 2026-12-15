"""Regressões sintéticas do núcleo autoria-v2; nenhum teste acessa produção."""
from __future__ import annotations

import sys
import unittest
import itertools
import random
import json
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
from validar_autoria_matches_v2 import (  # noqa: E402
    STRATEGY_WEIGHTS, AuthorRecord, Config, Group, align_authors, baseline_metrics,
    compare_names, classify_authorship, dry_plan, make_authors, normalize_name,
    publication_metrics, rank_candidates, select_top_groups, parse_production_id,
    v2_exact_only_config, _hungarian_max,
)


def author(name: str | None, citation: str | None = None, record_id: int = 1) -> AuthorRecord:
    full = normalize_name(name)
    citation_rep = normalize_name(citation)
    citation_only = not full.evaluable and citation_rep.evaluable
    return AuthorRecord(record_id, name, citation, None, 1,
                        normalize_name(citation, representation_kind="citation") if citation_only else full,
                        citation_rep,
                        ["CITATION_ONLY"] if citation_only else [],
                        "citation" if citation_only else "full")


class NormalizationTests(unittest.TestCase):
    def test_every_name_representation_has_explicit_provenance(self):
        self.assertEqual(normalize_name("Ana Silva").representation_kind, "full")
        self.assertEqual(normalize_name("SILVA, A.", representation_kind="citation").representation_kind, "citation")
        self.assertEqual(normalize_name(None).representation_kind, "full")

    def test_canonical_punctuation_free_and_original_preserved(self):
        rep = normalize_name("Do Nascimento, Anelise Monteiro")
        self.assertEqual(rep.normalized, "do nascimento anelise monteiro")
        self.assertEqual(rep.original, "Do Nascimento, Anelise Monteiro")
        self.assertEqual(rep.reordered_normalized, "anelise monteiro do nascimento")
        self.assertTrue(rep.comma_surname_first)

    def test_particles_compound_surname_suffix_and_accents(self):
        rep = normalize_name("  João d'Ávila-Silva Filho  ")
        self.assertEqual(rep.normalized, "joao d avila silva filho")
        self.assertIn("filho", rep.surname_tokens)
        self.assertIn("d", rep.tokens)

    def test_whitespace_short_names_and_missing_values(self):
        self.assertEqual(normalize_name("Maria   da   Silva").normalized, "maria da silva")
        self.assertFalse(normalize_name(None).evaluable)
        self.assertFalse(normalize_name("").evaluable)
        self.assertFalse(normalize_name("Silva").evaluable)

    def test_citation_punctuation_and_token_multiplicity(self):
        rep = normalize_name("SILVA, J. A.")
        self.assertEqual(rep.normalized, "silva j a")
        self.assertEqual(rep.tokens.count("a"), 1)
        self.assertNotEqual(normalize_name("Ana Silva Ana").tokens,
                            normalize_name("Ana Silva").tokens)


class NameMatchingTests(unittest.TestCase):
    def test_machine_readable_name_contract(self):
        contract_path = Path(__file__).parent / "fixtures" / "autoria_v2_name_contract.json"
        cases = json.loads(contract_path.read_text(encoding="utf-8"))
        for case in cases:
            with self.subTest(case=case["id"]):
                evidence = compare_names(normalize_name(case["left"]), normalize_name(case["right"]))
                self.assertEqual(evidence.eligible, case["expected_eligible"])
                self.assertEqual(evidence.strategy, case["expected_strategy"])
                if "expected_weight" in case:
                    self.assertEqual(evidence.score, case["expected_weight"])
                if "expected_conflict" in case:
                    self.assertIn(case["expected_conflict"], evidence.conflicts)

    def test_exact_normalized_equality(self):
        evidence = compare_names(normalize_name("João Antônio da Silva"), normalize_name("JOAO ANTONIO DA SILVA"))
        self.assertEqual(evidence.strategy, "exact")
        self.assertEqual(evidence.score, STRATEGY_WEIGHTS["exact"])

    def test_surname_inversion_is_structural_not_punctuation_sorting(self):
        evidence = compare_names(normalize_name("João Antônio da Silva"), normalize_name("Silva, João Antônio da"))
        self.assertEqual(evidence.strategy, "surname_inversion")
        self.assertIn("surname_inversion", evidence.applicable_strategies)

    def test_token_reordering_and_multiplicity_are_conservative(self):
        evidence = compare_names(normalize_name("Maria Eduarda Santos"), normalize_name("Santos, Eduarda Maria"))
        self.assertTrue(evidence.eligible)
        self.assertIn(evidence.strategy, {"surname_inversion", "token"})
        self.assertFalse(compare_names(normalize_name("Ana Silva Ana"), normalize_name("Ana Silva")).eligible)

    def test_abbreviation_without_citation(self):
        evidence = compare_names(normalize_name("João Antônio da Silva"), normalize_name("João A. da Silva"))
        self.assertEqual(evidence.strategy, "abbreviation")
        self.assertEqual(evidence.score, STRATEGY_WEIGHTS["abbreviation"])

    def test_exact_citation_name_agreement(self):
        evidence = compare_names(normalize_name("João Antônio da Silva"), normalize_name("Silva, J. A."),
                                 citation=normalize_name("SILVA, J. A."))
        self.assertEqual(evidence.strategy, "citation")
        self.assertEqual(evidence.score, STRATEGY_WEIGHTS["citation"])

    def test_simultaneous_citation_and_abbreviation_preserves_both(self):
        evidence = compare_names(normalize_name("João Antônio da Silva"), normalize_name("Silva, J. A."),
                                 citation=normalize_name("SILVA, J. A."))
        self.assertIn("citation", evidence.applicable_strategies)
        self.assertIn("abbreviation", evidence.applicable_strategies)
        self.assertEqual(len([evidence]), 1)

    def test_citation_only_author_can_be_evaluated(self):
        authors = make_authors([{"record_id": 1, "name": None, "citation": "SILVA, J. A.", "order": 1}], False)
        self.assertEqual(len(authors), 1)
        evidence = compare_names(authors[0].rep, normalize_name("João Antônio Silva"), citation=authors[0].citation_rep)
        self.assertTrue(evidence.eligible)

    def test_weak_citation_is_not_high_confidence(self):
        evidence = compare_names(normalize_name("João Silva"), normalize_name("João Silva"),
                                 citation=normalize_name("J. Silva"))
        self.assertEqual(evidence.strategy, "exact")
        weak = compare_names(normalize_name("J. Silva"), normalize_name("João Silva"))
        self.assertFalse(weak.eligible)

    def test_full_name_conflict_cannot_be_overridden_by_citation(self):
        evidence = compare_names(normalize_name("João Antônio Silva"), normalize_name("José Alberto Silva"),
                                 citation=normalize_name("SILVA, J. A."))
        self.assertFalse(evidence.eligible)
        self.assertIn("CONFLICTING_GIVEN_NAMES", evidence.conflicts)

    def test_fuzzy_spelling_and_false_positive_guards(self):
        self.assertEqual(compare_names(normalize_name("Carlos Roberto Lima"), normalize_name("Carlos Roberto Lyma")).strategy, "approximate")
        self.assertFalse(compare_names(normalize_name("João Silva"), normalize_name("José Silva")).eligible)
        self.assertFalse(compare_names(normalize_name("J. Silva"), normalize_name("João Silva")).eligible)
        self.assertFalse(compare_names(normalize_name("Carlos Lima"), normalize_name("Carlos Lima Filho")).eligible)

    def test_abbreviation_preserves_order_and_rejects_conflicting_full_given_name(self):
        self.assertTrue(compare_names(normalize_name("João Antônio Silva"), normalize_name("João A. Silva")).eligible)
        self.assertTrue(compare_names(normalize_name("João Antônio Silva"), normalize_name("J. A. Silva")).eligible)
        self.assertFalse(compare_names(normalize_name("João Antônio Silva"), normalize_name("José A. Silva")).eligible)
        self.assertFalse(compare_names(normalize_name("João Antônio Silva"), normalize_name("J. B. Silva")).eligible)

    def test_weak_identical_initial_names_are_not_exact_full_name_evidence(self):
        evidence = compare_names(normalize_name("J. Silva"), normalize_name("J. Silva"))
        self.assertFalse(evidence.eligible)
        self.assertNotEqual(evidence.score, STRATEGY_WEIGHTS["exact"])

        multi_initial = compare_names(normalize_name("J. A. Silva"), normalize_name("J. A. Silva"))
        self.assertFalse(multi_initial.eligible)

    def test_citation_representation_direct_equality_has_a_score(self):
        evidence = compare_names(normalize_name("SILVA, J. A.", representation_kind="citation"),
                                 normalize_name("SILVA, J. A.", representation_kind="citation"))
        self.assertTrue(evidence.eligible)
        self.assertEqual(evidence.strategy, "citation")
        self.assertEqual(evidence.score, STRATEGY_WEIGHTS["citation"])

    def test_disabled_citation_does_not_fallback_to_abbreviation(self):
        evidence = compare_names(
            normalize_name("SILVA, J. A.", representation_kind="citation"),
            normalize_name("SILVA, J. A.", representation_kind="citation"),
            config=Config(citation=False),
        )
        self.assertFalse(evidence.eligible)

    def test_duplicate_tokens_do_not_create_surname_inversion(self):
        evidence = compare_names(normalize_name("Ana Maria Maria Silva"), normalize_name("Ana Ana Maria Silva"))
        self.assertFalse(evidence.eligible)


class AlignmentTests(unittest.TestCase):
    def test_one_to_one_and_unmatched_authors(self):
        left = [author("Ana Silva", record_id=1), author("Ana Beatriz Silva", record_id=2)]
        right = [author("Ana Silva", record_id=10)]
        alignments, _ = align_authors(left, right)
        self.assertEqual(len(alignments), 1)
        self.assertEqual(len({a.left_index for a in alignments}), 1)
        self.assertEqual(len({a.right_index for a in alignments}), 1)

    def test_hungarian_beats_greedy_for_small_matrix(self):
        self.assertEqual(_hungarian_max([[.90, .80], [.85, 0.0]]), [1, 0])

    def test_hungarian_matches_exhaustive_reference_only_for_tiny_matrices(self):
        rng = random.Random(20261201)
        for _ in range(5):
            matrix = [[round(rng.random(), 3) for _ in range(3)] for _ in range(3)]
            assignment = _hungarian_max(matrix)
            actual = sum(matrix[i][j] for i, j in enumerate(assignment))
            expected = max(sum(matrix[i][j] for i, j in enumerate(permutation))
                           for permutation in itertools.permutations(range(3)))
            self.assertAlmostEqual(actual, expected)

    def test_rejected_edges_and_all_zero_matrix(self):
        alignments, _ = align_authors([author("João Silva")], [author("José Silva")])
        self.assertEqual(alignments, [])
        self.assertEqual(_hungarian_max([[0.0, 0.0], [0.0, 0.0]]), [0, 1])

    def test_equal_name_rows_are_not_silently_collapsed(self):
        rows = [{"record_id": 1, "name": "Ana Silva", "citation": None, "order": 1},
                {"record_id": 2, "name": "Ana Silva", "citation": None, "order": 2}]
        self.assertEqual(len(make_authors(rows, False)), 2)


class MetricsTests(unittest.TestCase):
    def test_all_publication_metrics_and_bounds(self):
        result = publication_metrics([author("Ana Silva"), author("Bruno Costa")],
                                     [author("Ana Silva"), author("Bruno Costa")])
        self.assertEqual(result["classification"], "AUTORIA_IDENTICA")
        self.assertEqual((result["m"], result["dice"], result["weighted_dice"], result["jaccard"], result["overlap"]), (2, 1.0, 1.0, 1.0, 1.0))
        for key in ("dice", "weighted_dice", "jaccard", "overlap", "coverage_lattes", "coverage_sucupira"):
            self.assertGreaterEqual(result[key], 0.0)
            self.assertLessEqual(result[key], 1.0)

    def test_missing_authorship_is_null_not_zero(self):
        result = publication_metrics([], [author("Ana Silva")])
        self.assertIsNone(result["dice"])
        self.assertEqual(result["classification"], "AUTORIA_INSUFICIENTE")

    def test_approximate_complete_alignment_is_not_exact_equality(self):
        result = publication_metrics([author("Carlos Roberto Lima")], [author("Carlos Roberto Lyma")])
        self.assertEqual(result["classification"], "AUTORIA_IDENTICA")
        self.assertFalse(result["exact_authorship_equality"])
        self.assertEqual(result["evidence_strength"], "approximate_or_abbreviated")

    def test_v1_set_baseline_differs_from_v2_one_to_one_duplicates(self):
        left = [author("Ana Silva", record_id=1), author("Ana Silva", record_id=2)]
        right = [author("Ana Silva", record_id=3)]
        self.assertEqual(baseline_metrics(left, right)["baseline_classification"], "AUTORIA_IDENTICA")
        self.assertEqual(publication_metrics(left, right)["classification"], "AUTORIA_CONTIDA")


class RankingTests(unittest.TestCase):
    def rows(self):
        base = {"m": 1, "weighted_dice": .5, "dice": .5, "coverage_lattes": 1., "coverage_sucupira": .5}
        return [{**base, "production_id": 2, "principal_original": True}, {**base, "production_id": 1, "principal_original": False}]

    def test_ties_have_same_scientific_rank_and_deterministic_order(self):
        ranked = rank_candidates(self.rows())
        self.assertEqual([r["production_id"] for r in ranked], [1, 2])


        self.assertEqual([r["candidate_rank"] for r in ranked], [1, 1])
        self.assertTrue(all(r["best_positive"] for r in ranked))

    def test_ranking_is_independent_of_input_and_provenance(self):
        first = rank_candidates(self.rows())
        changed = [{**row, "principal_original": not row["principal_original"]} for row in reversed(self.rows())]
        second = rank_candidates(changed)
        self.assertEqual([(r["candidate_rank"], r["best_positive"]) for r in first], [(r["candidate_rank"], r["best_positive"]) for r in second])

    def test_different_scores_dense_rank_and_margin(self):
        rows = [{"production_id": 1, "m": 2, "weighted_dice": .8, "dice": .8, "coverage_lattes": 1., "coverage_sucupira": .8},
                {"production_id": 2, "m": 1, "weighted_dice": .4, "dice": .5, "coverage_lattes": .5, "coverage_sucupira": 1.}]
        ranked = rank_candidates(rows)
        self.assertEqual([r["candidate_rank"] for r in ranked], [1, 2])
        self.assertAlmostEqual(ranked[0]["score_margin"], .4)

    def test_zero_and_missing_candidates_are_not_best(self):
        rows = [{"production_id": 1, "m": 0, "weighted_dice": 0., "dice": 0., "coverage_lattes": 0., "coverage_sucupira": 0.},
                {"production_id": 2, "m": 0, "weighted_dice": None, "dice": None, "coverage_lattes": None, "coverage_sucupira": None}]
        self.assertFalse(any(row["best_positive"] for row in rank_candidates(rows)))


class RetrievalContractTests(unittest.TestCase):
    def test_production_id_conversion_validates_bigint_text(self):
        self.assertEqual(parse_production_id("00042"), 42)
        with self.assertRaises(ValueError): parse_production_id(None)
        with self.assertRaises(ValueError): parse_production_id("abc")
        with self.assertRaises(ValueError): parse_production_id("9223372036854775808")

    def test_exact_only_configuration_disables_advanced_strategies(self):
        config = v2_exact_only_config()
        self.assertTrue(config.exact)
        self.assertFalse(config.inversion)
        self.assertFalse(config.tokens)
        self.assertFalse(config.abbreviations)
        self.assertFalse(config.citation)
        self.assertFalse(config.approximate)


class IntegrityTests(unittest.TestCase):
    def test_top_selection_and_cartesian_limit(self):
        rows = [{"title": "b", "year": 2020, "article_id": 1, "production_id": 1},
                {"title": "b", "year": 2020, "article_id": 2, "production_id": 1},
                {"title": "b", "year": 2020, "article_id": 1, "production_id": 2},
                {"title": "a", "year": 2020, "article_id": 3, "production_id": 3}]
        self.assertEqual(select_top_groups(rows, 1), [Group("b", 2020)])
        self.assertTrue(dry_plan([Group("b", 2020)], {Group("b", 2020): (2, 2)}, 3)["exceeds_limit"])

    def test_classification_boundaries(self):
        self.assertEqual(classify_authorship(0, 1, 0), "AUTORIA_INSUFICIENTE")
        self.assertEqual(classify_authorship(2, 3, 2), "AUTORIA_CONTIDA")
        self.assertEqual(classify_authorship(2, 2, 0), "SEM_AUTORES_COMUNS")


if __name__ == "__main__":
    unittest.main()
