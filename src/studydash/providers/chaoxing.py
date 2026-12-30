"""超星学习通（chaoxing / 学习通）适配器。

**只读**：这里全部都是 GET。课程进度、章节任务点、作业与测验状态，都只读出来
展示，不做任何提交动作。

验证状态
--------
* 课程列表 + 课程进度：**已验证**（逻辑自 v1 迁移，长期在用）
* **作业 / 待办列表：已验证**（2026-10-19，真实账号 21 条跨 9 门课）。数据在
  手机版 ``/mooc-ans/work/stu-work`` 的服务端直出 HTML 里，一次 GET 就拿到全账号
  的作业；未提交项再逐条读详情页拿**绝对截止时间**（列表页只给「剩余 X 小时」）。
* 章节任务点：**实验性**，默认关闭。用 ``options.chapters: true`` 打开。这段依赖
  ``knowledge/cards`` 的响应结构，平台改版就会失效——失效时会明确报警告，而不是
  安静地返回空列表。怀疑失效时跑::

      studydash probe chaoxing

  把原始响应贴到 issue 里，改解析逻辑即可，不需要维护者的账号。
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from html import unescape as _unescape
from typing import Any

from ..htmlx import parse as _parse_html
from ..http import HttpError
from ..model import Assignment, Course, Progress, now, parse_dt
from .base import AuthError, Provider, ProviderError, ProviderMeta, register

# --------------------------------------------------------------------------- #
# 端点
# --------------------------------------------------------------------------- #

EP_COURSE_LIST = (
    "https://mooc2-ans.chaoxing.com/mooc2-ans/visit/courses/list"
    "?rss=1&start=0&size=500&catalogId=0&searchname="
)
EP_COURSE_PAGE = (
    "https://mooc2-ans.chaoxing.com/mooc2-ans/mycourse/studentcourse"
    "?courseid={courseid}&clazzid={clazzid}&cpi={cpi}&ut=s&t={ts}"
)
EP_KNOWLEDGE_CARDS = (
    "https://mooc1.chaoxing.com/knowledge/cards"
    "?clazzid={clazzid}&courseid={courseid}&knowledgeid={knowledgeid}"
    "&num=0&ut=s&cpi={cpi}&v={ts}&mooc2=1"
)
#: 作业列表（手机版）。**不带任何课程参数**也返回全账号的作业，一次 GET 就够：
#: 传 courseId 反而只是被忽略（实测三种写法响应完全相同）。列表里同时有课程 id、
#: 标题、提交状态和「剩余 X 小时」，未提交项的绝对截止时间在详情页。
EP_WORK_LIST = "https://mooc1.chaoxing.com/mooc-ans/work/stu-work?ut=s"

# --------------------------------------------------------------------------- #
# 正则
# --------------------------------------------------------------------------- #

RE_COURSE_ID = re.compile(r"course[Ii]d=(\d+)")
#: 同一个字段在两类响应里长得不一样：URL 里是 ``courseid=111``，JSON 里是
#: ``"courseId": 111``。诊断要说「数据在，只是没匹配上」就必须两种都认，
#: 否则一份含 courseId 的 JSON 会被误报成「页面结构变了」。
_RE_COURSE_ID_ANY = re.compile(r"course[Ii]d[\"']?\s*[:=]")
RE_CLAZZ_ID = re.compile(r"cla[zs]{2}[Ii]d=(\d+)")
RE_CPI = re.compile(r"cpi=(\d+)")
RE_PERCENT = re.compile(r"(\d{1,3}(?:\.\d+)?)\s*%")
RE_TAG = re.compile(r"<[^>]+>")
#: 课程 ``<li>`` 的开口锚点：每个课程条目都带 ``id="c_<courseid>"``。
#:
#: 这里**不能**用一个 ``<li …>(.*?)</li>`` 或 ``(?=<li|</ul>)`` 式的正则——真实
#: 列表页里课程 ``<li>`` 内部嵌了 ``<ul class="hanlde-list">``（"移动到/退课"
#: 菜单），菜单里又是 ``<li>``。任何以 ``<li``/``</ul>`` 当右边界的写法都会停在
#: 第一个嵌套标签处：外层容器被第一个 ``</ul>`` 截断（22 门课只剩 1 门），条目
#: 块在 ``<li class="move-to">`` 处断掉（课名/教师全落在块外，退化成"课程 编号"）。
#: 改成以锚点切分后再按位置取相邻两锚点之间的正文，与嵌套深度无关。
RE_COURSE_ANCHOR = re.compile(r"<li\b[^>]*\bid=[\"']c_(\d+)[\"'][^>]*>", re.I)
#: ``<ul id="courseList">`` 只用来定位起点（不匹配到 ``</ul>``，避免被内层 ul 截断）
RE_UL_COURSE_LIST_OPEN = re.compile(
    r"<ul\b[^>]*id=[\"']courseList[\"'][^>]*>", re.I
)
#: 备用锚点：没有 ``id="c_<courseid>"`` 的老页面用类名 ``class="course …"`` 切分。
#: 这里只抓出 ``class`` 值，是否真是课程条目交给 :func:`_is_course_li` 判——
#: 不能用 ``\bcourse\b``：``class="quit-course"``（退课菜单）同样命中，退课按钮
#: 会被当成一门课，并把所属课程的正文从中间切断。
RE_LI_CLASS_ANCHOR = re.compile(r"<li\b[^>]*\bclass=[\"']([^\"']*)[\"'][^>]*>", re.I)


def _is_course_li(class_value: str) -> bool:
    """``class`` 里要有**独立**的 ``course`` 记号才算课程条目。

    ``course`` / ``course clearfix catalog_0`` / ``course-item`` 都算；
    ``quit-course``、``move-to``、``learnCourse`` 不算。
    """
    return any(
        token == "course" or token.startswith("course-")
        for token in class_value.split()
    )
#: 课名：``<span class="course-name overHidden2" title="…">…</span>``。``title``
#: 属性优先（正文里可能带 ``&nbsp;`` 与学期后缀，属性值是干净的课名）。
RE_COURSE_NAME_BLOCK = re.compile(
    r"<span\b[^>]*class=[\"'][^\"']*course-name[^\"']*[\"'][^>]*>(.*?)</span>", re.S | re.I
)
RE_COURSE_NAME_TITLE = re.compile(
    r"<span\b[^>]*class=[\"'][^\"']*course-name[^\"']*[\"'][^>]*?\btitle=[\"']([^\"']*)[\"']",
    re.I,
)
#: 教师：``<p class="line2 color3" title="尚俊平">尚俊平</p>``。页面里没有"教师"
#: 字样，靠前缀找是找不到的。
RE_COURSE_TEACHER_BLOCK = re.compile(
    r"<p\b[^>]*class=[\"'][^\"']*\bcolor3\b[^\"']*[\"'][^>]*>(.*?)</p>", re.S | re.I
)
RE_COURSE_TEACHER_TITLE = re.compile(
    r"<p\b[^>]*class=[\"'][^\"']*\bcolor3\b[^\"']*[\"'][^>]*?\btitle=[\"']([^\"']*)[\"']",
    re.I,
)
#: 课名兜底：老版本把课名放在链接的 ``title`` 或 ``<a>`` 正文 / ``<h3>`` 里。
#: 真实页命中不到上面那两条时才会走到这里，属于"别退化成占位名"的保险。
RE_LINK_TITLE = re.compile(r"<a\b[^>]*\btitle=[\"']([^\"']*)[\"']", re.I)
RE_H3 = re.compile(r"<h3\b[^>]*>(.*?)</h3>", re.S | re.I)
RE_LINK_TEXT = re.compile(r"<a\b[^>]*>(.*?)</a>", re.S | re.I)
#: 教师兜底：老版本写成 ``讲师：姓名`` / ``授课教师：姓名``。
RE_TEACHER_PREFIX = re.compile(
    r"(?:授课教师|教师|讲师|老师)\s*[：:]\s*([^<\n]{1,40})", re.I
)
#: ``mArg`` 的起点。注意页面上先有一句 ``mArg = "";``（空串），
#: 所以这里用前瞻断言 ``{`` 把它跳过去，只认真正的对象。
RE_MARG_START = re.compile(r"mArg\s*=\s*(?=\{)", re.I)


def extract_marg(html: str) -> str:
    """从知识卡页里取出 ``mArg`` 那个 JSON 对象。

    页面里的原样是 ``mArg = {...};\\n}catch(e){``——对象结束后还跟着 ``};``。
    早期版本用非贪婪正则 ``mArg\\s*=\\s*(\\{[\\s\\S]*?\\})\\s*catch`` 去匹配，会在
    对象闭合后继续吞掉 ``};`` 之类的尾巴，``json.loads`` 于是报
    ``Extra data: line 1 column ...``，任务点就全部解析不出来。
    这里改成按花括号层级扫描，并跳过字符串字面量里的括号。取不到返回空串。
    """
    match = RE_MARG_START.search(html)
    if not match:
        return ""
    start = match.end()
    depth = 0
    quote = ""
    escaped = False
    for index in range(start, len(html)):
        char = html[index]
        if quote:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = ""
            continue
        if char in "\"'":
            quote = char
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return html[start : index + 1]
    return ""

#: 课程页头部：``已完成任务点: <span style="color:#00B368">0</span>/77``。
#: 数字常被包在 span/em 里，所以数字两侧都要允许穿标签。
RE_HEAD_TASK = re.compile(
    r"已完成任务点\s*[:：]?\s*(?:<[^<>]{0,200}>\s*)?(\d+)\s*(?:</[^<>]{0,60}>\s*)?"
    r"/\s*(?:<[^<>]{0,200}>\s*)?(\d+)",
    re.I,
)
#: 每个章节节点是一个 ``<div class="chapter_item" id="cur<knowledgeId>" onclick="toOld(...)">``
RE_CHAPTER_ITEM_OPEN = re.compile(
    r"<div\b([^>]*\bclass=[\"'][^\"']*\bchapter_item\b[^\"']*[\"'][^>]*)>", re.I
)
RE_ITEM_ID = re.compile(r"\bid=[\"']cur(\d+)[\"']", re.I)
RE_ITEM_TOOLD = re.compile(r"toOld\s*\(\s*[\"']?\d+[\"']?\s*,\s*[\"']?(\d+)", re.I)
RE_ITEM_SBAR = re.compile(r"class=[\"'][^\"']*\bcatalog_sbar\b[^\"']*[\"'][^>]*>([^<]{0,24})<", re.I)
#: 该节点还剩几个任务点没完成
RE_ITEM_PENDING = re.compile(
    r"class=[\"'][^\"']*\bcatalog_points_yi\b[^\"']*[\"'][^>]*>\s*(\d+)\s*<", re.I
)
#: 该节点挂了几份作业/测验
RE_ITEM_JOBS = re.compile(
    r"<input\b[^>]*\bclass=[\"'][^\"']*\bknowledgeJobCount\b[^\"']*[\"'][^>]*>", re.I
)
RE_ATTR = re.compile(r"\b([\w-]+)=[\"']([^\"']*)[\"']")

# --------------------------------------------------------------------------- #
# 作业列表（手机版 /work/stu-work）
# --------------------------------------------------------------------------- #
#
# 真实结构（2026-10 实测）::
#
#     <li onclick="goTask(this);" data="https://mooc1.chaoxing.com/mooc-ans/
#         android/mtaskmsgspecial?taskrefId=56258341&...&courseId=266688496
#         &clazzId=153613588&type=work&enc_task=…">
#       <div role="option">
#         <p aria-hidden="true">第5章 参数估计</p>
#         <span class="status" aria-hidden="true">未提交</span>
#         <span aria-hidden="true">《大数据统计分...》</span>
#         <span class="fr" aria-hidden="true">剩余995小时51分钟</span>
#       </div>
#     </li>
#
# 已完成/待批阅的条目没有 ``class="status"``，状态直接写成
# ``<span aria-hidden="true">已完成</span>``，而且**没有**「剩余…」。
# 列表里的课程名被截断成「大数据统计分...」，所以课程名一律按 courseId 回查课程
# 列表，别信这段显示文本。
RE_WORK_ITEM = re.compile(
    r"<li\b[^>]*\bonclick=[\"']goTask\(this\);[\"'][^>]*>", re.I
)
RE_WORK_DATA = re.compile(r"\bdata=[\"']([^\"']+)[\"']", re.I)
RE_WORK_TITLE = re.compile(r"<p\b[^>]*>(.*?)</p>", re.S | re.I)
RE_WORK_STATUS = re.compile(
    r"<span\b[^>]*\bclass=[\"'][^\"']*\bstatus\b[^\"']*[\"'][^>]*>(.*?)</span>",
    re.S | re.I,
)
RE_WORK_STATUS_TEXT = re.compile(
    r"<span\b[^>]*\baria-hidden=[\"']true[\"'][^>]*>\s*"
    r"(未提交|待批阅|已批阅|已完成|已过期|未开始)\s*</span>",
    re.I,
)
RE_WORK_COURSE_DISPLAY = re.compile(r"《([^》]*)》")
RE_WORK_REMAIN_HM = re.compile(r"剩余\s*(\d+)\s*小时\s*(\d+)\s*分钟")
RE_WORK_REMAIN_M = re.compile(r"剩余\s*(\d+)\s*分钟")
RE_WORK_REMAIN_D = re.compile(r"剩余\s*(\d+)\s*天(?:\s*(\d+)\s*小时)?")
RE_WORK_DUE_TEXT = re.compile(
    r"截止时间\s*[：:]\s*(\d{1,2}-\d{1,2}\s+\d{1,2}:\d{2})"
)
RE_WORK_DUE_ARIA = re.compile(
    r"截止时间\s*(\d{1,2})月(\d{1,2})日"
    r"(\d{1,2})时(\d{2})分(?:(\d{2})秒)?"
)
#: 已完成作业详情页顶部的分数：``<p class="Number"> 100 <span>分</span>``
RE_WORK_SCORE = re.compile(
    r"class=[\"'][^\"']*\bNumber\b[^\"']*[\"'][^>]*>\s*(\d+(?:\.\d+)?)\s*(?:<|分)", re.I
)
#: 中转页 ``jump()`` 里的真实答题路径：``'/work/phone/doHomeWork?courseId=...'``
RE_WORK_ANSWER_PATH = re.compile(
    r"['\"](/work/phone/doHomeWork\?[^'\"]*)['\"]"
)
#: 页头脚本里的路由前缀：``_CP_ = "/mooc-ans";``
RE_CP_CONST = re.compile(r"_CP_\s*=\s*[\"']([^\"']+)[\"']")

#: 列表里的状态文案 -> (模型 status, 是否已完成)。
#: ``已完成``／``待批阅`` 都算完成（一个已出分、一个等老师批），
#: 这样 ``classify_all`` 会把它们归到 ``done``，不会跑进待办里催人。
_WORK_STATUS_MAP: dict[str, tuple[str, bool]] = {
    "未提交": ("pending", False),
    "未开始": ("pending", False),
    "已过期": ("pending", False),
    "待批阅": ("submitted", True),
    "已批阅": ("graded", True),
    "已完成": ("submitted", True),
}

#: 章节任务点里 attachment 的 module/type -> 统一 kind
_KIND_MAP = (
    ("insertaudio", "video"),
    ("audio", "video"),
    ("video", "video"),
    ("read", "read"),
    ("book", "read"),
    ("document", "read"),
    ("doc", "read"),
    ("live", "live"),
    ("discuss", "discussion"),
    ("bbs", "discussion"),
    ("work", "homework"),
    ("homework", "homework"),
    ("home", "homework"),
    ("exam", "exam"),
    ("quiz", "quiz"),
    ("test", "quiz"),
)


def _strip_tags(html: str) -> str:
    text = RE_TAG.sub(" ", html or "")
    # 用 html.unescape 而不是手写实体表：课名/教师里会混 ``&nbsp;``（如
    # ``刘俊娟&nbsp;樊为刚``）以及 ``&#160;`` 这类数字实体，手写表漏一个就会把
    # ``&nbsp;`` 原样印到看板上。
    text = _unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def _clean_name(text: str) -> str:
    text = _strip_tags(text)
    text = re.sub(r"^(课程|课程名称)[:：]\s*", "", text)
    return text.strip(" -|·")[:120]


# --------------------------------------------------------------------------- #
# 章节节点（htmlx.Node -> 纯数据）
# --------------------------------------------------------------------------- #

def _chapter_name(item: Any) -> str:
    """节点名：``a.clicktitle`` → ``title`` 属性 → 目录名去掉编号。"""
    name_node = item.find("div", cls="catalog_name")
    if name_node is not None:
        link = name_node.find("a", cls="clicktitle")
        if link is not None:
            # 有的节点把 ``<span class="catalog_sbar">13.1</span>`` 放在 ``<a>``
            # 里面，于是 ``a.all_text`` 是「数据的图表展示 13.1」；先剥编号再判空。
            text = _strip_sbar(link.all_text, _chapter_sbar(item))
            if text:
                return text
        title = (item.get("title") or "").strip()
        if title:
            return _clean_name(title)
        return _strip_sbar(name_node.all_text, _chapter_sbar(item))
    return _clean_name(item.get("title") or "")


def _strip_sbar(text: str, sbar: str) -> str:
    """去掉名字尾巴上的目录编号（``统计学的性质与分类 1.1`` → ``统计学的性质与分类``）。"""
    text = text.strip()
    if sbar and text.endswith(sbar):
        text = text[: -len(sbar)]
    return _clean_name(text)


def _chapter_sbar(item: Any) -> str:
    node = item.find("span", cls="catalog_sbar")
    return _clean_name(node.all_text) if node is not None else ""


def _chapter_knowledge_id(item: Any) -> str:
    """``id="cur123"`` 或 ``onclick="toOld('cid','123',…)"`` 里的 knowledgeid。"""
    node_id = str(item.id or "")
    if node_id.startswith("cur"):
        return node_id[3:]
    match = RE_ITEM_TOOLD.search(item.get("onclick") or "")
    return match.group(1) if match else ""


def _chapter_points(item: Any) -> tuple[int, int]:
    """返回 ``(剩余任务点, knowledgeJobCount)``——两个数都是「还差几个」。

    实测两列逐个相等（1325 个节点），但来源不同：``catalog_points_yi`` 是页面
    显示值，``input.knowledgeJobCount`` 是脚本用的值。任一缺失时互相兜底。
    """
    pending = 0
    span = item.find("span", cls="catalog_points_yi")
    if span is not None:
        text = span.all_text.strip()
        if text.isdigit():
            pending = int(text)
    jobs = pending
    inp = item.find("input", cls="knowledgeJobCount")
    if inp is not None:
        value = (inp.get("value") or "").strip()
        if value.isdigit():
            jobs = int(value)
            pending = pending or jobs
    return pending, jobs


def _kind_of(*values: Any) -> str:
    blob = " ".join(str(v).lower() for v in values if v)
    for needle, kind in _KIND_MAP:
        if needle in blob:
            return kind
    return "other"


@register
class ChaoxingProvider(Provider):
    meta = ProviderMeta(
        id="chaoxing",
        name="超星学习通",
        short="超星",
        status="stable",
        color="#3b82f6",
        auth="cookie",
        login=True,
        homepage="https://i.chaoxing.com",
        verified="2026-10-19",
        note="课程列表、任务点进度（已完成任务点 X/Y）、章节树（每节还差几个任务点）"
        "与作业/待办列表都已用真实账号验证；逐条任务点清单可开（options.chapters）。",
    )

    # ------------------------------------------------------------------ #
    # 主流程
    # ------------------------------------------------------------------ #

    def fetch_course_list(self) -> list[Course]:
        """只拉取并解析课程列表（1 次 GET），不抓每门课进度和全量作业详情。

        供单门课写回 / 测验答题 / 刷次数快速定位 ``course_id`` 与 ``class_id``/``cpi``，
        避免点一门课的按钮却把全账号 20 多门课的页面和作业重抓一遍。
        """
        self.require_cookie()

        raw = self.http.get_text(
            EP_COURSE_LIST,
            headers={"Accept": "text/html,application/json,*/*"},
            note="课程列表",
        )
        if not raw:
            raise ProviderError(
                "课程列表页没有返回内容",
                hint="常见原因：Cookie 已过期，或被校园网/防火墙拦截。",
            )

        # 登录态就判这份响应本身：未登录时这个端点会把登录页当 200 直接回给，
        # 已登录才有 <ul id="courseList">。
        if self.looks_logged_out(raw):
            raise AuthError(
                "Cookie 已过期或未登录",
                hint=(
                    "重新在浏览器登录 https://i.chaoxing.com ，"
                    "复制 Cookie 整行覆盖配置文件里的 cookie 字段。"
                ),
            )

        courses = self._parse_course_list(raw)
        if not courses:
            raise ProviderError(
                "课程列表解析结果为空",
                hint=(
                    f"{self._diagnose_list_page(raw)}\n"
                    "    → 跑 `studydash probe chaoxing` 把原始响应留档下来（data/raw/），"
                    "解析逻辑在 providers/chaoxing.py。"
                ),
            )
        return courses

    def fetch(self) -> list[Course]:
        courses = self.fetch_course_list()

        if self.account.options.get("progress", True):
            self._fill_progress(courses)

        if self.account.options.get("works", True):
            self._fill_works(courses)

        if self.account.options.get("chapters"):
            self._enrich_with_chapters(courses)

        self.log.ok(f"{self.meta.name}: {len(courses)} 门课")
        return courses

    def probe_plan(self) -> list[tuple[str, str]]:
        plan = [("课程列表", EP_COURSE_LIST), ("作业列表", EP_WORK_LIST)]
        extra = str(self.account.options.get("probe_course", "")).strip()
        if extra:
            cid, _, clz = extra.partition(":")
            plan.append(
                (
                    "课程页（用于核对 token / 章节结构）",
                    EP_COURSE_PAGE.format(courseid=cid, clazzid=clz or cid, cpi="", ts=0),
                )
            )
        return plan

    # ------------------------------------------------------------------ #
    # 课程列表解析
    # ------------------------------------------------------------------ #

    def _diagnose_list_page(self, text: str) -> str:
        """解析为空时，把「这份响应到底长什么样」讲清楚。

        用户唯一能自己判断的事是「这是我的 Cookie 问题，还是平台改版」。只说一句
        「解析结果为空」等于把问题丢回给用户，所以这里把几个关键事实直接摊开：
        有多少字节、有没有那个 ``<ul id=courseList>`` 容器、容器里有几个 ``<li>``、
        正文像不像登录页。四句话就能把下一步该干什么指出来。
        """
        facts: list[str] = [f"响应 {len(text)} 字节"]
        if self.looks_logged_out(text):
            facts.append("正文看起来是登录页（Cookie 没生效）")

        # 数“有几门课”必须用锚点，不能用 ``<li>`` 总数：每个课程条目里还嵌着
        # 一层菜单 ``<li>``，数 ``<li>`` 会把 22 门课报成 60 多个条目。
        # 两种锚点同样要取并集（按位置去重），不能 ``or``——见 _parse_html_course_list。
        openers = RE_UL_COURSE_LIST_OPEN.search(text)
        starts = {m.start() for m in RE_COURSE_ANCHOR.finditer(text)}
        starts |= {
            m.start() for m in RE_LI_CLASS_ANCHOR.finditer(text) if _is_course_li(m.group(1))
        }
        count = len(starts)
        if openers:
            facts.append(f"找到了 <ul id=courseList>，识别到 {count} 门课")
            if not count:
                facts.append("容器里没有课程条目，可能是这个账号确实没有课程")
        else:
            facts.append("找不到 <ul id=courseList>，页面结构变了或这不是列表页")

        if RE_COURSE_ID.search(text) or _RE_COURSE_ID_ANY.search(text):
            facts.append("正文里出现过 courseId，说明数据在，是提取逻辑没匹配上")
        return "诊断：" + "；".join(facts) + "。"

    def _parse_course_list(self, text: str) -> list[Course]:
        items = self._parse_json_course_list(text)
        if items:
            self.log.debug(f"课程列表按 JSON 解析，{len(items)} 条")
            return self._courses_from_json(items)
        return self._parse_html_course_list(text)

    @staticmethod
    def _parse_json_course_list(text: str) -> list[dict] | None:
        """有些部署直接返回 JSON；递归找出形似课程对象的字典。"""
        stripped = text.lstrip()
        if not stripped.startswith(("{", "[")):
            return None
        try:
            obj = json.loads(text)
        except (ValueError, TypeError):
            return None

        found: list[dict] = []

        def walk(node: Any) -> None:
            if isinstance(node, dict):
                keys = {str(k).lower() for k in node}
                if keys & {"courseid", "course_id", "clazzid", "clazz_id"}:
                    found.append(node)
                for value in node.values():
                    walk(value)
            elif isinstance(node, list):
                for item in node:
                    walk(item)

        walk(obj)
        return found or None

    def _courses_from_json(self, items: list[dict]) -> list[Course]:
        courses: list[Course] = []
        seen: set[str] = set()
        for item in items:
            lowered = {str(k).lower(): v for k, v in item.items()}

            def pick(*names: str, default: Any = "", _row: dict[str, Any] = lowered) -> Any:
                for name in names:
                    value = _row.get(name.lower())
                    if value not in (None, ""):
                        return value
                return default

            cid = str(pick("courseId", "course_id", "id"))
            if not cid or cid in seen:
                continue
            seen.add(cid)

            percent = self._to_percent(pick("progress", "percent", "schedule", default=0))
            courses.append(
                Course(
                    id=cid,
                    name=_clean_name(str(pick("courseName", "course_name", "name", "title"))),
                    platform=self.meta.id,
                    teacher=_clean_name(str(pick("teacher", "teacherName", "personName"))),
                    term=_clean_name(str(pick("term", "termName", "semesterName"))),
                    url=str(pick("url", "courseUrl", default="")),
                    progress=[Progress("课程进度", round(percent * 100), 100)] if percent else [],
                    extra={
                        "class_id": str(pick("clazzid", "clazzId", "class_id")),
                        "cpi": str(pick("cpi")),
                        "platform_name": self.meta.name,
                    },
                )
            )
        return courses

    def _parse_html_course_list(self, text: str) -> list[Course]:
        # 只截到 ``<ul id="courseList">`` 的**开口**，不切到 ``</ul>``：每个课程
        # 条目内部还有一层 ``<ul class="hanlde-list">``，匹配到第一个 ``</ul>``
        # 会把扫描范围砍成第一门课（22 门变 1 门的直接原因）。
        opener = RE_UL_COURSE_LIST_OPEN.search(text)
        if opener:
            body = text[opener.end():]
        else:
            body = text
            self.log.debug("未找到 <ul id='courseList'>，回退到全文扫描")

        # 两种锚点要**合并**着用，不能二选一：真实页面的 22 条同时带着
        # ``id="c_…"`` 和 ``class="course …"``（同一条命中两次，按位置去重），
        # 但老版本页面只有类名。写成 ``a or b`` 的话，只要页面里出现一条
        # ``id="c_…"``，其余只有类名的条目就会被整批丢掉——那正是"22 门课只出
        # 1 门"换了个马甲的样子。
        anchors: list[tuple[int, int, str]] = []
        seen_start: set[int] = set()
        for start, end, cid in (
            [(m.start(), m.end(), m.group(1)) for m in RE_COURSE_ANCHOR.finditer(body)]
            + [
                (m.start(), m.end(), "")
                for m in RE_LI_CLASS_ANCHOR.finditer(body)
                if _is_course_li(m.group(1))
            ]
        ):
            if start in seen_start:
                # 同一条 <li> 被两种锚点各命中一次：``id`` 那版带的 courseid 更可靠。
                if cid:
                    for pos, (s, _e, old) in enumerate(anchors):
                        if s == start and not old:
                            anchors[pos] = (s, end, cid)
                            break
                continue
            seen_start.add(start)
            anchors.append((start, end, cid))
        anchors.sort(key=lambda item: item[0])
        if anchors and all(not cid for _s, _e, cid in anchors):
            self.log.debug("课程条目没有 id='c_…'，改用 class 锚点切分")

        courses: list[Course] = []
        seen: set[tuple[str, str]] = set()

        for index, (_start, content_start, anchor_id) in enumerate(anchors):
            # 一门课的正文 = 本锚点之后到下一个锚点之前。按位置切，嵌套多深都行。
            end = anchors[index + 1][0] if index + 1 < len(anchors) else len(body)
            block = body[content_start:end]

            course_id = anchor_id
            if not course_id:
                found = RE_COURSE_ID.search(block)
                course_id = found.group(1) if found else ""
            if not course_id:
                continue

            clz = RE_CLAZZ_ID.search(block)
            cpi = RE_CPI.search(block)

            class_id = clz.group(1) if clz else ""
            if (course_id, class_id) in seen:
                continue
            seen.add((course_id, class_id))

            # 课名。真实列表页用 ``<span class="course-name" title="…">``；其他版本
            # 把课名放在链接的 ``title`` 或正文里，所以保留一串兜底——但顺序上
            # 一定要先试 ``course-name``，否则会先撞上侧栏那种无意义的标题。
            title = ""
            for extract in (
                RE_COURSE_NAME_TITLE.search,
                RE_COURSE_NAME_BLOCK.search,
                RE_LINK_TITLE.search,
                RE_H3.search,
                RE_LINK_TEXT.search,
            ):
                found = extract(block)
                if found and found.group(1).strip():
                    title = found.group(1)
                    break

            # 教师。真实页是 ``<p class="line2 color3" title="姓名">``，页面里没有
            # "教师"字样；旧版页面则写成 ``讲师：姓名``——两种都要认。
            teacher = ""
            for extract in (
                RE_COURSE_TEACHER_TITLE.search,
                RE_COURSE_TEACHER_BLOCK.search,
                RE_TEACHER_PREFIX.search,
            ):
                found = extract(block)
                if found and found.group(1).strip():
                    teacher = found.group(1)
                    break

            percent_match = RE_PERCENT.search(block)
            percent = self._to_percent(percent_match.group(1)) if percent_match else 0.0
            ended = ("课程已结束" in block) or ("已结课" in block)

            courses.append(
                Course(
                    id=course_id,
                    name=_clean_name(title) or f"课程 {course_id}",
                    platform=self.meta.id,
                    teacher=_clean_name(teacher),
                    url=EP_COURSE_PAGE.format(
                        courseid=course_id,
                        clazzid=class_id,
                        cpi=cpi.group(1) if cpi else "",
                        ts=0,
                    ).split("&t=")[0],
                    progress=[Progress("课程进度", round(percent * 100), 100)] if percent else [],
                    extra={
                        "class_id": class_id,
                        "cpi": cpi.group(1) if cpi else "",
                        "platform_name": self.meta.name,
                        **({"ended": True} if ended else {}),
                    },
                )
            )

        self.log.debug(f"课程列表按 HTML 解析，{len(courses)} 条")
        return courses

    @staticmethod
    def _to_percent(value: Any) -> float:
        """把各种写法的进度统一成 0~1。"""
        try:
            number = float(str(value).replace("%", "").strip())
        except (TypeError, ValueError):
            return 0.0
        if number > 0.999 and number <= 100:
            number /= 100.0
        return min(max(number, 0.0), 1.0)

    # ------------------------------------------------------------------ #
    # 课程进度（任务点）
    # ------------------------------------------------------------------ #

    def _fill_progress(self, courses: list[Course]) -> None:
        """逐门课读课程页，取「已完成任务点 X/Y」当进度。

        这是唯一可靠的进度来源：课程列表页只给课程名与班级，没有百分比。
        每门课一次 GET，22 门课约 10 秒，所以设了上限 ``options.max_progress``；
        ``http.fetch_workers > 1`` 时这些 GET 并发发出（结果仍按课程原序回填，
        平台卡顺序不会乱）。
        """
        cap = int(self.account.options.get("max_progress", 60))
        selected = list(courses)[:cap]
        infos = self.map_concurrent(self._course_page_info, selected)
        filled = 0
        for course, info in zip(selected, infos, strict=False):
            if info is None:
                continue
            total, done = info["total"], info["done"]
            if total > 0:
                course.progress = [
                    Progress(label="任务点", done=min(done, total), total=total)
                ]
                filled += 1
            course.extra["task_points_total"] = total
            course.extra["task_points_pending"] = info["pending"]
            course.extra["chapter_count"] = len(info["nodes"])
            chapters = [
                {
                    "name": node.get("name", ""),
                    "unit": node.get("unit", ""),
                    "sbar": node.get("sbar", ""),
                    "depth": node.get("depth", 0),
                    "pending": node["pending"],
                }
                for node in info["nodes"]
                # 只留「还差任务点」的章节：完成的和没挂任务点的章节对用户没用，
                # 却会把 payload 撑大一倍（一门课动辄上百个节点）。
                if node.get("pending") and node.get("name", "") and node.get("available", True)
            ][:300]
            if chapters:
                course.extra["chapters"] = chapters
        self.log.debug(f"  进度：{filled}/{len(selected)} 门课读到任务点数据")

    def _course_page_url(self, course: Course) -> str:
        return EP_COURSE_PAGE.format(
            courseid=course.id,
            clazzid=course.extra.get("class_id", ""),
            cpi=course.extra.get("cpi", ""),
            ts="",
        ).replace("&t=", "&t=&")

    def _course_page_info(self, course: Course) -> dict[str, Any] | None:
        """读一门课的课程页并解析；失败返回 None（登录失效则抛出）。"""
        url = self._course_page_url(course)
        try:
            html = self._client().get_text(url, note=f"{course.name} 课程页")
        except (HttpError, ProviderError) as exc:
            self.log.debug(f"  {course.name}: 课程页读取失败 {exc}")
            return None
        if not html:
            return None
        if "passport2.chaoxing.com" in html[:4000] or "用户登录" in html[:4000]:
            raise AuthError(
                "读取课程进度时被重定向到登录页，Cookie 可能已过期",
                hint="重新登录后复制整行 Cookie 覆盖配置。",
            )
        return self._parse_course_page(html)

    def _parse_course_page(self, html: str) -> dict[str, Any]:
        """从课程页解析总任务点进度与章节节点。

        结构（2026-10 实测）::

            <h2 class="xs_head_name">… 已完成任务点: <span>0</span>/77 …
            <div class="chapter_item" id="cur1236661559"
                 onclick="toOld('266688496','1236661559','153613588',0)"
                 title="统计学的性质与分类">
              <span class="catalog_sbar">1.1</span>
              <input type="hidden" value="1" class="knowledgeJobCount"/>
              <span class="catalog_points_yi">1</span><span class="bntHoverTips">1个待完成任务点</span>
        """
        head = RE_HEAD_TASK.search(html)
        info: dict[str, Any] = {
            "done": int(head.group(1)) if head else 0,
            "total": int(head.group(2)) if head else 0,
            "pending": 0,
            "nodes": [],
            "units": [],
        }

        # 新版课程页有完整的 ``fanyaChapterWhite`` 章节树，能一次拿到「第几章 →
        # 第几节 → 还差几个任务点」。旧版页面没有这层容器，退回下面的正则扫描。
        units = self._parse_chapter_tree(html)
        if units:
            info["units"] = units
            for unit in units:
                for chapter in unit["chapters"]:
                    info["nodes"].append(chapter)
                    info["pending"] += chapter["pending"]
            return info

        opens = list(RE_CHAPTER_ITEM_OPEN.finditer(html))
        for index, match in enumerate(opens):
            attrs = match.group(1)
            end = opens[index + 1].start() if index + 1 < len(opens) else len(html)
            body = html[match.end():end]

            kid = ""
            id_match = RE_ITEM_ID.search(attrs) or RE_ITEM_TOOLD.search(attrs)
            if id_match:
                kid = id_match.group(1)
            if not kid:                      # 一级节点（「第1章 …」）只是分组标题
                continue

            sbar_match = RE_ITEM_SBAR.search(body)
            sbar = _clean_name(sbar_match.group(1)) if sbar_match else ""
            title = dict(RE_ATTR.findall(attrs)).get("title", "")
            name = _clean_name(title) or sbar

            pending_match = RE_ITEM_PENDING.search(body)
            pending = int(pending_match.group(1)) if pending_match else 0
            jobs = 0
            jobs_match = RE_ITEM_JOBS.search(body)
            if jobs_match:
                value = dict(RE_ATTR.findall(jobs_match.group(0))).get("value", "")
                jobs = int(value) if value.isdigit() else 0

            info["pending"] += pending
            info["nodes"].append(
                {
                    "id": kid,
                    "name": name,
                    "sbar": sbar,
                    "pending": pending,
                    "jobs": jobs,
                }
            )
        return info

    def _parse_chapter_tree(self, html: str) -> list[dict[str, Any]]:
        """把 ``div.fanyaChapterWhite`` 解析成「章 → 节」两层结构。

        真实结构（2026-10 实测，可用 ``studydash probe chaoxing`` 留档对照）::

            <div class="fanyaChapterWhite">
              <div class="chapter_body">
                <div class="chapter_td">
                  <div class="chapter_unit">
                    <div class="chapter_item">            <!-- 分组标题，没有 onclick -->
                      <div class="catalog_name"><a class="clicktitle">第1章 统计学的产生与发展</a>
                    </div>
                    <div class="catalog_level"><ul>
                      <li>
                        <div class="chapter_item" id="cur1236661559"
                             onclick="toOld('cid','1236661559','clz',0)">
                          <div class="catalog_title">
                            <div class="catalog_name">
                              <a class="clicktitle">统计学的性质与分类</a>
                              <span class="catalog_sbar">1.1</span>
                            </div>
                            <div class="catalog_task">
                              <input class="knowledgeJobCount" value="1">  <!-- 剩余任务点 -->
                              <span class="catalog_points_yi">1</span>
                            </div>
                          </div>
                        </div>
                        <ul><li>…子节点（depth=1）…</li></ul>
                      </li>
                    </ul></div>
                  </div>
                </div>
              </div>
            </div>

        为什么用 :mod:`studydash.htmlx` 而不是正则：章节是 ``li`` 套 ``li`` 的树，
        任何 ``<li>.*?</li>`` 写法都会在第一个子节点处截断（和课程列表页踩过的
        坑一样），拿不到层级也算不准子节点的任务点。
        """
        doc = _parse_html(html)
        white = doc.find("div", cls="fanyaChapterWhite")
        if white is None:
            return []

        units: list[dict[str, Any]] = []
        for unit in white.findall("div", cls="chapter_unit"):
            head = next(
                (child for child in unit.children if child.has_class("chapter_item")),
                None,
            )
            unit_name = _chapter_name(head) if head is not None else ""
            chapters: list[dict[str, Any]] = []
            for item_li in unit.findall("li"):
                item = item_li.find("div", cls="chapter_item")
                if item is None:
                    continue
                name = _chapter_name(item)
                if not name:                 # 空节点（占位/广告位）不占位置
                    continue
                kid = _chapter_knowledge_id(item)
                pending, jobs = _chapter_points(item)
                chapters.append(
                    {
                        "id": kid,
                        "name": name,
                        "sbar": _chapter_sbar(item),
                        "unit": unit_name,
                        "depth": sum(1 for a in item_li.ancestors() if a.tag == "li"),
                        "pending": pending,
                        "jobs": jobs,
                        # 没有 knowledgeid 的节点点了也打不开（平台上的锁图标）
                        "available": bool(kid),
                    }
                )
            if unit_name or chapters:
                units.append({"name": unit_name, "chapters": chapters})
        return units

    # ------------------------------------------------------------------ #
    # 作业 / 待办
    # ------------------------------------------------------------------ #

    def _fill_works(self, courses: list[Course]) -> None:
        """读作业列表并挂到对应课程上。

        列表页一次 GET 返回全账号的作业（2026-10 实测 21 条 / 9 门课），
        所以这里不是「每门课一次请求」。列表本身只写「剩余 X 小时」，
        未提交项的**绝对截止时间**要到详情页拿；已提交/已完成的项不需要
        截止时间（``classify_all`` 会按状态直接归到 ``done``），因此只对
        还没交的项发详情请求，用 ``max_work_details`` 封顶。
        """
        html = self.http.get_text(EP_WORK_LIST, note="作业列表")
        if not html:
            self.log.warn(
                "作业列表没有返回内容，本次待办会是空的（不代表没有作业）。"
                "稍后重试；若持续失败，跑 `studydash probe chaoxing` 留档排查。"
            )
            return

        items = self._parse_work_list(html)
        if not items:
            # 真的没有作业，和「页面结构变了」在这里长得一样。用结构特征区分：
            # 列表页必然有 goTask 点击绑定或「作业列表」标题。
            if "goTask" not in html and "作业列表" not in html:
                self.log.warn(
                    "作业列表页结构无法识别（可能是平台改版），本次待办为空。"
                    "跑 `studydash probe chaoxing` 取原始响应后修 providers/chaoxing.py。"
                )
            return

        by_id = {course.id: course for course in courses}
        cap = int(self.account.options.get("max_work_details", 60))

        # 先决定「哪些项要读详情」，再并发去读，最后按原顺序串行挂到课程上。
        # 拆成三步是因为 ``course.assignments.append`` 是唯一跨项共享的写点：
        # 并发里直接 append 会串位，而作业本该按列表页顺序排在卡片上。
        pending: list[tuple[dict[str, Any], Course, str, bool]] = []
        for item in items:
            course = by_id.get(item["course_id"])
            if course is None:
                # 课程列表里没有这门课（课程解析漏了/选了别的学期）。不造假课程，
                # 但留一条 debug，免得以后排查时以为作业凭空消失。
                self.log.debug(
                    f"  作业 {item['title']!r} 的课程 {item['course_id']}"
                    f"（{item['course_display'] or '显示名未知'}）不在课程列表里，跳过"
                )
                continue
            status, finished = _WORK_STATUS_MAP.get(item["status"], ("unknown", False))
            pending.append((item, course, status, finished))

        needing = [row for row in pending if not row[3]][: max(0, cap)]
        detail_by_id: dict[str, dict[str, Any]] = {}
        if needing:
            fetched = self.map_concurrent(
                lambda row: self._work_detail(row[0]["url"]), needing
            )
            for row, detail in zip(needing, fetched, strict=False):
                if detail is not None:
                    detail_by_id[row[0]["id"]] = detail
        details = len(detail_by_id)
        attached = 0

        for item, course, status, finished in pending:
            due: datetime | None = None
            score: float | None = None
            answer_url = item["url"]

            if not finished:
                if item["id"] in detail_by_id:
                    detail = detail_by_id[item["id"]]
                    due = detail["due"]
                    score = detail["score"]
                    answer_url = detail.get("answer_url") or item["url"]
                else:
                    answer_url = item["url"]
                if due is not None:
                    # 详情页的截止时间没写年份（``11-30 10:04``）。用列表里的
                    # 「剩余 X 小时」或「已过期」状态对齐年份，避免跨年算反。
                    due = _align_deadline_year(
                        due,
                        item["remaining_hours"],
                        expired=(item["status"] == "已过期"),
                    )
                elif item["remaining_hours"] is not None:
                    due = now() + timedelta(hours=item["remaining_hours"])
            else:
                answer_url = item["url"]

            if score is not None and status == "submitted":
                status = "graded"

            # 「待批阅」和「已完成」都算 done，但前者还没出分，值得在卡片上
            # 留一句——否则用户看到「已完成」会以为已经批完了。
            detail = item["status"] if item["status"] in {"待批阅", "已批阅"} else ""

            course.assignments.append(
                Assignment(
                    id=item["id"],
                    title=item["title"],
                    platform=self.meta.id,
                    course_id=course.id,
                    course=course.name,
                    kind="homework",
                    status=status,
                    due=due,
                    score=score,
                    url=answer_url,
                    detail=detail,
                    platform_name=self.meta.name,
                )
            )
            attached += 1

        self.log.debug(
            f"  作业：列表 {len(items)} 条，挂到 {attached} 门课的明细上"
            f"（读了 {details} 个详情页）"
        )

    def _parse_work_list(self, html: str) -> list[dict[str, Any]]:
        """解析手机版作业列表，返回普通 dict（方便单测，不直接造 Assignment）。

        按 ``<li onclick="goTask(this)">`` 的开口锚点切块，和课程列表同一套思路：
        不拿 ``</li>`` 当右边界，避免被内层结构截断。
        """
        opens = list(RE_WORK_ITEM.finditer(html))
        items: list[dict[str, Any]] = []

        for index, match in enumerate(opens):
            attrs = match.group(0)
            end = opens[index + 1].start() if index + 1 < len(opens) else len(html)
            block = html[match.end():end]

            data_match = RE_WORK_DATA.search(attrs)
            url = _unescape(data_match.group(1)) if data_match else ""
            if url.startswith("//"):
                url = "https:" + url
            course_id = _query_value(url, "courseId")
            taskref = _query_value(url, "taskrefId")

            title_match = RE_WORK_TITLE.search(block)
            title = _clean_name(title_match.group(1)) if title_match else ""
            if not title:
                continue

            status = ""
            status_match = RE_WORK_STATUS.search(block)
            if status_match:
                status = _strip_tags(status_match.group(1))
            if not status:
                status_match = RE_WORK_STATUS_TEXT.search(block)
                if status_match:
                    status = status_match.group(1)
            status = status.strip()

            display_match = RE_WORK_COURSE_DISPLAY.search(block)
            course_display = _clean_name(display_match.group(1)) if display_match else ""
            course_display = course_display.rstrip("…. ")

            items.append(
                {
                    "id": taskref or url,
                    "title": title,
                    "course_id": course_id,
                    "course_display": course_display,
                    "status": status,
                    "url": url,
                    "remaining_hours": _remaining_hours(block),
                }
            )
        return items

    def _work_detail(self, url: str) -> dict[str, Any]:
        """读一条作业的详情页，取绝对截止时间、分数，以及**真正能答题的地址**。

        列表页给的 ``url`` 是手机版中转页 ``android/mtaskmsgspecial?...``：它只有
        标题/时间/「继续答题」按钮，点按钮走的是页内 ``jump()`` 拼出来的
        ``work/phone/doHomeWork?...&workAnswerId=...&cpi=...&enc=...``。直接给用户
        中转页，用户点开看到的就是那个只有按钮的空壳（本 bug 的现象），所以这里
        顺手把中转页解析一遍，把 ``doHomeWork`` 地址算出来放进 ``answer_url``。

        失败就当没读到任何东西，``answer_url`` 回退成原 ``url``。
        """
        empty = {"due": None, "score": None, "answer_url": url}
        if not url:
            return empty
        # ``get_text`` 已经把 HttpError 吞成空串并写进日志，这里只判断有没有内容。
        html = self._client().get_text(url, note="作业详情")
        if not html:
            return empty
        detail = self._parse_work_detail(html)
        detail["answer_url"] = self._answer_url(html) or url
        return detail

    @staticmethod
    def _answer_url(html: str) -> str:
        """从中转页 HTML 里算出真正的答题页地址（``work/phone/doHomeWork``）。

        依赖中转页内联的 ``function jump(){ var url = location.origin + _CP_ +
        '/work/phone/doHomeWork?...'; ... }``。``_CP_`` 的值在页头
        ``<script>_CP_ = "/mooc-ans";</script>`` 里。拿不到就返回空串，由调用方回退。
        """
        match = RE_WORK_ANSWER_PATH.search(html)
        if not match:
            return ""
        path = match.group(1)  # 形如 /work/phone/doHomeWork?courseId=...&enc=...
        host = "https://mooc1.chaoxing.com"
        prefix_match = RE_CP_CONST.search(html)
        prefix = prefix_match.group(1) if prefix_match else "/mooc-ans"
        return host + prefix + path

    @staticmethod
    def _parse_work_detail(html: str) -> dict[str, Any]:
        """从详情页解析截止时间与分数。

        结构（2026-10 实测）::

            <h4 aria-hidden="true">截止时间：11-30 10:04</h4>
            <span aria-label="截止时间11月30日10时04分46秒"></span>
            ...
            <p class="Number"> 100 <span>分</span> </p>

        ``截止时间`` 不带年份，年份由 :func:`_align_deadline_year` 结合列表里的
        剩余时间补齐；这里只做纯解析，方便单测。
        """
        due: datetime | None = None
        due_match = RE_WORK_DUE_TEXT.search(html)
        if due_match:
            due = parse_dt(due_match.group(1))
        if due is None:
            aria = RE_WORK_DUE_ARIA.search(html)
            if aria:
                month, day, hour, minute = (int(g) for g in aria.groups()[:4])
                due = parse_dt(f"{month}-{day} {hour:02d}:{minute:02d}")

        score: float | None = None
        score_match = RE_WORK_SCORE.search(html)
        if score_match:
            try:
                score = float(score_match.group(1))
            except ValueError:
                score = None

        return {"due": due, "score": score}

    # ------------------------------------------------------------------ #
    # 章节任务点（实验性）
    # ------------------------------------------------------------------ #

    def _enrich_with_chapters(self, courses: list[Course]) -> None:
        """给每门课挂上章节任务点（实验性）。

        两层并发：课程之间、同一课程的章节之间都各自独立（每章一次 GET，
        互不依赖）。所有请求先并发跑完、拿到 ``Assignment`` 列表，再回到
        当前线程按课程/章节原序 append——``course.assignments`` 是唯一的
        跨线程共享写点，边跑边 append 会串位。
        """
        cap = int(self.account.options.get("max_chapters", 40))
        failed = 0
        chapters_of: dict[str, list[tuple[str, str]]] = {}
        for course in courses:
            try:
                chapters_of[course.id] = self._chapters_of(course)[:cap]
            except (HttpError, ProviderError) as exc:
                failed += 1
                self.log.debug(f"  {course.name}: 章节读取失败 {exc}")
        if failed and failed == len(courses):
            self.log.warn(
                "章节任务点全部读取失败——该功能可能已被平台改版。"
                "跑 `studydash probe chaoxing` 取原始响应后再修 providers/chaoxing.py。"
            )
            return

        tasks: list[tuple[Course, str, str]] = [
            (course, knowledge_id, chapter_name)
            for course in courses
            for knowledge_id, chapter_name in chapters_of.get(course.id, [])
        ]
        if not tasks:
            return

        def fetch_one(task: tuple[Course, str, str]) -> list[Assignment] | None:
            course, knowledge_id, chapter_name = task
            try:
                return self._fetch_cards(course, knowledge_id, chapter_name)
            except (HttpError, ValueError) as exc:
                self.log.debug(f"  {course.name}/{chapter_name}: 任务点解析失败 {exc}")
                return None

        for (course, _kid, _cname), cards in zip(
            tasks, self.map_concurrent(fetch_one, tasks), strict=False
        ):
            if cards:
                course.assignments.extend(cards)

    def _chapters_of(self, course: Course, *, only_pending: bool = False) -> list[tuple[str, str]]:
        """章节列表走课程页解析。

        自动排除未解锁（无 ``knowledgeid``）的空节点；``only_pending=True`` 且页面
        确实给出了任务点计数时，直接跳过 ``pending == 0`` 的已完成章节，省去大量无用翻页。
        """
        info = self._course_page_info(course)
        if info is None:
            return []
        has_counts = bool(info.get("total") or info.get("pending"))
        out: list[tuple[str, str]] = []
        seen: set[str] = set()
        for node in info.get("nodes") or []:
            kid = str(node.get("id") or "").strip()
            if not kid or not node.get("available", True) or kid in seen:
                continue
            if only_pending and has_counts and int(node.get("pending") or 0) <= 0:
                continue
            seen.add(kid)
            out.append((kid, str(node.get("name") or "")))
        return out

    def _attach_cards(self, course: Course, knowledge_id: str, chapter_name: str) -> None:
        course.assignments.extend(self._fetch_cards(course, knowledge_id, chapter_name))

    def _fetch_cards(
        self, course: Course, knowledge_id: str, chapter_name: str
    ) -> list[Assignment]:
        url = EP_KNOWLEDGE_CARDS.format(
            clazzid=course.extra.get("class_id", ""),
            courseid=course.id,
            knowledgeid=knowledge_id,
            cpi=course.extra.get("cpi", ""),
            ts="",
        ).replace("&v=", "&v=&")
        html = self._client().get_text(url, note=f"{course.name}/{chapter_name} 任务点")
        if not html:
            return []

        raw_json = extract_marg(html)
        if not raw_json:
            raise ValueError("响应里没有 mArg JSON")
        try:
            data = json.loads(raw_json)
        except ValueError as exc:
            raise ValueError(f"mArg 不是合法 JSON: {exc}") from exc

        cards: list[Assignment] = []
        for node in _walk_cards(data):
            prop = node.get("property") if isinstance(node.get("property"), dict) else {}
            kind = _kind_of(prop.get("module"), node.get("type"))
            job_id = str(node.get("jobid") or node.get("jobId") or "").strip()
            if not job_id:
                continue
            passed = bool(node.get("isPassed")) or ("job" in node and not node.get("job"))
            name = str(prop.get("name") or node.get("name") or chapter_name).strip()
            due = parse_dt(prop.get("endTime") or node.get("endTime") or node.get("dueDate"))
            cards.append(
                Assignment(
                    id=job_id,
                    title=f"{chapter_name} · {name}" if name != chapter_name else chapter_name,
                    platform=self.meta.id,
                    course_id=course.id,
                    course=course.name,
                    kind=kind,
                    status="submitted" if passed else "pending",
                    due=due,
                    detail=chapter_name,
                    platform_name=self.meta.name,
                )
            )
        return cards


# --------------------------------------------------------------------------- #
# 工具
# --------------------------------------------------------------------------- #

def _query_value(url: str, key: str) -> str:
    """从 URL 里取一个查询参数（只处理作业列表用到的简单场景）。"""
    match = re.search(rf"[?&]{re.escape(key)}=([^&#]*)", url or "")
    return _unescape(match.group(1)) if match else ""


def _remaining_hours(text: str) -> float | None:
    """把「剩余995小时51分钟」换成小时数。解析不到返回 ``None``。"""
    match = RE_WORK_REMAIN_D.search(text)
    if match:
        days = int(match.group(1))
        hours = int(match.group(2) or 0)
        return days * 24 + hours
    match = RE_WORK_REMAIN_HM.search(text)
    if match:
        return int(match.group(1)) + int(match.group(2)) / 60.0
    match = RE_WORK_REMAIN_M.search(text)
    if match:
        return int(match.group(1)) / 60.0
    return None


def _align_deadline_year(
    due: datetime | None,
    remaining_hours: float | None,
    *,
    expired: bool = False,
) -> datetime | None:
    """给「月-日 时:分」形式的截止时间补年份。

    * 若列表已标明 ``expired=True``（「已过期」，无剩余时间），而按当年补出的时间却落在
      未来（典型：1 月初看去年 12 月逾期的作业），回拨 1 年。
    * 若列表给出正的 ``remaining_hours``（尚未截止），候选年份不得早于当前时刻超过 24 小时，
      再在合法候选里挑离 ``now + 剩余`` 最近的那一年。
    """
    if due is None:
        return None
    ref = now()
    if expired and remaining_hours is None:
        if due > ref + timedelta(hours=1):
            with_prev = due.year - 1
            try:
                return due.replace(year=with_prev)
            except ValueError:
                return due
        return due
    if remaining_hours is None:
        return due
    target = ref + timedelta(hours=remaining_hours)
    candidates: list[datetime] = []
    for delta in (-1, 0, 1):
        try:
            candidates.append(due.replace(year=due.year + delta))
        except ValueError:                      # 2 月 29 日落到平年
            continue
    if not candidates:
        return due
    if remaining_hours > 0:
        future_valid = [c for c in candidates if c >= ref - timedelta(hours=24)]
        if future_valid:
            candidates = future_valid
    return min(candidates, key=lambda c: abs((c - target).total_seconds()))


def _walk_cards(data: Any):
    """从 knowledge/cards 的 mArg JSON 里按原顺序取出所有任务点对象（去重且不钻进 property 副本）。

    真实 mArg 顶层有 ``attachments`` 列表（携带 ``isPassed`` / ``jtoken`` / ``enc`` / ``job``），
    而每个 attachment 的 ``property`` 子字典和 ``cards[].data[]`` 里又各有一份只含 ``jobid`` 的
    残缺副本。优先直接读顶层 ``attachments``；没有 ``attachments`` 时做前序遍历，且一旦命中
    任务点自身就不再递归它的 ``property``，避免同一任务点翻倍重复或吐出缺 ``jtoken`` 的残缺节点。
    """
    if isinstance(data, dict) and isinstance(data.get("attachments"), list):
        seen_keys: set[tuple[str, str]] = set()
        for item in data["attachments"]:
            if not isinstance(item, dict):
                continue
            jid = str(item.get("jobid") or item.get("jobId") or "").strip()
            if not jid:
                continue
            key = (jid, str(item.get("objectId") or ""))
            if key in seen_keys:
                continue
            seen_keys.add(key)
            yield item
        return

    stack: list[Any] = [data]
    seen_ids: set[int] = set()
    seen_jobs: set[tuple[str, str]] = set()
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            if id(node) in seen_ids:
                continue
            seen_ids.add(id(node))
            jid = str(node.get("jobid") or node.get("jobId") or "").strip()
            if jid:
                key = (jid, str(node.get("objectId") or ""))
                if key not in seen_jobs:
                    seen_jobs.add(key)
                    yield node
                # 不再递归进当前任务点的 property 等子对象，防止内层同名 jobid 再吐一次
                continue
            children = list(node.values())
            stack.extend(reversed(children))
        elif isinstance(node, list):
            stack.extend(reversed(node))
