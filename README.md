# Copiloto Inteligência CRM — Carmel Hotéis

Assistente analítico com **Gemini API + FastAPI + PostgreSQL Read-Only** integrado ao **Google Workspace (Web App via Apps Script)**, com controle de acesso por conta de e-mail da organização, **Zero-PII enviado à IA** e porta `5432` isolada na rede Docker `db-net`.

## Arquitetura

```text
[Google Workspace Web App (Apps Script)]
   │  Login corporativo + Session.getActiveUser().getEmail()
   │  HTTPS 443 + Header X-API-Key
   ▼
[Caddy Reverse Proxy (rede db-net)]
   │  api-crm.seudominio.com.br -> carmel-copilot-api:8000
   ▼
[Container: carmel-copilot-api (Dockge — rede db-net)]
   ├── ACL por e-mail (crm_opera.cfg_copilot_usuarios / .env)
   ├── Gemini API (Text-to-SQL + Resumo Executivo Zero-PII)
   ├── SQL Guard (somente SELECT em crm_opera + LIMIT 200)
   └── Role copilot_ro no PostgreSQL (read-only + timeout 8s)
```

## Passo a passo de implantação

### 1. Preparar o PostgreSQL (uma única vez)
1. Execute `sql/01_copilot_tables.sql` (cria `crm_opera.cfg_copilot_usuarios` e `crm_staging.copilot_audit_log`).
2. Edite a senha em `sql/02_copilot_readonly_role.sql` e execute como admin do Postgres para criar a role `copilot_ro`.
3. Cadastre os e-mails autorizados:
   ```sql
   INSERT INTO crm_opera.cfg_copilot_usuarios (email, nome_exibicao, area, ativo, pode_ver_pii)
   VALUES
     ('admin@carmelhoteis.com.br', 'Admin TI', 'TI', TRUE, TRUE),
     ('diretoria@carmelhoteis.com.br', 'Diretoria', 'Gestão', TRUE, FALSE)
   ON CONFLICT (email) DO UPDATE
   SET ativo = EXCLUDED.ativo, pode_ver_pii = EXCLUDED.pode_ver_pii, atualizado_em = NOW();
   ```

### 2. Criar a Stack no Dockge
1. No **Dockge**, clique em **+ Compose** com o nome `copiloto-inteligencia-crm`.
2. Cole `compose.yaml` no editor e `.env.example` na aba **.env**, preenchendo `COPILOT_API_KEY`, `COPILOT_GEMINI_API_KEY` (com Billing ativado para LGPD) e `COPILOT_DB_PASSWORD`.
3. No seu `Caddyfile` (que já está na rede `db-net`), adicione:
   ```caddy
   api-crm.seudominio.com.br {
       reverse_proxy carmel-copilot-api:8000
   }
   ```
4. Recarregue o Caddy e teste `https://api-crm.seudominio.com.br/health` (`{"status":"ok"}`).

### 3. Publicar o Web App no Google Apps Script
Siga o guia em `apps-script/README.md`.
