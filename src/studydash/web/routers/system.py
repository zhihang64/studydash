"""系统与设置。"""

from __future__ import annotations

import sys
import time
from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from ... import __version__, diagnostics, login
from ...llm import LLMError, LLMSettings
from ...model import SCHEMA_VERSION
from ...providers import HttpSettings, discover, metas
from ...tiku import MASK_PREFIX, TikuSettings
from .. import operations
from ..state import AppState
from .deps import get_state, settings_view

router = APIRouter(prefix="/api", tags=["system"])


def _is_masked_secret(key: str, value: Any) -> bool:
    """回读设置时密钥会被打码成「已配置（尾号 xxxx）」。前端若把打码值原样回传，必须视为不改。"""
    return (
        key in ("token", "api_key")
        and isinstance(value, str)
        and value.strip().startswith(MASK_PREFIX)
    )


@router.get("/health", summary="存活检查")
def health(state: AppState = Depends(get_state)) -> dict[str, Any]:
    return {
        "ok": True,
        "version": __version__,
        "schema": SCHEMA_VERSION,
        "uptime_s": state.uptime_s,
    }


@router.get("/version", summary="版本信息")
def version(state: AppState = Depends(get_state)) -> dict[str, Any]:
    return {
        "version": __version__,
        "schema": SCHEMA_VERSION,
        "python": sys.version.split()[0],
        "platform": sys.platform,
        "frozen": bool(getattr(sys, "frozen", False)),
    }


@router.get("/platforms", summary="支持的平台")
def platforms(state: AppState = Depends(get_state)) -> dict[str, Any]:
    discover()
    return {
        "platforms": [m.to_dict() for m in metas()],
        "sources": list(login.SOURCES),
        "task_kinds": operations.kinds(),
    }


@router.get("/doctor", summary="环境自检")
def doctor(state: AppState = Depends(get_state)) -> dict[str, Any]:
    items = diagnostics.checks(state.workspace, config=state.config())
    return {"checks": items, "failed": len(diagnostics.failed_names(items))}


@router.get("/settings", summary="读设置")
def read_settings(state: AppState = Depends(get_state)) -> dict[str, Any]:
    return settings_view(state, state.config())


class SettingsPatch(BaseModel):
    """局部更新。只给想改的字段，其余保持不动。"""

    http: dict[str, Any] | None = Field(
        default=None, description="timeout / delay / retries / user_agent / fetch_workers"
    )
    ui: dict[str, Any] | None = Field(default=None, description="theme / alert_days")
    tiku: dict[str, Any] | None = Field(
        default=None, description="token / api / cover_rate（题库，章节测验答题用）"
    )
    llm: dict[str, Any] | None = Field(
        default=None,
        description="base_url / api_key / model / min_confidence / timeout（大模型答题）",
    )
    keep_raw: bool | None = None


@router.patch("/settings", summary="改设置")
def patch_settings(patch: SettingsPatch, state: AppState = Depends(get_state)) -> dict[str, Any]:
    config = state.config()
    if patch.http:
        merged = config.http.to_dict()
        merged.update({k: v for k, v in patch.http.items() if v is not None})
        config.http = HttpSettings.from_dict(merged)
    if patch.tiku:
        merged_tiku = config.tiku.to_dict()
        merged_tiku.update(
            {
                k: v
                for k, v in patch.tiku.items()
                if v is not None and not _is_masked_secret(k, v)
            }
        )
        config.tiku = TikuSettings.from_dict(merged_tiku)
    if patch.llm:
        merged_llm = config.llm.to_dict()
        merged_llm.update(
            {
                k: v
                for k, v in patch.llm.items()
                if v is not None and not _is_masked_secret(k, v)
            }
        )
        config.llm = LLMSettings.from_dict(merged_llm)
    if patch.ui:
        config.ui.update({k: v for k, v in patch.ui.items() if v is not None})
    if patch.keep_raw is not None:
        config.keep_raw = bool(patch.keep_raw)
    state.save_config(config)
    return settings_view(state, config)


class LLMTestBody(BaseModel):
    """试连大模型。字段留空 = 用已经存下来的那个。"""

    base_url: str | None = Field(default=None, description="接口地址，留空用已保存的")
    api_key: str | None = Field(default=None, description="留空或打码值 = 用已保存的 key")
    model: str | None = Field(default=None, description="模型名，留空用已保存的")


@router.post("/settings/llm/test", summary="试连一次大模型")
def test_llm(body: LLMTestBody, state: AppState = Depends(get_state)) -> dict[str, Any]:
    """拿一道小学生口算题真实打一次接口。

    填完 key 最想知道的就是「到底通没通」，让它先答应自己一次，比让用户回去
    答题、再对着「0 道题有答案」猜要强。
    """
    config = state.config()
    merged = config.llm.to_dict()
    merged.update(
        {
            k: v
            for k, v in body.model_dump().items()
            if v and not _is_masked_secret(k, v)
        }
    )
    candidate = LLMSettings.from_dict(merged)
    try:
        client = candidate.client()
    except LLMError as exc:
        return {"ok": False, "message": str(exc), "elapsed_ms": 0, "model": ""}
    if client is None:
        return {
            "ok": False,
            "message": "接口地址还是空的，先点上面任意一个服务把地址填上。",
            "elapsed_ms": 0,
            "model": "",
        }

    started = time.monotonic()
    reply = client.query("1+1 等于几？")
    elapsed = int((time.monotonic() - started) * 1000)
    if reply.answer:
        return {
            "ok": True,
            "message": f"连通了，模型回了「{reply.answer[:30]}」",
            "elapsed_ms": elapsed,
            "model": client.model,
        }
    return {
        "ok": False,
        "message": reply.message or "模型没回内容，看一眼接口地址和模型名对不对。",
        "elapsed_ms": elapsed,
        "model": client.model,
    }
