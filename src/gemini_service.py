from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any, Optional

import httpx

from src.config import Settings
from src.semantic_layer import SEMANTIC_SCHEMA_PROMPT

logger = logging.getLogger("carmel_copilot.gemini")

GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"


class GeminiServiceError(RuntimeError):
    """Erro na comunicação com o provedor LLM (Gemini API ou OpenRouter)."""


def resolve_llm_provider(provider_setting: str, api_key: str) -> str:
    """Detecta automaticamente OpenRouter se a chave começar com `sk-or-`."""
    cleaned = (provider_setting or "auto").strip().lower()
    if cleaned in {"openrouter", "gemini"}:
        return cleaned
    if (api_key or "").strip().startswith("sk-or-"):
        return "openrouter"
    return "gemini"


def resolve_openrouter_model(model: str) -> str:
    """Garante prefixo `google/` para modelos Gemini no OpenRouter (ex.: google/gemini-2.5-flash-lite)."""
    cleaned = (model or "google/gemini-2.5-flash-lite").strip()
    if "/" not in cleaned and cleaned.lower().startswith("gemini"):
        return f"google/{cleaned}"
    return cleaned


def _strip_json_fences(raw: str) -> str:
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    return text.strip()


_SQL_COMMENT_OR_QUOTED_RE = re.compile(
    r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"|--[^\r\n]*|/\*[\s\S]*?\*/",
)

_WRITE_INTENT_RE = re.compile(
    r"\b("
    r"apague|apagar|delete|deletar|exclua|excluir|remova|remover|"
    r"atualize|atualizar|update|altere|alterar|modifique|modificar|"
    r"insira|inserir|insert|limpe|limpar|limpeza|truncate|drop|"
    r"create\s+temp|create\s+table|tabela\s+tempor[aá]ria"
    r")\b",
    re.IGNORECASE,
)

READONLY_DISCLAIMER = (
    "Aviso: este assistente opera estritamente em modo somente leitura — "
    "nenhuma alteração, limpeza ou exclusão foi executada no banco de dados. "
)


def has_write_intent(question: str) -> bool:
    """Detecta se a pergunta menciona escrita/modificação/limpeza de dados para exigir aviso read-only."""
    return bool(_WRITE_INTENT_RE.search(question or ""))


def strip_sql_comments(sql: Optional[str]) -> Optional[str]:
    """Remove comentários SQL (`--` e `/* */`) fora de literais/identificadores entre aspas."""
    if not sql:
        return sql

    def _repl(match: re.Match[str]) -> str:
        token = match.group(0)
        if token.startswith("'") or token.startswith('"'):
            return token
        return ""

    cleaned = _SQL_COMMENT_OR_QUOTED_RE.sub(_repl, sql)
    lines = [line.rstrip() for line in cleaned.splitlines() if line.strip()]
    result = "\n".join(lines).strip()
    # Corrige armadilha clássica do Postgres em WITH RECURSIVE: `dt + INTERVAL '1 day'` vira timestamp
    # e falha quando o termo inicial é `::date`. Converte para `(dt + INTERVAL '1 day')::date`.
    if re.search(r"\bwith\s+recursive\b", result, re.IGNORECASE):
        result = re.sub(
            r"\b([a-zA-Z_][a-zA-Z0-9_]*)\s*\+\s*INTERVAL\s+'1\s+day'(?!\s*::\s*date)",
            r"(\1 + INTERVAL '1 day')::date",
            result,
            flags=re.IGNORECASE,
        )
    # Remove cast inválido `FROM generate_series(...)::date` (PostgreSQL não aceita ::date na cláusula FROM)
    result = re.sub(
        r"(\b(?:from|join)\s+generate_series\s*\([^)]*\))\s*::\s*(?:date|timestamp(?:\s+without\s+time\s+zone)?)",
        r"\1",
        result,
        flags=re.IGNORECASE,
    )
    return result


def parse_llm_json(raw: str) -> dict[str, Any]:
    """
    Faz parsing tolerante do JSON retornado pela LLM:
    - Aceita quebras de linha literais dentro de strings SQL (`strict=False`).
    - Extrai o objeto `{...}` caso a LLM inclua texto antes/depois do JSON.
    - Recupera `"sql"` via regex caso a LLM inclua aspas duplas não escapadas em aliases SQL.
    - Fallback seguro caso a LLM retorne diretamente um SELECT/WITH sem wrapper JSON.
    """
    cleaned = _strip_json_fences(raw)
    try:
        parsed = json.loads(cleaned, strict=False)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end > start:
        candidate = cleaned[start : end + 1]
        try:
            parsed = json.loads(candidate, strict=False)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass

    # Fallback para JSON quebrado por aspas duplas não escapadas dentro de "sql": "SELECT ... AS "Dia" ..."
    sql_match = re.search(
        r'"sql"\s*:\s*"([\s\S]+?)"\s*,\s*"(?:explanation|reason)"\s*:',
        cleaned,
    )
    if sql_match:
        raw_sql = (
            sql_match.group(1)
            .replace('\\"', '"')
            .replace("\\n", "\n")
            .replace("\\t", "\t")
            .replace("\\\\", "\\")
            .strip()
        )
        if raw_sql.lstrip().upper().startswith(("SELECT ", "WITH ")):
            return {"sql": raw_sql, "explanation": None, "reason": None}

    upper_head = cleaned.lstrip().upper()
    if upper_head.startswith("SELECT ") or upper_head.startswith("WITH "):
        return {"sql": cleaned, "explanation": None, "reason": None}

    raise GeminiServiceError("Não foi possível interpretar o SQL gerado pela IA.")


GEMINI_SQL_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "sql": {"type": "STRING", "nullable": True},
        "explanation": {"type": "STRING", "nullable": True},
        "reason": {"type": "STRING", "nullable": True},
    },
    "required": ["sql", "explanation", "reason"],
}


def _supports_thinking_config(model_name: str) -> bool:
    m = (model_name or "").lower()
    return "2.5" in m or "gemini-3" in m


class GeminiService:
    """Cliente enxuto compatível com Gemini API nativa e OpenRouter (Text-to-SQL + Resumo Zero-PII)."""

    def __init__(self, settings: Settings) -> None:
        self.api_key = settings.copilot_gemini_api_key.strip()
        self.model = settings.copilot_gemini_model.strip()
        self.provider = resolve_llm_provider(settings.copilot_llm_provider, self.api_key)
        self.openrouter_base_url = settings.copilot_openrouter_base_url.rstrip("/")

    def _ensure_configured(self) -> None:
        if not self.api_key:
            raise GeminiServiceError(
                "COPILOT_GEMINI_API_KEY (ou OPENROUTER_API_KEY) não configurada no ambiente do container."
            )

    async def _generate_gemini(
        self,
        *,
        system_instruction: str,
        user_prompt: str,
        json_mode: bool = False,
        sql_schema: bool = False,
        temperature: float = 0.1,
        max_output_tokens: int = 8192,
        thinking_budget: Optional[int] = 1024,
    ) -> str:
        url = f"{GEMINI_API_BASE}/{self.model}:generateContent"

        generation_config: dict[str, Any] = {
            "temperature": temperature,
            "maxOutputTokens": max_output_tokens,
        }
        if json_mode:
            generation_config["responseMimeType"] = "application/json"
            if sql_schema:
                generation_config["responseSchema"] = GEMINI_SQL_RESPONSE_SCHEMA
        if thinking_budget is not None and _supports_thinking_config(self.model):
            generation_config["thinkingConfig"] = {"thinkingBudget": thinking_budget}

        payload = {
            "system_instruction": {"parts": [{"text": system_instruction}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": generation_config,
        }

        async with httpx.AsyncClient(timeout=45.0) as client:
            resp = await client.post(
                url,
                params={"key": self.api_key},
                json=payload,
            )
            # Fallback seguro caso o modelo específico rejeite thinkingConfig/responseSchema (HTTP 400)
            if resp.status_code == 400 and ("thinkingConfig" in generation_config or "responseSchema" in generation_config):
                logger.warning("Gemini HTTP 400 com thinkingConfig/responseSchema; refazendo chamada limpa: %s", resp.text[:250])
                generation_config.pop("thinkingConfig", None)
                generation_config.pop("responseSchema", None)
                resp = await client.post(
                    url,
                    params={"key": self.api_key},
                    json=payload,
                )

        if resp.status_code >= 400:
            logger.error("Erro Gemini API (%s): %s", resp.status_code, resp.text[:400])
            raise GeminiServiceError(f"Falha ao consultar Gemini API (HTTP {resp.status_code}).")

        data = resp.json()
        candidates = data.get("candidates") or []
        if not candidates:
            raise GeminiServiceError("Gemini não retornou candidatos de resposta.")

        finish_reason = candidates[0].get("finishReason")
        if finish_reason and finish_reason != "STOP":
            logger.warning("Gemini finishReason=%s (model=%s)", finish_reason, self.model)

        parts = (candidates[0].get("content") or {}).get("parts") or []
        text = "".join(
            str(p.get("text", ""))
            for p in parts
            if not p.get("thought", False)
        ).strip()
        if not text:
            raise GeminiServiceError(f"Resposta vazia retornada pelo Gemini (finishReason={finish_reason}).")
        return text

    async def _generate_openrouter(
        self,
        *,
        system_instruction: str,
        user_prompt: str,
        json_mode: bool = False,
        sql_schema: bool = False,
        temperature: float = 0.1,
        max_output_tokens: int = 8192,
        thinking_budget: Optional[int] = 1024,
    ) -> str:
        url = f"{self.openrouter_base_url}/chat/completions"
        model_id = resolve_openrouter_model(self.model)

        payload: dict[str, Any] = {
            "model": model_id,
            "messages": [
                {"role": "system", "content": system_instruction},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": temperature,
            "max_tokens": max_output_tokens,
        }
        if json_mode:
            payload["response_format"] = {"type": "json_object"}
        if thinking_budget is not None and _supports_thinking_config(model_id):
            if thinking_budget <= 0:
                payload["reasoning"] = {"max_tokens": 0, "exclude": True}
            else:
                payload["reasoning"] = {"max_tokens": thinking_budget, "exclude": True}

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "X-Title": "Carmel Inteligencia CRM",
        }

        resp: Optional[httpx.Response] = None
        async with httpx.AsyncClient(timeout=45.0) as client:
            for attempt in range(3):
                resp = await client.post(url, headers=headers, json=payload)
                if resp.status_code == 400 and "reasoning" in payload:
                    logger.warning("OpenRouter HTTP 400 com campo reasoning; removendo e retentando.")
                    payload.pop("reasoning", None)
                    resp = await client.post(url, headers=headers, json=payload)
                if resp.status_code not in {429, 502, 503, 504} or attempt == 2:
                    break
                wait_sec = 1.5 * (attempt + 1)
                logger.warning(
                    "OpenRouter HTTP %s (tentativa %d/3); aguardando %.1fs...",
                    resp.status_code,
                    attempt + 1,
                    wait_sec,
                )
                await asyncio.sleep(wait_sec)

        assert resp is not None
        if resp.status_code >= 400:
            logger.error("Erro OpenRouter API (%s): %s", resp.status_code, resp.text[:400])
            if resp.status_code == 429:
                raise GeminiServiceError(
                    "Limite temporário de requisições do OpenRouter atingido (HTTP 429). Aguarde alguns segundos e tente novamente."
                )
            raise GeminiServiceError(f"Falha ao consultar OpenRouter API (HTTP {resp.status_code}).")

        data = resp.json()
        choices = data.get("choices") or []
        if not choices:
            raise GeminiServiceError("OpenRouter não retornou escolhas de resposta.")

        finish_reason = choices[0].get("finish_reason") or choices[0].get("native_finish_reason")
        if finish_reason and str(finish_reason).lower() not in {"stop", "end_turn"}:
            logger.warning("OpenRouter finish_reason=%s (model=%s)", finish_reason, model_id)

        content = (choices[0].get("message") or {}).get("content")
        if isinstance(content, list):
            text = "".join(str(p.get("text", "")) for p in content if isinstance(p, dict)).strip()
        else:
            text = str(content or "").strip()

        if not text:
            raise GeminiServiceError(f"Resposta vazia retornada pelo OpenRouter (finish_reason={finish_reason}).")
        return text

    async def _generate(
        self,
        *,
        system_instruction: str,
        user_prompt: str,
        json_mode: bool = False,
        sql_schema: bool = False,
        temperature: float = 0.1,
        max_output_tokens: int = 8192,
        thinking_budget: Optional[int] = 1024,
    ) -> str:
        self._ensure_configured()
        if self.provider == "openrouter":
            return await self._generate_openrouter(
                system_instruction=system_instruction,
                user_prompt=user_prompt,
                json_mode=json_mode,
                sql_schema=sql_schema,
                temperature=temperature,
                max_output_tokens=max_output_tokens,
                thinking_budget=thinking_budget,
            )
        return await self._generate_gemini(
            system_instruction=system_instruction,
            user_prompt=user_prompt,
            json_mode=json_mode,
            sql_schema=sql_schema,
            temperature=temperature,
            max_output_tokens=max_output_tokens,
            thinking_budget=thinking_budget,
        )

    async def question_to_sql(
        self,
        question: str,
        resorts: Optional[list[str]] = None,
    ) -> dict[str, Optional[str]]:
        """Etapa 1: converte pergunta em português para SQL seguro (sem enviar dados de clientes)."""
        prompt_parts = [f"Pergunta do usuário:\n{question.strip()}"]
        if resorts:
            quoted = ", ".join(f"'{r}'" for r in resorts)
            prompt_parts.append(
                "\nRESTRIÇÃO OBRIGATÓRIA DE UNIDADES ATIVAS: "
                f"o usuário selecionou APENAS as unidades ({quoted}). "
                f"Filtre OBRIGATORIAMENTE a consulta para incluir somente essas unidades "
                f"(ex.: `unidade_resort IN ({quoted})` ou `resort IN ({quoted})`; "
                f"se consultar `crm_opera.dim_hospede_cpf`, faça JOIN ou EXISTS em "
                f"`crm_opera.fato_reserva_consumo` com `resort IN ({quoted})`)."
            )

        user_prompt_str = "\n".join(prompt_parts)
        raw = await self._generate(
            system_instruction=SEMANTIC_SCHEMA_PROMPT,
            user_prompt=user_prompt_str,
            json_mode=True,
            sql_schema=True,
            temperature=0.0,
            max_output_tokens=8192,
            thinking_budget=1024,
        )
        try:
            parsed = parse_llm_json(raw)
        except GeminiServiceError:
            logger.warning(
                "LLM devolveu JSON inválido na 1ª tentativa (len=%d, head=%r, tail=%r); retentando sem thinking...",
                len(raw),
                raw[:220],
                raw[-220:],
            )
            raw_retry = await self._generate(
                system_instruction=SEMANTIC_SCHEMA_PROMPT,
                user_prompt=(
                    user_prompt_str
                    + "\n\nIMPORTANTE: Retorne ESTRITAMENTE um objeto JSON válido com chaves "
                    '{"sql": "...", "explanation": "...", "reason": null} e use apenas aliases snake_case sem aspas duplas.'
                ),
                json_mode=True,
                sql_schema=True,
                temperature=0.0,
                max_output_tokens=8192,
                thinking_budget=0,
            )
            parsed = parse_llm_json(raw_retry)

        return {
            "sql": strip_sql_comments(parsed.get("sql")),
            "explanation": parsed.get("explanation"),
            "reason": parsed.get("reason"),
        }

    async def repair_sql(
        self,
        *,
        question: str,
        failed_sql: str,
        pg_error: str,
        resorts: Optional[list[str]] = None,
    ) -> Optional[str]:
        """
        Auto-reparo Zero-PII: envia apenas o SQL com erro de sintaxe/execução e a mensagem
        técnica do PostgreSQL para a IA corrigir a query (nenhum dado de hóspede é enviado).
        """
        resort_note = ""
        if resorts:
            quoted = ", ".join(f"'{r}'" for r in resorts)
            resort_note = f"\nMantenha obrigatoriamente o filtro para as unidades: ({quoted})."

        prompt = (
            f"A consulta PostgreSQL gerada para a pergunta abaixo falhou ao executar.\n"
            f"Pergunta original: {question.strip()}{resort_note}\n\n"
            f"SQL que falhou:\n{failed_sql}\n\n"
            f"Erro retornado pelo PostgreSQL:\n{pg_error[:600]}\n\n"
            f"Corrija o SQL obedecendo exatamente o erro e o HINT do PostgreSQL (ex.: corrigindo o alias da tabela de cada coluna), "
            f"mantendo um único comando SELECT válido em crm_opera, usando NULLIF(..., 0) em divisões e GROUP BY compatível com PostgreSQL."
        )
        raw = await self._generate(
            system_instruction=SEMANTIC_SCHEMA_PROMPT,
            user_prompt=prompt,
            json_mode=True,
            sql_schema=True,
            temperature=0.0,
            max_output_tokens=8192,
            thinking_budget=1024,
        )
        try:
            parsed = parse_llm_json(raw)
        except GeminiServiceError:
            return None
        return strip_sql_comments(parsed.get("sql"))

    async def summarize_results(
        self,
        *,
        question: str,
        total_rows: int,
        sanitized_sample: list[dict[str, Any]],
        max_rows: int,
    ) -> str:
        """
        Etapa 2: redige resposta executiva clara em português usando APENAS amostra sem PII.
        CPF, e-mail e nomes completos nunca são enviados ao modelo.
        """
        system_prompt = (
            "Você é o assistente executivo de CRM da rede Carmel Hotéis. "
            "Responda em português do Brasil, de forma objetiva e executiva (2 a 4 frases), "
            "destacando os principais números encontrados. "
            "Não invente dados que não estejam na amostra fornecida. "
            "Se houver 0 registros, informe claramente que não foram encontrados dados para os filtros informados. "
            "IMPORTANTE 1: Nunca confunda 'Total de registros retornados' (número de linhas agrupadas, ex.: 4 resorts) "
            "com o total de ocorrências/casos/reservas — quando houver colunas de contagem por grupo, some os valores ou cite por grupo. "
            "IMPORTANTE 2: Esta ferramenta é SOMENTE LEITURA — jamais afirme que a base foi alterada, limpa, atualizada ou apagada."
        )
        user_prompt = (
            f"Pergunta original: {question}\n"
            f"Total de linhas retornadas na tabela (limite máximo {max_rows}): {total_rows}\n"
            f"Amostra anonimizada (sem CPF/e-mail/nome) em JSON:\n"
            f"{json.dumps(sanitized_sample, ensure_ascii=False, default=str)}"
        )
        summary = await self._generate(
            system_instruction=system_prompt,
            user_prompt=user_prompt,
            json_mode=False,
            temperature=0.2,
            max_output_tokens=1024,
            thinking_budget=0,
        )
        if has_write_intent(question) and "somente leitura" not in summary.lower():
            return READONLY_DISCLAIMER + summary
        return summary
