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
ALL_RESORTS_ORDER: tuple[str, ...] = ("MAGNA", "CUMBUCO", "CHARME", "TAIBA", "ICARAIZI")
VALID_RESORTS: frozenset[str] = frozenset(ALL_RESORTS_ORDER)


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


def parse_allowed_resorts(raw_resorts: Optional[str]) -> list[str]:
    """Converte `resorts_permitidos` do banco em lista de bases válidas (vazio/NULL = todas)."""
    if not raw_resorts or raw_resorts.strip() in {"", "*"}:
        return list(ALL_RESORTS_ORDER)
    parsed = normalize_selected_resorts(raw_resorts.split(","))
    return parsed if parsed else list(ALL_RESORTS_ORDER)


def resolve_effective_resorts(
    requested: Optional[list[str]],
    allowed: list[str],
) -> Optional[list[str]]:
    """
    Intersecta as bases solicitadas pelo front-end com as bases permitidas do usuário.
    Retorna `None` apenas quando todas as 4 bases estão liberadas e selecionadas.
    """
    allowed_clean = normalize_selected_resorts(allowed) or list(ALL_RESORTS_ORDER)
    requested_clean = normalize_selected_resorts(requested)
    if requested_clean:
        effective = [r for r in requested_clean if r in allowed_clean]
        if not effective:
            effective = list(allowed_clean)
    else:
        effective = list(allowed_clean)
    if len(effective) >= len(VALID_RESORTS):
        return None
    return effective


class UserAccessRequest(BaseModel):
    email: str = Field(..., min_length=5, max_length=254)


class UserAccessResponse(BaseModel):
    email: str
    authorized: bool
    pode_ver_pii: bool
    is_admin: bool = False
    allowed_resorts: list[str] = Field(default_factory=lambda: list(ALL_RESORTS_ORDER))
    nome_exibicao: Optional[str] = None
    area: Optional[str] = None
    reason: Optional[str] = None


class AskRequest(BaseModel):
    email: str = Field(..., min_length=5, max_length=254)
    question: str = Field(..., min_length=3, max_length=1000)
    resorts: Optional[list[str]] = Field(default=None)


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


class AdminRequest(BaseModel):
    admin_email: str = Field(..., min_length=5, max_length=254)


class AdminUserItem(BaseModel):
    email: str
    nome_exibicao: Optional[str] = None
    area: Optional[str] = None
    ativo: bool = True
    pode_ver_pii: bool = False
    is_admin: bool = False
    allowed_resorts: list[str] = Field(default_factory=lambda: list(ALL_RESORTS_ORDER))
    total_consultas: int = 0
    ultima_consulta: Optional[str] = None
    criado_em: Optional[str] = None
    atualizado_em: Optional[str] = None


class AdminUsersListResponse(BaseModel):
    users: list[AdminUserItem] = Field(default_factory=list)


class AdminUserSaveRequest(BaseModel):
    admin_email: str = Field(..., min_length=5, max_length=254)
    email: str = Field(..., min_length=5, max_length=254)
    nome_exibicao: Optional[str] = Field(default=None, max_length=120)
    area: Optional[str] = Field(default=None, max_length=60)
    ativo: bool = True
    pode_ver_pii: bool = False
    is_admin: bool = False
    allowed_resorts: Optional[list[str]] = Field(default=None)


class AdminUserDeleteRequest(BaseModel):
    admin_email: str = Field(..., min_length=5, max_length=254)
    target_email: str = Field(..., min_length=5, max_length=254)


class AdminAuditRequest(BaseModel):
    admin_email: str = Field(..., min_length=5, max_length=254)
    filter_email: Optional[str] = Field(default=None, max_length=254)
    filter_status: Optional[str] = Field(default=None, max_length=30)
    limit: int = Field(default=80, ge=1, le=200)


class AdminAuditItem(BaseModel):
    id: int
    criado_em: str
    email_usuario: str
    autorizado: bool
    pode_ver_pii: bool
    status: str
    qtd_linhas: int
    latencia_ms: int
    pergunta: str
    sql_gerado: Optional[str] = None
    mensagem_erro: Optional[str] = None


class AdminAuditListResponse(BaseModel):
    items: list[AdminAuditItem] = Field(default_factory=list)


class AdminTestSqlRequest(BaseModel):
    admin_email: str = Field(..., min_length=5, max_length=254)
    sql: str = Field(..., min_length=5, max_length=8000)


class AdminTestSqlResponse(BaseModel):
    ok: bool
    validated_sql: Optional[str] = None
    columns: list[str] = Field(default_factory=list)
    rows: list[dict[str, Any]] = Field(default_factory=list)
    row_count: int = 0
    latency_ms: int = 0
    error_detail: Optional[str] = None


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
                        SELECT email, nome_exibicao, area, ativo, pode_ver_pii,
                               COALESCE(is_admin, FALSE) AS is_admin,
                               resorts_permitidos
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
                        is_admin=False,
                        nome_exibicao=row.get("nome_exibicao"),
                        area=row.get("area"),
                        reason="Usuário desativado em crm_copilot.cfg_usuarios.",
                    )
                is_admin = bool(row.get("is_admin")) or (normalized in settings.copilot_admin_emails_set)
                return UserAccessResponse(
                    email=normalized,
                    authorized=True,
                    pode_ver_pii=bool(row["pode_ver_pii"]),
                    is_admin=is_admin,
                    allowed_resorts=parse_allowed_resorts(row.get("resorts_permitidos")),
                    nome_exibicao=row.get("nome_exibicao"),
                    area=row.get("area"),
                )
        except Exception as exc:
            logger.warning("Não foi possível consultar crm_copilot.cfg_usuarios (usando fallback .env): %s", exc)

    # 2) Fallback / complemento por variáveis de ambiente no Dockge
    is_env_admin = normalized in settings.copilot_admin_emails_set
    if normalized in settings.copilot_allowed_emails_set or is_env_admin:
        return UserAccessResponse(
            email=normalized,
            authorized=True,
            pode_ver_pii=(normalized in settings.copilot_pii_emails_set) or is_env_admin,
            is_admin=is_env_admin,
            allowed_resorts=list(ALL_RESORTS_ORDER),
            area="TI / Admin" if is_env_admin else "Workspace",
        )

    return UserAccessResponse(
        email=normalized,
        authorized=False,
        pode_ver_pii=False,
        is_admin=False,
        reason="Conta não habilitada para uso do Carmel Inteligência CRM.",
    )


def _require_admin(admin_email: str, settings: Settings) -> UserAccessResponse:
    access = resolve_user_access(admin_email, settings)
    if not access.authorized or not access.is_admin:
        raise HTTPException(
            status_code=403,
            detail="Acesso negado: esta operação requer permissão de Administrador.",
        )
    return access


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


@app.post("/v1/chat/history/rerun", response_model=AskResponse)
def rerun_chat_history_item(
    payload: HistoryItemRequest,
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
) -> AskResponse:
    """
    Reexecuta diretamente no PostgreSQL (`copilot_ro`) o SQL já salvo no histórico do usuário,
    sem chamar a LLM (zero custo de tokens, ~100ms), respeitando as permissões atuais de PII.
    """
    started = time.perf_counter()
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
                SELECT id, pergunta, resorts_filtro, sql_gerado
                FROM crm_copilot.chat_history
                WHERE id = %s AND LOWER(email_usuario) = %s
                LIMIT 1;
                """,
                (payload.id, access.email),
            )
            saved = cur.fetchone()

    if not saved or not saved.get("sql_gerado"):
        raise HTTPException(
            status_code=404,
            detail="Consulta ou SQL salvo não encontrado no seu histórico.",
        )

    question = str(saved["pergunta"])
    validated_sql: Optional[str] = None

    try:
        validated_sql = validate_and_enforce_sql(
            str(saved["sql_gerado"]), max_rows=settings.copilot_max_rows
        )
        columns, rows = _execute_readonly_sql(validated_sql, settings)
        visible_cols, visible_rows, hidden_pii = apply_pii_policy(
            columns, rows, can_see_pii=access.pode_ver_pii
        )
        elapsed = int((time.perf_counter() - started) * 1000)
        summary = (
            f"Consulta reexecutada diretamente no PostgreSQL com dados atualizados "
            f"({len(visible_rows)} registro(s) retornado(s) em {elapsed} ms, sem uso de tokens de IA)."
        )

        # Atualiza o registro salvo no histórico com os dados frescos
        try:
            with psycopg.connect(admin_conninfo) as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        UPDATE crm_copilot.chat_history
                        SET criado_em       = NOW(),
                            summary         = %s,
                            columns_json    = %s,
                            rows_json       = %s,
                            row_count       = %s,
                            hidden_pii_json = %s,
                            latency_ms      = %s
                        WHERE id = %s AND LOWER(email_usuario) = %s;
                        """,
                        (
                            summary,
                            Jsonb(visible_cols),
                            Jsonb(visible_rows),
                            len(visible_rows),
                            Jsonb(hidden_pii),
                            elapsed,
                            payload.id,
                            access.email,
                        ),
                    )
                conn.commit()
        except Exception as exc:
            logger.warning("Falha ao atualizar histórico no rerun: %s", exc)

        _write_audit_log(
            settings,
            email=access.email,
            authorized=True,
            pode_ver_pii=access.pode_ver_pii,
            question=question,
            sql_gerado=validated_sql,
            status="OK_RERUN",
            qtd_linhas=len(visible_rows),
            latencia_ms=elapsed,
        )

        return AskResponse(
            history_id=int(saved["id"]),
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
        raise HTTPException(status_code=400, detail=f"SQL bloqueado pela política de segurança: {exc}") from exc
    except psycopg.Error as exc:
        logger.error("Erro PostgreSQL ao reexecutar SQL salvo: %s", exc)
        raise HTTPException(
            status_code=422,
            detail="Não foi possível reexecutar o SQL salvo no banco de dados.",
        ) from exc


# -----------------------------------------------------------------------------
# Endpoints Administrativos (Gestão de Usuários, Permissões e Auditoria LGPD)
# -----------------------------------------------------------------------------
@app.post("/v1/chat/admin/users", response_model=AdminUsersListResponse)
def admin_list_users(
    payload: AdminRequest,
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
) -> AdminUsersListResponse:
    settings = get_settings()
    _verify_api_key(x_api_key, settings)
    _require_admin(payload.admin_email, settings)

    admin_conninfo = settings.audit_pg_conninfo
    if not admin_conninfo:
        raise HTTPException(status_code=503, detail="DATABASE_URL não configurada no servidor.")

    with psycopg.connect(admin_conninfo, row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                    u.email,
                    u.nome_exibicao,
                    u.area,
                    u.ativo,
                    u.pode_ver_pii,
                    COALESCE(u.is_admin, FALSE) AS is_admin,
                    u.resorts_permitidos,
                    u.criado_em,
                    u.atualizado_em,
                    COALESCE(a.total_consultas, 0) AS total_consultas,
                    a.ultima_consulta
                FROM crm_copilot.cfg_usuarios u
                LEFT JOIN (
                    SELECT
                        LOWER(email_usuario) AS email_key,
                        COUNT(*)::INTEGER AS total_consultas,
                        MAX(criado_em) AS ultima_consulta
                    FROM crm_copilot.audit_log
                    GROUP BY LOWER(email_usuario)
                ) a ON a.email_key = LOWER(u.email)
                ORDER BY COALESCE(u.is_admin, FALSE) DESC, u.ativo DESC, u.email ASC;
                """
            )
            rows = cur.fetchall()

    users = [
        AdminUserItem(
            email=str(r["email"]),
            nome_exibicao=r.get("nome_exibicao"),
            area=r.get("area"),
            ativo=bool(r["ativo"]),
            pode_ver_pii=bool(r["pode_ver_pii"]),
            is_admin=bool(r["is_admin"]),
            allowed_resorts=parse_allowed_resorts(r.get("resorts_permitidos")),
            total_consultas=int(r.get("total_consultas") or 0),
            ultima_consulta=_serialize_value(r.get("ultima_consulta")),
            criado_em=_serialize_value(r.get("criado_em")),
            atualizado_em=_serialize_value(r.get("atualizado_em")),
        )
        for r in rows
    ]
    return AdminUsersListResponse(users=users)


@app.post("/v1/chat/admin/users/save", response_model=AdminUserItem)
def admin_save_user(
    payload: AdminUserSaveRequest,
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
) -> AdminUserItem:
    settings = get_settings()
    _verify_api_key(x_api_key, settings)
    admin_access = _require_admin(payload.admin_email, settings)

    target_email = payload.email.strip().lower()
    if "@" not in target_email:
        raise HTTPException(status_code=400, detail="Informe um e-mail corporativo válido.")

    domain = target_email.rsplit("@", 1)[-1]
    allowed_domains = settings.copilot_allowed_domains_set
    if allowed_domains and domain not in allowed_domains:
        raise HTTPException(
            status_code=400,
            detail=f"Apenas contas do domínio permitido ({', '.join(sorted(allowed_domains))}) podem ser cadastradas.",
        )

    if target_email == admin_access.email and (not payload.ativo or not payload.is_admin):
        raise HTTPException(
            status_code=400,
            detail="Você não pode desativar ou remover a própria permissão de Administrador.",
        )

    clean_resorts = normalize_selected_resorts(payload.allowed_resorts)
    if not clean_resorts or len(clean_resorts) >= len(VALID_RESORTS):
        resorts_db_val: Optional[str] = None
        effective_resorts = list(ALL_RESORTS_ORDER)
    else:
        resorts_db_val = ",".join(clean_resorts)
        effective_resorts = clean_resorts

    nome = (payload.nome_exibicao or "").strip() or target_email.split("@")[0]
    area = (payload.area or "").strip() or "Workspace"

    admin_conninfo = settings.audit_pg_conninfo
    if not admin_conninfo:
        raise HTTPException(status_code=503, detail="DATABASE_URL não configurada no servidor.")

    with psycopg.connect(admin_conninfo, row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO crm_copilot.cfg_usuarios (
                    email, nome_exibicao, area, ativo, pode_ver_pii,
                    is_admin, resorts_permitidos, atualizado_em
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, NOW())
                ON CONFLICT (email) DO UPDATE SET
                    nome_exibicao      = EXCLUDED.nome_exibicao,
                    area               = EXCLUDED.area,
                    ativo              = EXCLUDED.ativo,
                    pode_ver_pii       = EXCLUDED.pode_ver_pii,
                    is_admin           = EXCLUDED.is_admin,
                    resorts_permitidos = EXCLUDED.resorts_permitidos,
                    atualizado_em      = NOW()
                RETURNING email, nome_exibicao, area, ativo, pode_ver_pii,
                          is_admin, resorts_permitidos, criado_em, atualizado_em;
                """,
                (
                    target_email,
                    nome,
                    area,
                    payload.ativo,
                    payload.pode_ver_pii,
                    payload.is_admin,
                    resorts_db_val,
                ),
            )
            r = cur.fetchone()
        conn.commit()

    return AdminUserItem(
        email=str(r["email"]),
        nome_exibicao=r.get("nome_exibicao"),
        area=r.get("area"),
        ativo=bool(r["ativo"]),
        pode_ver_pii=bool(r["pode_ver_pii"]),
        is_admin=bool(r["is_admin"]),
        allowed_resorts=effective_resorts,
        criado_em=_serialize_value(r.get("criado_em")),
        atualizado_em=_serialize_value(r.get("atualizado_em")),
    )


@app.post("/v1/chat/admin/users/delete")
def admin_delete_user(
    payload: AdminUserDeleteRequest,
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
) -> dict[str, Any]:
    settings = get_settings()
    _verify_api_key(x_api_key, settings)
    admin_access = _require_admin(payload.admin_email, settings)

    target_email = payload.target_email.strip().lower()
    if target_email == admin_access.email:
        raise HTTPException(
            status_code=400,
            detail="Você não pode remover a própria conta de Administrador.",
        )

    admin_conninfo = settings.audit_pg_conninfo
    if not admin_conninfo:
        raise HTTPException(status_code=503, detail="DATABASE_URL não configurada no servidor.")

    with psycopg.connect(admin_conninfo) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM crm_copilot.cfg_usuarios WHERE LOWER(email) = %s;",
                (target_email,),
            )
            deleted = cur.rowcount or 0
        conn.commit()
    return {"deleted": deleted, "email": target_email}


@app.post("/v1/chat/admin/audit", response_model=AdminAuditListResponse)
def admin_get_audit_log(
    payload: AdminAuditRequest,
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
) -> AdminAuditListResponse:
    settings = get_settings()
    _verify_api_key(x_api_key, settings)
    _require_admin(payload.admin_email, settings)

    admin_conninfo = settings.audit_pg_conninfo
    if not admin_conninfo:
        return AdminAuditListResponse(items=[])

    clauses: list[str] = []
    params: list[Any] = []

    if payload.filter_email and payload.filter_email.strip():
        clauses.append("LOWER(email_usuario) LIKE %s")
        params.append(f"%{payload.filter_email.strip().lower()}%")

    st = (payload.filter_status or "").strip().upper()
    if st == "ERRORS":
        clauses.append("status <> 'OK'")
    elif st and st != "ALL":
        clauses.append("UPPER(status) = %s")
        params.append(st)

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(payload.limit)

    with psycopg.connect(admin_conninfo, row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT id, criado_em, email_usuario, autorizado, pode_ver_pii,
                       status, qtd_linhas, latencia_ms, pergunta, sql_gerado, mensagem_erro
                FROM crm_copilot.audit_log
                {where_sql}
                ORDER BY criado_em DESC, id DESC
                LIMIT %s;
                """,
                params,
            )
            rows = cur.fetchall()

    items = [
        AdminAuditItem(
            id=int(r["id"]),
            criado_em=_serialize_value(r["criado_em"]),
            email_usuario=str(r["email_usuario"]),
            autorizado=bool(r["autorizado"]),
            pode_ver_pii=bool(r["pode_ver_pii"]),
            status=str(r["status"]),
            qtd_linhas=int(r.get("qtd_linhas") or 0),
            latencia_ms=int(r.get("latencia_ms") or 0),
            pergunta=str(r["pergunta"]),
            sql_gerado=r.get("sql_gerado"),
            mensagem_erro=r.get("mensagem_erro"),
        )
        for r in rows
    ]
    return AdminAuditListResponse(items=items)


@app.post("/v1/chat/admin/test-sql", response_model=AdminTestSqlResponse)
def admin_test_sql(
    payload: AdminTestSqlRequest,
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
) -> AdminTestSqlResponse:
    """
    Permite ao Administrador testar/depurar SQLs da auditoria diretamente em modo
    somente-leitura (`copilot_ro` + `sql_guard`), retornando o resultado tabular ou
    a mensagem técnica exata do PostgreSQL / SQL Guard.
    """
    started = time.perf_counter()
    settings = get_settings()
    _verify_api_key(x_api_key, settings)
    _require_admin(payload.admin_email, settings)

    try:
        validated_sql = validate_and_enforce_sql(payload.sql, max_rows=settings.copilot_max_rows)
    except SQLValidationError as exc:
        elapsed = int((time.perf_counter() - started) * 1000)
        return AdminTestSqlResponse(
            ok=False,
            latency_ms=elapsed,
            error_detail=f"[SQL Guard] {exc}",
        )

    try:
        columns, rows = _execute_readonly_sql(validated_sql, settings)
        elapsed = int((time.perf_counter() - started) * 1000)
        return AdminTestSqlResponse(
            ok=True,
            validated_sql=validated_sql,
            columns=columns,
            rows=rows,
            row_count=len(rows),
            latency_ms=elapsed,
        )
    except psycopg.Error as exc:
        elapsed = int((time.perf_counter() - started) * 1000)
        return AdminTestSqlResponse(
            ok=False,
            validated_sql=validated_sql,
            latency_ms=elapsed,
            error_detail=f"[PostgreSQL] {exc}",
        )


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
    active_resort_filter = resolve_effective_resorts(payload.resorts, access.allowed_resorts)

    try:
        # 1. Text-to-SQL (nenhum dado de hóspede vai para o Gemini nesta etapa)
        sql_result = await gemini.question_to_sql(
            payload.question,
            resorts=active_resort_filter,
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
        #    (com até 2 tentativas silenciosas de auto-reparo Zero-PII em caso de erro SQL)
        columns: list[str] = []
        rows: list[dict[str, Any]] = []
        for attempt in range(3):
            try:
                columns, rows = _execute_readonly_sql(validated_sql, settings)
                break
            except psycopg.Error as db_exc:
                if attempt >= 2:
                    raise
                logger.warning(
                    "Erro PostgreSQL na tentativa %d (tentando auto-reparo Zero-PII): %s",
                    attempt + 1,
                    db_exc,
                )
                repaired_raw = await gemini.repair_sql(
                    question=payload.question,
                    failed_sql=validated_sql,
                    pg_error=str(db_exc),
                    resorts=active_resort_filter,
                )
                if not repaired_raw:
                    raise
                validated_sql = validate_and_enforce_sql(repaired_raw, max_rows=settings.copilot_max_rows)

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
