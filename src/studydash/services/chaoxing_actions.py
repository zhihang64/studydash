"""超星写操作与单课工作台预览服务（CLI 与 Web 共用）。"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from ..db import DEFAULT_CACHE_TTL, LocalStore
from ..log import Log
from ..model import Course
from ..providers import AccountConfig, HttpSettings, build, discover
from ..quiz import QuizRunner, choose_answerer
from ..store import Config
from ..writeback import ChaoxingVideoWriter, VideoTarget

__all__ = [
    "load_chaoxing_courses",
    "preview_course_quizzes",
    "preview_course_targets",
]


def load_chaoxing_courses(
    account: AccountConfig,
    http_cfg: HttpSettings,
    *,
    course_id: str = "",
    course_filter: str = "",
    log: Log | None = None,
) -> list[Course]:
    """只拉超星轻课表（1 次 GET）并按 ``course_id`` / 课名子串过滤。"""
    discover()
    provider = build(account, settings=http_cfg, log=log or Log(quiet=True))
    fetch_list = getattr(provider, "fetch_course_list", None)
    courses: list[Course] = list(fetch_list() if callable(fetch_list) else provider.fetch())
    if course_id:
        courses = [c for c in courses if str(c.id) == str(course_id)]
    if course_filter:
        needle = course_filter.lower()
        courses = [c for c in courses if needle in c.name.lower()]
    return courses


def _target_status(target: VideoTarget) -> tuple[str, str]:
    """给出任务点在工作台里的直观状态与说明，不发任何写请求。"""
    if target.passed:
        return "passed", "已完成"
    if target.kind in ("video", "audio"):
        if target.att_duration > 0 and target.play_time_ms >= target.att_duration * 1000:
            return "stuck", "播放已满但未通过（平台死态，需手动重看）"
        if target.face_capture:
            return "face_capture", "开启了人脸抓拍，自动上报默认跳过"
    if target.kind in ("read", "document", "book") and (not target.jobid or not target.jtoken):
        return "unavailable", "缺少任务点凭据（jtoken），无法直接上报"
    if target.kind == "live" and (not target.stream_name or not target.vdoid):
        return "unavailable", "缺少直播流标识，无法直接上报"
    return "pending", "可上报"


def preview_course_targets(
    account: AccountConfig,
    http_cfg: HttpSettings,
    *,
    course_id: str,
    kinds: Sequence[str] | None = None,
    force: bool = False,
    max_chapters: int = 25,
    chapter_offset: int = 0,
    store: LocalStore | None = None,
    ttl: float = DEFAULT_CACHE_TTL,
    log: Log | None = None,
) -> dict[str, Any]:
    """扫描单门超星课的任务点清单（只读，不发任何写请求）。

    大课（如上百章节、上千任务点的通识课）默认 6 路并发优先扫描前 ``max_chapters`` 个
    未完成章节，2~4 秒即可返回；前端可按 ``chapter_offset`` 分批增量追加，结果统一合并缓存到
    :class:`LocalStore` 中。
    """
    cache_key = f"targets:{account.label or '默认'}:{course_id}:{','.join(sorted(kinds or []))}"
    cached_base: dict[str, Any] | None = None
    if store is not None and not force:
        raw_cached = store.get_cache(cache_key, ttl=ttl)
        if isinstance(raw_cached, dict) and "course_capture" in raw_cached:
            cached_base = raw_cached
            if chapter_offset <= 0:
                return {**raw_cached, "cached": True}

    log = log or Log(quiet=True)
    # 预览只读扫描适度降低单请求等待并开并发，避免 1000+ 任务点大课卡死超时
    scan_http = HttpSettings(
        timeout=http_cfg.timeout,
        delay=min(http_cfg.delay, 0.12),
        retries=http_cfg.retries,
        user_agent=http_cfg.user_agent,
        fetch_workers=max(4, min(6, http_cfg.fetch_workers or 4)),
    )
    courses = load_chaoxing_courses(account, scan_http, course_id=course_id, log=log)
    if not courses:
        raise LookupError(f"超星课表里找不到课程 {course_id}")
    course = courses[0]

    writer = ChaoxingVideoWriter(
        account,
        scan_http,
        apply=False,
        log=log,
    )
    wanted = {k.strip().lower() for k in (kinds or []) if k and k.strip()}

    # 增量加载下一批时，先继承已有缓存项再追加新章节结果
    items: list[dict[str, Any]] = []
    seen_jobs: set[str] = set()
    if chapter_offset > 0 and cached_base and isinstance(cached_base.get("items"), list):
        for old in cached_base["items"]:
            if isinstance(old, dict):
                items.append(dict(old))
                if old.get("jobid"):
                    seen_jobs.add(str(old["jobid"]))

    try:
        iterator = writer.iter_targets(
            course,
            max_chapters=max(0, int(max_chapters)),
            chapter_offset=max(0, int(chapter_offset)),
            scan_workers=scan_http.fetch_workers,
        )
    except TypeError:
        iterator = writer.iter_targets(course)

    for target in iterator:
        if wanted and target.kind not in wanted:
            continue
        if target.jobid and target.jobid in seen_jobs:
            continue
        if target.jobid:
            seen_jobs.add(target.jobid)
        status, reason = _target_status(target)
        items.append(
            {
                "jobid": target.jobid,
                "object_id": target.object_id,
                "knowledge_id": target.knowledge_id,
                "chapter": target.chapter,
                "title": target.title or target.object_id or target.jobid,
                "kind": target.kind,
                "kind_label": target.kind_label,
                "status": status,
                "reason": reason,
                "passed": bool(target.passed),
                "duration": int(target.att_duration or 0),
                "play_time_s": int((target.play_time_ms or 0) // 1000),
                "face_capture": bool(target.face_capture),
                "selectable": status == "pending",
            }
        )

    counts = {
        "total": len(items),
        "pending": sum(1 for i in items if i["status"] == "pending"),
        "passed": sum(1 for i in items if i["status"] == "passed"),
        "face_capture": sum(1 for i in items if i["status"] == "face_capture"),
        "stuck": sum(1 for i in items if i["status"] == "stuck"),
        "unavailable": sum(1 for i in items if i["status"] == "unavailable"),
        "unsupported": 0,
    }

    unsupported_flat: dict[str, int] = (
        dict(cached_base.get("unsupported") or {})
        if (chapter_offset > 0 and cached_base)
        else {}
    )
    for bucket in writer.unsupported.values():
        if isinstance(bucket, dict):
            for label, cnt in bucket.items():
                unsupported_flat[str(label)] = unsupported_flat.get(str(label), 0) + int(cnt or 0)
        elif isinstance(bucket, int):
            unsupported_flat["其它"] = unsupported_flat.get("其它", 0) + bucket
    counts["unsupported"] = sum(unsupported_flat.values())

    mission = (
        cached_base.get("mission")
        if (chapter_offset > 0 and cached_base and cached_base.get("mission"))
        else None
    )
    if mission is None:
        got_mission = writer.mission_counts(course)
        mission = {"done": got_mission[0], "total": got_mission[1]} if got_mission else None

    scan_stats = getattr(writer, "last_scan_stats", None) or {}
    cap_flags_set: set[str] = set(getattr(writer, "last_capture_flags", ()) or ())
    if chapter_offset > 0 and cached_base:
        old_cap = cached_base.get("course_capture")
        if isinstance(old_cap, dict) and isinstance(old_cap.get("flags"), list):
            cap_flags_set.update(str(f) for f in old_cap["flags"] if f)
    cap_flags_list = sorted(cap_flags_set)
    payload = {
        "course_id": str(course.id),
        "course_name": course.name,
        "mission": mission,
        "counts": counts,
        "unsupported": unsupported_flat,
        "course_capture": {
            "enabled": bool(cap_flags_list),
            "flags": cap_flags_list,
        },
        "items": items,
        "total_chapters": int(scan_stats.get("total_chapters") or 0),
        "scanned_chapters": int(scan_stats.get("scanned_chapters") or 0),
        "has_more": bool(scan_stats.get("has_more", False)),
        "cached": False,
    }
    if store is not None:
        store.set_cache(cache_key, payload)
    return payload


def preview_course_quizzes(
    account: AccountConfig,
    cfg: Config,
    *,
    course_id: str,
    solve: bool = False,
    engine: str = "auto",
    job_ids: Sequence[str] | None = None,
    max_chapters: int = 30,
    log: Log | None = None,
) -> dict[str, Any]:
    """扫描单门超星课的待做章节测验，并可选执行**只读试答预览**（零提交）。"""
    log = log or Log(quiet=True)
    scan_http = HttpSettings(
        timeout=cfg.http.timeout,
        delay=min(cfg.http.delay, 0.12),
        retries=cfg.http.retries,
        user_agent=cfg.http.user_agent,
        fetch_workers=max(4, min(6, cfg.http.fetch_workers or 4)),
    )
    courses = load_chaoxing_courses(account, scan_http, course_id=course_id, log=log)
    if not courses:
        raise LookupError(f"超星课表里找不到课程 {course_id}")
    course = courses[0]

    answerer, backend_name = (
        choose_answerer(
            tiku=cfg.tiku,
            llm=cfg.llm,
            engine=engine,
            log=lambda msg: log.debug(msg),
        )
        if solve
        else (None, "none")
    )
    runner = QuizRunner(
        account,
        scan_http,
        tiku=answerer,
        cover_rate=cfg.tiku.cover_rate,
        apply=False,
        log=log,
    )

    wanted_jobs = {str(j).strip() for j in (job_ids or []) if str(j).strip()}
    quizzes: list[dict[str, Any]] = []
    try:
        q_iter = runner.iter_targets(
            course,
            max_chapters=max(0, int(max_chapters)),
            scan_workers=scan_http.fetch_workers,
        )
    except TypeError:
        q_iter = runner.iter_targets(course)
    for target in q_iter:
        if wanted_jobs and target.jobid not in wanted_jobs:
            continue
        entry: dict[str, Any] = {
            "jobid": target.jobid,
            "work_id": target.work_id,
            "knowledge_id": target.knowledge_id,
            "chapter": target.chapter,
            "title": target.title or target.chapter or target.jobid,
            "label": target.label,
            "status": "pending",
            "reason": "",
            "total": 0,
            "answered": 0,
            "coverage": 0.0,
            "would_submit": False,
            "questions": [],
        }
        if solve:
            detail = runner.preview_solve(target)
            entry.update(detail)
        quizzes.append(entry)

    return {
        "course_id": str(course.id),
        "course_name": course.name,
        "engine": backend_name,
        "cover_rate": cfg.tiku.cover_rate,
        "solved": bool(solve),
        "quizzes": quizzes,
    }
