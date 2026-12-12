"""批改老师的 Task 提示词构造。

只用于**简答题**。选择题/判断题/填空题由确定性规则批改，
不让模型参与打分，避免"没有评分标准也能给分"的问题。
"""

from __future__ import annotations

from agents.crewai_runtime import JSON_ONLY_RULE
from models.exam_models import ExamQuestionInternal, ExamQuestionPublic

GRADING_JSON_SCHEMA = """{
  "awarded_marks": 6,
  "grading_status": "correct | partial | incorrect",
  "explanation": "针对学生答案的具体解释：哪里对、哪里错、为什么扣分",
  "score_basis": "得分依据：逐条对应评分规则的哪一项"
}"""


def build_short_answer_grading_prompt(
    question: ExamQuestionPublic,
    internal: ExamQuestionInternal,
    user_answer: str,
) -> tuple[str, str]:
    """返回 (description, expected_output)。"""
    points = "\n".join(f"- {p}" for p in internal.scoring_points) or "（未提供得分点）"

    description = f"""你是「Grading Teacher（批改老师）」，只批改这一道简答题。

评分纪律（必须遵守）：
1. 只能依据下面的【评分规则】给分，不得自行发明新标准。
2. 允许按得分点给部分分；分值必须是 0 到 {question.marks} 之间、最多一位小数。
3. 若学生完全没有回答，给 0 分，grading_status 填 incorrect。
4. explanation 要具体指出学生答对了什么、漏了什么，不能只写"回答不完整"。
5. score_basis 必须逐条对应评分规则，说明这些分是怎么来的。

【题目】
{question.question}

【标准答案】
{internal.standard_answer}

【得分点】
{points}

【评分规则】
{internal.grading_rubric}

【学生答案】
<<<
{user_answer or "（未作答）"}
>>>

满分：{question.marks} 分

按下面的 JSON 结构输出：
{GRADING_JSON_SCHEMA}
"""
    expected = "一个 JSON 对象，包含 awarded_marks、grading_status、explanation、score_basis。" + JSON_ONLY_RULE
    return description, expected


__all__ = ["GRADING_JSON_SCHEMA", "build_short_answer_grading_prompt"]
