"""工作区与配置：路径解析、读写、脱敏。

一个 **工作区** 就是你的个人数据目录，长这样::

    studydash/
      config.json        账号与抓取设置（含 Cookie，别提交）
      data/
        progress.json    聚合结果（可复现的中间产物）
        manual.json      手动登记的数据（可选）
        raw/*.json       probe 抓到的原始响应（排查用）
      out/
        dashboard.html   可以直接双击打开的自包含看板

工作区位置按这个优先级确定：``--home`` 参数 > ``STUDYDASH_HOME`` 环境变量 >
打包成 exe 时 exe 所在目录 > 当前目录。

**配置里只有 Cookie，没有账号密码。** 这是刻意的：项目不实现任何登录流程，
你在浏览器里登录完把 Cookie 贴过来即可。好处是这里永远不会保存你的密码，
也不需要跟着平台的登录加密算法改版。
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .llm import LLMSettings
from .model import SCHEMA_VERSION
from .providers import AccountConfig, HttpSettings
from .tiku import TikuSettings

__all__ = ["CONFIG_NAME", "ENV_HOME", "Config", "Workspace", "atomic_write_json"]

CONFIG_NAME = "config.json"
ENV_HOME = "STUDYDASH_HOME"

#: Cookie 这类敏感字段在导出时的替换文本
REDACTED = "<已脱敏>"

_SENSITIVE_KEYS = ("cookie", "token", "password", "secret", "authorization", "api_key", "apikey")


# --------------------------------------------------------------------------- #
# 工作区
# --------------------------------------------------------------------------- #

@dataclass
class Workspace:
    """所有路径的唯一出口。"""

    root: Path

    @classmethod
    def resolve(cls, home: str | os.PathLike[str] | None = None) -> Workspace:
        if home:
            return cls(Path(home).expanduser().resolve())
        env = os.environ.get(ENV_HOME)
        if env:
            return cls(Path(env).expanduser().resolve())
        if getattr(sys, "frozen", False):
            return cls(Path(sys.executable).resolve().parent)
        return cls(Path.cwd().resolve())

    # -- 目录 -------------------------------------------------------------- #

    @property
    def config_path(self) -> Path:
        return self.root / CONFIG_NAME

    @property
    def data_dir(self) -> Path:
        return self.root / "data"

    @property
    def raw_dir(self) -> Path:
        return self.data_dir / "raw"

    @property
    def out_dir(self) -> Path:
        return self.root / "out"

    @property
    def progress_path(self) -> Path:
        return self.data_dir / "progress.json"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "studydash.db"

    @property
    def dashboard_path(self) -> Path:
        return self.out_dir / "dashboard.html"

    def ensure(self) -> Workspace:
        for path in (self.data_dir, self.raw_dir, self.out_dir):
            path.mkdir(parents=True, exist_ok=True)
        return self

    def find_template(self, explicit: str | os.PathLike[str] | None = None) -> Path:
        """找渲染模板。

        查找顺序刻意区分「源码 / 已安装运行」和「打包运行」：模板随包分发
        （``src/studydash/templates``），所以先看包内；工作区里放一份同名
        文件即可覆盖皮肤；打包后包内那份落在 ``_MEIPASS`` 里，工作区仍在
        exe 旁边，两者必须分开找。
        """
        here = Path(__file__).resolve()
        candidates: list[Path] = []
        if explicit:
            candidates.append(Path(explicit))
        candidates.append(here.parent / "templates" / "dashboard.html")
        candidates.append(self.root / "templates" / "dashboard.html")
        candidates.append(here.parents[2] / "templates" / "dashboard.html")
        bundle = getattr(sys, "_MEIPASS", None)
        if bundle:
            candidates.append(Path(bundle) / "templates" / "dashboard.html")
        for path in candidates:
            if path.is_file():
                return path
        raise FileNotFoundError(
            "找不到 templates/dashboard.html。候选位置："
            + "、".join(str(c) for c in candidates)
        )

    # -- 进度文件 ---------------------------------------------------------- #

    def load_progress(self) -> dict[str, Any] | None:
        return read_json(self.progress_path)

    def save_progress(self, payload: Mapping[str, Any]) -> Path:
        self.ensure()
        atomic_write_json(self.progress_path, payload)
        return self.progress_path


# --------------------------------------------------------------------------- #
# 配置
# --------------------------------------------------------------------------- #

@dataclass
class Config:
    """``config.json`` 的内存表示。"""

    schema_version: int = SCHEMA_VERSION
    accounts: list[AccountConfig] = field(default_factory=list)
    http: HttpSettings = field(default_factory=HttpSettings)
    #: 题库（章节测验答题用）；token 由用户自己在设置页填
    tiku: TikuSettings = field(default_factory=TikuSettings)
    #: 大模型答题（OpenAI 兼容接口）；base_url 留空 = 不用
    llm: LLMSettings = field(default_factory=LLMSettings)
    ui: dict[str, Any] = field(default_factory=dict)
    #: 抓取时自动写进 data/raw/ 的原始响应留档开关
    keep_raw: bool = True

    # -- 读取 -------------------------------------------------------------- #

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Config:
        raw_accounts = data.get("accounts") or []
        accounts: list[AccountConfig] = []
        for item in raw_accounts:
            if isinstance(item, str):            # 简写：直接用平台名
                accounts.append(AccountConfig(platform=item))
            elif isinstance(item, Mapping):
                accounts.append(AccountConfig.from_dict(item))
        raw_ui = data.get("ui")
        try:
            schema = int(data.get("schema_version", SCHEMA_VERSION))
        except (TypeError, ValueError):
            schema = SCHEMA_VERSION
        return cls(
            schema_version=schema,
            accounts=accounts,
            http=HttpSettings.from_dict(data.get("http")),
            tiku=TikuSettings.from_dict(data.get("tiku")),
            llm=LLMSettings.from_dict(data.get("llm")),
            ui=dict(raw_ui) if isinstance(raw_ui, Mapping) else {},
            keep_raw=bool(data.get("keep_raw", True)),
        )

    @classmethod
    def load(cls, path: Path) -> Config:
        data = read_json(path)
        if data is None:
            return cls()
        return cls.from_dict(data)

    def save(self, path: Path, *, redact: bool = False) -> Path:
        atomic_write_json(path, self.to_dict(redact=redact))
        return path

    # -- 输出 -------------------------------------------------------------- #

    def to_dict(self, *, redact: bool = False) -> dict[str, Any]:
        out = {
            "schema_version": self.schema_version,
            "$schema": "https://raw.githubusercontent.com/zhihang64/studydash/main/config.schema.json",
            "accounts": [a.to_dict(redact=redact) for a in self.accounts],
            "http": self.http.to_dict(),
            "tiku": self.tiku.to_dict(),
            "llm": self.llm.to_dict(),
            "ui": dict(self.ui),
            "keep_raw": self.keep_raw,
        }
        return _scrub(out) if redact else out

    def redacted(self) -> dict[str, Any]:
        """把 Cookie 之类换成占位符，用于 ``config --show`` 和分享排查。"""
        raw = self.to_dict(redact=False)
        return _scrub(raw)

    # -- 便捷 -------------------------------------------------------------- #

    def enabled_accounts(
        self,
        only: Iterable[str] | None = None,
        *,
        label: str = "",
    ) -> list[AccountConfig]:
        wanted = {p.strip() for p in (only or []) if p and p.strip()}
        wanted_label = label.strip()
        out = []
        for account in self.accounts:
            if not account.enabled:
                continue
            if wanted and account.platform not in wanted:
                continue
            if wanted_label and (account.label or "默认") != wanted_label:
                continue
            out.append(account)
        return out

    def find_account(self, platform: str, *, label: str = "") -> AccountConfig | None:
        """选出该平台下最合适的一条账号配置。

        指定 ``label`` 时严格匹配 ``(platform, label)``；未指定时优先挑
        **已启用且填了 Cookie** 的账号，再退回已启用的账号，最后才退回第一条
        同名平台账号——避免同平台停用大号后，上报/答题仍拿已停用大号的旧 Cookie 去跑。
        """
        target_label = label.strip()
        candidates = [a for a in self.accounts if a.platform == platform]
        if not candidates:
            return None
        if target_label:
            return next(
                (a for a in candidates if (a.label or "默认") == target_label),
                None,
            )
        for account in candidates:
            if account.enabled and account.cookie.strip():
                return account
        for account in candidates:
            if account.enabled:
                return account
        return candidates[0]

    def alert_days(self) -> float:
        try:
            return float(self.ui.get("alert_days", 3))
        except (TypeError, ValueError):
            return 3.0

    def auto_sync_minutes(self) -> int:
        """后台自动同步间隔（分钟）。0 表示关闭；上限 1440（一天）。"""
        try:
            val = int(self.ui.get("auto_sync_minutes", 0))
        except (TypeError, ValueError):
            return 0
        return max(0, min(1440, val))

    def theme(self) -> str:
        theme = str(self.ui.get("theme") or "auto").lower()
        return theme if theme in {"auto", "light", "dark"} else "auto"

    # -- 隐藏课程 ---------------------------------------------------------- #

    def hidden_courses(self) -> list[str]:
        """被隐藏的课程键（``平台:课程id:学期id``）。

        放在 ``ui`` 里而不是账号下：隐藏是「我不想在总览里看到它」，和用哪个
        账号抓的没关系；同一门课换账号重抓之后也仍然该是隐藏的。
        """
        raw = self.ui.get("hidden_courses")
        if not isinstance(raw, (list, tuple)):
            return []
        out: list[str] = []
        for item in raw:
            key = str(item or "").strip()
            if key and key not in out:
                out.append(key)
        return out

    def set_hidden_courses(self, keys: Iterable[str]) -> None:
        """覆盖式写入。空列表就把这个键删掉，别在配置文件里留个空数组。"""
        cleaned: list[str] = []
        for item in keys:
            key = str(item or "").strip()
            if key and key not in cleaned:
                cleaned.append(key)
        if cleaned:
            self.ui["hidden_courses"] = cleaned
        else:
            self.ui.pop("hidden_courses", None)


# --------------------------------------------------------------------------- #
# JSON 读写
# --------------------------------------------------------------------------- #

def read_json(path: Path) -> Any:
    """读 JSON；文件不存在返回 ``None``，内容坏了抛 ``ValueError``。"""
    try:
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ValueError(f"读不了 {path}: {exc}") from exc
    if not text.strip():
        return None
    try:
        return json.loads(text)
    except ValueError as exc:
        raise ValueError(f"{path} 不是合法 JSON: {exc}") from exc


def atomic_write_json(path: Path, data: Any) -> None:
    """先写同目录临时文件再 ``os.replace``。

    中途崩了不会留下半截 JSON —— 看板读到一个截断的 progress.json 比读不到更糟。
    Windows 上杀毒/索引偶尔短暂锁住目标文件，遇到 PermissionError 重试几次。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    tmp.write_text(text, encoding="utf-8")
    for attempt in range(5):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt >= 4:
                raise
            import time

            time.sleep(0.03 * (attempt + 1))


def _scrub(value: Any) -> Any:
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if any(s in str(key).lower() for s in _SENSITIVE_KEYS):
                out[key] = REDACTED if item else ""
            else:
                out[key] = _scrub(item)
        return out
    if isinstance(value, list):
        return [_scrub(v) for v in value]
    return value
