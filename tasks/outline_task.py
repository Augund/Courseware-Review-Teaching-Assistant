"""大纲老师的 Task 提示词构造。

提示词里刻意强调"只用课件内容"，并对输出结构做了逐字段说明，
因为本项目不依赖模型的函数调用能力，靠 JSON 文本 + 本地校验兜底。
"""

from __future__ import annotations

from agents.crewai_runtime import JSON_ONLY_RULE

#: 课件过长时截断，避免超出上下文（第三阶段不做分块检索）
MAX_SOURCE_CHARS = 24_000

OUTLINE_JSON_SCHEMA = """{
  "course_name": "课程名（尽量取自课件标题）",
  "chapters": [
    {
      "title": "章节标题",
      "summary": "该章一句话概括",
      "topics": [
        {
          "name": "知识点名称（保留课件原文术语）",
          "key_points": ["要点1", "要点2"],
          "definitions": [
            {"term": "术语", "definition": "课件中的定义原文或紧贴原意的简述", "chapter": "章节标题"}
          ],
          "important_concepts": ["重要概念"],
          "importance": "high | medium | low"
        }
      ]
    }
  ],
  "important_concepts": ["跨章节的核心概念"],
  "key_points": ["整体最重要的考点"]
}"""


def build_outline_prompt(source_text: str, *, course_hint: str | None = None) -> tuple[str, str]:
    """返回 (description, expected_output)。"""
    text = _clip(source_text)
    hint = f"\n课程名提示（若课件中有更准确的名字，以课件为准）：{course_hint}" if course_hint else ""

    description = f"""你是「Outline Teacher（大纲老师）」，负责把课件整理成结构化复习大纲。

严格要求：
1. 只能使用下面【课件内容】中出现的信息，绝对不要补充课件没讲到的知识。
2. 术语、定义尽量保留课件原文措辞，不要改写成同义词。
3. 按章节组织；若课件没有明确章节，按内容逻辑合理分章，并在 summary 里说明是推断的章节。
4. 每个知识点标注 importance：high（必考/核心）、medium、low（了解即可）。
5. 定义只在课件确实给出定义时填写，不要自己编定义。
{hint}

【课件内容】
<<<
{text}
>>>

按下面的 JSON 结构输出（字段名必须完全一致）：
{OUTLINE_JSON_SCHEMA}
"""
    expected = "一个严格符合给定结构的 JSON 对象，包含 course_name、chapters、important_concepts、key_points。" + JSON_ONLY_RULE
    return description, expected


def _clip(text: str) -> str:
    text = (text or "").strip()
    if len(text) <= MAX_SOURCE_CHARS:
        return text
    return text[:MAX_SOURCE_CHARS] + "\n\n...(课件过长，已截断)"


__all__ = ["MAX_SOURCE_CHARS", "OUTLINE_JSON_SCHEMA", "build_outline_prompt"]
