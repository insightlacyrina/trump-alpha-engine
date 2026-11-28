from __future__ import annotations

import asyncio
import contextlib
import json
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TypeVar

from pydantic import BaseModel, ValidationError

T = TypeVar("T", bound=BaseModel)


class LocalUnavailable(RuntimeError):
    pass


def compact_schema(schema: dict) -> dict:
    for item in schema.values():
        if isinstance(item, dict):
            compact_schema(item)
        elif isinstance(item, list):
            for member in item:
                if isinstance(member, dict):
                    compact_schema(member)
    if schema.get("type") == "string" and "maxLength" in schema:
        schema["maxLength"] = max(schema.get("minLength", 1), min(160, schema["maxLength"]))
    if schema.get("type") == "array" and "maxItems" in schema:
        schema["maxItems"] = max(schema.get("minItems", 0), min(3, schema["maxItems"]))
    trades = schema.get("properties", {}).get("trades")
    if trades is not None:
        trades["maxItems"] = 1
    return schema


class LocalModel:
    """One short-lived llama.cpp process so the model is released between jobs."""

    def __init__(self, binary: str, model: Path, gpu_layers: int = 0, timeout: int = 90) -> None:
        self.binary = binary
        self.model = model
        self.gpu_layers = gpu_layers
        self.timeout = timeout
        self._slot = asyncio.Lock()

    @property
    def available(self) -> bool:
        return bool(self.model.is_file() and shutil.which(self.binary))

    async def complete(self, prompt: str, schema: type[T]) -> T:
        if not self.available:
            raise LocalUnavailable("llama.cpp or GGUF is missing")
        async with self._slot:
            with TemporaryDirectory(prefix="alpha-llama-") as temp:
                input_file = Path(temp) / "prompt.txt"
                schema_json = json.dumps(compact_schema(schema.model_json_schema()), ensure_ascii=False)
                input_file.write_text(
                    prompt + "\nUse terse fields, at most one trade, and 1–2 invalidation points. "
                    "Output one complete JSON object matching this schema: " + schema_json,
                    encoding="utf-8",
                )
                try:
                    process = await asyncio.create_subprocess_exec(
                        self.binary, "-m", str(self.model), "--ctx-size", "4096", "--threads", "4",
                        "--n-gpu-layers", str(self.gpu_layers), "--predict", "768",
                        "--temp", "0.1", "--single-turn", "--no-display-prompt",
                        "--no-warmup", "--simple-io", "--file", str(input_file),
                        "--json-schema", schema_json,
                        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.DEVNULL,
                    )
                except OSError as exc:
                    raise LocalUnavailable("could not launch llama.cpp") from exc
                try:
                    stdout, _ = await asyncio.wait_for(process.communicate(), timeout=self.timeout)
                except (TimeoutError, asyncio.CancelledError) as exc:
                    with contextlib.suppress(ProcessLookupError):
                        process.kill()
                    await process.wait()
                    if isinstance(exc, asyncio.CancelledError):
                        raise
                    raise LocalUnavailable("llama.cpp timed out") from exc
                if process.returncode:
                    raise LocalUnavailable(f"llama.cpp exited with code {process.returncode}")
                result = stdout.decode("utf-8", errors="replace").strip()
                for index, char in enumerate(result):
                    if char != "{":
                        continue
                    try:
                        value, _ = json.JSONDecoder().raw_decode(result[index:])
                        return schema.model_validate(value)
                    except (ValueError, ValidationError):
                        continue
                raise LocalUnavailable("llama.cpp returned invalid structured output")
