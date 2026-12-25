"""AI 编辑模块（v0.7）：提问（只读，流式）与改图（原子操作批，实时落图）。

核心约束（按专家评审建议）：
- 模型只能输出「原子操作 JSON」，禁止 SQL / 脚本；服务端逐条校验后在**一个事务**里整体提交，任一操作非法 → 整批回滚；
- 每条指令 = 一步撤销：写入前自动创建 before_ai_edit 版本快照，写完后 push_revision（Ctrl+Z 一步回到编辑前）；
- 图版本号保护：请求带 base_seq，与当前图 seq 不一致 → 409（防止旧图状态覆盖新编辑）；
- 幂等：request_id 重复时直接返回上次结果；
- 大图只给模型「图摘要 + 搜索命中的概念详情 + 局部邻接子图 + 必要原文片段」，当前图状态每次重新读取；
- 提问（ask）只读不改图；改图（edit）才允许 ops；预览模式（preview=true）只校验不落库。
"""

from __future__ import annotations

import json
import re

from . import graph_service, import_service, llm, map_store, small_concepts
from .constants import GRAPH_TYPE_LABELS, GRAPH_TYPES, NODE_KINDS, RELATION_TYPES, RELATION_TYPES_BY_GRAPH
from .db import get_db, now_iso
from .errors import BadInput, Conflict, NotFound

AI_EDIT_SYSTEM_PROMPT = """你是学习脑图的 AI 编辑助手。用户会给出当前脑图的摘要、相关概念详情、局部关系子图与原文片段。你只能通过输出「原子操作」来修改脑图，禁止输出 SQL、脚本或直接改数据库。

可用操作（ops 数组，按顺序执行，任一失败整批回滚）：
1. {"op":"add_concept","name":"短标题≤20字","definition":"解释","context":"","group":"分组名（可选）","node_kind":"concept|question|answer|step","full_text":"完整文本（可选）","mastery":"known|（留空表示未掌握）","display":"normal|small"}
2. {"op":"update_concept","id":概念id或"name":"名称","fields":{"name":"新短标题","definition":"新解释","context":"","full_text":"","mastery":"known|","display":"small|normal","group":"分组名或null"}}
3. {"op":"delete_concept","id":概念id或"name":"名称"}
4. {"op":"merge_concepts","source":id或名称,"target":id或名称,"keep_definition":true}
5. {"op":"add_relation","source":id或名称,"target":id或名称,"type":"requires|causal|derives|is_a|part_of|precedes|opposes|institutional|related|has_answer|has_step|step_next|step_uses","explanation":"说明"}
6. {"op":"update_relation","id":关系id,"fields":{"type":"...","explanation":"..."}}
7. {"op":"delete_relation","id":关系id}
8. {"op":"add_group","name":"分组名","summary":""}
9. {"op":"update_group","id":分组id,"fields":{"name":"新名","summary":""}}
10. {"op":"delete_group","id":分组id}
11. {"op":"assign_group","concept":id或名称,"group":分组id或分组名或null}
12. {"op":"move_concept","id":概念id,"x":数字,"y":数字}
13. {"op":"turn_small","concept":id或名称,"display":"small|normal"}（转小概念 / 恢复普通节点）
14. {"op":"set_learner","learner_profile":{...}}（更新学习者基础）
15. {"op":"tidy"}（整图整理：仅触发前端重新布局，不改内容）
16. {"op":"regenerate","graph_type":"knowledge|course|question","prompt":""}（触发整图重新生成，会进入审阅）

规则：
- 只做用户要求的改动；改动尽量小，不要顺手删改无关概念/关系；短标题 ≤20 字，完整内容放 definition/full_text；
- 引用概念/关系/分组时优先用上下文里给出的数字 id；名称必须与上下文中的名称完全一致；
- 关系方向：requires 为「需要者 → 直接前置知识」，precedes 为「先学 → 后学」；不能自环；同一对概念同一类型不要重复添加；
- 危险操作（删除概念、删除分组、整图重新生成、合并概念）只有在用户明确要求时才执行，并在 reply 中说明影响范围；
- 只输出一个 JSON 对象：{"reply":"给用户的简短回复（中文，说明做了什么/改了几处）","summary":"一句话改动摘要","ops":[...]}"""

AI_ASK_SYSTEM_PROMPT = """你是学习脑图 AI 助手，负责基于给定的脑图上下文回答用户的问题（只读，不能改图）。
回答要求：简洁、准确、面向学习者；提到概念时使用「」包裹概念名；可以指出概念之间的关系与学习顺序；如果上下文中没有足够信息，请直接说明。
如果上下文标出「用户当前选中的概念」，用户在问题里说「它 / 这个概念 / 这个知识点 / 这个公式」时默认指的就是这个选中概念：请直接围绕它回答，不要反问用户指的是哪个概念。"""

# v0.8：选中概念后，AI 默认只读「选中概念 + 相邻概念」；并可请求逐层查看相连 / 相关概念（每步会显示过程并在画布上高亮）
AI_EXPLORE_SYSTEM_PROMPT = """你是学习脑图 AI 助手的「查看范围」规划器。用户选中了一个概念时，系统默认只把该概念和它直接相连 / 相关的概念放进当前查看范围。
如果回答用户问题还需要更多上下文，你可以请求查看当前范围之外的概念：优先从「可继续查看的相邻概念」里选，也可以请求问题里提到的其他概念名称；系统会把该概念以及它直接相连的概念一并加入查看范围。
只输出一个 JSON 对象：{"explore":["概念名或c数字id"],"reason":"简短理由"}；一次最多 3 个；如果当前范围已经足够回答，就输出 {"explore":[],"reason":""}。不要输出任何其他文字。"""
AI_EXPLORE_MAX_ROUNDS = 4
AI_SCOPE_MAX = 32


def _detect_mode(message: str, mode: str | None) -> str:
    m = str(mode or "").strip().lower()
    if m in ("ask", "edit"):
        return m
    text = str(message or "")
    if re.search(r"(帮我|请|把|将|给).{0,20}(改|加|添加|新增|删|移除|去掉|合并|拆分|重命名|改名|移动|整理|分组|标记|设为|转成|转小概念|恢复|重新生成|触发)", text):
        return "edit"
    if re.search(r"^(新增|添加|删除|删掉|移除|合并|拆分|重命名|改名|移动|整理|重新生成)", text.strip()):
        return "edit"
    if any(k in text for k in ("新增概念", "添加概念", "删除概念", "合并概念", "加一条关系", "添加关系", "删除关系", "改名为", "重命名为", "转小概念", "重新生成")):
        return "edit"
    return "ask"


def _tokens(message: str) -> list[str]:
    words = re.findall(r"[\u4e00-\u9fffA-Za-z0-9]{2,}", str(message or ""))
    out: list[str] = []
    for w in words:
        if w not in out:
            out.append(w)
        if len(w) > 4:
            for i in range(len(w) - 1):
                piece = w[i:i + 2]
                if piece not in out:
                    out.append(piece)
    return out[:24]


def _canon_map(concepts: list[dict]) -> dict[int, int]:
    """自动出现的小概念 / 替身节点映射到同实体的正常概念，避免把替身当成独立概念。"""
    entity_main: dict[int, int] = {}
    for c in concepts:
        eid = c.get("entity_id")
        if eid is not None and not int(c.get("auto_created") or 0):
            entity_main.setdefault(int(eid), int(c["id"]))
    canon: dict[int, int] = {}
    for c in concepts:
        cid = int(c["id"])
        if int(c.get("auto_created") or 0) and c.get("entity_id") is not None:
            canon[cid] = entity_main.get(int(c["entity_id"]), cid)
        else:
            canon[cid] = cid
    return canon


def _canon_concepts(ctx: dict) -> dict[int, dict]:
    canon = ctx.get("canon") or {}
    out: dict[int, dict] = {}
    for c in ctx.get("concepts") or []:
        cid = int(c["id"])
        if canon.get(cid, cid) == cid and not int(c.get("auto_created") or 0):
            out[cid] = c
    return out


def _build_context(conn, map_id: int, message: str, focus_concept_id: int | None = None) -> dict:
    """读取当前图状态（每次重新读取），构造给模型的精简上下文。

    v0.8：传了 focus_concept_id（用户点在某个概念上）时，默认查看范围 = 该概念 + 与它直接相连 / 相关的概念
    （小概念替身归并到本体）；之后 AI 可以通过 _expand_scope 逐层把相邻概念加入范围。
    """
    mrow = conn.execute(
        "SELECT id, title, graph_type, learner_profile_json FROM maps WHERE id = ? AND deleted_at IS NULL", (map_id,)
    ).fetchone()
    if mrow is None:
        raise NotFound("脑图不存在")
    gtype = mrow["graph_type"] if mrow["graph_type"] in GRAPH_TYPES else "knowledge"
    concepts = [dict(r) for r in conn.execute(
        "SELECT c.id, c.entity_id, c.name, c.definition, c.context, c.full_text, c.node_kind, c.group_id, "
        "c.mastery, c.role, c.display, c.auto_created, g.name AS group_name "
        "FROM concepts c LEFT JOIN map_groups g ON g.id = c.group_id WHERE c.map_id = ? ORDER BY c.id",
        (map_id,),
    )]
    groups = [dict(r) for r in conn.execute(
        "SELECT id, name, hub_id FROM map_groups WHERE map_id = ? ORDER BY sort_order, id", (map_id,)
    )]
    relations = [dict(r) for r in conn.execute(
        "SELECT r.id, r.source_id, r.target_id, r.type, r.explanation FROM relations r WHERE r.map_id = ? ORDER BY r.id",
        (map_id,),
    )]
    by_id = {int(c["id"]): c for c in concepts}
    canon = _canon_map(concepts)
    # 规范概念之间的邻接表（包含 related 等不画线的「相关概念」关系；双向）
    adj: dict[int, list[tuple[int, dict]]] = {}
    for r in relations:
        cs = canon.get(int(r["source_id"]), int(r["source_id"]))
        ct = canon.get(int(r["target_id"]), int(r["target_id"]))
        if cs == ct:
            continue
        adj.setdefault(cs, []).append((ct, r))
        adj.setdefault(ct, []).append((cs, r))

    focus = None
    if focus_concept_id is not None:
        try:
            fid = canon.get(int(focus_concept_id), int(focus_concept_id))
        except (TypeError, ValueError):
            fid = None
        if fid is not None and fid in by_id and not int(by_id[fid].get("auto_created") or 0):
            focus = by_id[fid]

    base = {
        "map": {"id": map_id, "title": mrow["title"], "graph_type": gtype,
                "graph_type_label": GRAPH_TYPE_LABELS.get(gtype, gtype)},
        "learner_profile": json.loads(mrow["learner_profile_json"] or "{}"),
        "concepts": concepts, "groups": groups, "relations": relations,
        "canon": canon, "adj": adj,
    }

    if focus is not None:
        fid = int(focus["id"])
        scope = {fid}
        for nb, _r in adj.get(fid, []):
            if nb in by_id and not int(by_id[nb].get("auto_created") or 0):
                scope.add(nb)
        matched = [c for c in concepts if int(c["id"]) in scope]
        matched_ids = set(scope)
        local_rel_ids: list[int] = []
        for r, cs, ct in _scope_relations({"relations": relations, "canon": canon, "scope_ids": scope}):
            local_rel_ids.append(int(r["id"]))
        excerpts: list[str] = []
        if matched:
            ids = [int(c["id"]) for c in matched[:4]]
            marks = ",".join("?" for _ in ids)
            rows = conn.execute(
                f"SELECT DISTINCT d.id, d.title, d.raw_text FROM node_sources ns JOIN documents d ON d.id = ns.document_id "
                f"WHERE ns.node_id IN ({marks}) LIMIT 2", tuple(ids)
            ).fetchall()
            for d in rows:
                text = str(d["raw_text"] or "").strip()
                if not text:
                    continue
                snippet = text[:1200]
                for c in matched[:4]:
                    idx = text.find(c["name"])
                    if idx >= 0:
                        snippet = text[max(0, idx - 200): idx + 800]
                        break
                excerpts.append(f"《{d['title']}》摘录：{snippet}")
        return {**base, "matched_ids": matched_ids, "local_rel_ids": local_rel_ids[:40], "excerpts": excerpts,
                "tokens": [], "focus_id": fid, "focus_name": focus["name"], "scope_ids": scope}

    tokens = _tokens(message)

    def score(c: dict) -> int:
        text = f"{c['name']} {c['definition']} {c['group_name'] or ''}"
        return sum(1 for t in tokens if t and t in text)

    matched = sorted([c for c in concepts if score(c) > 0], key=lambda c: (-score(c), int(c["id"])))[:12]
    if not matched and concepts:
        matched = concepts[:8]
    matched_ids = {int(c["id"]) for c in matched}
    local_rel_ids = []
    for r in relations:
        if int(r["source_id"]) in matched_ids or int(r["target_id"]) in matched_ids:
            local_rel_ids.append(int(r["id"]))
    local_rel_ids = local_rel_ids[:40]
    excerpts = []
    if matched:
        ids = [int(c["id"]) for c in matched[:4]]
        marks = ",".join("?" for _ in ids)
        rows = conn.execute(
            f"SELECT DISTINCT d.id, d.title, d.raw_text FROM node_sources ns JOIN documents d ON d.id = ns.document_id "
            f"WHERE ns.node_id IN ({marks}) LIMIT 2", tuple(ids)
        ).fetchall()
        for d in rows:
            text = str(d["raw_text"] or "").strip()
            if not text:
                continue
            snippet = text[:1200]
            for c in matched[:4]:
                idx = text.find(c["name"])
                if idx >= 0:
                    snippet = text[max(0, idx - 200): idx + 800]
                    break
            excerpts.append(f"《{d['title']}》摘录：{snippet}")
    return {**base, "matched_ids": matched_ids, "local_rel_ids": local_rel_ids, "excerpts": excerpts,
            "tokens": tokens, "focus_id": None, "focus_name": "", "scope_ids": None}


def _scope_relations(ctx_like: dict) -> list[tuple[dict, int, int]]:
    """当前查看范围内的关系（端点统一成规范概念 id）。"""
    scope = ctx_like.get("scope_ids") or set()
    canon = ctx_like.get("canon") or {}
    out: list[tuple[dict, int, int]] = []
    for r in ctx_like.get("relations") or []:
        cs = canon.get(int(r["source_id"]), int(r["source_id"]))
        ct = canon.get(int(r["target_id"]), int(r["target_id"]))
        if cs != ct and cs in scope and ct in scope:
            out.append((r, cs, ct))
    return out


def _frontier(ctx: dict) -> list[dict]:
    """当前范围外、但与范围内概念直接相连 / 相关的概念（按首次出现去重）。"""
    scope = ctx.get("scope_ids") or set()
    canon = ctx.get("canon") or {}
    canon_concepts = _canon_concepts(ctx)
    out: list[dict] = []
    seen: set[int] = set()
    for r in ctx.get("relations") or []:
        cs = canon.get(int(r["source_id"]), int(r["source_id"]))
        ct = canon.get(int(r["target_id"]), int(r["target_id"]))
        if cs == ct:
            continue
        if cs in scope and ct not in scope:
            inside, outside = cs, ct
        elif ct in scope and cs not in scope:
            inside, outside = ct, cs
        else:
            continue
        if outside in seen:
            continue
        c = canon_concepts.get(outside)
        ci = canon_concepts.get(inside)
        if c is None or ci is None:
            continue
        seen.add(outside)
        out.append({"id": outside, "name": c["name"], "via_id": inside, "via_name": ci["name"], "type": r["type"]})
        if len(out) >= 40:
            break
    return out


def _context_text(ctx: dict) -> str:
    m = ctx["map"]
    concepts = ctx["concepts"]
    groups = ctx["groups"]
    focus_id = ctx.get("focus_id")
    if focus_id:
        canon = ctx.get("canon") or {}
        scope = ctx.get("scope_ids") or set()
        canon_concepts = _canon_concepts(ctx)
        visible = [canon_concepts[i] for i in sorted(scope) if i in canon_concepts]
        rels = _scope_relations(ctx)
        all_concepts = [c for c in concepts if not int(c.get("auto_created") or 0)]
        lines = [
            f"脑图：{m['title']}（类型：{m['graph_type_label']}，当前查看范围：以选中的「{ctx.get('focus_name') or ''}」为中心，共 {len(visible)} 个概念、{len(rels)} 条关系；全图共 {len(all_concepts)} 个概念、{len(ctx['relations'])} 条关系）",
            f"用户当前选中的概念：[c{focus_id}] {ctx.get('focus_name') or ''}（用户说「它 / 这个概念 / 这个知识点」时指的就是它；请直接围绕它回答，不要反问指的是哪个概念）",
            f"学习者基础：{json.dumps(ctx['learner_profile'], ensure_ascii=False)}",
            "分组：" + ("；".join(f"[g{g['id']}] {g['name']}" for g in groups) or "（无）"),
            "节点（当前查看范围内 [c数字id] 短标题｜分组｜显示｜类型）：",
        ]
        for c in visible:
            flags = []
            if c["display"] == "small":
                flags.append("小概念")
            if c["node_kind"] != "concept":
                flags.append(c["node_kind"])
            if c["mastery"] == "known":
                flags.append("已掌握")
            lines.append(f"- [c{c['id']}] {c['name']}｜{c['group_name'] or '未分组'}｜{'/'.join(flags) or '正常'}")
        lines.append("关系（当前查看范围内 [r数字id] 源 -[类型]-> 目标）：")
        for r, cs, ct in rels:
            c1, c2 = canon_concepts.get(cs), canon_concepts.get(ct)
            if c1 is None or c2 is None:
                continue
            lines.append(f"- [r{r['id']}] [c{cs}] {c1['name']} -[{r['type']}]-> [c{ct}] {c2['name']}：{str(r['explanation'] or '')[:60]}")
        lines.append("当前查看范围的概念详情：")
        for c in visible:
            ft = str(c.get("full_text") or "").strip()
            lines.append(
                f"- [c{c['id']}] {c['name']}：{str(c['definition'] or '')[:300] or '（暂无解释）'}"
                + (f"｜完整文本：{ft[:300]}" if ft else "")
            )
        fr = _frontier(ctx)
        if fr:
            lines.append("可继续查看的相邻概念（不在当前范围；可按名称或 cID 请求查看）：")
            for item in fr:
                lines.append(f"- [c{item['id']}] {item['name']}（与 [c{item['via_id']}] {item['via_name']}：{item['type']}）")
        if ctx.get("excerpts"):
            lines.append("原文片段：")
            lines.extend(f"- {e}" for e in ctx["excerpts"])
        return "\n".join(lines)

    lines = [
        f"脑图：{m['title']}（类型：{m['graph_type_label']}，共 {len(concepts)} 个节点，{len(ctx['relations'])} 条关系）",
        f"学习者基础：{json.dumps(ctx['learner_profile'], ensure_ascii=False)}",
        "分组：" + ("；".join(f"[g{g['id']}] {g['name']}" for g in groups) or "（无）"),
        "节点（[c数字id] 短标题｜分组｜显示｜类型）：",
    ]
    for c in concepts[:120]:
        flags = []
        if c["auto_created"]:
            flags.append("自动出现")
        if c["display"] == "small":
            flags.append("小概念")
        if c["node_kind"] != "concept":
            flags.append(c["node_kind"])
        if c["mastery"] == "known":
            flags.append("已掌握")
        gname = c["group_name"] or "未分组"
        lines.append(f"- [c{c['id']}] {c['name']}｜{gname}｜{'/'.join(flags) or '正常'}")
    if len(concepts) > 120:
        lines.append(f"……其余 {len(concepts) - 120} 个节点未列出（可用搜索或直接按名称引用）")
    lines.append("关系（[r数字id] 源 -[类型]-> 目标）：")
    rel_shown = 0
    for r in ctx["relations"]:
        if rel_shown >= 120:
            break
        s = next((c for c in concepts if int(c["id"]) == int(r["source_id"])), None)
        t = next((c for c in concepts if int(c["id"]) == int(r["target_id"])), None)
        if s is None or t is None:
            continue
        lines.append(f"- [r{r['id']}] [c{s['id']}] {s['name']} -[{r['type']}]-> [c{t['id']}] {t['name']}：{str(r['explanation'] or '')[:40]}")
        rel_shown += 1
    if len(ctx["relations"]) > rel_shown:
        lines.append(f"……其余 {len(ctx['relations']) - rel_shown} 条关系未列出")
    lines.append("相关概念详情：")
    for c in concepts:
        if int(c["id"]) in ctx["matched_ids"]:
            ft = str(c.get("full_text") or "").strip()
            lines.append(
                f"- [c{c['id']}] {c['name']}：{str(c['definition'] or '')[:300] or '（暂无解释）'}"
                + (f"｜完整文本：{ft[:300]}" if ft else "")
            )
    if ctx["excerpts"]:
        lines.append("原文片段：")
        lines.extend(f"- {e}" for e in ctx["excerpts"])
    return "\n".join(lines)


def _resolve_scope_ref(ctx: dict, ref) -> int | None:
    """把 AI 请求查看的概念（名称 / cID / 数字 id）解析为规范概念 id。"""
    canon = ctx.get("canon") or {}
    canon_concepts = _canon_concepts(ctx)
    if isinstance(ref, bool):
        return None
    if isinstance(ref, (int, float)):
        cid = canon.get(int(ref), int(ref))
        return cid if cid in canon_concepts else None
    text = str(ref or "").strip()
    if not text:
        return None
    m = re.match(r"^\[?c(\d+)\]?$", text, re.I)
    if m:
        cid = canon.get(int(m.group(1)), int(m.group(1)))
        return cid if cid in canon_concepts else None
    if text.isdigit():
        cid = canon.get(int(text), int(text))
        return cid if cid in canon_concepts else None
    nk = re.sub(r"\s+", "", text).lower()
    for c in canon_concepts.values():
        if re.sub(r"\s+", "", str(c["name"])).lower() == nk:
            return int(c["id"])
    # 去掉书名号 / 引号后再试一次
    stripped = re.sub(r"[「」『』\"'“”《》]", "", text).strip()
    if stripped and stripped != text:
        return _resolve_scope_ref(ctx, stripped)
    return None


def _expand_scope(ctx: dict, refs: list, *, round_no: int = 1) -> list[dict]:
    """把 AI 请求查看的概念及其直接相连 / 相关的概念加入查看范围；返回可展示的步骤列表。"""
    scope = ctx.get("scope_ids")
    if scope is None:
        return []
    canon = ctx.get("canon") or {}
    adj = ctx.get("adj") or {}
    canon_concepts = _canon_concepts(ctx)
    steps: list[dict] = []
    for ref in refs or []:
        tid = _resolve_scope_ref(ctx, ref)
        if tid is None or tid in scope or tid not in canon_concepts:
            continue
        if len(scope) >= AI_SCOPE_MAX:
            break
        # 目标与当前范围的连接（用于展示「从 A 沿关系查看 B」）
        from_info = None
        for nb, r in adj.get(tid, []):
            if nb in scope and nb in canon_concepts:
                from_info = {"id": nb, "name": canon_concepts[nb]["name"], "type": r["type"]}
                break
        new_ids: list[int] = [tid]
        for nb, _r in adj.get(tid, []):
            if nb in scope or nb in new_ids:
                continue
            if nb in canon_concepts:
                new_ids.append(nb)
        room = max(0, AI_SCOPE_MAX - len(scope))
        allowed = new_ids[:room]
        if tid not in allowed:
            continue
        added_details = []
        for nid in allowed:
            if nid == tid:
                rel_type = from_info["type"] if from_info else ""
                via = from_info["id"] if from_info else None
            else:
                rel_type, via = "", tid
                for nb, r in adj.get(nid, []):
                    if nb == tid:
                        rel_type = r["type"]
                        break
                if not rel_type:
                    for nb, r in adj.get(nid, []):
                        if nb in scope or nb in allowed:
                            rel_type = r["type"]
                            via = nb
                            break
            added_details.append({"id": nid, "name": canon_concepts[nid]["name"], "type": rel_type, "via": via})
            scope.add(nid)
        if not added_details:
            continue
        target_name = canon_concepts[tid]["name"]
        head = (f"从「{from_info['name']}」（{from_info['type']}）查看到「{target_name}」"
                if from_info else f"查看「{target_name}」")
        extra = [a for a in added_details if a["id"] != tid]
        tail = ""
        if extra:
            tail = "，同时选中它的相邻概念：" + "、".join(
                f"「{x['name']}」" + (f"（{x['type']}）" if x.get("type") else "") for x in extra
            )
        steps.append({
            "round": round_no,
            "from": from_info,
            "target": {"id": tid, "name": target_name},
            "added": added_details,
            "concept_ids": sorted(scope),
            "message": head + tail,
        })
    ctx["matched_ids"] = set(scope)
    return steps


def _explore_rounds(ctx: dict, message: str, *, reasoning: str | None, model: str | None):
    """AI 按需逐层扩展查看范围：每轮询问模型要不要再看某些相邻概念，最多 AI_EXPLORE_MAX_ROUNDS 轮。"""
    if not ctx.get("focus_id"):
        return
    for round_no in range(1, AI_EXPLORE_MAX_ROUNDS + 1):
        prompt = (
            f"{_context_text(ctx)}\n\n已查看扩展轮次：{round_no - 1}\n用户问题：{message}\n\n"
            "请判断是否需要继续查看当前范围之外的概念；只输出 JSON：{\"explore\":[\"概念名或c数字id\"],\"reason\":\"简短理由\"}"
        )
        messages = [
            {"role": "system", "content": AI_EXPLORE_SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ]
        raw = llm.chat(messages, json_mode=True, temperature=0.1, model=model, kind="ai_explore",
                       expected_completion=200, reasoning=reasoning)
        try:
            data = llm.parse_json_object(raw)
        except ValueError:
            break
        refs = data.get("explore") if isinstance(data, dict) else None
        if isinstance(refs, str):
            refs = [refs]
        if not isinstance(refs, list) or not refs:
            break
        steps = _expand_scope(ctx, refs[:3], round_no=round_no)
        if not steps:
            break
        for st in steps:
            yield st
        if len(ctx["scope_ids"]) >= AI_SCOPE_MAX:
            break


def _ensure_chat(conn, map_id: int, chat_id: int | None, message: str) -> int:
    if chat_id:
        row = conn.execute("SELECT id FROM map_chats WHERE id = ? AND map_id = ?", (int(chat_id), map_id)).fetchone()
        if row is None:
            raise NotFound("对话不存在")
        return int(row["id"])
    now = now_iso()
    title = " ".join(str(message or "").split())[:30] or "新对话"
    cur = conn.execute(
        "INSERT INTO map_chats(map_id, title, created_at, updated_at) VALUES (?, ?, ?, ?)",
        (map_id, title, now, now),
    )
    return int(cur.lastrowid)


def _current_seq(conn, map_id: int) -> int:
    row = conn.execute("SELECT history_cursor FROM maps WHERE id = ?", (map_id,)).fetchone()
    return int(row["history_cursor"]) if row is not None else 0


def list_chats(map_id: int) -> list[dict]:
    with get_db() as conn:
        rows = conn.execute(
            "SELECT c.id, c.title, c.created_at, c.updated_at, "
            "(SELECT COUNT(*) FROM chat_messages m WHERE m.chat_id = c.id) AS message_count "
            "FROM map_chats c WHERE c.map_id = ? ORDER BY c.updated_at DESC, c.id DESC", (map_id,)
        ).fetchall()
        return [dict(r) for r in rows]


def create_chat(map_id: int, title: str = "") -> dict:
    with get_db() as conn:
        if conn.execute("SELECT 1 FROM maps WHERE id = ? AND deleted_at IS NULL", (map_id,)).fetchone() is None:
            raise NotFound("脑图不存在")
        now = now_iso()
        cur = conn.execute(
            "INSERT INTO map_chats(map_id, title, created_at, updated_at) VALUES (?, ?, ?, ?)",
            (map_id, (title or "新对话")[:60], now, now),
        )
        return {"id": int(cur.lastrowid), "map_id": map_id, "title": (title or "新对话")[:60],
                "created_at": now, "updated_at": now, "message_count": 0}


def get_chat(map_id: int, chat_id: int) -> dict:
    with get_db() as conn:
        chat = conn.execute("SELECT * FROM map_chats WHERE id = ? AND map_id = ?", (chat_id, map_id)).fetchone()
        if chat is None:
            raise NotFound("对话不存在")
        msgs = []
        for m in conn.execute(
            "SELECT id, role, content, actions_json, created_at FROM chat_messages WHERE chat_id = ? ORDER BY id",
            (chat_id,),
        ):
            try:
                actions = json.loads(m["actions_json"] or "[]")
            except json.JSONDecodeError:
                actions = []
            msgs.append({"id": m["id"], "role": m["role"], "content": m["content"],
                         "actions": actions, "created_at": m["created_at"]})
        return {"id": chat["id"], "map_id": map_id, "title": chat["title"],
                "created_at": chat["created_at"], "updated_at": chat["updated_at"], "messages": msgs}


def delete_chat(map_id: int, chat_id: int) -> dict:
    with get_db() as conn:
        cur = conn.execute("DELETE FROM map_chats WHERE id = ? AND map_id = ?", (chat_id, map_id))
        if cur.rowcount == 0:
            raise NotFound("对话不存在")
        return {"deleted": True, "id": chat_id}


def _add_message(conn, chat_id: int, role: str, content: str, actions: list | None = None) -> int:
    now = now_iso()
    cur = conn.execute(
        "INSERT INTO chat_messages(chat_id, role, content, actions_json, created_at) VALUES (?, ?, ?, ?, ?)",
        (chat_id, role, content, json.dumps(actions or [], ensure_ascii=False), now),
    )
    conn.execute("UPDATE map_chats SET updated_at = ? WHERE id = ?", (now, chat_id))
    return int(cur.lastrowid)


# ---------------------------------------------------------------- 写入：原子操作批

def _resolve_concept(conn, map_id: int, ref) -> dict | None:
    if ref is None:
        return None
    if isinstance(ref, (int, float)) or (isinstance(ref, str) and ref.strip().isdigit()):
        row = conn.execute(
            "SELECT * FROM concepts WHERE map_id = ? AND id = ?", (map_id, int(ref))
        ).fetchone()
        return dict(row) if row is not None else None
    text = str(ref).strip()
    m = re.match(r"^\[?c(\d+)\]?$", text)
    if m:
        row = conn.execute("SELECT * FROM concepts WHERE map_id = ? AND id = ?", (map_id, int(m.group(1)))).fetchone()
        if row is not None:
            return dict(row)
    key = re.sub(r"\s+", "", text).lower()
    rows = [dict(r) for r in conn.execute(
        "SELECT * FROM concepts WHERE map_id = ? AND lower(replace(name, ' ', '')) = ? ORDER BY auto_created, id",
        (map_id, key),
    )]
    return rows[0] if rows else None


def _resolve_group(conn, map_id: int, ref) -> dict | None:
    if ref is None or ref == "" or ref is False:
        return None
    if isinstance(ref, (int, float)) or (isinstance(ref, str) and ref.strip().isdigit()):
        row = conn.execute("SELECT * FROM map_groups WHERE map_id = ? AND id = ?", (map_id, int(ref))).fetchone()
        return dict(row) if row is not None else None
    text = str(ref).strip()
    m = re.match(r"^\[?g(\d+)\]?$", text)
    if m:
        row = conn.execute("SELECT * FROM map_groups WHERE map_id = ? AND id = ?", (map_id, int(m.group(1)))).fetchone()
        if row is not None:
            return dict(row)
    row = conn.execute("SELECT * FROM map_groups WHERE map_id = ? AND name = ?", (map_id, text)).fetchone()
    return dict(row) if row is not None else None


def _graph_type(conn, map_id: int) -> str:
    row = conn.execute("SELECT graph_type FROM maps WHERE id = ?", (map_id,)).fetchone()
    g = row["graph_type"] if row is not None else "knowledge"
    return g if g in GRAPH_TYPES else "knowledge"


def _ensure_group(conn, map_id: int, name: str, now: str) -> int:
    name = " ".join(str(name or "").split())[:30]
    if not name:
        raise BadInput("分组名不能为空")
    row = conn.execute("SELECT id FROM map_groups WHERE map_id = ? AND name = ?", (map_id, name)).fetchone()
    if row is not None:
        return int(row["id"])
    order = conn.execute("SELECT COALESCE(MAX(sort_order), 0) FROM map_groups WHERE map_id = ?", (map_id,)).fetchone()[0]
    cur = conn.execute(
        "INSERT INTO map_groups(map_id, name, hub_id, sort_order, created_at) VALUES (?, ?, NULL, ?, ?)",
        (map_id, name, int(order) + 1, now),
    )
    return int(cur.lastrowid)


def _apply_ops(conn, map_id: int, ops: list, *, dry_run: bool = False) -> list[dict]:
    """逐条校验并应用；返回执行结果（含 before/after 摘要）。任一非法抛 BadInput（调用方事务回滚）。"""
    now = now_iso()
    gtype = _graph_type(conn, map_id)
    allowed_types = set(RELATION_TYPES_BY_GRAPH[gtype])
    results: list[dict] = []
    if not isinstance(ops, list):
        raise BadInput("ops 必须是数组")
    if len(ops) > 60:
        raise BadInput("一次最多执行 60 个操作")
    for idx, op in enumerate(ops):
        if not isinstance(op, dict):
            raise BadInput(f"第 {idx + 1} 个操作格式不正确")
        kind = str(op.get("op") or "").strip()
        prefix = f"第 {idx + 1} 个操作（{kind or '空'}）"
        if kind == "add_concept":
            name = " ".join(str(op.get("name") or "").split())
            if not name:
                raise BadInput(f"{prefix}：缺少概念名称")
            if len(name) > 20:
                raise BadInput(f"{prefix}：短标题「{name}」超过 20 字，请把完整内容放到 definition/full_text")
            key = re.sub(r"\s+", "", name).lower()
            if conn.execute("SELECT 1 FROM concepts WHERE map_id = ? AND lower(replace(name,' ','')) = ?", (map_id, key)).fetchone():
                raise BadInput(f"{prefix}：概念「{name}」已存在")
            node_kind = str(op.get("node_kind") or "concept").strip().lower()
            if gtype != "question" or node_kind not in NODE_KINDS:
                node_kind = "concept"
            group_id = None
            if op.get("group"):
                g = _resolve_group(conn, map_id, op.get("group"))
                group_id = int(g["id"]) if g is not None else _ensure_group(conn, map_id, str(op.get("group")), now)
            display = "small" if op.get("display") == "small" else "normal"
            mastery = "known" if (gtype == "question" and op.get("mastery") == "known") else ""
            definition = str(op.get("definition") or "").strip()[:1200]
            full_text = str(op.get("full_text") or "").strip()[:4000]
            context = str(op.get("context") or "").strip()[:600]
            if not dry_run:
                ecur = conn.execute(
                    "INSERT INTO concept_entities(map_id, kind, name, norm_key, definition, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)", (map_id, node_kind, name, key, definition, now, now),
                )
                eid = int(ecur.lastrowid)
                cur = conn.execute(
                    """INSERT INTO concepts(map_id, entity_id, node_kind, name, norm_key, alias, definition,
                                            definition_custom, context, group_id, origin, mastery, role, user_edited,
                                            full_text, display, auto_created, auto_key, pos_x, pos_y, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, NULL, ?, 1, ?, ?, 'user', ?, '', 1, ?, ?, 0, '', NULL, NULL, ?, ?)""",
                    (map_id, eid, node_kind, name, key, definition, context, group_id, mastery,
                     full_text, display, now, now),
                )
                cid = int(cur.lastrowid)
            else:
                cid = None
            results.append({"op": kind, "ok": True, "concept_id": cid, "name": name,
                            "summary": f"新增概念「{name}」"})
        elif kind == "update_concept":
            c = _resolve_concept(conn, map_id, op.get("id") if op.get("id") is not None else op.get("concept"))
            if c is None:
                raise BadInput(f"{prefix}：找不到概念 {op.get('id') or op.get('concept')}")
            fields = op.get("fields") if isinstance(op.get("fields"), dict) else {}
            sets: dict = {}
            before: dict = {}
            if "name" in fields:
                nm = " ".join(str(fields["name"] or "").split())
                if not nm or len(nm) > 20:
                    raise BadInput(f"{prefix}：新名称不能为空且不超过 20 字")
                sets["name"] = nm
                sets["norm_key"] = re.sub(r"\s+", "", nm).lower()
                before["name"] = c["name"]
            for k in ("definition", "context", "full_text"):
                if k in fields:
                    limit = 1200 if k == "definition" else (600 if k == "context" else 4000)
                    sets[k] = str(fields[k] or "").strip()[:limit]
                    before[k] = c.get(k, "")
            if "definition" in fields:
                sets["definition_custom"] = 1
            if "mastery" in fields:
                sets["mastery"] = "known" if fields["mastery"] == "known" else ""
                before["mastery"] = c.get("mastery", "")
            if "display" in fields:
                sets["display"] = "small" if fields["display"] == "small" else "normal"
                before["display"] = c.get("display", "normal")
            if "group" in fields:
                gref = fields["group"]
                if gref in (None, "", False):
                    sets["group_id"] = None
                    before["group_id"] = c.get("group_id")
                else:
                    g = _resolve_group(conn, map_id, gref)
                    gid = int(g["id"]) if g is not None else _ensure_group(conn, map_id, str(gref), now)
                    sets["group_id"] = gid
                    before["group_id"] = c.get("group_id")
            if not sets:
                raise BadInput(f"{prefix}：没有可更新的字段")
            if not dry_run:
                marks = ", ".join(f"{k} = ?" for k in sets)
                conn.execute(
                    f"UPDATE concepts SET {marks}, user_edited = 1, updated_at = ? WHERE id = ? AND map_id = ?",
                    (*sets.values(), now, int(c["id"]), map_id),
                )
                if "name" in sets or "definition" in sets:
                    eid = c.get("entity_id")
                    if eid is not None and not int(c.get("auto_created") or 0):
                        if "name" in sets:
                            conn.execute(
                                "UPDATE concept_entities SET name = ?, norm_key = ?, updated_at = ? WHERE id = ? AND map_id = ?",
                                (sets["name"], sets["norm_key"], now, int(eid), map_id),
                            )
                            conn.execute("UPDATE concepts SET name = ?, updated_at = ? WHERE map_id = ? AND entity_id = ?",
                                         (sets["name"], now, map_id, int(eid)))
                        if "definition" in sets:
                            conn.execute(
                                "UPDATE concept_entities SET definition = ?, updated_at = ? WHERE id = ? AND map_id = ?",
                                (sets["definition"], now, int(eid), map_id),
                            )
            results.append({"op": kind, "ok": True, "concept_id": int(c["id"]),
                            "summary": f"修改概念「{c['name']}」", "before": before})
        elif kind == "delete_concept":
            c = _resolve_concept(conn, map_id, op.get("id") if op.get("id") is not None else op.get("concept"))
            if c is None:
                raise BadInput(f"{prefix}：找不到概念 {op.get('id') or op.get('concept')}")
            if not dry_run:
                if int(c.get("auto_created") or 0) or c.get("entity_id") is None:
                    conn.execute("DELETE FROM concepts WHERE id = ? AND map_id = ?", (int(c["id"]), map_id))
                    ids = [int(c["id"])]
                else:
                    ids = [int(x["id"]) for x in conn.execute(
                        "SELECT id FROM concepts WHERE map_id = ? AND entity_id = ?", (map_id, int(c["entity_id"]))
                    ).fetchall()]
                    marks = ",".join("?" for _ in ids)
                    conn.execute(f"DELETE FROM relations WHERE map_id = ? AND (source_id IN ({marks}) OR target_id IN ({marks}))",
                                 (map_id, *ids, *ids))
                    conn.execute(f"DELETE FROM node_sources WHERE node_id IN ({marks})", tuple(ids))
                    conn.execute(f"DELETE FROM evidence WHERE owner_kind = 'node' AND owner_id IN ({marks})", tuple(ids))
                    conn.execute("DELETE FROM concepts WHERE map_id = ? AND entity_id = ?", (map_id, int(c["entity_id"])))
                    conn.execute("DELETE FROM concept_entities WHERE id = ? AND map_id = ?", (int(c["entity_id"]), map_id))
            results.append({"op": kind, "ok": True, "concept_id": int(c["id"]),
                            "summary": f"删除概念「{c['name']}」及其关系"})
        elif kind == "merge_concepts":
            src = _resolve_concept(conn, map_id, op.get("source"))
            tgt = _resolve_concept(conn, map_id, op.get("target"))
            if src is None or tgt is None:
                raise BadInput(f"{prefix}：找不到要合并的概念")
            if int(src["id"]) == int(tgt["id"]) or (src.get("entity_id") is not None and src.get("entity_id") == tgt.get("entity_id")):
                raise BadInput(f"{prefix}：不能把概念合并到自身")
            if not dry_run:
                src_ids = [int(x["id"]) for x in conn.execute(
                    "SELECT id FROM concepts WHERE map_id = ? AND entity_id = ?", (map_id, src["entity_id"])
                ).fetchall()] if src.get("entity_id") is not None else [int(src["id"])]
                tgt_id = int(tgt["id"])
                marks = ",".join("?" for _ in src_ids)
                conn.execute(f"UPDATE relations SET source_id = ? WHERE map_id = ? AND source_id IN ({marks})",
                             (tgt_id, map_id, *src_ids))
                conn.execute(f"UPDATE relations SET target_id = ? WHERE map_id = ? AND target_id IN ({marks})",
                             (tgt_id, map_id, *src_ids))
                conn.execute("DELETE FROM relations WHERE map_id = ? AND source_id = target_id", (map_id,))
                conn.execute(f"DELETE FROM node_sources WHERE node_id IN ({marks})", tuple(src_ids))
                if op.get("keep_definition", True) and not str(tgt.get("definition") or "").strip() and str(src.get("definition") or "").strip():
                    conn.execute("UPDATE concepts SET definition = ? WHERE id = ?", (src["definition"], tgt_id))
                conn.execute(f"DELETE FROM concepts WHERE id IN ({marks}) AND map_id = ?", (*src_ids, map_id))
                if src.get("entity_id") is not None:
                    conn.execute("DELETE FROM concept_entities WHERE id = ? AND map_id = ?", (int(src["entity_id"]), map_id))
            results.append({"op": kind, "ok": True, "source": src["name"], "target": tgt["name"],
                            "summary": f"合并「{src['name']}」→「{tgt['name']}」"})
        elif kind == "add_relation":
            src = _resolve_concept(conn, map_id, op.get("source"))
            tgt = _resolve_concept(conn, map_id, op.get("target"))
            if src is None or tgt is None:
                raise BadInput(f"{prefix}：关系端点不存在")
            if int(src["id"]) == int(tgt["id"]):
                raise BadInput(f"{prefix}：不能添加自环关系")
            rtype = str(op.get("type") or "").strip().lower()
            if rtype not in RELATION_TYPES or rtype not in allowed_types:
                raise BadInput(f"{prefix}：关系类型「{rtype or '空'}」不适用于当前图类型")
            dup = conn.execute(
                "SELECT id FROM relations WHERE map_id = ? AND source_id = ? AND target_id = ? AND type = ?",
                (map_id, int(src["id"]), int(tgt["id"]), rtype),
            ).fetchone()
            if dup is not None:
                raise BadInput(f"{prefix}：同样的关系已存在")
            rid = None
            if not dry_run:
                cur = conn.execute(
                    "INSERT INTO relations(map_id, source_id, target_id, type, explanation, origin, user_edited, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, 'user', 1, ?, ?)",
                    (map_id, int(src["id"]), int(tgt["id"]), rtype, str(op.get("explanation") or "").strip()[:600], now, now),
                )
                rid = int(cur.lastrowid)
            results.append({"op": kind, "ok": True, "relation_id": rid,
                            "summary": f"新增关系「{src['name']}」-{rtype}→「{tgt['name']}」"})
        elif kind == "update_relation":
            rid = op.get("id")
            row = conn.execute("SELECT * FROM relations WHERE map_id = ? AND id = ?", (map_id, int(rid or 0))).fetchone()
            if row is None:
                raise BadInput(f"{prefix}：找不到关系 {rid}")
            fields = op.get("fields") if isinstance(op.get("fields"), dict) else {}
            sets = {}
            if "type" in fields:
                rtype = str(fields["type"] or "").strip().lower()
                if rtype not in RELATION_TYPES or rtype not in allowed_types:
                    raise BadInput(f"{prefix}：关系类型「{rtype or '空'}」不适用于当前图类型")
                sets["type"] = rtype
            if "explanation" in fields:
                sets["explanation"] = str(fields["explanation"] or "").strip()[:600]
            if not sets:
                raise BadInput(f"{prefix}：没有可更新的字段")
            if not dry_run:
                marks = ", ".join(f"{k} = ?" for k in sets)
                conn.execute(f"UPDATE relations SET {marks}, user_edited = 1, updated_at = ? WHERE id = ? AND map_id = ?",
                             (*sets.values(), now, int(row["id"]), map_id))
            results.append({"op": kind, "ok": True, "relation_id": int(row["id"]), "summary": f"修改关系 r{row['id']}"})
        elif kind == "delete_relation":
            rid = int(op.get("id") or 0)
            row = conn.execute("SELECT * FROM relations WHERE map_id = ? AND id = ?", (map_id, rid)).fetchone()
            if row is None:
                raise BadInput(f"{prefix}：找不到关系 {rid}")
            if not dry_run:
                conn.execute("DELETE FROM relations WHERE id = ? AND map_id = ?", (rid, map_id))
            results.append({"op": kind, "ok": True, "relation_id": rid, "summary": f"删除关系 r{rid}"})
        elif kind == "add_group":
            name = " ".join(str(op.get("name") or "").split())
            if not name:
                raise BadInput(f"{prefix}：缺少分组名")
            if conn.execute("SELECT 1 FROM map_groups WHERE map_id = ? AND name = ?", (map_id, name)).fetchone():
                raise BadInput(f"{prefix}：分组「{name}」已存在")
            gid = None if dry_run else _ensure_group(conn, map_id, name, now)
            results.append({"op": kind, "ok": True, "group_id": gid, "summary": f"新增分组「{name}」"})
        elif kind == "update_group":
            g = _resolve_group(conn, map_id, op.get("id"))
            if g is None:
                raise BadInput(f"{prefix}：找不到分组 {op.get('id')}")
            fields = op.get("fields") if isinstance(op.get("fields"), dict) else {}
            sets = {}
            if "name" in fields:
                nm = " ".join(str(fields["name"] or "").split())[:30]
                if not nm:
                    raise BadInput(f"{prefix}：分组名不能为空")
                sets["name"] = nm
            if "summary" in fields:
                sets["summary"] = str(fields["summary"] or "").strip()[:120]
            if not sets:
                raise BadInput(f"{prefix}：没有可更新的字段")
            if not dry_run:
                marks = ", ".join(f"{k} = ?" for k in sets)
                conn.execute(f"UPDATE map_groups SET {marks} WHERE id = ? AND map_id = ?", (*sets.values(), int(g["id"]), map_id))
            results.append({"op": kind, "ok": True, "group_id": int(g["id"]), "summary": f"修改分组「{g['name']}」"})
        elif kind == "delete_group":
            g = _resolve_group(conn, map_id, op.get("id"))
            if g is None:
                raise BadInput(f"{prefix}：找不到分组 {op.get('id')}")
            if not dry_run:
                conn.execute("UPDATE concepts SET group_id = NULL WHERE map_id = ? AND group_id = ?", (map_id, int(g["id"])))
                conn.execute("DELETE FROM map_groups WHERE id = ? AND map_id = ?", (int(g["id"]), map_id))
            results.append({"op": kind, "ok": True, "group_id": int(g["id"]), "summary": f"删除分组「{g['name']}」"})
        elif kind == "assign_group":
            c = _resolve_concept(conn, map_id, op.get("concept"))
            if c is None:
                raise BadInput(f"{prefix}：找不到概念 {op.get('concept')}")
            gref = op.get("group")
            gid = None
            if gref not in (None, "", False):
                g = _resolve_group(conn, map_id, gref)
                gid = int(g["id"]) if g is not None else (None if dry_run else _ensure_group(conn, map_id, str(gref), now))
            if not dry_run:
                conn.execute("UPDATE concepts SET group_id = ?, user_edited = 1, updated_at = ? WHERE id = ? AND map_id = ?",
                             (gid, now, int(c["id"]), map_id))
            results.append({"op": kind, "ok": True, "concept_id": int(c["id"]),
                            "summary": f"把「{c['name']}」移到分组 {gref or '（无）'}"})
        elif kind == "move_concept":
            c = _resolve_concept(conn, map_id, op.get("id") if op.get("id") is not None else op.get("concept"))
            if c is None:
                raise BadInput(f"{prefix}：找不到概念 {op.get('id') or op.get('concept')}")
            try:
                x, y = float(op.get("x")), float(op.get("y"))
            except (TypeError, ValueError):
                raise BadInput(f"{prefix}：坐标必须是数字")
            if not dry_run:
                conn.execute("UPDATE concepts SET pos_x = ?, pos_y = ?, updated_at = ? WHERE id = ? AND map_id = ?",
                             (x, y, now, int(c["id"]), map_id))
            results.append({"op": kind, "ok": True, "concept_id": int(c["id"]),
                            "summary": f"移动「{c['name']}」到 ({x:.0f}, {y:.0f})"})
        elif kind == "turn_small":
            c = _resolve_concept(conn, map_id, op.get("concept") if op.get("concept") is not None else op.get("id"))
            if c is None:
                raise BadInput(f"{prefix}：找不到概念 {op.get('concept') or op.get('id')}")
            display = "small" if op.get("display") == "small" else "normal"
            if not dry_run:
                conn.execute("UPDATE concepts SET display = ?, user_edited = 1, updated_at = ? WHERE id = ? AND map_id = ?",
                             (display, now, int(c["id"]), map_id))
            results.append({"op": kind, "ok": True, "concept_id": int(c["id"]),
                            "summary": f"把「{c['name']}」{'转为小概念' if display == 'small' else '恢复为普通节点'}"})
        elif kind == "set_learner":
            prof = op.get("learner_profile")
            if not isinstance(prof, dict):
                raise BadInput(f"{prefix}：learner_profile 必须是对象")
            if not dry_run:
                conn.execute("UPDATE maps SET learner_profile_json = ?, updated_at = ? WHERE id = ?",
                             (json.dumps(prof, ensure_ascii=False), now, map_id))
            results.append({"op": kind, "ok": True, "summary": "更新学习者基础"})
        elif kind == "tidy":
            results.append({"op": kind, "ok": True, "summary": "整图整理（重新布局）"})
        elif kind == "regenerate":
            results.append({"op": kind, "ok": True, "summary": "触发整图重新生成",
                            "graph_type": op.get("graph_type"), "prompt": op.get("prompt") or ""})
        else:
            raise BadInput(f"{prefix}：不支持的操作类型")
    return results


def apply_edit_batch(map_id: int, ops: list, *, chat_id: int | None = None, message_id: int | None = None,
                     label: str = "AI 编辑", request_id: str = "", base_seq: int | None = None,
                     preview: bool = False, reply: str = "") -> dict:
    """在一个事务里校验并提交一批原子操作；失败整批回滚；成功则版本快照 + 撤销一步 + 幂等记录。"""
    with get_db() as conn:
        mrow = conn.execute("SELECT id FROM maps WHERE id = ? AND deleted_at IS NULL", (map_id,)).fetchone()
        if mrow is None:
            raise NotFound("脑图不存在")
        if request_id:
            prev = conn.execute(
                "SELECT * FROM ai_edits WHERE map_id = ? AND request_id = ?", (map_id, request_id)
            ).fetchone()
            if prev is not None:
                try:
                    actions = json.loads(prev["actions_json"] or "[]")
                except json.JSONDecodeError:
                    actions = []
                return {"edit_id": prev["id"], "map_id": map_id, "actions": actions,
                        "summary": prev["summary"], "changed_count": prev["changed_count"],
                        "preview": False, "idempotent": True, "seq": _current_seq(conn, map_id)}
        cur_seq = _current_seq(conn, map_id)
        if base_seq is not None and int(base_seq) != cur_seq:
            raise Conflict("脑图在你查看之后已被修改（版本不一致），请刷新画布后再试")
        if preview:
            results = _apply_ops(conn, map_id, ops, dry_run=True)
            return {"edit_id": None, "map_id": map_id, "actions": results,
                    "summary": "预览：" + "；".join(r["summary"] for r in results[:6]),
                    "changed_count": len(results), "preview": True, "seq": cur_seq}
        if not ops:
            return {"edit_id": None, "map_id": map_id, "actions": [], "summary": "没有需要执行的修改",
                    "changed_count": 0, "preview": False, "seq": cur_seq}
        map_store.ensure_history(conn, map_id)
        # 自动 before_ai_edit 版本快照（与写入同事务）
        map_store.create_version(conn, map_id, "AI 编辑前", "before_ai_edit", auto=True)
        results = _apply_ops(conn, map_id, ops, dry_run=False)
        small_concepts.sync_small_concepts(conn, map_id)
        summary = "；".join(r["summary"] for r in results[:6]) + ("……" if len(results) > 6 else "")
        map_store.push_revision(conn, map_id, label or "AI 编辑")
        now = now_iso()
        cur = conn.execute(
            "INSERT INTO ai_edits(map_id, request_id, chat_id, message_id, label, actions_json, summary, changed_count, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (map_id, request_id or "", chat_id, message_id, label or "AI 编辑",
             json.dumps(results, ensure_ascii=False), summary, len(results), now),
        )
        edit_id = int(cur.lastrowid)
        if message_id:
            conn.execute("UPDATE chat_messages SET actions_json = ? WHERE id = ?",
                         (json.dumps({"edit_id": edit_id, "actions": results, "summary": summary}, ensure_ascii=False),
                          message_id))
        return {"edit_id": edit_id, "map_id": map_id, "actions": results, "summary": summary,
                "changed_count": len(results), "preview": False, "seq": _current_seq(conn, map_id)}


def undo_ai_edit(map_id: int, edit_id: int | None = None) -> dict:
    """撤销一次 AI 编辑（一步回到编辑前）。底层就是撤销栈的一步。"""
    with get_db() as conn:
        if conn.execute("SELECT 1 FROM maps WHERE id = ? AND deleted_at IS NULL", (map_id,)).fetchone() is None:
            raise NotFound("脑图不存在")
        if edit_id is not None:
            row = conn.execute("SELECT * FROM ai_edits WHERE id = ? AND map_id = ?", (int(edit_id), map_id)).fetchone()
            if row is None:
                raise NotFound("AI 编辑记录不存在")
        res = map_store.undo(conn, map_id)
        if res is None:
            raise Conflict("没有可撤销的编辑")
        if edit_id is not None:
            conn.execute("UPDATE ai_edits SET undone = 1 WHERE id = ?", (int(edit_id),))
        return {"ok": True, "undone": res, "map_id": map_id, "seq": _current_seq(conn, map_id)}


def _parse_edit_output(raw: str) -> dict:
    try:
        data = llm.parse_json_object(raw)
    except ValueError as exc:
        raise llm.LLMError(f"AI 编辑结果无法解析为 JSON：{exc}") from exc
    if not isinstance(data, dict):
        return {"reply": str(raw)[:500], "summary": "", "ops": []}
    ops = data.get("ops")
    if ops is None and isinstance(data.get("actions"), list):
        ops = data.get("actions")
    return {"reply": str(data.get("reply") or data.get("message") or "").strip(),
            "summary": str(data.get("summary") or "").strip(),
            "ops": ops if isinstance(ops, list) else []}


def chat(map_id: int, message: str, *, mode: str | None = None, chat_id: int | None = None,
         reasoning: str | None = None, preview: bool = False, base_seq: int | None = None,
         request_id: str = "", model: str | None = None, focus_concept_id: int | None = None) -> dict:
    """非流式对话：提问（只读）或改图（原子操作批，实时落图）。"""
    text = str(message or "").strip()
    if not text:
        raise BadInput("消息不能为空")
    if len(text) > 4000:
        raise BadInput("消息过长（最多 4000 字）")
    use_mode = _detect_mode(text, mode)
    with get_db() as conn:
        if conn.execute("SELECT 1 FROM maps WHERE id = ? AND deleted_at IS NULL", (map_id,)).fetchone() is None:
            raise NotFound("脑图不存在")
        cid = _ensure_chat(conn, map_id, chat_id, text)
        user_msg_id = _add_message(conn, cid, "user", text)
        ctx = _build_context(conn, map_id, text, focus_concept_id)
    if use_mode == "ask":
        trace: list[str] = []
        if ctx.get("focus_id"):
            for st in _explore_rounds(ctx, text, reasoning=reasoning, model=model):
                trace.append(st["message"])
        context_text = _context_text(ctx)
        messages = [
            {"role": "system", "content": AI_ASK_SYSTEM_PROMPT},
            {"role": "user", "content": f"{context_text}\n\n用户问题：{text}"},
        ]
        reply = llm.chat(messages, temperature=0.3, model=model, kind="ai_ask", expected_completion=600, reasoning=reasoning)
        reply = str(reply or "").strip()
        scope_ids = sorted(ctx["scope_ids"]) if ctx.get("scope_ids") is not None else sorted(ctx["matched_ids"])
        meta = {"actions": [], "mode": "ask", "concept_ids": scope_ids, "explore_trace": trace,
                "focus_id": ctx.get("focus_id")}
        with get_db() as conn:
            asst_id = _add_message(conn, cid, "assistant", reply, meta)
            seq = _current_seq(conn, map_id)
        return {"chat_id": cid, "message_id": asst_id, "mode": "ask", "reply": reply,
                "actions": [], "summary": "", "changed_count": 0, "edit_id": None, "preview": False,
                "seq": seq, "concept_ids": scope_ids, "explore_steps": trace, "focus_id": ctx.get("focus_id")}
    context_text = _context_text(ctx)
    # 改图模式
    messages = [
        {"role": "system", "content": AI_EDIT_SYSTEM_PROMPT},
        {"role": "user", "content": f"{context_text}\n\n用户要求：{text}\n\n请只输出 JSON：{{\"reply\":\"...\",\"summary\":\"...\",\"ops\":[...]}}"},
    ]
    raw = llm.chat(messages, json_mode=True, temperature=0.1, model=model, kind="ai_edit",
                   expected_completion=1200, reasoning=reasoning)
    with get_db() as conn:
        conn.execute(
            "INSERT INTO ai_traces(map_id, import_id, stage, ref, raw_text, created_at) VALUES (?, NULL, 'ai_edit', ?, ?, ?)",
            (map_id, f"chat-{cid}", raw, now_iso()),
        )
    parsed = _parse_edit_output(raw)
    ops = parsed["ops"]
    regen_ops = [o for o in ops if isinstance(o, dict) and o.get("op") == "regenerate"]
    batch_ops = [o for o in ops if not (isinstance(o, dict) and o.get("op") == "regenerate")]
    result = apply_edit_batch(
        map_id, batch_ops, chat_id=cid, label="AI 编辑", request_id=request_id,
        base_seq=base_seq, preview=preview, reply=parsed["reply"],
    )
    import_id = None
    if regen_ops and not preview:
        op = regen_ops[0]
        try:
            info = import_service.create_regenerate(
                map_id, prompt=str(op.get("prompt") or ""), graph_type=op.get("graph_type") or None,
                reasoning=reasoning,
            )
            import_id = info.get("import_id")
            result["actions"].append({"op": "regenerate", "ok": True, "import_id": import_id,
                                      "summary": "已触发整图重新生成（进入审阅，确认后替换整图）"})
            result["changed_count"] = len(result["actions"])
            if not result.get("summary"):
                result["summary"] = "触发整图重新生成"
        except Exception as exc:
            result["actions"].append({"op": "regenerate", "ok": False, "summary": f"触发重新生成失败：{exc}"})
            result["changed_count"] = len(result["actions"])
    elif regen_ops and preview:
        result["actions"].append({"op": "regenerate", "ok": True, "summary": "预览：将触发整图重新生成（未执行）"})
        result["changed_count"] = len(result["actions"])
    reply_text = parsed["reply"] or (f"已完成 {result['changed_count']} 处修改。" if result["changed_count"] else "没有需要执行的修改。")
    if result.get("preview") and ops:
        reply_text = (reply_text + "（预览模式：仅校验，未写入脑图）").strip()
    actions_payload = {"edit_id": result.get("edit_id"), "preview": result.get("preview"),
                       "actions": result["actions"], "summary": result["summary"],
                       "changed_count": result["changed_count"], "import_id": import_id}
    with get_db() as conn:
        if result.get("edit_id"):
            conn.execute("UPDATE ai_edits SET message_id = ? WHERE id = ?", (result["edit_id"], result["edit_id"]))
        asst_id = _add_message(conn, cid, "assistant", reply_text, actions_payload)
        if result.get("edit_id"):
            conn.execute("UPDATE ai_edits SET message_id = ? WHERE id = ?", (asst_id, result["edit_id"]))
        seq = _current_seq(conn, map_id)
    return {"chat_id": cid, "message_id": asst_id, "mode": "edit", "reply": reply_text,
            "actions": result["actions"], "summary": result["summary"],
            "changed_count": result["changed_count"], "edit_id": result.get("edit_id"),
            "preview": bool(result.get("preview")), "seq": seq, "import_id": import_id,
            "concept_ids": sorted(ctx["matched_ids"])}


def chat_stream_events(map_id: int, message: str, *, mode: str | None = None, chat_id: int | None = None,
                       reasoning: str | None = None, preview: bool = False, base_seq: int | None = None,
                       request_id: str = "", model: str | None = None, focus_concept_id: int | None = None):
    """SSE 事件生成器：start → (delta* | actions) → done / error。"""
    text = str(message or "").strip()
    if not text:
        raise BadInput("消息不能为空")
    use_mode = _detect_mode(text, mode)
    if use_mode == "edit":
        yield {"event": "start", "data": {"mode": "edit", "chat_id": chat_id}}
        try:
            res = chat(map_id, message, mode="edit", chat_id=chat_id, reasoning=reasoning,
                       preview=preview, base_seq=base_seq, request_id=request_id, model=model)
            yield {"event": "actions", "data": {"actions": res["actions"], "summary": res["summary"],
                                                "changed_count": res["changed_count"], "edit_id": res["edit_id"],
                                                "preview": res["preview"], "import_id": res["import_id"],
                                                "seq": res["seq"]}}
            yield {"event": "done", "data": {"chat_id": res["chat_id"], "message_id": res["message_id"],
                                             "reply": res["reply"], "mode": "edit", "edit_id": res["edit_id"],
                                             "actions": res["actions"], "summary": res["summary"],
                                             "changed_count": res["changed_count"], "preview": res["preview"],
                                             "seq": res["seq"], "import_id": res["import_id"],
                                             "concept_ids": res["concept_ids"]}}
        except Exception as exc:
            yield {"event": "error", "data": {"message": str(exc)}}
        return
    # ask 模式：流式输出
    with get_db() as conn:
        if conn.execute("SELECT 1 FROM maps WHERE id = ? AND deleted_at IS NULL", (map_id,)).fetchone() is None:
            raise NotFound("脑图不存在")
        cid = _ensure_chat(conn, map_id, chat_id, text)
        _add_message(conn, cid, "user", text)
        ctx = _build_context(conn, map_id, text, focus_concept_id)
    scope_ids = sorted(ctx["scope_ids"]) if ctx.get("scope_ids") is not None else sorted(ctx["matched_ids"])
    yield {"event": "start", "data": {"mode": "ask", "chat_id": cid, "concept_ids": scope_ids,
                                      "focus_id": ctx.get("focus_id"), "focus_name": ctx.get("focus_name") or "",
                                      "explore_steps": []}}
    chunks: list[str] = []
    trace: list[str] = []
    try:
        if ctx.get("focus_id"):
            for st in _explore_rounds(ctx, text, reasoning=reasoning, model=model):
                trace.append(st["message"])
                yield {"event": "explore", "data": st}
            scope_ids = sorted(ctx["scope_ids"])
        context_text = _context_text(ctx)
        messages = [
            {"role": "system", "content": AI_ASK_SYSTEM_PROMPT},
            {"role": "user", "content": f"{context_text}\n\n用户问题：{text}"},
        ]
        for delta in llm.stream_chat(messages, temperature=0.3, model=model, kind="ai_ask",
                                     expected_completion=600, reasoning=reasoning):
            if delta:
                chunks.append(delta)
                yield {"event": "delta", "data": {"text": delta}}
        reply = "".join(chunks).strip()
        meta = {"actions": [], "mode": "ask", "concept_ids": scope_ids, "explore_trace": trace,
                "focus_id": ctx.get("focus_id")}
        with get_db() as conn:
            asst_id = _add_message(conn, cid, "assistant", reply, meta)
            seq = _current_seq(conn, map_id)
        yield {"event": "done", "data": {"chat_id": cid, "message_id": asst_id, "reply": reply,
                                         "mode": "ask", "actions": [], "summary": "", "changed_count": 0,
                                         "edit_id": None, "preview": False, "seq": seq,
                                         "concept_ids": scope_ids, "explore_trace": trace,
                                         "focus_id": ctx.get("focus_id")}}
    except Exception as exc:
        yield {"event": "error", "data": {"message": str(exc)}}
