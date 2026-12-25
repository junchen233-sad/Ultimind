"""新问题图结构（题干组 → 小问 → 直线步骤链 → 答案）的校验器。

放在独立模块里，避免与 extraction.py 互相导入；入口由 extraction.validate_question 根据
payload 是否带题干组 / 隐藏条件自动分派。
"""

from __future__ import annotations

from .constants import RELATION_TYPES, RELATION_TYPES_BY_GRAPH


def is_stem_question_payload(payload: dict) -> bool:
    for c in payload.get("concepts") or []:
        if not isinstance(c, dict):
            continue
        if str(c.get("node_kind") or "") == "stem_group" or str(c.get("display") or "") == "hidden":
            return True
    for r in payload.get("relations") or []:
        if isinstance(r, dict) and str(r.get("type") or "") == "contains_question":
            return True
    return False


def validate_stem_question(payload: dict, learner_profile: dict | None = None) -> dict:
    """新问题图结构校验：题干组 → 包含小问 → 问题 →（关键步骤）第一步 →（下一步骤）… → 答案；
    题干条件为 hidden 的 condition 节点（只在题干组相关概念里显示），派生条件为可见 condition 节点。"""
    from . import extraction as ex

    norm_key = ex.norm_key
    warnings: list[str] = []
    dropped: list[str] = []
    issues: list[dict] = list(payload.get("quality_issues") or [])
    allowed = set(RELATION_TYPES_BY_GRAPH["question"])
    concepts = ex._normalize_concepts_base(payload.get("concepts") or [], "question")
    concepts, relations = ex._dedupe_concepts_by_fold(concepts, list(payload.get("relations") or []), warnings)
    relations = ex._normalize_relation_base(relations, concepts, allowed, warnings, "question")
    by_norm = {norm_key(c["name"]): c for c in concepts}

    def ensure_kind(kind: str, name: str, **extra) -> dict:
        c = ex._mk_concept(name, node_kind=kind, **extra)
        concepts.append(c)
        by_norm[norm_key(name)] = c
        return c

    stem_groups = [c for c in concepts if c["node_kind"] == "stem_group"]
    if not stem_groups:
        sg = ensure_kind("stem_group", "题干组", full_text=str(payload.get("shared_context") or ""))
        stem_groups = [sg]
        warnings.append("缺少题干组节点，已补充「题干组」。")
    questions = [c for c in concepts if c["node_kind"] == "question"]
    if not questions:
        q = ensure_kind("question", "题目")
        warnings.append("缺少问题节点，已补充「题目」节点。")
        questions = [q]
    q_norms = [norm_key(q["name"]) for q in questions]
    sg_norms = [norm_key(g["name"]) for g in stem_groups]

    # 题干组 → 小问（包含小问）；缺失时挂到第一个题干组
    contains: list[dict] = []
    q_to_sg: dict[str, str] = {}
    for r in relations:
        if r["type"] != "contains_question":
            continue
        s, t = norm_key(r["source"]), norm_key(r["target"])
        if s in sg_norms and t in q_norms and t not in q_to_sg:
            q_to_sg[t] = s
            contains.append({"source": by_norm[s]["name"], "target": by_norm[t]["name"],
                             "type": "contains_question", "explanation": r.get("explanation") or "题干组包含该小问",
                             "origin": r.get("origin") or "ai", "evidence": list(r.get("evidence") or [])})
    for qn in q_norms:
        if qn in q_to_sg:
            continue
        s = sg_norms[0]
        q_to_sg[qn] = s
        contains.append({"source": by_norm[s]["name"], "target": by_norm[qn]["name"],
                         "type": "contains_question", "explanation": "题干组包含该小问",
                         "origin": "ai", "evidence": []})
        warnings.append(f"小问「{by_norm[qn]['name']}」未归属题干组，已挂到「{by_norm[s]['name']}」。")

    # 临时用旧 has_answer 建立 小问→答案归属（最终不保留 has_answer 边）
    answers = [c for c in concepts if c["node_kind"] == "answer"]
    has_answer = [r for r in relations if r["type"] == "has_answer"]
    claimed_answers: set[str] = set()
    answer_of_q: dict[str, str] = {}
    answer_norms = {norm_key(a["name"]) for a in answers}
    for qn in q_norms:
        cand = next((r for r in has_answer
                     if norm_key(r["source"]) == qn and norm_key(r["target"]) in answer_norms
                     and norm_key(r["target"]) not in claimed_answers), None)
        if cand is not None:
            claimed_answers.add(norm_key(cand["target"]))
            answer_of_q[qn] = norm_key(cand["target"])
    for qn in q_norms:
        if qn in answer_of_q:
            continue
        free = next((norm_key(a["name"]) for a in answers if norm_key(a["name"]) not in claimed_answers), None)
        if free is None:
            base = "答案" if len(q_norms) == 1 else f"{by_norm[qn]['name']}·答案"
            nm = base[:ex.MAX_NAME_CHARS]
            if norm_key(nm) in by_norm:
                nm = (nm + "·答")[:ex.MAX_NAME_CHARS]
            a = ensure_kind("answer", nm)
            answers.append(a)
            answer_norms.add(norm_key(a["name"]))
            warnings.append(f"已为「{by_norm[qn]['name']}」补充答案节点。")
            free = norm_key(a["name"])
        claimed_answers.add(free)
        answer_of_q[qn] = free
    for a in answers:
        if norm_key(a["name"]) not in claimed_answers:
            a["node_kind"] = "concept"
            warnings.append(f"答案节点「{a['name']}」没有对应小问，已改为知识概念。")

    step_norms = [norm_key(c["name"]) for c in concepts if c["node_kind"] == "step"]
    step_set = set(step_norms)
    orig_has_step = [r for r in relations if r["type"] == "has_step"]
    orig_step_next = [r for r in relations if r["type"] == "step_next"]
    step_owner: dict[str, str] = {}
    for r in orig_has_step:
        s, t = norm_key(r["source"]), norm_key(r["target"])
        if s in q_norms and t in step_set and t not in step_owner:
            step_owner[t] = s
    for _ in range(len(step_norms) + 1):
        changed = False
        for r in orig_step_next:
            s, t = norm_key(r["source"]), norm_key(r["target"])
            if s in step_owner and t in step_set and t not in step_owner:
                step_owner[t] = step_owner[s]
                changed = True
        if not changed:
            break

    chain_rels: list[dict] = []
    for qn in q_norms:
        group_steps = [sn for sn in step_norms if step_owner.get(sn) == qn]
        if not group_steps:
            chain_rels.append({"source": by_norm[qn]["name"], "target": by_norm[answer_of_q[qn]]["name"],
                               "type": "step_next", "explanation": "直接得到答案", "origin": "ai", "evidence": []})
            continue
        gset = set(group_steps)
        nxt: dict[str, list[str]] = {}
        indeg = {n: 0 for n in group_steps}
        for r in orig_step_next:
            s, t = norm_key(r["source"]), norm_key(r["target"])
            if s in gset and t in gset and s != t:
                nxt.setdefault(s, []).append(t)
                indeg[t] = indeg.get(t, 0) + 1
        heads = [n for n in group_steps if indeg.get(n, 0) == 0]
        order: list[str] = []
        if len(heads) == 1:
            cur = heads[0]
            visited = {cur}
            seq = [cur]
            while cur in nxt and nxt[cur]:
                cand = next((x for x in nxt[cur] if x not in visited), None)
                if cand is None:
                    break
                visited.add(cand)
                seq.append(cand)
                cur = cand
            if len(seq) == len(group_steps):
                order = seq
        if len(order) != len(group_steps):
            order = [sn for sn in step_norms if sn in gset]
        chain_rels.append({"source": by_norm[qn]["name"], "target": by_norm[order[0]]["name"],
                           "type": "has_step", "explanation": "关键步骤", "origin": "ai", "evidence": []})
        for i in range(len(order) - 1):
            chain_rels.append({"source": by_norm[order[i]]["name"], "target": by_norm[order[i + 1]]["name"],
                               "type": "step_next", "explanation": "按解题顺序的下一步", "origin": "ai", "evidence": []})
        chain_rels.append({"source": by_norm[order[-1]]["name"], "target": by_norm[answer_of_q[qn]]["name"],
                           "type": "step_next", "explanation": "按解题顺序得到答案", "origin": "ai", "evidence": []})

    kinds = {norm_key(c["name"]): c["node_kind"] for c in concepts}

    def endpoint_ok(rtype: str, sk: str, tk: str) -> bool:
        skind, tkind = kinds.get(sk), kinds.get(tk)
        if rtype == "contains_question":
            return skind == "stem_group" and tkind == "question"
        if rtype == "has_step":
            return skind == "question" and tkind == "step"
        if rtype == "step_next":
            return skind in ("step", "question") and tkind in ("step", "answer")
        if rtype == "step_uses":
            return skind == "step" and tkind in ("condition", "concept")
        if rtype == "derives":
            return skind in ("condition", "concept") and tkind in ("condition", "concept")
        if rtype == "requires":
            return skind in ("question", "step", "concept", "condition") and tkind in ("concept", "answer")
        if rtype == "related":
            if skind == "stem_group" and tkind == "condition":
                return True
            return skind in ("concept", "condition") and tkind in ("concept", "condition")
        if rtype == "precedes":
            return False
        return skind in ("concept", "condition") and tkind in ("concept", "condition")

    # 题干条件条目（hidden condition）必须能在题干组的「相关概念」里找到：即使模型漏给 related，
    # 也补一条 题干组 → 条件 的隐性关联，否则小概念点击跳转与条件列表会缺失。
    linked_hidden: set[str] = set()
    for r in relations:
        if r["type"] == "related":
            s, t = norm_key(r["source"]), norm_key(r["target"])
            if s in sg_norms and t in by_norm and by_norm[t]["node_kind"] == "condition" \
                    and (by_norm[t].get("display") or "normal") == "hidden":
                linked_hidden.add(t)
    extra_related: list[dict] = []
    for c in concepts:
        if c["node_kind"] != "condition" or (c.get("display") or "normal") != "hidden":
            continue
        cn = norm_key(c["name"])
        if cn in linked_hidden:
            continue
        extra_related.append({
            "source": by_norm[sg_norms[0]]["name"], "target": c["name"], "type": "related",
            "explanation": "题干条件", "origin": "ai", "evidence": [],
        })
        warnings.append(f"题干条件「{c['name']}」缺少所属题干组，已挂到「{by_norm[sg_norms[0]]['name']}」的相关概念。")

    other_rels: list[dict] = list(extra_related)
    for r in relations:
        if r["type"] in ("has_answer", "has_step", "step_next", "contains_question"):
            continue
        sk, tk = norm_key(r["source"]), norm_key(r["target"])
        if not endpoint_ok(r["type"], sk, tk):
            label = RELATION_TYPES.get(r["type"], {}).get("label", r["type"])
            warnings.append(f"关系 {r['source']} -[{label}]-> {r['target']} 的端点不符合问题图语义，已忽略。")
            continue
        other_rels.append(r)
    relations = contains + chain_rels + other_rels

    requires = [r for r in relations if r["type"] == "requires"]
    non_requires = [r for r in relations if r["type"] != "requires"]
    adj: dict[str, set[str]] = {}

    def reach(a: str, b: str) -> bool:
        stack = [a]
        seen = {a}
        while stack:
            cur = stack.pop()
            if cur == b:
                return True
            for x in adj.get(cur, ()):
                if x not in seen:
                    seen.add(x)
                    stack.append(x)
        return False

    kept_requires: list[dict] = []
    for r in requires:
        s, t = norm_key(r["source"]), norm_key(r["target"])
        if s == t:
            continue
        if reach(t, s):
            warnings.append(f"已删除成环的前置关系：{r['source']} → {r['target']}。")
            continue
        kept_requires.append(r)
        adj.setdefault(s, set()).add(t)
    relations = non_requires + kept_requires

    boundary_norms = {norm_key(c["name"]) for c in concepts if c["mastery"] == "known"}
    if boundary_norms:
        kept_b: list[dict] = []
        removed_b = 0
        for r in relations:
            if r["type"] == "requires" and norm_key(r["source"]) in boundary_norms:
                removed_b += 1
                continue
            kept_b.append(r)
        if removed_b:
            warnings.append(f"边界节点不再向外展开：已移除 {removed_b} 条由已掌握概念出发的前置关系。")
        relations = kept_b

    out_map: dict[str, list[str]] = {}
    for r in relations:
        out_map.setdefault(norm_key(r["source"]), []).append(norm_key(r["target"]))
    reachable = set(q_norms) | set(sg_norms) | set(step_norms)
    stack = list(reachable)
    while stack:
        cur = stack.pop()
        for nxt in out_map.get(cur, ()):
            if nxt not in reachable:
                reachable.add(nxt)
                stack.append(nxt)
    for c in concepts:
        if c["node_kind"] == "concept" and norm_key(c["name"]) not in reachable:
            msg = f"知识「{c['name']}」与本题无关（从问题不可达）"
            warnings.append(msg + "，已记录为质检问题。")
            issues.append(ex._issue("question_unrelated", f"concept:{c['name']}", msg, ["remove", "connect", "keep"]))

    ex._degree_warnings(concepts, relations, warnings, threshold=ex.COURSE_STAR_DEGREE,
                        label="问题图结构度偏高，建议拆分中间步骤或知识节点。")
    groups = ex._clean_groups(payload.get("groups") or [], concepts, warnings, dissolve_single=False)
    entry = by_norm[sg_norms[0]]["name"] if sg_norms else (by_norm[q_norms[0]]["name"] if q_norms else "")
    out = dict(payload)
    out.update({"graph_type": "question", "concepts": concepts, "relations": relations,
                "groups": groups, "entry": entry, "warnings": warnings,
                "quality_issues": ex._dedupe_issues(issues)})
    return {"payload": out, "warnings": warnings, "dropped": dropped}
