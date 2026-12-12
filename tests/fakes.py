"""第三阶段测试用的确定性假数据与假 LLM runner。

为什么用假 runner 而不是真的调模型：
  * 测试必须可复现、零成本、不依赖网络；
  * 真正要验证的是「解析 → 校验 → 拆分 public/internal → 落库 → 恢复」，
    这部分与模型质量无关；
  * 想验证真实模型时，把 runner 换成默认的 CrewAI 实现即可（见各 Agent 的
    `runner` 参数），或运行 `RUN_LIVE_LLM=1 python -m tests.test_outline_agent`。
"""

from __future__ import annotations

import json
import re

from agents.examiner import Examiner
from agents.grading_teacher import GradingTeacher
from agents.outline_teacher import OutlineTeacher
from services.review_service import ReviewService

# ---------------------------------------------------------------------------
# 示例课件（模拟一份操作系统讲义）
# ---------------------------------------------------------------------------
SAMPLE_TEXT = """
第 1 章 操作系统概述
操作系统是管理计算机硬件与软件资源的系统软件。
它的主要功能包括：进程管理、内存管理、文件管理、设备管理。

第 2 章 进程与线程
进程是程序的一次执行过程，是系统进行资源分配的基本单位。
线程是进程中的一个执行单元，是 CPU 调度的基本单位。
进程的三种基本状态：就绪、运行、阻塞。

第 3 章 进程调度
常见的调度算法有：先来先服务（FCFS）、短作业优先（SJF）、
时间片轮转（Round Robin）、优先级调度。
时间片轮转通过固定时间片避免长作业长期占用 CPU。
"""

# ---------------------------------------------------------------------------
# 假的大纲输出
# ---------------------------------------------------------------------------
OUTLINE_PAYLOAD = {
    "course_name": "操作系统",
    "chapters": [
        {
            "title": "第 1 章 操作系统概述",
            "summary": "操作系统的基本职责",
            "topics": [
                {
                    "name": "操作系统的定义",
                    "key_points": ["管理硬件与软件资源", "系统软件"],
                    "definitions": [
                        {
                            "term": "操作系统",
                            "definition": "管理计算机硬件与软件资源的系统软件",
                            "chapter": "第 1 章 操作系统概述",
                        }
                    ],
                    "important_concepts": ["资源管理"],
                    "importance": "high",
                }
            ],
        },
        {
            "title": "第 2 章 进程与线程",
            "summary": "进程与线程的概念及状态",
            "topics": [
                {
                    "name": "进程状态",
                    "key_points": ["就绪、运行、阻塞"],
                    "definitions": [],
                    "important_concepts": ["资源分配单位"],
                    "importance": "high",
                },
                {
                    "name": "进程与线程的区别",
                    "key_points": ["进程是资源分配单位", "线程是 CPU 调度单位"],
                    "definitions": [],
                    "important_concepts": [],
                    "importance": "medium",
                },
            ],
        },
        {
            "title": "第 3 章 进程调度",
            "summary": "常见调度算法",
            "topics": [
                {
                    "name": "时间片轮转",
                    "key_points": ["固定时间片", "避免长作业独占 CPU"],
                    "definitions": [],
                    "important_concepts": [],
                    # 故意用中文，验证 importance 归一化
                    "importance": "重要",
                }
            ],
        },
    ],
    "important_concepts": ["进程管理", "调度算法"],
    "key_points": ["进程三态", "时间片轮转"],
}

# ---------------------------------------------------------------------------
# 假的试卷输出：总分 50（故意不是 100，用于验证百分制换算）
# ---------------------------------------------------------------------------
EXAM_PAYLOAD = {
    "exam_title": "操作系统测验",
    "questions": [
        {
            "question_id": "q1",
            "question_type": "multiple_choice",
            "question": "下列哪个不是进程的基本状态？",
            "options": ["A. 就绪", "B. 运行", "C. 阻塞", "D. 编译"],
            "marks": 10,
            "chapter": "第 2 章 进程与线程",
            "knowledge_point": "进程状态",
            "difficulty": "easy",
            "standard_answer": "D",
            "accepted_answers": ["编译"],
            "scoring_points": [],
            "grading_rubric": "选 D 得满分，否则 0 分。",
        },
        {
            "question_id": "q2",
            "question_type": "multiple_choice",
            "question": "进程是系统进行什么的基本单位？",
            "options": ["A. CPU 调度", "B. 资源分配", "C. 内存回收", "D. 中断处理"],
            "marks": 10,
            "chapter": "第 2 章 进程与线程",
            "knowledge_point": "进程与线程的区别",
            "difficulty": "medium",
            "standard_answer": "B",
            "accepted_answers": ["资源分配"],
            "scoring_points": [],
            "grading_rubric": "选 B 得满分，否则 0 分。",
        },
        {
            "question_id": "q3",
            "question_type": "true_false",
            "question": "线程是 CPU 调度的基本单位。",
            "marks": 10,
            "chapter": "第 2 章 进程与线程",
            "knowledge_point": "进程与线程的区别",
            "difficulty": "easy",
            "standard_answer": "对",
            "accepted_answers": ["正确", "true"],
            "scoring_points": [],
            "grading_rubric": "答「对」得满分，答「错」得 0 分。",
        },
        {
            "question_id": "q4",
            "question_type": "fill_in_blank",
            "question": "通过固定时间片避免长作业独占 CPU 的调度算法叫 ______。",
            "marks": 10,
            "chapter": "第 3 章 进程调度",
            "knowledge_point": "时间片轮转",
            "difficulty": "medium",
            "standard_answer": "时间片轮转",
            "accepted_answers": ["Round Robin", "RR"],
            "scoring_points": [],
            "grading_rubric": "答出「时间片轮转」或等价英文得满分。",
        },
        {
            "question_id": "q5",
            "question_type": "short_answer",
            "question": "简述进程与线程的区别。",
            "marks": 10,
            "chapter": "第 2 章 进程与线程",
            "knowledge_point": "进程与线程的区别",
            "difficulty": "hard",
            "standard_answer": "进程是资源分配的基本单位，线程是 CPU 调度的基本单位；同一进程内的线程共享地址空间。",
            "accepted_answers": [],
            "scoring_points": [
                "指出进程是资源分配单位（5 分）",
                "指出线程是 CPU 调度单位（5 分）",
            ],
            "grading_rubric": "两个得分点各 5 分，答对一个给一半分。",
        },
    ],
}

#: 默认答卷：4 题对 3 题、简答得部分分
SAMPLE_ANSWERS = {
    "q1": "D",
    "q2": "A",          # 错
    "q3": "对",
    "q4": "时间片轮转",
    "q5": "进程是资源分配的单位，线程是调度的单位。",
}


# ---------------------------------------------------------------------------
# 假 runner
# ---------------------------------------------------------------------------
def outline_runner(description: str, expected: str) -> str:
    return json.dumps(OUTLINE_PAYLOAD, ensure_ascii=False)


def exam_runner(description: str, expected: str) -> str:
    # 模拟模型偶尔包一层代码块
    return "```json\n" + json.dumps(EXAM_PAYLOAD, ensure_ascii=False) + "\n```"


def make_grading_runner(awarded: float = 6.0, status: str = "partial"):
    """简答题批改假输出：按提示词里的「满分」自动 clamp。"""

    def runner(description: str, expected: str) -> str:
        match = re.search(r"满分：\s*([0-9.]+)\s*分", description)
        full = float(match.group(1)) if match else awarded
        score = min(awarded, full)
        payload = {
            "awarded_marks": score,
            "grading_status": status,
            "explanation": "答出了「资源分配单位」，但漏掉了「CPU 调度单位」，扣 4 分。",
            "score_basis": "评分规则第 1 项得 5 分，第 2 项未答得 0 分，额外给 1 分表述分。",
        }
        return json.dumps(payload, ensure_ascii=False)

    return runner


# ---------------------------------------------------------------------------
# 组装
# ---------------------------------------------------------------------------
def make_service(
    *,
    awarded: float = 6.0,
    grading_status: str = "partial",
) -> ReviewService:
    """构造一个全假依赖的 ReviewService（不触网、不花钱）。"""
    return ReviewService(
        outline_teacher=OutlineTeacher(runner=outline_runner),
        examiner=Examiner(runner=exam_runner),
        grader=GradingTeacher(runner=make_grading_runner(awarded, grading_status)),
    )


__all__ = [
    "EXAM_PAYLOAD",
    "OUTLINE_PAYLOAD",
    "SAMPLE_ANSWERS",
    "SAMPLE_TEXT",
    "exam_runner",
    "make_grading_runner",
    "make_service",
    "outline_runner",
]
