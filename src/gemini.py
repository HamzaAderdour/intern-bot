"""Shared Gemini Developer API client for scoring and drafting."""

import json
import logging
import os
import time
from pathlib import Path

from dotenv import load_dotenv
from google import genai
from google.genai import errors, types
from httpx import HTTPError
from pydantic import BaseModel, ValidationError


class GeminiError(Exception):
    """The model could not return a usable result."""

    def __init__(self, message: str, *, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class GeminiQuotaError(GeminiError):
    """The current job can be retried when Gemini quota is available."""


class Gemini:
    def __init__(self, client: genai.Client, *, min_interval: float = 4):
        self.client = client
        self.min_interval = min_interval
        self.last_request: float | None = None

    @classmethod
    def from_environment(cls, root: Path):
        load_dotenv(root / ".env")
        key = os.environ.get("GEMINI_API_KEY", "").strip()
        if not key:
            raise GeminiError("Fill in GEMINI_API_KEY in .env before running the AI preview.")
        options = types.HttpOptions(
            timeout=30_000,
            retry_options=types.HttpRetryOptions(
                attempts=3, initial_delay=2, max_delay=10, exp_base=2, jitter=1,
                http_status_codes=[408, 429, 500, 502, 503, 504],
            ),
        )
        return cls(genai.Client(api_key=key, vertexai=False, http_options=options))

    def generate[Result: BaseModel](
        self, model: str, schema: type[Result], instructions: str, data: dict,
    ) -> Result:
        if self.last_request is not None:
            delay = self.min_interval - (time.monotonic() - self.last_request)
            if delay > 0:
                time.sleep(delay)
        self.last_request = time.monotonic()
        try:
            response = self.client.models.generate_content(
                model=model, contents=json.dumps(data, ensure_ascii=False),
                config=types.GenerateContentConfig(
                    system_instruction=instructions,
                    response_mime_type="application/json",
                    response_json_schema=schema.model_json_schema(),
                    thinking_config=types.ThinkingConfig(thinking_level="low"),
                ),
            )
        except errors.APIError as error:
            if error.code == 429:
                raise GeminiQuotaError(
                    "Gemini quota is temporarily exhausted. Wait and retry this listing later.", status_code=429,
                ) from None
            raise GeminiError(f"Gemini returned HTTP {error.code} for {model}.", status_code=error.code) from None
        except HTTPError:
            raise GeminiError("Could not reach Gemini. Check your connection and retry.") from None
        try:
            return schema.model_validate_json(response.text or "")
        except ValidationError:
            raise GeminiError(f"{model} did not return valid {schema.__name__} data.") from None


def generate_with_flash_fallback[Result: BaseModel](
    gemini: Gemini, model: str, schema: type[Result], instructions: str, data: dict,
) -> Result:
    try:
        return gemini.generate(model, schema, instructions, data)
    except GeminiError as error:
        if model != "gemini-3.8-flash" or error.status_code != 503:
            raise
        logging.getLogger(__name__).warning("Gemini Flash is unavailable. Retrying this request with Flash-Lite.")
        return gemini.generate("gemini-3.5-flash-lite", schema, instructions, data)
