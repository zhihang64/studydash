"""真实浏览器播放模块（browser_play.py）的单元测试（全离线桩，不拉起真实浏览器）。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from studydash.browser_play import (
    ChaoxingBrowserPlayer,
    _extract_study_enc,
    _match_iframe_data,
    parse_cookie_entries,
)
from studydash.http import assert_readonly
from studydash.model import Course
from studydash.providers.base import AccountConfig, HttpSettings
from studydash.store import Config
from studydash.web import operations
from studydash.web import state as state_mod
from studydash.web import tasks as tasks_mod
from studydash.writeback import VideoTarget


def _target(**kwargs: Any) -> VideoTarget:
    base: dict[str, Any] = {
        "course_id": "100001",
        "course_name": "测试课程",
        "clazz_id": "200002",
        "cpi": "300003",
        "knowledge_id": "400004",
        "chapter": "第一章",
        "jobid": "job-1",
        "object_id": "obj-1",
        "title": "测试视频.mp4",
        "att_duration": 126,
        "kind": "video",
    }
    base.update(kwargs)
    return VideoTarget(**base)


def test_parse_cookie_entries_deduplicates_and_scopes_domain() -> None:
    got = parse_cookie_entries(" _uid=123; fid=9001; _uid=dup; badtoken; _d=999 ")
    assert [(c["name"], c["value"], c["domain"]) for c in got] == [
        ("_uid", "123", ".chaoxing.com"),
        ("fid", "9001", ".chaoxing.com"),
        ("_d", "999", ".chaoxing.com"),
    ]


def test_extract_study_enc_and_iframe_matching() -> None:
    html = """
    <script>
      var enc = "deadbeef0123456789abcdef01234567";
      var cpi = 300003;
    </script>
    """
    assert _extract_study_enc(html) == ("deadbeef0123456789abcdef01234567", "300003")

    t = _target(object_id="obj-abc", jobid="job-xyz")
    assert _match_iframe_data('{"objectid":"obj-abc","name":"demo"}', t) is True
    assert _match_iframe_data('{"_jobid":"job-xyz"}', t) is True
    assert _match_iframe_data('{"objectid":"other","jobid":"other"}', t) is False


def test_browser_player_dry_run_never_launches_playwright() -> None:
    acc = AccountConfig(platform="chaoxing", label="默认", cookie="_uid=1; fid=2")
    course = Course(id="100001", name="测试课程", platform="chaoxing")
    player = ChaoxingBrowserPlayer(acc, HttpSettings(delay=0.0), apply=False, speed=1.5)
    seen: list[str] = []
    rows = player.run([(course, _target())], on_step=lambda i, n, t: seen.append(f"{i}/{n}:{t.jobid}"))
    assert len(rows) == 1
    assert rows[0]["status"] == "dry"
    assert rows[0]["applied"] is False
    assert seen == ["1/1:job-1"]


def test_op_writeback_browser_mode_splits_media_and_non_media(tmp_path: Path, monkeypatch: Any) -> None:
    """browser 模式下：音视频走 ChaoxingBrowserPlayer，文档/阅读仍走原有轻量 writer.run。"""
    app_state = state_mod.AppState.create(home=tmp_path / "ws")
    cfg = Config(accounts=[AccountConfig(platform="chaoxing", label="大号", cookie="_uid=1; fid=2")])
    app_state.save_config(cfg)

    course = Course(id="101", name="混合课", platform="chaoxing", extra={"class_id": "222", "cpi": "333"})
    monkeypatch.setattr(operations, "_chaoxing_courses", lambda *a, **k: [course])

    vid = _target(course_id="101", jobid="j-vid", object_id="o-vid", kind="video")
    doc = _target(course_id="101", jobid="j-doc", object_id="", kind="document")
    monkeypatch.setattr("studydash.writeback.ChaoxingVideoWriter.plan", lambda self, *a, **k: [(course, vid), (course, doc)])
    monkeypatch.setattr("studydash.writeback.ChaoxingVideoWriter.mission_counts", lambda *a, **k: None)

    writer_jobs: list[str] = []
    browser_jobs: list[str] = []

    def fake_writer_run(self, courses, **kw):
        work = kw.get("work") or []
        writer_jobs.extend(t.jobid for _, t in work)
        return [{"label": t.label, "jobid": t.jobid, "ok": True, "status": "passed", "requests": 1} for _, t in work]

    def fake_browser_run(self, work, **kw):
        browser_jobs.extend(t.jobid for _, t in work)
        return [{"label": t.label, "jobid": t.jobid, "ok": True, "status": "passed", "requests": 3} for _, t in work]

    monkeypatch.setattr("studydash.writeback.ChaoxingVideoWriter.run", fake_writer_run)
    monkeypatch.setattr("studydash.browser_play.ChaoxingBrowserPlayer.run", fake_browser_run)

    mgr = tasks_mod.TaskManager()
    task = mgr.create("writeback", {"course_id": "101"}, None)
    rep = tasks_mod.Reporter(mgr, task)
    res = operations.op_writeback(
        app_state,
        rep,
        {"course_id": "101", "apply": True, "mode": "browser", "speed": 1.0, "workers": 2, "headless": True},
    )
    assert res["mode"] == "browser"
    assert res["browser"] is True
    assert res["counts"]["done"] == 2
    assert writer_jobs == ["j-doc"]
    assert browser_jobs == ["j-vid"]


def test_browser_play_respects_readonly_module_guard() -> None:
    """browser_play.py 不得引入 urllib.request / requests / http.client，保持 assert_readonly 干净。"""
    assert assert_readonly() == []


def test_browser_player_stall_watchdog_fails_fast_after_reload() -> None:
    """视频流长时间卡在 0 秒时应先刷新一次，仍无进度则在阈值后快速熔断而非死等整段视频时长。"""
    import time as _time

    from studydash.browser_play import STALL_FAIL_SECONDS, _PlaySlot

    acc = AccountConfig(platform="chaoxing", label="默认", cookie="_uid=1; fid=2")
    course = Course(id="100001", name="测试课程", platform="chaoxing")
    player = ChaoxingBrowserPlayer(acc, HttpSettings(delay=0.0), apply=True, speed=1.0)

    class DummyFrame:
        def evaluate(self, script: str, *_a: Any) -> Any:
            if "currentTime" in script:
                return {"currentTime": 0, "duration": 1300, "paused": False, "ended": False, "playbackRate": 1}
            return ""

    slot = _PlaySlot(
        index=0,
        course=course,
        target=_target(att_duration=1300),
        context=object(),
        page=DummyFrame(),
        video_frame=DummyFrame(),
        duration=1300.0,
        reloaded=True,
    )
    slot.last_advance_at = _time.monotonic() - (STALL_FAIL_SECONDS + 2.0)
    player._poll_slot(slot)
    assert slot.done is True
    assert slot.ok is False
    assert slot.status == "failed"
    assert "无进度" in slot.reason
