"""Prompt construction for the Outline Teacher's Task.

The prompt deliberately stresses "use only the courseware content", and documents the output
structure field by field, because this project does not rely on the model's function-calling
ability — it relies on JSON text plus local validation as a safety net.
"""

from __future__ import annotations

from agents.crewai_runtime import JSON_ONLY_RULE

#: Truncate overly long courseware to stay within the context (no chunk retrieval in Phase 3)
MAX_SOURCE_CHARS = 24_000

OUTLINE_JSON_SCHEMA = """{
  "course_name": "Course name (prefer the title from the courseware)",
  "chapters": [
    {
      "title": "Chapter title",
      "summary": "One-sentence summary of the chapter",
      "topics": [
        {
          "name": "Knowledge point name (keep the original terminology from the courseware)",
          "key_points": ["Key point 1", "Key point 2"],
          "definitions": [
            {"term": "Term", "definition": "The definition from the courseware or a faithful brief paraphrase", "chapter": "Chapter title"}
          ],
          "important_concepts": ["Important concept"],
          "importance": "high | medium | low"
        }
      ]
    }
  ],
  "important_concepts": ["Cross-chapter core concepts"],
  "key_points": ["The most important overall exam points"]
}"""


def build_outline_prompt(source_text: str, *, course_hint: str | None = None) -> tuple[str, str]:
    """Return (description, expected_output)."""
    text = _clip(source_text)
    hint = f"\nCourse name hint (if the courseware has a more accurate name, use that): {course_hint}" if course_hint else ""

    description = f"""You are the "Outline Teacher", responsible for turning the courseware into a structured study outline.

Strict requirements:
1. Use only information that appears in the [Courseware Content] below; never add knowledge not covered in the courseware.
2. Keep terminology and definitions as close to the original courseware wording as possible; do not paraphrase into synonyms.
3. Organize by chapter; if the courseware has no explicit chapters, divide it logically and state in summary that the chapters are inferred.
4. Mark each knowledge point's importance: high (must-know/core), medium, low (awareness only).
5. Fill in definitions only when the courseware actually gives one; do not invent definitions.
{hint}

[Courseware Content]
<<<
{text}
>>>

Output using the following JSON structure (field names must match exactly):
{OUTLINE_JSON_SCHEMA}
"""
    expected = "A JSON object strictly matching the given structure, containing course_name, chapters, important_concepts, and key_points." + JSON_ONLY_RULE
    return description, expected


def _clip(text: str) -> str:
    text = (text or "").strip()
    if len(text) <= MAX_SOURCE_CHARS:
        return text
    return text[:MAX_SOURCE_CHARS] + "\n\n...(Courseware is too long; truncated)"


__all__ = ["MAX_SOURCE_CHARS", "OUTLINE_JSON_SCHEMA", "build_outline_prompt"]
