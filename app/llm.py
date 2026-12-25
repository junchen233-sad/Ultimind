"""模型调用层：OpenAI 兼容的 /chat/completions，外加 mock 演示模式。"""

from __future__ import annotations

import base64
import json
import re
import threading
import time
from typing import Any, Iterator

import httpx

from . import mock_llm
from .config import get_settings


class LLMError(RuntimeError):
    """模型调用或返回解析失败。"""


class ReasoningUnsupported(LLMError):
    """显式指定的思考档位被服务商拒绝（HTTP 400）：不静默降级，明确报错并标记该档不可用。"""

    def __init__(self, level: str, message: str = "", body: str = ""):
        self.level = str(level or "")
        self.status = 400
        self.body = str(body or "")[:400]
        super().__init__(message or f"模型服务不支持思考强度「{self.level}」（HTTP 400）")


class BudgetExceeded(Exception):
    """生成任务的规模 / 费用上限已触线（暂停，不截断数据）。"""

    def __init__(self, info: dict):
        self.info = dict(info or {})
        super().__init__(self.info.get("message") or "已达到生成上限")


# 当前线程的用量收集器（导入任务用 start_usage/stop_usage 包住整个任务；其他调用无收集器时为空操作）
_usage_local = threading.local()
# 当前线程的费用 / 规模预算（导入任务用 set_budget/clear_budget 包住；每次调用前检查）
_budget_local = threading.local()


def start_usage() -> dict:
    """开始收集当前线程的模型用量（调用次数、prompt/completion/思考 token、缓存命中 token、费用）。"""
    acc = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "reasoning_tokens": 0, "cached_tokens": 0,
           "cost": 0.0, "reasoning_applied": True}
    _usage_local.acc = acc
    return acc


def stop_usage() -> dict:
    acc = getattr(_usage_local, "acc", None)
    _usage_local.acc = None
    return acc if isinstance(acc, dict) else {}


def peek_usage() -> dict:
    """查看当前线程正在收集的用量（不停止收集）。"""
    acc = getattr(_usage_local, "acc", None)
    return dict(acc) if isinstance(acc, dict) else {}


def start_usage_if_needed() -> bool:
    """当前线程没有用量收集器时启动一个（返回 True 表示由本次调用负责停止）；已有收集器则复用。"""
    if getattr(_usage_local, "acc", None) is None:
        start_usage()
        return True
    return False


def stop_usage_if_started(started: bool) -> dict:
    if started:
        return stop_usage()
    return {}


def estimate_tokens(text: str) -> int:
    """粗略估算 token 数：中文约 1.4 字/token（略保守，用于费用预估）。"""
    return max(1, int(len(text or "") / 1.4) + 1)


def cost_of_usage(u: dict, settings=None) -> float:
    """按价格表计算一次调用的费用（元）；provider 自带 cost 时优先用它。"""
    if not isinstance(u, dict):
        return 0.0
    raw_cost = u.get("cost")
    if raw_cost not in (None, ""):
        try:
            return round(float(raw_cost), 6)
        except (TypeError, ValueError):
            pass
    settings = settings or get_settings()
    pt = int(u.get("prompt_tokens") or 0)
    ct = int(u.get("completion_tokens") or 0)
    ptd = u.get("prompt_tokens_details") or {}
    cached = int(ptd.get("cached_tokens") or u.get("prompt_cache_hit_tokens") or 0)
    cached = max(0, min(cached, pt))
    cost = ((pt - cached) * settings.price_input + cached * settings.price_cache_read + ct * settings.price_output) / 1_000_000
    return round(cost, 6)


def _record_usage(u) -> None:
    acc = getattr(_usage_local, "acc", None)
    if not isinstance(u, dict):
        return
    cost = cost_of_usage(u)
    budget = getattr(_budget_local, "budget", None)
    if budget is not None:
        try:
            budget.after_usage(u, cost)
        except Exception:
            pass
    if not isinstance(acc, dict):
        return
    acc["calls"] = acc.get("calls", 0) + 1
    acc["prompt_tokens"] = acc.get("prompt_tokens", 0) + int(u.get("prompt_tokens") or 0)
    acc["completion_tokens"] = acc.get("completion_tokens", 0) + int(u.get("completion_tokens") or 0)
    ptd = u.get("prompt_tokens_details") or {}
    ctd = u.get("completion_tokens_details") or {}
    acc["reasoning_tokens"] = acc.get("reasoning_tokens", 0) + int(ctd.get("reasoning_tokens") or u.get("reasoning_tokens") or 0)
    acc["cached_tokens"] = acc.get("cached_tokens", 0) + int(ptd.get("cached_tokens") or u.get("prompt_cache_hit_tokens") or 0)
    acc["cost"] = round(float(acc.get("cost", 0.0)) + cost, 6)


def _mark_reasoning_dropped() -> None:
    acc = getattr(_usage_local, "acc", None)
    if isinstance(acc, dict):
        acc["reasoning_applied"] = False


class Budget:
    """一次生成任务的费用 / 节点数上限：每次模型调用前预估、调用后按实际用量累计。"""

    def __init__(self, *, max_cost: float, max_nodes: int | None = None, spent_base: float = 0.0,
                 node_counter=None, expected_completion: int = 1200):
        self.max_cost = float(max_cost)
        self.max_nodes = int(max_nodes) if max_nodes is not None else None
        self.spent = float(spent_base or 0.0)
        self.node_counter = node_counter
        self.expected_completion = int(expected_completion or 1200)

    def before_call(self, messages: list[dict], expected_completion: int | None = None) -> None:
        settings = get_settings()
        prompt_chars = sum(len(str(m.get("content") or "")) for m in messages)
        prompt_tokens = estimate_tokens("x" * prompt_chars)
        completion = int(expected_completion or self.expected_completion)
        est = (prompt_tokens * settings.price_input + completion * settings.price_output) / 1_000_000
        if self.spent + est > self.max_cost:
            raise BudgetExceeded({
                "reason": "cost",
                "spent": round(self.spent, 4),
                "cap": self.max_cost,
                "estimated": round(est, 4),
                "message": f"预计费用将超过上限（已用 ¥{self.spent:.4f}，上限 ¥{self.max_cost:.4f}）",
            })
        if self.max_nodes is not None and self.node_counter is not None:
            try:
                nodes = int(self.node_counter() or 0)
            except Exception:
                nodes = 0
            if nodes >= self.max_nodes:
                raise BudgetExceeded({
                    "reason": "nodes",
                    "nodes": nodes,
                    "cap": self.max_nodes,
                    "spent": round(self.spent, 4),
                    "message": f"概念数已达到上限（{nodes}/{self.max_nodes}）",
                })

    def after_usage(self, u: dict, cost: float) -> None:
        self.spent = round(self.spent + float(cost or 0.0), 6)


def set_budget(budget: Budget | None) -> None:
    _budget_local.budget = budget


def clear_budget() -> None:
    _budget_local.budget = None


def current_budget() -> Budget | None:
    return getattr(_budget_local, "budget", None)


def _budget_before(messages: list[dict], expected_completion: int | None = None) -> None:
    budget = getattr(_budget_local, "budget", None)
    if budget is not None:
        budget.before_call(messages, expected_completion)


def _mock_usage(messages: list[dict], text: str) -> dict:
    """演示模式没有真实 usage：按文本长度合成一份，便于统计与费用上限测试。"""
    prompt_chars = sum(len(str(m.get("content") or "")) for m in messages)
    return {
        "prompt_tokens": estimate_tokens("x" * prompt_chars),
        "completion_tokens": estimate_tokens(text),
    }


def _apply_reasoning(payload: dict, settings) -> None:
    """按 ULTIMIND_REASONING 设置思考强度：off=传 reasoning_effort:"none" 关闭思考（默认，省 token/降延迟），
    auto=不传（用服务商默认），low/medium/high=对应强度。服务商不支持该字段返回 400 时调用方会自动去掉重试。"""
    mode = (getattr(settings, "reasoning", "off") or "off").strip().lower()
    if mode == "off":
        payload["reasoning_effort"] = "none"
    elif mode in ("low", "medium", "high"):
        payload["reasoning_effort"] = mode


def _apply_explicit_reasoning(payload: dict, reasoning: str | None) -> str | None:
    """显式指定的思考档位（解题面板等）：off → reasoning_effort:"none"，low/medium/high → 对应值；
    None / auto → 不处理（沿用全局 ULTIMIND_REASONING）。返回生效的档位，未显式指定返回 None。"""
    if reasoning is None:
        return None
    level = str(reasoning).strip().lower()
    if level not in ("off", "low", "medium", "high"):
        return None
    payload["reasoning_effort"] = "none" if level == "off" else level
    return level


def _reasoning_unsupported(level: str, body: str) -> ReasoningUnsupported:
    from .constants import REASONING_LEVEL_LABELS

    label = REASONING_LEVEL_LABELS.get(level, level)
    return ReasoningUnsupported(
        level,
        f"模型服务不支持思考强度「{label}」（HTTP 400）：{_snippet(body)}",
        body,
    )


def active_model(role: str = "main") -> str:
    """当前生效的模型名：role='main' 生成脑图（抽取/合并），role='chain' 思维链与因果推导。"""
    settings = get_settings()
    if settings.mock:
        return "mock"
    return settings.chain_model if role == "chain" else settings.model


def chat(messages: list[dict[str, str]], *, json_mode: bool = False, temperature: float = 0.2,
         model: str | None = None, kind: str | None = None, expected_completion: int | None = None,
         reasoning: str | None = None) -> str:
    """发一次对话补全，返回助手文本。mock 模式下交给 mock_llm。model 为空时用配置的生成脑图模型。

    kind：提示 mock_llm 按任务类型分派离线模板（classify / skeleton / chunk / consolidate / solution …）。
    reasoning：显式思考档位（off/low/medium/high）。显式档位遇到 400 不静默降级，抛 ReasoningUnsupported；
    未传（None）时沿用全局 ULTIMIND_REASONING，400 时仍按旧逻辑去掉 reasoning_effort 重试。
    """
    settings = get_settings()
    _budget_before(messages, expected_completion)
    if settings.mock:
        try:
            text = mock_llm.chat(messages, kind=kind)
        except RuntimeError as exc:
            raise LLMError(str(exc)) from exc
        _record_usage(_mock_usage(messages, text))
        return text

    if not settings.api_key:
        raise LLMError(
            "未配置 API Key：请在 ultimind/.env 中设置 ULTIMIND_API_KEY；"
            "或者把 ULTIMIND_MOCK 设为 1 使用演示模式"
        )

    url = f"{settings.base_url}/chat/completions"
    headers = {
        "Authorization": f"Bearer {settings.api_key}",
        "Content-Type": "application/json",
    }
    payload: dict[str, Any] = {
        "model": model or settings.model,
        "messages": messages,
        "temperature": temperature,
        "stream": False,
    }
    if json_mode:
        payload["response_format"] = {"type": "json_object"}
    explicit_level = _apply_explicit_reasoning(payload, reasoning)
    if explicit_level is None:
        _apply_reasoning(payload, settings)

    try:
        with httpx.Client(timeout=httpx.Timeout(180.0, connect=20.0)) as client:
            response = client.post(url, headers=headers, json=payload)
            # 少数服务商不支持 response_format 或 reasoning_effort：去掉后各重试一次
            for _ in range(3):
                if response.status_code != 400:
                    break
                if "response_format" in payload:
                    payload.pop("response_format", None)
                elif "reasoning_effort" in payload:
                    if explicit_level is not None:
                        # 显式档位：不静默降级，明确报错（调用方据此把该档标为不可用）
                        raise _reasoning_unsupported(explicit_level, response.text)
                    payload.pop("reasoning_effort", None)
                    _mark_reasoning_dropped()
                else:
                    break
                response = client.post(url, headers=headers, json=payload)
    except httpx.HTTPError as exc:
        raise LLMError(f"无法连接模型服务（{settings.base_url}）：{exc}") from exc

    if response.status_code >= 400:
        raise LLMError(f"模型服务返回错误（HTTP {response.status_code}）：{_snippet(response.text)}")

    try:
        data = response.json()
        content = data["choices"][0]["message"]["content"]
    except Exception as exc:
        raise LLMError(f"模型返回格式异常：{_snippet(response.text)}") from exc
    _record_usage(data.get("usage"))
    if not isinstance(content, str) or not content.strip():
        raise LLMError("模型返回了空内容，请稍后重试")
    return content


def vision_ocr(data: bytes, mime: str, prompt: str, *, model: str | None = None) -> str:
    """图片文字识别（OCR）：把图片字节发给多模态视觉模型，返回识别出的纯文本。

    - 模型默认取配置里的 ULTIMIND_VISION_MODEL（默认 qwen/qwen3.8-omni-flash），可用 model 覆盖；
    - mock 模式不访问网络，返回 mock_llm 的内置识别文本（kind='image_ocr'）。
    """
    settings = get_settings()
    if settings.mock:
        messages = [{"role": "user", "content": prompt}]
        text = mock_llm.chat(messages, kind="image_ocr")
        _record_usage(_mock_usage(messages, text))
        return text
    if not settings.api_key:
        raise LLMError(
            "未配置 API Key：请在 ultimind/.env 中设置 ULTIMIND_API_KEY；"
            "或者把 ULTIMIND_MOCK 设为 1 使用演示模式"
        )

    b64 = base64.b64encode(data).decode("ascii")
    payload: dict[str, Any] = {
        "model": model or settings.vision_model,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
                ],
            }
        ],
        "temperature": 0.0,
        "stream": False,
    }
    url = f"{settings.base_url}/chat/completions"
    headers = {
        "Authorization": f"Bearer {settings.api_key}",
        "Content-Type": "application/json",
    }
    try:
        with httpx.Client(timeout=httpx.Timeout(180.0, connect=20.0)) as client:
            response = client.post(url, headers=headers, json=payload)
    except httpx.HTTPError as exc:
        raise LLMError(f"无法连接模型服务（{settings.base_url}）：{exc}") from exc
    if response.status_code >= 400:
        raise LLMError(f"模型服务返回错误（HTTP {response.status_code}）：{_snippet(response.text)}")

    try:
        data = response.json()
        content = data["choices"][0]["message"]["content"]
    except Exception as exc:
        raise LLMError(f"模型返回格式异常：{_snippet(response.text)}") from exc
    # 少数兼容接口会把多模态返回的 content 包成 [{"type": "text", "text": "..."}]
    if isinstance(content, list):
        content = "".join(str(part.get("text") or "") for part in content if isinstance(part, dict))
    _record_usage(data.get("usage"))
    if not isinstance(content, str) or not content.strip():
        raise LLMError("模型返回了空内容，请稍后重试")
    return content.strip()


def stream_chat(messages: list[dict[str, str]], *, json_mode: bool = False, temperature: float = 0.2,
                model: str | None = None, kind: str | None = None,
                expected_completion: int | None = None,
                reasoning: str | None = None) -> Iterator[str]:
    """流式对话补全：逐段产出助手文本增量（生成器）。

    - 与 chat 相同的请求体，额外带 stream=true；只产出 delta.content（推理模型的 reasoning_content 不输出）；
    - 少数服务商忽略 stream 直接返回整段 JSON 时，退化为一次性产出完整 content；
    - 400 且启用了 json_mode 时，去掉 response_format 重试一次（与 chat 的降级逻辑一致）；
    - 显式 reasoning 档位遇到 400 不静默降级，抛 ReasoningUnsupported；
    - mock 模式：把离线模板结果按小块产出，让演示模式也能看到逐字效果。
    """
    settings = get_settings()
    _budget_before(messages, expected_completion)
    if settings.mock:
        try:
            text = mock_llm.chat(messages, kind=kind)
        except RuntimeError as exc:
            raise LLMError(str(exc)) from exc
        _record_usage(_mock_usage(messages, text))
        for i in range(0, len(text), 6):
            yield text[i:i + 6]
            time.sleep(0.01)
        return

    if not settings.api_key:
        raise LLMError(
            "未配置 API Key：请在 ultimind/.env 中设置 ULTIMIND_API_KEY；"
            "或者把 ULTIMIND_MOCK 设为 1 使用演示模式"
        )

    url = f"{settings.base_url}/chat/completions"
    headers = {
        "Authorization": f"Bearer {settings.api_key}",
        "Content-Type": "application/json",
    }
    payload: dict[str, Any] = {
        "model": model or settings.model,
        "messages": messages,
        "temperature": temperature,
        "stream": True,
    }
    if json_mode:
        payload["response_format"] = {"type": "json_object"}
    explicit_level = _apply_explicit_reasoning(payload, reasoning)
    if explicit_level is None:
        _apply_reasoning(payload, settings)

    timeout = httpx.Timeout(180.0, connect=20.0)
    try:
        with httpx.Client(timeout=timeout) as client:
            for attempt in range(3):
                with client.stream("POST", url, headers=headers, json=payload) as response:
                    if response.status_code == 400:
                        # 少数服务商不支持 response_format 或 reasoning_effort：读掉响应体后去掉对应字段重试
                        body_text = response.read().decode("utf-8", "replace")
                        if "response_format" in payload:
                            payload.pop("response_format", None)
                            continue
                        if "reasoning_effort" in payload:
                            if explicit_level is not None:
                                raise _reasoning_unsupported(explicit_level, body_text)
                            payload.pop("reasoning_effort", None)
                            _mark_reasoning_dropped()
                            continue
                        raise LLMError(f"模型服务返回错误（HTTP 400）：{_snippet(body_text)}")
                    if response.status_code >= 400:
                        body = response.read().decode("utf-8", "replace")
                        raise LLMError(f"模型服务返回错误（HTTP {response.status_code}）：{_snippet(body)}")

                    content_type = (response.headers.get("content-type") or "").lower()
                    if "text/event-stream" not in content_type:
                        # 服务端忽略了 stream：按普通 JSON 响应处理
                        raw = response.read().decode("utf-8", "replace")
                        try:
                            data = json.loads(raw)
                            content = data["choices"][0]["message"]["content"]
                        except Exception as exc:
                            raise LLMError(f"模型返回格式异常：{_snippet(raw)}") from exc
                        _record_usage(data.get("usage"))
                        if not isinstance(content, str) or not content.strip():
                            raise LLMError("模型返回了空内容，请稍后重试")
                        yield content
                        return

                    got_any = False
                    for line in response.iter_lines():
                        if not line:
                            continue
                        line = line.strip()
                        if not line.startswith("data:"):
                            continue
                        data_str = line[5:].strip()
                        if data_str == "[DONE]":
                            break
                        try:
                            chunk = json.loads(data_str)
                        except json.JSONDecodeError:
                            continue
                        if chunk.get("usage"):
                            _record_usage(chunk.get("usage"))
                        choices = chunk.get("choices") or []
                        if not choices:
                            continue
                        delta = choices[0].get("delta") or {}
                        piece = delta.get("content")
                        if isinstance(piece, str) and piece:
                            got_any = True
                            yield piece
                    if not got_any:
                        raise LLMError("模型返回了空内容，请稍后重试")
                    return
    except httpx.HTTPError as exc:
        raise LLMError(f"无法连接模型服务（{settings.base_url}）：{exc}") from exc


# 模型在 JSON 字符串里写 LaTeX 时经常只写一个反斜杠（如 "\frac"）。
# json.loads 会把 \f、\b、\n、\r、\t 当成控制字符转义，导致 “\frac” 变成换页符 + “rac”。
# 下面这些以 b/f/n/r/t 开头、但同时是合法 JSON 转义首字母的 LaTeX 命令，需要按字面反斜杠处理。
_LATEX_ESCAPE_COMMANDS = {
    # b
    "bar", "backslash", "because", "begin", "beta", "between", "bf", "big", "bigcap", "bigcup",
    "biggl", "bigg", "biggr", "bigl", "bigodot", "bigoplus", "bigotimes", "bigr", "bigsqcup",
    "biguplus", "bigvee", "bigwedge", "binom", "bm", "boldsymbol", "bot", "boxed", "brace",
    "brack", "breve", "bullet",
    # f
    "fbox", "fcolorbox", "flat", "footnotesize", "forall", "frac", "frown",
    # n
    "nabla", "natural", "nearrow", "neg", "ne", "neq", "newline", "nexists", "ngeq", "ngtr",
    "ni", "nleftarrow", "nleftrightarrow", "nleq", "nless", "nmid", "nmodels", "nnot", "not",
    "notin", "nparallel", "nrightarrow", "nRightarrow", "nsim", "nsubseteq", "nsupseteq", "nu",
    "nvdash", "nwarrow",
    # r
    "raise", "rangle", "rbrace", "rbrack", "rceil", "ref", "renewcommand", "require", "restriction",
    "rho", "right", "rightarrow", "rightleftharpoons", "rightrightarrows", "risingdotseq", "rlap",
    "rm", "root", "round", "rule", "rvert", "rVert",
    # t
    "tag", "tan", "tanh", "tau", "text", "theta", "times", "textbf", "textcircled", "textcolor", "textit",
    "textnormal", "textrm", "textsf", "textstyle", "texttt", "tfrac", "therefore", "thickspace",
    "thinspace", "tilde", "tiny", "to", "today", "top", "triangle", "triangledown", "triangleleft",
    "triangleq", "triangleright", "tt", "ttfamily",
}


def _protect_latex_escapes(raw: str) -> str:
    r"""在 json.loads 之前保护 JSON 字符串里的 LaTeX 单反斜杠转义。

    - 已是合法 JSON 的 \\、\"、\/、合法 \uXXXX 原样保留；
    - \frac、\textbf、\neq 等以 b/f/n/r/t 开头的 LaTeX 命令按字面反斜杠处理；
    - 其他非法 JSON 转义（如 \alpha、\sqrt）补成字面反斜杠，避免解析失败。
    """
    out: list[str] = []
    i = 0
    n = len(raw)
    in_str = False
    hexdigits = "0123456789abcdefABCDEF"
    while i < n:
        ch = raw[i]
        if not in_str:
            out.append(ch)
            if ch == '"':
                in_str = True
            i += 1
            continue
        if ch == '"':
            in_str = False
            out.append(ch)
            i += 1
            continue
        if ch != "\\":
            out.append(ch)
            i += 1
            continue
        if i + 1 >= n:
            out.append(ch)
            i += 1
            continue
        nxt = raw[i + 1]
        if nxt in "\\\"/":
            out.append(ch)
            out.append(nxt)
            i += 2
            continue
        if nxt == "u":
            hexpart = raw[i + 2 : i + 6]
            if len(hexpart) == 4 and all(c in hexdigits for c in hexpart):
                out.append(ch)
                out.append(nxt)
                out.append(hexpart)
                i += 6
            else:
                out.append("\\\\")
                out.append("u")
                i += 2
            continue
        if nxt in "bfnrt":
            j = i + 1
            while j < n and raw[j].isascii() and raw[j].isalpha():
                j += 1
            word = raw[i + 1 : j]
            if word in _LATEX_ESCAPE_COMMANDS:
                out.append("\\\\")
                out.append(nxt)
                i += 2
                continue
            out.append(ch)
            out.append(nxt)
            i += 2
            continue
        # 非法的 JSON 转义（如 \alpha、\cdot）：补一个反斜杠让它成为字面量
        out.append("\\\\")
        out.append(nxt)
        i += 2
    return "".join(out)


def parse_json_object(text: str) -> dict:
    """从模型输出中稳健地取出一个 JSON 对象（容忍 ```json 围栏、前后闲话与 LaTeX 单反斜杠）。"""
    cleaned = text.strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    candidates = [cleaned]
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start != -1 and end > start:
        candidates.append(cleaned[start : end + 1])
    last_exc: json.JSONDecodeError | None = None
    for candidate in candidates:
        try:
            obj = json.loads(_protect_latex_escapes(candidate))
        except json.JSONDecodeError as exc:
            last_exc = exc
            continue
        if not isinstance(obj, dict):
            raise ValueError("JSON 顶层必须是对象")
        return obj
    if last_exc is None or (start == -1 or end <= start):
        raise ValueError("响应中找不到 JSON 对象")
    raise ValueError(f"JSON 解析失败：{last_exc.msg}") from last_exc


def _snippet(text: str, limit: int = 300) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    return text[:limit] + ("…" if len(text) > limit else "")
