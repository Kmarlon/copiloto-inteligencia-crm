-- ============================================================================
-- 05_copilot_readonly_role.sql
-- Script administrativo (executar UMA VEZ como superusuário / admin do Postgres)
-- Cria a role estritamente somente-leitura `copilot_ro` para o serviço
-- `carmel-copilot-api`, com isolamento físico no schema `crm_opera`.
--
-- IMPORTANTE: Troque 'TROQUE_ESTA_SENHA_FORTE_COPILOT' antes de executar!
-- ============================================================================

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'copilot_ro') THEN
        CREATE ROLE copilot_ro LOGIN PASSWORD 'TROQUE_ESTA_SENHA_FORTE_COPILOT';
    END IF;
END
$$;

-- Trava física no SGBD: somente leitura + timeout de 8s para impedir queries pesadas
ALTER ROLE copilot_ro SET default_transaction_read_only = on;
ALTER ROLE copilot_ro SET statement_timeout = '8s';
ALTER ROLE copilot_ro SET search_path = crm_opera;

-- Permite conexão no banco atual (substitua crm_marketing se o nome do banco for outro)
GRANT CONNECT ON DATABASE crm_marketing TO copilot_ro;

-- Bloqueia acesso explícito aos schemas fora da camada analítica (staging e copilot)
REVOKE ALL ON SCHEMA public FROM copilot_ro;
REVOKE ALL ON SCHEMA crm_staging FROM copilot_ro;
REVOKE ALL ON SCHEMA crm_copilot FROM copilot_ro;

-- Concede SELECT estrito apenas no schema analítico `crm_opera`
GRANT USAGE ON SCHEMA crm_opera TO copilot_ro;
GRANT SELECT ON ALL TABLES IN SCHEMA crm_opera TO copilot_ro;

-- Garante que novas tabelas/views futuras em `crm_opera` também herdem SELECT
-- (Execute conectado com o mesmo usuário dono das tabelas/views de crm_opera)
ALTER DEFAULT PRIVILEGES IN SCHEMA crm_opera
    GRANT SELECT ON TABLES TO copilot_ro;

-- Exemplo de cadastro inicial de usuários autorizados (edite para os e-mails reais da Carmel):
-- INSERT INTO crm_opera.cfg_copilot_usuarios (email, nome_exibicao, area, ativo, pode_ver_pii)
-- VALUES
--     ('seu.email@carmelhoteis.com.br', 'Admin TI', 'TI', TRUE, TRUE),
--     ('gestor@carmelhoteis.com.br', 'Diretoria', 'Diretoria', TRUE, FALSE)
-- ON CONFLICT (email) DO UPDATE SET
--     ativo = EXCLUDED.ativo,
--     pode_ver_pii = EXCLUDED.pode_ver_pii,
--     atualizado_em = NOW();
