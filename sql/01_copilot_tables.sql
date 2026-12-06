-- ============================================================================
-- 04_copilot_tables.sql
-- Tabelas de Controle de Acesso por E-mail (Workspace) e Auditoria LGPD
-- Aplicado automaticamente pelo `python -m src.cli init-db`.
-- ============================================================================

CREATE SCHEMA IF NOT EXISTS crm_opera;
CREATE SCHEMA IF NOT EXISTS crm_staging;

-- Controle granular de contas de e-mail autorizadas a usar o Web App
CREATE TABLE IF NOT EXISTS crm_opera.cfg_copilot_usuarios (
    email           TEXT PRIMARY KEY,
    nome_exibicao   TEXT,
    area            VARCHAR(60),
    ativo           BOOLEAN NOT NULL DEFAULT TRUE,
    pode_ver_pii    BOOLEAN NOT NULL DEFAULT FALSE,
    criado_em       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    atualizado_em   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_copilot_email_lower CHECK (email = LOWER(TRIM(email)))
);

COMMENT ON TABLE crm_opera.cfg_copilot_usuarios IS
    'Lista de e-mails corporativos do Google Workspace autorizados a consultar o Carmel Inteligência CRM.';
COMMENT ON COLUMN crm_opera.cfg_copilot_usuarios.pode_ver_pii IS
    'Se TRUE, exibe e permite exportar CPF e e-mail dos hóspedes (ex.: Marketing). Se FALSE, mascara/oculta PII (ex.: Gestores).';

-- Auditoria completa de todas as consultas (rastreabilidade LGPD)
CREATE TABLE IF NOT EXISTS crm_staging.copilot_audit_log (
    id                  BIGSERIAL PRIMARY KEY,
    criado_em           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    email_usuario       TEXT NOT NULL,
    autorizado          BOOLEAN NOT NULL,
    pode_ver_pii        BOOLEAN NOT NULL DEFAULT FALSE,
    pergunta            TEXT NOT NULL,
    sql_gerado          TEXT,
    status              VARCHAR(30) NOT NULL,
    qtd_linhas          INTEGER NOT NULL DEFAULT 0,
    latencia_ms         INTEGER NOT NULL DEFAULT 0,
    mensagem_erro       TEXT
);

CREATE INDEX IF NOT EXISTS idx_copilot_audit_usuario_data
    ON crm_staging.copilot_audit_log (email_usuario, criado_em DESC);
