"""Google Gemini integration: turns a list of news items into structured digest topics."""

import asyncio
import json
import logging
import random
import re
from collections.abc import Sequence

from google import genai
from google.genai import errors as genai_errors
from google.genai import types
from pydantic import BaseModel, ValidationError

from db.models import NewsItem
from services.summarizer.prompts import SYSTEM_INSTRUCTION, build_user_prompt

logger = logging.getLogger(__name__)

RETRYABLE_STATUS_CODES = {408, 429, 500, 502, 503, 504}


class SummarizationError(RuntimeError):
    """Raised when Gemini could not produce a usable result after all attempts."""


class Topic(BaseModel):
    category: str
    headline: str
    summary: str
    source_id: int


class DigestResponse(BaseModel):
    topics: list[Topic]


class GeminiSummarizer:
    def __init__(
        self,
        api_key: str,
        model: str = "gemini-3.5-flash-lite",
        timeout_seconds: int = 60,
        max_attempts: int = 3,
        client: genai.Client | None = None,
        backoff_base_seconds: float = 2.0,
        fallback_model: str | None = "gemini-3.1-flash-lite",
        thinking_level: str | None = None,
    ) -> None:
        # The SDK also sends this timeout to Google as X-Server-Timeout: the server aborts generation
        # with "504 Deadline expired" once it passes, so it must cover a full digest generation.
        self._client = client or genai.Client(
            api_key=api_key, http_options=types.HttpOptions(timeout=timeout_seconds * 1000)
        )
        # Attempts rotate through these models, so an overloaded primary does not sink the whole request.
        self._models = [model] + ([fallback_model] if fallback_model and fallback_model != model else [])
        self._timeout = timeout_seconds
        self._max_attempts = max_attempts
        self._backoff_base = backoff_base_seconds
        self._thinking_level = thinking_level
        # Models that rejected the thinking config (400); they are called without it from then on.
        self._no_thinking: set[str] = set()

    def _config(self, model: str) -> types.GenerateContentConfig:
        thinking = None
        if self._thinking_level and model not in self._no_thinking:
            # Less thinking = much faster answers; clustering headlines doesn't need deep reasoning.
            thinking = types.ThinkingConfig(thinking_level=self._thinking_level.upper())
        return types.GenerateContentConfig(
            system_instruction=SYSTEM_INSTRUCTION,
            response_mime_type="application/json",
            response_schema=DigestResponse,
            temperature=0.3,
            max_output_tokens=8192,
            thinking_config=thinking,
        )

    async def generate_topics(
        self,
        items: Sequence[NewsItem],
        categories: Sequence[str],
        window_hours: int,
        tech_subcategories: Sequence[str] | None = None,
        scope: str = "ua",
        exclude_headlines: Sequence[str] = (),
    ) -> list[Topic]:
        """Cluster and summarize `items`. Retries transient failures up to `max_attempts` times.

        `exclude_headlines`: events the reader already got in another digest; the model skips them.
        """
        if not items:
            return []

        prompt = build_user_prompt(
            items,
            categories,
            window_hours,
            tech_subcategories=tech_subcategories,
            scope=scope,
            exclude_headlines=exclude_headlines,
        )

        models = list(self._models)  # a model that fails permanently is dropped for this request
        last_error: Exception | None = None
        for attempt in range(1, self._max_attempts + 1):
            model = models[(attempt - 1) % len(models)]
            try:
                # Outer timeout guards against hangs the HTTP-level timeout does not catch.
                response = await asyncio.wait_for(
                    self._client.aio.models.generate_content(model=model, contents=prompt, config=self._config(model)),
                    timeout=self._timeout + 5,
                )
                return self._parse(response.text)
            except genai_errors.APIError as exc:
                last_error = exc
                if exc.code not in RETRYABLE_STATUS_CODES:
                    if exc.code == 400 and self._thinking_level and model not in self._no_thinking:
                        logger.warning(
                            "Gemini attempt %d/%d (%s) rejected the request (400 %s); retrying without thinking config",
                            attempt, self._max_attempts, model, exc.message,
                        )
                        self._no_thinking.add(model)
                        continue
                    # 4xx: retrying the same model can't help. Log it (it used to vanish into the fallback
                    # notice) and try the remaining models instead of giving up on the whole request.
                    logger.warning(
                        "Gemini attempt %d/%d (%s) failed permanently: %s %s",
                        attempt, self._max_attempts, model, exc.code, exc.message,
                    )
                    if len(models) > 1:
                        models.remove(model)
                        continue
                    raise SummarizationError(f"Gemini API error {exc.code}: {exc.message}") from exc
                logger.warning("Gemini attempt %d/%d (%s) failed: %s %s", attempt, self._max_attempts, model, exc.code, exc.message)
            except (asyncio.TimeoutError, TimeoutError) as exc:
                last_error = exc
                logger.warning("Gemini attempt %d/%d (%s) timed out", attempt, self._max_attempts, model)
            except (ValueError, ValidationError, json.JSONDecodeError) as exc:
                last_error = exc
                logger.warning("Gemini attempt %d/%d (%s) returned invalid output: %s", attempt, self._max_attempts, model, exc)
            except Exception as exc:  # noqa: BLE001 - network-level errors from the SDK's HTTP layer
                last_error = exc
                logger.warning("Gemini attempt %d/%d (%s) failed: %r", attempt, self._max_attempts, model, exc)

            if attempt < self._max_attempts:
                await asyncio.sleep(self._backoff_base * 2 ** (attempt - 1) + random.uniform(0, 0.5))

        raise SummarizationError(f"Gemini failed after {self._max_attempts} attempts: {last_error!r}")

    @staticmethod
    def _parse(text: str | None) -> list[Topic]:
        if not text:
            raise ValueError("Empty response from Gemini")
        cleaned = text.strip()
        if cleaned.startswith("```"):
            cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
            cleaned = re.sub(r"\s*```$", "", cleaned)
        return DigestResponse.model_validate_json(cleaned).topics
