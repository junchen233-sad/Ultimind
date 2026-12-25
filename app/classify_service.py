"""资料类型自动分类（knowledge 知识点 / course 课程 / question 问题）。

输出：{graph_type, label, confidence, evidence:[{quote, reason}], mixed, alternatives, source, reason}
- 规则启发式（标题 / 正文关键词）先给出判断与原文依据；
- 非演示模式再调用一次轻量模型（短输出）融合，模型失败自动回退规则结果；
- 只做判断与依据展示，不创建任务、不抽取（未确认前由导入门禁拦住）。
"""

from __future__ import annotations

import re

from . import llm
from .config import get_settings
from .constants import GRAPH_TYPES, GRAPH_TYPE_LABELS
from .errors import BadInput

CLASSIFY_SYSTEM_PROMPT = """你是资料类型分类助手。阅读用户给出的资料标题与正文摘录，判断它最适合生成哪一种学习脑图：
- knowledge（知识点）：概念、定义、原理、机制、分类等知识讲解型笔记；
- course（课程）：有章节 / 课时 / 学习目标 / 例题练习等教学结构的讲义或课程文稿，存在清晰的学习先后顺序；
- question（问题）：以一道题目（求 / 证明 / 计算 / 解答，常带参考答案）为核心的题目材料。

只输出一个 JSON 对象，不要任何额外文字：
{"graph_type":"knowledge|course|question","confidence":0.0,"evidence":[{"quote":"从资料原文逐字摘录的短句（不超过 40 字）","reason":"为什么它支持该类型"}],"mixed":false,"alternatives":["其他可能的类型"],"reason":"一句话判断理由"}
要求：evidence 必须逐字摘自用户给出的资料原文（1~3 条），不得改写或编造；mixed=true 表示资料同时明显包含两种以上类型的特征（如既有课程章节又有完整题目与答案）。"""

# 关键词特征（出现次数计分；标题命中权重 ×3）
_COURSE_WORDS = [
    "学习目标", "教学目标", "教学重点", "教学难点", "重点难点", "例题", "练习", "习题", "课时",
    "单元", "本章", "本节", "第1章", "第2章", "第3章", "课程", "讲义", "教案", "课堂", "同学们",
    "导入", "新课", "小结", "作业", "知识点", "一次函数", "函数的概念", "正比例函数",
]
_QUESTION_WORDS = [
    "求", "求证", "证明", "计算", "解答", "已知", "设", "解：", "答案", "参考答案", "选择题",
    "填空题", "判断题", "题目", "试求", "下列", "正确的是", "的值", "等于多少", "极限", "lim",
]
_KNOWLEDGE_WORDS = [
    "概念", "定义", "原理", "机制", "分类", "特点", "性质", "是指", "包括", "组成", "称为",
    "所谓", "理论", "模型", "效应", "规律", "结构", "功能", "过程", "影响", "因素", "关系",
]
_COURSE_STRUCT = re.compile(r"第\s*[一二三四五六七八九十百\d]+\s*[章节课时讲单元]")
_SENT_SPLIT = re.compile(r"(?<=[。！？!?；;\n])")
_WS = re.compile(r"\s+")


def _count_hits(text: str, words: list[str]) -> tuple[int, list[tuple[str, str]]]:
    hits: list[tuple[str, str]] = []
    score = 0
    for w in words:
        cnt = text.count(w)
        if cnt:
            score += cnt
            hits.append((w, f"出现「{w}」{cnt} 次"))
    m = _COURSE_STRUCT.findall(text)
    if m:
        score += len(m) * 2
        hits.append((m[0], f"出现章节/课时结构「{m[0]}」"))
    return score, hits


def _find_quotes(text: str, keywords: list[str], limit: int = 2) -> list[dict]:
    """从原文里挑出包含关键词的句子作为依据引文（逐字摘录）。"""
    out: list[dict] = []
    seen: set[str] = set()
    for sent in _SENT_SPLIT.split(text):
        s = _WS.sub(" ", sent).strip()
        if not s:
            continue
        matched = next((w for w in keywords if w and w in s), None)
        if not matched:
            continue
        quote = s[:60].strip()
        if not quote or quote in seen:
            continue
        seen.add(quote)
        out.append({"quote": quote, "reason": f"原文包含「{matched}」等特征表述"})
        if len(out) >= limit:
            break
    return out


def _headings(text: str, limit: int = 6) -> str:
    lines = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#") or re.match(r"^第\s*[一二三四五六七八九十百\d]+\s*[章节课时讲单元]", line):
            lines.append(line.lstrip("#").strip()[:60])
        if len(lines) >= limit:
            break
    return "；".join(lines)


def rule_classify(title: str, text: str) -> dict:
    """纯规则分类（确定性）：返回完整分类结果。"""
    title = str(title or "").strip()
    text = str(text or "").strip()
    body = text[:6000]
    s_course, h_course = _count_hits(title + " " + body, _COURSE_WORDS)
    s_question, h_question = _count_hits(title + " " + body, _QUESTION_WORDS)
    s_knowledge, h_knowledge = _count_hits(title + " " + body, _KNOWLEDGE_WORDS)
    # 标题命中加权
    for word in _COURSE_WORDS:
        if word in title:
            s_course += 3
    for word in _QUESTION_WORDS:
        if word in title:
            s_question += 3
    for word in _KNOWLEDGE_WORDS:
        if word in title:
            s_knowledge += 3

    scores = {"course": s_course, "question": s_question, "knowledge": s_knowledge}
    order = sorted(scores.items(), key=lambda kv: (-kv[1], GRAPH_TYPES.index(kv[0])))
    top_type, top_score = order[0]
    second_type, second_score = order[1]
    total = sum(scores.values())
    if total <= 0:
        top_type, top_score, second_type, second_score = "knowledge", 0, "question", 0
        confidence = 0.3
        reason = "未发现明显类型特征，默认按知识点处理，可手动修改"
    else:
        confidence = round(min(0.95, max(0.35, top_score / total)), 2)
        reason = f"「{GRAPH_TYPE_LABELS[top_type]}」特征得分最高（{top_score}），其次为「{GRAPH_TYPE_LABELS.get(second_type, second_type)}」（{second_score}）"

    # 混合判断：前两名都较强且差距不大
    mixed = bool(second_score >= 3 and top_score > 0 and second_score >= top_score * 0.6)
    alternatives = []
    if second_score > 0:
        alternatives.append(second_type)
    if order[2][1] > 0 and order[2][0] not in alternatives:
        alternatives.append(order[2][0])

    kw = {"course": _COURSE_WORDS, "question": _QUESTION_WORDS, "knowledge": _KNOWLEDGE_WORDS}[top_type]
    evidence = _find_quotes(body, kw, limit=2)
    if not evidence:
        # 标题里命中：用标题作依据
        if title:
            evidence = [{"quote": title[:60], "reason": f"标题含「{GRAPH_TYPE_LABELS[top_type]}」相关特征"}]
        else:
            first = _WS.sub(" ", body[:50]).strip()
            if first:
                evidence = [{"quote": first, "reason": "资料正文摘录"}]
    if mixed:
        sec_kw = {"course": _COURSE_WORDS, "question": _QUESTION_WORDS, "knowledge": _KNOWLEDGE_WORDS}[second_type]
        evidence.extend(q for q in _find_quotes(body, sec_kw, limit=1) if q not in evidence)

    return {
        "graph_type": top_type,
        "label": GRAPH_TYPE_LABELS[top_type],
        "confidence": confidence,
        "evidence": evidence[:4],
        "mixed": mixed,
        "alternatives": alternatives,
        "source": "rule",
        "reason": reason,
        "scores": scores,
    }


def _llm_classify(title: str, text: str) -> dict | None:
    """轻量模型分类；失败或结果非法返回 None（由调用方回退规则结果）。"""
    excerpt = text[:1200]
    headings = _headings(text)
    user = f"资料标题：{title or '未命名'}\n"
    if headings:
        user += f"段落标题：{headings}\n"
    user += f"正文摘录：\n{excerpt}\n\n请判断资料类型并只输出 JSON。"
    try:
        raw = llm.chat(
            [
                {"role": "system", "content": CLASSIFY_SYSTEM_PROMPT},
                {"role": "user", "content": user},
            ],
            json_mode=True,
            temperature=0.0,
            kind="classify",
            expected_completion=220,
        )
        data = llm.parse_json_object(raw)
    except Exception:
        return None
    gtype = str(data.get("graph_type") or "").strip().lower()
    if gtype not in GRAPH_TYPES:
        return None
    try:
        conf = float(data.get("confidence") or 0.6)
    except (TypeError, ValueError):
        conf = 0.6
    conf = round(min(0.99, max(0.0, conf)), 2)
    ev_items: list[dict] = []
    for item in data.get("evidence") or []:
        if not isinstance(item, dict):
            continue
        quote = _WS.sub(" ", str(item.get("quote") or "")).strip()[:60]
        if not quote:
            continue
        # 依据必须能在原文（或标题）里找到，避免模型编造依据
        if quote not in text and quote not in title and _WS.sub("", quote) not in _WS.sub("", text):
            continue
        ev_items.append({"quote": quote, "reason": str(item.get("reason") or "").strip()[:80] or "模型判断依据"})
        if len(ev_items) >= 3:
            break
    alts = [a for a in (data.get("alternatives") or []) if a in GRAPH_TYPES and a != gtype]
    return {
        "graph_type": gtype,
        "label": GRAPH_TYPE_LABELS[gtype],
        "confidence": conf,
        "evidence": ev_items,
        "mixed": bool(data.get("mixed")),
        "alternatives": alts[:2],
        "source": "llm",
        "reason": str(data.get("reason") or "").strip()[:160] or f"模型判断为「{GRAPH_TYPE_LABELS[gtype]}」",
    }


def classify(title: str, text: str) -> dict:
    """分类入口：规则 + 轻量模型融合；演示模式只用规则。"""
    title = str(title or "").strip()
    text = str(text or "").strip()
    if not text:
        raise BadInput("没有可分类的文本内容")
    rule = rule_classify(title, text)
    settings = get_settings()
    if settings.mock or not settings.api_key:
        result = dict(rule)
        result["source"] = "rule" if not settings.mock else "mock"
        return result
    llm_res = _llm_classify(title, text)
    if llm_res is None:
        return rule
    # 融合：模型结果为主；若模型与规则一致则提高置信度，不一致则取较低置信度并保留规则提示
    merged = dict(llm_res)
    if llm_res["graph_type"] == rule["graph_type"]:
        merged["confidence"] = round(min(0.99, max(llm_res["confidence"], rule["confidence"]) + 0.05), 2)
        if not merged["evidence"]:
            merged["evidence"] = rule["evidence"]
        merged["source"] = "hybrid"
    else:
        merged["confidence"] = round(min(llm_res["confidence"], 0.75), 2)
        merged["source"] = "llm"
        merged["rule_suggestion"] = rule["graph_type"]
    if not merged.get("evidence"):
        merged["evidence"] = rule["evidence"]
    if not merged.get("alternatives"):
        merged["alternatives"] = [t for t in ([rule["graph_type"]] + list(rule.get("alternatives") or []))
                                  if t != merged["graph_type"]][:2]
    return merged
