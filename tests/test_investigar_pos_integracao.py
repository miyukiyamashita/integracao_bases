from __future__ import annotations

import csv
import sys
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
from investigar_pos_integracao import (  # noqa: E402
    compare_field, detail_fields, extract_dois, load_inputs, normalize_lattes,
    owner_fields, production_record, split_issn_periodico, validate_orcid,
    validate_lattes,
    fetch_database, lattes_record, normalize_orcid, pair_evidence, parse_int,
    run, summarize, write_csv,
)

LOCAL_INPUT = Path(__file__).parents[1] / "resultados/investigacao_pos_integracao/editorial_2020"
LOCAL_INPUT_AVAILABLE = all((LOCAL_INPUT / f"{name}.csv").is_file() for name in (
    "artigos_sem_concordancia", "autores_lattes_sem_concordancia",
    "pares_sem_concordancia", "autores_sucupira_candidatos"))


class InvestigatorTests(unittest.TestCase):
    def test_doi_from_provided_url(self):
        found = extract_dois({"url": "[doi:10.47694/issn.2674-7758.v2.i6.2020.0102]"})
        self.assertEqual(found[0]["doi"], "10.47694/issn.2674-7758.v2.i6.2020.0102")

    def test_conflicting_dois_are_retained(self):
        found = extract_dois({"doi_dedicado": "10.1000/a", "url": "doi:10.1000/b"})
        self.assertEqual({x["doi"] for x in found}, {"10.1000/a", "10.1000/b"})

    def test_placeholder_and_unexpected_json_helpers_are_conservative(self):
        self.assertEqual(compare_field("-", "x"), "AUSENTE_LATTES")
        self.assertEqual(compare_field("x", "-"), "AUSENTE_SUCUPIRA")
        self.assertEqual(compare_field("-", "-"), "AUSENTE_AMBOS")
        self.assertEqual(detail_fields({"detalhamento": {}})[1], ["detalhamento_nao_array"])
        self.assertEqual(detail_fields({"detalhamento": [{"item": "Volume", "valor": "1"},
                                                            {"item": "Volume", "valor": "2"}]})[1],
                         ["rotulo_duplicado:volume", "valores_conflitantes:volume"])

    def test_bigint_suffix_does_not_lose_precision(self):
        self.assertEqual(parse_int("9223372036854775807.0", "id"), 9223372036854775807)
        self.assertEqual(parse_int("-9007199254740993.000", "id"), -9007199254740993)
        with self.assertRaises(ValueError):
            parse_int("123.5", "id")

    def test_sql_article_ids_are_int_and_curriculum_ids_are_strings(self):
        connection = Mock()
        cursor = Mock(description=[("id",)])
        cursor.fetchall.return_value = []
        connection.cursor.return_value = nullcontext(cursor)
        data = {"artigos_sem_concordancia": [{"id_artigo_lattes": "9223372036854775807.0", "lattes": "0094621110371744"}],
                "pares_sem_concordancia": [{"id_producao": "7"}]}
        with patch("investigar_pos_integracao.connect", return_value=connection), patch("dotenv.load_dotenv"):
            fetch_database(data)
        calls = cursor.execute.call_args_list
        self.assertEqual(calls[0].args[1], ([9223372036854775807],))
        self.assertIsInstance(calls[0].args[1][0][0], int)
        self.assertEqual(calls[1].args[1], (["0094621110371744"],))

    def test_orcid_does_not_remove_arbitrary_characters(self):
        for value in ("garbage", "abc0000-0002-1825-0097", "0000/0002/1825/0097", "0000-0002-1825-0097?x=1", "0000000218250097/"):
            with self.subTest(value=value):
                self.assertEqual(validate_orcid(value), "MALFORMADO")
        self.assertEqual(normalize_orcid("https://orcid.org/0000-0002-1694-233x"), "000000021694233X")
        self.assertEqual(validate_orcid("0000000218250097"), "VALIDO")
        self.assertEqual(validate_lattes("0000000000000000"), "MALFORMADO")
        self.assertEqual(validate_lattes("1111111111111111"), "MALFORMADO")

    def test_duplicate_doi_labels_keep_values_and_provenance(self):
        dados = {"detalhamento": [{"item": "Número do DOI", "valor": "10.1000/a"},
                                  {"item": "Número do DOI", "valor": "10.1000/b"}]}
        record = production_record({"id": 1, "dados": dados})
        self.assertEqual(record["original_doi_dedicado"], ["10.1000/a", "10.1000/b"])
        self.assertEqual(record["doi_candidatos_normalizados"], "10.1000/a|10.1000/b")
        self.assertTrue(record["doi_conflitante"])
        self.assertEqual(record["dados_original"], dados)
        self.assertEqual([x["occurrence"] for x in record["doi_proveniencia"]], [1, 2])
        self.assertEqual(record["detalhamento_proveniencia"][1]["indice"], 1)
        dados["detalhamento"][1]["valor"] = "10.1000/a"
        repeated = production_record({"dados": dados})
        self.assertFalse(repeated["doi_conflitante"])
        self.assertEqual(len(repeated["doi_proveniencia"]), 2)

    def test_conflicting_non_doi_metadata_is_not_reduced_to_first_value(self):
        record = production_record({"dados": {"detalhamento": [
            {"item": "Volume", "valor": "1"}, {"item": "Volume", "valor": "2"}]}})
        self.assertEqual(record["original_volume"], ["1", "2"])
        self.assertEqual(record["volume_normalizado"], "")
        row = pair_evidence([{"id_artigo_lattes": "1", "id_producao": "7"}],
                            {"1": {"volume": "1"}}, {7: record}, {}, {})[0]
        self.assertEqual(row["status_volume"], "CONFLITANTE")

    def test_publication_year_is_a_valid_date_not_reference_year(self):
        for date_value in ("2021-02-28", "28/02/2021", "2021-02-28T12:00:00Z"):
            record = production_record({"id": 7, "ano": 2019, "dados": {
                "dataPublicacao": date_value, "anoBase": 2020}})
            self.assertEqual(record["ano_publicacao"], 2021)
            row = pair_evidence([{"id_artigo_lattes": "1", "id_producao": "7"}],
                                {"1": {"ano_normalizado": 2021}}, {7: record}, {}, {})[0]
            self.assertEqual(row["status_ano_publicacao"], "IGUAL")
            self.assertEqual(row["status_ano_relacional"], "DIFERENTE")
            self.assertEqual(row["status_ano_referencia"], "DIFERENTE")
        self.assertEqual(production_record({"dados": {"anoBase": 2020}})["data_publicacao_status"], "AUSENTE")
        self.assertEqual(production_record({"dados": {"dataPublicacao": "2021-02-30"}})["data_publicacao_status"], "MALFORMADO")

    def test_malformed_bibliography_and_conflicts_on_both_sides(self):
        left = lattes_record({"doi": "bad doi", "doi_normalizado": "", "issn": "bad issn"})
        right = production_record({"dados": {"detalhamento": [
            {"item": "Número do DOI", "valor": "bad doi"},
            {"item": "ISSN / Título do periódico", "valor": "(bad issn) Revista"}]}})
        row = pair_evidence([{"id_artigo_lattes": "1", "id_producao": "7"}], {"1": left}, {7: right}, {}, {})[0]
        self.assertEqual(row["status_doi"], "INVALIDO")
        self.assertEqual(row["status_issn"], "INVALIDO")
        self.assertEqual(compare_field("bad doi", None, "doi"), "INVALIDO")
        self.assertEqual(compare_field(None, "bad issn", "issn"), "INVALIDO")
        for combined in ("1234-567Z Revista", "ISSN: malformed Revista"):
            invalid_record = production_record({"dados": {"detalhamento": [
                {"item": "ISSN / Título do periódico", "valor": combined}]}})
            self.assertEqual(invalid_record["issn_status"], "MALFORMADO")
        left = lattes_record({"doi": "10.1000/a", "doi_normalizado": "10.1000/b"})
        self.assertTrue(left["doi_conflitante"])
        self.assertEqual(left["doi_candidatos_normalizados"], "10.1000/a|10.1000/b")
        row = pair_evidence([{"id_artigo_lattes": "1", "id_producao": "7"}], {"1": left}, {7: right}, {}, {})[0]
        self.assertEqual(row["status_doi"], "CONFLITANTE")

    def test_ambiguous_shared_lattes_is_not_reliable_positive_evidence(self):
        lattes = "0094621110371744"
        author = {"id_pessoa": 5, "perfil_lattes": lattes, "lattes_status": "VALIDO", "lattes_ambiguo_universo": True}
        row = pair_evidence([{"id_artigo_lattes": "1", "id_producao": "7"}],
                            {"1": {"lattes": lattes}}, {}, {7: [author]}, {})[0]
        self.assertTrue(row["compartilha_lattes_titular"])
        self.assertFalse(row["compartilha_lattes_titular_nao_ambiguo"])
        self.assertFalse(row["evidencia_identidade_pesquisador"])
        self.assertFalse(row["evidencia_positiva"])

    def test_cross_identifier_conflicts_are_explicit(self):
        lattes = "0094621110371744"
        owner = owner_fields({"lattes": lattes, "dados": {"DADOS-GERAIS": {"@ORCID-ID": "0000-0002-1825-0097"}}})
        author = {"perfil_lattes": lattes, "lattes_status": "VALIDO", "orcid": "0000-0002-1694-233X"}
        row = pair_evidence([{"id_artigo_lattes": "1", "id_producao": "7"}],
                            {"1": {"lattes": lattes}}, {}, {7: [author]}, {lattes: owner})[0]
        self.assertTrue(row["conflito_orcid_titular"])
        self.assertFalse(row["evidencia_identidade_pesquisador"])
        author["perfil_lattes"] = "1234567890123456"
        author["orcid"] = owner["orcid_original"]
        row = pair_evidence([{"id_artigo_lattes": "1", "id_producao": "7"}],
                            {"1": {"lattes": lattes}}, {}, {7: [author]}, {lattes: owner})[0]
        self.assertTrue(row["conflito_lattes_titular"])

    def test_ambiguous_orcid_is_shared_but_not_reliable(self):
        lattes = "0094621110371744"
        owner = owner_fields({"lattes": lattes, "dados": {"DADOS-GERAIS": {"@ORCID-ID": "0000-0002-1825-0097"}}})
        author = {"orcid": owner["orcid_original"], "orcid_ambiguo_universo": True}
        row = pair_evidence([{"id_artigo_lattes": "1", "id_producao": "7"}],
                            {"1": {"lattes": lattes}}, {}, {7: [author]}, {lattes: owner})[0]
        self.assertTrue(row["compartilha_orcid_titular"])
        self.assertFalse(row["compartilha_orcid_titular_nao_ambiguo"])
        self.assertFalse(row["evidencia_positiva"])

    def test_csv_union_has_deterministic_columns(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "rows.csv"
            write_csv(target, [{"b": 1}, {"a": 2, "c": [3]}])
            with target.open() as handle:
                reader = csv.DictReader(handle)
                self.assertEqual(reader.fieldnames, ["a", "b", "c"])
                self.assertEqual(list(reader)[1]["c"], "[3]")

    def test_journal_agreement_alone_is_complementary(self):
        pair = {"id_artigo_lattes": "1", "id_producao": "7"}
        row = pair_evidence([pair], {"1": {"issn_normalizado": "2674-7758", "periodico_normalizado": "Revista"}},
                            {7: production_record({"dados": {"detalhamento": [
                                {"item": "ISSN / Título do periódico", "valor": "(2674-7758) Revista"}]}})}, {}, {})[0]
        self.assertTrue(row["evidencia_complementar_periodico"])
        self.assertFalse(row["evidencia_positiva"])
        with tempfile.TemporaryDirectory() as directory:
            summary = summarize([row], [{"id_artigo_lattes": "1"}], {}, Path(directory))
        self.assertEqual(summary["artigos_com_evidencia_positiva"], 0)
        self.assertEqual(summary["artigos_sem_evidencia_positiva"], 1)

    def test_summary_coverage_recovery_ambiguity_and_overlapping_evidence(self):
        pairs = [{"id_artigo_lattes": "1", "id_producao": "7", "status_doi": "IGUAL",
                  "evidencia_identidade_pesquisador": True, "compartilha_lattes_titular": True,
                  "compartilha_orcid_titular": True, "compartilha_lattes_e_orcid_titular": True},
                 {"id_artigo_lattes": "2", "id_producao": "8", "status_doi": "CONFLITANTE",
                  "status_issn": "IGUAL", "status_periodico": "IGUAL"}]
        articles = [{"id_artigo_lattes": str(i)} for i in (1, 2, 3, 1)]
        author = {"id_pessoa": 5, "perfil_lattes": "0094621110371744", "lattes_status": "VALIDO",
                  "orcid_status": "AUSENTE", "lattes_ambiguo_universo": True}
        db = {"lattes": [{"id": 1, "doi": "10.1000/a"},
                         {"id": 2, "doi": "10.1000/a", "doi_normalizado": "10.1000/b"}],
              "productions": [{"id": 7, "dados": {"detalhamento": [{"item": "URL", "valor": "https://doi.org/10.1000/a"}]}},
                              {"id": 8, "dados": {"detalhamento": [
                                  {"item": "Número do DOI", "valor": "10.1000/a"},
                                  {"item": "Número do DOI", "valor": "10.1000/b"}]}}],
              "authors": [author, author, {**author, "id_pessoa": 6}],
              "ambiguity": [{"perfil_lattes": author["perfil_lattes"], "qtd_pessoas": 2}]}
        with tempfile.TemporaryDirectory() as directory:
            summary = summarize(pairs, articles, db, Path(directory))
        self.assertEqual(summary["cobertura_metadados"]["lattes"]["encontrados"], 2)
        self.assertEqual(summary["artigos"], 3)
        self.assertEqual(summary["cobertura_metadados"]["lattes"]["ausentes"], 1)
        self.assertEqual(summary["doi_recuperacao"]["sucupira"]["sem_campo_primario_valido"], 1)
        self.assertEqual(summary["doi_recuperacao"]["lattes"]["sem_campo_primario_valido"], 1)
        self.assertEqual(summary["doi_conflitantes"], {"lattes": 1, "sucupira": 1})
        self.assertEqual(summary["evidencias_por_par"]["bibliografica_forte"], 1)
        self.assertEqual(summary["evidencias_por_par"]["identidade_pesquisador"], 1)
        self.assertEqual(summary["evidencias_por_par"]["qualquer_positiva"], 1)
        self.assertEqual(summary["artigos_com_evidencia_positiva"], 1)
        self.assertEqual(summary["artigos_sem_evidencia_positiva"], 2)
        self.assertEqual(summary["artigos_compartilham_lattes_e_orcid_validos"], 1)
        self.assertEqual(summary["linhas_autoria_sucupira"], 3)
        self.assertEqual(summary["pesquisadores_distintos_sucupira"], 2)
        self.assertEqual(summary["identificadores_ambiguos_universo"]["lattes"], {
            "identificadores_distintos": 1, "linhas_autoria": 3, "pesquisadores_distintos": 2})

    @unittest.skipUnless(LOCAL_INPUT_AVAILABLE, "recorte local de pesquisa não distribuído no repositório")
    def test_all_input_pairs_survive_export_with_database_retrieval_mocked(self):
        source = Path(__file__).parents[1] / "resultados/investigacao_pos_integracao/editorial_2020"
        original = load_inputs(source)["pares_sem_concordancia"]
        empty_db = {key: [] for key in ("lattes", "owners", "productions", "authors", "ambiguity", "orcid_ambiguity")}
        with tempfile.TemporaryDirectory() as directory, patch("investigar_pos_integracao.fetch_database", return_value=empty_db) as fetch:
            output = Path(directory) / "new"
            summary = run(source, output)
            with (output / "evidencias_por_par.csv").open() as handle:
                exported = list(csv.DictReader(handle))
            self.assertEqual(summary["pares"], 23220)
            self.assertTrue(summary["pares_preservados"])
            self.assertEqual(len(exported), 23220)
            self.assertEqual([{key: row[key] for key in original[0]} for row in exported], original)
            self.assertTrue(all(row["metadado_lattes_encontrado"] == "False" for row in exported))
            with self.assertRaises(FileExistsError):
                run(source, output)
            fetch.assert_called_once()

    def test_run_marks_global_identifier_ambiguity_and_keeps_owner_separate(self):
        lattes = "0094621110371744"
        data = {"artigos_sem_concordancia": [{"id_artigo_lattes": "1.0", "lattes": lattes}],
                "pares_sem_concordancia": [{"id_artigo_lattes": "1.0", "id_producao": "7", "status_autoria": "SEM_CONCORDANCIA"}],
                "autores_lattes_sem_concordancia": [], "autores_sucupira_candidatos": []}
        db = {"lattes": [{"id": 1, "lattes": lattes}], "productions": [{"id": 7, "dados": {}}],
              "owners": [{"lattes": lattes, "dados": {"DADOS-GERAIS": {"@ORCID-ID": "0000-0002-1825-0097"}}}],
              "authors": [{"id_producao": 7, "id_pessoa": 5, "perfil_lattes": lattes, "orcid": "0000000218250097"}],
              "ambiguity": [{"perfil_lattes": lattes, "qtd_pessoas": 2}],
              "orcid_ambiguity": [{"orcid": "0000000218250097", "qtd_pessoas": 2}]}
        with tempfile.TemporaryDirectory() as directory, patch("investigar_pos_integracao.load_inputs", return_value=data), patch("investigar_pos_integracao.fetch_database", return_value=db):
            summary = run(Path("unused"), Path(directory))
        self.assertEqual(summary["evidencias_por_par"]["sharing_owner_lattes"], 1)
        self.assertEqual(summary["evidencias_por_par"]["sharing_owner_orcid"], 1)
        self.assertEqual(summary["evidencias_por_par"]["identidade_pesquisador"], 0)
        self.assertEqual(summary["artigos_com_evidencia_positiva"], 0)

    def test_issn_title_extraction(self):
        self.assertEqual(split_issn_periodico("(2674-7758) ESCRITAS DO TEMPO"), ("2674-7758", "ESCRITAS DO TEMPO"))

    def test_leading_zeros_and_lattes_format(self):
        self.assertEqual(normalize_lattes("0094621110371744"), "0094621110371744")
        self.assertEqual(validate_lattes("0094621110371744"), "VALIDO")
        self.assertEqual(validate_lattes("94621110371744"), "MALFORMADO")

    def test_orcid_checksum(self):
        self.assertEqual(validate_orcid("https://orcid.org/0000-0002-1825-0097"), "VALIDO")
        self.assertEqual(validate_orcid("0000-0002-1825-0098"), "MALFORMADO")
        self.assertEqual(validate_orcid("-"), "AUSENTE")

    def test_owner_identifier_is_not_copied_to_coauthors(self):
        owner = owner_fields({"lattes": "0094621110371744", "dados": {"DADOS-GERAIS": {
            "@ORCID-ID": "0000-0002-1825-0097", "@NOME-COMPLETO": "Titular"}}})
        self.assertEqual(owner["lattes"], "0094621110371744")
        self.assertEqual(owner["orcid_status"], "VALIDO")
        self.assertNotIn("id_pessoa", owner)

    def test_production_record_flags_conflicting_dois_and_id_relationship(self):
        record = production_record({"id": 7, "ano": 2020, "dados": {
            "idProducao": 7, "detalhamento": [
                {"item": "Número do DOI", "valor": "10.1000/a"},
                {"item": "URL", "valor": "doi:10.1000/b"},
                {"item": "ISSN / Título do periódico", "valor": "(2674-7758) Revista"}]}})
        self.assertTrue(record["doi_conflitante"])
        self.assertEqual(record["issn_normalizado"], "2674-7758")
        self.assertEqual(record["id_producao_json"], 7)

    @unittest.skipUnless(LOCAL_INPUT_AVAILABLE, "recorte local de pesquisa não distribuído no repositório")
    def test_pair_preservation_and_referential_integrity(self):
        source = Path(__file__).parents[1] / "resultados/investigacao_pos_integracao/editorial_2020"
        data = load_inputs(source)
        self.assertEqual(len(data["pares_sem_concordancia"]), 23220)
        self.assertEqual(len({(r["id_artigo_lattes"], r["id_producao"]) for r in data["pares_sem_concordancia"]}), 23220)

    def test_synthetic_csv_fixture_is_self_contained_and_preserves_export(self):
        source = Path(__file__).parent / "fixtures/pos_integracao"
        original = load_inputs(source)["pares_sem_concordancia"]
        self.assertEqual(len(original), 3)
        empty_db = {key: [] for key in ("lattes", "owners", "productions", "authors", "ambiguity", "orcid_ambiguity")}
        with tempfile.TemporaryDirectory() as directory, patch("investigar_pos_integracao.fetch_database", return_value=empty_db):
            output = Path(directory) / "synthetic"
            summary = run(source, output)
            with (output / "evidencias_por_par.csv").open() as handle:
                exported = list(csv.DictReader(handle))
        self.assertEqual(summary["pares"], 3)
        self.assertTrue(summary["pares_preservados"])
        self.assertEqual([{key: row[key] for key in original[0]} for row in exported], original)


if __name__ == "__main__":
    unittest.main()
