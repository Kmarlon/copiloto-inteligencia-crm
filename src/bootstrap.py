from __future__ import annotations

import logging

import psycopg
from psycopg import sql as pg_sql

from src.config import BASE_DIR, Settings, get_settings

logger = logging.getLogger("carmel_copilot.bootstrap")


def run_bootstrap(settings: Settings) -> None:
    """
    Inicialização automática e idempotente do PostgreSQL usando `DATABASE_URL`:
    1. Aplica `sql/01_copilot_tables.sql` (cria `cfg_copilot_usuarios` e `copilot_audit_log`).
    2. Se `COPILOT_DB_PASSWORD` estiver definido, cria ou atualiza a role somente-leitura
       `copilot_ro` com isolamento físico em `crm_opera` e timeout de 8s.
    3. Semeia em `crm_opera.cfg_copilot_usuarios` os e-mails definidos em `COPILOT_ALLOWED_EMAILS`.
    """
    admin_conninfo = settings.audit_pg_conninfo
    if not admin_conninfo:
        logger.info("DATABASE_URL não configurada; pulando bootstrap automático do banco.")
        return

    _, _, dbname, _ = settings.parsed_db_target
    tables_sql = (BASE_DIR / "sql" / "01_copilot_tables.sql").read_text(encoding="utf-8")

    with psycopg.connect(admin_conninfo) as conn:
        with conn.cursor() as cur:
            # 1. Tabelas de ACL e Auditoria
            cur.execute(tables_sql)
            logger.info("Tabelas de controle e auditoria do Copiloto verificadas/criadas.")

            # 2. Role somente-leitura `copilot_ro` (se COPILOT_DB_PASSWORD estiver definido)
            role_name = settings.copilot_db_user.strip()
            role_password = settings.copilot_db_password.strip()
            if role_name and role_password:
                cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s;", (role_name,))
                exists = cur.fetchone() is not None
                role_ident = pg_sql.Identifier(role_name)
                db_ident = pg_sql.Identifier(dbname)
                timeout_str = f"{int(settings.copilot_statement_timeout_ms)}ms"

                if not exists:
                    cur.execute(
                        pg_sql.SQL("CREATE ROLE {} LOGIN PASSWORD {};").format(
                            role_ident, pg_sql.Literal(role_password)
                        )
                    )
                    logger.info("Role '%s' criada com sucesso.", role_name)
                else:
                    cur.execute(
                        pg_sql.SQL("ALTER ROLE {} WITH LOGIN PASSWORD {};").format(
                            role_ident, pg_sql.Literal(role_password)
                        )
                    )
                    logger.info("Senha/configuração da role '%s' sincronizada.", role_name)

                cur.execute(
                    pg_sql.SQL("ALTER ROLE {} SET default_transaction_read_only = on;").format(role_ident)
                )
                cur.execute(
                    pg_sql.SQL("ALTER ROLE {} SET statement_timeout = {};").format(
                        role_ident, pg_sql.Literal(timeout_str)
                    )
                )
                cur.execute(
                    pg_sql.SQL("ALTER ROLE {} SET search_path = crm_opera;").format(role_ident)
                )
                cur.execute(
                    pg_sql.SQL("GRANT CONNECT ON DATABASE {} TO {};").format(db_ident, role_ident)
                )
                cur.execute(pg_sql.SQL("REVOKE ALL ON SCHEMA public FROM {};").format(role_ident))
                cur.execute(pg_sql.SQL("REVOKE ALL ON SCHEMA crm_staging FROM {};").format(role_ident))
                cur.execute(pg_sql.SQL("REVOKE ALL ON SCHEMA crm_copilot FROM {};").format(role_ident))
                cur.execute(pg_sql.SQL("GRANT USAGE ON SCHEMA crm_opera TO {};").format(role_ident))
                cur.execute(
                    pg_sql.SQL("GRANT SELECT ON ALL TABLES IN SCHEMA crm_opera TO {};").format(role_ident)
                )
                cur.execute(
                    pg_sql.SQL(
                        "ALTER DEFAULT PRIVILEGES IN SCHEMA crm_opera GRANT SELECT ON TABLES TO {};"
                    ).format(role_ident)
                )
                logger.info(
                    "Permissões somente-leitura em '%s.crm_opera' aplicadas para role '%s'.",
                    dbname,
                    role_name,
                )

            # 3. Seed inicial de e-mails autorizados e administradores a partir do .env
            pii_set = settings.copilot_pii_emails_set
            admin_set = settings.copilot_admin_emails_set
            for email in sorted(settings.copilot_allowed_emails_set):
                cur.execute(
                    """
                    INSERT INTO crm_copilot.cfg_usuarios (
                        email, nome_exibicao, area, ativo, pode_ver_pii, is_admin
                    ) VALUES (%s, %s, %s, TRUE, %s, %s)
                    ON CONFLICT (email) DO NOTHING;
                    """,
                    (email, email.split("@")[0], "Workspace", email in pii_set, email in admin_set),
                )

            # Garante que administradores configurados em COPILOT_ADMIN_EMAILS sempre tenham perfil Admin ativo
            for admin_email in sorted(admin_set):
                cur.execute(
                    """
                    INSERT INTO crm_copilot.cfg_usuarios (
                        email, nome_exibicao, area, ativo, pode_ver_pii, is_admin
                    ) VALUES (%s, %s, 'TI / Admin', TRUE, TRUE, TRUE)
                    ON CONFLICT (email) DO UPDATE SET
                        is_admin      = TRUE,
                        ativo         = TRUE,
                        atualizado_em = NOW();
                    """,
                    (admin_email, admin_email.split("@")[0]),
                )
        conn.commit()

    # 4. Índices analíticos de leitura em crm_opera (idempotente e tolerante caso tabelas ainda não existam)
    perf_indexes = [
        "CREATE INDEX IF NOT EXISTS idx_copilot_fato_res_cpf ON crm_opera.fato_reserva_consumo (cpf_normalizado);",
        "CREATE INDEX IF NOT EXISTS idx_copilot_fato_res_resort_checkin ON crm_opera.fato_reserva_consumo (resort, data_checkin);",
        "CREATE INDEX IF NOT EXISTS idx_copilot_fato_res_status ON crm_opera.fato_reserva_consumo (status_reserva);",
        "CREATE INDEX IF NOT EXISTS idx_copilot_simphony_resort_resv ON crm_opera.fato_consumo_simphony_itens (resort, resv_name_id);",
        "CREATE INDEX IF NOT EXISTS idx_copilot_simphony_cpf ON crm_opera.fato_consumo_simphony_itens (cpf_normalizado);",
        "CREATE INDEX IF NOT EXISTS idx_copilot_dim_hospede_pais_uf ON crm_opera.dim_hospede_cpf (pais, estado);",
    ]
    try:
        with psycopg.connect(admin_conninfo, autocommit=True) as idx_conn:
            with idx_conn.cursor() as idx_cur:
                for ddl in perf_indexes:
                    try:
                        idx_cur.execute(ddl)
                    except Exception as idx_exc:
                        logger.warning("Índice opcional não aplicado (%s): %s", ddl.split()[4], idx_exc)
        logger.info("Índices analíticos de performance em crm_opera verificados/criados.")
    except Exception as exc:
        logger.warning("Não foi possível verificar índices analíticos em crm_opera: %s", exc)

    logger.info("Bootstrap do Copiloto concluído com sucesso no banco '%s'.", dbname)


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )
    run_bootstrap(get_settings())
