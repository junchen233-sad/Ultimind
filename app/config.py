"""配置加载：读取 ultimind/.env 与进程环境变量（环境变量优先）。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT_DIR / "data"
STATIC_DIR = ROOT_DIR / "static"
SAMPLES_DIR = ROOT_DIR / "samples"
# 默认读项目根目录的 .env；可用环境变量 ULTIMIND_ENV_FILE 指向别的文件（隔离测试服务用，避免设置面板改到真实 .env）
_ENV_OVERRIDE = os.environ.get("ULTIMIND_ENV_FILE", "").strip()
ENV_FILE = Path(_ENV_OVERRIDE) if _ENV_OVERRIDE else ROOT_DIR / ".env"


def _read_dotenv(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        values[key.strip()] = value
    return values


@dataclass(frozen=True)
class Settings:
    api_key: str
    base_url: str
    model: str
    chain_model: str
    mock: bool
    host: str
    port: int
    db_path: Path
    chunk_chars: int
    reasoning: str = "off"
    # 价格表（元 / 百万 token）：默认对应现用 Router 报价；用于统计与费用上限估算
    price_input: float = 1.4
    price_output: float = 5.6
    price_cache_read: float = 0.028
    # 单次生成任务默认费用上限（元）；导入/重新生成弹窗「高级」可改
    max_cost: float = 0.5
    # 图片导入（.png / .jpg）用的视觉模型：负责把图片里的文字识别成纯文本，需支持 image_url 多模态输入
    vision_model: str = "qwen/qwen3.8-omni-flash"


def _as_bool(value: str) -> bool:
    return value.strip().lower() in ("1", "true", "yes", "on")


def _as_int(value: str, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_float(value: str, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_reasoning(value: str) -> str:
    """思考强度：off（默认，关闭思考省 token）/ auto（不传参数，用服务商默认）/ low / medium / high。"""
    v = (value or "").strip().lower()
    if v in ("off", "none", "disabled", "disable", "false", "0"):
        return "off"
    if v in ("low", "medium", "high"):
        return v
    return "auto"


def get_settings() -> Settings:
    """每次调用都重新读取，方便测试用环境变量覆盖。"""
    env = _read_dotenv(ENV_FILE)

    def get(key: str, default: str = "") -> str:
        if key in os.environ:
            return os.environ[key]
        return env.get(key, default)

    raw_db = get("ULTIMIND_DB", "")
    db_path = Path(raw_db) if raw_db else DATA_DIR / "ultimind.db"
    if not db_path.is_absolute():
        db_path = ROOT_DIR / db_path

    model = get("ULTIMIND_MODEL", "deepseek-chat").strip()
    chain_model = get("ULTIMIND_CHAIN_MODEL", "").strip() or model
    return Settings(
        api_key=get("ULTIMIND_API_KEY", "").strip(),
        base_url=get("ULTIMIND_BASE_URL", "https://api.deepseek.com").strip().rstrip("/"),
        model=model,
        chain_model=chain_model,
        mock=_as_bool(get("ULTIMIND_MOCK", "0")),
        host=get("ULTIMIND_HOST", "127.0.0.1").strip(),
        port=_as_int(get("ULTIMIND_PORT", "8765"), 8765),
        db_path=db_path,
        chunk_chars=max(500, _as_int(get("ULTIMIND_CHUNK_CHARS", "3500"), 3500)),
        reasoning=_as_reasoning(get("ULTIMIND_REASONING", "off")),
        price_input=max(0.0, _as_float(get("ULTIMIND_PRICE_INPUT", "1.4"), 1.4)),
        price_output=max(0.0, _as_float(get("ULTIMIND_PRICE_OUTPUT", "5.6"), 5.6)),
        price_cache_read=max(0.0, _as_float(get("ULTIMIND_PRICE_CACHE_READ", "0.028"), 0.028)),
        max_cost=max(0.01, _as_float(get("ULTIMIND_MAX_COST", "0.5"), 0.5)),
        vision_model=get("ULTIMIND_VISION_MODEL", "").strip() or "qwen/qwen3.8-omni-flash",
    )
