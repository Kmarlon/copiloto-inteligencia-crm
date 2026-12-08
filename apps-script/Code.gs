/**
 * Carmel Inteligência CRM — Google Apps Script Web App
 *
 * Configure nas Propriedades do Script (Configurações do Projeto > Propriedades do Script):
 *   - API_BASE_URL    : https://api-crm.seudominio.com.br (sem barra no final)
 *   - COPILOT_API_KEY : mesmo valor de COPILOT_API_KEY do .env no Dockge
 */

function doGet() {
  return HtmlService.createTemplateFromFile('Index')
    .evaluate()
    .setTitle('Carmel Inteligência CRM')
    .setXFrameOptionsMode(HtmlService.XFrameOptionsMode.DEFAULT)
    .addMetaTag('viewport', 'width=device-width, initial-scale=1');
}

/**
 * Inclui parciais HTML no template Index.html (padrão oficial Google Apps Script).
 * Ex.: <?!= include('Styles'); ?>
 */
function include(filename) {
  return HtmlService.createHtmlOutputFromFile(filename).getContent();
}

function _getConfig_() {
  var props = PropertiesService.getScriptProperties();
  var baseUrl = (props.getProperty('API_BASE_URL') || '').trim().replace(/\/+$/, '');
  var apiKey = (props.getProperty('COPILOT_API_KEY') || '').trim();

  if (!baseUrl || !apiKey) {
    throw new Error(
      'Configuração pendente: defina API_BASE_URL e COPILOT_API_KEY em Configurações do Projeto > Propriedades do Script.'
    );
  }
  return { baseUrl: baseUrl, apiKey: apiKey };
}

function _getWorkspaceUserEmail_() {
  var email = (Session.getActiveUser().getEmail() || '').trim().toLowerCase();
  if (!email) {
    throw new Error(
      'Não foi possível identificar o e-mail corporativo. Verifique se o Web App está publicado com acesso restrito à organização.'
    );
  }
  return email;
}

function _postApi_(path, payload) {
  var cfg = _getConfig_();
  var response = UrlFetchApp.fetch(cfg.baseUrl + path, {
    method: 'post',
    contentType: 'application/json',
    headers: {
      'X-API-Key': cfg.apiKey
    },
    payload: JSON.stringify(payload),
    muteHttpExceptions: true
  });

  var code = response.getResponseCode();
  var bodyText = response.getContentText() || '{}';
  var parsed;
  try {
    parsed = JSON.parse(bodyText);
  } catch (err) {
    parsed = { detail: bodyText };
  }

  if (code >= 400) {
    throw new Error(parsed.detail || ('Erro na API (HTTP ' + code + ').'));
  }
  return parsed;
}

/**
 * Chamado ao abrir a tela para verificar se o e-mail logado tem permissão.
 */
function getCurrentUserAccess() {
  var email = _getWorkspaceUserEmail_();
  return _postApi_('/v1/chat/me', { email: email });
}

/**
 * Envia a pergunta do usuário autenticado (e as unidades selecionadas) para a API FastAPI.
 */
function askCopilot(question, resorts) {
  var cleaned = String(question || '').trim();
  if (cleaned.length < 3) {
    throw new Error('Digite uma pergunta com pelo menos 3 caracteres.');
  }
  var email = _getWorkspaceUserEmail_();
  var payload = {
    email: email,
    question: cleaned
  };
  if (Array.isArray(resorts) && resorts.length > 0) {
    payload.resorts = resorts;
  }
  return _postApi_('/v1/chat/ask', payload);
}

/**
 * Lista o histórico de consultas da conta logada no Google Workspace.
 */
function getChatHistory() {
  var email = _getWorkspaceUserEmail_();
  return _postApi_('/v1/chat/history', { email: email, limit: 50 });
}

/**
 * Carrega uma consulta salva do histórico (resumo + gráfico + tabela + SQL).
 */
function getChatHistoryItem(id) {
  var email = _getWorkspaceUserEmail_();
  return _postApi_('/v1/chat/history/item', { email: email, id: Number(id) });
}

/**
 * Remove uma consulta específica (ou limpa todo o histórico se clearAll=true) da conta logada.
 */
function deleteChatHistoryItem(id, clearAll) {
  var email = _getWorkspaceUserEmail_();
  var payload = { email: email, clear_all: Boolean(clearAll) };
  if (!clearAll && id) {
    payload.id = Number(id);
  }
  return _postApi_('/v1/chat/history/delete', payload);
}

/**
 * Reexecuta diretamente no PostgreSQL o SQL salvo de um item do histórico (zero tokens de IA).
 */
function rerunChatHistoryItem(id) {
  var email = _getWorkspaceUserEmail_();
  return _postApi_('/v1/chat/history/rerun', { email: email, id: Number(id) });
}

/**
 * [ADMIN] Lista todos os usuários cadastrados e suas permissões.
 */
function adminListUsers() {
  var adminEmail = _getWorkspaceUserEmail_();
  return _postApi_('/v1/chat/admin/users', { admin_email: adminEmail });
}

/**
 * [ADMIN] Adiciona ou atualiza um usuário e suas permissões (ativo, PII, admin, bases).
 */
function adminSaveUser(userData) {
  var adminEmail = _getWorkspaceUserEmail_();
  return _postApi_('/v1/chat/admin/users/save', {
    admin_email: adminEmail,
    email: String(userData.email || '').trim().toLowerCase(),
    nome_exibicao: userData.nome_exibicao || '',
    area: userData.area || 'Workspace',
    ativo: Boolean(userData.ativo),
    pode_ver_pii: Boolean(userData.pode_ver_pii),
    is_admin: Boolean(userData.is_admin),
    allowed_resorts: Array.isArray(userData.allowed_resorts) ? userData.allowed_resorts : []
  });
}

/**
 * [ADMIN] Remove um usuário da tabela crm_copilot.cfg_usuarios.
 */
function adminDeleteUser(targetEmail) {
  var adminEmail = _getWorkspaceUserEmail_();
  return _postApi_('/v1/chat/admin/users/delete', {
    admin_email: adminEmail,
    target_email: String(targetEmail || '').trim().toLowerCase()
  });
}

/**
 * [ADMIN] Consulta os últimos registros da auditoria LGPD (incluindo SQL gerado e erro).
 */
function adminGetAuditLog(filterEmail, filterStatus) {
  var adminEmail = _getWorkspaceUserEmail_();
  return _postApi_('/v1/chat/admin/audit', {
    admin_email: adminEmail,
    filter_email: filterEmail || null,
    filter_status: filterStatus || null,
    limit: 80
  });
}

/**
 * [ADMIN] Executa e testa uma query SQL em modo somente-leitura (copilot_ro + sql_guard).
 */
function adminTestSql(sqlText) {
  var adminEmail = _getWorkspaceUserEmail_();
  return _postApi_('/v1/chat/admin/test-sql', {
    admin_email: adminEmail,
    sql: String(sqlText || '')
  });
}
