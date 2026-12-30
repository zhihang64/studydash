"""章节测验自动答题（把上游 A 能力搬进 studydash）。

流程（照抄 ``Samueli924/chaoxing`` 实测过的协议，参数一字不改）：

1. 从知识卡页里挑 ``type == "workid"`` 的任务点（这类就是章节测验）；
2. ``GET https://mooc1.chaoxing.com/mooc-ans/api/work`` 取整页题目；
3. 解析题面——学习通把题干和选项用换形字体加密，:mod:`studydash.cxfont`
   按字形指纹还原；
4. 逐题查题库（:mod:`studydash.tiku`），把答案文本换成平台要的形态
   （单选/多选给字母、判断给 ``true``/``false``、填空给原文）；
5. 覆盖率到阈值才提交：``POST …/work/addStudentWorkNew``。

两条硬规矩，和写回模块一致：

* **默认演练**。``apply=False`` 时一个请求都不往提交接口发，只把「哪门课哪道
  测验、几道题、题库覆盖几道」摆出来。
* **不谎报**。``status`` 为假就记失败；覆盖率不够就不提交（平台会记一次低分
  作答，比不提交更糟），原因写清楚。
"""

from __future__ import annotations

import difflib
import json
import re
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from . import cxfont
from .htmlx import Node, parse
from .http import HttpClient, HttpError
from .model import Course
from .providers.base import HttpSettings, ProviderError
from .providers.chaoxing import ChaoxingProvider, extract_marg
from .writeback import (
    _assert_prefix,
    _walk_cards,
)

__all__ = [
    "EP_SUBMIT",
    "EP_WORK",
    "Question",
    "QuizError",
    "QuizPage",
    "QuizRunner",
    "QuizTarget",
    "answer_to_field",
    "parse_page",
]

#: 取题目（整页 HTML，题面在里面）
EP_WORK = "https://mooc1.chaoxing.com/mooc-ans/api/work"

#: 交卷 / 保存答案
EP_SUBMIT = "https://mooc1.chaoxing.com/mooc-ans/work/addStudentWorkNew"

#: 章节测验的题型代码 -> 名字（平台就这么编的号）
TYPE_NAMES = {
    "0": "single",
    "1": "multiple",
    "2": "completion",
    "3": "judgement",
    "4": "shortanswer",
}

_TYPE_LABEL = {
    "single": "单选",
    "multiple": "多选",
    "completion": "填空",
    "judgement": "判断",
    "shortanswer": "简答",
    "unknown": "未知",
}

#: 判断题的两套说法（题库回什么都认）
JUDGE_TRUE = frozenset({"true", "t", "1", "对", "正确", "√", "是", "yes", "y", "a"})
JUDGE_FALSE = frozenset({"false", "f", "0", "错", "错误", "×", "否", "no", "n", "不对", "不正确", "b"})

_LETTERS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"

#: 多选答案里用来切分的分隔符
_SPLIT = re.compile(r"[\n、,，;；|/]+")

#: 题干开头常见的题号、题型括号、分值括号（如「1【单选题】（5.0分）」）
_RE_TITLE_INDEX = re.compile(r"^\s*\d+\s*[.、．)）]?\s*(?=[【\[（(])|^\s*\d+\s*[.、．)）]\s*")
_RE_TITLE_KIND = re.compile(
    r"^\s*[【\[（(]\s*(?:单选题|多选题|判断题|填空题|简答题|论述题|名词解释|完形填空|阅读理解|单选|多选|判断|填空|简答)\s*[】\]）)]\s*"
)
_RE_TITLE_SCORE = re.compile(r"^\s*[（(]\s*\d+(?:\.\d+)?\s*分\s*[）)]\s*")
_READONLY_MARKERS = ("我的答案", "正确答案", "待批阅", "已批阅", "重做", "得分")

#: 交卷时带的头（平台会看 X-Requested-With 与 Origin）
_SUBMIT_HEADERS = {
    "X-Requested-With": "XMLHttpRequest",
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
    "Origin": "https://mooc1.chaoxing.com",
    "Sec-Fetch-Site": "same-origin",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Dest": "empty",
}

_WORK_HEADERS = {"X-Requested-With": "XMLHttpRequest", "Accept": "*/*"}


class QuizError(Exception):
    """测验用不了（页面没题目、题库没配、平台回的不是 JSON）。"""


@dataclass(slots=True)
class Question:
    """一道题。"""

    #: 平台给的题号，答案字段名就是 ``answer{id}``
    id: str
    #: 题型代码（"0" 单选 / "1" 多选 / "2" 填空 / "3" 判断 / "4" 简答）
    type_code: str
    #: 题干（已解字体加密）
    title: str = ""
    #: 选项，形如 ``[("A", "计算机"), ("B", "统计学")]``
    options: list[tuple[str, str]] = field(default_factory=list)

    @property
    def type_name(self) -> str:
        return TYPE_NAMES.get(self.type_code, "unknown")

    @property
    def type_label(self) -> str:
        return _TYPE_LABEL[self.type_name]

    @property
    def options_text(self) -> str:
        return "\n".join(f"{letter}. {text}" for letter, text in self.options)


@dataclass(slots=True)
class QuizPage:
    """一页测验：表单里的隐藏字段 + 题目列表。"""

    fields: dict[str, str] = field(default_factory=dict)
    questions: list[Question] = field(default_factory=list)

    def submit_data(self, answers: dict[str, str], *, save_only: bool) -> dict[str, str]:
        """拼提交表单。``save_only`` 时 ``pyFlag="1"``（只存不交）。"""
        data = dict(self.fields)
        for question in self.questions:
            val = answers.get(question.id, "")
            data[f"answer{question.id}"] = val
            data[f"answertype{question.id}"] = question.type_code
            if question.type_code == "2":
                size_raw = data.get(f"tiankongsize{question.id}", "")
                try:
                    blanks = int(size_raw)
                except (TypeError, ValueError):
                    blanks = 0
                if blanks >= 1:
                    parts = (
                        [p.strip() for p in _SPLIT.split(val) if p.strip()]
                        if blanks > 1
                        else ([val.strip()] if val.strip() else [])
                    )
                    for idx in range(1, blanks + 1):
                        data[f"answerEditor{question.id}{idx}"] = (
                            parts[idx - 1] if idx - 1 < len(parts) else ""
                        )
        data["answerwqbid"] = ",".join(q.id for q in self.questions) + ","
        data["pyFlag"] = "1" if save_only else ""
        return data


@dataclass(slots=True)
class QuizTarget:
    """一个待做的章节测验。"""

    course_id: str
    course_name: str
    clazz_id: str
    cpi: str
    knowledge_id: str
    ktoken: str
    jobid: str
    enc: str
    chapter: str = ""
    title: str = ""

    @property
    def label(self) -> str:
        name = self.title or self.jobid
        return f"{self.course_name} / {self.chapter} / {name}" if self.chapter else f"{self.course_name} / {name}"

    @property
    def work_id(self) -> str:
        return self.jobid.replace("work-", "")


# --------------------------------------------------------------------------- #
# 解析
# --------------------------------------------------------------------------- #

def _clean_text(node: Node | None) -> str:
    if node is None:
        return ""
    return re.sub(r"[\r\t\n]+", "", node.all_text).strip()


def _clean_question_title(text: str) -> str:
    """剥掉题干开头的题号、题型与分值标签（例如 ``1【单选题】（5.0分）``），保留纯净题面。"""
    cleaned = (text or "").strip()
    for _ in range(4):
        before = cleaned
        cleaned = _RE_TITLE_INDEX.sub("", cleaned)
        cleaned = _RE_TITLE_KIND.sub("", cleaned)
        cleaned = _RE_TITLE_SCORE.sub("", cleaned)
        if cleaned == before:
            break
    return cleaned.strip() or (text or "").strip()


def _options_of(
    question_div: Node,
    decode: Callable[[str], str],
) -> list[tuple[str, str]]:
    ul = question_div.find("ul")
    if ul is None:
        return []
    out: list[tuple[str, str]] = []
    for index, li in enumerate(ul.findall("li")):
        letter = _LETTERS[index] if index < len(_LETTERS) else str(index + 1)
        # 平台把选项文字塞在 aria-label 里，回退到整段文本
        raw = str(li.attrs.get("aria-label") or "").strip() or _clean_text(li)
        text = decode(raw)
        # 有的课程 aria-label 是「A 太湖石」（字母+空格），有的是「A、太湖石」
        text = re.sub(r"^[A-Z][\s、.．:：]{1,3}\s*", "", text).strip()
        if text.endswith("选择"):
            text = text[:-2].strip()
        out.append((letter, text))
    return out


def _pick_quiz_form(root: Node) -> Node:
    """挑出真正的交卷表单（排除 ``questionErrorForm*`` 题目纠错小表单）。"""
    forms = root.findall("form")
    for form in forms:
        fid = str(form.attrs.get("id") or "").lower()
        action = str(form.attrs.get("action") or "").lower()
        if fid == "form1" or "addstudentwork" in action:
            return form
    for form in forms:
        fid = str(form.attrs.get("id") or "").lower()
        action = str(form.attrs.get("action") or "").lower()
        if "questionerror" in fid or "questionerror" in action:
            continue
        return form
    return root


def _is_readonly_result_page(html: str, page: QuizPage) -> bool:
    """判定拉回来的测验页是否为已交卷的只读结果页。

    2026 版超星只读结果页依然保留 ``div.singleQuesId``，但移除了交卷 ``form1``（只剩
    ``questionErrorForm``）且带有 ``newAnswerBx`` / ``我的答案``。不能只看 ``not page.questions``。
    """
    has_submit_fields = bool(
        page.fields.get("workRelationId")
        or page.fields.get("enc_work")
        or page.fields.get("workId")
    )
    if has_submit_fields:
        return False
    if 'class="newAnswerBx"' in html or 'class="myAnswerBx"' in html:
        return True
    return any(marker in html for marker in _READONLY_MARKERS)


def parse_page(html: str) -> QuizPage:
    """解析测验页：隐藏表单字段 + 全部题目（题干与选项都已按整页全局双射解密）。"""
    decode = cxfont.page_decoder(html)
    root = parse(html)
    page = QuizPage()
    form = _pick_quiz_form(root)
    for input_tag in form.findall("input"):
        # 若退回到 root，跳过题目纠错表单里的隐藏域
        if form is root and any(
            "questionerror" in str(anc.attrs.get("id") or "").lower()
            for anc in input_tag.ancestors()
            if anc.tag == "form"
        ):
            continue
        name = str(input_tag.attrs.get("name") or "").strip()
        if not name or "answer" in name.lower():
            continue
        page.fields[name] = str(input_tag.attrs.get("value") or "")
    for div in root.findall("div", cls="singleQuesId"):
        qid = str(div.attrs.get("data") or "").strip()
        if not qid:
            continue
        ti_mu = div.find("div", cls="TiMu")
        type_code = str((ti_mu.attrs.get("data") if ti_mu is not None else "") or "").strip()
        raw_title = decode(_clean_text(div.find("div", cls="Zy_TItle")))
        title = _clean_question_title(raw_title)
        page.questions.append(
            Question(
                id=qid,
                type_code=type_code or "0",
                title=title,
                options=_options_of(div, decode),
            )
        )
    return page


# --------------------------------------------------------------------------- #
# 答案映射
# --------------------------------------------------------------------------- #

def _normalize(text: str) -> str:
    return re.sub(r"[\s\W_]+", "", text or "").lower()


def _pick_option(answer: str, options: Sequence[tuple[str, str]]) -> str:
    """把答案文本落到某个选项字母上；对不上返回空串。"""
    if not options:
        return ""
    raw = (answer or "").strip()
    if not raw:
        return ""
    # 1) 题库直接给字母（"A" / "A." / "A、"）；"AC" 这种多选整串留到多选分支处理
    letters = {letter for letter, _text in options}
    head = re.sub(r"[\s、.．:：)）]+$", "", raw)
    if len(head) == 1 and head.upper() in letters:
        return head.upper()
    # 2) 字面命中：答案就是选项原文（去掉序号后）
    want = _normalize(raw)
    if not want:
        return ""
    for letter, text in options:
        if _normalize(text) == want:
            return letter
    # 3) 包含关系：答案短，选项长（"计算机" ⊂ "计算机科学与技术"）
    for letter, text in options:
        norm = _normalize(text)
        if norm and (want in norm or norm in want):
            return letter
    # 4) 相似度兜底，阈值压得比较保守，宁可判「不知道」也别乱选
    best_letter = ""
    best_ratio = 0.0
    for letter, text in options:
        ratio = difflib.SequenceMatcher(None, want, _normalize(text)).ratio()
        if ratio > best_ratio:
            best_letter, best_ratio = letter, ratio
    return best_letter if best_ratio >= 0.6 else ""


def answer_to_field(question: Question, answer: str) -> str:
    """把题库的答案原文换成平台要的字符串。换不出来返回空串。"""
    raw = (answer or "").strip()
    if not raw:
        return ""
    kind = question.type_name
    if kind == "judgement":
        low = raw.lower()
        if low in JUDGE_TRUE:
            return "true"
        if low in JUDGE_FALSE:
            return "false"
        return ""
    if kind == "single":
        return _pick_option(raw, question.options)
    if kind == "multiple":
        picked: list[str] = []
        for chunk in _SPLIT.split(raw):
            chunk = chunk.strip()
            if not chunk:
                continue
            letter = _pick_option(chunk, question.options)
            if letter and letter not in picked:
                picked.append(letter)
        if picked:
            return "".join(sorted(picked))
        # 题库把多选写成一整串（"ABD"）
        compact = re.sub(r"[\s\W_]+", "", raw).upper()
        if compact and all(ch in {letter for letter, _ in question.options} for ch in compact):
            return "".join(sorted(set(compact)))
        return ""
    if kind == "completion":
        return raw
    if kind == "shortanswer":
        return raw
    return ""


# --------------------------------------------------------------------------- #
# 执行
# --------------------------------------------------------------------------- #

def choose_answerer(
    *,
    tiku: Any = None,
    llm: Any = None,
    engine: str = "auto",
    log: Callable[[str], None] | None = None,
) -> tuple[Any, str]:
    """挑答题后端，返回 ``(后端或 None, 用了哪个)``。

    ``engine`` 是 ``auto`` / ``llm`` / ``tiku``。自动优先大模型——它能看选项，
    命中率比「拿题干去检索」高得多；大模型没配再退到题库。指定了就只用那一个，
    配不好返回 ``None``，这时候调用方该说实话「一道也答不了」，别装作在答题。
    """
    pick = (engine or "auto").strip().lower()
    if pick not in ("auto", "llm", "tiku"):
        pick = "auto"
    say = log or (lambda _msg: None)
    llm_client = None
    tiku_client = None
    if pick in ("auto", "llm") and llm is not None:
        llm_client = llm.client(log=say)
    if pick in ("auto", "tiku") and tiku is not None:
        tiku_client = tiku.client(log=say)
    if pick == "llm":
        return llm_client, ("llm" if llm_client is not None else "")
    if pick == "tiku":
        return tiku_client, ("tiku" if tiku_client is not None else "")
    if llm_client is not None:
        return llm_client, "llm"
    if tiku_client is not None:
        return tiku_client, "tiku"
    return None, ""


class QuizRunner:
    """把一门课的章节测验做掉。

    和 :class:`studydash.writeback.ChaoxingVideoWriter` 一样，HTTP 出口按线程
    隔离：CookieJar 与限速标记都不是线程安全的，共享会把并发变成互相踩。
    """

    def __init__(
        self,
        account: Any,
        settings: HttpSettings | None = None,
        *,
        log: Any = None,
        apply: bool = False,
        tiku: Any = None,
        cover_rate: float = 0.8,
        max_pages: int = 20,
        force: bool = False,
        sleep: Callable[[float], None] = time.sleep,
        check_cancelled: Callable[[], None] | None = None,
    ) -> None:
        self.account = account
        self.settings = settings or HttpSettings()
        self.log = log
        self.apply = bool(apply)
        self.tiku = tiku
        self.cover_rate = max(0.0, min(1.0, float(cover_rate)))
        self.max_pages = max(1, int(max_pages))
        self.force = bool(force)
        self.sleep = sleep
        self._cancel_cb = check_cancelled
        self.user_id = ""
        self._owner_thread = threading.get_ident()
        self._thread_local = threading.local()
        self.http = HttpClient(
            cookie=account.cookie,
            timeout=self.settings.timeout,
            delay=self.settings.delay,
            user_agent=self.settings.user_agent,
            retries=self.settings.retries,
            logger=self._debug,
            query_endpoints=(EP_SUBMIT,),
        )
        self.provider = ChaoxingProvider(account, self.settings, log=log)
        self.blocked = ""
        #: 每题查询之间歇多久。题库有频率限制，留 1 秒余地；大模型接口没这毛病，
        #: 慢的是它自己，再 sleep 纯属白等。
        self.query_delay = 0.0 if callable(getattr(tiku, "ask", None)) else 1.0

    def _client(self) -> HttpClient:
        if threading.get_ident() == self._owner_thread:
            return self.http
        cli = getattr(self._thread_local, "http", None)
        if cli is None:
            cli = HttpClient(
                cookie=self.account.cookie,
                timeout=self.settings.timeout,
                delay=self.settings.delay,
                user_agent=self.settings.user_agent,
                retries=self.settings.retries,
                logger=self._debug,
                query_endpoints=(EP_SUBMIT,),
            )
            self._thread_local.http = cli
        return cli

    # -- 小工具 ------------------------------------------------------------- #

    def _debug(self, message: str) -> None:
        if self.log is not None:
            self.log.debug(message)

    def _warn(self, message: str) -> None:
        if self.log is not None:
            self.log.warn(message)

    def _info(self, message: str) -> None:
        if self.log is not None:
            self.log.info(message)

    # -- 采集 --------------------------------------------------------------- #

    def chapters(self, course: Course) -> list[tuple[str, str]]:
        try:
            try:
                return self.provider._chapters_of(course, only_pending=not self.force)
            except TypeError:
                return self.provider._chapters_of(course)
        except (HttpError, ProviderError) as exc:
            self._warn(f"  {course.name}: 章节读取失败 {exc}")
            return []

    def _cards(self, course: Course, knowledge_id: str, page: int) -> dict[str, Any] | None:
        from .writeback import EP_CARDS, READ_URL_PREFIXES

        url = EP_CARDS.format(
            clazzid=course.extra.get("class_id", ""),
            courseid=course.id,
            knowledgeid=knowledge_id,
            num=page,
            cpi=course.extra.get("cpi", ""),
        )
        _assert_prefix(url, READ_URL_PREFIXES, "知识卡页")
        html = self._client().get_text(url, note=f"卡片页 {knowledge_id}#{page}")
        if not html:
            return None
        raw = extract_marg(html)
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    def _check_cancelled(self) -> None:
        if self._cancel_cb is not None:
            self._cancel_cb()

    def _scan_quiz_chapter(
        self,
        course: Course,
        kid_str: str,
        chapter_name: str,
        clazz_id: str,
        cpi: str,
    ) -> list[QuizTarget]:
        out: list[QuizTarget] = []
        seen_jobs: set[str] = set()
        cur_clazz = clazz_id
        cur_cpi = cpi
        for page in range(self.max_pages):
            self._check_cancelled()
            data = self._cards(course, kid_str, page)
            if data is None:
                break
            raw_cards = data.get("cards")
            declared_pages = (
                len(raw_cards) if isinstance(raw_cards, list) and raw_cards else None
            )
            defaults = data.get("defaults")
            if not isinstance(defaults, dict):
                defaults = {}
            cur_clazz = str(defaults.get("clazzId") or cur_clazz)
            cur_cpi = str(defaults.get("cpi") or cur_cpi)
            ktoken = str(defaults.get("ktoken") or "")
            kid = str(defaults.get("knowledgeid") or kid_str)
            had_work = False
            new_on_page = 0
            for node in _walk_cards(data):
                if str(node.get("type") or "").lower() != "workid":
                    continue
                jobid = str(node.get("jobid") or node.get("jobId") or "")
                if not jobid:
                    continue
                had_work = True
                if jobid in seen_jobs:
                    continue
                seen_jobs.add(jobid)
                new_on_page += 1
                passed = (
                    bool(node.get("isPassed"))
                    or ("job" in node and not node.get("job"))
                    or ("aid" in node and not node.get("job"))
                    or str(node.get("isSubmitted") or "").lower() in ("true", "1")
                )
                if passed and not self.force:
                    continue
                prop = node.get("property") if isinstance(node.get("property"), dict) else {}
                out.append(
                    QuizTarget(
                        course_id=str(course.id),
                        course_name=course.name,
                        clazz_id=cur_clazz,
                        cpi=cur_cpi,
                        knowledge_id=kid,
                        ktoken=ktoken,
                        jobid=jobid,
                        enc=str(node.get("enc") or ""),
                        chapter=chapter_name,
                        title=str(prop.get("title") or prop.get("name") or ""),
                    )
                )
            if declared_pages is not None and page + 1 >= declared_pages:
                break
            if page > 0 and declared_pages is None and had_work and new_on_page == 0:
                break
        return out

    def iter_targets(
        self,
        course: Course,
        *,
        knowledge_ids: Sequence[str] | None = None,
        max_chapters: int = 0,
        scan_workers: int = 1,
    ) -> Iterator[QuizTarget]:
        """列出这门课待做的章节测验（只读，不发任何写请求；默认自动跳过已完成测验）。"""
        self._check_cancelled()
        clazz_id = str(course.extra.get("class_id", ""))
        cpi = str(course.extra.get("cpi", ""))
        wanted_kids = {str(k).strip() for k in (knowledge_ids or []) if str(k).strip()}
        batch = [
            (str(kid).strip(), name)
            for kid, name in self.chapters(course)
            if str(kid).strip() and (not wanted_kids or str(kid).strip() in wanted_kids)
        ]
        if max_chapters > 0:
            batch = batch[: int(max_chapters)]
        if not batch:
            return

        workers = max(1, min(6, int(scan_workers)))
        if workers <= 1 or len(batch) <= 1:
            for kid_str, chapter_name in batch:
                self._check_cancelled()
                yield from self._scan_quiz_chapter(course, kid_str, chapter_name, clazz_id, cpi)
            return

        slots: list[list[QuizTarget]] = [[] for _ in batch]
        err_lock = threading.Lock()
        first_err: list[BaseException] = []

        def _work(idx: int, kid_str: str, chapter_name: str) -> None:
            with err_lock:
                if first_err:
                    return
            try:
                self._check_cancelled()
                slots[idx] = self._scan_quiz_chapter(course, kid_str, chapter_name, clazz_id, cpi)
            except BaseException as exc:
                with err_lock:
                    if not first_err:
                        first_err.append(exc)
                raise

        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="studydash-qscan") as pool:
            futs = [pool.submit(_work, i, k, n) for i, (k, n) in enumerate(batch)]
            for fut in futs:
                fut.result()
        self._check_cancelled()
        for chunk in slots:
            yield from chunk

    def plan(
        self,
        courses: Sequence[Course],
        *,
        limit: int = 0,
        job_ids: Sequence[str] | None = None,
        knowledge_ids: Sequence[str] | None = None,
    ) -> list[tuple[Course, QuizTarget]]:
        """清点所有章节测验，返回 ``[(course, target), …]``。"""
        wanted_jobs = {str(j).strip() for j in (job_ids or []) if str(j).strip()}
        out: list[tuple[Course, QuizTarget]] = []
        matched: set[str] = set()
        for course in courses:
            self._check_cancelled()
            try:
                it = self.iter_targets(course, knowledge_ids=knowledge_ids)
            except TypeError:
                it = self.iter_targets(course)
            for target in it:
                self._check_cancelled()
                if wanted_jobs and target.jobid not in wanted_jobs:
                    continue
                out.append((course, target))
                if wanted_jobs:
                    matched.add(target.jobid)
                    if len(matched) >= len(wanted_jobs):
                        return out
                if limit and len(out) >= limit:
                    return out
        return out

    # -- 取题 --------------------------------------------------------------- #

    def fetch_page(self, target: QuizTarget) -> str:
        """取测验整页 HTML。"""
        params = {
            "api": "1",
            "workId": target.work_id,
            "jobid": target.jobid,
            "originJobId": target.jobid,
            "needRedirect": "true",
            "skipHeader": "true",
            "knowledgeid": target.knowledge_id,
            "ktoken": target.ktoken,
            "cpi": target.cpi,
            "ut": "s",
            "clazzId": target.clazz_id,
            "type": "",
            "enc": target.enc,
            "mooc2": "1",
            "courseid": target.course_id,
        }
        url = EP_WORK + "?" + "&".join(f"{k}={_quote(v)}" for k, v in params.items())
        html = self.http.get_text(url, headers=_WORK_HEADERS, note=f"测验 {target.jobid}")
        return html or ""

    # -- 作答 --------------------------------------------------------------- #

    def preview_solve(self, target: QuizTarget) -> dict[str, Any]:
        """拉取测验页并用大模型/题库做只读试答预览，返回逐题答案与置信度（绝不交卷）。"""
        html = self.fetch_page(target)
        if not html:
            return {
                "status": "failed",
                "reason": "取不到测验页（Cookie 过期或被拦）",
                "total": 0,
                "answered": 0,
                "coverage": 0.0,
                "would_submit": False,
                "questions": [],
            }
        if "教师未创建完成该测验" in html:
            return {
                "status": "skipped",
                "reason": "平台说「教师未创建完成该测验」",
                "total": 0,
                "answered": 0,
                "coverage": 0.0,
                "would_submit": False,
                "questions": [],
            }
        page = parse_page(html)
        if _is_readonly_result_page(html, page):
            return {
                "status": "skipped",
                "reason": "该测验已提交过（只读结果页）",
                "total": 0,
                "answered": 0,
                "coverage": 0.0,
                "would_submit": False,
                "questions": [],
            }
        if not page.questions:
            return {
                "status": "failed",
                "reason": "页面上没有解析到题目",
                "total": 0,
                "answered": 0,
                "coverage": 0.0,
                "would_submit": False,
                "questions": [],
            }

        items: list[dict[str, Any]] = []
        hits = 0
        for index, question in enumerate(page.questions):
            raw_answer = ""
            field_value = ""
            confidence: float | None = None
            note = ""
            if self.tiku is not None:
                if index and self.query_delay:
                    self.sleep(self.query_delay)
                reply = self._ask(question)
                raw_answer = str(getattr(reply, "answer", "") or "")
                conf_val = getattr(reply, "confidence", None)
                if isinstance(conf_val, (int, float)):
                    confidence = round(float(conf_val), 3)
                note = str(getattr(reply, "message", "") or "")
                if raw_answer:
                    field_value = answer_to_field(question, raw_answer)
                    if not field_value:
                        note = f"答案「{raw_answer}」无法匹配到当前选项"
            if field_value:
                hits += 1
            items.append(
                {
                    "id": question.id,
                    "type": question.type_code,
                    "type_label": question.type_label,
                    "title": question.title,
                    "options": [{"key": k, "text": t} for k, t in question.options],
                    "answer": field_value,
                    "raw_answer": raw_answer,
                    "confidence": confidence,
                    "matched": bool(field_value),
                    "note": note,
                }
            )

        total = len(page.questions)
        coverage = hits / total if total else 0.0
        would_submit = total > 0 and coverage >= self.cover_rate
        return {
            "status": "ready" if would_submit else "low_coverage",
            "reason": (
                f"答出 {hits}/{total} 题（{coverage:.0%}），达到交卷阈值（{self.cover_rate:.0%}）"
                if would_submit
                else f"答出 {hits}/{total} 题（{coverage:.0%}），低于交卷阈值（{self.cover_rate:.0%}），提交将只保存草稿"
            ),
            "total": total,
            "answered": hits,
            "coverage": round(coverage, 4),
            "would_submit": would_submit,
            "questions": items,
        }

    def solve(self, target: QuizTarget) -> dict[str, Any]:
        """做一份测验。返回一行结果（结构同写回模块）。"""
        result: dict[str, Any] = {
            "label": target.label,
            "jobid": target.jobid,
            "course_id": target.course_id,
            "kind": "workid",
            "applied": self.apply,
            "ok": None,
            "status": "",
            "reason": "",
            "requests": 0,
            "total": 0,
            "answered": 0,
            "submitted": False,
        }
        if self.blocked:
            result["ok"] = False
            result["status"] = "failed"
            result["reason"] = self.blocked
            return result
        html = self.fetch_page(target)
        result["requests"] += 1
        if not html:
            result["ok"] = False
            result["status"] = "failed"
            result["reason"] = "取不到测验页（Cookie 过期或被拦）"
            return result
        if "教师未创建完成该测验" in html:
            result["ok"] = None
            result["status"] = "skipped"
            result["reason"] = "平台说「教师未创建完成该测验」，跳过"
            return result
        page = parse_page(html)
        if _is_readonly_result_page(html, page):
            result["ok"] = None
            result["status"] = "skipped"
            result["reason"] = "该测验已提交过（只读结果页），跳过"
            return result
        result["total"] = len(page.questions)
        if not page.questions:
            result["ok"] = False
            result["status"] = "failed"
            result["reason"] = "页面上没有解析到题目（页面结构变了或权限受限）"
            return result

        answers, hits = self._answers(page)
        result["answered"] = hits
        coverage = hits / len(page.questions) if page.questions else 0.0
        # 覆盖率不够就不交卷：平台会把低分作答记进成绩，比不交更糟
        save_only = coverage < self.cover_rate
        data = page.submit_data(answers, save_only=save_only)
        if not self.apply:
            result["ok"] = None
            result["status"] = "dry"
            result["reason"] = (
                f"演练：{len(page.questions)} 道题，答上 {hits} 道"
                f"（{coverage:.0%}），{'会只保存' if save_only else '会交卷'}"
            )
            return result
        return self._submit(target, data, result, coverage=coverage, save_only=save_only)

    def _ask(self, question: Question) -> Any:
        """问一道题的答案。

        后端有两种：题库（:mod:`studydash.tiku`）只能吃题干，靠检索已收录的题；
        大模型（:mod:`studydash.llm`）有 ``ask()``，能连选项一起看，命中率高得多。
        接口形状一致，都返回 ``answer`` / ``message`` 两个字段。
        """
        asker = getattr(self.tiku, "ask", None)
        if callable(asker):
            return asker(question)
        return self.tiku.query(question.title)

    def _answers(self, page: QuizPage) -> tuple[dict[str, str], int]:
        """逐题查题库并换成平台答案，返回 ``({题号: 答案}, 命中数)``。"""
        answers: dict[str, str] = {}
        hits = 0
        for index, question in enumerate(page.questions):
            field_value = ""
            if self.tiku is not None:
                if index and self.query_delay:
                    self.sleep(self.query_delay)
                reply = self._ask(question)
                if reply.answer:
                    field_value = answer_to_field(question, reply.answer)
                    if not field_value:
                        self._debug(f"    题库答案对不上选项：{reply.answer!r} / {question.title[:20]}")
                elif reply.message:
                    self._debug(f"    题库没答案：{reply.message}")
            if field_value:
                hits += 1
                self._info(f"  {question.type_label} {question.title[:24]} -> {field_value}")
            else:
                self._debug(f"  {question.type_label} {question.title[:24]} -> 没有答案")
            answers[question.id] = field_value
        return answers, hits

    def _submit(
        self,
        target: QuizTarget,
        data: dict[str, str],
        result: dict[str, Any],
        *,
        coverage: float,
        save_only: bool,
    ) -> dict[str, Any]:
        del target
        try:
            resp = self.http.post_query(EP_SUBMIT, data, headers=_SUBMIT_HEADERS, note="交卷")
        except HttpError as exc:
            result["ok"] = False
            result["status"] = "failed"
            result["reason"] = self.blocked or f"交卷请求失败：{exc.reason}"
            return result
        result["requests"] += 1
        result["submitted"] = not save_only
        try:
            payload = json.loads(resp.content.decode("utf-8", "replace"))
        except ValueError:
            text = resp.content.decode("utf-8", "replace")[:200]
            result["ok"] = False
            result["status"] = "failed"
            result["reason"] = f"平台没回 JSON：{text}"
            return result
        status = bool(payload.get("status")) if isinstance(payload, dict) else False
        message = str(payload.get("msg") or "") if isinstance(payload, dict) else ""
        if save_only:
            result["ok"] = False
            result["status"] = "unconfirmed"
            result["reason"] = (
                f"题库只覆盖 {coverage:.0%}，没交卷（只保存了答案）：{message or '平台没说明'}"
            )
            return result
        if status:
            result["ok"] = True
            result["status"] = "passed"
            result["reason"] = f"平台已收卷：{message or 'ok'}"
        else:
            result["ok"] = False
            result["status"] = "unconfirmed"
            result["reason"] = f"平台没确认：{message or payload}"
        return result


# --------------------------------------------------------------------------- #
# 杂项
# --------------------------------------------------------------------------- #

def _quote(text: str) -> str:
    from urllib.parse import quote

    return quote(str(text), safe="")
