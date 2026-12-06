# Guia de Implementação & Handoff — Copiloto Inteligência CRM (Apps Script Web App)

> Documento de continuidade para concluir a publicação do **Web App no Google Apps Script** (ou retomar em outro chat).

---

## 1. Estado Atual da Infraestrutura (Já Concluído e Validado)

* **Repositório GitHub:** `https://github.com/Kmarlon/copiloto-inteligencia-crm` (branch `main`, CI + GHCR + auto-deploy Dockge ativos)
* **Stack no Dockge:** `copiloto-inteligencia-crm` → container `carmel-copilot-api` expondo `127.0.0.1:8011:8000` na rede externa `db-net`
* **Proxy Reverso (Caddy HTTPS):** `https://copiloto-crm.aws.carmelhoteis.com.br`
  * Rotas liberadas para o Google Apps Script: `/health` e `/v1/chat/*` (protegidas por `X-API-Key` + ACL por e-mail)
  * Demais caminhos bloqueados pelo snippet `import restrito`
* **PostgreSQL (Bootstrap Automático via `DATABASE_URL`):**
  * Schema exclusivo **`crm_copilot`**:
    * `crm_copilot.cfg_usuarios` (controle granular por e-mail + flag `pode_ver_pii`)
    * `crm_copilot.audit_log` (auditoria LGPD de todas as consultas)
  * Role física somente-leitura **`copilot_ro`**:
    * `default_transaction_read_only = on`, `statement_timeout = 8000ms`
    * `GRANT SELECT` exclusivo em `crm_opera` (sem acesso a `crm_staging`, `crm_copilot` ou `public`)
* **Provedor LLM (Ambiente de Teste):**
  * OpenRouter (`COPILOT_LLM_PROVIDER=openrouter`, modelo `google/gemini-2.5-flash-lite`)
  * Teste ponta a ponta validado em produção (`POST /v1/chat/ask` → `200 OK`, `1131 ms`, retornando `2018` hóspedes únicos de `crm_opera.dim_hospede_cpf`).
* **Apresentação Executiva para Diretoria:** `docs/Apresentacao_Diretoria_Carmel_IA_CRM.pdf`

---

## 2. Próximo Passo: Publicar o Web App no Google Apps Script

### Pré-requisito
Estar logado no navegador na conta corporativa **`@carmelhoteis.com.br`** em https://script.google.com (não usar conta `@gmail.com` pessoal, pois o manifesto exige acesso restrito ao domínio).

### Passo a passo
1. Em https://script.google.com, clique em **+ Novo projeto** e renomeie para:
   **`Copiloto Inteligência CRM`**
2. Abra **⚙️ Configurações do Projeto**:
   * Marque **Mostrar o arquivo de manifesto "appsscript.json" no editor**.
   * Em **Propriedades do Script**, adicione:
     * `API_BASE_URL` = `https://copiloto-crm.aws.carmelhoteis.com.br`
     * `COPILOT_API_KEY` = *(mesmo token configurado em `COPILOT_API_KEY` no `.env` do Dockge)*
   * Salve as propriedades.
3. Volte ao **Editor (`<>`)** e cole os 3 arquivos prontos desta pasta:
   * `appsscript.json` ← conteúdo de `apps-script/appsscript.json`
   * `Código.gs` (ou `Code.gs`) ← conteúdo de `apps-script/Code.gs`
   * Clique em **`+` → HTML**, crie o arquivo com o nome exato **`Index`** (`Index.html`) ← conteúdo de `apps-script/Index.html`
   * Salve todos os arquivos (`Ctrl+S`).
4. Clique em **Implantar → Nova implantação**:
   * **Tipo:** `App da Web`
   * **Descrição:** `v1 - MVP Copiloto CRM`
   * **Executar como:** `Eu` (conta admin `@carmelhoteis.com.br`)
   * **Quem pode acessar:** `Qualquer pessoa em carmelhoteis.com.br`
   * Clique em **Implantar** e aprove a janela de autorização OAuth do Google.
5. Abra a **URL do App da Web** gerada e valide:
   * O cabeçalho deve exibir seu e-mail `@carmelhoteis.com.br` + perfil (`PII liberado` ou `Sem PII (LGPD)`).
   * Clique em um dos botões de pergunta sugerida e verifique a resposta executiva, a tabela, o botão **Ver SQL** e o **Baixar CSV**.

---

## 3. Operação Diária & Virada para Produção (LGPD)

### Liberar ou revogar usuários (sem alterar código)
```sql
-- Liberar Marketing (pode ver/exportar CPF e e-mail)
INSERT INTO crm_copilot.cfg_usuarios (email, nome_exibicao, area, ativo, pode_ver_pii)
VALUES ('usuario.mkt@carmelhoteis.com.br', 'Nome', 'Marketing', TRUE, TRUE)
ON CONFLICT (email) DO UPDATE
SET ativo = EXCLUDED.ativo, pode_ver_pii = EXCLUDED.pode_ver_pii, atualizado_em = NOW();

-- Liberar Diretoria / Gestores (sem CPF e e-mail - LGPD)
INSERT INTO crm_copilot.cfg_usuarios (email, nome_exibicao, area, ativo, pode_ver_pii)
VALUES ('diretor@carmelhoteis.com.br', 'Nome', 'Diretoria', TRUE, FALSE)
ON CONFLICT (email) DO UPDATE
SET ativo = EXCLUDED.ativo, pode_ver_pii = EXCLUDED.pode_ver_pii, atualizado_em = NOW();

-- Revogar acesso imediatamente
UPDATE crm_copilot.cfg_usuarios
SET ativo = FALSE, atualizado_em = NOW()
WHERE email = 'ex.usuario@carmelhoteis.com.br';
```

### Consultar auditoria de uso (LGPD)
```sql
SELECT criado_em, email_usuario, status, qtd_linhas, latencia_ms, pergunta
FROM crm_copilot.audit_log
ORDER BY criado_em DESC
LIMIT 50;
```

### Trocar de OpenRouter (teste) para Google Gemini API oficial (produção LGPD)
No painel **.env** da stack `copiloto-inteligencia-crm` no Dockge, basta alterar estas 3 linhas e reiniciar (sem alterar código):
```env
COPILOT_LLM_PROVIDER=gemini
COPILOT_GEMINI_API_KEY=SUA_CHAVE_GEMINI_API_COM_BILLING
COPILOT_GEMINI_MODEL=gemini-2.5-flash
```
