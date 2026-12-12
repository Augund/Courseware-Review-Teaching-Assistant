"""客观题（选择题 / 判断题 / 填空题）的确定性评分规则。

设计原则：
  * 这三类题有明确答案，**不使用模型打分**，避免分数漂移与幻觉。
  * 答案比较前做归一化：全角转半角、去标点、去多余空白、大小写不敏感。
  * 选择题同时支持"选项字母"（A/B/C/D）与"选项原文"两种作答方式。
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Iterable

from models.exam_models import ExamQuestionInternal, ExamQuestionPublic, QuestionType

_PUNCT_RE = re.compile(r"[\s\u3000,，.。;；:：!！?？'\"“”‘’()（）\[\]【】<>《》\-—_/\\|]+")
_OPTION_PREFIX_RE = re.compile(r"^\s*([A-Za-z])\s*[.、:：)）]\s*")

_TRUE_WORDS = {"对", "正确", "true", "t", "yes", "y", "是", "√", "对的"}
_FALSE_WORDS = {"错", "错误", "false", "f", "no", "n", "否", "×", "x", "不对"}


@dataclass(frozen=True)
class ObjectiveGrade:
    """客观题批改结果。"""

    correct: bool
    awarded_marks: float
    explanation: str

    @property
    def status(self) -> str:
        return "correct" if self.correct else "incorrect"


def normalize(text: str) -> str:
    """归一化文本用于比较。"""
    if text is None:
        return ""
    value = unicodedata.normalize("NFKC", str(text)).strip().lower()
    value = value.replace("（", "(").replace("）", ")")
    value = _PUNCT_RE.sub("", value)
    return value


def _strip_option_prefix(text: str) -> tuple[str, str | None]:
    """把 "A. 进程" 拆成 ("进程", "A")；无前缀则返回 (原文, None)。"""
    match = _OPTION_PREFIX_RE.match(text or "")
    if not match:
        return (text or "").strip(), None
    return (text[match.end() :].strip(), match.group(1).upper())


def _option_letter(index: int) -> str:
    return chr(ord("A") + index)


def _match_true_false(user: str) -> bool | None:
    value = normalize(user)
    if not value:
        return None
    if value in {normalize(w) for w in _TRUE_WORDS}:
        return True
    if value in {normalize(w) for w in _FALSE_WORDS}:
        return False
    return None


def grade_multiple_choice(
    question: ExamQuestionPublic,
    internal: ExamQuestionInternal,
    user_answer: str,
) -> ObjectiveGrade:
    options = question.options or []
    user_clean, user_letter = _strip_option_prefix(user_answer)

    # 标准答案可能写成 "A"、"A. 进程" 或 "进程"
    std_clean, std_letter = _strip_option_prefix(internal.standard_answer)
    std_candidates: set[str] = {normalize(std_clean), normalize(internal.standard_answer)}
    accepted = {normalize(a) for a in internal.accepted_answers}

    if std_letter is None and std_clean:
        # 若标准答案是选项原文，反查字母
        for index, option in enumerate(options):
            text, _ = _strip_option_prefix(option)
            if normalize(text) == normalize(std_clean):
                std_letter = _option_letter(index)
                break

    user_candidates = {normalize(user_clean), normalize(user_answer)}
    if user_letter:
        user_candidates.add(normalize(user_letter))

    correct = bool(std_candidates & user_candidates) or bool(accepted & user_candidates)
    if not correct and std_letter and user_letter:
        correct = std_letter == user_letter
    if not correct and std_letter:
        # 用户可能只写了选项原文
        for index, option in enumerate(options):
            if _option_letter(index) == std_letter:
                text, _ = _strip_option_prefix(option)
                if normalize(text) in user_candidates:
                    correct = True
                    break

    if correct:
        return ObjectiveGrade(True, question.marks, "答案正确。")
    return ObjectiveGrade(
        False,
        0.0,
        f"答案错误。标准答案是 {internal.standard_answer}，你选择的是 {user_answer or '（未作答）'}。",
    )


def grade_true_false(
    question: ExamQuestionPublic,
    internal: ExamQuestionInternal,
    user_answer: str,
) -> ObjectiveGrade:
    expected = _match_true_false(internal.standard_answer)
    for accepted in internal.accepted_answers:
        if expected is not None and _match_true_false(accepted) == expected:
            break
    actual = _match_true_false(user_answer)

    if actual is None:
        return ObjectiveGrade(
            False,
            0.0,
            f"无法识别你的判断「{user_answer}」。标准答案为「{internal.standard_answer}」。",
        )
    if expected is None:
        # 标准答案本身不规范时退化为文本比较
        expected = normalize(internal.standard_answer)
        actual_text = normalize(user_answer)
        if actual_text == expected:
            return ObjectiveGrade(True, question.marks, "答案正确。")
        return ObjectiveGrade(
            False, 0.0, f"答案错误。标准答案为「{internal.standard_answer}」。"
        )

    if actual == expected:
        return ObjectiveGrade(True, question.marks, "判断正确。")
    return ObjectiveGrade(
        False,
        0.0,
        f"判断错误。标准答案为「{internal.standard_answer}」，你的判断是「{user_answer}」。",
    )


def grade_fill_in_blank(
    question: ExamQuestionPublic,
    internal: ExamQuestionInternal,
    user_answer: str,
) -> ObjectiveGrade:
    candidates: list[str] = [internal.standard_answer, *internal.accepted_answers]
    # 标准答案可能用 / 或 ；分隔多个空
    expanded: list[str] = []
    for candidate in candidates:
        for part in re.split(r"[/|；;]", candidate):
            if part.strip():
                expanded.append(part)

    normalized_answers = {normalize(a) for a in expanded if normalize(a)}
    user_norm = normalize(user_answer)

    if not user_norm:
        return ObjectiveGrade(False, 0.0, f"未作答。参考答案：{internal.standard_answer}")

    correct = user_norm in normalized_answers
    if not correct:
        # 多个空时按顺序拆分比较
        user_parts = [p for p in re.split(r"[,，、/|；;]+", user_answer) if normalize(p)]
        correct = bool(user_parts) and all(
            normalize(part) in normalized_answers for part in user_parts
        )

    if correct:
        return ObjectiveGrade(True, question.marks, "填空正确。")
    return ObjectiveGrade(
        False,
        0.0,
        f"填空错误。你的答案「{user_answer}」，参考答案「{internal.standard_answer}」。",
    )


def grade_objective(
    question: ExamQuestionPublic,
    internal: ExamQuestionInternal,
    user_answer: str,
) -> ObjectiveGrade:
    """按题型分派客观题评分。"""
    if question.question_type is QuestionType.MULTIPLE_CHOICE:
        return grade_multiple_choice(question, internal, user_answer)
    if question.question_type is QuestionType.TRUE_FALSE:
        return grade_true_false(question, internal, user_answer)
    if question.question_type is QuestionType.FILL_IN_BLANK:
        return grade_fill_in_blank(question, internal, user_answer)
    raise ValueError(f"grade_objective 不接受题型 {question.question_type}")


def is_objective(question_type: QuestionType) -> bool:
    return question_type in {
        QuestionType.MULTIPLE_CHOICE,
        QuestionType.TRUE_FALSE,
        QuestionType.FILL_IN_BLANK,
    }


def normalize_all(values: Iterable[str]) -> list[str]:
    return [normalize(v) for v in values]


__all__ = [
    "ObjectiveGrade",
    "grade_fill_in_blank",
    "grade_multiple_choice",
    "grade_objective",
    "grade_true_false",
    "is_objective",
    "normalize",
]
