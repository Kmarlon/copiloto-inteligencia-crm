from __future__ import annotations

import json
import logging
from typing import Any, Optional

import httpx

from src.config import Settings
from src.semantic_layer import SEMANTIC_SCHEMA_PROMPT

logger = logging.getLogger("carmel_copilot.gemini")

GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"


class GeminiServiceError(RuntimeError):
    """Erro na comunicação com a Gemini API."""


class GeminiService:
    """Cliente enxuto para a Gemini API (Text-to-SQL + Resumo Executivo Zero-PII)."""

    def __init__(self, settings: Settings) -> None:
        self.api_key = settings.copilot_gemini_api_key
        self.model = settings.copilot_gemini_model

    def _ensure_configured(self) -> None:
        if not self.api_key:
            raise GeminiServiceError(
                "COPILOT_GEMINI_API_KEY não configurada no ambiente do container."
            )

    async def _generate(
        self,
        *,
        system_instruction: str,
        user_prompt: str,
        json_mode: bool = False,
        temperature: float = 0.1,
    ) -> str:
        self._ensure_configured()
        url = f"{GEMINI_API_BASE}/{self.model}:generateContent"

        generation_config: dict[str, Any] = {
            "temperature": temperature,
            "maxOutputTokens": 1200,
        }
        if json_mode:
            generation_config["responseMimeType"] = "application/json"

        payload = {
            "system_instruction": {"parts": [{"text": system_instruction}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": generation_config,
        }

        async with httpx.AsyncClient(timeout=30.0) as client:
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

        parts = (candidates[0].get("content") or {}).get("parts") or []
        text = "".join(str(p.get("text", "")) for p in parts).strip()
        if not text:
            raise GeminiServiceError("Resposta vazia retornada pelo Gemini.")
        return text

    async def question_to_sql(self, question: str) -> dict[str, Optional[str]]:
        """Etapa 1: converte pergunta em português para SQL seguro (sem enviar dados de clientes)."""
        raw = await self._generate(
            system_instruction=SEMANTIC_SCHEMA_PROMPT,
            user_prompt=f"Pergunta do usuário:\n{question.strip()}",
            json_mode=True,
            temperature=0.0,
        )
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            logger.warning("Gemini devolveu JSON inválido no Text-to-SQL: %s", raw[:300])
            raise GeminiServiceError("Não foi possível interpretar o SQL gerado pela IA.") from exc

        return {
            "sql": parsed.get("sql"),
            "explanation": parsed.get("explanation"),
            "reason": parsed.get("reason"),
        }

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
        CPF, e-mail e nomes completos nunca são enviados ao Gemini.
        """
        system_prompt = (
            "Você é o assistente executivo de CRM da rede Carmel Hotéis. "
            "Responda em português do Brasil, de forma objetiva e executiva (2 a 4 frases), "
            "destacando os principais números encontrados. "
            "Não invente dados que não estejam na amostra fornecida. "
            "Se houver 0 registros, informe claramente que não foram encontrados dados para os filtros informados."
        )
        user_prompt = (
            f"Pergunta original: {question}\n"
            f"Total de registros retornados (limite máximo {max_rows}): {total_rows}\n"
            f"Amostra anonimizada (sem CPF/e-mail/nome) em JSON:\n"
            f"{json.dumps(sanitized_sample, ensure_ascii=False, default=str)}"
        )
        return await self._generate(
            system_instruction=system_prompt,
            user_prompt=user_prompt,
            json_mode=False,
            temperature=0.2,
        )
