"""OpenRouter chat-completions transport using the compatible OpenAI SDK."""
from pathlib import Path
from time import monotonic

from openai import OpenAI, APIStatusError, APIConnectionError, APITimeoutError
from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.embeddings import LOCAL_EMBEDDING_MODEL

OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
DEFAULT_LLM_MODEL = "nvidia/nemotron-3.5-super-vl:free"


class LLMSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")
    openrouter_api_key: SecretStr
    llm_model: str = DEFAULT_LLM_MODEL
    embedding_model: str = LOCAL_EMBEDDING_MODEL
    embedding_model_cache_dir: Path = Path(".cache/sentence-transformers")
    embedding_local_files_only: bool = False
    llm_timeout_seconds: float = Field(default=30, gt=0, le=120)
    investigation_timeout_seconds: float = Field(default=180, gt=0, le=600)
    embedding_cache_dir: Path = Path(".cache/runbook-embeddings")
    rag_min_similarity: float = Field(default=0.3, ge=-1, le=1)

    @field_validator("openrouter_api_key")
    @classmethod
    def nonblank_api_key(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().strip():
            raise ValueError("OPENROUTER_API_KEY is required")
        return value


class ProviderError(RuntimeError):
    """Sanitized transport/model error; never contains provider response text."""


class OpenRouterBackend:
    def __init__(self, settings: LLMSettings):
        self.settings = settings
        self.client = OpenAI(api_key=settings.openrouter_api_key.get_secret_value(),
                             base_url=OPENROUTER_BASE_URL,
                             timeout=settings.llm_timeout_seconds, max_retries=0)
        self.deadline = None
        self.usage = {"embedding_tokens": 0, "prompt_tokens": 0, "completion_tokens": 0}

    def set_deadline(self, deadline: float):
        self.deadline = deadline

    def _request_client(self):
        remaining = self.settings.llm_timeout_seconds
        if self.deadline is not None:
            remaining = min(remaining, self.deadline - monotonic())
        if remaining <= 0:
            raise TimeoutError("Investigation deadline exceeded")
        return self.client.with_options(timeout=remaining)

    def complete(self, messages: list[dict], tools: list[dict], schema: dict, *, allow_tools: bool, require_tools: bool = False) -> dict:
        try:
            result = self._request_client().chat.completions.create(
                model=self.settings.llm_model, messages=messages, tools=tools,
                tool_choice=("required" if require_tools else "auto") if allow_tools else "none",
                max_tokens=2000,
                extra_body={"reasoning": {"enabled": False}, "provider": {"require_parameters": True, "max_price": {"prompt": 0, "completion": 0}}},
                response_format={"type": "json_schema", "json_schema": {
                    "name": "investigation_diagnosis", "strict": True, "schema": schema}},
            )
        except APIStatusError as error:
            raise ProviderError(f"OpenRouter request failed with HTTP {error.status_code}") from None
        except APITimeoutError:
            raise ProviderError("OpenRouter request timed out") from None
        except APIConnectionError:
            raise ProviderError("OpenRouter connection failed") from None
        if result.usage:
            self.usage["prompt_tokens"] += result.usage.prompt_tokens
            self.usage["completion_tokens"] += result.usage.completion_tokens
            cost = getattr(result.usage, "cost", None)
            if isinstance(cost, (int, float)) and not isinstance(cost, bool) and cost >= 0:
                self.usage["cost_usd"] = self.usage.get("cost_usd", 0) + cost
        choice = result.choices[0]
        if choice.finish_reason not in ("stop", "tool_calls") or choice.message.refusal:
            raise ProviderError("Model refused or did not complete its response")
        return choice.message.model_dump(exclude_none=True)

    def close(self):
        self.client.close()
