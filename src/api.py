from __future__ import annotations

import logging
import secrets
import time
from contextlib import asynccontextmanager
from datetime import date, datetime
from decimal import Decimal
from typing import Any, AsyncIterator, Optional

import psycopg
from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, Field
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from src.bootstrap import run_bootstrap
from src.config import Settings, get_settings
from src.gemini_service import GeminiService, GeminiServiceError
from src.sql_guard import (
    SQLValidationError,
    apply_pii_policy,
    sanitize_rows_for_llm,
    validate_and_enforce_sql,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("carmel_copilot.api")


# -----------------------------------------------------------------------------
# Schemas Request / Response
# -----------------------------------------------------------------------------
class UserAccessRequest(BaseModel):
    email: str = Field(..., min_length=5, max_length=254)


class UserAccessResponse(BaseModel):
    email: str
    authorized: bool
    pode_ver_pii: bool
    nome_exibicao: Optional[str] = None
    area: Optional[str] = None
    reason: Optional[str] = None


class AskRequest(BaseModel):
    email: str = Field(..., min_length=5, max_length=254)
    question: str = Field(..., min_length=3, max_length=1000)
    resorts: Optional[list[str]] = Field(default=None)


VALID_RESORTS: frozenset[str] = frozenset({"MAGNA", "CUMBUCO", "CHARME", "TAIBA"})


def normalize_selected_resorts(resorts: Optional[list[str]]) -> list[str]:
    """Filtra e ordena os códigos de resort válidos enviados pelo front-end."""
    if not resorts:
        return []
    cleaned = []
    for r in resorts:
        code = str(r).strip().upper()
        if code in VALID_RESORTS and code not in cleaned:
            cleaned.append(code)
    return cleaned


class AskResponse(BaseModel):
    history_id: Optional[int] = None
    summary: str
    sql: Optional[str] = None
    columns: list[str] = Field(default_factory=list)
    rows: list[dict[str, Any]] = Field(default_factory=list)
    row_count: int = 0
    hidden_pii_columns: list[str] = Field(default_factory=list)
    latency_ms: int = 0
    pode_ver_pii: bool = False


class HistoryListRequest(BaseModel):
    email: str = Field(..., min_length=5, max_length=254)
    limit: int = Field(default=40, ge=1, le=100)


class HistorySummaryItem(BaseModel):
    id: int
    criado_em: str
    pergunta: str
    resorts_filtro: Optional[str] = None
    row_count: int = 0
    latency_ms: int = 0


class HistoryListResponse(BaseModel):
    items: list[HistorySummaryItem] = Field(default_factory=list)


class HistoryItemRequest(BaseModel):
    email: str = Field(..., min_length=5, max_length=254)
    id: int = Field(..., ge=1)


class HistoryItemDetailResponse(BaseModel):
    id: int
    criado_em: str
    pergunta: str
    resorts_filtro: Optional[str] = None
    summary: str
    sql: Optional[str] = None
    columns: list[str] = Field(default_factory=list)
    rows: list[dict[str, Any]] = Field(default_factory=list)
    row_count: int = 0
    hidden_pii_columns: list[str] = Field(default_factory=list)
    latency_ms: int = 0


class HistoryDeleteRequest(BaseModel):
    email: str = Field(..., min_length=5, max_length=254)
    id: Optional[int] = Field(default=None, ge=1)
    clear_all: bool = False


# -----------------------------------------------------------------------------
# Helpers de Serialização, ACL e Banco
# -----------------------------------------------------------------------------
def _serialize_value(value: Any) -> Any:
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return value


def _verify_api_key(provided_key: Optional[str], settings: Settings) -> None:
    if not settings.copilot_api_key:
        raise HTTPException(
            status_code=503,
            detail="COPILOT_API_KEY não configurada no servidor.",
        )
    if not provided_key or not secrets.compare_digest(provided_key, settings.copilot_api_key):
        raise HTTPException(status_code=401, detail="API key inválida ou ausente.")


def resolve_user_access(email: str, settings: Settings) -> UserAccessResponse:
    """
    Resolve autorização por conta de e-mail em 2 camadas:
    1. Domínio permitido (`COPILOT_ALLOWED_DOMAINS`, se definido).
    2. Lista explícita em `crm_opera.cfg_copilot_usuarios` (preferencial) ou `COPILOT_ALLOWED_EMAILS`.
    """
    normalized = email.strip().lower()
    if "@" not in normalized:
        return UserAccessResponse(
            email=normalized,
            authorized=False,
            pode_ver_pii=False,
            reason="E-mail inválido.",
        )

    domain = normalized.rsplit("@", 1)[-1]
    allowed_domains = settings.copilot_allowed_domains_set
    if allowed_domains and domain not in allowed_domains:
        return UserAccessResponse(
            email=normalized,
            authorized=False,
            pode_ver_pii=False,
            reason=f"Domínio '@{domain}' não autorizado pela organização.",
        )

    # 1) Consulta tabela corporativa crm_copilot.cfg_usuarios (usando DATABASE_URL)
    admin_conninfo = settings.audit_pg_conninfo
    if admin_conninfo:
        try:
            with psycopg.connect(admin_conninfo, row_factory=dict_row) as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT email, nome_exibicao, area, ativo, pode_ver_pii
                        FROM crm_copilot.cfg_usuarios
                        WHERE LOWER(email) = %s
                        LIMIT 1;
                        """,
                        (normalized,),
                    )
                    row = cur.fetchone()
            if row is not None:
                if not row["ativo"]:
                    return UserAccessResponse(
                        email=normalized,
                        authorized=False,
                        pode_ver_pii=False,
                        nome_exibicao=row.get("nome_exibicao"),
                        area=row.get("area"),
                        reason="Usuário desativado em crm_copilot.cfg_usuarios.",
                    )
                return UserAccessResponse(
                    email=normalized,
                    authorized=True,
                    pode_ver_pii=bool(row["pode_ver_pii"]),
                    nome_exibicao=row.get("nome_exibicao"),
                    area=row.get("area"),
                )
        except Exception as exc:
            logger.warning("Não foi possível consultar crm_copilot.cfg_usuarios (usando fallback .env): %s", exc)

    # 2) Fallback / complemento por variáveis de ambiente no Dockge
    if normalized in settings.copilot_allowed_emails_set:
        return UserAccessResponse(
            email=normalized,
            authorized=True,
            pode_ver_pii=normalized in settings.copilot_pii_emails_set,
            area="Workspace",
        )

    return UserAccessResponse(
        email=normalized,
        authorized=False,
        pode_ver_pii=False,
        reason="Conta não habilitada para uso do Carmel Inteligência CRM.",
    )


def _execute_readonly_sql(sql: str, settings: Settings) -> tuple[list[str], list[dict[str, Any]]]:
    """Executa SQL estritamente em modo READ ONLY com statement_timeout obrigatório."""
    with psycopg.connect(settings.copilot_pg_conninfo, row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY;")
            cur.execute(
                "SELECT set_config('statement_timeout', %s, true);",
                (f"{int(settings.copilot_statement_timeout_ms)}ms",),
            )
            cur.execute(sql)
            columns = [desc.name for desc in (cur.description or [])]
            raw_rows = cur.fetchall()

    rows = [
        {col: _serialize_value(r.get(col)) for col in columns}
        for r in raw_rows
    ]
    return columns, rows


def _write_audit_log(
    settings: Settings,
    *,
    email: str,
    authorized: bool,
    pode_ver_pii: bool,
    question: str,
    sql_gerado: Optional[str],
    status: str,
    qtd_linhas: int,
    latencia_ms: int,
    mensagem_erro: Optional[str] = None,
) -> None:
    """Registra auditoria LGPD em crm_staging.copilot_audit_log (se AUDIT_DB_* estiver configurado)."""
    audit_conninfo = settings.audit_pg_conninfo
    if not audit_conninfo:
        return
    try:
        with psycopg.connect(audit_conninfo) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO crm_copilot.audit_log (
                        email_usuario, autorizado, pode_ver_pii, pergunta,
                        sql_gerado, status, qtd_linhas, latencia_ms, mensagem_erro
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s);
                    """,
                    (
                        email.strip().lower(),
                        authorized,
                        pode_ver_pii,
                        question,
                        sql_gerado,
                        status,
                        qtd_linhas,
                        latencia_ms,
                        mensagem_erro,
                    ),
                )
            conn.commit()
    except Exception as exc:
        logger.warning("Falha ao gravar auditoria do Copilot: %s", exc)


def _save_chat_history(
    settings: Settings,
    *,
    email: str,
    resorts_filtro: Optional[str],
    question: str,
    summary: str,
    sql_gerado: Optional[str],
    columns: list[str],
    rows: list[dict[str, Any]],
    hidden_pii_columns: list[str],
    latency_ms: int,
) -> Optional[int]:
    """Salva o histórico da consulta vinculado estritamente à conta de e-mail do usuário."""
    admin_conninfo = settings.audit_pg_conninfo
    if not admin_conninfo:
        return None
    try:
        with psycopg.connect(admin_conninfo, row_factory=dict_row) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO crm_copilot.chat_history (
                        email_usuario, resorts_filtro, pergunta, summary, sql_gerado,
                        columns_json, rows_json, row_count, hidden_pii_json, latency_ms
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    RETURNING id;
                    """,
                    (
                        email.strip().lower(),
                        resorts_filtro,
                        question,
                        summary,
                        sql_gerado,
                        Jsonb(columns),
                        Jsonb(rows),
                        len(rows),
                        Jsonb(hidden_pii_columns),
                        latency_ms,
                    ),
                )
                row = cur.fetchone()
            conn.commit()
        return int(row["id"]) if row else None
    except Exception as exc:
        logger.warning("Falha ao salvar histórico do Copilot: %s", exc)
        return None


# -----------------------------------------------------------------------------
# Aplicação FastAPI (com bootstrap automático no startup via DATABASE_URL)
# -----------------------------------------------------------------------------
@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    if settings.copilot_auto_bootstrap and settings.audit_pg_conninfo:
        try:
            run_bootstrap(settings)
        except Exception as exc:
            logger.error("Falha no bootstrap automático do PostgreSQL no startup: %s", exc)
    yield


app = FastAPI(
    title="Carmel Inteligência CRM — Copilot API",
    version="1.0.0",
    docs_url=None,
    redoc_url=None,
    lifespan=lifespan,
)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/v1/chat/me", response_model=UserAccessResponse)
def check_user_access(
    payload: UserAccessRequest,
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
) -> UserAccessResponse:
    settings = get_settings()
    _verify_api_key(x_api_key, settings)
    return resolve_user_access(payload.email, settings)


@app.post("/v1/chat/history", response_model=HistoryListResponse)
def list_chat_history(
    payload: HistoryListRequest,
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
) -> HistoryListResponse:
    settings = get_settings()
    _verify_api_key(x_api_key, settings)
    access = resolve_user_access(payload.email, settings)
    if not access.authorized:
        raise HTTPException(status_code=403, detail=access.reason or "Acesso não autorizado.")

    admin_conninfo = settings.audit_pg_conninfo
    if not admin_conninfo:
        return HistoryListResponse(items=[])

    with psycopg.connect(admin_conninfo, row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, criado_em, pergunta, resorts_filtro, row_count, latency_ms
                FROM crm_copilot.chat_history
                WHERE LOWER(email_usuario) = %s
                ORDER BY criado_em DESC, id DESC
                LIMIT %s;
                """,
                (access.email, payload.limit),
            )
            rows = cur.fetchall()

    items = [
        HistorySummaryItem(
            id=int(r["id"]),
            criado_em=_serialize_value(r["criado_em"]),
            pergunta=str(r["pergunta"]),
            resorts_filtro=r.get("resorts_filtro"),
            row_count=int(r.get("row_count") or 0),
            latency_ms=int(r.get("latency_ms") or 0),
        )
        for r in rows
    ]
    return HistoryListResponse(items=items)


@app.post("/v1/chat/history/item", response_model=HistoryItemDetailResponse)
def get_chat_history_item(
    payload: HistoryItemRequest,
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
) -> HistoryItemDetailResponse:
    settings = get_settings()
    _verify_api_key(x_api_key, settings)
    access = resolve_user_access(payload.email, settings)
    if not access.authorized:
        raise HTTPException(status_code=403, detail=access.reason or "Acesso não autorizado.")

    admin_conninfo = settings.audit_pg_conninfo
    if not admin_conninfo:
        raise HTTPException(status_code=404, detail="Histórico indisponível.")

    with psycopg.connect(admin_conninfo, row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, criado_em, pergunta, resorts_filtro, summary, sql_gerado,
                       columns_json, rows_json, row_count, hidden_pii_json, latency_ms
                FROM crm_copilot.chat_history
                WHERE id = %s AND LOWER(email_usuario) = %s
                LIMIT 1;
                """,
                (payload.id, access.email),
            )
            r = cur.fetchone()

    if not r:
        raise HTTPException(status_code=404, detail="Consulta não encontrada no seu histórico.")

    return HistoryItemDetailResponse(
        id=int(r["id"]),
        criado_em=_serialize_value(r["criado_em"]),
        pergunta=str(r["pergunta"]),
        resorts_filtro=r.get("resorts_filtro"),
        summary=str(r["summary"]),
        sql=r.get("sql_gerado"),
        columns=list(r.get("columns_json") or []),
        rows=list(r.get("rows_json") or []),
        row_count=int(r.get("row_count") or 0),
        hidden_pii_columns=list(r.get("hidden_pii_json") or []),
        latency_ms=int(r.get("latency_ms") or 0),
    )


@app.post("/v1/chat/history/delete")
def delete_chat_history(
    payload: HistoryDeleteRequest,
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
) -> dict[str, Any]:
    settings = get_settings()
    _verify_api_key(x_api_key, settings)
    access = resolve_user_access(payload.email, settings)
    if not access.authorized:
        raise HTTPException(status_code=403, detail=access.reason or "Acesso não autorizado.")

    admin_conninfo = settings.audit_pg_conninfo
    if not admin_conninfo:
        return {"deleted": 0}

    with psycopg.connect(admin_conninfo) as conn:
        with conn.cursor() as cur:
            if payload.clear_all:
                cur.execute(
                    "DELETE FROM crm_copilot.chat_history WHERE LOWER(email_usuario) = %s;",
                    (access.email,),
                )
            elif payload.id is not None:
                cur.execute(
                    "DELETE FROM crm_copilot.chat_history WHERE id = %s AND LOWER(email_usuario) = %s;",
                    (payload.id, access.email),
                )
            else:
                return {"deleted": 0}
            deleted = cur.rowcount or 0
        conn.commit()
    return {"deleted": deleted}


@app.post("/v1/chat/ask", response_model=AskResponse)
async def ask_copilot(
    payload: AskRequest,
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
) -> AskResponse:
    started = time.perf_counter()
    settings = get_settings()
    _verify_api_key(x_api_key, settings)

    access = resolve_user_access(payload.email, settings)
    if not access.authorized:
        elapsed = int((time.perf_counter() - started) * 1000)
        _write_audit_log(
            settings,
            email=payload.email,
            authorized=False,
            pode_ver_pii=False,
            question=payload.question,
            sql_gerado=None,
            status="FORBIDDEN",
            qtd_linhas=0,
            latencia_ms=elapsed,
            mensagem_erro=access.reason,
        )
        raise HTTPException(status_code=403, detail=access.reason or "Acesso não autorizado.")

    gemini = GeminiService(settings)
    validated_sql: Optional[str] = None
    selected_resorts = normalize_selected_resorts(payload.resorts)

    try:
        # 1. Text-to-SQL (nenhum dado de hóspede vai para o Gemini nesta etapa)
        sql_result = await gemini.question_to_sql(
            payload.question,
            resorts=selected_resorts if selected_resorts and len(selected_resorts) < len(VALID_RESORTS) else None,
        )
        raw_sql = sql_result.get("sql")
        if not raw_sql:
            elapsed = int((time.perf_counter() - started) * 1000)
            reason = (
                sql_result.get("reason")
                or "Não consegui responder a essa pergunta com os dados disponíveis na base analítica de CRM."
            )
            _write_audit_log(
                settings,
                email=access.email,
                authorized=True,
                pode_ver_pii=access.pode_ver_pii,
                question=payload.question,
                sql_gerado=None,
                status="OUT_OF_SCOPE",
                qtd_linhas=0,
                latencia_ms=elapsed,
                mensagem_erro=reason,
            )
            return AskResponse(
                summary=reason,
                latency_ms=elapsed,
                pode_ver_pii=access.pode_ver_pii,
            )

        # 2. Validação estrita do SQL (SQL Guard)
        validated_sql = validate_and_enforce_sql(raw_sql, max_rows=settings.copilot_max_rows)

        # 3. Execução física em READ ONLY no Postgres via rede interna db-net
        #    (com 1 tentativa silenciosa de auto-reparo Zero-PII em caso de erro SQL)
        active_resort_filter = (
            selected_resorts if selected_resorts and len(selected_resorts) < len(VALID_RESORTS) else None
        )
        try:
            columns, rows = _execute_readonly_sql(validated_sql, settings)
        except psycopg.Error as first_db_exc:
            logger.warning(
                "Erro PostgreSQL na 1ª tentativa (tentando auto-reparo Zero-PII): %s",
                first_db_exc,
            )
            repaired_raw = await gemini.repair_sql(
                question=payload.question,
                failed_sql=validated_sql,
                pg_error=str(first_db_exc),
                resorts=active_resort_filter,
            )
            if not repaired_raw:
                raise
            validated_sql = validate_and_enforce_sql(repaired_raw, max_rows=settings.copilot_max_rows)
            columns, rows = _execute_readonly_sql(validated_sql, settings)

        # 4. Política de privacidade por perfil do usuário (PII vs Gestor)
        visible_cols, visible_rows, hidden_pii = apply_pii_policy(
            columns, rows, can_see_pii=access.pode_ver_pii
        )

        # 5. Resumo executivo Zero-PII (CPF, e-mail e nomes nunca são enviados ao Gemini)
        sanitized_sample = sanitize_rows_for_llm(columns, rows)
        summary = await gemini.summarize_results(
            question=payload.question,
            total_rows=len(rows),
            sanitized_sample=sanitized_sample,
            max_rows=settings.copilot_max_rows,
        )

        elapsed = int((time.perf_counter() - started) * 1000)
        resorts_label = ", ".join(active_resort_filter) if active_resort_filter else "Todas as bases"
        history_id = _save_chat_history(
            settings,
            email=access.email,
            resorts_filtro=resorts_label,
            question=payload.question,
            summary=summary,
            sql_gerado=validated_sql,
            columns=visible_cols,
            rows=visible_rows,
            hidden_pii_columns=hidden_pii,
            latency_ms=elapsed,
        )
        _write_audit_log(
            settings,
            email=access.email,
            authorized=True,
            pode_ver_pii=access.pode_ver_pii,
            question=payload.question,
            sql_gerado=validated_sql,
            status="OK",
            qtd_linhas=len(visible_rows),
            latencia_ms=elapsed,
        )

        return AskResponse(
            history_id=history_id,
            summary=summary,
            sql=validated_sql,
            columns=visible_cols,
            rows=visible_rows,
            row_count=len(visible_rows),
            hidden_pii_columns=hidden_pii,
            latency_ms=elapsed,
            pode_ver_pii=access.pode_ver_pii,
        )

    except SQLValidationError as exc:
        elapsed = int((time.perf_counter() - started) * 1000)
        _write_audit_log(
            settings,
            email=access.email,
            authorized=True,
            pode_ver_pii=access.pode_ver_pii,
            question=payload.question,
            sql_gerado=validated_sql,
            status="BLOCKED_SQL",
            qtd_linhas=0,
            latencia_ms=elapsed,
            mensagem_erro=str(exc),
        )
        raise HTTPException(status_code=400, detail=f"Consulta bloqueada pela política de segurança: {exc}") from exc

    except GeminiServiceError as exc:
        elapsed = int((time.perf_counter() - started) * 1000)
        _write_audit_log(
            settings,
            email=access.email,
            authorized=True,
            pode_ver_pii=access.pode_ver_pii,
            question=payload.question,
            sql_gerado=validated_sql,
            status="GEMINI_ERROR",
            qtd_linhas=0,
            latencia_ms=elapsed,
            mensagem_erro=str(exc),
        )
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    except psycopg.Error as exc:
        elapsed = int((time.perf_counter() - started) * 1000)
        logger.error("Erro PostgreSQL na consulta do Copilot: %s", exc)
        _write_audit_log(
            settings,
            email=access.email,
            authorized=True,
            pode_ver_pii=access.pode_ver_pii,
            question=payload.question,
            sql_gerado=validated_sql,
            status="DB_ERROR",
            qtd_linhas=0,
            latencia_ms=elapsed,
            mensagem_erro=str(exc)[:500],
        )
        raise HTTPException(
            status_code=422,
            detail="Não foi possível executar a consulta no banco de dados (verifique ou reformule a pergunta).",
        ) from exc
