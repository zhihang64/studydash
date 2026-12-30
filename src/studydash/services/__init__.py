"""统一业务编排层（CLI 与 Web 共享的 Service / UseCase）。

将原来分散在 ``cli.py`` 和 ``web/operations.py`` 里重复维护的同步、单课刷新、
超星课程拉取与任务点/测验预览收口到这一层，避免双份实现漂移。
"""

from __future__ import annotations

from .chaoxing_actions import (
    load_chaoxing_courses,
    preview_course_quizzes,
    preview_course_targets,
)
from .sync import merge_course_into_payload, refresh_single_course, sync_accounts

__all__ = [
    "load_chaoxing_courses",
    "merge_course_into_payload",
    "preview_course_quizzes",
    "preview_course_targets",
    "refresh_single_course",
    "sync_accounts",
]
