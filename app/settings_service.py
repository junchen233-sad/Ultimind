"""应用设置：目前只有「模型设置」——读写 .env 里的接口地址 / API Key / 两个模型。

- 生成脑图模型 `ULTIMIND_MODEL`：抽取（extraction）与合并语义建议（merge_service）使用；
- 思维链模型 `ULTIMIND_CHAIN_MODEL`：思维链与因果推导（chain_service）使用；留空时回退到生成模型；
- 环境变量优先级高于 .env（与 config.get_settings 一致）；get_settings() 每次调用都会重新读 .env，
  所以保存后立即生效、无需重启服务（mock 模式下模型名不参与调用）。
- API Key 只写不读：对外只返回是否已配置与掩码提示，不会回传明文。
"""

from __future__ import annotations

from pathlib import Path

from . import config
from .config import get_settings
from .errors import BadInput


def _hint(key: str) -> str:
    if not key:
        return ""
    if len(key) <= 8:
        return "已配置"
    return f"{key[:3]}…{key[-4:]}"


def get_public_settings() -> dict:
    s = get_settings()
    env = config._read_dotenv(Path(config.ENV_FILE))
    return {
        "base_url": s.base_url,
        "model": s.model,
        "chain_model": s.chain_model,
        "chain_model_custom": bool(env.get("ULTIMIND_CHAIN_MODEL", "").strip()),
        "mock": s.mock,
        "api_key_configured": bool(s.api_key),
        "api_key_hint": _hint(s.api_key),
    }


def update_settings(payload: dict) -> dict:
    payload = payload or {}
    updates: dict[str, str] = {}
    if payload.get("base_url") is not None:
        url = str(payload["base_url"]).strip().rstrip("/")
        if not (url.startswith("http://") or url.startswith("https://")):
            raise BadInput("接口地址需以 http:// 或 https:// 开头")
        updates["ULTIMIND_BASE_URL"] = url[:300]
    if payload.get("model") is not None:
        model = str(payload["model"]).strip()
        if not model:
            raise BadInput("生成脑图模型不能为空")
        updates["ULTIMIND_MODEL"] = model[:120]
    if payload.get("chain_model") is not None:
        chain_model = str(payload["chain_model"]).strip()
        if not chain_model:
            raise BadInput("思维链模型不能为空")
        updates["ULTIMIND_CHAIN_MODEL"] = chain_model[:120]
    api_key = payload.get("api_key")
    if api_key is not None and str(api_key).strip():
        updates["ULTIMIND_API_KEY"] = str(api_key).strip()[:300]
    if updates:
        _write_env(updates)
    return get_public_settings()


def _write_env(updates: dict[str, str]) -> None:
    """按键更新 .env：已有键原地替换，没有的追加到末尾，其它行（注释、其它配置）原样保留。"""
    path = Path(config.ENV_FILE)
    lines: list[str] = []
    if path.exists():
        lines = path.read_text(encoding="utf-8").splitlines()
    remaining = dict(updates)
    out: list[str] = []
    for raw in lines:
        stripped = raw.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key = stripped.partition("=")[0].strip()
            if key in remaining:
                out.append(f"{key}={remaining.pop(key)}")
                continue
        out.append(raw)
    if remaining:
        if out and out[-1].strip():
            out.append("")
        out.append("# 由设置面板写入")
        for key, value in remaining.items():
            out.append(f"{key}={value}")
    path.write_text("\n".join(out) + "\n", encoding="utf-8")
