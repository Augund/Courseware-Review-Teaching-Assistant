"""CrewAI runtime adaptation layer.

Three real-world issues that must be handled:

1. **Data directory**: CrewAI creates its database under `%LOCALAPPDATA%/CrewAI` or the XDG
   data directory on startup. In containers / read-only HOME / restricted sandboxes this
   raises PermissionError directly. Setting `CREWAI_DATA_DIR` redirects it to a writable directory.

2. **Console encoding**: CrewAI's event bus prints emoji, and the Windows console's default GBK
   floods the screen with `'gbk' codec can't encode character` errors. Here stdout/stderr
   are switched to UTF-8 with error replacement.

3. **LLM via an OpenAI-compatible endpoint**: no tool-calling dependency; the model is always
   asked to output JSON text, which we parse and validate. This way it works even when a proxy
   does not support function calling.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
from dataclasses import dataclass
from typing import Any, Callable

from config.settings import get_settings

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Environment preparation
# ---------------------------------------------------------------------------
def prepare_environment() -> None:
    """Call before importing crewai to fix the data directory and console encoding."""
    _ensure_utf8_console()
    _redirect_data_dir()


def _ensure_utf8_console() -> None:
    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass


def _redirect_data_dir() -> None:
    target = (os.environ.get("CREWAI_DATA_DIR") or "").strip()
    if not target:
        return
    try:
        os.makedirs(target, exist_ok=True)
    except OSError as exc:
        logger.warning("CREWAI_DATA_DIR is not usable (%s): %s", target, exc)
        return

    # CrewAI's TokenManager reads LOCALAPPDATA / XDG_DATA_HOME directly,
    # so this must force-overwrite (setdefault does nothing if the variable already exists).
    os.environ["LOCALAPPDATA"] = target
    os.environ.setdefault("XDG_DATA_HOME", target)
    try:
        import crewai_core.paths as paths

        paths.db_storage_path = lambda: target  # type: ignore[assignment]
        paths.account_data_dir = lambda: __import__("pathlib").Path(target)  # type: ignore[assignment]
    except Exception as exc:  # noqa: BLE001
        logger.debug("Could not redirect the CrewAI data directory: %s", exc)


# ---------------------------------------------------------------------------
# LLM configuration
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class LLMConfig:
    api_key: str
    base_url: str
    model: str
    temperature: float = 0.2

    @property
    def is_ready(self) -> bool:
        return bool(self.api_key and self.model)

    def masked(self) -> str:
        from auth.tokens import mask_secret

        return f"model={self.model} base_url={self.base_url or '<default>'} key={mask_secret(self.api_key)}"


def get_llm_config() -> LLMConfig:
    """Read LLM configuration.

    Prefers the new naming (OPENAI_*), while remaining compatible with the legacy naming
    used before Phase 2 (API_KEY/BASE_URL/MODEL) so existing .env files keep working.
    """
    from config.settings import read_secret

    def pick(*names: str) -> str:
        for name in names:
            value = read_secret(name, "")
            if value:
                return value
        return ""

    api_key = pick("OPENAI_API_KEY", "API_KEY")
    base_url = pick("OPENAI_BASE_URL", "BASE_URL")
    model = pick("OPENAI_MODEL", "MODEL")
    raw_temp = pick("OPENAI_TEMPERATURE", "TEMPERATURE")
    try:
        temperature = float(raw_temp) if raw_temp else 0.2
    except ValueError:
        temperature = 0.2
    return LLMConfig(
        api_key=api_key,
        base_url=base_url,
        model=model,
        temperature=max(0.0, min(temperature, 1.0)),
    )


def build_crewai_llm(config: LLMConfig | None = None):
    """Construct a crewai.LLM (deferred import to avoid the import cost when no key is set)."""
    prepare_environment()
    config = config or get_llm_config()
    if not config.is_ready:
        raise RuntimeError(
            "LLM is not configured: please set OPENAI_API_KEY / OPENAI_MODEL (OPENAI_BASE_URL is optional)"
        )
    from crewai import LLM

    kwargs: dict[str, Any] = {
        "model": config.model,
        "api_key": config.api_key,
        "temperature": config.temperature,
    }
    if config.base_url:
        kwargs["base_url"] = config.base_url
    logger.info("Creating CrewAI LLM: %s", config.masked())
    return LLM(**kwargs)


# ---------------------------------------------------------------------------
# Structured output: ask the model for JSON, parse and validate locally
# ---------------------------------------------------------------------------
class AgentOutputError(RuntimeError):
    """The model output could not be parsed into the expected structure."""


_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.S)


def extract_json(text: str) -> Any:
    """Robustly extract JSON from model output.

    Handles: pure JSON, ```json code blocks, explanatory text before/after, single-quoted
    wrappers and other common shapes.
    """
    if not text or not text.strip():
        raise AgentOutputError("The model returned an empty response")

    raw = text.strip()

    # 1) Prefer fenced code blocks
    fenced = _FENCE_RE.search(raw)
    candidates = []
    if fenced:
        candidates.append(fenced.group(1).strip())
    candidates.append(raw)

    # 2) Balance-scan from the first { or [
    for candidate in candidates:
        parsed = _try_load(candidate)
        if parsed is not None:
            return parsed
        balanced = _balanced_slice(candidate)
        if balanced:
            parsed = _try_load(balanced)
            if parsed is not None:
                return parsed

    raise AgentOutputError(f"Could not parse JSON from model output; first 200 chars: {raw[:200]}")


def _try_load(text: str) -> Any | None:
    try:
        return json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return None


def _balanced_slice(text: str) -> str | None:
    starts = [i for i in (text.find("{"), text.find("[")) if i >= 0]
    if not starts:
        return None
    start = min(starts)
    opening = text[start]
    closing = "}" if opening == "{" else "]"
    depth = 0
    in_string = False
    escaped = False

    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == opening:
            depth += 1
        elif char == closing:
            depth -= 1
            if depth == 0:
                return text[start : index + 1]
    return None


#: Shared JSON-output requirement (included in each Task's expected_output)
JSON_ONLY_RULE = (
    "Output only a single JSON object. Do not include any explanation, preamble, Markdown code-fence markers, or extra text."
)


def build_crew_runner(
    *,
    role: str,
    goal: str,
    backstory: str,
) -> Callable[[str, str], str]:
    """Build a "CrewAI single-Agent single-Task" executor.

    Returns a function with signature (description, expected_output) -> model text.
    Tests can substitute a fake runner so no API calls are made.
    """

    def run(description: str, expected_output: str) -> str:
        prepare_environment()
        from crewai import Agent, Crew, Task

        agent = Agent(
            role=role,
            goal=goal,
            backstory=backstory,
            llm=build_crewai_llm(),
            verbose=False,
            allow_delegation=False,
        )
        task = Task(
            description=description,
            expected_output=expected_output,
            agent=agent,
        )
        crew = Crew(agents=[agent], tasks=[task], verbose=False)
        result = crew.kickoff()
        text = getattr(result, "raw", None) or str(result)
        return str(text)

    return run


__all__ = [
    "AgentOutputError",
    "JSON_ONLY_RULE",
    "LLMConfig",
    "build_crew_runner",
    "build_crewai_llm",
    "extract_json",
    "get_llm_config",
    "prepare_environment",
]
