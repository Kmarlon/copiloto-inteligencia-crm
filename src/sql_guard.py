from __future__ import annotations

import re
import unicodedata
from typing import Any

from src.semantic_layer import (
    ALLOWED_RELATIONS,
    PII_COLUMN_NAMES,
    SENSITIVE_FOR_LLM_COLUMNS,
)


class SQLValidationError(ValueError):
    """Erro levantado quando o SQL gerado não passa nas travas de segurança."""


_FORBIDDEN_KEYWORDS_RE = re.compile(
    r"\b("
    r"insert|update|delete|drop|alter|truncate|create|grant|revoke|copy|"
    r"execute|call|set|reset|vacuum|analyze|cluster|reindex|lock|"
    r"merge|replace|comment|security|listen|notify|prepare|deallocate|"
    r"pg_sleep|pg_terminate_backend|pg_cancel_backend|pg_read_file|"
    r"pg_ls_dir|dblink|lo_import|lo_export"
    r")\b|\bdo\s*\$",
    re.IGNORECASE,
)

_FORBIDDEN_SCHEMAS_RE = re.compile(
    r"\b("
    r"crm_staging|crm_copilot|pg_catalog|information_schema|pg_toast|pg_temp|"
    r"cfg_copilot_usuarios|copilot_audit_log|cfg_usuarios|audit_log|chat_history"
    r")\b",
    re.IGNORECASE,
)

_FROM_JOIN_RE = re.compile(
    r"\b(?:from|join)\s+([a-zA-Z_][a-zA-Z0-9_]*(?:\.[a-zA-Z_][a-zA-Z0-9_]*)?)",
    re.IGNORECASE,
)

_LIMIT_RE = re.compile(r"\blimit\s+(\d+)\b", re.IGNORECASE)


def _strip_markdown_fences(sql: str) -> str:
    cleaned = sql.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    return cleaned.strip()


def validate_and_enforce_sql(raw_sql: str, max_rows: int = 200) -> str:
    """
    Valida estritamente um comando SQL gerado pela IA antes de enviá-lo ao Postgres.
    Garante:
    - Comando único (sem `;` interno) e sem comentários SQL (`--`, `/*`).
    - Apenas `SELECT` ou `WITH ... SELECT`.
    - Zero palavras-chave DDL/DML/administrativas.
    - Apenas tabelas/views explicitamente autorizadas em `crm_opera`.
    - `LIMIT` obrigatório <= `max_rows`.
    """
    if not raw_sql or not raw_sql.strip():
        raise SQLValidationError("Consulta SQL vazia.")

    sql = _strip_markdown_fences(raw_sql)

    # Remove no máximo um ponto-e-vírgula final (ou espaços/ponto-e-vírgula sobrando no fim)
    sql = sql.rstrip().rstrip(";").rstrip()

    # Remove literais entre aspas simples e aliases entre aspas duplas para evitar falsos
    # positivos com palavras em português (ex.: AS "Nome do Hóspede", AS "Valor do SPA")
    sql_without_strings = re.sub(r"'(?:''|[^'])*'", "''", sql)
    sql_for_inspection = re.sub(r'"(?:""|[^"])*"', '""', sql_without_strings)

    if ";" in sql_for_inspection:
        raise SQLValidationError("Múltiplos comandos SQL não são permitidos.")

    if "--" in sql_for_inspection or "/*" in sql_for_inspection or "*/" in sql_for_inspection:
        raise SQLValidationError("Comentários SQL não são permitidos por política de segurança.")

    first_token = sql_for_inspection.split(None, 1)[0].upper()
    if first_token not in {"SELECT", "WITH"}:
        raise SQLValidationError("Apenas consultas de leitura (SELECT / WITH) são permitidas.")

    forbidden_kw = _FORBIDDEN_KEYWORDS_RE.search(sql_for_inspection)
    if forbidden_kw:
        matched = forbidden_kw.group(1) or forbidden_kw.group(0)
        raise SQLValidationError(
            f"Comando/função não permitida detectada no SQL: '{matched}'."
        )

    forbidden_schema = _FORBIDDEN_SCHEMAS_RE.search(sql_for_inspection)
    if forbidden_schema:
        raise SQLValidationError(
            f"Acesso ao objeto/schema '{forbidden_schema.group(1)}' é proibido."
        )

    # Extrai nomes de CTEs (suporta WITH, WITH RECURSIVE, lista de colunas `cte(a, b) AS`, MATERIALIZED)
    cte_names = {
        m.group(1).lower()
        for m in re.finditer(
            r"(?:\bwith(?:\s+recursive)?|,)\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*(?:\([^)]*\))?\s+as\s+(?:(?:not\s+)?materialized\s+)?\(",
            sql_for_inspection,
            re.IGNORECASE,
        )
    }

    # Remove expressões SQL que usam a palavra-chave FROM fora de cláusula de tabela
    # (ex.: EXTRACT(YEAR FROM COALESCE(d.data_checkin, CURRENT_DATE)), TRIM(... FROM ...))
    # aplicando em loop para suportar parênteses aninhados dentro da expressão.
    sql_for_relations = sql_for_inspection
    _nested_expr_re = re.compile(
        r"\b(?:extract|trim|btrim|ltrim|rtrim|substring|overlay)\s*\([^()]*\)",
        re.IGNORECASE,
    )
    while True:
        # Colapsa chamadas internas de função sem FROM dentro de parênteses para permitir limpar EXTRACT externo
        next_sql = _nested_expr_re.sub(" ", sql_for_relations)
        if next_sql == sql_for_relations:
            break
        sql_for_relations = next_sql
    # Caso haja função aninhada dentro de EXTRACT/TRIM/SUBSTRING (ex.: EXTRACT(YEAR FROM COALESCE(a, b)))
    sql_for_relations = re.sub(
        r"\b(?:extract|trim|btrim|substring)\s*\((?:[^()]|\([^()]*\))*\)",
        " ",
        sql_for_relations,
        flags=re.IGNORECASE,
    )

    referenced_relations = [m.group(1).lower() for m in _FROM_JOIN_RE.finditer(sql_for_relations)]
    if not referenced_relations:
        raise SQLValidationError("A consulta precisa referenciar ao menos uma view/tabela de crm_opera.")

    for rel in referenced_relations:
        if rel in cte_names:
            continue
        # Ignora palavras reservadas e funções set-returning seguras do PostgreSQL
        if rel in {
            "lateral",
            "unnest",
            "generate_series",
            "string_to_array",
            "regexp_split_to_table",
            "json_array_elements",
            "jsonb_array_elements",
            "json_each",
            "jsonb_each",
        }:
            continue
        normalized = rel if "." in rel else f"crm_opera.{rel}"
        if normalized not in ALLOWED_RELATIONS:
            raise SQLValidationError(
                f"Tabela/view '{rel}' não está autorizada para consulta no assistente."
            )

    # Garante LIMIT <= max_rows
    limit_matches = list(_LIMIT_RE.finditer(sql_for_inspection))
    if not limit_matches:
        sql = f"{sql}\nLIMIT {max_rows}"
    else:
        last_limit = int(limit_matches[-1].group(1))
        if last_limit > max_rows:
            # Substitui apenas o último LIMIT excedente
            sql = re.sub(
                r"(\blimit\s+)" + str(last_limit) + r"\b(?![\s\S]*\blimit\s+\d+\b)",
                f"\\g<1>{max_rows}",
                sql,
                flags=re.IGNORECASE,
            )

    return sql


_METRIC_PREFIXES = (
    "qtd_",
    "qtd ",
    "quantidade",
    "total_",
    "total ",
    "count_",
    "num_",
    "numero_de_",
    "media_",
    "taxa_",
    "valor_",
    "receita",
    "ticket",
)

_LLM_SENSITIVE_SUBSTRINGS = (
    "cpf",
    "mail",
    "nome",
    "hosped",
    "client",
    "titular",
    "guest",
    "tel",
    "fone",
    "cel",
    "nasc",
    "check_text",
    "endereco",
    "logradouro",
    "documento",
)

_CPF_VALUE_RE = re.compile(r"\b\d{3}\.\d{3}\.\d{3}-\d{2}\b|\b\d{11}\b")
_EMAIL_VALUE_RE = re.compile(r"\b[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}\b")


def _normalize_col_name(column_name: str) -> str:
    nfkd = unicodedata.normalize("NFKD", column_name.strip().lower())
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch))


def is_pii_column(column_name: str) -> bool:
    col = _normalize_col_name(column_name)
    if col in PII_COLUMN_NAMES:
        return True
    if col.startswith(_METRIC_PREFIXES):
        return False
    return (
        col.startswith("cpf")
        or col.endswith("_cpf")
        or " cpf" in col
        or "cpf " in col
        or "email" in col
        or "e_mail" in col
        or "e-mail" in col
    )


_NON_PII_NAME_COLUMNS = frozenset(
    {
        "item_nome",
        "nome_item",
        "nome_produto",
        "nome_prato",
        "nome_exp",
        "nome_experiencia",
        "nome_exibicao",
        "nome_resort",
        "nome_hotel",
        "nome_unidade",
        "nome_canal",
        "nome_tarifa",
        "nome_segmento",
    }
)


def _is_sensitive_column_for_llm(column_name: str) -> bool:
    col = _normalize_col_name(column_name)
    if col in _NON_PII_NAME_COLUMNS:
        return False
    if col in SENSITIVE_FOR_LLM_COLUMNS or is_pii_column(column_name):
        return True
    if col.startswith(_METRIC_PREFIXES):
        return False
    return any(token in col for token in _LLM_SENSITIVE_SUBSTRINGS)


def _redact_pii_in_value(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    cleaned = _EMAIL_VALUE_RE.sub("[EMAIL_REDACTED]", value)
    cleaned = _CPF_VALUE_RE.sub("[CPF_REDACTED]", cleaned)
    return cleaned


def apply_pii_policy(
    columns: list[str],
    rows: list[dict[str, Any]],
    can_see_pii: bool,
) -> tuple[list[str], list[dict[str, Any]], list[str]]:
    """
    Se `can_see_pii` for False, remove colunas PII (CPF, e-mail) antes de enviar ao navegador.
    Retorna: (colunas_visiveis, linhas_filtradas, colunas_ocultadas).
    """
    if can_see_pii:
        return columns, rows, []

    hidden = [c for c in columns if is_pii_column(c)]
    if not hidden:
        return columns, rows, []

    hidden_set = set(hidden)
    visible_cols = [c for c in columns if c not in hidden_set]
    filtered_rows = [
        {k: v for k, v in row.items() if k not in hidden_set}
        for row in rows
    ]
    return visible_cols, filtered_rows, hidden


def _is_purely_numeric_metric_column(column_name: str, rows: list[dict[str, Any]]) -> bool:
    """
    Identifica colunas de contagem/métrica puramente numéricas (ex.: `hospedes_inhouse`,
    `hospedes_unicos`, `clientes_ativos`) que não são PII (`cpf`, `email`, `tel`, `documento`).
    """
    if is_pii_column(column_name):
        return False
    col = _normalize_col_name(column_name)
    if col in SENSITIVE_FOR_LLM_COLUMNS:
        return False
    if any(tok in col for tok in ("cpf", "mail", "tel", "fone", "cel", "documento")):
        return False
    has_num = False
    for r in rows[:30]:
        val = r.get(column_name)
        if val is None:
            continue
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            return False
        has_num = True
    return has_num


def sanitize_rows_for_llm(
    columns: list[str],
    rows: list[dict[str, Any]],
    sample_limit: int = 15,
) -> list[dict[str, Any]]:
    """
    Zero-PII no Gemini: remove colunas pessoais (mesmo com aliases em português como
    'Nome do Hóspede', 'E-mail do Cliente', 'CPF Formatado') e mascara qualquer padrão
    de CPF ou e-mail residual antes de enviar a amostra ao modelo de IA.
    Preserva colunas puramente numéricas de contagem (ex.: `hospedes_inhouse`, `hospedes_unicos`).
    """
    safe_cols = [
        c
        for c in columns
        if (not _is_sensitive_column_for_llm(c)) or _is_purely_numeric_metric_column(c, rows)
    ]
    if not safe_cols:
        return [{"total_registros_encontrados": len(rows)}]

    sanitized: list[dict[str, Any]] = []
    for row in rows[:sample_limit]:
        sanitized.append({c: _redact_pii_in_value(row.get(c)) for c in safe_cols})
    return sanitized
