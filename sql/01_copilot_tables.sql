-- ============================================================================
-- 01_copilot_tables.sql
-- Schema exclusivo `crm_copilot` para Controle de Acesso por E-mail e Auditoria LGPD.
-- Mantém os schemas da ETL (`crm_opera` e `crm_staging`) 100% intocados.
-- ============================================================================

CREATE SCHEMA IF NOT EXISTS crm_copilot;

-- Controle granular de contas de e-mail autorizadas a usar o Web App
CREATE TABLE IF NOT EXISTS crm_copilot.cfg_usuarios (
    email               TEXT PRIMARY KEY,
    nome_exibicao       TEXT,
    area                VARCHAR(60),
    ativo               BOOLEAN NOT NULL DEFAULT TRUE,
    pode_ver_pii        BOOLEAN NOT NULL DEFAULT FALSE,
    is_admin            BOOLEAN NOT NULL DEFAULT FALSE,
    resorts_permitidos  TEXT,
    criado_em           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    atualizado_em       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_copilot_email_lower CHECK (email = LOWER(TRIM(email)))
);

ALTER TABLE crm_copilot.cfg_usuarios
    ADD COLUMN IF NOT EXISTS is_admin BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE crm_copilot.cfg_usuarios
    ADD COLUMN IF NOT EXISTS resorts_permitidos TEXT;

COMMENT ON TABLE crm_copilot.cfg_usuarios IS
    'Lista de e-mails corporativos do Google Workspace autorizados a consultar o Copiloto Inteligência CRM.';
COMMENT ON COLUMN crm_copilot.cfg_usuarios.pode_ver_pii IS
    'Se TRUE, exibe e permite exportar CPF e e-mail dos hóspedes (ex.: Marketing). Se FALSE, oculta PII (ex.: Diretoria).';
COMMENT ON COLUMN crm_copilot.cfg_usuarios.is_admin IS
    'Se TRUE, libera o Painel Admin no Web App para adicionar/editar usuários e visualizar auditoria LGPD.';
COMMENT ON COLUMN crm_copilot.cfg_usuarios.resorts_permitidos IS
    'Lista separada por vírgula (ex.: CUMBUCO,TAIBA). NULL ou vazio significa acesso a todas as 4 bases.';

-- Auditoria completa de todas as consultas (rastreabilidade LGPD)
CREATE TABLE IF NOT EXISTS crm_copilot.audit_log (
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
    ON crm_copilot.audit_log (email_usuario, criado_em DESC);

-- Histórico persistente de consultas por conta de e-mail (para barra lateral do Web App)
CREATE TABLE IF NOT EXISTS crm_copilot.chat_history (
    id                  BIGSERIAL PRIMARY KEY,
    criado_em           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    email_usuario       TEXT NOT NULL,
    resorts_filtro      TEXT,
    pergunta            TEXT NOT NULL,
    summary             TEXT NOT NULL,
    sql_gerado          TEXT,
    columns_json        JSONB NOT NULL DEFAULT '[]'::jsonb,
    rows_json           JSONB NOT NULL DEFAULT '[]'::jsonb,
    row_count           INTEGER NOT NULL DEFAULT 0,
    hidden_pii_json     JSONB NOT NULL DEFAULT '[]'::jsonb,
    latency_ms          INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_copilot_history_usuario_data
    ON crm_copilot.chat_history (email_usuario, criado_em DESC);
