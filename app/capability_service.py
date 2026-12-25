"""思考强度能力探测与模型列表（v0.7：生成档位选择器与 AI 编辑面板共用）。

- 按 base_url + model 缓存每一档（off/low/medium/high）是否被服务商接受（model_capabilities 表）；
- 探测方式：发一次极小的 chat/completions 请求（max_tokens 很小），带 reasoning_effort：
  off → "none"，low/medium/high → 对应值；HTTP 2xx 视为支持，4xx 视为不支持并记录原因；
- 运行中显式档位遇到 400 不静默降级：llm 抛 ReasoningUnsupported，调用方（导入 / AI 编辑）调 mark_unsupported
  把该档标为不可用；用户长按约 1 秒可 unlock（清掉该档缓存）后重新探测；
- mock 演示模式下不显示思考强度控件（hidden=True），也不发起任何探测请求。
"""

from __future__ import annotations

import json

import httpx

from .config import get_settings
from .constants import REASONING_LEVELS
from .db import get_db, now_iso


def _default_model() -> str:
    """生成档位探测的默认模型：当前生成模型。"""
    return get_settings().model or "deepseek-chat"


def _clean_model(model: str | None) -> str:
    return " ".join(str(model or "").split())[:120] or _default_model()


def _snip(text: str, limit: int = 160) -> str:
    s = " ".join(str(text or "").split())
    return s[:limit] + ("…" if len(s) > limit else "")


def _load_levels(conn, base_url: str, model: str) -> tuple[dict, str | None]:
    row = conn.execute(
        "SELECT levels_json, probed_at FROM model_capabilities WHERE base_url = ? AND model = ?",
        (base_url, model),
    ).fetchone()
    if row is None:
        return {}, None
    try:
        levels = json.loads(row["levels_json"] or "{}")
        if not isinstance(levels, dict):
            levels = {}
    except (json.JSONDecodeError, TypeError):
        levels = {}
    return levels, row["probed_at"]


def _save_levels(conn, base_url: str, model: str, levels: dict) -> str:
    now = now_iso()
    conn.execute(
        "INSERT INTO model_capabilities(base_url, model, levels_json, probed_at) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(base_url, model) DO UPDATE SET levels_json = excluded.levels_json, probed_at = excluded.probed_at",
        (base_url, model, json.dumps(levels, ensure_ascii=False), now),
    )
    return now


def get_capabilities(model: str | None = None) -> dict:
    """读取缓存的逐档能力（不探测、不调模型）。mock 下返回 hidden=True。"""
    settings = get_settings()
    model_name = _clean_model(model)
    if settings.mock:
        return {
            "base_url": settings.base_url, "model": model_name, "default_model": _default_model(),
            "mock": True, "hidden": True, "probed": False, "levels": {}, "probed_at": None,
            "levels_order": list(REASONING_LEVELS),
        }
    with get_db() as conn:
        levels, probed_at = _load_levels(conn, settings.base_url, model_name)
    return {
        "base_url": settings.base_url, "model": model_name, "default_model": _default_model(),
        "mock": False, "hidden": False, "probed": probed_at is not None,
        "levels": levels, "probed_at": probed_at, "levels_order": list(REASONING_LEVELS),
    }


def _probe_level(settings, model: str, level: str) -> tuple[bool, str]:
    """发一次极小请求探测某一档是否被接受；返回 (supported, reason)。"""
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": "ping"}],
        "max_tokens": 8,
        "temperature": 0,
        "stream": False,
        "reasoning_effort": "none" if level == "off" else level,
    }
    url = f"{settings.base_url}/chat/completions"
    headers = {"Authorization": f"Bearer {settings.api_key}", "Content-Type": "application/json"}
    try:
        resp = httpx.post(url, headers=headers, json=payload, timeout=httpx.Timeout(30.0, connect=8.0))
    except httpx.HTTPError as exc:
        return False, f"无法连接模型服务：{_snip(str(exc), 120)}"
    if resp.status_code < 400:
        return True, ""
    body = _snip(resp.text)
    if resp.status_code in (400, 422):
        return False, f"服务商拒绝该档位（HTTP {resp.status_code}）：{body}"
    if resp.status_code in (401, 403):
        return False, f"鉴权失败（HTTP {resp.status_code}）：{body}"
    return False, f"HTTP {resp.status_code}：{body}"


def probe(model: str | None = None, levels: list[str] | None = None) -> dict:
    """逐档探测并写入缓存；levels 为空时探测全部四档。"""
    settings = get_settings()
    model_name = _clean_model(model)
    if settings.mock:
        return get_capabilities(model_name)
    targets = [lv for lv in (levels or REASONING_LEVELS) if lv in REASONING_LEVELS]
    if not targets:
        targets = list(REASONING_LEVELS)
    with get_db() as conn:
        cached, _ = _load_levels(conn, settings.base_url, model_name)
    updated = dict(cached)
    for level in targets:
        supported, reason = _probe_level(settings, model_name, level)
        updated[level] = {"supported": bool(supported), "reason": reason, "checked_at": now_iso()}
    with get_db() as conn:
        _save_levels(conn, settings.base_url, model_name, updated)
    return get_capabilities(model_name)


def unlock(model: str | None = None, level: str | None = None) -> dict:
    """长按解锁：清除某档（或全部档位）的缓存结论，下次探测会重新测试。"""
    settings = get_settings()
    model_name = _clean_model(model)
    if settings.mock:
        return get_capabilities(model_name)
    with get_db() as conn:
        levels, probed_at = _load_levels(conn, settings.base_url, model_name)
        if probed_at is not None:
            lv = str(level or "").strip().lower()
            if lv in REASONING_LEVELS:
                levels.pop(lv, None)
            else:
                levels = {}
            _save_levels(conn, settings.base_url, model_name, levels)
    out = get_capabilities(model_name)
    out["unlocked"] = level or "all"
    return out


def mark_unsupported(model: str | None, level: str, reason: str = "") -> None:
    """运行中显式档位被服务商 400 拒绝时，把该档标为不可用（不静默降级）。"""
    settings = get_settings()
    if settings.mock:
        return
    model_name = _clean_model(model)
    lv = str(level or "").strip().lower()
    if lv not in REASONING_LEVELS:
        return
    with get_db() as conn:
        levels, _ = _load_levels(conn, settings.base_url, model_name)
        levels[lv] = {
            "supported": False,
            "reason": _snip(reason or "服务商拒绝了该思考强度（HTTP 400）", 240),
            "checked_at": now_iso(),
        }
        _save_levels(conn, settings.base_url, model_name, levels)


def list_models() -> dict:
    """模型列表（供设置与 AI 编辑面板选择模型）：代理服务商的 /models；失败时退回内置候选。"""
    settings = get_settings()
    fallback: list[str] = []
    for m in (settings.model, settings.chain_model):
        if m and m not in fallback:
            fallback.append(m)

    def _pack(models: list[str], source: str, note: str = "") -> dict:
        out = list(models)
        for extra in (settings.model,):
            if extra and extra not in out:
                out.append(extra)
        data = {"models": out, "source": source, "current": settings.model, "default": _default_model()}
        if note:
            data["note"] = note
        return data

    if settings.mock:
        return _pack([settings.model or "mock"], "mock")
    if not settings.api_key:
        return _pack(fallback, "fallback", "未配置 API Key，使用内置候选")
    try:
        resp = httpx.get(
            f"{settings.base_url}/models",
            headers={"Authorization": f"Bearer {settings.api_key}"},
            timeout=httpx.Timeout(8.0, connect=4.0),
        )
        if resp.status_code < 400:
            payload = resp.json()
            items = payload.get("data") if isinstance(payload, dict) else None
            ids = sorted({str(it.get("id")) for it in (items or []) if isinstance(it, dict) and it.get("id")})
            if ids:
                return _pack(ids, "remote")
            return _pack(fallback, "fallback", "模型列表为空，使用内置候选")
        return _pack(fallback, "fallback", f"模型列表接口返回 HTTP {resp.status_code}")
    except Exception as exc:  # noqa: BLE001 - 列表接口失败不应阻塞面板
        return _pack(fallback, "fallback", f"无法获取模型列表：{_snip(str(exc), 80)}")
