"""新问题图结构（题干组/条件/直线步骤链/派生条件）的逐问求解。

由 extraction.solve_question 委派；放在独立模块避免单文件过大。
"""

from __future__ import annotations


def solve_question(title: str, question: dict, shared_context: str = "", prior_answers: dict | None = None,
                   prompt: str = "", model: str | None = None, learner_profile: dict | None = None,
                   reasoning: str | None = None, trace=None, ref: str = "",
                   reserved_names: set[str] | None = None, stem_group: dict | None = None,
                   stem_conditions: list[dict] | None = None,
                   reserved_concepts: set[str] | None = None) -> dict:
    from . import evidence as ev
    from . import extraction as ex
    from . import llm
    from .constants import RELATION_TYPES, RELATION_TYPES_BY_GRAPH
    from .prompts_question import QUESTION_SOLVE_SYSTEM_PROMPT

    norm_key = ex.norm_key
    stem_group = stem_group or {}
    stem_conditions = stem_conditions or []
    qtext = f"{shared_context}\n\n{question.get('full_text') or question.get('short_title')}".strip()
    numbered, sentences = ev.number_sentences(qtext)
    prior_lines = [f"- {label}：{ans}" for label, ans in (prior_answers or {}).items()]
    cond_lines = "\n".join(f"- [{c['id']}] {c['text']}" for c in stem_conditions if c.get("id")) or "（无）"
    user_content = (
        f"文档标题：{title}\n当前题干组：{stem_group.get('title') or '题干组'}\n"
        f"题干组完整题干：\n{stem_group.get('full_text') or shared_context or '（无）'}\n\n"
        f"题干条件（uses_conditions / derived_from 只能引用这些 id）：\n{cond_lines}\n\n"
        f"当前小问（{question.get('label') or '唯一小问'}）：{question.get('full_text') or question.get('short_title')}\n"
    )
    if prior_lines:
        user_content += "\n前面小问已得结论（用到时用 requires 指向其 answer 短标题）：\n" + "\n".join(prior_lines) + "\n"
    if question.get("answer_hint"):
        user_content += f"\n参考答案（供核对，以正确推导为准）：{question['answer_hint']}\n"
    user_content += (
        f"\n原文句子（含 [S#] 编号，evidence_ids 只能引用这些编号）：\n{numbered}\n\n"
        f"{ex.learner_brief(learner_profile, 'question')}\n\n"
        "请只针对这一个小问按新结构求解并输出 JSON（question / answer / steps / derived_conditions / concepts / relations）。"
        "短标题 ≤20 字；完整题干、完整答案、完整解答放 full_text，绝不截断；"
        "主步骤用 kind=main，推导条件的步骤用 kind=derive 且填 condition=派生条件 key，不放进主步骤链。"
    )
    extra = (prompt or "").strip()
    if extra:
        user_content += f"\n\n用户的额外要求：\n{extra[:2000]}"
    raw = llm.chat(
        [{"role": "system", "content": QUESTION_SOLVE_SYSTEM_PROMPT}, {"role": "user", "content": user_content}],
        json_mode=True, temperature=0.1, model=model, kind="question_solve",
        expected_completion=2200, reasoning=reasoning,
    )
    if trace is not None:
        try:
            trace("question_solve", ref or question.get("label") or "q", raw)
        except Exception:
            pass
    try:
        data = llm.parse_json_object(raw)
    except ValueError as exc:
        raise llm.LLMError(f"小问「{question.get('short_title')}」求解结果无法解析为 JSON：{exc}") from exc
    if not isinstance(data, dict):
        data = {}

    used = set(reserved_names or set())
    known_concepts = set(reserved_concepts or set())

    def unique_name(name: str, suffix: str) -> str:
        """给结构节点（问题 / 答案 / 步骤 / 派生条件）取一个不与任何已有节点重名的短标题。"""
        if norm_key(name) not in used:
            return name
        cand = name[: max(1, ex.MAX_NAME_CHARS - len(suffix))] + suffix
        n = 2
        while norm_key(cand) in used:
            extra = f"{suffix}{n}"
            cand = name[: max(1, ex.MAX_NAME_CHARS - len(extra))] + extra
            n += 1
        return cand

    def node_from(obj, kind: str, fallback_name: str, display: str = "normal") -> dict:
        obj = obj if isinstance(obj, dict) else {}
        raw_title = str(obj.get("short_title") or obj.get("name") or obj.get("title") or fallback_name or "").strip()
        name, over = ex._short_title(raw_title or fallback_name)
        full = str(obj.get("full_text") or "").strip()
        if over and not full:
            full = raw_title
        return {
            "name": name or fallback_name[:ex.MAX_NAME_CHARS],
            "definition": str(obj.get("definition") or "").strip()[:ex.MAX_DEF_CHARS],
            "full_text": full[:ex.MAX_FULL_CHARS],
            "group": "", "display": display, "node_kind": kind,
            "mastery": "", "origin": obj.get("origin") or "inferred",
            "evidence": obj.get("evidence") or [], "evidence_ids": obj.get("evidence_ids") or [],
        }

    def str_list(raw_val) -> list[str]:
        if isinstance(raw_val, str):
            return [raw_val.strip()] if raw_val.strip() else []
        if isinstance(raw_val, (list, tuple)):
            return [str(x).strip() for x in raw_val if str(x).strip()]
        return []

    concepts_out: list[dict] = []
    q_node = node_from(data.get("question"), "question", question.get("short_title") or "题目")
    if norm_key(q_node["name"]) in used:
        q_node["name"] = unique_name(q_node["name"], f"·{question.get('label') or '问'}")
    used.add(norm_key(q_node["name"]))
    if not q_node["full_text"]:
        q_node["full_text"] = str(question.get("full_text") or "")[:ex.MAX_FULL_CHARS]
    a_node = node_from(data.get("answer"), "answer", f"{q_node['name']}答案")
    if norm_key(a_node["name"]) in used:
        a_node["name"] = unique_name(a_node["name"], f"·{question.get('label') or '答'}")
    used.add(norm_key(a_node["name"]))
    concepts_out.extend([q_node, a_node])
    sg_title = str(stem_group.get("title") or "").strip()
    if sg_title:
        # 让每个小问片段自带所属题干组（合并时与基础片段去重），这样 contains_question 在片段内
        # 就能通过校验，不会触发「关系引用了未列出的概念」警告或错误挂到第一个题干组。
        concepts_out.insert(0, {
            "name": sg_title, "definition": "题干组：承载整道大题的题干与条件",
            "full_text": str(stem_group.get("full_text") or "")[:ex.MAX_FULL_CHARS],
            "context": "", "group": "", "display": "normal", "node_kind": "stem_group",
            "mastery": "", "origin": "inferred", "evidence": [], "evidence_ids": [],
        })

    # 题干条件：hidden 的 condition 节点随片段带入，合并时去重
    stem_by_id: dict[str, dict] = {}
    for cond in stem_conditions:
        cid = str(cond.get("id") or "").strip()
        cname = str(cond.get("name") or "").strip()
        if not cid or not cname:
            continue
        text = str(cond.get("text") or cname).strip()
        stem_by_id[cid] = {"id": cid, "name": cname, "text": text}
        if not any(norm_key(c["name"]) == norm_key(cname) for c in concepts_out):
            # 片段里的题干条件副本只用于合并去重；正式的 source 来源由题干组基础片段持有，
            # 这里标 inferred 避免 sanitize_chunk 把无引文副本误判成「假原文依据」并产生警告。
            concepts_out.append({
                "name": cname, "definition": text[:ex.MAX_DEF_CHARS], "full_text": text[:ex.MAX_FULL_CHARS],
                "group": "", "display": "hidden", "node_kind": "condition",
                "mastery": "", "origin": "inferred", "evidence": [], "evidence_ids": [],
            })

    # 派生条件（可见 condition 节点）
    derived_nodes: list[tuple[dict, dict, str]] = []
    derived_by_key: dict[str, dict] = {}
    derived_by_norm: dict[str, dict] = {}
    condition_rename: dict[str, str] = {}
    for i, item in enumerate(data.get("derived_conditions") or []):
        if not isinstance(item, dict):
            continue
        dn = node_from(item, "condition", f"条件{i + 1}")
        orig_dn = norm_key(dn["name"])
        dn["name"] = unique_name(dn["name"], f"·条件{i + 1}")
        if orig_dn != norm_key(dn["name"]):
            condition_rename.setdefault(orig_dn, dn["name"])
        used.add(norm_key(dn["name"]))
        if reserved_names is not None:
            reserved_names.add(norm_key(dn["name"]))
        dkey = str(item.get("key") or item.get("id") or dn["name"]).strip()
        derived_nodes.append((dn, item, dkey))
        derived_by_key[dkey] = dn
        derived_by_key[dkey.lower()] = dn
        derived_by_norm[norm_key(dn["name"])] = dn
        concepts_out.append(dn)

    # 步骤（主步骤 / 推导步骤）
    step_info: list[dict] = []
    step_rename: dict[str, str] = {}
    for i, st in enumerate(data.get("steps") or []):
        if not isinstance(st, dict):
            continue
        sn = node_from(st, "step", f"步骤{i + 1}")
        orig_sn = norm_key(sn["name"])
        sn["name"] = unique_name(sn["name"], f"·{question.get('label') or i + 1}")
        if orig_sn != norm_key(sn["name"]):
            # 重名步骤（例如两道小问都叫「代入计算」）在模型原始 relations 里仍写原名：
            # 记录「原名 → 本小问实际短标题」，后面按 step_uses 的 source 映射回本小问的步骤，避免串到别的小问。
            step_rename.setdefault(orig_sn, sn["name"])
        used.add(norm_key(sn["name"]))
        if reserved_names is not None:
            reserved_names.add(norm_key(sn["name"]))
        kind = str(st.get("kind") or "").strip().lower()
        cond_key = str(st.get("condition") or "").strip()
        is_derive = kind == "derive" or bool(cond_key)
        step_info.append({
            "node": sn, "derive": is_derive, "condition": cond_key,
            "uses_conditions": str_list(st.get("uses_conditions")),
            "uses_derived": str_list(st.get("uses_derived")),
        })
        concepts_out.append(sn)
    main_steps = [it for it in step_info if not it["derive"]]
    derive_steps = [it for it in step_info if it["derive"]]

    def free_concept_name(short: str) -> str:
        """知识概念与题干组 / 问题 / 答案 / 步骤 / 条件重名时必须改名，避免不同种类节点被按名合并；
        与已有知识概念同名则保留，交给合并阶段按共享知识合并。"""
        if norm_key(short) not in used or norm_key(short) in known_concepts:
            return short
        n = 1
        while True:
            extra = "·知识" if n == 1 else f"·知识{n}"
            cand = short[: max(1, ex.MAX_NAME_CHARS - len(extra))] + extra
            if norm_key(cand) not in used or norm_key(cand) in known_concepts:
                return cand
            n += 1

    concept_rename: dict[str, str] = {}
    for item in data.get("concepts") or []:
        if not isinstance(item, dict):
            continue
        nm = str(item.get("name") or item.get("short_title") or "").strip()
        if not nm:
            continue
        short, over = ex._short_title(nm)
        full = str(item.get("full_text") or "").strip()
        if over and not full:
            full = nm
        renamed = free_concept_name(short)
        if renamed != short:
            concept_rename[norm_key(short)] = renamed
        short = renamed
        used.add(norm_key(short))
        known_concepts.add(norm_key(short))
        if reserved_concepts is not None:
            reserved_concepts.add(norm_key(short))
        if reserved_names is not None:
            reserved_names.add(norm_key(short))
        concepts_out.append({
            "name": short, "definition": str(item.get("definition") or "").strip()[:ex.MAX_DEF_CHARS],
            "full_text": full[:ex.MAX_FULL_CHARS], "group": "", "display": "normal", "node_kind": "concept",
            "mastery": "known" if item.get("boundary") in (True, 1, "1", "true", "True")
            or str(item.get("mastery") or "").lower() == "known" else "",
            "origin": item.get("origin") or "inferred",
            "evidence": item.get("evidence") or [], "evidence_ids": item.get("evidence_ids") or [],
        })

    relations_raw = [r for r in (data.get("relations") or []) if isinstance(r, dict)]
    for label, ans in (prior_answers or {}).items():
        aname, _ = ex._short_title(ans)
        for r in relations_raw:
            if norm_key(str(r.get("target") or "")) == norm_key(aname):
                if not any(norm_key(c["name"]) == norm_key(aname) for c in concepts_out):
                    concepts_out.append({"name": aname, "definition": "", "full_text": str(ans), "group": "",
                                         "display": "normal", "node_kind": "answer", "mastery": "",
                                         "origin": "inferred", "evidence": []})
                break

    rels: list[dict] = []
    seen_rel: set[tuple[str, str, str]] = set()

    def add_rel(src: str, tgt: str, rtype: str, expl: str = "", origin: str = "inferred", evidence=None) -> None:
        sk, tk = norm_key(src), norm_key(tgt)
        if not sk or not tk or sk == tk:
            return
        key = (sk, tk, rtype)
        if key in seen_rel:
            return
        seen_rel.add(key)
        rels.append({"source": src, "target": tgt, "type": rtype, "explanation": expl,
                     "origin": origin, "evidence": evidence or []})

    # 显式记录所属题干组（多道大题时靠这条关系把每个小问挂到正确的题干组，不能等校验器兜底）
    sg_title = str(stem_group.get("title") or "").strip()
    if sg_title:
        add_rel(sg_title, q_node["name"], "contains_question", "题干组包含该小问", q_node["origin"])
    # 临时 has_answer 供校验器识别小问→答案归属（最终由校验器移除）
    add_rel(q_node["name"], a_node["name"], "has_answer", "问题与参考答案的对应", q_node["origin"])
    if main_steps:
        add_rel(q_node["name"], main_steps[0]["node"]["name"], "has_step", "关键步骤", main_steps[0]["node"]["origin"])
        for i in range(len(main_steps) - 1):
            add_rel(main_steps[i]["node"]["name"], main_steps[i + 1]["node"]["name"], "step_next",
                    "按解题顺序的下一步", main_steps[i]["node"]["origin"])
        add_rel(main_steps[-1]["node"]["name"], a_node["name"], "step_next", "按解题顺序得到答案",
                main_steps[-1]["node"]["origin"])
    else:
        add_rel(q_node["name"], a_node["name"], "step_next", "直接得到答案", q_node["origin"])

    def resolve_cond(cid: str) -> str | None:
        rec = stem_by_id.get(str(cid).strip()) or stem_by_id.get(str(cid).strip().lower())
        return rec["name"] if rec else None

    def resolve_derived(key: str):
        raw_key = str(key).strip()
        return derived_by_key.get(raw_key) or derived_by_key.get(raw_key.lower()) or derived_by_norm.get(norm_key(raw_key))

    for it in main_steps + derive_steps:
        sn = it["node"]
        for cid in it["uses_conditions"]:
            tn = resolve_cond(cid)
            if tn:
                add_rel(sn["name"], tn, "step_uses", "该步骤用到的题干条件", sn["origin"])
        for dk in it["uses_derived"]:
            dn = resolve_derived(dk)
            if dn:
                add_rel(sn["name"], dn["name"], "step_uses", "该步骤用到的派生条件", sn["origin"])
        if it["derive"] and it["condition"]:
            dn = resolve_derived(it["condition"])
            if dn:
                add_rel(sn["name"], dn["name"], "step_uses", "推导得到该条件", sn["origin"])

    for dn, item, _dkey in derived_nodes:
        for cid in str_list(item.get("derived_from")):
            cn = resolve_cond(cid)
            if cn:
                add_rel(cn, dn["name"], "derives", "由题干条件推导得到", dn["origin"])

    for r in relations_raw:
        rtype = str(r.get("type") or "").strip().lower()
        if rtype in ("has_answer", "has_step", "step_next", "contains_question"):
            continue
        if rtype not in RELATION_TYPES or rtype not in set(RELATION_TYPES_BY_GRAPH["question"]):
            continue
        sk = norm_key(str(r.get("source") or ""))
        tk = norm_key(str(r.get("target") or ""))
        if rtype == "step_uses":
            rsrc = step_rename.get(sk, str(r.get("source") or ""))
            rtgt = concept_rename.get(tk) or condition_rename.get(tk) or str(r.get("target") or "")
        elif rtype == "requires":
            rsrc = step_rename.get(sk) or concept_rename.get(sk) or str(r.get("source") or "")
            rtgt = concept_rename.get(tk) or str(r.get("target") or "")
        else:
            rsrc = concept_rename.get(sk) or condition_rename.get(sk) or str(r.get("source") or "")
            rtgt = concept_rename.get(tk) or condition_rename.get(tk) or str(r.get("target") or "")
        add_rel(rsrc, rtgt, rtype,
                str(r.get("explanation") or "").strip()[:600], str(r.get("origin") or "inferred"),
                r.get("evidence") or [])

    fragment = {"concepts": concepts_out, "relations": rels, "groups": []}
    return ex.sanitize_chunk(fragment, title=title, graph_type="question", chunk_text=qtext, sentences=sentences)
