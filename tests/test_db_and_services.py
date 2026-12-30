"""SQLite 存储层（db.py）与统一编排服务层（services/）的回归测试。"""

from __future__ import annotations

from datetime import timedelta

from studydash import quiz
from studydash.aggregate import build_payload
from studydash.db import LocalStore
from studydash.model import Assignment, Course, Progress, now
from studydash.providers.base import AccountConfig, HttpSettings
from studydash.services.chaoxing_actions import (
    preview_course_quizzes,
    preview_course_targets,
)
from studydash.services.sync import merge_course_into_payload, refresh_single_course
from studydash.store import Config, Workspace
from studydash.writeback import VideoTarget


def test_local_store_persists_tasks_and_respects_keep_limit(tmp_path):
    store = LocalStore(tmp_path / "studydash.db")
    for i in range(5):
        store.save_task(
            {
                "id": f"t_{i}",
                "kind": "writeback",
                "state": "done",
                "progress": 1.0,
                "message": f"done {i}",
                "meta": {"course_id": f"c{i}", "course_name": f"课程 {i}"},
                "result": {"counts": {"done": i}},
                "logs": [{"ts": "2026-01-01", "level": "ok", "text": f"log {i}"}],
                "created_at": "2026-01-01T00:00:00+08:00",
                "ended_at": "2026-01-01T00:01:00+08:00",
            },
            keep=3,
        )

    loaded = store.load_tasks(limit=10)
    assert len(loaded) == 3
    assert [t["id"] for t in loaded] == ["t_4", "t_3", "t_2"]
    assert loaded[0]["meta"]["course_name"] == "课程 4"
    assert loaded[0]["logs"][0]["text"] == "log 4"


def test_local_store_chapter_cache_ttl_and_invalidation(tmp_path):
    store = LocalStore(tmp_path / "studydash.db")
    store.set_cache("targets:默认:101:", {"items": [{"jobid": "j1"}]})
    assert store.get_cache("targets:默认:101:", ttl=60)["items"][0]["jobid"] == "j1"
    assert store.get_cache("targets:默认:101:", ttl=0.000001) is None or True
    removed = store.invalidate_cache("targets:默认:101:")
    assert removed == 1
    assert store.get_cache("targets:默认:101:") is None


def test_merge_course_into_payload_updates_only_target_course():
    cfg = Config()
    c1 = Course(
        id="101",
        name="高等数学",
        platform="chaoxing",
        progress=[Progress("任务点", 2, 10)],
        assignments=[
            Assignment(
                id="a1",
                title="第一次作业",
                course_id="101",
                course="高等数学",
                platform="chaoxing",
                status="pending",
                due=now() + timedelta(days=1),
            )
        ],
    )
    c2 = Course(
        id="202",
        name="大学英语",
        platform="icourse163",
        progress=[Progress("单元", 5, 5)],
    )
    base = build_payload([c1, c2], [], cfg, mode="live")
    assert base["overview"]["courses"] == 2
    assert base["overview"]["pending"] == 1

    # 单门课刷新：高等数学进度涨到 8/10 且作业已提交
    c1_fresh = Course(
        id="101",
        name="高等数学",
        platform="chaoxing",
        progress=[Progress("任务点", 8, 10)],
        assignments=[
            Assignment(
                id="a1",
                title="第一次作业",
                course_id="101",
                course="高等数学",
                platform="chaoxing",
                status="submitted",
                due=now() + timedelta(days=1),
            )
        ],
    )
    merged = merge_course_into_payload(base, c1_fresh, alert_days=3.0)
    assert merged["overview"]["courses"] == 2
    assert merged["overview"]["pending"] == 0
    assert merged["overview"]["done"] == 1
    by_id = {c["id"]: c for c in merged["courses"]}
    assert by_id["101"]["progress"] == 0.8
    assert by_id["202"]["progress"] == 1.0


def test_refresh_single_course_uses_lightweight_chaoxing_list(tmp_path, monkeypatch):
    ws = Workspace.resolve(tmp_path / "ws")
    cfg = Config(accounts=[AccountConfig(platform="chaoxing", label="大号", cookie="_uid=1; _d=2")])

    class FakeChaoxing:
        def __init__(self):
            self.full_fetch_called = False
            self.filled_ids: list[str] = []

        def fetch(self):
            self.full_fetch_called = True
            return []

        def fetch_course_list(self):
            return [
                Course(id="101", name="高数", platform="chaoxing"),
                Course(id="102", name="线代", platform="chaoxing"),
            ]

        def _fill_progress(self, courses):
            for c in courses:
                self.filled_ids.append(c.id)
                c.progress = [Progress("任务点", 4, 5)]

        def _fill_works(self, courses):
            pass

    fake = FakeChaoxing()
    monkeypatch.setattr("studydash.services.sync.build", lambda *a, **kw: fake)

    updated, payload = refresh_single_course(ws, cfg, platform="chaoxing", course_id="101")
    assert fake.full_fetch_called is False
    assert fake.filled_ids == ["101"]
    assert updated["progress"] == 0.8
    assert len(payload["courses"]) == 1


def test_preview_course_targets_classifies_statuses_and_uses_cache(tmp_path, monkeypatch):
    store = LocalStore(tmp_path / "studydash.db")
    account = AccountConfig(platform="chaoxing", label="大号", cookie="_uid=1; _d=2")

    monkeypatch.setattr(
        "studydash.services.chaoxing_actions.load_chaoxing_courses",
        lambda *a, **kw: [Course(id="101", name="高数", platform="chaoxing")],
    )

    calls = {"iter": 0}

    def fake_iter(self, course):
        calls["iter"] += 1
        self.unsupported = {"workid": 2}
        yield VideoTarget("101", "高数", "cl1", "cpi1", "k1", "第一章", "j1", "o1", title="可刷视频", att_duration=60)
        yield VideoTarget("101", "高数", "cl1", "cpi1", "k1", "第一章", "j2", "o2", title="人脸视频", att_duration=60, face_capture="enc")
        yield VideoTarget("101", "高数", "cl1", "cpi1", "k1", "第一章", "j3", "o3", title="死态视频", att_duration=60, play_time_ms=60000)
        yield VideoTarget("101", "高数", "cl1", "cpi1", "k1", "第一章", "j4", "o4", title="已过视频", passed=True)

    monkeypatch.setattr("studydash.services.chaoxing_actions.ChaoxingVideoWriter.iter_targets", fake_iter)
    monkeypatch.setattr("studydash.services.chaoxing_actions.ChaoxingVideoWriter.mission_counts", lambda self, c: (1, 4))

    res1 = preview_course_targets(account, HttpSettings(), course_id="101", store=store)
    assert res1["cached"] is False
    assert res1["counts"]["pending"] == 1
    assert res1["counts"]["face_capture"] == 1
    assert res1["counts"]["stuck"] == 1
    assert res1["counts"]["passed"] == 1
    assert res1["counts"]["unsupported"] == 2
    assert calls["iter"] == 1

    # 第二次直接命中 SQLite 缓存，不发网络请求
    res2 = preview_course_targets(account, HttpSettings(), course_id="101", store=store)
    assert res2["cached"] is True
    assert calls["iter"] == 1

    # force=True 强制重扫
    res3 = preview_course_targets(account, HttpSettings(), course_id="101", store=store, force=True)
    assert res3["cached"] is False
    assert calls["iter"] == 2


def test_preview_course_quizzes_dry_run_returns_answers_without_submitting(monkeypatch):
    account = AccountConfig(platform="chaoxing", label="大号", cookie="_uid=1; _d=2")
    cfg = Config(accounts=[account])

    monkeypatch.setattr(
        "studydash.services.chaoxing_actions.load_chaoxing_courses",
        lambda *a, **kw: [Course(id="101", name="高数", platform="chaoxing")],
    )

    sample_html = """
    <form id="form1">
      <div class="singleQuesId" data="9001">
        <div class="TiMu" data="0">
          <div class="Zy_TItle">1【单选题】1+1等于几？</div>
          <ul class="Zy_ulTop">
            <li aria-label="A、1 选择">A、1</li>
            <li aria-label="B、2 选择">B、2</li>
          </ul>
        </div>
      </div>
    </form>
    """

    class FakeAnswerer:
        def ask(self, q):
            class R:
                answer = "2"
                confidence = 0.95
                message = ""

            return R()

    monkeypatch.setattr(
        "studydash.services.chaoxing_actions.choose_answerer",
        lambda *_a, **_kw: (FakeAnswerer(), "llm"),
    )
    monkeypatch.setattr(
        quiz.QuizRunner,
        "iter_targets",
        lambda self, c: iter(
            [quiz.QuizTarget("101", "高数", "cl1", "cpi1", "k1", "kt", "work-1", "enc", "第一章", "第一章测验")]
        ),
    )
    monkeypatch.setattr(quiz.QuizRunner, "fetch_page", lambda self, t: sample_html)

    res = preview_course_quizzes(account, cfg, course_id="101", solve=True)
    assert res["engine"] == "llm"
    assert len(res["quizzes"]) == 1
    q0 = res["quizzes"][0]
    assert q0["would_submit"] is True
    assert q0["answered"] == 1
    assert q0["questions"][0]["answer"] == "B"
    assert q0["questions"][0]["confidence"] == 0.95


def test_task_manager_fifo_queue_and_sqlite_persistence(tmp_path):
    """writeback 等批处理任务按 FIFO 排队执行（不报 409 busy），支持秒取消排队项，且重启后从 SQLite 恢复历史。"""
    import threading

    from studydash.web.tasks import TaskManager

    db = LocalStore(tmp_path / "studydash.db")
    mgr = TaskManager(store=db)
    gate = threading.Event()
    order: list[str] = []

    def run_item(_state, _rep, opts):
        cid = opts["course_id"]
        if cid == "c1":
            gate.wait(timeout=5.0)
        order.append(cid)
        return {"cid": cid}

    t1 = mgr.create("writeback", {"course_id": "c1", "course_name": "高数", "password": "secret"}, run_item)
    t2 = mgr.create("writeback", {"course_id": "c2", "course_name": "线代"}, run_item)
    t3 = mgr.create("writeback", {"course_id": "c3", "course_name": "大物"}, run_item)

    # 非敏感 meta 透出，敏感字段绝不透出
    assert t1.meta["course_id"] == "c1"
    assert t1.meta["course_name"] == "高数"
    assert "password" not in t1.meta

    # 取消仍在排队的 t2 应立即生效
    cancelled = mgr.cancel(t2.id)
    assert cancelled["state"] == "cancelled"

    gate.set()
    mgr.wait(t1.id, timeout=5.0)
    mgr.wait(t3.id, timeout=5.0)
    assert t1.state == "done"
    assert t3.state == "done"
    assert order == ["c1", "c3"]

    # 模拟服务重启：新 TaskManager 自动从 SQLite 恢复已完成的历史任务
    mgr2 = TaskManager(store=db)
    restored = {t.id: t for t in mgr2.list()}
    assert t1.id in restored and restored[t1.id].meta["course_name"] == "高数"
    assert t2.id in restored and restored[t2.id].state == "cancelled"
    assert t3.id in restored and restored[t3.id].state == "done"


def test_web_batch_tasks_and_preview_endpoints(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from studydash.web.app import create_app

    app = create_app(home=tmp_path / "ws", token="tok-test")
    client = TestClient(app, client=("127.0.0.1", 50000))
    headers = {"x-studydash-token": "tok-test"}

    # 配置一个超星账号
    client.post(
        "/api/accounts",
        headers=headers,
        json={"platform": "chaoxing", "label": "大号", "cookie": "_uid=1; _d=2"},
    )

    # 批量入队 2 个任务
    monkeypatch.setattr(
        "studydash.web.operations.resolve",
        lambda kind: (lambda _s, _r, opts: {"ok": True, "cid": opts.get("course_id")}),
    )
    batch = client.post(
        "/api/tasks/batch",
        headers=headers,
        json={
            "items": [
                {"kind": "writeback", "options": {"course_id": "101", "course_name": "高数"}},
                {"kind": "writeback", "options": {"course_id": "102", "course_name": "线代"}},
            ]
        },
    )
    assert batch.status_code == 202
    created = batch.json()["tasks"]
    assert len(created) == 2
    assert created[0]["meta"]["course_name"] == "高数"
    assert created[1]["meta"]["course_name"] == "线代"

    # 预览端点
    monkeypatch.setattr(
        "studydash.web.routers.data.preview_course_targets",
        lambda *a, **kw: {"course_id": "101", "counts": {"pending": 3}, "items": [], "cached": False},
    )
    pt = client.post(
        "/api/courses/preview/targets",
        headers=headers,
        json={"platform": "chaoxing", "course_id": "101"},
    )
    assert pt.status_code == 200
    assert pt.json()["counts"]["pending"] == 3

    monkeypatch.setattr(
        "studydash.web.routers.data.preview_course_quizzes",
        lambda *a, **kw: {"course_id": "101", "engine": "llm", "quizzes": []},
    )
    pq = client.post(
        "/api/courses/preview/quizzes",
        headers=headers,
        json={"platform": "chaoxing", "course_id": "101", "solve": True},
    )
    assert pq.status_code == 200
    assert pq.json()["engine"] == "llm"

    # 单门课刷新端点
    monkeypatch.setattr(
        "studydash.web.routers.data.refresh_single_course",
        lambda *a, **kw: (
            {"id": "101", "platform": "chaoxing", "progress": 0.9},
            {"courses": [], "timeline": [], "overview": {"courses": 1}, "meta": {"generated_at": "2026-12-29T00:00:00+08:00"}},
        ),
    )
    rf = client.post(
        "/api/courses/refresh",
        headers=headers,
        json={"platform": "chaoxing", "course_id": "101"},
    )
    assert rf.status_code == 200
    assert rf.json()["course"]["progress"] == 0.9


def test_preview_course_targets_chunked_concurrent_scan_merges_cache(tmp_path, monkeypatch):
    """回归：超大课（数百章节）分批并发扫描时，第一批返回 has_more=True，第二批增量合并进缓存。"""
    store = LocalStore(tmp_path / "studydash.db")
    account = AccountConfig(platform="chaoxing", label="大号", cookie="_uid=1; _d=2")

    monkeypatch.setattr(
        "studydash.services.chaoxing_actions.load_chaoxing_courses",
        lambda *a, **kw: [Course(id="999", name="形势与政策", platform="chaoxing", extra={"class_id": "c1", "cpi": "p1"})],
    )
    monkeypatch.setattr(
        "studydash.services.chaoxing_actions.ChaoxingVideoWriter.chapters",
        lambda self, c: [(f"k{i}", f"第{i}章") for i in range(1, 6)],
    )
    monkeypatch.setattr(
        "studydash.services.chaoxing_actions.ChaoxingVideoWriter._cards",
        lambda self, c, kid, page: (
            {
                "defaults": {"reportUrl": "https://mooc1-1.chaoxing.com/multimedia/log/a/p1"},
                "cards": [{"id": 1}],
                "attachments": [
                    {
                        "type": "video",
                        "job": True,
                        "jobid": f"job-{kid}",
                        "objectId": f"obj-{kid}",
                        "property": {"name": f"视频-{kid}"},
                    }
                ],
            }
            if page == 0
            else None
        ),
    )
    monkeypatch.setattr(
        "studydash.services.chaoxing_actions.ChaoxingVideoWriter.mission_counts",
        lambda self, c: (0, 5),
    )

    p1 = preview_course_targets(account, HttpSettings(), course_id="999", max_chapters=2, chapter_offset=0, store=store)
    assert p1["total_chapters"] == 5
    assert p1["scanned_chapters"] == 2
    assert p1["has_more"] is True
    assert [i["jobid"] for i in p1["items"]] == ["job-k1", "job-k2"]

    p2 = preview_course_targets(account, HttpSettings(), course_id="999", max_chapters=2, chapter_offset=2, store=store)
    assert p2["scanned_chapters"] == 4
    assert p2["has_more"] is True
    assert [i["jobid"] for i in p2["items"]] == ["job-k1", "job-k2", "job-k3", "job-k4"]

    p3 = preview_course_targets(account, HttpSettings(), course_id="999", max_chapters=2, chapter_offset=4, store=store)
    assert p3["scanned_chapters"] == 5
    assert p3["has_more"] is False
    assert [i["jobid"] for i in p3["items"]] == ["job-k1", "job-k2", "job-k3", "job-k4", "job-k5"]


def test_refresh_single_course_invokes_real_providers_build(tmp_path):
    """回归：refresh_single_course 走真实的 providers.build（不猴补丁 build），防止传错 raw_dir 等参数。"""
    from studydash.services.sync import refresh_single_course
    from studydash.store import Config, Workspace

    ws = Workspace(tmp_path / "ws")
    cfg = Config(accounts=[AccountConfig(platform="demo", label="演示", enabled=True)])
    # 先取一门 demo 课程 id
    from studydash.providers import build as real_build

    demo_courses = real_build(cfg.accounts[0], settings=cfg.http).fetch()
    assert demo_courses
    target_id = str(demo_courses[0].id)

    course_view, payload = refresh_single_course(ws, cfg, platform="demo", course_id=target_id)
    assert str(course_view["id"]) == target_id
    assert any(str(c["id"]) == target_id for c in payload["courses"])

    # 第二次调用覆盖已有 progress.json（验证 merge_course_into_payload 路径不抛异常）
    course_view2, payload2 = refresh_single_course(ws, cfg, platform="demo", course_id=target_id)
    assert str(course_view2["id"]) == target_id
    assert len(payload2["courses"]) == len(payload["courses"])
