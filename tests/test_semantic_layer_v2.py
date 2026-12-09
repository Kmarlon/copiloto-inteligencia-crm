"""Testes da camada semântica v2 (sem banco): coerência do prompt e dos exemplos few-shot.

Opcional: defina COPILOT_TEST_PG_DSN (ex.: postgresql://postgres@localhost:5432/postgres)
apontando para um banco com o schema crm_opera para também executar os exemplos.
"""
from __future__ import annotations

import os
import re
import unittest

from src.semantic_layer import (
    ALLOWED_RELATIONS,
    FEW_SHOT_EXAMPLES,
    PROMPT_RELATIONS,
    REGEX_ALCOOLICA,
    REGEX_NAO_ALCOOLICA,
    SEMANTIC_SCHEMA_PROMPT,
)
from src.sql_guard import validate_and_enforce_sql

_REL_IN_PROMPT_RE = re.compile(r"crm_opera\.([a-z_0-9]+)")


class SemanticLayerV2Tests(unittest.TestCase):
    def test_prompt_relations_are_whitelisted(self) -> None:
        self.assertTrue(PROMPT_RELATIONS <= ALLOWED_RELATIONS)

    def test_prompt_only_mentions_prompt_relations(self) -> None:
        mentioned = {f"crm_opera.{m}" for m in _REL_IN_PROMPT_RE.findall(SEMANTIC_SCHEMA_PROMPT)}
        self.assertEqual(mentioned - PROMPT_RELATIONS, set())

    def test_placeholders_were_rendered(self) -> None:
        for token in ("{REGEX_ALCOOLICA}", "{REGEX_NAO_ALCOOLICA}", "{EXAMPLES}"):
            self.assertNotIn(token, SEMANTIC_SCHEMA_PROMPT)
        self.assertIn(REGEX_ALCOOLICA, SEMANTIC_SCHEMA_PROMPT)
        self.assertIn(REGEX_NAO_ALCOOLICA, SEMANTIC_SCHEMA_PROMPT)

    def test_prompt_size_budget(self) -> None:
        # ~3.400 tokens hoje; alarme se voltar a inchar.
        self.assertLess(len(SEMANTIC_SCHEMA_PROMPT), 14_000)

    def test_every_example_passes_sql_guard_unchanged(self) -> None:
        for question, sql in FEW_SHOT_EXAMPLES:
            with self.subTest(question=question):
                self.assertEqual(validate_and_enforce_sql(sql).strip(), sql.strip())

    def test_examples_follow_house_rules(self) -> None:
        for question, sql in FEW_SHOT_EXAMPLES:
            with self.subTest(question=question):
                low = sql.lower()
                self.assertNotIn(" not in (select", low)
                self.assertNotIn("extract(day from", low)
                for m in re.finditer(r"\bdesc\b(?!\s+nulls\s+last)", low):
                    self.fail(f"DESC sem NULLS LAST: ...{low[max(0, m.start() - 40):m.end() + 10]}")
                if "'cancelled'" in low:
                    self.assertIn("'canceled'", low)
                if "not in ('cancelled'" in low:
                    self.assertIn("'waitlist'", low)


@unittest.skipUnless(os.getenv("COPILOT_TEST_PG_DSN"), "COPILOT_TEST_PG_DSN não definido")
class SemanticLayerV2DatabaseTests(unittest.TestCase):
    def test_examples_execute(self) -> None:
        import psycopg  # type: ignore

        with psycopg.connect(os.environ["COPILOT_TEST_PG_DSN"]) as conn:
            conn.read_only = True
            for question, sql in FEW_SHOT_EXAMPLES:
                with self.subTest(question=question), conn.cursor() as cur:
                    cur.execute(validate_and_enforce_sql(sql))
                    cur.fetchall()


if __name__ == "__main__":
    unittest.main()
