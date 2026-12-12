"""答疑老师的 Task 提示词构造（用于聊天里继续追问课件内容）。"""

from __future__ import annotations

from agents.crewai_runtime import JSON_ONLY_RULE  # noqa: F401  (保持与其他 task 一致)

MAX_CONTEXT_CHARS = 16_000
MAX_HISTORY_TURNS = 6


def build_qa_prompt(
    question: str,
    course_text: str,
    *,
    history: list[dict] | None = None,
    language: str = "中文",
) -> tuple[str, str]:
    """返回 (description, expected_output)。输出为 Markdown 正文，不是 JSON。"""
    context = (course_text or "").strip()
    if len(context) > MAX_CONTEXT_CHARS:
        context = context[:MAX_CONTEXT_CHARS] + "\n...(课件过长，已截断)"

    history_lines: list[str] = []
    for message in (history or [])[-MAX_HISTORY_TURNS:]:
        role = "学生" if message.get("role") == "user" else "老师"
        content = str(message.get("content") or "").strip()
        if content:
            history_lines.append(f"{role}：{content[:300]}")
    history_block = "\n".join(history_lines) or "（无）"

    description = f"""你是「Course Tutor（课程答疑老师）」，负责解答学生关于课件的问题。

规则：
1. 只依据【课件内容】回答；课件没提到的，明确说「课件中没有这部分内容」，
   可以补充常识性说明但必须标注为「补充说明」。
2. 使用 {language} 回答，排版用 Markdown（小标题、列表、必要时代码块）。
3. 讲解要具体，优先引用课件里的术语与定义。
4. 如果学生问的是"举例子""用中文解释""再讲一遍"，在保持准确的前提下换角度说明。
5. 不要编造页码、作者、公式编号等课件里没有的信息。

【课件内容】
<<<
{context or "（当前会话还没有课件）"}
>>>

【最近对话】
{history_block}

【学生问题】
<<<
{question}
>>>

直接输出回答正文，不要加"答："之类的前缀。
"""
    expected = "一段 Markdown 格式的中文回答，内容严格基于课件。"
    return description, expected


__all__ = ["MAX_CONTEXT_CHARS", "MAX_HISTORY_TURNS", "build_qa_prompt"]
