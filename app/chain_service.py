"""按需生成的讲解服务（全部落库缓存，同一条关系不重复消耗 token）。

- 思维链 thought_chains：任意关系都可以展开，讲清“两端各自是什么 → 为什么有这条关系 → 放回语境”。
- 因果推导 causal_analyses：仅 causal 关系。高亮范围 = 该关系 source 的全部因果祖先 + source + target，
  也就是“前置概念 → source → target”这条因果路径；由模型生成一步步的推导说明。

缓存表均以 relation_id 为主键；force=True 时重新生成并覆盖。
"""

from __future__ import annotations

import json
import sqlite3
from collections import deque

from . import llm
from .config import get_settings
from .constants import RELATION_TYPES
from .db import get_db, now_iso
from .errors import BadInput, NotFound


def _chain_model() -> str | None:
    """思维链 / 因果推导使用的模型（设置里的「思维链模型」；mock 模式不参与调用）。"""
    settings = get_settings()
    return None if settings.mock else settings.chain_model

THOUGHT_CHAIN_SYSTEM_PROMPT = (
    "你是一位擅长深度学习的辅导者，专门把概念之间隐含的推理链条讲清楚。请用中文输出，只输出一个 JSON 对象。"
)
CAUSAL_SYSTEM_PROMPT = (
    "你是一位擅长因果推理与教学的辅导者，能把一组概念之间的因果关系讲成一条步步相接的推导链。"
    "请用中文输出，只输出一个 JSON 对象。"
)


# ---------------------------------------------------------------- 思维链

def get_thought_chain(relation_id: int, force: bool = False) -> dict:
    with get_db() as conn:
        relation = conn.execute("SELECT * FROM relations WHERE id = ?", (relation_id,)).fetchone()
        if relation is None:
            raise NotFound("关系不存在")
        if not force:
            cached = conn.execute(
                "SELECT content, model FROM thought_chains WHERE relation_id = ?", (relation_id,)
            ).fetchone()
            if cached is not None:
                return {
                    "relation_id": relation_id,
                    "cached": True,
                    "model": cached["model"],
                    "chain": _safe_chain(cached["content"]),
                    "raw": cached["content"],
                }

        source = _concept_brief(conn, relation["source_id"])
        target = _concept_brief(conn, relation["target_id"])
        meta = RELATION_TYPES.get(relation["type"], {"label": relation["type"]})
        user_prompt = _thought_chain_prompt(relation, source, target, meta)

        raw = llm.chat(
            [
                {"role": "system", "content": THOUGHT_CHAIN_SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
            json_mode=True,
            temperature=0.3,
            model=_chain_model(),
        )
        chain, content = _parse_chain_payload(raw)
        model = llm.active_model("chain")
        conn.execute(
            """INSERT INTO thought_chains(relation_id, content, model, created_at) VALUES (?, ?, ?, ?)
               ON CONFLICT(relation_id) DO UPDATE SET
                   content = excluded.content, model = excluded.model, created_at = excluded.created_at""",
            (relation_id, content, model, now_iso()),
        )
        return {"relation_id": relation_id, "cached": False, "model": model, "chain": chain, "raw": raw}


def stream_thought_chain(relation_id: int, force: bool = False):
    """流式版思维链：产出事件 start → delta* → done（或 error 由路由层包装）。

    缓存命中（且非 force）时直接产出一个 done 事件；生成完成后与同步版一样落库缓存。
    """
    with get_db() as conn:
        relation = conn.execute("SELECT * FROM relations WHERE id = ?", (relation_id,)).fetchone()
        if relation is None:
            raise NotFound("关系不存在")
        if not force:
            cached = conn.execute(
                "SELECT content, model FROM thought_chains WHERE relation_id = ?", (relation_id,)
            ).fetchone()
            if cached is not None:
                yield {
                    "type": "done",
                    "data": {
                        "relation_id": relation_id,
                        "cached": True,
                        "model": cached["model"],
                        "chain": _safe_chain(cached["content"]),
                        "raw": cached["content"],
                    },
                }
                return
        source = _concept_brief(conn, relation["source_id"])
        target = _concept_brief(conn, relation["target_id"])
        meta = RELATION_TYPES.get(relation["type"], {"label": relation["type"]})
        user_prompt = _thought_chain_prompt(relation, source, target, meta)

    model = llm.active_model("chain")
    yield {"type": "start", "model": model, "cached": False}
    parts: list[str] = []
    for piece in llm.stream_chat(
        [
            {"role": "system", "content": THOUGHT_CHAIN_SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ],
        json_mode=True,
        temperature=0.3,
        model=_chain_model(),
    ):
        parts.append(piece)
        yield {"type": "delta", "text": piece}
    raw = "".join(parts)
    chain, content = _parse_chain_payload(raw)
    with get_db() as conn:
        # 流式期间关系可能已被删除：存在才写缓存
        if conn.execute("SELECT 1 FROM relations WHERE id = ?", (relation_id,)).fetchone() is not None:
            conn.execute(
                """INSERT INTO thought_chains(relation_id, content, model, created_at) VALUES (?, ?, ?, ?)
                   ON CONFLICT(relation_id) DO UPDATE SET
                       content = excluded.content, model = excluded.model, created_at = excluded.created_at""",
                (relation_id, content, model, now_iso()),
            )
    yield {
        "type": "done",
        "data": {"relation_id": relation_id, "cached": False, "model": model, "chain": chain, "raw": raw},
    }


def _thought_chain_prompt(relation, source: dict, target: dict, meta: dict) -> str:
    skind = str(source.get("node_kind") or "concept")
    tkind = str(target.get("node_kind") or "concept")
    rtype = str(relation["type"] or "")
    label = meta.get("label", rtype)
    # 新问题图三类专属提示词：下一步骤（步骤→步骤）、条件与步骤（步骤→条件）、推导（条件→条件）
    if rtype == "step_next" and skind == "step" and tkind == "step":
        focus = (
            "这条关系是「下一步骤」：请重点回答**为什么能想到下一步**——上一步得到了什么中间结果/结构，"
            "这个结果如何自然触发下一步的动作；不要只复述两步各自在做什么。"
        )
    elif rtype == "step_uses" and skind == "step" and tkind == "condition":
        focus = (
            "这条关系是「条件与步骤」：请重点回答**为什么由这个条件想到这一步**——条件的哪个特征、数值或结构"
            "提示了这一步的操作；不要只把条件和步骤分别解释一遍。"
        )
    elif rtype == "derives" and skind == "condition" and tkind == "condition":
        focus = (
            "这条关系是「条件与条件之间的推导」：请重点回答**为什么能由这个条件看出或推出那个条件**——"
            "从前提到结论的推理桥梁是什么，每一步依据了哪条性质或运算。"
        )
    else:
        focus = (
            "请展开这条关系的思维链，从“两端各自在说什么”逐步推进到“为什么会有这条关系”“它在整体理解中起什么作用”。"
        )
    source_full = f"\n{source['name']} 的完整内容：{source.get('full_text') or '（暂无）'}" if source.get("full_text") else ""
    target_full = f"\n{target['name']} 的完整内容：{target.get('full_text') or '（暂无）'}" if target.get("full_text") else ""
    return f"""关系：{source['name']} —[{label}]→ {target['name']}
{source['name']} 的解释：{source['definition'] or '（暂无）'}
{source['name']} 的语境：{source['context'] or '（暂无）'}{source_full}
{target['name']} 的解释：{target['definition'] or '（暂无）'}
{target['name']} 的语境：{target['context'] or '（暂无）'}{target_full}
抽取时记录的关联说明：{relation['explanation'] or '（暂无）'}

{focus}
请严格输出如下结构的 JSON：
{{
  "gist": "一句话点明这条关系的核心",
  "steps": [{{"title": "小标题（不超过10个字）", "body": "2到3句话，具体展开"}}],
  "caveat": "这条关系成立的条件、边界或容易混淆之处（1到2句）"
}}
要求：steps 为 3 到 5 步，解释要具体、扣住上述两端内容与关系重点，不要空话套话，也不要编造与定义相矛盾的细节。只输出 JSON。"""


# ---------------------------------------------------------------- 因果推导

def get_causal_analysis(relation_id: int, force: bool = False) -> dict:
    with get_db() as conn:
        relation = conn.execute("SELECT * FROM relations WHERE id = ?", (relation_id,)).fetchone()
        if relation is None:
            raise NotFound("关系不存在")
        if relation["type"] != "causal":
            raise BadInput("只有因果关系（causal）可以展开因果推导与高亮")

        if not force:
            cached = conn.execute(
                "SELECT content, highlighted_json, model FROM causal_analyses WHERE relation_id = ?",
                (relation_id,),
            ).fetchone()
            if cached is not None:
                try:
                    highlighted = json.loads(cached["highlighted_json"])
                except json.JSONDecodeError:
                    highlighted = {}
                return {
                    "relation_id": relation_id,
                    "cached": True,
                    "model": cached["model"],
                    "analysis": _safe_analysis(cached["content"]),
                    "raw": cached["content"],
                    "node_ids": highlighted.get("node_ids", []),
                    "edge_ids": highlighted.get("edge_ids", []),
                }

        user_prompt, highlighted = _causal_prompt(conn, relation)

        raw = llm.chat(
            [
                {"role": "system", "content": CAUSAL_SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
            json_mode=True,
            temperature=0.3,
            model=_chain_model(),
        )
        analysis, content = _parse_analysis_payload(raw)
        model = llm.active_model("chain")
        conn.execute(
            """INSERT INTO causal_analyses(relation_id, content, highlighted_json, model, created_at) VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(relation_id) DO UPDATE SET
                   content = excluded.content, highlighted_json = excluded.highlighted_json,
                   model = excluded.model, created_at = excluded.created_at""",
            (relation_id, content, json.dumps(highlighted), model, now_iso()),
        )
        return {
            "relation_id": relation_id,
            "cached": False,
            "model": model,
            "analysis": analysis,
            "raw": raw,
            "node_ids": highlighted["node_ids"],
            "edge_ids": highlighted["edge_ids"],
        }


def stream_causal_analysis(relation_id: int, force: bool = False):
    """流式版因果推导：start（带高亮 node_ids/edge_ids）→ delta* → done；缓存命中直接 done。"""
    with get_db() as conn:
        relation = conn.execute("SELECT * FROM relations WHERE id = ?", (relation_id,)).fetchone()
        if relation is None:
            raise NotFound("关系不存在")
        if relation["type"] != "causal":
            raise BadInput("只有因果关系（causal）可以展开因果推导与高亮")
        if not force:
            cached = conn.execute(
                "SELECT content, highlighted_json, model FROM causal_analyses WHERE relation_id = ?",
                (relation_id,),
            ).fetchone()
            if cached is not None:
                try:
                    highlighted = json.loads(cached["highlighted_json"])
                except json.JSONDecodeError:
                    highlighted = {}
                yield {
                    "type": "done",
                    "data": {
                        "relation_id": relation_id,
                        "cached": True,
                        "model": cached["model"],
                        "analysis": _safe_analysis(cached["content"]),
                        "raw": cached["content"],
                        "node_ids": highlighted.get("node_ids", []),
                        "edge_ids": highlighted.get("edge_ids", []),
                    },
                }
                return
        user_prompt, highlighted = _causal_prompt(conn, relation)

    model = llm.active_model("chain")
    yield {"type": "start", "model": model, "cached": False, **highlighted}
    parts: list[str] = []
    for piece in llm.stream_chat(
        [
            {"role": "system", "content": CAUSAL_SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ],
        json_mode=True,
        temperature=0.3,
        model=_chain_model(),
    ):
        parts.append(piece)
        yield {"type": "delta", "text": piece}
    raw = "".join(parts)
    analysis, content = _parse_analysis_payload(raw)
    with get_db() as conn:
        if conn.execute("SELECT 1 FROM relations WHERE id = ?", (relation_id,)).fetchone() is not None:
            conn.execute(
                """INSERT INTO causal_analyses(relation_id, content, highlighted_json, model, created_at) VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(relation_id) DO UPDATE SET
                       content = excluded.content, highlighted_json = excluded.highlighted_json,
                       model = excluded.model, created_at = excluded.created_at""",
                (relation_id, content, json.dumps(highlighted), model, now_iso()),
            )
    yield {
        "type": "done",
        "data": {
            "relation_id": relation_id,
            "cached": False,
            "model": model,
            "analysis": analysis,
            "raw": raw,
            "node_ids": highlighted["node_ids"],
            "edge_ids": highlighted["edge_ids"],
        },
    }


def _causal_prompt(conn: sqlite3.Connection, relation: sqlite3.Row) -> tuple[str, dict]:
    """构造因果推导提示词，并返回需要高亮的子图（node_ids / edge_ids）。"""
    subgraph = _causal_subgraph(conn, relation)
    name_by_id = {node["id"]: node["name"] for node in subgraph["nodes"]}
    target_name = name_by_id[relation["target_id"]]

    concept_lines = "\n".join(
        f"- {node['name']}：{node['definition'] or '（暂无解释）'}" for node in subgraph["nodes"]
    )
    edge_lines = "\n".join(
        f"- {edge['source']} → {edge['target']}：{edge['explanation'] or '（暂无说明）'}"
        for edge in subgraph["edges"]
    )
    user_prompt = f"""请解释从前提一步步推导出「{target_name}」的因果链。

因果路径上的概念：
{concept_lines}

因果路径上的因果关系（原因 → 结果）：
{edge_lines}

严格输出如下结构的 JSON：
{{
  "conclusion": "一句话概括：这条因果链最终说明了什么",
  "steps": [{{"title": "小标题（不超过10个字）", "body": "2到3句话，说明这一步的前提与结果"}}],
  "takeaway": "一句直觉性的总结，帮助记住这条推导"
}}
要求：steps 为 3 到 6 步，按因果发生的先后顺序排列；每一步都要扣住上面的概念与关系，先讲清原因如何引出结果，再推进到下一步；若有多条前置路径，按主线合并叙述，不要机械罗列。只输出 JSON。"""
    highlighted = {"node_ids": subgraph["node_ids"], "edge_ids": subgraph["edge_ids"]}
    return user_prompt, highlighted


def _causal_subgraph(conn: sqlite3.Connection, relation: sqlite3.Row) -> dict:
    """以选中因果关系的 source 为起点反向收集全部因果祖先，返回按拓扑序排列的节点与边。"""
    causal_rows = conn.execute(
        "SELECT id, source_id, target_id, explanation FROM relations WHERE type = 'causal' AND map_id = ?",
        (relation["map_id"],),
    ).fetchall()
    incoming: dict[int, list[sqlite3.Row]] = {}
    for row in causal_rows:
        incoming.setdefault(row["target_id"], []).append(row)

    node_ids: set[int] = {relation["source_id"], relation["target_id"]}
    edges: dict[int, sqlite3.Row] = {relation["id"]: relation}
    stack = [relation["source_id"]]
    while stack:
        current = stack.pop()
        for row in incoming.get(current, []):
            edges[row["id"]] = row
            previous = row["source_id"]
            if previous not in node_ids:
                node_ids.add(previous)
                stack.append(previous)

    # Kahn 拓扑排序；若存在环，剩余节点按 id 补在末尾，保证输出顺序稳定
    indegree = {nid: 0 for nid in node_ids}
    outgoing: dict[int, list[sqlite3.Row]] = {nid: [] for nid in node_ids}
    for edge in edges.values():
        outgoing[edge["source_id"]].append(edge)
        indegree[edge["target_id"]] += 1
    queue = deque(sorted(nid for nid, deg in indegree.items() if deg == 0))
    order: list[int] = []
    while queue:
        nid = queue.popleft()
        order.append(nid)
        for edge in sorted(outgoing[nid], key=lambda e: e["id"]):
            indegree[edge["target_id"]] -= 1
            if indegree[edge["target_id"]] == 0:
                queue.append(edge["target_id"])
    order.extend(nid for nid in sorted(node_ids) if nid not in order)
    position = {nid: index for index, nid in enumerate(order)}

    placeholders = ",".join("?" for _ in node_ids)
    concept_rows = conn.execute(
        f"SELECT id, name, definition, context FROM concepts WHERE id IN ({placeholders})", tuple(node_ids)
    ).fetchall()
    concept_by_id = {row["id"]: dict(row) for row in concept_rows}

    nodes = [concept_by_id[nid] for nid in order]
    ordered_edges = sorted(edges.values(), key=lambda e: (position.get(e["source_id"], 0), position.get(e["target_id"], 0), e["id"]))
    edge_briefs = [
        {
            "id": edge["id"],
            "source": concept_by_id[edge["source_id"]]["name"],
            "target": concept_by_id[edge["target_id"]]["name"],
            "source_id": edge["source_id"],
            "target_id": edge["target_id"],
            "explanation": edge["explanation"],
        }
        for edge in ordered_edges
    ]
    return {"nodes": nodes, "edges": edge_briefs, "node_ids": order, "edge_ids": [edge["id"] for edge in edge_briefs]}


# ---------------------------------------------------------------- 通用小工具

def _concept_brief(conn: sqlite3.Connection, concept_id: int) -> dict:
    row = conn.execute(
        "SELECT name, definition, context, full_text, node_kind FROM concepts WHERE id = ?", (concept_id,)
    ).fetchone()
    if row is None:
        return {"name": "", "definition": "", "context": "", "full_text": "", "node_kind": "concept"}
    return {"name": row["name"], "definition": row["definition"], "context": row["context"],
            "full_text": row["full_text"] or "", "node_kind": row["node_kind"] or "concept"}


def _normalize_chain(obj: dict) -> dict | None:
    steps = _normalize_steps(obj.get("steps"))
    if not steps:
        return None
    return {
        "gist": str(obj.get("gist") or obj.get("summary") or "").strip(),
        "steps": steps,
        "caveat": str(obj.get("caveat") or obj.get("boundary") or "").strip(),
    }


def _normalize_analysis(obj: dict) -> dict | None:
    steps = _normalize_steps(obj.get("steps"))
    if not steps:
        return None
    return {
        "conclusion": str(obj.get("conclusion") or "").strip(),
        "steps": steps,
        "takeaway": str(obj.get("takeaway") or "").strip(),
    }


def _normalize_steps(raw_steps) -> list[dict]:
    steps: list[dict] = []
    if not isinstance(raw_steps, list):
        return steps
    for item in raw_steps:
        if isinstance(item, dict):
            title = str(item.get("title") or "").strip()
            body = str(item.get("body") or item.get("detail") or item.get("content") or "").strip()
            if title or body:
                steps.append({"title": title or f"第 {len(steps) + 1} 步", "body": body})
        elif isinstance(item, str) and item.strip():
            steps.append({"title": f"第 {len(steps) + 1} 步", "body": item.strip()})
    return steps[:8]


def _parse_chain_payload(raw: str) -> tuple[dict | None, str]:
    try:
        obj = llm.parse_json_object(raw)
    except ValueError:
        return None, raw.strip()
    chain = _normalize_chain(obj)
    return (chain, json.dumps(obj, ensure_ascii=False)) if chain else (None, raw.strip())


def _parse_analysis_payload(raw: str) -> tuple[dict | None, str]:
    try:
        obj = llm.parse_json_object(raw)
    except ValueError:
        return None, raw.strip()
    analysis = _normalize_analysis(obj)
    return (analysis, json.dumps(obj, ensure_ascii=False)) if analysis else (None, raw.strip())


def _safe_chain(content: str) -> dict | None:
    try:
        return _normalize_chain(llm.parse_json_object(content))
    except ValueError:
        return None


def _safe_analysis(content: str) -> dict | None:
    try:
        return _normalize_analysis(llm.parse_json_object(content))
    except ValueError:
        return None
