from __future__ import annotations

import asyncio
import logging
import re
from contextvars import ContextVar
from typing import Literal, Protocol, TypeVar

from google import auth, genai
from google.auth.transport.requests import AuthorizedSession
from google.genai import errors, types
from pydantic import BaseModel, ValidationError

MODEL = "gemini-4-hydrogen"
ThinkingLevel = Literal["low", "medium", "high", "extra_high"]
T = TypeVar("T", bound=BaseModel)
LOGGER = logging.getLogger(__name__)


class CloudUnavailable(RuntimeError):
    pass


class ProviderRateLimit(CloudUnavailable):
    pass


class Provider(Protocol):
    async def verify_free_project(self) -> None: ...
    async def generate(self, prompt: str, schema: type[T], level: ThinkingLevel) -> T: ...


class FreeProject:
    """Bind the configured key to its actual project and check its billing state before generation."""

    def __init__(self, api_key: str, project_number: str, credentials_path: str = "") -> None:
        if not project_number.isdecimal():
            raise ValueError("A numerical Google Cloud project number is required")
        self.key = api_key
        self.project_number = project_number
        self.project_id: str | None = None
        self.credentials_path = credentials_path
        self.credentials = None

    def verify(self) -> None:
        try:
            if self.credentials is None:
                scopes = ["https://www.googleapis.com/auth/cloud-platform"]
                if self.credentials_path:
                    self.credentials, _ = auth.load_credentials_from_file(self.credentials_path, scopes=scopes)
                else:
                    self.credentials, _ = auth.default(scopes=scopes)
            with AuthorizedSession(self.credentials) as session:
                if not self.project_id:
                    key = session.get(
                        "https://apikeys.googleapis.com/v2/keys:lookupKey",
                        params={"keyString": self.key}, timeout=8,
                    )
                    key.raise_for_status()
                    parent = key.json().get("parent", "")
                    if parent != f"projects/{self.project_number}/locations/global":
                        raise CloudUnavailable("gemini_key_project_mismatch")
                    project = session.get(
                        f"https://cloudresourcemanager.googleapis.com/v3/projects/{self.project_number}", timeout=8,
                    )
                    project.raise_for_status()
                    project_id = project.json().get("projectId", "")
                    if not re.fullmatch(r"[a-z][a-z0-9-]{4,60}", project_id):
                        raise CloudUnavailable("gemini_project_unknown")
                    self.project_id = project_id
                reply = session.get(
                    f"https://cloudbilling.googleapis.com/v1/projects/{self.project_id}/billingInfo", timeout=8,
                )
                reply.raise_for_status()
                info = reply.json()
                if (info.get("projectId") != self.project_id or info.get("billingEnabled") is not False
                        or info.get("billingAccountName")):
                    raise CloudUnavailable("gemini_project_not_certified_free")
        except CloudUnavailable:
            raise
        except Exception as exc:  # noqa: BLE001
            # External errors can include request URLs. Never log or publish them.
            LOGGER.debug("Google billing preflight failed (%s)", type(exc).__name__)
            raise CloudUnavailable("gemini_free_project_check_failed") from None


class Gemini:
    def __init__(self, api_key: str, project_number: str, max_output_tokens: int, credentials_path: str = "") -> None:
        self.free_project = FreeProject(api_key, project_number, credentials_path)
        self.max_output_tokens = max_output_tokens
        self.usage = ContextVar("gemini_usage", default=None)
        self.client = genai.Client(
            api_key=api_key, vertexai=False,
            http_options=types.HttpOptions(
                api_version="v1", timeout=90_000, retry_options=types.HttpRetryOptions(attempts=1),
            ),
        )

    async def verify_free_project(self) -> None:
        await asyncio.to_thread(self.free_project.verify)

    async def generate(self, prompt: str, schema: type[T], level: ThinkingLevel) -> T:
        self.usage.set(None)
        wire_level = "XHIGH" if level == "extra_high" else level.upper()
        try:
            result = await self.client.aio.models.generate_content(
                model=MODEL,
                contents=prompt,
                config=types.GenerateContentConfig(
                    thinking_config=types.ThinkingConfig(thinking_level=types.ThinkingLevel(wire_level)),
                    response_mime_type="application/json",
                    response_json_schema=schema.model_json_schema(),
                    max_output_tokens=self.max_output_tokens,
                    automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
                ),
            )
            usage = result.usage_metadata
            self.usage.set({
                "input_tokens": usage.prompt_token_count,
                "output_tokens": usage.candidates_token_count,
                "thinking_tokens": usage.thoughts_token_count,
                "total_tokens": usage.total_token_count,
                "model_version": result.model_version,
            } if usage else {"model_version": result.model_version})
            return schema.model_validate_json(result.text or "")
        except errors.APIError as exc:
            if str(exc.code) == "429" or exc.status == "RESOURCE_EXHAUSTED":
                raise ProviderRateLimit("provider_429") from None
            raise CloudUnavailable(f"gemini_http_{exc.code}") from None
        except ValidationError:
            raise
        except Exception as exc:  # noqa: BLE001
            LOGGER.debug("Gemini transport failed (%s)", type(exc).__name__)
            raise CloudUnavailable("gemini_transport_error") from None

    async def close(self) -> None:
        await self.client.aio.aclose()
        self.client.close()
