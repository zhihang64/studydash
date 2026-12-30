"""学习通真实浏览器播放模块（基于 Playwright 驱动本机 Edge / Chrome）。

为什么需要它
------------
超星 2025/2026 部分课程对纯 HTTP 协议直连 ``/multimedia/log/a/`` 开启了更严格的
会话/流控校验：即便签名 ``enc``、``attDurationEnc`` 和 1.0x 耗时全部合规，纯协议
上报仍可能只涨 ``playTime`` 却始终返回 ``isPassed=false``。

本模块改用真实浏览器打开学习通官方 ``studentstudy`` 页面，加载官方 HTML5
``videojs`` 播放器并静音真实播放，由播放器自己发出 100% 原生心跳并等待平台返回
``isPassed=true`` 或任务点出现 ``ans-job-finished`` 绿标。

边界与约束
----------
* 依赖可选：``playwright`` 仅在真正调用本模块时延迟导入，核心 CLI 依旧零依赖；
  优先复用本机已安装的 Microsoft Edge 或 Google Chrome，无需额外下载浏览器内核。
* 绝不绕过验证码或人脸识别：页面出现人脸识别/验证码弹窗时如实告警并跳过（或有头
  模式下等待人工处理），绝不做伪造或破解。
* 只读扫描仍走 :class:`studydash.http.HttpClient`，本模块不引入额外 Python HTTP 库，
  保持 ``assert_readonly()`` 为空。
"""

from __future__ import annotations

import contextlib
import json
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from .log import Log
from .model import Course
from .providers.base import AccountConfig, HttpSettings
from .writeback import ChaoxingVideoWriter, VideoTarget, WritebackError

__all__ = [
    "MAX_BROWSER_TABS",
    "ChaoxingBrowserPlayer",
    "is_playwright_available",
    "parse_cookie_entries",
]

MAX_BROWSER_TABS = 6

_RE_STUDY_ENC = re.compile(r'var\s+enc\s*=\s*["\']([0-9a-fA-F]+)["\']')
_RE_STUDY_CPI = re.compile(r"\bvar\s+cpi\s*=\s*[\"']?(\d+)[\"']?")

_STUDENT_COURSE_URL = (
    "https://mooc2-ans.chaoxing.com/mooc2-ans/mycourse/studentcourse"
    "?courseid={courseid}&clazzid={clazzid}&cpi={cpi}&ut=s"
)
_STUDENT_STUDY_URL = (
    "https://mooc1.chaoxing.com/mycourse/studentstudy"
    "?chapterId={chapter_id}&courseId={course_id}&clazzid={clazz_id}"
    "&cpi={cpi}&enc={enc}&mooc2=1&hidetype=0&fanyaVersion=0"
)

_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

#: 注入到每个独立浏览器上下文的防切屏脚本：保证多路并发挂机时页面始终处于可见态，
#: 避免超星 ``switchwindow`` 监听到失焦或隐藏后把正在播放的视频强制暂停或重置回 0 秒。
_KEEP_VISIBLE_JS = """
(() => {
  try {
    Object.defineProperty(document, 'hidden', { get: () => false, configurable: true });
    Object.defineProperty(document, 'webkitHidden', { get: () => false, configurable: true });
    Object.defineProperty(document, 'visibilityState', { get: () => 'visible', configurable: true });
    const origDocAdd = Document.prototype.addEventListener;
    Document.prototype.addEventListener = function(type, listener, options) {
      if (type === 'visibilitychange' || type === 'webkitvisibilitychange') return;
      return origDocAdd.call(this, type, listener, options);
    };
    const origWinAdd = Window.prototype.addEventListener;
    Window.prototype.addEventListener = function(type, listener, options) {
      if (type === 'blur' || type === 'visibilitychange') return;
      return origWinAdd.call(this, type, listener, options);
    };
  } catch (e) {}
})();
"""

#: 视频流无任何前进时的恢复与熔断阈值（秒）。
STALL_RELOAD_SECONDS = 35.0
STALL_FAIL_SECONDS = 95.0


def is_playwright_available() -> bool:
    """检查当前 Python 环境是否安装了 playwright。"""
    try:
        import importlib.util

        return importlib.util.find_spec("playwright") is not None
    except Exception:
        return False


def parse_cookie_entries(cookie: str, *, domain: str = ".chaoxing.com") -> list[dict[str, Any]]:
    """把 ``a=1; b=2`` 格式的 Cookie 串转成 Playwright ``add_cookies`` 所需的字典列表。"""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for chunk in (cookie or "").split(";"):
        name, sep, value = chunk.strip().partition("=")
        key = name.strip()
        if not sep or not key or key in seen:
            continue
        seen.add(key)
        out.append(
            {
                "name": key,
                "value": value.strip(),
                "domain": domain,
                "path": "/",
            }
        )
    return out


def _extract_study_enc(html: str) -> tuple[str, str]:
    """从 ``studentcourse`` 页面提取 ``toOld()`` 里给 ``studentstudy`` 用的 ``enc`` 与 ``cpi``。"""
    text = html or ""
    m_enc = _RE_STUDY_ENC.search(text)
    m_cpi = _RE_STUDY_CPI.search(text)
    return (m_enc.group(1) if m_enc else "", m_cpi.group(1) if m_cpi else "")


@dataclass
class _PlaySlot:
    """单个正在播放中的独立浏览器上下文状态。"""

    index: int
    course: Course
    target: VideoTarget
    context: Any
    page: Any
    study_url: str = ""
    card_frame: Any = None
    video_frame: Any = None
    iframe_el: Any = None
    started_at: float = field(default_factory=time.monotonic)
    last_advance_at: float = field(default_factory=time.monotonic)
    last_log_at: float = 0.0
    ended_at: float | None = None
    reloaded: bool = False
    passed: bool = False
    blocked: str = ""
    requests: int = 0
    last_resp: dict[str, Any] = field(default_factory=dict)
    last_pos: float = 0.0
    max_pos: float = 0.0
    duration: float = 0.0
    done: bool = False
    ok: bool | None = False
    status: str = "unconfirmed"
    reason: str = ""

    def to_result(self) -> dict[str, Any]:
        return {
            "label": self.target.label,
            "jobid": self.target.jobid,
            "object_id": self.target.object_id,
            "kind": self.target.kind,
            "applied": True,
            "ok": self.ok,
            "status": self.status,
            "reason": self.reason,
            "requests": self.requests,
        }


def _match_iframe_data(raw_data: str, target: VideoTarget) -> bool:
    """判断知识卡里某个 iframe 的 ``data`` 属性是否对应目标任务点。"""
    if not raw_data:
        return False
    if target.object_id and target.object_id in raw_data:
        return True
    if target.jobid and target.jobid in raw_data:
        return True
    with contextlib.suppress(ValueError, TypeError):
        parsed = json.loads(raw_data)
        if isinstance(parsed, dict):
            obj = str(parsed.get("objectid") or parsed.get("objectId") or "")
            jid = str(parsed.get("_jobid") or parsed.get("jobid") or "")
            if target.object_id and obj == target.object_id:
                return True
            if target.jobid and jid == target.jobid:
                return True
    return False


class ChaoxingBrowserPlayer:
    """用本机真实浏览器（Edge / Chrome / Chromium）静音播放超星音视频任务点。"""

    def __init__(
        self,
        account: AccountConfig,
        settings: HttpSettings | None = None,
        *,
        log: Log | None = None,
        apply: bool = False,
        speed: float = 1.0,
        headless: bool = True,
        force: bool = False,
        check_cancelled: Callable[[], None] | None = None,
        writer: ChaoxingVideoWriter | None = None,
    ) -> None:
        self.account = account
        self.settings = settings or HttpSettings()
        self.log = log or Log(quiet=True)
        self.apply = bool(apply)
        self.speed = max(1.0, min(2.0, float(speed or 1.0)))
        self.headless = bool(headless)
        self.force = bool(force)
        self._cancel_cb = check_cancelled
        self._writer = writer or ChaoxingVideoWriter(
            account,
            self.settings,
            log=self.log,
            apply=False,
            check_cancelled=check_cancelled,
        )
        self._enc_cache: dict[str, tuple[str, str]] = {}

    def _check_cancelled(self) -> None:
        if self._cancel_cb is not None:
            self._cancel_cb()

    def _course_study_tokens(self, course: Course, target: VideoTarget) -> tuple[str, str]:
        cid = str(course.id)
        if cid in self._enc_cache:
            return self._enc_cache[cid]
        clazz_id = target.clazz_id or str(course.extra.get("class_id", ""))
        cpi = target.cpi or str(course.extra.get("cpi", ""))
        url = _STUDENT_COURSE_URL.format(courseid=cid, clazzid=clazz_id, cpi=cpi)
        html = self._writer.http.get_text(url, note="获取学习页校验参数", default="")
        enc, page_cpi = _extract_study_enc(html)
        pair = (enc, page_cpi or cpi)
        self._enc_cache[cid] = pair
        return pair

    def _study_url(self, course: Course, target: VideoTarget) -> str:
        enc, cpi = self._course_study_tokens(course, target)
        clazz_id = target.clazz_id or str(course.extra.get("class_id", ""))
        return _STUDENT_STUDY_URL.format(
            chapter_id=target.knowledge_id,
            course_id=course.id,
            clazz_id=clazz_id,
            cpi=cpi,
            enc=enc,
        )

    def _launch_browser(self, playwright: Any) -> tuple[Any, str]:
        args = [
            "--mute-audio",
            "--autoplay-policy=no-user-gesture-required",
            "--disable-blink-features=AutomationControlled",
            # 多标签并发播放时防止 Chromium 挂起后台标签页的定时器与视频解码
            "--disable-background-timer-throttling",
            "--disable-backgrounding-occluded-windows",
            "--disable-renderer-backgrounding",
        ]
        last_err: Exception | None = None
        for channel in ("msedge", "chrome", None):
            try:
                kwargs: dict[str, Any] = {"headless": self.headless, "args": args}
                if channel is not None:
                    kwargs["channel"] = channel
                browser = playwright.chromium.launch(**kwargs)
                return browser, (channel or "chromium")
            except Exception as exc:
                last_err = exc
                continue
        raise WritebackError(
            f"无法启动本机浏览器（已尝试 Edge / Chrome / Chromium）：{last_err}",
            hint="请确认本机已安装 Microsoft Edge 或 Chrome，或执行 `playwright install chromium`。",
        )

    def _find_target_video(self, page: Any, target: VideoTarget) -> tuple[Any, Any, Any, bool]:
        """在 ``studentstudy`` 页面内定位目标视频对应的 ``(card_frame, video_frame, iframe_el, already_passed)``。"""
        deadline = time.monotonic() + 25.0
        clicked_tabs = False
        while time.monotonic() < deadline:
            self._check_cancelled()
            card_frames = [fr for fr in page.frames if "knowledge/cards" in (fr.url or "")]
            for cfr in card_frames:
                try:
                    iframes = cfr.locator("iframe").element_handles()
                except Exception:
                    continue
                for el in iframes:
                    try:
                        raw_data = el.get_attribute("data") or ""
                        src = el.get_attribute("src") or ""
                    except Exception:
                        continue
                    if not _match_iframe_data(raw_data, target):
                        continue
                    if "modules/video" not in src and "modules/audio" not in src:
                        continue
                    already = False
                    with contextlib.suppress(Exception):
                        already = bool(
                            el.evaluate("el => Boolean(el.closest('.ans-job-finished'))")
                        )
                    if already:
                        return cfr, None, el, True
                    with contextlib.suppress(Exception):
                        el.scroll_into_view_if_needed(timeout=3000)
                    vfr = el.content_frame()
                    if vfr is not None:
                        try:
                            if vfr.locator("video, audio").count() > 0:
                                return cfr, vfr, el, False
                        except Exception:
                            pass
            # 若章节有多个卡片标签页（dct1/dct2/...），尝试依次切一下找目标
            if not clicked_tabs and time.monotonic() > deadline - 16.0:
                clicked_tabs = True
                with contextlib.suppress(Exception):
                    tabs = page.locator(".prev_ul li[id^='dct']")
                    count = tabs.count()
                    for idx in range(1, min(count, 6)):
                        self._check_cancelled()
                        tabs.nth(idx).click(timeout=3000)
                        page.wait_for_timeout(1500)
                        for cfr in page.frames:
                            if "knowledge/cards" not in (cfr.url or ""):
                                continue
                            for el in cfr.locator("iframe").element_handles():
                                raw_data = el.get_attribute("data") or ""
                                if _match_iframe_data(raw_data, target):
                                    break
                            else:
                                continue
                            break
                        else:
                            continue
                        break
            page.wait_for_timeout(500)
        return None, None, None, False

    def _open_slot(
        self,
        browser: Any,
        cookies: list[dict[str, Any]],
        index: int,
        course: Course,
        target: VideoTarget,
    ) -> _PlaySlot:
        # 每个并发任务使用独立的 BrowserContext（独立窗口 + 独立 localStorage/BroadcastChannel），
        # 彻底杜绝多开标签页互相抢焦点、触发 visibilitychange/blur 把另一路播放重置回 0 秒。
        ctx = browser.new_context(
            viewport={"width": 1280, "height": 840},
            user_agent=_BROWSER_UA,
        )
        ctx.add_init_script(_KEEP_VISIBLE_JS)
        ctx.add_cookies(cookies)
        page = ctx.new_page()
        study_url = self._study_url(course, target)
        slot = _PlaySlot(
            index=index,
            course=course,
            target=target,
            context=ctx,
            page=page,
            study_url=study_url,
            duration=float(target.att_duration or 0),
        )

        def _on_response(resp: Any) -> None:
            url = resp.url or ""
            if "/multimedia/log/" not in url:
                return
            if target.object_id and target.object_id not in url and target.jobid not in url:
                return
            slot.requests += 1
            if resp.status == 403:
                slot.blocked = "平台返回 403（可能触发风控或验证码）"
                return
            with contextlib.suppress(Exception):
                body = resp.text()
                data = json.loads(body)
                if isinstance(data, dict):
                    slot.last_resp = data
                    if data.get("isPassed") is True:
                        slot.passed = True

        page.on("response", _on_response)

        self.log.info(f"  [浏览器] 打开章节：{target.label}")
        try:
            page.goto(study_url, wait_until="domcontentloaded", timeout=25000)
        except Exception as exc:
            slot.done = True
            slot.ok = False
            slot.status = "failed"
            slot.reason = f"打开学习页超时或失败：{exc}"
            return slot

        # 检测登录失效跳回 passport2
        if "passport2.chaoxing.com" in (page.url or ""):
            slot.done = True
            slot.ok = False
            slot.status = "failed"
            slot.reason = "浏览器被重定向到登录页，学习通 Cookie 可能已失效，请重新扫码登录"
            return slot

        card_fr, video_fr, iframe_el, already = self._find_target_video(page, target)
        if already:
            slot.done = True
            slot.ok = True
            slot.status = "passed"
            slot.reason = "页面显示该任务点已完成（ans-job-finished）"
            return slot
        if video_fr is None:
            slot.done = True
            slot.ok = False
            slot.status = "failed"
            slot.reason = "在章节页面中未找到对应的音视频播放器（可能章节未解锁或页面加载超时）"
            return slot

        slot.card_frame = card_fr
        slot.video_frame = video_fr
        slot.iframe_el = iframe_el
        slot.last_advance_at = time.monotonic()
        self._kick_playback(slot, first=True)
        return slot

    def _reload_slot(self, slot: _PlaySlot) -> None:
        """视频流长时间卡死在 0 秒或中途停滞时，原页刷新一次重新拉流续播。"""
        slot.reloaded = True
        self.log.debug(
            f"  [浏览器] {slot.target.label}: 连续 {int(STALL_RELOAD_SECONDS)} 秒无进度，自动刷新页面续播…"
        )
        try:
            slot.page.goto(slot.study_url, wait_until="domcontentloaded", timeout=25000)
            card_fr, video_fr, iframe_el, already = self._find_target_video(slot.page, slot.target)
            if already:
                slot.passed = True
                return
            if video_fr is not None:
                slot.card_frame = card_fr
                slot.video_frame = video_fr
                slot.iframe_el = iframe_el
                self._kick_playback(slot, first=True)
        except Exception as exc:
            self.log.debug(f"  [浏览器] {slot.target.label}: 自动刷新重试失败：{exc}")

    def _kick_playback(self, slot: _PlaySlot, *, first: bool = False) -> None:
        vfr = slot.video_frame
        if vfr is None:
            return
        with contextlib.suppress(Exception):
            vfr.evaluate(
                """(rate) => {
                    const m = document.querySelector('video, audio');
                    if (!m) return;
                    m.muted = true;
                    m.volume = 0;
                    if (rate > 1 && rate <= 2) {
                        try { m.playbackRate = rate; } catch (e) {}
                    }
                }""",
                self.speed,
            )
        if first:
            with contextlib.suppress(Exception):
                btn = vfr.locator(".vjs-big-play-button")
                if btn.count() > 0 and btn.first.is_visible():
                    btn.first.click(timeout=2000)
        with contextlib.suppress(Exception):
            vfr.evaluate(
                """(rate) => {
                    const m = document.querySelector('video, audio');
                    if (!m) return;
                    m.muted = true;
                    m.volume = 0;
                    if (rate > 1 && rate <= 2) {
                        try { m.playbackRate = rate; } catch (e) {}
                    }
                    if (m.paused && !m.ended) {
                        const p = m.play();
                        if (p && typeof p.catch === 'function') p.catch(() => {});
                    }
                }""",
                self.speed,
            )

    def _detect_verification_popup(self, slot: _PlaySlot) -> str:
        """检测页面是否弹出了人脸识别或验证码弹窗（绝不绕过，如实报告）。"""
        for fr in (slot.page, slot.card_frame, slot.video_frame):
            if fr is None:
                continue
            with contextlib.suppress(Exception):
                hit = fr.evaluate(
                    """() => {
                        const checks = [
                            ['#faceCollection', '弹出人脸识别验证'],
                            ['.cx-face-dialog', '弹出人脸识别验证'],
                            ['#cx_captcha_box', '弹出图形验证码'],
                            ['.captcha-modal', '弹出图形验证码'],
                        ];
                        for (const [sel, msg] of checks) {
                            const el = document.querySelector(sel);
                            if (el && el.offsetParent !== null) return msg;
                        }
                        const quiz = document.querySelector('.ans-videoquiz, #videoquiz-continue');
                        if (quiz && quiz.offsetParent !== null) return '弹出视频内嵌测验题';
                        return '';
                    }"""
                )
                if hit:
                    return str(hit)
        return ""

    def _poll_slot(self, slot: _PlaySlot) -> None:
        if slot.done:
            return
        now_t = time.monotonic()

        # 1. 网络层拦截到 isPassed=true -> 立刻判定通过
        if slot.passed:
            slot.done = True
            slot.ok = True
            slot.status = "passed"
            slot.reason = "真实浏览器播放通过（平台回 isPassed=true）"
            return

        # 2. DOM 层出现 ans-job-finished 绿标 -> 判定通过
        if slot.iframe_el is not None:
            with contextlib.suppress(Exception):
                if bool(slot.iframe_el.evaluate("el => Boolean(el.closest('.ans-job-finished'))")):
                    slot.done = True
                    slot.ok = True
                    slot.status = "passed"
                    slot.reason = "真实浏览器播放通过（页面任务点已变绿）"
                    return

        if slot.blocked:
            slot.done = True
            slot.ok = False
            slot.status = "failed"
            slot.reason = slot.blocked
            return

        # 3. 检测人脸/验证码/视频弹题（有头模式提示用户处理，无头模式跳过以免死等）
        popup = self._detect_verification_popup(slot)
        if popup:
            if self.headless:
                slot.done = True
                slot.ok = None
                slot.status = "skipped"
                slot.reason = f"页面{popup}，无头模式不绕过验证；可取消勾选「后台静默播放」后手动处理"
                return
            if now_t - slot.last_log_at >= 15.0:
                slot.last_log_at = now_t
                self.log.warn(f"  {slot.target.label}: {popup}，请在弹出的浏览器窗口手动完成后继续…")

        # 4. 读取真实 <video> 播放进度
        state: dict[str, Any] = {}
        if slot.video_frame is not None:
            with contextlib.suppress(Exception):
                state = slot.video_frame.evaluate(
                    """() => {
                        const m = document.querySelector('video, audio');
                        if (!m) return {};
                        return {
                            currentTime: Number(m.currentTime || 0),
                            duration: Number(m.duration || 0),
                            paused: Boolean(m.paused),
                            ended: Boolean(m.ended),
                            playbackRate: Number(m.playbackRate || 1),
                            readyState: Number(m.readyState || 0),
                        };
                    }"""
                ) or {}

        cur = float(state.get("currentTime") or 0.0)
        dur = float(state.get("duration") or slot.duration or slot.target.att_duration or 0.0)
        if dur > 0:
            slot.duration = dur
        if cur > slot.last_pos + 0.4 or cur > slot.max_pos + 0.4:
            slot.last_advance_at = now_t
        if cur > slot.max_pos:
            slot.max_pos = cur
        slot.last_pos = cur
        paused = bool(state.get("paused"))
        ended = bool(state.get("ended"))
        rate = float(state.get("playbackRate") or self.speed)

        if paused and not ended and not popup:
            self._kick_playback(slot, first=False)

        if now_t - slot.last_log_at >= 25.0 and dur > 0:
            slot.last_log_at = now_t
            self.log.debug(
                f"  [浏览器] {slot.target.label}: {int(cur)}/{int(dur)}s ({rate:g}x)"
            )

        # 5. 卡死检测：连续 35 秒无进度自动刷新续播一次；连续 95 秒仍无进度快速熔断释放槽位
        stalled_for = now_t - slot.last_advance_at
        if not ended and not popup and slot.ended_at is None:
            if stalled_for >= STALL_RELOAD_SECONDS and not slot.reloaded:
                self._reload_slot(slot)
                return
            if stalled_for >= STALL_FAIL_SECONDS:
                slot.done = True
                slot.ok = False
                slot.status = "failed"
                slot.reason = (
                    f"视频流连续 {int(stalled_for)} 秒无进度（停在 {int(cur)}/{int(dur)}s），"
                    "已自动跳过；可稍后单独重试或调小并发数"
                )
                return

        # 5. 播完后宽限 15 秒等最后一条 isdrag=4 心跳返回 isPassed
        if ended or (dur > 0 and cur >= dur - 0.8):
            if slot.ended_at is None:
                slot.ended_at = now_t
                self.log.debug(f"  [浏览器] {slot.target.label}: 播放结束，等待平台确认 isPassed…")
            elif now_t - slot.ended_at >= 15.0:
                slot.done = True
                slot.ok = False
                slot.status = "unconfirmed"
                extra = ""
                if slot.last_resp:
                    extra = (
                        f"（videoTimeLimit={slot.last_resp.get('videoTimeLimit')}, "
                        f"hasJobLimit={slot.last_resp.get('hasJobLimit')}）"
                    )
                slot.reason = f"真实浏览器已播完 {int(dur)} 秒，但平台仍未返回 isPassed=true{extra}"
                return

        # 6. 超时保护：最长等待 预计播放时长 + 180 秒
        max_wait = max(180.0, (dur / max(1.0, self.speed)) + 180.0) if dur > 0 else 600.0
        if now_t - slot.started_at > max_wait:
            slot.done = True
            slot.ok = False
            slot.status = "failed"
            slot.reason = f"浏览器播放超时（已等 {int(now_t - slot.started_at)} 秒，停在 {int(cur)}/{int(dur)}s）"

    def run(
        self,
        work: Sequence[tuple[Course, VideoTarget]],
        *,
        workers: int = 2,
        on_step: Callable[[int, int, VideoTarget], None] | None = None,
    ) -> list[dict[str, Any]]:
        """在真实浏览器中按并发标签数播放 ``work`` 中的音视频任务点。"""
        todo = list(work)
        if not todo:
            return []

        if not self.apply:
            out: list[dict[str, Any]] = []
            for idx, (_course, target) in enumerate(todo, 1):
                self._check_cancelled()
                self.log.info(
                    f"  [演练-浏览器] {target.label}（{target.att_duration or '?'} 秒，{self.speed:g}x 静音播放）"
                )
                out.append(
                    {
                        "label": target.label,
                        "jobid": target.jobid,
                        "object_id": target.object_id,
                        "kind": target.kind,
                        "applied": False,
                        "ok": None,
                        "status": "dry",
                        "reason": f"演练（真实浏览器 {self.speed:g}x 播放，不打开网页）",
                        "requests": 0,
                    }
                )
                if on_step is not None:
                    on_step(idx, len(todo), target)
            return out

        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise WritebackError(
                "未安装 playwright，无法使用「真实浏览器播放」模式",
                hint="请在终端执行 `pip install playwright`（复用本机 Edge/Chrome，无需额外下载浏览器）。",
            ) from exc

        cookies = parse_cookie_entries(self.account.cookie)
        if not cookies:
            raise WritebackError("学习通 Cookie 为空，无法注入浏览器会话")

        max_tabs = max(1, min(MAX_BROWSER_TABS, int(workers or 1)))
        results: list[dict[str, Any] | None] = [None] * len(todo)
        done_count = 0

        # 预处理：整门课自动入队时，提前跳过已满进度未过的死态节点与无头模式下的章节级人脸抓拍
        live_queue: list[tuple[int, Course, VideoTarget]] = []
        for idx, (course, target) in enumerate(todo):
            self._check_cancelled()
            if (
                not self.force
                and target.att_duration > 0
                and target.play_time_ms >= target.att_duration * 1000
                and not target.passed
            ):
                reason = (
                    f"平台记的播放位置已满（{target.play_time_ms // 1000}/{target.att_duration} 秒）"
                    "但未判通过（平台死态），自动跳过以免卡住队列"
                )
                self.log.warn(f"  {target.label}: {reason}")
                results[idx] = {
                    "label": target.label,
                    "jobid": target.jobid,
                    "object_id": target.object_id,
                    "kind": target.kind,
                    "applied": True,
                    "ok": False,
                    "status": "stuck",
                    "reason": reason,
                    "requests": 0,
                }
                done_count += 1
                if on_step is not None:
                    on_step(done_count, len(todo), target)
                continue
            if not self.force and self.headless and target.course_capture:
                reason = (
                    "该课程开启了章节人脸抓拍（chapterCapture=1），后台静默模式自动跳过；"
                    "可取消勾选「后台静默」后手动完成验证"
                )
                self.log.warn(f"  {target.label}: {reason}")
                results[idx] = {
                    "label": target.label,
                    "jobid": target.jobid,
                    "object_id": target.object_id,
                    "kind": target.kind,
                    "applied": True,
                    "ok": None,
                    "status": "skipped",
                    "reason": reason,
                    "requests": 0,
                }
                done_count += 1
                if on_step is not None:
                    on_step(done_count, len(todo), target)
                continue
            live_queue.append((idx, course, target))

        if not live_queue:
            return [r for r in results if r is not None]

        with sync_playwright() as p:
            browser, channel = self._launch_browser(p)
            mode_txt = "后台静默" if self.headless else "可见窗口"
            self.log.info(
                f"已启动本机 {channel}（{mode_txt} · {self.speed:g}x · 最多 {max_tabs} 路独立窗口并发播放）"
            )
            active: list[_PlaySlot] = []
            try:
                pending_idx = 0

                while pending_idx < len(live_queue) or active:
                    self._check_cancelled()

                    # 补满并发窗口（每个任务独立 BrowserContext，互不抢焦点）
                    while pending_idx < len(live_queue) and len(active) < max_tabs:
                        self._check_cancelled()
                        orig_idx, course, target = live_queue[pending_idx]
                        slot = self._open_slot(browser, cookies, orig_idx, course, target)
                        pending_idx += 1
                        if slot.done:
                            results[slot.index] = slot.to_result()
                            done_count += 1
                            if slot.ok is True:
                                self.log.ok(f"  {target.label}: {slot.reason}")
                            else:
                                self.log.warn(f"  {target.label}: {slot.reason}")
                            with contextlib.suppress(Exception):
                                slot.context.close()
                            if on_step is not None:
                                on_step(done_count, len(todo), target)
                        else:
                            active.append(slot)

                    if not active:
                        break

                    # 轮询所有正在播放的窗口（每轮 0.5 秒，取消即时响应）
                    still_active: list[_PlaySlot] = []
                    for slot in active:
                        self._check_cancelled()
                        self._poll_slot(slot)
                        if slot.done:
                            results[slot.index] = slot.to_result()
                            done_count += 1
                            if slot.ok is True:
                                self.log.ok(f"  {slot.target.label}: {slot.reason}")
                            else:
                                self.log.warn(f"  {slot.target.label}: {slot.reason}")
                            with contextlib.suppress(Exception):
                                slot.context.close()
                            if on_step is not None:
                                on_step(done_count, len(todo), slot.target)
                        else:
                            still_active.append(slot)
                    active = still_active
                    if active:
                        # 让 Playwright 事件循环处理所有上下文的网络回调并等待 0.5s
                        with contextlib.suppress(Exception):
                            active[0].page.wait_for_timeout(500)
            finally:
                for slot in active:
                    with contextlib.suppress(Exception):
                        slot.context.close()
                with contextlib.suppress(Exception):
                    browser.close()

        return [r for r in results if r is not None]
