"""学习者参数与生成上限：规范化与校验（按图类型）。"""

from __future__ import annotations

from .config import get_settings
from .constants import (
    DEFAULT_MAX_COST,
    DEFAULT_MAX_NODES,
    GRAPH_TYPES,
    LEARNER_DEFAULTS,
    LEARNER_DETAILS,
    LEARNER_GOALS,
    LEARNER_STAGES,
)
from .errors import BadInput

MAX_KNOWN_CHARS = 600
MAX_METHODS_CHARS = 400


def normalize_learner_profile(profile, *, graph_type: str | None = None, strict: bool = True) -> dict:
    """把学习者参数规整为 {known, goal, detail, methods, stage}。

    strict=True 时非法取值抛 BadInput；问题类型 known 为空也阻止提交（不额外调用模型）。
    """
    data = profile if isinstance(profile, dict) else {}
    if profile is not None and not isinstance(profile, dict) and strict:
        raise BadInput("学习者参数格式不合法")

    def _text(key: str, limit: int) -> str:
        raw = data.get(key)
        return " ".join(str(raw or "").split())[:limit]

    known = _text("known", MAX_KNOWN_CHARS)
    methods = _text("methods", MAX_METHODS_CHARS)

    goal = str(data.get("goal") or "").strip() or LEARNER_DEFAULTS["goal"]
    if goal not in LEARNER_GOALS:
        if strict:
            raise BadInput(f"目标理解程度只能是：{'、'.join(LEARNER_GOALS)}")
        goal = LEARNER_DEFAULTS["goal"]

    detail = str(data.get("detail") or "").strip() or LEARNER_DEFAULTS["detail"]
    if detail not in LEARNER_DETAILS:
        if strict:
            raise BadInput(f"期望详细程度只能是：{'、'.join(LEARNER_DETAILS)}")
        detail = LEARNER_DEFAULTS["detail"]

    stage = str(data.get("stage") or "").strip()
    if stage == "不指定":
        stage = ""
    if stage not in LEARNER_STAGES:
        if strict:
            raise BadInput(f"学段只能是：{'、'.join(s for s in LEARNER_STAGES if s) or '不指定'}")
        stage = ""

    out = {"known": known, "goal": goal, "detail": detail, "methods": methods, "stage": stage}
    if graph_type == "question" and not known:
        if strict:
            raise BadInput(
                "问题类型需要填写「已有知识」（学习者知识边界），用于决定前置知识展开到哪一层；"
                "如果学习者没有特别基础，可填写「普通知识水平」。"
            )
    return out


def normalize_limits(limits, graph_type: str = "knowledge", *, strict: bool = True) -> dict:
    """规整生成规模 / 费用上限：{max_nodes, max_cost}。"""
    gtype = graph_type if graph_type in GRAPH_TYPES else "knowledge"
    data = limits if isinstance(limits, dict) else {}
    default_nodes = DEFAULT_MAX_NODES.get(gtype, 20)
    default_cost = float(get_settings().max_cost or DEFAULT_MAX_COST)

    raw_nodes = data.get("max_nodes")
    if raw_nodes in (None, ""):
        max_nodes = default_nodes
    else:
        try:
            max_nodes = int(raw_nodes)
        except (TypeError, ValueError):
            if strict:
                raise BadInput("概念数上限必须是正整数")
            max_nodes = default_nodes
        if max_nodes < 1 or max_nodes > 500:
            if strict:
                raise BadInput("概念数上限需在 1~500 之间")
            max_nodes = default_nodes

    raw_cost = data.get("max_cost")
    if raw_cost in (None, ""):
        max_cost = default_cost
    else:
        try:
            max_cost = float(raw_cost)
        except (TypeError, ValueError):
            if strict:
                raise BadInput("费用上限必须是数字")
            max_cost = default_cost
        if max_cost != max_cost or max_cost <= 0 or max_cost > 1000:
            if strict:
                raise BadInput("费用上限需为大于 0 且不超过 1000 的数字（单位：元）")
            max_cost = default_cost

    return {"max_nodes": int(max_nodes), "max_cost": round(float(max_cost), 6)}


def learner_brief(profile: dict | None, graph_type: str = "knowledge") -> str:
    """给提示词看的学习者参数说明。"""
    p = normalize_learner_profile(profile or {}, graph_type=None, strict=False)
    known = p["known"] or ("（未填写，按普通知识水平）" if graph_type != "question" else "（未填写）")
    lines = [
        "学习者参数：",
        f"- 已有知识：{known}",
        f"- 目标理解程度：{p['goal']}",
        f"- 期望详细程度：{p['detail']}",
        f"- 允许使用的方法：{p['methods'] or '（不限）'}",
        f"- 学段：{p['stage'] or '不指定'}",
    ]
    return "\n".join(lines)


def is_weak_foundation(profile: dict | None) -> bool:
    """根据 known 文本粗略判断基础强弱：弱基础 → 课程侧枝取上限，强基础 → 取下限。"""
    p = normalize_learner_profile(profile or {}, graph_type=None, strict=False)
    known = p["known"]
    if not known:
        return False
    weak_words = ("没学", "没接触", "没学过", "只学过", "只会", "只掌握", "小学", "零基础", "不熟悉", "刚开始")
    strong_words = ("熟练", "已学完", "已掌握", "精通", "很熟", "大学", "已学")
    if any(w in known for w in weak_words):
        return True
    if any(w in known for w in strong_words):
        return False
    return False
