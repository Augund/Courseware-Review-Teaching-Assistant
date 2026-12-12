"""CrewAI 运行环境适配层。

三个必须处理的现实问题：

1. **数据目录**：CrewAI 启动时会在 `%LOCALAPPDATA%/CrewAI` 或 XDG 数据目录
   建库。容器 / 只读 HOME / 受限沙箱里这会直接抛 PermissionError。
   设置 `CREWAI_DATA_DIR` 即可重定向到可写目录。

2. **控制台编码**：CrewAI 的事件总线会打印 emoji，Windows 控制台默认 GBK
   会刷一屏 `'gbk' codec can't encode character` 错误。这里把 stdout/stderr
   切到 UTF-8 并容错。

3. **LLM 走 OpenAI 兼容端点**：不依赖 tool-calling，统一要求模型输出 JSON
   文本，再由我们解析+校验。这样即使代理不支持函数调用也能用。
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
# 环境准备
# ---------------------------------------------------------------------------
def prepare_environment() -> None:
    """在导入 crewai 之前调用，修好数据目录与控制台编码。"""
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
        logger.warning("CREWAI_DATA_DIR 不可用（%s）：%s", target, exc)
        return

    # CrewAI 的 TokenManager 直接读 LOCALAPPDATA / XDG_DATA_HOME，
    # 这里必须强制覆盖（setdefault 在已有该环境变量时不会生效）。
    os.environ["LOCALAPPDATA"] = target
    os.environ.setdefault("XDG_DATA_HOME", target)
    try:
        import crewai_core.paths as paths

        paths.db_storage_path = lambda: target  # type: ignore[assignment]
        paths.account_data_dir = lambda: __import__("pathlib").Path(target)  # type: ignore[assignment]
    except Exception as exc:  # noqa: BLE001
        logger.debug("无法重定向 CrewAI 数据目录：%s", exc)


# ---------------------------------------------------------------------------
# LLM 配置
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
    """读取 LLM 配置。

    优先新命名（OPENAI_*），兼容第二阶段之前的旧命名（API_KEY/BASE_URL/MODEL），
    避免用户已有 .env 失效。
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
    """构造 crewai.LLM（延迟导入，避免无密钥时也付导入代价）。"""
    prepare_environment()
    config = config or get_llm_config()
    if not config.is_ready:
        raise RuntimeError(
            "LLM 未配置：请设置 OPENAI_API_KEY / OPENAI_MODEL（BASE_URL 可选）"
        )
    from crewai import LLM

    kwargs: dict[str, Any] = {
        "model": config.model,
        "api_key": config.api_key,
        "temperature": config.temperature,
    }
    if config.base_url:
        kwargs["base_url"] = config.base_url
    logger.info("创建 CrewAI LLM：%s", config.masked())
    return LLM(**kwargs)


# ---------------------------------------------------------------------------
# 结构化输出：要求模型返回 JSON，本地解析并校验
# ---------------------------------------------------------------------------
class AgentOutputError(RuntimeError):
    """模型输出无法解析成期望的结构。"""


_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.S)


def extract_json(text: str) -> Any:
    """从模型输出里稳健地抠出 JSON。

    兼容：纯 JSON、```json 代码块、前后带解释文字、单引号包裹等常见形态。
    """
    if not text or not text.strip():
        raise AgentOutputError("模型返回为空")

    raw = text.strip()

    # 1) 代码块优先
    fenced = _FENCE_RE.search(raw)
    candidates = []
    if fenced:
        candidates.append(fenced.group(1).strip())
    candidates.append(raw)

    # 2) 从第一个 { 或 [ 开始做括号配平扫描
    for candidate in candidates:
        parsed = _try_load(candidate)
        if parsed is not None:
            return parsed
        balanced = _balanced_slice(candidate)
        if balanced:
            parsed = _try_load(balanced)
            if parsed is not None:
                return parsed

    raise AgentOutputError(f"无法从模型输出中解析 JSON，原文前 200 字：{raw[:200]}")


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


#: 统一的 JSON 输出要求（放进每个 Task 的 expected_output）
JSON_ONLY_RULE = (
    "只输出一个 JSON 对象，不要输出任何解释、前言、Markdown 代码块标记或多余文字。"
)


def build_crew_runner(
    *,
    role: str,
    goal: str,
    backstory: str,
) -> Callable[[str, str], str]:
    """构造一个"CrewAI 单 Agent 单 Task"执行器。

    返回函数签名 (description, expected_output) -> 模型文本。
    测试里可以替换成假的 runner，从而不产生 API 调用。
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
