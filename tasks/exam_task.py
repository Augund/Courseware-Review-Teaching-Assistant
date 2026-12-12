"""出题考官的 Task 提示词构造。

关键点：要求模型在**同一份 JSON**里同时给出题目与答案，再由本地代码
拆成 public / internal 两份。这样能保证题目与答案一定对应，避免两次
调用产生错配。
"""

from __future__ import annotations

from agents.crewai_runtime import JSON_ONLY_RULE
from models.exam_models import ExamSettings, QuestionType
from models.outline_models import CourseOutline

_TYPE_LABEL = {
    QuestionType.MULTIPLE_CHOICE: "multiple_choice（4 个选项，只有一个正确）",
    QuestionType.TRUE_FALSE: "true_false（判断题，答案为 对/错）",
    QuestionType.FILL_IN_BLANK: "fill_in_blank（填空题，用 ___ 表示空）",
    QuestionType.SHORT_ANSWER: "short_answer（简答题，需要分点作答）",
}

EXAM_JSON_SCHEMA = """{
  "exam_title": "测验标题",
  "questions": [
    {
      "question_id": "q1",
      "question_type": "multiple_choice | true_false | fill_in_blank | short_answer",
      "question": "题干",
      "options": ["A. ...", "B. ...", "C. ...", "D. ..."],
      "marks": 10,
      "chapter": "所属章节",
      "knowledge_point": "对应大纲里的知识点名称",
      "difficulty": "easy | medium | hard",
      "standard_answer": "标准答案（选择题写选项字母，判断写 对/错，填空写答案，简答写要点）",
      "accepted_answers": ["其它可接受的等价答案"],
      "scoring_points": ["简答题的得分点1", "得分点2"],
      "grading_rubric": "评分规则：满分条件、部分给分条件、扣分点"
    }
  ]
}"""


def build_exam_prompt(outline: CourseOutline, settings: ExamSettings) -> tuple[str, str]:
    """返回 (description, expected_output)。"""
    types = "、".join(_TYPE_LABEL[t] for t in settings.question_types)
    outline_text = outline.model_dump_json(indent=1)

    description = f"""你是「Examiner（出题考官）」，根据给定大纲出一套测验。

出题要求：
1. 共出 {settings.question_count} 道题，难度为 {settings.difficulty.value}。
2. 允许的题型：{types}
3. 题目必须覆盖大纲中的不同知识点，优先覆盖 importance=high 的知识点。
4. 只能考察大纲里出现过的内容，不得引入大纲之外的知识。
5. knowledge_point 必须与大纲中的知识点名称完全一致（便于后续统计薄弱点）。
6. 每道题的 marks 之和即为原始总分；各题分值可以不同，但必须是正整数。
7. scoring_points 只对简答题有意义，其它题型可为空数组。
8. grading_rubric 必须写清楚"什么情况给满分、什么情况给部分分"，
   供批改老师严格执行；不得只写"按标准答案给分"。

【大纲 JSON】
<<<
{outline_text}
>>>

按下面的 JSON 结构输出（字段名必须完全一致）：
{EXAM_JSON_SCHEMA}
"""
    expected = (
        f"一个 JSON 对象，questions 数组恰好 {settings.question_count} 项，"
        "每项都包含题干、题型、分值、标准答案与评分规则。" + JSON_ONLY_RULE
    )
    return description, expected


__all__ = ["EXAM_JSON_SCHEMA", "build_exam_prompt"]
