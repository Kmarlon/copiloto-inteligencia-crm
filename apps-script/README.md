# Implantação do Web App — Carmel Inteligência CRM (Google Apps Script + Caddy)

## 1. Preparar o PostgreSQL (uma única vez)
1. Aplique as tabelas de ACL e auditoria:
   ```bash
   docker compose exec carmel-ohip-etl python -m src.cli init-db
   ```
2. Edite a senha em `sql/05_copilot_readonly_role.sql` e execute-o como administrador do PostgreSQL para criar a role `copilot_ro` (somente leitura em `crm_opera`, timeout de 8s, zero acesso a `crm_staging`).
3. Cadastre os e-mails corporativos autorizados:
   ```sql
   INSERT INTO crm_opera.cfg_copilot_usuarios (email, nome_exibicao, area, ativo, pode_ver_pii)
   VALUES
     ('marketing@carmelhoteis.com.br', 'Equipe Marketing', 'Marketing', TRUE, TRUE),
     ('diretoria@carmelhoteis.com.br', 'Diretoria', 'Gestão', TRUE, FALSE)
   ON CONFLICT (email) DO UPDATE
   SET ativo = EXCLUDED.ativo, pode_ver_pii = EXCLUDED.pode_ver_pii, atualizado_em = NOW();
   ```

## 2. Configurar `.env` no Dockge e Caddy
1. No painel `.env` da stack no Dockge, preencha as variáveis da seção `# --- 5. Carmel Inteligência CRM ---` do `.env.example` (gere um token forte para `COPILOT_API_KEY` e use chave da **Gemini API com Billing ativado** para conformidade LGPD).
2. No seu `Caddyfile` (que já está na rede `db-net`), adicione:
   ```caddy
   api-crm.seudominio.com.br {
       reverse_proxy carmel-copilot-api:8000
   }
   ```
3. Recarregue o Caddy e valide `https://api-crm.seudominio.com.br/health` (deve retornar `{"status":"ok"}`).

## 3. Publicar o Web App no Google Apps Script
1. Acesse [script.google.com](https://script.google.com) logado na **conta admin/TI do Google Workspace**.
2. Crie um novo projeto chamado **Carmel Inteligência CRM**.
3. Em **Configurações do Projeto (⚙️)**:
   * Marque **Mostrar o arquivo de manifesto "appsscript.json" no editor**.
   * Em **Propriedades do Script**, adicione:
     * `API_BASE_URL` = `https://api-crm.seudominio.com.br`
     * `COPILOT_API_KEY` = mesmo valor configurado no Dockge.
4. No editor (`<>`), cole os arquivos modulares desta pasta (usando o botão **`+` → HTML** para cada arquivo `.html`):
   * `appsscript.json`
   * `Code.gs` (ou `Código.gs`) — inclui o helper `include(filename)` e pontes para a API
   * `Index.html` — estrutura HTML principal (carrega os parciais abaixo via `<?!= include('...'); ?>`)
   * `Styles.html` — tema escuro, layout responsivo, gráficos e modal Admin
   * `App.html` — núcleo do chat, filtro de bases ativas, histórico lateral e exportação CSV
   * `Prompts.html` — catálogo das 72 consultas sugeridas (Marketing, Comercial e Experiências & A&B)
   * `Charts.html` — motor de gráficos SVG (Pizza, Colunas, Barras, Lollipop e KPIs)
   * `Admin.html` — Painel Admin (usuários, permissões, auditoria LGPD e Console SQL)
5. Clique em **Implantar → Nova implantação → App da Web**:
   * **Executar como:** `Eu` (conta admin/TI)
   * **Quem pode acessar:** `Qualquer pessoa em [sua organização]`
6. Copie a URL gerada e compartilhe com os usuários autorizados.
