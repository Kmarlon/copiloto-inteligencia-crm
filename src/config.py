from __future__ import annotations

from typing import Optional
from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Configurações carregadas via variáveis de ambiente (.env no Dockge)."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- Autenticação da API ---
    copilot_api_key: str = Field(default="", alias="COPILOT_API_KEY")

    # --- LLM (Gemini API nativa ou OpenRouter para testes) ---
    copilot_llm_provider: str = Field(
        default="auto",
        validation_alias=AliasChoices("COPILOT_LLM_PROVIDER", "LLM_PROVIDER"),
    )
    copilot_gemini_api_key: str = Field(
        default="",
        validation_alias=AliasChoices(
            "COPILOT_GEMINI_API_KEY",
            "OPENROUTER_API_KEY",
            "GEMINI_API_KEY",
        ),
    )
    copilot_gemini_model: str = Field(
        default="gemini-2.5-flash",
        validation_alias=AliasChoices("COPILOT_GEMINI_MODEL", "LLM_MODEL"),
    )
    copilot_openrouter_base_url: str = Field(
        default="https://openrouter.ai/api/v1",
        alias="COPILOT_OPENROUTER_BASE_URL",
    )

    # --- PostgreSQL (Rede interna Docker db-net) ---
    db_host: str = Field(default="postgres", alias="DB_HOST")
    db_port: int = Field(default=5432, alias="DB_PORT")
    db_name: str = Field(default="crm_marketing", alias="DB_NAME")
    db_sslmode: str = Field(default="prefer", alias="DB_SSLMODE")

    copilot_db_url: Optional[str] = Field(default=None, alias="COPILOT_DB_URL")
    copilot_db_user: str = Field(default="copilot_ro", alias="COPILOT_DB_USER")
    copilot_db_password: str = Field(default="", alias="COPILOT_DB_PASSWORD")

    audit_db_url: Optional[str] = Field(default=None, alias="AUDIT_DB_URL")
    audit_db_user: str = Field(default="", alias="AUDIT_DB_USER")
    audit_db_password: str = Field(default="", alias="AUDIT_DB_PASSWORD")

    # --- Controle de Acesso por E-mail (Google Workspace) ---
    copilot_allowed_domains: str = Field(default="", alias="COPILOT_ALLOWED_DOMAINS")
    copilot_allowed_emails: str = Field(default="", alias="COPILOT_ALLOWED_EMAILS")
    copilot_pii_emails: str = Field(default="", alias="COPILOT_PII_EMAILS")

    # --- Limites ---
    copilot_max_rows: int = Field(default=200, alias="COPILOT_MAX_ROWS")
    copilot_statement_timeout_ms: int = Field(default=8000, alias="COPILOT_STATEMENT_TIMEOUT_MS")
    log_level: str = Field(default="INFO", alias="LOG_LEVEL")

    @property
    def copilot_allowed_domains_set(self) -> set[str]:
        return {
            d.strip().lower().lstrip("@")
            for d in self.copilot_allowed_domains.split(",")
            if d.strip()
        }

    @property
    def copilot_allowed_emails_set(self) -> set[str]:
        return {e.strip().lower() for e in self.copilot_allowed_emails.split(",") if e.strip()}

    @property
    def copilot_pii_emails_set(self) -> set[str]:
        return {e.strip().lower() for e in self.copilot_pii_emails.split(",") if e.strip()}

    @property
    def copilot_pg_conninfo(self) -> str:
        """Conexão somente-leitura (`copilot_ro`) para consultas SQL da IA."""
        if self.copilot_db_url:
            return self.copilot_db_url
        return (
            f"host={self.db_host} "
            f"port={self.db_port} "
            f"dbname={self.db_name} "
            f"user={self.copilot_db_user} "
            f"password={self.copilot_db_password} "
            f"sslmode={self.db_sslmode}"
        )

    @property
    def audit_pg_conninfo(self) -> Optional[str]:
        """Conexão opcional para gravar auditoria LGPD em `crm_staging.copilot_audit_log`."""
        if self.audit_db_url:
            return self.audit_db_url
        if not self.audit_db_user or not self.audit_db_password:
            return None
        return (
            f"host={self.db_host} "
            f"port={self.db_port} "
            f"dbname={self.db_name} "
            f"user={self.audit_db_user} "
            f"password={self.audit_db_password} "
            f"sslmode={self.db_sslmode}"
        )


def get_settings() -> Settings:
    return Settings()
