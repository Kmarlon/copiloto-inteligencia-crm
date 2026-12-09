from __future__ import annotations

import unittest

from src.api import normalize_selected_resorts, parse_allowed_resorts, resolve_effective_resorts
from src.config import Settings
from src.gemini_service import (
    _supports_thinking_config,
    has_write_intent,
    parse_llm_json,
    resolve_llm_provider,
    resolve_openrouter_model,
    strip_sql_comments,
)
from src.sql_guard import (
    SQLValidationError,
    apply_pii_policy,
    sanitize_rows_for_llm,
    validate_and_enforce_sql,
)


class TestCopilotSqlGuard(unittest.TestCase):
    def test_valid_select_appends_limit(self) -> None:
        sql = "SELECT unidade_resort, COUNT(*) AS total FROM crm_opera.vw_crm_hospede_360 GROUP BY 1;"
        validated = validate_and_enforce_sql(sql, max_rows=200)
        self.assertTrue(validated.endswith("LIMIT 200"))
        self.assertNotIn(";", validated)

    def test_valid_select_with_portuguese_quoted_aliases(self) -> None:
        sql = (
            'SELECT nome_completo AS "Nome do Hóspede", '
            'SUM(valor_reserva) AS "Valor Total do SPA" '
            "FROM crm_opera.vw_crm_hospede_360 "
            "WHERE utilizou_spa = 'Sim' GROUP BY 1 LIMIT 50;"
        )
        validated = validate_and_enforce_sql(sql, max_rows=200)
        self.assertIn('"Nome do Hóspede"', validated)
        self.assertIn("LIMIT 50", validated)

    def test_valid_select_with_extract_from(self) -> None:
        sql = (
            "SELECT EXTRACT(DOW FROM v.data_compra) AS dia_semana, COUNT(*) AS qtd "
            "FROM crm_opera.vw_crm_hospede_360 v "
            "WHERE EXTRACT(YEAR FROM v.data_compra) = EXTRACT(YEAR FROM CURRENT_DATE) "
            "GROUP BY 1 LIMIT 20"
        )
        validated = validate_and_enforce_sql(sql, max_rows=200)
        self.assertIn("EXTRACT(DOW FROM v.data_compra)", validated)
        self.assertIn("LIMIT 20", validated)

    def test_valid_select_with_nested_extract_and_lateral_unnest(self) -> None:
        sql = (
            "SELECT exp.nome_exp, COUNT(*) AS qtd "
            "FROM crm_opera.fato_reserva_consumo f "
            "CROSS JOIN LATERAL UNNEST(STRING_TO_ARRAY(f.experiencias_adicionais_contratadas, ' | ')) AS exp(nome_exp) "
            "WHERE EXTRACT(YEAR FROM COALESCE(f.data_checkin, CURRENT_DATE)) = 2026 "
            "GROUP BY 1 LIMIT 20"
        )
        validated = validate_and_enforce_sql(sql, max_rows=200)
        self.assertIn("UNNEST", validated)
        self.assertIn("LIMIT 20", validated)

    def test_valid_cte_select(self) -> None:
        sql = """
        WITH base AS (
            SELECT cpf_normalizado, qtd_checkouts_cpf
            FROM crm_opera.dim_hospede_cpf
            WHERE hospede_recorrente_gt2 = 'Sim'
        )
        SELECT COUNT(*) AS total FROM base LIMIT 10
        """
        validated = validate_and_enforce_sql(sql, max_rows=200)
        self.assertIn("LIMIT 10", validated)

    def test_clamps_excessive_limit(self) -> None:
        sql = "SELECT * FROM crm_opera.dim_hospede_cpf LIMIT 9999"
        validated = validate_and_enforce_sql(sql, max_rows=200)
        self.assertIn("LIMIT 200", validated)
        self.assertNotIn("9999", validated)

    def test_blocks_dml_and_ddl(self) -> None:
        for bad_sql in [
            "DELETE FROM crm_opera.dim_hospede_cpf",
            "DROP TABLE crm_opera.dim_hospede_cpf",
            "UPDATE crm_opera.dim_hospede_cpf SET email = 'x'",
            "SELECT 1 FROM crm_opera.dim_hospede_cpf; DROP TABLE crm_opera.dim_hospede_cpf",
        ]:
            with self.assertRaises(SQLValidationError):
                validate_and_enforce_sql(bad_sql)

    def test_blocks_forbidden_schemas_and_functions(self) -> None:
        for bad_sql in [
            "SELECT * FROM crm_staging.stg_ohip_reservas LIMIT 5",
            "SELECT * FROM crm_copilot.cfg_usuarios LIMIT 5",
            "SELECT * FROM crm_copilot.audit_log LIMIT 5",
            "SELECT * FROM crm_copilot.chat_history LIMIT 5",
            "SELECT * FROM pg_catalog.pg_tables LIMIT 5",
            "SELECT pg_sleep(10) FROM crm_opera.dim_hospede_cpf LIMIT 1",
            "SELECT * FROM crm_opera.dim_hospede_cpf -- comentario",
        ]:
            with self.assertRaises(SQLValidationError):
                validate_and_enforce_sql(bad_sql)

    def test_apply_pii_policy_hides_pii_for_gestor(self) -> None:
        cols = ["nome_completo", "cpf", "email", "qtd_checkouts_cpf"]
        rows = [
            {
                "nome_completo": "Maria Silva",
                "cpf": "123.456.789-00",
                "email": "maria@exemplo.com",
                "qtd_checkouts_cpf": 4,
            }
        ]
        vis_cols, vis_rows, hidden = apply_pii_policy(cols, rows, can_see_pii=False)
        self.assertEqual(vis_cols, ["nome_completo", "qtd_checkouts_cpf"])
        self.assertEqual(hidden, ["cpf", "email"])
        self.assertNotIn("cpf", vis_rows[0])
        self.assertNotIn("email", vis_rows[0])

    def test_sanitize_rows_for_llm_removes_all_pii_and_names(self) -> None:
        cols = ["nome_completo", "cpf", "email", "unidade_resort", "valor_reserva"]
        rows = [
            {
                "nome_completo": "Maria Silva",
                "cpf": "123.456.789-00",
                "email": "maria@exemplo.com",
                "unidade_resort": "TAIBA",
                "valor_reserva": 8500.0,
            }
        ]
        sanitized = sanitize_rows_for_llm(cols, rows)
        self.assertEqual(sanitized, [{"unidade_resort": "TAIBA", "valor_reserva": 8500.0}])

    def test_sanitize_rows_blocks_portuguese_aliases_and_redacts_regex_pii(self) -> None:
        cols = [
            "Nome do Hóspede",
            "CPF Formatado",
            "E-mail do Cliente",
            "item_nome",
            "Quantidade de Hóspedes Únicos",
            "Observação",
        ]
        rows = [
            {
                "Nome do Hóspede": "João da Silva",
                "CPF Formatado": "123.456.789-00",
                "E-mail do Cliente": "joao@exemplo.com.br",
                "item_nome": "Agua Sem Gas Lata",
                "Quantidade de Hóspedes Únicos": 2018,
                "Observação": "Contato joao@exemplo.com.br CPF 123.456.789-00",
            }
        ]
        sanitized = sanitize_rows_for_llm(cols, rows)
        self.assertEqual(
            sanitized,
            [
                {
                    "item_nome": "Agua Sem Gas Lata",
                    "Quantidade de Hóspedes Únicos": 2018,
                    "Observação": "Contato [EMAIL_REDACTED] CPF [CPF_REDACTED]",
                }
            ],
        )

    def test_sanitize_rows_preserves_numeric_guest_count_metrics(self) -> None:
        cols = ["dt", "hospedes_inhouse", "hospedes_unicos", "nome_hospede", "cpf"]
        rows = [
            {
                "dt": "2026-11-06",
                "hospedes_inhouse": 4,
                "hospedes_unicos": 3,
                "nome_hospede": "Maria Silva",
                "cpf": "12345678900",
            }
        ]
        sanitized = sanitize_rows_for_llm(cols, rows)
        self.assertEqual(
            sanitized,
            [{"dt": "2026-11-06", "hospedes_inhouse": 4, "hospedes_unicos": 3}],
        )

    def test_llm_provider_autodetection_and_openrouter_model(self) -> None:
        self.assertEqual(resolve_llm_provider("auto", "sk-or-v1-abc123"), "openrouter")

    def test_strip_sql_comments_preserves_quoted_strings(self) -> None:
        raw = (
            "-- comentario inicial\n"
            "SELECT 'texto -- interno' AS obs, /* bloco */ resort\n"
            "FROM crm_opera.fato_reserva_consumo -- fim da linha\n"
            "LIMIT 10"
        )
        cleaned = strip_sql_comments(raw)
        self.assertIsNotNone(cleaned)
        assert cleaned is not None
        self.assertIn("'texto -- interno'", cleaned)
        self.assertNotIn("comentario inicial", cleaned)
        self.assertNotIn("bloco", cleaned)
        self.assertNotIn("fim da linha", cleaned)
        validated = validate_and_enforce_sql(cleaned, max_rows=200)
        self.assertIn("LIMIT 10", validated)

    def test_strip_sql_comments_fixes_recursive_date_interval_cast(self) -> None:
        raw = (
            "WITH RECURSIVE calendar AS ("
            "SELECT '2026-11-01'::date AS dt "
            "UNION ALL "
            "SELECT dt + INTERVAL '1 day' FROM calendar WHERE dt < '2026-11-30'::date"
            ") SELECT c.dt FROM calendar c LEFT JOIN crm_opera.fato_reserva_consumo f "
            "ON c.dt = f.data_checkin LIMIT 30"
        )
        cleaned = strip_sql_comments(raw)
        assert cleaned is not None
        self.assertIn("(dt + INTERVAL '1 day')::date", cleaned)
        validated = validate_and_enforce_sql(cleaned, max_rows=200)
        self.assertIn("FROM calendar c", validated)

    def test_strip_sql_comments_fixes_from_generate_series_cast(self) -> None:
        raw = (
            "SELECT cal.dt::date FROM generate_series('2026-11-01'::date, '2026-11-30'::date, '1 day'::interval)::date AS cal(dt) "
            "LEFT JOIN crm_opera.fato_reserva_consumo f ON cal.dt::date = f.data_checkin LIMIT 30"
        )
        cleaned = strip_sql_comments(raw)
        assert cleaned is not None
        self.assertNotIn(")::date AS cal", cleaned)
        self.assertIn(") AS cal(dt)", cleaned)
        validated = validate_and_enforce_sql(cleaned, max_rows=200)
        self.assertIn("LIMIT 30", validated)

    def test_valid_cte_with_column_list_recursive_and_generate_series(self) -> None:
        sql = """
        WITH dates(dia) AS (
            SELECT generate_series('2026-07-01'::date, '2026-07-31'::date, '1 day'::interval)::date
        ),
        diario AS MATERIALIZED (
            SELECT f.data_checkin AS dia, COUNT(*) AS qtd
            FROM crm_opera.fato_reserva_consumo f
            WHERE f.status_reserva NOT IN ('CANCELLED', 'CANCELED', 'NO SHOW', 'WAITLIST')
            GROUP BY 1
        )
        SELECT d.dia, COALESCE(r.qtd, 0) AS qtd
        FROM dates d
        LEFT JOIN diario r ON r.dia = d.dia
        ORDER BY d.dia
        LIMIT 31
        """
        validated = validate_and_enforce_sql(sql, max_rows=200)
        self.assertIn("FROM dates d", validated)
        self.assertIn("LIMIT 31", validated)

    def test_has_write_intent_detection(self) -> None:
        self.assertTrue(has_write_intent("Faça uma limpeza na base e apague os cancelados"))
        self.assertTrue(has_write_intent("Crie uma tabela temporária para simular os resultados"))
        self.assertTrue(has_write_intent("Atualize o valor_reserva dos registros nulos"))
        self.assertFalse(has_write_intent("Mostre a taxa de cancelamento por resort em 2026"))

    def test_parse_llm_json_recovers_unescaped_quotes_in_sql(self) -> None:
        broken = (
            '{"sql": "SELECT resort, COUNT(*) AS "Total Reservas" '
            'FROM crm_opera.fato_reserva_consumo GROUP BY 1 LIMIT 7", '
            '"explanation": "Contagem por resort", "reason": null}'
        )
        parsed = parse_llm_json(broken)
        self.assertIsNotNone(parsed.get("sql"))
        validated = validate_and_enforce_sql(str(parsed["sql"]), max_rows=200)
        self.assertIn('"Total Reservas"', validated)

    def test_supports_thinking_config_detection(self) -> None:
        self.assertTrue(_supports_thinking_config("gemini-2.5-flash"))
        self.assertTrue(_supports_thinking_config("google/gemini-2.5-flash-lite"))
        self.assertFalse(_supports_thinking_config("gemini-2.0-flash"))
        self.assertEqual(resolve_llm_provider("auto", "AIzaSyExampleKey"), "gemini")
        self.assertEqual(resolve_llm_provider("openrouter", "AIzaSyExampleKey"), "openrouter")
        self.assertEqual(
            resolve_openrouter_model("gemini-2.5-flash-lite"),
            "google/gemini-2.5-flash-lite",
        )
        self.assertEqual(
            resolve_openrouter_model("google/gemini-2.5-flash-lite"),
            "google/gemini-2.5-flash-lite",
        )

    def test_database_url_derives_copilot_ro_and_audit_conninfo(self) -> None:
        settings = Settings(
            DATABASE_URL="postgresql://admin:secret@postgres:5432/apps",
            COPILOT_DB_USER="copilot_ro",
            COPILOT_DB_PASSWORD="ro_password_123",
        )
        self.assertEqual(
            settings.copilot_pg_conninfo,
            "postgresql://copilot_ro:ro_password_123@postgres:5432/apps",
        )
        self.assertEqual(
            settings.audit_pg_conninfo,
            "postgresql://admin:secret@postgres:5432/apps",
        )

    def test_normalize_selected_resorts_filters_invalid_and_deduplicates(self) -> None:
        self.assertEqual(
            normalize_selected_resorts(["taiba", "CUMBUCO", "taiba", "INVALIDO"]),
            ["TAIBA", "CUMBUCO"],
        )
        self.assertEqual(normalize_selected_resorts(None), [])

    def test_parse_llm_json_handles_multiline_and_wrapper_text(self) -> None:
        raw_multiline = 'Texto antes {"sql": "SELECT 1\nFROM crm_opera.dim_hospede_cpf", "reason": null} fim'
        parsed = parse_llm_json(raw_multiline)
        self.assertIn("SELECT 1", parsed["sql"])

        raw_sql_only = "```sql\nSELECT COUNT(*) FROM crm_opera.dim_hospede_cpf LIMIT 10\n```"
        parsed_sql = parse_llm_json(raw_sql_only)
        self.assertTrue(parsed_sql["sql"].startswith("SELECT COUNT(*)"))

    def test_allowed_resorts_and_effective_intersection(self) -> None:
        self.assertEqual(
            parse_allowed_resorts(None),
            ["MAGNA", "CUMBUCO", "CHARME", "TAIBA", "ICARAIZI"],
        )
        self.assertEqual(parse_allowed_resorts("cumbuco, icaraizi"), ["CUMBUCO", "ICARAIZI"])
        # Usuário restrito a CUMBUCO não consegue consultar TAIBA mesmo enviando TAIBA no front
        self.assertEqual(resolve_effective_resorts(["TAIBA"], ["CUMBUCO"]), ["CUMBUCO"])
        self.assertEqual(resolve_effective_resorts(["CUMBUCO", "TAIBA"], ["CUMBUCO"]), ["CUMBUCO"])
        # Todas as 5 liberadas e selecionadas -> sem restrição extra (None)
        self.assertIsNone(
            resolve_effective_resorts(
                ["MAGNA", "CUMBUCO", "CHARME", "TAIBA", "ICARAIZI"],
                ["MAGNA", "CUMBUCO", "CHARME", "TAIBA", "ICARAIZI"],
            )
        )

    def test_default_admin_email_configured(self) -> None:
        settings = Settings()
        self.assertIn("kevin.almeida@carmelhoteis.com.br", settings.copilot_admin_emails_set)


if __name__ == "__main__":
    unittest.main()
