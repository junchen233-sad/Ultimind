"""局部重生成：只重做某概念 / 分组 / 前置链，先提案 → 变更预览 → 应用才落图。

三类目标（kind，见 constants.LOCAL_REGEN_KINDS）：
- concept_explain：重写某个出现位置的解释（模型提案）
- concept_prereqs：为问题图 / 课程图的某个概念补充直接前置知识（模型提案：新增概念 + requires 关系）
- group：整理一个分组（模型提案：改名 / 并入 / 移出概念）

提案统一结构：
  {"title", "reason", "summary": {"add","update","delete"}, "ops": [...], "notes": [...]}
应用：先自动保存版本快照（reason=before_local_regen），按 ops 落图并推入撤销历史（Ctrl+Z 可撤回）。
不整图重做；已有内容不会被删除。
"""

from __future__ import annotations

import json

from . import llm, map_store
from .config import get_settings
from .constants import (
    GRAPH_TYPE_LABELS,
    LOCAL_REGEN_KINDS,
    LOCAL_REGEN_LABELS,
    NODE_KINDS,
    REASONING_LEVELS,
    RELATION_TYPES,
    RELATION_TYPES_BY_GRAPH,
)
from .db import get_db, now_iso
from .errors import BadInput, NotFound
from .extraction import norm_key
from .params import learner_brief

MAX_NAME = 60

EXPLAIN_SYSTEM = """你是一位严谨的学科编辑。用户会给出现有概念及其解释，请重写这段解释，使其更准确、具体、便于理解。
要求：
1. 只改写解释本身，不要编造原文没有的事实；保持与概念名称、所属主题一致。
2. 80~200 字，直接说明概念是什么、关键特征或作用，不要空话。
3. 只输出一个 JSON 对象：{"definition": "新的解释", "reason": "一句话说明改动点"}"""

PREREQS_SYSTEM = """你是一位课程设计者。用户会给出一个概念、它所在脑图的类型（问题图或课程图）与学习者参数。
请列出理解该概念「直接需要」的前置知识（1~4 个，必须是图中尚未出现的概念）。
要求：
1. 只列直接前置，不要跳级列更基础的内容；名称简短（不超过 12 字），彼此不重复。
2. 若学习者参数表明已经掌握某项前置（例如已有知识里提到学过它），把该项的 mastery 标为 "known"（作为已掌握边界，不再向外展开），否则为 ""。
3. definition 用一两句话说明该前置知识是什么（40~120 字）。
4. 只输出一个 JSON 对象：{"prereqs": [{"name": "", "definition": "", "mastery": "known|", "reason": "为什么它是直接前置"}]}"""

GROUP_SYSTEM = """你是一位知识整理助手。用户会给出一个分组、当前成员以及组外与成员有关联的概念。
请判断哪些组外概念应当并入该分组、哪些当前成员不适合留在组内，以及分组名是否更准确。
要求：
1. 只从给出的概念名里选择，不要编造新概念名；保持组内成员聚焦同一主题。
2. 最多并入 3 个、移出 2 个；如果没有必要调整，add/remove 返回空数组。
3. 只输出一个 JSON 对象：{"name": "分组名（可保持不变）", "add": ["概念名"], "remove": ["概念名"], "reason": "一句话说明"}}"""


def _clean_name(raw) -> str:
    return " ".join(str(raw or "").split())[:MAX_NAME]


def _clean_text(raw, limit: int = 600) -> str:
    return str(raw or "").strip()[:limit]


def _usage_between(before: dict, after: dict) -> dict:
    return {
        "calls": max(0, int(after.get("calls", 0)) - int(before.get("calls", 0))),
        "prompt_tokens": max(0, int(after.get("prompt_tokens", 0)) - int(before.get("prompt_tokens", 0))),
        "completion_tokens": max(0, int(after.get("completion_tokens", 0)) - int(before.get("completion_tokens", 0))),
        "cached_tokens": max(0, int(after.get("cached_tokens", 0)) - int(before.get("cached_tokens", 0))),
        "cost": round(max(0.0, float(after.get("cost", 0.0)) - float(before.get("cost", 0.0))), 6),
    }


def _summary(ops: list[dict]) -> dict:
    out = {"add": 0, "update": 0, "delete": 0}
    for op in ops:
        key = op.get("op")
        if key in out:
            out[key] += 1
    return out


def _row_to_regen(row) -> dict:
    def _j(text, fallback):
        try:
            val = json.loads(text or "")
            return val if isinstance(val, type(fallback)) else fallback
        except (json.JSONDecodeError, TypeError):
            return fallback

    return {
        "id": row["id"],
        "map_id": row["map_id"],
        "kind": row["kind"],
        "kind_label": LOCAL_REGEN_LABELS.get(row["kind"], row["kind"]),
        "target": _j(row["target_json"], {}),
        "instruction": row["instruction"],
        "proposal": _j(row["proposal_json"], {}),
        "status": row["status"],
        "model": row["model"],
        "reasoning": row["reasoning"],
        "usage": _j(row["usage_json"], {}),
        "error": row["error"],
        "created_at": row["created_at"],
        "applied_at": row["applied_at"],
    }


def _map_type(conn, map_id: int) -> str:
    row = conn.execute("SELECT graph_type FROM maps WHERE id = ?", (map_id,)).fetchone()
    return (row["graph_type"] if row is not None and row["graph_type"] else "knowledge")


def _load_profile(conn, map_id: int) -> dict:
    row = conn.execute("SELECT learner_profile_json FROM maps WHERE id = ?", (map_id,)).fetchone()
    if row is None:
        return {}
    try:
        val = json.loads(row["learner_profile_json"] or "{}")
        return val if isinstance(val, dict) else {}
    except (json.JSONDecodeError, TypeError):
        return {}


def _concept_row(conn, map_id: int, concept_id: int):
    return conn.execute(
        "SELECT c.*, g.name AS group_name, e.name AS entity_name FROM concepts c "
        "LEFT JOIN map_groups g ON g.id = c.group_id "
        "LEFT JOIN concept_entities e ON e.id = c.entity_id "
        "WHERE c.id = ? AND c.map_id = ?",
        (concept_id, map_id),
    ).fetchone()


def _model_json(system: str, user: str, kind: str) -> tuple[str, str, dict, str | None, dict]:
    """调一次模型并解析 JSON；返回 (model, reasoning, usage, error, data)。"""
    settings = get_settings()
    model_name = "mock" if settings.mock else settings.model
    reasoning = settings.reasoning if settings.reasoning in REASONING_LEVELS else "off"
    usage_started = llm.start_usage_if_needed()
    before = llm.peek_usage()
    data: dict = {}
    error: str | None = None
    try:
        text = llm.chat(
            [{"role": "system", "content": system}, {"role": "user", "content": user}],
            json_mode=True, temperature=0.2, model=None if settings.mock else model_name,
            kind=kind, expected_completion=1200,
        )
        parsed = llm.parse_json_object(text)
        data = parsed if isinstance(parsed, dict) else {}
    except Exception as exc:  # noqa: BLE001 - 失败写入提案记录，不中断请求
        error = str(exc) or exc.__class__.__name__
    usage = _usage_between(before, llm.peek_usage())
    llm.stop_usage_if_started(usage_started)
    return model_name, reasoning, usage, error, data


def _insert_record(conn, map_id: int, kind: str, target: dict, instruction: str, proposal: dict,
                   *, status: str = "ready", model: str = "", reasoning: str = "",
                   usage: dict | None = None, error: str | None = None) -> int:
    now = now_iso()
    cur = conn.execute(
        """INSERT INTO local_regens(map_id, kind, target_json, instruction, proposal_json, status, model, reasoning,
                                    usage_json, error, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (map_id, kind, json.dumps(target or {}, ensure_ascii=False), instruction,
         json.dumps(proposal or {}, ensure_ascii=False), status, model, reasoning,
         json.dumps(usage or {}, ensure_ascii=False), (error or None), now),
    )
    return int(cur.lastrowid)


# ---------------------------------------------------------------- 提案：四类目标

def _propose_concept_explain(conn, map_id: int, target: dict, instruction: str) -> dict:
    try:
        cid = int(target.get("concept_id") or 0)
    except (TypeError, ValueError):
        cid = 0
    if not cid:
        raise BadInput("缺少概念 id（target.concept_id）")
    row = _concept_row(conn, map_id, cid)
    if row is None:
        raise NotFound("概念不存在")
    gt = _map_type(conn, map_id)
    profile = _load_profile(conn, map_id)
    user = "\n".join([
        f"概念：{row['name']}",
        f"当前解释：{row['definition'] or '（暂无）'}",
        f"语境：{row['context'] or '（暂无）'}",
        f"所属分组：{row['group_name'] or '（未分组）'}",
        f"图类型：{GRAPH_TYPE_LABELS.get(gt, gt)}",
        learner_brief(profile, gt),
        f"补充要求：{instruction or '（无）'}",
        "",
        '请只输出 JSON：{"definition": "新的解释", "reason": "一句话说明改动点"}',
    ])
    model_name, reasoning, usage, error, data = _model_json(EXPLAIN_SYSTEM, user, "local_regen:concept_explain")
    ops: list[dict] = []
    notes: list[str] = []
    if error:
        return {"proposal": {}, "status": "failed", "model": model_name, "reasoning": reasoning,
                "usage": usage, "error": f"模型调用失败：{error}"}
    new_def = _clean_text(data.get("definition"), 600)
    if not new_def:
        notes.append("模型没有返回新的解释，未生成变更。")
    elif new_def == (row["definition"] or ""):
        notes.append("模型给出的解释与当前解释相同，未生成变更。")
    else:
        ops.append({
            "op": "update", "kind": "concept", "concept_id": cid, "name": row["name"],
            "before": {"definition": row["definition"] or ""}, "after": {"definition": new_def},
        })
    proposal = {
        "title": f"重新生成解释：{row['name']}",
        "reason": _clean_text(data.get("reason"), 200),
        "summary": _summary(ops), "ops": ops, "notes": notes,
    }
    return {"proposal": proposal, "status": "ready", "model": model_name, "reasoning": reasoning,
            "usage": usage, "error": None}


def _propose_concept_prereqs(conn, map_id: int, target: dict, instruction: str) -> dict:
    try:
        cid = int(target.get("concept_id") or 0)
    except (TypeError, ValueError):
        cid = 0
    if not cid:
        raise BadInput("缺少概念 id（target.concept_id）")
    row = _concept_row(conn, map_id, cid)
    if row is None:
        raise NotFound("概念不存在")
    gt = _map_type(conn, map_id)
    if gt not in ("question", "course"):
        raise BadInput("只有问题图或课程图可以补充前置知识")
    profile = _load_profile(conn, map_id)
    existing = [r["name"] for r in conn.execute("SELECT name FROM concepts WHERE map_id = ? ORDER BY id", (map_id,))]
    existing_keys = {norm_key(n) for n in existing}
    user = "\n".join([
        f"概念：{row['name']}",
        f"概念解释：{row['definition'] or '（暂无）'}",
        f"图类型：{GRAPH_TYPE_LABELS.get(gt, gt)}",
        "图中已有概念：" + ("、".join(existing[:80]) or "（无）"),
        learner_brief(profile, gt),
        f"补充要求：{instruction or '（无）'}",
        "",
        '请只输出 JSON：{"prereqs": [{"name": "", "definition": "", "mastery": "known|", "reason": ""}]}',
    ])
    model_name, reasoning, usage, error, data = _model_json(PREREQS_SYSTEM, user, "local_regen:concept_prereqs")
    if error:
        return {"proposal": {}, "status": "failed", "model": model_name, "reasoning": reasoning,
                "usage": usage, "error": f"模型调用失败：{error}"}
    ops: list[dict] = []
    notes: list[str] = []
    seen = set(existing_keys)
    seen.add(norm_key(row["name"]))
    raw_items = data.get("prereqs") if isinstance(data.get("prereqs"), list) else []
    for item in raw_items[:4]:
        if isinstance(item, str):
            item = {"name": item}
        if not isinstance(item, dict):
            continue
        name = _clean_name(item.get("name"))
        if not name:
            continue
        key = norm_key(name)
        if key in seen:
            notes.append(f"「{name}」已在图中或与已有概念重名，跳过新增")
            continue
        seen.add(key)
        mastery = "known" if str(item.get("mastery") or "").strip().lower() == "known" else ""
        definition = _clean_text(item.get("definition"), 400)
        reason = _clean_text(item.get("reason"), 200)
        ops.append({
            "op": "add", "kind": "concept", "temp_key": key, "name": name, "node_kind": "concept",
            "definition": definition, "mastery": mastery,
            "role": "branch" if gt == "course" else "",
            "group_id": row["group_id"] if gt == "course" else None, "origin": "ai",
        })
        ops.append({
            "op": "add", "kind": "relation", "source": row["name"], "source_id": cid,
            "target": name, "type": "requires",
            "explanation": reason or f"理解「{row['name']}」需要先掌握「{name}」", "origin": "ai",
        })
    if not ops:
        notes.append("模型没有给出可新增的前置知识（可能都已在图中）。")
    proposal = {
        "title": f"补充前置知识：{row['name']}",
        "reason": _clean_text(data.get("reason"), 200),
        "summary": _summary(ops), "ops": ops, "notes": notes,
    }
    return {"proposal": proposal, "status": "ready", "model": model_name, "reasoning": reasoning,
            "usage": usage, "error": None}


def _propose_group(conn, map_id: int, target: dict, instruction: str) -> dict:
    try:
        gid = int(target.get("group_id") or 0)
    except (TypeError, ValueError):
        gid = 0
    if not gid:
        raise BadInput("缺少分组 id（target.group_id）")
    g = conn.execute("SELECT id, name FROM map_groups WHERE id = ? AND map_id = ?", (gid, map_id)).fetchone()
    if g is None:
        raise NotFound("分组不存在")
    gt = _map_type(conn, map_id)
    members = [dict(r) for r in conn.execute(
        "SELECT id, name, definition FROM concepts WHERE map_id = ? AND group_id = ? ORDER BY id", (map_id, gid)
    )]
    member_ids = {m["id"] for m in members}
    related: list[dict] = []
    if member_ids:
        # v0.7：跨组关系会就近改写到组内的小概念 / 自动出现节点；组外候选要追溯到其本体（本体现节点）
        marks = ",".join("?" for _ in member_ids)
        rows = conn.execute(
            f"""SELECT r.source_id, r.target_id FROM relations r
                WHERE r.map_id = ? AND (r.source_id IN ({marks}) OR r.target_id IN ({marks}))""",
            (map_id, *member_ids, *member_ids),
        ).fetchall()
        all_rows = {int(x["id"]): dict(x) for x in conn.execute(
            "SELECT c.id, c.entity_id, c.name, c.definition, c.group_id, c.auto_created, g.name AS group_name "
            "FROM concepts c LEFT JOIN map_groups g ON g.id = c.group_id WHERE c.map_id = ?", (map_id,)
        ).fetchall()}
        base_by_entity = {}
        for c in all_rows.values():
            if not c["auto_created"] and c["entity_id"] is not None:
                base_by_entity.setdefault(int(c["entity_id"]), c)
        seen_c: set[int] = set()
        for r in rows:
            other_id = int(r["target_id"]) if int(r["source_id"]) in member_ids else int(r["source_id"])
            other = all_rows.get(other_id)
            if other is None:
                continue
            base = base_by_entity.get(int(other["entity_id"])) if other["entity_id"] is not None else other
            if base is None or base["id"] in seen_c:
                continue
            if base["group_id"] is None or int(base["group_id"]) != gid:
                seen_c.add(base["id"])
                related.append({
                    "id": base["id"], "name": base["name"], "definition": base["definition"],
                    "group_id": base["group_id"], "group_name": base["group_name"] or "",
                })
            if len(related) >= 12:
                break
    member_lines = [f"- {m['name']}：{m['definition'] or '（暂无解释）'}" for m in members] or ["（暂无成员）"]
    outside_lines = [f"- {c['name']}：{c['definition'] or '（暂无解释）'}" for c in related] or ["（无）"]
    user = "\n".join([
        f"分组：{g['name']}",
        f"图类型：{GRAPH_TYPE_LABELS.get(gt, gt)}",
        "当前成员：",
        *member_lines,
        "组外与成员有关联的概念：",
        *outside_lines,
        f"补充要求：{instruction or '（无）'}",
        "",
        '请只输出 JSON：{"name": "分组名", "add": ["概念名"], "remove": ["概念名"], "reason": "一句话说明"}',
    ])
    model_name, reasoning, usage, error, data = _model_json(GROUP_SYSTEM, user, "local_regen:group")
    if error:
        return {"proposal": {}, "status": "failed", "model": model_name, "reasoning": reasoning,
                "usage": usage, "error": f"模型调用失败：{error}"}
    ops: list[dict] = []
    notes: list[str] = []
    new_name = _clean_name(data.get("name"))
    if new_name and new_name != g["name"]:
        ops.append({
            "op": "update", "kind": "group", "group_id": gid,
            "before": {"name": g["name"]}, "after": {"name": new_name},
        })
    eff_name = new_name or g["name"]
    outside_by_key = {norm_key(c["name"]): c for c in related}
    for raw in (data.get("add") if isinstance(data.get("add"), list) else [])[:4]:
        name = _clean_name(raw)
        if not name:
            continue
        c = outside_by_key.get(norm_key(name))
        if c is None:
            notes.append(f"「{name}」不在组外候选概念中，已跳过并入")
            continue
        if c["id"] in member_ids:
            continue
        member_ids.add(c["id"])
        ops.append({
            "op": "update", "kind": "concept", "concept_id": c["id"], "name": c["name"],
            "before": {"group_id": c["group_id"], "group_name": c["group_name"] or ""},
            "after": {"group_id": gid, "group_name": eff_name},
        })
    member_by_key = {norm_key(m["name"]): m for m in members}
    for raw in (data.get("remove") if isinstance(data.get("remove"), list) else [])[:3]:
        name = _clean_name(raw)
        if not name:
            continue
        m = member_by_key.get(norm_key(name))
        if m is None:
            notes.append(f"「{name}」不在当前成员中，已跳过移出")
            continue
        member_by_key.pop(norm_key(name), None)
        ops.append({
            "op": "update", "kind": "concept", "concept_id": m["id"], "name": m["name"],
            "before": {"group_id": gid, "group_name": g["name"]},
            "after": {"group_id": None, "group_name": ""},
        })
    if not ops:
        notes.append("模型认为当前分组无需调整。")
    proposal = {
        "title": f"整理分组：{g['name']}",
        "reason": _clean_text(data.get("reason"), 200),
        "summary": _summary(ops), "ops": ops, "notes": notes,
    }
    return {"proposal": proposal, "status": "ready", "model": model_name, "reasoning": reasoning,
            "usage": usage, "error": None}


def create_proposal(map_id: int, kind: str, target: dict | None = None, instruction: str = "") -> dict:
    """生成一份局部重生成提案（local_regens 记录，status=ready/failed）；不修改脑图。"""
    kind = str(kind or "").strip().lower()
    if kind not in LOCAL_REGEN_KINDS:
        raise BadInput(f"未知的局部重生成类型：{kind}（可选：{'、'.join(LOCAL_REGEN_KINDS)}）")
    target = target if isinstance(target, dict) else {}
    instruction = " ".join(str(instruction or "").split())[:500]
    with get_db() as conn:
        if conn.execute("SELECT 1 FROM maps WHERE id = ? AND deleted_at IS NULL", (map_id,)).fetchone() is None:
            raise NotFound("脑图不存在或已被删除")
        if kind == "concept_explain":
            res = _propose_concept_explain(conn, map_id, target, instruction)
        elif kind == "concept_prereqs":
            res = _propose_concept_prereqs(conn, map_id, target, instruction)
        else:
            res = _propose_group(conn, map_id, target, instruction)
        regen_id = _insert_record(
            conn, map_id, kind, target, instruction, res["proposal"], status=res["status"],
            model=res.get("model", ""), reasoning=res.get("reasoning", ""),
            usage=res.get("usage"), error=res.get("error"),
        )
        row = conn.execute("SELECT * FROM local_regens WHERE id = ?", (regen_id,)).fetchone()
    return _row_to_regen(row)


def get_regen(regen_id: int) -> dict:
    with get_db() as conn:
        row = conn.execute("SELECT * FROM local_regens WHERE id = ?", (regen_id,)).fetchone()
        if row is None:
            raise NotFound("变更提案不存在")
    return _row_to_regen(row)


def discard_regen(regen_id: int) -> dict:
    with get_db() as conn:
        row = conn.execute("SELECT * FROM local_regens WHERE id = ?", (regen_id,)).fetchone()
        if row is None:
            raise NotFound("变更提案不存在")
        if row["status"] == "applied":
            raise BadInput("已应用的变更不能放弃；如需撤回请用 Ctrl+Z 撤销")
        if row["status"] != "discarded":
            conn.execute("UPDATE local_regens SET status = 'discarded' WHERE id = ?", (regen_id,))
            row = conn.execute("SELECT * FROM local_regens WHERE id = ?", (regen_id,)).fetchone()
    return _row_to_regen(row)


# ---------------------------------------------------------------- 应用 ops

def _apply_ops(conn, map_id: int, ops: list[dict], graph_type: str) -> tuple[dict, list[str]]:
    counts = {"add": 0, "update": 0, "delete": 0, "skipped": 0}
    notes: list[str] = []
    allowed_types = set(RELATION_TYPES_BY_GRAPH.get(graph_type, []))

    def resolve(name) -> int | None:
        key = norm_key(name)
        if not key:
            return None
        for r in conn.execute("SELECT id, name, alias FROM concepts WHERE map_id = ? ORDER BY id", (map_id,)):
            if norm_key(r["name"]) == key or (r["alias"] and norm_key(r["alias"]) == key):
                return int(r["id"])
        return None

    def _group_ok(gid) -> int | None:
        if gid in (None, ""):
            return None
        try:
            gid = int(gid)
        except (TypeError, ValueError):
            return None
        row = conn.execute("SELECT id FROM map_groups WHERE id = ? AND map_id = ?", (gid, map_id)).fetchone()
        return int(row["id"]) if row is not None else None

    for op in ops:
        if not isinstance(op, dict):
            continue
        kind = str(op.get("op") or "").lower()
        entity_kind = str(op.get("kind") or "").lower()
        now = now_iso()

        if kind == "add" and entity_kind == "concept":
            name = _clean_name(op.get("name"))
            if not name:
                counts["skipped"] += 1
                continue
            if resolve(name) is not None:
                counts["skipped"] += 1
                notes.append(f"「{name}」已存在，跳过新增")
                continue
            node_kind = str(op.get("node_kind") or "concept").lower()
            if node_kind not in NODE_KINDS:
                node_kind = "concept"
            definition = _clean_text(op.get("definition"), 800)
            mastery = "known" if str(op.get("mastery") or "").lower() == "known" else ""
            role = str(op.get("role") or "").strip()[:20]
            gid = _group_ok(op.get("group_id"))
            origin = op.get("origin") if op.get("origin") in ("ai", "user", "source") else "ai"
            ecur = conn.execute(
                "INSERT INTO concept_entities(map_id, kind, name, norm_key, definition, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (map_id, node_kind, name, norm_key(name), definition, now, now),
            )
            eid = int(ecur.lastrowid)
            conn.execute(
                """INSERT INTO concepts(map_id, entity_id, node_kind, name, norm_key, alias, definition,
                                        definition_custom, context, group_id, origin, mastery, role, user_edited,
                                        pos_x, pos_y, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, NULL, ?, 0, '', ?, ?, ?, ?, 0, NULL, NULL, ?, ?)""",
                (map_id, eid, node_kind, name, norm_key(name), definition, gid, origin, mastery, role, now, now),
            )
            counts["add"] += 1
            continue

        if kind == "add" and entity_kind == "relation":
            rtype = str(op.get("type") or "").strip().lower()
            if rtype not in RELATION_TYPES:
                counts["skipped"] += 1
                notes.append(f"未知的关系类型「{rtype}」，已跳过")
                continue
            if rtype not in allowed_types:
                counts["skipped"] += 1
                notes.append(f"「{RELATION_TYPES[rtype].get('label', rtype)}」关系不适用于当前图类型，已跳过")
                continue
            sid = op.get("source_id")
            try:
                sid = int(sid) if sid not in (None, "") else resolve(op.get("source"))
            except (TypeError, ValueError):
                sid = resolve(op.get("source"))
            tid = resolve(op.get("target"))
            if sid and conn.execute("SELECT 1 FROM concepts WHERE id = ? AND map_id = ?", (sid, map_id)).fetchone() is None:
                sid = None
            if not sid or not tid or sid == tid:
                counts["skipped"] += 1
                notes.append(f"关系「{op.get('source')} → {op.get('target')}」的端点不在图中，已跳过")
                continue
            srow = conn.execute("SELECT entity_id FROM concepts WHERE id = ?", (sid,)).fetchone()
            trow = conn.execute("SELECT entity_id FROM concepts WHERE id = ?", (tid,)).fetchone()
            if srow is not None and trow is not None and srow["entity_id"] is not None and srow["entity_id"] == trow["entity_id"]:
                counts["skipped"] += 1
                continue
            dup = conn.execute(
                "SELECT 1 FROM relations WHERE map_id = ? AND source_id = ? AND target_id = ? AND type = ?",
                (map_id, sid, tid, rtype),
            ).fetchone()
            if dup is not None:
                counts["skipped"] += 1
                continue
            origin = op.get("origin") if op.get("origin") in ("ai", "user", "source") else "ai"
            conn.execute(
                """INSERT INTO relations(map_id, source_id, target_id, type, explanation, origin, curve,
                                         user_edited, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, NULL, 0, ?, ?)""",
                (map_id, sid, tid, rtype, _clean_text(op.get("explanation"), 600), origin, now, now),
            )
            counts["add"] += 1
            continue

        if kind == "update" and entity_kind == "concept":
            try:
                cid = int(op.get("concept_id") or 0)
            except (TypeError, ValueError):
                cid = 0
            row = conn.execute("SELECT * FROM concepts WHERE id = ? AND map_id = ?", (cid, map_id)).fetchone()
            if row is None:
                counts["skipped"] += 1
                notes.append("要修改的概念已不存在，已跳过")
                continue
            after = op.get("after") if isinstance(op.get("after"), dict) else {}
            changed = False
            if "definition" in after:
                new_def = _clean_text(after.get("definition"), 800)
                if new_def != (row["definition"] or ""):
                    entity = conn.execute(
                        "SELECT * FROM concept_entities WHERE id = ? AND map_id = ?", (row["entity_id"], map_id)
                    ).fetchone()
                    custom = 1 if entity is not None and new_def != (entity["definition"] or "") else 0
                    conn.execute(
                        "UPDATE concepts SET definition = ?, definition_custom = ?, updated_at = ? WHERE id = ?",
                        (new_def, custom, now, cid),
                    )
                    if entity is not None:
                        cnt = conn.execute(
                            "SELECT COUNT(*) FROM concepts WHERE map_id = ? AND entity_id = ?", (map_id, entity["id"])
                        ).fetchone()[0]
                        if cnt <= 1 or custom == 0:
                            conn.execute(
                                "UPDATE concept_entities SET definition = ?, updated_at = ? WHERE id = ?",
                                (new_def, now, entity["id"]),
                            )
                    changed = True
            if "context" in after:
                new_ctx = _clean_text(after.get("context"), 800)
                if new_ctx != (row["context"] or ""):
                    conn.execute("UPDATE concepts SET context = ?, updated_at = ? WHERE id = ?", (new_ctx, now, cid))
                    changed = True
            if "mastery" in after:
                new_m = "known" if str(after.get("mastery") or "").lower() == "known" else ""
                if new_m != (row["mastery"] or ""):
                    conn.execute("UPDATE concepts SET mastery = ?, updated_at = ? WHERE id = ?", (new_m, now, cid))
                    changed = True
            if "group_id" in after:
                new_gid = _group_ok(after.get("group_id"))
                if new_gid != row["group_id"]:
                    px, py = row["pos_x"], row["pos_y"]
                    if new_gid is not None:
                        px = py = None
                    conn.execute(
                        "UPDATE concepts SET group_id = ?, pos_x = ?, pos_y = ?, updated_at = ? WHERE id = ?",
                        (new_gid, px, py, now, cid),
                    )
                    changed = True
            if changed:
                counts["update"] += 1
            else:
                counts["skipped"] += 1
            continue

        if kind == "update" and entity_kind == "group":
            try:
                gid = int(op.get("group_id") or 0)
            except (TypeError, ValueError):
                gid = 0
            row = conn.execute("SELECT id, name FROM map_groups WHERE id = ? AND map_id = ?", (gid, map_id)).fetchone()
            if row is None:
                counts["skipped"] += 1
                continue
            after = op.get("after") if isinstance(op.get("after"), dict) else {}
            new_name = _clean_name(after.get("name"))
            if new_name and new_name != row["name"]:
                conn.execute("UPDATE map_groups SET name = ? WHERE id = ?", (new_name, gid))
                counts["update"] += 1
            else:
                counts["skipped"] += 1
            continue

        if kind == "delete" and entity_kind == "relation":
            try:
                rid = int(op.get("relation_id") or 0)
            except (TypeError, ValueError):
                rid = 0
            if conn.execute("SELECT 1 FROM relations WHERE id = ? AND map_id = ?", (rid, map_id)).fetchone() is None:
                counts["skipped"] += 1
                continue
            conn.execute("DELETE FROM thought_chains WHERE relation_id = ?", (rid,))
            conn.execute("DELETE FROM causal_analyses WHERE relation_id = ?", (rid,))
            conn.execute("DELETE FROM relation_sources WHERE relation_id = ?", (rid,))
            conn.execute("DELETE FROM evidence WHERE map_id = ? AND owner_kind = 'relation' AND owner_id = ?", (map_id, rid))
            conn.execute("DELETE FROM relations WHERE id = ?", (rid,))
            counts["delete"] += 1
            continue

        if kind == "delete" and entity_kind == "concept":
            try:
                cid = int(op.get("concept_id") or 0)
            except (TypeError, ValueError):
                cid = 0
            row = conn.execute("SELECT * FROM concepts WHERE id = ? AND map_id = ?", (cid, map_id)).fetchone()
            if row is None:
                counts["skipped"] += 1
                continue
            rel_ids = [int(r[0]) for r in conn.execute(
                "SELECT id FROM relations WHERE map_id = ? AND (source_id = ? OR target_id = ?)", (map_id, cid, cid)
            )]
            for rid in rel_ids:
                conn.execute("DELETE FROM thought_chains WHERE relation_id = ?", (rid,))
                conn.execute("DELETE FROM causal_analyses WHERE relation_id = ?", (rid,))
                conn.execute("DELETE FROM relation_sources WHERE relation_id = ?", (rid,))
                conn.execute("DELETE FROM evidence WHERE map_id = ? AND owner_kind = 'relation' AND owner_id = ?", (map_id, rid))
            conn.execute("DELETE FROM relations WHERE map_id = ? AND (source_id = ? OR target_id = ?)", (map_id, cid, cid))
            conn.execute("DELETE FROM evidence WHERE map_id = ? AND owner_kind = 'node' AND owner_id = ?", (map_id, cid))
            conn.execute("DELETE FROM node_sources WHERE node_id = ?", (cid,))
            conn.execute("DELETE FROM concepts WHERE id = ?", (cid,))
            if row["entity_id"] is not None:
                left = conn.execute(
                    "SELECT COUNT(*) FROM concepts WHERE map_id = ? AND entity_id = ?", (map_id, row["entity_id"])
                ).fetchone()[0]
                if left == 0:
                    conn.execute("DELETE FROM concept_entities WHERE id = ? AND map_id = ?", (row["entity_id"], map_id))
            counts["delete"] += 1
            continue

        counts["skipped"] += 1
    return counts, notes


def apply_regen(regen_id: int) -> dict:
    """应用提案：自动保存版本快照 → 落图 → 推入撤销历史（Ctrl+Z 可撤回）→ 标记 applied。"""
    with get_db() as conn:
        row = conn.execute("SELECT * FROM local_regens WHERE id = ?", (regen_id,)).fetchone()
        if row is None:
            raise NotFound("变更提案不存在")
        if row["status"] == "applied":
            raise BadInput("该变更提案已经应用过了")
        if row["status"] == "discarded":
            raise BadInput("该变更提案已被放弃")
        if row["status"] != "ready":
            raise BadInput(f"该变更提案当前状态为「{row['status']}」，不能应用")
        map_id = int(row["map_id"])
        if conn.execute("SELECT 1 FROM maps WHERE id = ? AND deleted_at IS NULL", (map_id,)).fetchone() is None:
            raise NotFound("脑图不存在或已被删除")
        try:
            proposal = json.loads(row["proposal_json"] or "{}")
        except (json.JSONDecodeError, TypeError):
            proposal = {}
        ops = proposal.get("ops") if isinstance(proposal.get("ops"), list) else []
        if not ops:
            raise BadInput("这份提案没有任何变更可应用")
        gt = _map_type(conn, map_id)
        label = f"局部重生成：{proposal.get('title') or LOCAL_REGEN_LABELS.get(row['kind'], row['kind'])}"
        map_store.ensure_history(conn, map_id)
        version = map_store.create_version(conn, map_id, f"局部重生成前：{proposal.get('title') or row['kind']}",
                                           "before_local_regen", auto=True)
        counts, notes = _apply_ops(conn, map_id, ops, gt)
        total = counts["add"] + counts["update"] + counts["delete"]
        if total == 0:
            raise BadInput("变更未能应用（目标可能已被修改或删除）：" + ("；".join(notes[:3]) or "没有可应用的操作"))
        map_store.push_revision(conn, map_id, label)
        now = now_iso()
        stored = {**proposal, "apply_notes": notes, "applied_counts": counts}
        conn.execute(
            "UPDATE local_regens SET status = 'applied', applied_at = ?, proposal_json = ? WHERE id = ?",
            (now, json.dumps(stored, ensure_ascii=False), regen_id),
        )
        row2 = conn.execute("SELECT * FROM local_regens WHERE id = ?", (regen_id,)).fetchone()
        history = map_store.history_state(conn, map_id)
    return {
        "applied": True, "id": regen_id, "map_id": map_id, "kind": row2["kind"],
        "kind_label": LOCAL_REGEN_LABELS.get(row2["kind"], row2["kind"]),
        "counts": counts, "notes": notes, "version": version, "history": history,
        "label": label, "regen": _row_to_regen(row2),
    }
