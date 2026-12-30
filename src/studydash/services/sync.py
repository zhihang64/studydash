"""同步与单门课快速刷新服务。"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

from ..aggregate import (
    _merge_chaoxing_stat,
    _recount_overview,
    _recount_platforms,
    aggregate,
    build_payload,
    course_key,
)
from ..log import Log
from ..model import Course, iso, now
from ..providers import build, discover
from ..store import Config, Workspace

__all__ = [
    "merge_course_into_payload",
    "refresh_single_course",
    "sync_accounts",
]


def sync_accounts(
    workspace: Workspace,
    cfg: Config,
    *,
    only: Iterable[str] | None = None,
    label: str = "",
    log: Log | None = None,
    on_progress: Callable[[int, int, str], None] | None = None,
) -> dict[str, Any]:
    """执行同步并落盘 ``data/progress.json``，返回新 payload。"""
    log = log or Log(quiet=True)
    discover()
    only_list = list(only) if only else None
    courses, statuses = aggregate(
        cfg,
        only=only_list,
        label=label,
        raw_dir=workspace.raw_dir if cfg.keep_raw else None,
        log=log,
        on_progress=on_progress,
    )
    payload = build_payload(courses, statuses, cfg, mode="live")
    workspace.save_progress(payload)
    return payload


def merge_course_into_payload(
    payload: dict[str, Any],
    course: Course,
    *,
    alert_days: float = 3.0,
) -> dict[str, Any]:
    """把刚刷新好的单门 :class:`Course` 局部合入现有 ``payload`` 并重算总览与时间线。

    复用 :func:`build_payload` 保证单门课的序列化口径、作业分类与 ``course_key``
    和全量抓取 100% 一致，同时不触碰其它平台与其它课程。
    """
    ref = now()
    tmp_cfg = Config(ui={"alert_days": alert_days})
    single = build_payload([course], [], tmp_cfg, mode="live")
    fresh_courses = single.get("courses") or []
    if not fresh_courses:
        return dict(payload)

    fresh_course_dict = dict(fresh_courses[0])
    target_key = course_key(fresh_course_dict)
    fresh_course_dict["key"] = target_key

    # 1. 替换或追加 courses 中的目标课
    courses_in = [dict(c) for c in (payload.get("courses") or []) if isinstance(c, dict)]
    replaced = False
    for idx, item in enumerate(courses_in):
        item_key = course_key(item)
        if item_key == target_key or (
            not course.term_id
            and item.get("platform") == course.platform
            and str(item.get("id")) == str(course.id)
        ):
            courses_in[idx] = fresh_course_dict
            replaced = True
            break
    if not replaced:
        courses_in.append(fresh_course_dict)

    # 2. 更新 timeline：剔除该课旧作业，并入该课新作业并按紧急度重排
    old_timeline = [dict(a) for a in (payload.get("timeline") or []) if isinstance(a, dict)]
    kept_timeline: list[dict[str, Any]] = []
    for item in old_timeline:
        ikey = str(item.get("course_key") or "")
        if ikey:
            if ikey == target_key:
                continue
        elif item.get("platform") == course.platform and str(item.get("course_id")) == str(course.id):
            continue
        kept_timeline.append(item)

    fresh_timeline = [dict(a) for a in (single.get("timeline") or []) if isinstance(a, dict)]
    merged_timeline = kept_timeline + fresh_timeline
    rank = {"overdue": 0, "urgent": 1, "soon": 2, "later": 3, "none": 4, "done": 5}
    merged_timeline.sort(
        key=lambda a: (
            rank.get(str(a.get("state") or "none"), 9),
            a.get("days_left") if a.get("days_left") is not None else 999999,
            str(a.get("title") or ""),
        )
    )

    out = dict(payload)
    out["courses"] = courses_in
    out["timeline"] = merged_timeline

    meta = dict(out.get("meta") or {})
    meta["generated_at"] = iso(ref)
    out["meta"] = meta

    # 3. 重算 overview 与 platforms 聚合卡
    out["overview"] = _recount_overview(out.get("overview") or {}, courses_in, merged_timeline)
    out["platforms"] = _recount_platforms(out.get("platforms") or [], courses_in)
    return out


def refresh_single_course(
    workspace: Workspace,
    cfg: Config,
    *,
    platform: str,
    course_id: str,
    course_key_hint: str = "",
    label: str = "",
    log: Log | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """仅刷新单门课程并局部写回 ``data/progress.json``。

    返回 ``(更新后的单门课字典, 更新后的完整 payload)``。
    超星走 2~3 次轻量请求（课表 1 次 + 目标课进度 1 次 + 目标课作业 1 次），
    通常 1~2 秒完成，无需重抓全部 20+ 门课。
    """
    log = log or Log(quiet=True)
    discover()

    account = cfg.find_account(platform, label=label)
    if account is None:
        raise ValueError(f"配置文件里没有找到平台「{platform}」的账号")
    if not account.cookie.strip() and platform not in ("demo", "manual"):
        raise ValueError(f"账号「{account.label or '默认'}」还没有登录 Cookie")

    provider = build(
        account,
        settings=cfg.http,
        raw_dir=workspace.raw_dir if cfg.keep_raw else None,
        log=log,
    )

    refreshed: Course | None = None
    if platform == "chaoxing" and hasattr(provider, "fetch_course_list"):
        all_courses: list[Course] = provider.fetch_course_list()
        target = next((c for c in all_courses if str(c.id) == str(course_id)), None)
        if target is None:
            raise LookupError(f"超星课表里没有找到课程 {course_id}")
        if hasattr(provider, "_fill_progress"):
            provider._fill_progress([target])
        if hasattr(provider, "_fill_works"):
            provider._fill_works([target])
        refreshed = target
    else:
        fetched = provider.fetch()
        fetched = _merge_chaoxing_stat(fetched)
        for item in fetched:
            if course_key_hint and course_key(item) == course_key_hint:
                refreshed = item
                break
        if refreshed is None:
            refreshed = next((c for c in fetched if str(c.id) == str(course_id)), None)
        if refreshed is None:
            raise LookupError(f"平台「{platform}」里没有找到课程 {course_id}")

    existing = workspace.load_progress()
    if not isinstance(existing, dict) or not existing:
        existing = build_payload([refreshed], [], cfg, mode="live")
    else:
        existing = merge_course_into_payload(existing, refreshed, alert_days=cfg.alert_days())

    workspace.save_progress(existing)
    target_key = course_key(refreshed)
    updated_dict = next(
        (
            c
            for c in (existing.get("courses") or [])
            if isinstance(c, dict) and course_key(c) == target_key
        ),
        {},
    )
    return updated_dict, existing
