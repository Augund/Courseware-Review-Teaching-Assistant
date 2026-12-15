"""Prompt construction for the Course Tutor's Task (follow-up questions about the courseware in chat)."""

from __future__ import annotations

from agents.crewai_runtime import JSON_ONLY_RULE  # noqa: F401  (kept consistent with other tasks)

MAX_CONTEXT_CHARS = 16_000
MAX_HISTORY_TURNS = 6


def build_qa_prompt(
    question: str,
    course_text: str,
    *,
    history: list[dict] | None = None,
    language: str = "English",
) -> tuple[str, str]:
    """Return (description, expected_output). Output is Markdown text, not JSON."""
    context = (course_text or "").strip()
    if len(context) > MAX_CONTEXT_CHARS:
        context = context[:MAX_CONTEXT_CHARS] + "\n...(Courseware is too long; truncated)"

    history_lines: list[str] = []
    for message in (history or [])[-MAX_HISTORY_TURNS:]:
        role = "Student" if message.get("role") == "user" else "Tutor"
        content = str(message.get("content") or "").strip()
        if content:
            history_lines.append(f"{role}: {content[:300]}")
    history_block = "\n".join(history_lines) or "(none)"

    description = f"""You are the "Course Tutor", answering students' questions about the courseware.

Rules:
1. Answer only based on the [Courseware Content]; if the courseware does not cover it, say clearly "The courseware does not cover this",
   and you may add common-knowledge notes but must label them as "Supplementary note".
2. Answer in {language} and format with Markdown (subheadings, lists, code blocks when needed).
3. Be specific; prefer quoting the terminology and definitions from the courseware.
4. If the student asks to "give an example", "explain in simple terms", or "explain again", re-explain from a different angle while staying accurate.
5. Do not invent page numbers, authors, formula numbers, or other information not in the courseware.

[Courseware Content]
<<<
{context or "(This session has no courseware yet)"}
>>>

[Recent Conversation]
{history_block}

[Student Question]
<<<
{question}
>>>

Output the answer text directly; do not add prefixes like "Answer:".
"""
    expected = "A Markdown-formatted answer in English, strictly grounded in the courseware."
    return description, expected


__all__ = ["MAX_CONTEXT_CHARS", "MAX_HISTORY_TURNS", "build_qa_prompt"]
