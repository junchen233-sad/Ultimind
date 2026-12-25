"""概念抽取（v0.7）：分块 → 分类型提示词调用模型 → 确定性校验/合并/整合 → 质检与带定位修复 → 待审阅提案。

- 知识点 / 课程：骨架规划（短文档全文；长文档标题树+摘要+关键结论）→ 逐段抽取（句编号 + 三来源证据）
  → 跨段合并 → 全局整合（稳定节点 ID、疑似重复给完整定义与证据）→ 校验 → 质检 + 带定位修复重试一次。
- 问题图：先分题分问（question_plan）→ 逐问求解（question_solve）→ 合并共享知识 → 校验 → 质检修复。
- **AI 只做语义抽取**；切片、检查点、重复 ID/类型/自环/重复关系等安全修复由程序确定性完成；
  概念删除、语义合并、主干调整、步骤归属、跨小问关系只作为质检问题交给模型修复（带错误定位）或留 warning 进审阅，
  校验器不再静默删除 / 合并 / 改主干。
- **短标题与全文分离**：name 是画布短标题（≤20 字）；full_text 保存完整题干 / 答案 / 解答 / 完整表述，永不截断。
- **证据三来源**：程序先把原文切成句子并编号 [S1]…；模型给 evidence_ids 与 origin(explicit|inferred|external)，
  命中原文 → origin=source；推断 → inferred；外部知识 → ai。
- 所有模型原始输出通过 trace 回调写入 ai_traces 表（stage / ref / raw_text），便于审计。

提案格式（payload_json 与审阅页同构）：
{"graph_type", "concepts": [...], "relations": [...], "groups": [...], "entry", "warnings": [...],
 "quality_issues": [{"rule","target","message","allowed_actions"}], "repair": {...}}
"""

from __future__ import annotations

import re

from . import evidence as ev
from . import llm, prompts_course, prompts_question
from .config import get_settings
from .constants import (
    DEFAULT_RELATION_TYPE,
    GRAPH_TYPES,
    NODE_KINDS,
    RELATION_TYPES,
    RELATION_TYPES_BY_GRAPH,
)
from .params import is_weak_foundation, learner_brief, normalize_learner_profile
from .prompts_knowledge import (
    CONSOLIDATE_SYSTEM_PROMPT,
    EXTRACT_SYSTEM_PROMPT,
    SKELETON_SYSTEM_PROMPT,
)

MAX_NAME_CHARS = 20          # 画布短标题上限（超过时全文进 full_text，短标题再概括）
MAX_FULL_CHARS = 4000        # full_text 上限（防止极端异常输入；正常题干/答案/解答不会截断）
MAX_DEF_CHARS = 1200
MAX_CONTEXT_CHARS = 600
HUB_WARN_DEGREE = 8          # 逐段抽取时的宽松提醒（沿用旧行为）
HUB_WARN_DEGREE_STRICT = 6   # 新校验器：结构度 > 6 记星型警告
COURSE_STAR_DEGREE = 5       # 课程 / 问题：结构度 > 5 记星型警告
GROUP_MAX_CHARS = 30
SKELETON_MAX_GROUPS = 8
# 骨架阶段：短/中等文档给全文（≤ SKELETON_FULL_DOC_BUDGET 字），长文档给标题树 + 每节摘要与关键结论
SKELETON_FULL_DOC_BUDGET = 9000
SKELETON_OUTLINE_BUDGET = 9000

# 课程/视频/题库元信息：绝不能进概念网络
BOILERPLATE_PATTERNS = [
    re.compile(r"^(必修|选修|选择性必修)[一二三四五六七八九十\d]*$"),
    re.compile(r"^(高|初)[一二三]?(化学|数学|物理|生物|英语|语文|政治|历史|地理)?$"),
    re.compile(r"^(高|初)[一二三](化学|数学|物理|生物|英语|语文|政治|历史|地理)$"),
    re.compile(r"^(大)?合集$"),
    re.compile(r"^(长期更新|持续更新|从零开始|从零开始拯救|拯救学渣|学渣|零基础|同步课程|网课|视频|课程|讲座)$"),
    re.compile(r"^(p|P|第)?\d+(讲|课|集|p|P)?$"),
    re.compile(r"^第[一二三四五六七八九十百\d]+[课章节讲]$"),
    re.compile(r"^题型[一二三四五六七八九十\d]+$"),
    re.compile(r"^[两二三四五六七八九十\d]+秒(之内|内)?(给出)?(答案|解题)?$"),
    re.compile(r"^(up主|UP主|up|老师|up主老师|老师好)$"),
]
# 去掉“的/地/得/之”后再比较，用于折叠“物质的转化 / 物质转化”这类同义写法
FOLD_PARTICLES = re.compile(r"[的地得之]")
_SPACE = re.compile(r"\s+")

PROMPT_SETS = {
    "knowledge": (SKELETON_SYSTEM_PROMPT, EXTRACT_SYSTEM_PROMPT, CONSOLIDATE_SYSTEM_PROMPT),
    "course": (
        prompts_course.COURSE_SKELETON_SYSTEM_PROMPT,
        prompts_course.COURSE_EXTRACT_SYSTEM_PROMPT,
        prompts_course.COURSE_CONSOLIDATE_SYSTEM_PROMPT,
    ),
    "question": (
        prompts_question.QUESTION_SKELETON_SYSTEM_PROMPT,
        prompts_question.QUESTION_EXTRACT_SYSTEM_PROMPT,
        prompts_question.QUESTION_CONSOLIDATE_SYSTEM_PROMPT,
    ),
}


def _gtype(graph_type: str | None) -> str:
    g = str(graph_type or "knowledge").strip().lower()
    return g if g in GRAPH_TYPES else "knowledge"


def norm_key(name: str) -> str:
    """概念规范化键：去空白 + 小写。全系统统一用它判断“是不是同一个概念”。"""
    return _SPACE.sub("", (name or "").strip().lower())


def fold_key(name: str) -> str:
    """消歧用折叠键：在 norm_key 基础上再去掉常见虚词，用于识别“物质转化/物质的转化”。"""
    return FOLD_PARTICLES.sub("", norm_key(name))


def _clean_group(raw) -> str:
    """分组名规范化：折叠空白、去掉书名号/引号包裹，限制长度。"""
    name = _SPACE.sub(" ", str(raw or "").strip())
    name = name.strip("「」『』《》\"'“”‘’【】[]")
    return name[:GROUP_MAX_CHARS].strip()


def _short_title(raw, limit: int = MAX_NAME_CHARS) -> tuple[str, bool]:
    """把原始长标题概括成画布短标题（≤ limit 字），返回 (短标题, 是否超长)。绝不截断全文——全文另存 full_text。"""
    text = _SPACE.sub(" ", str(raw or "").strip()).strip('「」『』《》"\'“”‘’')
    if len(text) <= limit:
        return text, False
    cut = text[:limit]
    for sep in ("，", ",", "。", "；", ";", "：", ":", "（", "(", "—", "-"):
        idx = cut.rfind(sep)
        if idx >= max(4, limit // 2):
            cut = cut[:idx]
            break
    cut = cut.strip(" ，,。；;：:、")
    return (cut or text[:limit]), True


def _clean_name(raw) -> str:
    return _short_title(raw)[0]


def is_boilerplate(name: str) -> bool:
    raw = _SPACE.sub("", (name or "").strip())
    if not raw:
        return True
    return any(p.search(raw) for p in BOILERPLATE_PATTERNS)


def chunk_text(text: str, chunk_chars: int) -> list[str]:
    """按空行分段并贪心聚合成不超过 chunk_chars 的块。

    不再在 Markdown 标题（# / ## / ###…）前强制断块：真实笔记里小标题非常密，
    按标题断会把一篇万字资料切成几十个几百字的小片段，每段都要带一遍完整提示词，
    token 与调用次数成倍上涨。现在只在累计长度超过 chunk_chars 时才断块。
    """
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    pieces: list[str] = []
    for para in paragraphs:
        while len(para) > chunk_chars:
            pieces.append(para[:chunk_chars])
            para = para[chunk_chars:]
        if para:
            pieces.append(para)

    chunks: list[str] = []
    buffer = ""
    for piece in pieces:
        if buffer and len(buffer) + len(piece) + 2 > chunk_chars:
            chunks.append(buffer)
            buffer = piece
        else:
            buffer = f"{buffer}\n\n{piece}" if buffer else piece
    if buffer:
        chunks.append(buffer)
    return chunks


def split_document(text: str) -> list[str]:
    """把整篇文档切成片段（不截断；检查点续传在 import_service）。"""
    settings = get_settings()
    return chunk_text(text, settings.chunk_chars)


# ---------------------------------------------------------------- 骨架规划 / 单段抽取

def _skeleton_outline(sources: list[tuple[str, str]]) -> str:
    """骨架阶段的文档地图：短/中等文档给全文；长文档给标题树 + 每节摘要（首句）与关键结论（末句）。"""
    if not sources:
        return ""
    total = sum(len(chunk or "") for _, chunk in sources)
    if total <= SKELETON_FULL_DOC_BUDGET:
        parts = [f"《{title}》\n{(chunk or '').strip()}" for title, chunk in sources]
        return "\n\n".join(parts)[: SKELETON_FULL_DOC_BUDGET * 2]
    # 长文档：提取标题树 + 每节首句（摘要）与末句（关键结论）
    per_source = max(1200, SKELETON_OUTLINE_BUDGET // max(1, len(sources)))
    parts: list[str] = []
    for title, chunk in sources:
        lines = [ln.strip() for ln in (chunk or "").splitlines() if ln.strip()]
        sections: list[tuple[str, list[str]]] = []
        cur_title = "（正文）"
        cur_lines: list[str] = []
        for ln in lines:
            is_heading = bool(re.match(r"^#{1,6}\s+", ln)) or (
                len(ln) <= 24 and not re.search(r"[，。；：,.;:！？!?]", ln)
                and bool(re.match(r"^(第[一二三四五六七八九十百\d]+[章节讲课]|[一二三四五六七八九十]+、|\d+[.、])", ln))
            )
            if is_heading and cur_lines:
                sections.append((cur_title, cur_lines))
                cur_title = re.sub(r"^#{1,6}\s+", "", ln)
                cur_lines = []
            elif is_heading:
                cur_title = re.sub(r"^#{1,6}\s+", "", ln)
            else:
                cur_lines.append(ln)
        if cur_lines:
            sections.append((cur_title, cur_lines))
        bits = [f"《{title}》标题树与每节摘要 / 关键结论（全文过长，共 {len(sections)} 节）："]
        budget = per_source
        for sec_title, sec_lines in sections:
            text = " ".join(sec_lines)
            sents = ev.split_sentences(text)
            if not sents:
                continue
            first = sents[0][:160]
            last = sents[-1][:160] if len(sents) > 1 else ""
            block = f"- {sec_title}：{first}" + (f" …… 结论：{last}" if last and last != first else "")
            if budget - len(block) < 0 and len(bits) > 1:
                bits.append("……（其余小节略）")
                break
            bits.append(block)
            budget -= len(block)
        parts.append("\n".join(bits))
    return "\n\n".join(parts)[: SKELETON_OUTLINE_BUDGET * 2]


def skeleton_brief(skeleton: dict | None, graph_type: str = "knowledge") -> str:
    """把骨架格式化成给逐段抽取看的上下文（没有骨架时返回空串）。"""
    gtype = _gtype(graph_type)
    if not isinstance(skeleton, dict):
        return ""
    if gtype == "course":
        trunk = [str(x) for x in (skeleton.get("trunk") or []) if str(x).strip()]
        branches = [b for b in (skeleton.get("branches") or []) if isinstance(b, dict) and b.get("name")]
        groups = skeleton.get("groups") or []
        if not trunk and not branches and not groups:
            return ""
        lines = ["整张课程脑图的骨架（上一阶段规划，请尽量沿用主干顺序、分组与核心概念名称）："]
        if trunk:
            lines.append("学习主干（先学 → 后学）：" + " → ".join(trunk))
        if branches:
            bits = []
            for b in branches[:12]:
                rel = b.get("relation") or "requires"
                attach = b.get("attach_to") or ""
                bits.append(f"{b['name']}（{rel} → {attach}）" if attach else str(b["name"]))
            lines.append("侧枝参考：" + "；".join(bits))
        for g in groups:
            if isinstance(g, dict) and g.get("name"):
                summary = f"：{g['summary']}" if g.get("summary") else ""
                lines.append(f"- 分组「{g['name']}」{summary}；概念：{'、'.join(g.get('concepts') or [])}")
        return "\n".join(lines)
    if gtype == "question":
        q = str(skeleton.get("question") or "").strip()
        a = str(skeleton.get("answer") or "").strip()
        steps = [str(x) for x in (skeleton.get("steps") or []) if str(x).strip()]
        concepts = [str(x) for x in (skeleton.get("concepts") or []) if str(x).strip()]
        boundary = [str(x) for x in (skeleton.get("boundary") or []) if str(x).strip()]
        if not (q or a or steps or concepts):
            return ""
        lines = ["整张问题图的骨架（上一阶段规划，请沿用问题、答案、步骤与知识名称）："]
        if q:
            lines.append(f"问题节点：{q}")
        if a:
            lines.append(f"答案节点：{a}")
        if steps:
            lines.append("关键步骤（按顺序）：" + "；".join(f"{i + 1}. {s}" for i, s in enumerate(steps)))
        if concepts:
            lines.append("直接所需知识：" + "、".join(concepts))
        if boundary:
            lines.append("学习者已掌握（边界，不再展开）：" + "、".join(boundary))
        return "\n".join(lines)
    # knowledge
    if not skeleton.get("groups"):
        return ""
    lines = ["整张脑图的骨架（上一阶段规划，请尽量沿用其中的分组与核心概念；确有必要可补充骨架之外的重要概念，并给出它的分组）："]
    if skeleton.get("entry"):
        lines.append(f"入口概念：{skeleton['entry']}")
    for g in skeleton["groups"]:
        summary = f"：{g['summary']}" if g.get("summary") else ""
        lines.append(f"- 分组「{g['name']}」{summary}；核心概念：{'、'.join(g.get('concepts') or [])}")
    rels = skeleton.get("relations") or []
    if rels:
        bits = [f"{r['source']} -[{r['type']}]-> {r['target']}" for r in rels[:8] if r.get("source") and r.get("target")]
        if bits:
            lines.append("主干关系参考：" + "；".join(bits))
    return "\n".join(lines)


def sanitize_skeleton(data: dict, graph_type: str = "knowledge") -> dict:
    """校验骨架：分组去重、概念去元信息、入口必须落在核心概念里、主干关系端点合法。"""
    gtype = _gtype(graph_type)
    if gtype == "question":
        return _sanitize_skeleton_question(data)
    if gtype == "course":
        return _sanitize_skeleton_course(data)
    groups: list[dict] = []
    seen_groups: set[str] = set()
    seen_concepts: set[str] = set()
    all_names: list[str] = []
    for item in data.get("groups") or []:
        if not isinstance(item, dict):
            continue
        name = _clean_group(item.get("name"))
        if not name or name in seen_groups:
            continue
        concepts: list[str] = []
        for raw in item.get("concepts") or []:
            cname = _SPACE.sub(" ", str(raw or "").strip())[:MAX_NAME_CHARS]
            if not cname or is_boilerplate(cname):
                continue
            key = norm_key(cname)
            if key in seen_concepts:
                continue
            seen_concepts.add(key)
            concepts.append(cname)
        if not concepts:
            continue
        seen_groups.add(name)
        groups.append({
            "name": name,
            "summary": str(item.get("summary") or "").strip()[:120],
            "concepts": concepts,
        })
        all_names.extend(concepts)
        if len(groups) >= SKELETON_MAX_GROUPS:
            break

    entry = _SPACE.sub(" ", str(data.get("entry") or "").strip())[:MAX_NAME_CHARS]
    if all_names:
        if entry not in all_names:
            entry = next((c for c in all_names if norm_key(c) == norm_key(entry)), "") or all_names[0]
    else:
        entry = ""
    by_norm = {norm_key(n): n for n in all_names}

    relations: list[dict] = []
    seen_rel: set[tuple[str, str, str]] = set()
    allowed = set(RELATION_TYPES_BY_GRAPH["knowledge"])
    for item in data.get("relations") or []:
        if not isinstance(item, dict):
            continue
        sk = norm_key(str(item.get("source") or ""))
        tk = norm_key(str(item.get("target") or ""))
        rtype = str(item.get("type") or "").strip().lower()
        if sk not in by_norm or tk not in by_norm or sk == tk:
            continue
        if rtype not in allowed or not RELATION_TYPES[rtype].get("on_graph", True):
            continue
        key = (sk, tk, rtype)
        if key in seen_rel:
            continue
        seen_rel.add(key)
        relations.append({
            "source": by_norm[sk], "target": by_norm[tk], "type": rtype,
            "explanation": str(item.get("explanation") or "").strip()[:600],
        })
        if len(relations) >= 8:
            break
    return {"entry": entry, "groups": groups, "relations": relations}


def _sanitize_skeleton_course(data: dict) -> dict:
    allowed = set(RELATION_TYPES_BY_GRAPH["course"])
    trunk: list[str] = []
    seen_trunk: set[str] = set()
    for raw in data.get("trunk") or []:
        name = _clean_name(raw)
        if not name or is_boilerplate(name):
            continue
        k = norm_key(name)
        if k in seen_trunk:
            continue
        seen_trunk.add(k)
        trunk.append(name)
        if len(trunk) >= 12:
            break

    branches: list[dict] = []
    seen_branch: set[str] = set(seen_trunk)
    for item in data.get("branches") or []:
        if isinstance(item, str):
            item = {"name": item}
        if not isinstance(item, dict):
            continue
        name = _clean_name(item.get("name"))
        if not name or is_boilerplate(name):
            continue
        k = norm_key(name)
        if k in seen_branch:
            continue
        rel = str(item.get("relation") or "requires").strip().lower()
        if rel not in allowed or rel == "precedes":
            rel = "requires"
        seen_branch.add(k)
        branches.append({
            "name": name,
            "attach_to": _clean_name(item.get("attach_to")),
            "relation": rel,
            "reason": str(item.get("reason") or "").strip()[:120],
        })
        if len(branches) >= 8:
            break

    all_names = trunk + [b["name"] for b in branches]
    by_norm = {norm_key(n): n for n in all_names}

    groups: list[dict] = []
    seen_groups: set[str] = set()
    for item in data.get("groups") or []:
        if not isinstance(item, dict):
            continue
        name = _clean_group(item.get("name"))
        if not name or name in seen_groups:
            continue
        concepts: list[str] = []
        for raw in item.get("concepts") or []:
            k = norm_key(str(raw or ""))
            cname = by_norm.get(k)
            if cname and cname not in concepts:
                concepts.append(cname)
        if not concepts:
            continue
        seen_groups.add(name)
        groups.append({"name": name, "summary": str(item.get("summary") or "").strip()[:120], "concepts": concepts})
        if len(groups) >= SKELETON_MAX_GROUPS:
            break

    entry = _clean_name(data.get("entry"))
    if trunk:
        if norm_key(entry) != norm_key(trunk[0]):
            entry = trunk[0]
    elif entry not in all_names:
        entry = all_names[0] if all_names else ""

    relations: list[dict] = []
    seen_rel: set[tuple[str, str, str]] = set()

    def add_rel(source: str, target: str, rtype: str, explanation: str = "") -> None:
        sk, tk = norm_key(source), norm_key(target)
        if sk not in by_norm or tk not in by_norm or sk == tk:
            return
        if rtype not in allowed:
            return
        key = (sk, tk, rtype)
        if key in seen_rel:
            return
        seen_rel.add(key)
        relations.append({"source": by_norm[sk], "target": by_norm[tk], "type": rtype,
                          "explanation": explanation[:600]})

    for i in range(len(trunk) - 1):
        add_rel(trunk[i], trunk[i + 1], "precedes", "学习主干顺序")
    for item in data.get("relations") or []:
        if not isinstance(item, dict):
            continue
        rtype = str(item.get("type") or "").strip().lower()
        if rtype not in allowed:
            continue
        add_rel(str(item.get("source") or ""), str(item.get("target") or ""), rtype,
                str(item.get("explanation") or "").strip())
        if len(relations) >= 16:
            break
    for b in branches:
        if b.get("attach_to") and norm_key(b["attach_to"]) in by_norm:
            # 侧枝关系方向：requires 为 主干/需要者 → 前置侧枝；其余按语义 source=侧枝 target=挂接点
            if b["relation"] == "requires":
                add_rel(b["attach_to"], b["name"], "requires", b.get("reason") or "")
            else:
                add_rel(b["name"], b["attach_to"], b["relation"], b.get("reason") or "")

    return {"entry": entry, "trunk": trunk, "branches": branches, "groups": groups, "relations": relations}


def _sanitize_skeleton_question(data: dict) -> dict:
    question = _clean_name(data.get("question")) or "题目"
    answer = _clean_name(data.get("answer")) or "答案"
    steps: list[str] = []
    seen: set[str] = set()
    for raw in data.get("steps") or []:
        name = _clean_name(raw)
        if not name or norm_key(name) in seen or norm_key(name) in (norm_key(question), norm_key(answer)):
            continue
        seen.add(norm_key(name))
        steps.append(name)
        if len(steps) >= 7:
            break
    concepts: list[str] = []
    seen_c: set[str] = {norm_key(question), norm_key(answer), *seen}
    for raw in data.get("concepts") or []:
        name = _clean_name(raw)
        if not name or is_boilerplate(name) or norm_key(name) in seen_c:
            continue
        seen_c.add(norm_key(name))
        concepts.append(name)
        if len(concepts) >= 12:
            break
    boundary: list[str] = []
    for raw in data.get("boundary") or []:
        name = _clean_name(raw)
        if not name:
            continue
        # 边界名若与已有概念同键，用已有规范名
        match = next((n for n in [*concepts, *steps, question, answer] if norm_key(n) == norm_key(name)), name)
        if match not in boundary:
            boundary.append(match)
    return {"entry": question, "question": question, "answer": answer, "steps": steps,
            "concepts": concepts, "boundary": boundary, "groups": []}


def extract_skeleton(sources: list[tuple[str, str]], prompt: str = "", model: str | None = None,
                     graph_type: str = "knowledge", learner_profile: dict | None = None,
                     reasoning: str | None = None, trace=None) -> dict:
    """第一阶段：读整篇文档（短文档全文 / 长文档标题树+摘要+关键结论），规划整张图的骨架。"""
    gtype = _gtype(graph_type)
    outline = _skeleton_outline(sources)
    if not outline:
        return sanitize_skeleton({}, gtype)
    title = sources[0][0] if sources else ""
    skeleton_prompt, _, _ = PROMPT_SETS[gtype]
    user_content = (
        f"文档标题：{title}\n资料摘录（共 {len(sources)} 段）：\n\n{outline}\n\n"
        f"{learner_brief(learner_profile, gtype)}\n\n"
    )
    if gtype == "course":
        user_content += (
            "请规划整张课程脑图的骨架并只输出 JSON：按学习顺序排列的主干概念（trunk，数量由内容决定）、"
            "按学习者基础决定的侧枝（branches）、主干连续章节分组（groups，带 boundary 边界）、1 个入口（entry）。"
            "每个分组给 boundary 说明该章节到哪里为止、哪些属于下一章。概念名 ≤20 字。"
        )
    elif gtype == "question":
        user_content += (
            "请规划整张问题图的骨架并只输出 JSON：先分题分问（questions 数组，每个小问给 label、short_title、full_text、answer、steps、concepts、boundary），"
            "公共题干放 shared_context。简单题允许 0 步骤、0 额外知识；完整题干与完整答案不得截断。"
        )
    else:
        user_content += (
            "请规划整张脑图的骨架并只输出 JSON：按内容划分一级主题分组（groups，每组给 name、summary、boundary 与核心概念 concepts）、"
            "1 个入口概念、最多 8 条主干关系。概念少而准、偏上位，概念名 ≤20 字；数量由内容决定，不设硬性上下限。"
        )
    extra = (prompt or "").strip()
    if extra:
        user_content += f"\n\n用户的额外要求（在不违背上述骨架规则的前提下尽量满足）：\n{extra[:2000]}"
    raw = llm.chat(
        [
            {"role": "system", "content": skeleton_prompt},
            {"role": "user", "content": user_content},
        ],
        json_mode=True,
        temperature=0.2,
        model=model,
        kind=f"skeleton:{gtype}",
        expected_completion=900,
        reasoning=reasoning,
    )
    if trace is not None:
        try:
            trace(f"skeleton:{gtype}", "skeleton", raw)
        except Exception:
            pass
    try:
        data = llm.parse_json_object(raw)
    except ValueError as exc:
        raise llm.LLMError(f"脑图骨架结果无法解析为 JSON：{exc}") from exc
    return sanitize_skeleton(data if isinstance(data, dict) else {}, gtype)


def extract_chunk(
    title: str, chunk: str, index: int, total: int, prompt: str = "",
    skeleton: dict | None = None, model: str | None = None,
    graph_type: str = "knowledge", learner_profile: dict | None = None,
    reasoning: str | None = None, trace=None,
) -> dict:
    """对单个片段调用模型并做确定性校验；失败直接抛错，由任务层记录检查点。

    v0.7：先把原文切成句子并编号 [S1]…[Sn] 再交给模型，模型用 evidence_ids 引用原文；
    模型原始输出通过 trace(stage, ref, raw_text) 留痕。
    """
    gtype = _gtype(graph_type)
    _, extract_prompt, _ = PROMPT_SETS[gtype]
    numbered, sentences = ev.number_sentences(chunk)
    user_content = f"文档标题：{title}\n文本片段（第 {index}/{total} 段；每句前有 [S#] 编号）：\n\n{numbered}\n\n"
    if gtype == "course":
        user_content += (
            "请只输出 JSON。不要抽取标题/课程/合集/年级/题型等元信息；每个概念带 group 与 role（trunk|branch）；"
            "数量由内容决定（不设硬性上下限，主干按学习顺序、侧枝只留真正服务主干的）；"
            "主干用 precedes（先学→后学），侧枝用 requires/part_of/is_a/derives/causal/opposes/institutional 挂到主干；"
            "每个概念/关系给 origin（explicit|inferred|external）与 evidence_ids（[S#] 句编号数组）。"
        )
    elif gtype == "question":
        user_content += (
            "请只输出 JSON。节点 node_kind 只能是 question/answer/step/concept；关系只用 has_answer/has_step/step_next/"
            "step_uses/requires 以及 concept 之间的辅助关系；requires 方向为「需要者 → 直接前置知识」，不能成环；"
            "简单题允许 0 步骤、0 额外知识；共享知识只建一次；"
            "每个节点与关系给 origin（explicit|inferred|external）与 evidence_ids。"
        )
    else:
        user_content += (
            "请只输出 JSON。不要抽取标题/课程/合集/年级/题型等元信息；每个概念都要带 group 字段；"
            "数量由内容决定（一般 3~15 个，细节写进 definition，不要拆碎；简单内容可以更少）；"
            "name 是画布短标题（≤20 字），超过 20 字的完整表述放 full_text，绝不截断；"
            "同一对概念只保留一条最贴切的关系，related 只在必要时使用；"
            "每个概念与关系给 origin（explicit|inferred|external）与 evidence_ids（[S#] 句编号数组）。"
        )
    brief = skeleton_brief(skeleton, gtype)
    if brief:
        user_content += f"\n\n{brief}"
        if gtype == "knowledge":
            user_content += "\n请让本段概念尽量归入上面的分组并沿用核心概念名称；确需新增分组时用 2~8 字名称。"
        elif gtype == "course":
            user_content += "\n请沿用上面的主干顺序与核心概念名称；确需新增主干或侧枝时给出理由并标注 role。"
        else:
            user_content += "\n请沿用上面的问题、答案、步骤与知识名称；确需新增知识时标注 node_kind 与 boundary。"
    user_content += f"\n\n{learner_brief(learner_profile, gtype)}"
    extra = (prompt or "").strip()
    if extra:
        user_content += f"\n\n用户的额外要求（在不违背上述抽取规则的前提下尽量满足）：\n{extra[:2000]}"
    raw = llm.chat(
        [
            {"role": "system", "content": extract_prompt},
            {"role": "user", "content": user_content},
        ],
        json_mode=True,
        temperature=0.1,
        model=model,
        kind=f"chunk:{gtype}",
        expected_completion=1300,
        reasoning=reasoning,
    )
    if trace is not None:
        try:
            trace(f"chunk:{gtype}", f"chunk-{index}/{total}", raw)
        except Exception:
            pass
    try:
        data = llm.parse_json_object(raw)
    except ValueError as exc:
        raise llm.LLMError(f"第 {index} 段抽取结果无法解析为 JSON：{exc}") from exc
    return sanitize_chunk(data, title=title, graph_type=gtype, chunk_text=chunk, sentences=sentences)


def sanitize_chunk(data: dict, title: str = "", graph_type: str = "knowledge",
                   chunk_text: str | None = None, sentences: dict[int, str] | None = None) -> dict:
    """校验 / 去噪 / 折叠单个片段的结构化结果；短标题与全文分离、三来源证据校验。"""
    gtype = _gtype(graph_type)
    allowed_types = set(RELATION_TYPES_BY_GRAPH[gtype])
    warnings: list[str] = []
    concepts: dict[str, dict] = {}   # norm_key -> concept dict
    folded: dict[str, str] = {}      # fold_key -> norm_key（当前保留的规范 key）
    dropped: list[str] = []
    if sentences is None and chunk_text:
        sentences = ev.number_sentences(chunk_text)[1]

    def add_concept(raw_item: dict) -> str | None:
        raw_name = str(raw_item.get("short_title") or raw_item.get("name") or "").strip()
        name, over_long = _short_title(raw_name)
        if not name:
            return None
        node_kind = str(raw_item.get("node_kind") or "concept").strip().lower()
        if gtype != "question" or node_kind not in NODE_KINDS:
            node_kind = "concept"
        # 问题图里的题目 / 答案 / 步骤节点允许用「1」「参考答案」这类短名，不做元信息过滤
        if node_kind == "concept" and is_boilerplate(name):
            if name not in dropped:
                dropped.append(name)
            return None
        key = norm_key(name)
        definition = str(raw_item.get("definition") or "").strip()[:MAX_DEF_CHARS]
        context = str(raw_item.get("context") or "").strip()[:MAX_CONTEXT_CHARS]
        full_text = str(raw_item.get("full_text") or "").strip()
        if over_long:
            # 模型把完整长文本塞进了 name：全文进 full_text，name 只做短标题
            if not full_text:
                full_text = raw_name
            warnings.append(f"「{name}」名称超过 {MAX_NAME_CHARS} 字：已截取为短标题，完整内容保存在 full_text。")
        full_text = full_text[:MAX_FULL_CHARS]
        group = _clean_group(raw_item.get("group"))
        display = str(raw_item.get("display") or "normal").strip().lower()
        if gtype != "question" or display not in ("normal", "small", "hidden"):
            display = "normal"
        role = str(raw_item.get("role") or "").strip().lower()
        if gtype != "course" or role not in ("trunk", "branch"):
            role = ""
        mastery = "known" if raw_item.get("boundary") in (True, 1, "1", "true", "True") else ""
        if gtype == "question" and str(raw_item.get("mastery") or "").strip().lower() == "known":
            mastery = "known"
        raw_ev = raw_item.get("evidence")
        raw_origin = raw_item.get("origin")
        raw_ev_ids = raw_item.get("evidence_ids")

        fkey = fold_key(name)
        canonical = folded.get(fkey)
        if canonical is None and key not in concepts:
            concepts[key] = {
                "name": name, "definition": definition, "context": context, "group": group,
                "full_text": full_text, "display": display,
                "node_kind": node_kind, "role": role, "mastery": mastery, "alias": "",
                "origin": "ai", "evidence": [],
                "_raw_origin": raw_origin, "_raw_ev": raw_ev, "_raw_ev_ids": raw_ev_ids,
            }
            folded[fkey] = key
            return key
        # 已存在同 key（或去虚词后同 key）→ 合并，保留更简洁的名称
        if canonical is None:
            canonical = key
        current = concepts[canonical]
        # 名称择优：优先不带“的/之”的简洁写法；再按出现顺序
        if key != canonical:
            cand = name
            cur = current["name"]
            if len(cand) < len(cur) and fold_key(cand) == fold_key(cur):
                current["name"] = cand
        if not current["definition"] and definition:
            current["definition"] = definition
        elif definition and len(definition) > len(current["definition"]) and current["definition"] in ("", "（暂无解释）"):
            current["definition"] = definition
        if full_text and len(full_text) > len(current.get("full_text") or ""):
            current["full_text"] = full_text
        if not current["context"] and context:
            current["context"] = context
        if not current.get("group") and group:
            current["group"] = group
        if display == "hidden" or (current.get("display") or "normal") == "normal" and display == "small":
            current["display"] = display
        if not current.get("role") and role:
            current["role"] = role
        elif role == "trunk":
            current["role"] = "trunk"
        if mastery == "known":
            current["mastery"] = "known"
        if current.get("node_kind") == "concept" and node_kind != "concept":
            current["node_kind"] = node_kind
        if raw_origin and not current.get("_raw_origin"):
            current["_raw_origin"] = raw_origin
        if raw_ev_ids:
            prev_ids = current.get("_raw_ev_ids") or []
            if not isinstance(prev_ids, list):
                prev_ids = [prev_ids]
            cur_ids = list(prev_ids)
            if isinstance(raw_ev_ids, list):
                cur_ids.extend(raw_ev_ids)
            else:
                cur_ids.append(raw_ev_ids)
            current["_raw_ev_ids"] = cur_ids
        if raw_ev:
            prev = current.get("_raw_ev") or []
            if not isinstance(prev, list):
                prev = [prev]
            cur_list = list(prev)
            if isinstance(raw_ev, list):
                cur_list.extend(raw_ev)
            else:
                cur_list.append(raw_ev)
            current["_raw_ev"] = cur_list
        if key != canonical:
            folded.setdefault(fkey, canonical)
        return canonical

    for item in data.get("concepts") or []:
        if isinstance(item, dict):
            add_concept(item)
    if dropped:
        warnings.append(f"已忽略课程/元信息类概念：{'、'.join(dropped[:6])}")

    relations: dict[tuple[str, str, str], dict] = {}

    def resolve_name(raw_name: str) -> str | None:
        name = _clean_name(raw_name)
        if not name:
            return None
        key = norm_key(name)
        if key in concepts:
            return key
        if is_boilerplate(name):
            if name not in dropped:
                dropped.append(name)
            return None
        canonical = folded.get(fold_key(name))
        if canonical and canonical in concepts:
            return canonical
        # 关系引用未列出的概念：确定性地补一个空概念
        created = add_concept({"name": name})
        if created:
            warnings.append(f"关系引用了未列出的概念「{name}」，已自动补入。")
        return created

    for item in data.get("relations") or []:
        if not isinstance(item, dict):
            continue
        source_key = resolve_name(item.get("source") or "")
        target_key = resolve_name(item.get("target") or "")
        if not source_key or not target_key or source_key == target_key:
            continue
        relation_type = str(item.get("type") or "").strip().lower()
        if relation_type not in RELATION_TYPES or relation_type not in allowed_types:
            if gtype == "knowledge" and relation_type not in RELATION_TYPES:
                warnings.append(f"未知关系类型「{relation_type or '空'}」，已按「相关」处理。")
                relation_type = DEFAULT_RELATION_TYPE
            else:
                warnings.append(f"关系类型「{relation_type or '空'}」不适用于当前图类型，已忽略。")
                continue
        explanation = str(item.get("explanation") or "").strip()[:600]
        rkey = (source_key, target_key, relation_type)
        if rkey not in relations:
            relations[rkey] = {
                "source": concepts[source_key]["name"],
                "target": concepts[target_key]["name"],
                "type": relation_type,
                "explanation": explanation,
                "_source_key": source_key,
                "_target_key": target_key,
                "_raw_origin": item.get("origin"),
                "_raw_ev": item.get("evidence"),
                "_raw_ev_ids": item.get("evidence_ids"),
            }
        else:
            if not relations[rkey]["explanation"] and explanation:
                relations[rkey]["explanation"] = explanation
            if item.get("origin") and not relations[rkey].get("_raw_origin"):
                relations[rkey]["_raw_origin"] = item.get("origin")
            if item.get("evidence_ids"):
                prev_ids = relations[rkey].get("_raw_ev_ids") or []
                if not isinstance(prev_ids, list):
                    prev_ids = [prev_ids]
                cur_ids = list(prev_ids)
                raw_ids = item.get("evidence_ids")
                if isinstance(raw_ids, list):
                    cur_ids.extend(raw_ids)
                else:
                    cur_ids.append(raw_ids)
                relations[rkey]["_raw_ev_ids"] = cur_ids
            if item.get("evidence"):
                prev = relations[rkey].get("_raw_ev") or []
                if not isinstance(prev, list):
                    prev = [prev]
                cur_list = list(prev)
                raw_ev = item.get("evidence")
                if isinstance(raw_ev, list):
                    cur_list.extend(raw_ev)
                else:
                    cur_list.append(raw_ev)
                relations[rkey]["_raw_ev"] = cur_list

    out_concepts = []
    for c in concepts.values():
        raw = {
            "name": c["name"], "definition": c["definition"], "context": c["context"],
            "full_text": c.get("full_text", ""),
            "group": c.get("group", ""), "node_kind": c.get("node_kind", "concept"),
            "role": c.get("role", ""), "mastery": c.get("mastery", ""), "alias": c.get("alias", ""),
            "origin": c.get("_raw_origin"), "evidence": c.get("_raw_ev"),
            "evidence_ids": c.get("_raw_ev_ids"),
        }
        ev.attach_evidence(raw, chunk_text, warnings, label=f"概念「{c['name']}」：", sentences=sentences)
        raw.pop("evidence_ids", None)
        out_concepts.append(raw)

    out_relations = []
    for rel in relations.values():
        raw = {
            "source": rel["source"], "target": rel["target"], "type": rel["type"],
            "explanation": rel["explanation"],
            "origin": rel.get("_raw_origin"), "evidence": rel.get("_raw_ev"),
            "evidence_ids": rel.get("_raw_ev_ids"),
        }
        ev.attach_evidence(raw, chunk_text, warnings, label=f"关系「{rel['source']} -[{rel['type']}]-> {rel['target']}」：", sentences=sentences)
        raw.pop("evidence_ids", None)
        out_relations.append({
            "source": raw["source"], "target": raw["target"], "type": raw["type"],
            "explanation": raw["explanation"], "origin": raw["origin"], "evidence": raw["evidence"],
        })

    # 折叠重复提示（同一名称只出现一次；这里仅在“去虚词同名”发生时提示，由 merge 层统一报告）
    _warn_hubs(out_concepts, out_relations, warnings, graph_type=gtype)
    return {
        "graph_type": gtype,
        "concepts": out_concepts,
        "relations": out_relations,
        "groups": _groups_from_concepts(out_concepts, data.get("groups")),
        "warnings": _dedupe(warnings),
    }


def _warn_hubs(concepts: list[dict], relations: list[dict], warnings: list[str],
               graph_type: str = "knowledge") -> None:
    deg: dict[str, int] = {}
    for rel in relations:
        s, t = norm_key(rel["source"]), norm_key(rel["target"])
        deg[s] = deg.get(s, 0) + 1
        deg[t] = deg.get(t, 0) + 1
    name_by_key = {norm_key(c["name"]): c["name"] for c in concepts}
    for key, count in sorted(deg.items(), key=lambda kv: (-kv[1], kv[0])):
        if count > HUB_WARN_DEGREE:
            warnings.append(
                f"「{name_by_key.get(key, key)}」直接连接了 {count} 个概念：星型辐射不易读，"
                "建议在中间增加 1~2 个分类概念，再把细分要点挂到分支上。"
            )


# ---------------------------------------------------------------- 跨段合并

def _groups_from_concepts(concepts: list[dict], declared=None) -> list[dict]:
    """按声明顺序 + 概念首次出现的顺序整理分组清单（保持 payload.groups 结构）。"""
    declared_meta: dict[str, dict] = {}
    order: list[str] = []
    for item in declared or []:
        if not isinstance(item, dict):
            continue
        name = _clean_group(item.get("name"))
        if not name or name in declared_meta:
            continue
        declared_meta[name] = {"name": name, "summary": str(item.get("summary") or "").strip()[:120]}
        order.append(name)
    for c in concepts:
        g = _clean_group(c.get("group"))
        if g and g not in declared_meta:
            declared_meta[g] = {"name": g, "summary": ""}
            order.append(g)
    return [declared_meta[name] for name in order]


def _merge_evidence_lists(a: list[dict] | None, b: list[dict] | None) -> list[dict]:
    """合并两组 evidence：按规范化引文去重，verified 取较大值。"""
    out: list[dict] = []
    seen: dict[str, int] = {}
    for item in list(a or []) + list(b or []):
        if not isinstance(item, dict):
            continue
        quote = str(item.get("quote") or "").strip()
        if not quote:
            continue
        key = ev.normalize_text(quote)
        if not key:
            continue
        verified = 1 if int(item.get("verified") or 0) == 1 else 0
        if key in seen:
            if verified and not out[seen[key]]["verified"]:
                out[seen[key]]["verified"] = 1
            continue
        seen[key] = len(out)
        out.append({"quote": quote[: ev.EVIDENCE_QUOTE_MAX_CHARS], "verified": verified})
        if len(out) >= ev.EVIDENCE_MAX_PER_OWNER:
            break
    return out


def merge_chunk_payloads(payloads: list[dict], graph_type: str = "knowledge") -> dict:
    """把所有片段的检查点结果合并成一份整篇提案（全部确定性）。"""
    gtype = _gtype(graph_type)
    allowed_types = set(RELATION_TYPES_BY_GRAPH[gtype])
    warnings: list[str] = []
    concepts: dict[str, dict] = {}
    folded: dict[str, str] = {}
    folded_notes: list[str] = []
    declared_groups: list = []

    def canonicalize(name: str) -> str:
        key = norm_key(name)
        fkey = fold_key(name)
        if key in concepts:
            return key
        if fkey in folded and folded[fkey] in concepts:
            canon = folded[fkey]
            cur = concepts[canon]["name"]
            if len(name) < len(cur) and fold_key(name) == fold_key(cur):
                concepts[canon]["name"] = name
            folded_notes.append((cur, name))
            return canon
        concepts[key] = {
            "name": name, "definition": "", "context": "", "full_text": "", "group": "",
            "display": "normal", "node_kind": "concept", "role": "", "mastery": "", "alias": "",
            "origin": "ai", "evidence": [],
        }
        folded[fkey] = key
        return key

    # 第一遍：概念（含折叠）
    for payload in payloads:
        for w in payload.get("warnings") or []:
            warnings.append(str(w))
        for g in payload.get("groups") or []:
            if isinstance(g, dict):
                declared_groups.append(g)
        for item in payload.get("concepts") or []:
            name = _clean_name(item.get("name"))
            if not name:
                continue
            node_kind = str(item.get("node_kind") or "concept").strip().lower()
            if gtype != "question" or node_kind not in NODE_KINDS:
                node_kind = "concept"
            # 问题图的题目 / 答案 / 步骤节点允许短名（如答案「1」），只对知识概念做元信息过滤
            if node_kind == "concept" and is_boilerplate(name):
                continue
            key = canonicalize(name)
            cur = concepts[key]
            definition = str(item.get("definition") or "").strip()
            context = str(item.get("context") or "").strip()
            group = _clean_group(item.get("group"))
            if not cur["definition"] and definition:
                cur["definition"] = definition
            full_text = str(item.get("full_text") or "").strip()[:MAX_FULL_CHARS]
            if full_text and len(full_text) > len(cur.get("full_text") or ""):
                cur["full_text"] = full_text
            if not cur["context"] and context:
                cur["context"] = context
            if not cur["group"] and group:
                cur["group"] = group
            display = str(item.get("display") or "normal").strip().lower()
            if gtype == "question" and display in ("normal", "small", "hidden"):
                if display == "hidden" or (cur.get("display") or "normal") == "normal" and display == "small":
                    cur["display"] = display
            if gtype == "question" and node_kind != "concept" and cur["node_kind"] == "concept":
                cur["node_kind"] = node_kind
            role = str(item.get("role") or "").strip().lower()
            if gtype == "course" and role in ("trunk", "branch"):
                if not cur["role"] or role == "trunk":
                    cur["role"] = role
            if gtype == "question" and str(item.get("mastery") or "").strip().lower() == "known":
                cur["mastery"] = "known"
            if item.get("alias") and not cur["alias"]:
                cur["alias"] = _clean_name(item.get("alias"))
            evidence = _merge_evidence_lists(cur["evidence"], item.get("evidence"))
            cur["evidence"] = evidence
            if cur["origin"] != "source":
                origin = str(item.get("origin") or "ai").strip().lower()
                if origin == "explicit":
                    origin = "source"
                elif origin == "external":
                    origin = "ai"
                if origin == "source" and not any(int(e.get("verified") or 0) == 1 for e in evidence):
                    origin = "ai"
                if origin in ("source", "inferred", "ai") and (origin == "source" or cur["origin"] == "ai"):
                    cur["origin"] = origin
            elif item.get("origin") == "user":
                cur["origin"] = "user"

    if folded_notes:
        seen_pairs = []
        for a, b in folded_notes:
            pair = " / ".join(sorted({a, b}))
            if pair not in seen_pairs:
                seen_pairs.append(pair)
        warnings.append(f"已合并去虚词后同名的重复概念：{'；'.join(seen_pairs[:5])}")

    # 第二遍：关系（按最终概念名重映射 + 去重 + 校验 + 证据合并）
    relations: dict[tuple[str, str, str], dict] = {}
    for payload in payloads:
        for item in payload.get("relations") or []:
            source_key = resolve_key(str(item.get("source") or ""), concepts, folded)
            target_key = resolve_key(str(item.get("target") or ""), concepts, folded)
            if not source_key or not target_key or source_key == target_key:
                continue
            relation_type = str(item.get("type") or "").strip().lower()
            if relation_type not in RELATION_TYPES or relation_type not in allowed_types:
                if gtype == "knowledge" and relation_type not in RELATION_TYPES:
                    warnings.append(f"未知关系类型「{relation_type or '空'}」，已按「相关」处理。")
                    relation_type = DEFAULT_RELATION_TYPE
                else:
                    warnings.append(f"关系类型「{relation_type or '空'}」不适用于当前图类型，已忽略。")
                    continue
            explanation = str(item.get("explanation") or "").strip()
            rkey = (source_key, target_key, relation_type)
            evidence = _merge_evidence_lists([], item.get("evidence"))
            origin = str(item.get("origin") or "ai").strip().lower()
            if origin == "explicit":
                origin = "source"
            elif origin == "external":
                origin = "ai"
            if origin == "source" and not any(int(e.get("verified") or 0) == 1 for e in evidence):
                origin = "ai"
            if origin not in ("source", "inferred", "ai", "user"):
                origin = "ai"
            if rkey not in relations:
                relations[rkey] = {
                    "source": concepts[source_key]["name"],
                    "target": concepts[target_key]["name"],
                    "type": relation_type,
                    "explanation": explanation,
                    "origin": origin,
                    "evidence": evidence,
                }
            else:
                cur = relations[rkey]
                if not cur["explanation"] and explanation:
                    cur["explanation"] = explanation
                cur["evidence"] = _merge_evidence_lists(cur["evidence"], evidence)
                if cur["origin"] != "source" and origin == "source" and any(
                    int(e.get("verified") or 0) == 1 for e in cur["evidence"]
                ):
                    cur["origin"] = "source"
                elif cur["origin"] != "user" and origin == "user":
                    cur["origin"] = "user"

    out_concepts = [dict(c) for c in concepts.values()]
    out_relations = list(relations.values())
    _warn_hubs(out_concepts, out_relations, warnings, graph_type=gtype)
    return {
        "graph_type": gtype,
        "concepts": out_concepts,
        "relations": out_relations,
        "groups": _groups_from_concepts(out_concepts, declared_groups),
        "warnings": _dedupe(warnings),
    }


def resolve_key(name: str, concepts: dict[str, dict], folded: dict[str, str]) -> str | None:
    key = norm_key(name)
    if key in concepts:
        return key
    canon = folded.get(fold_key(name))
    if canon in concepts:
        return canon
    return None


# ---------------------------------------------------------------- 全局整合

def skeleton_entry_in(payload: dict, skeleton: dict | None, graph_type: str = "knowledge") -> str:
    """骨架规划的入口若出现在合并后的概念里，返回对应概念名（供整合失败时兜底入口）。"""
    gtype = _gtype(graph_type)
    if not isinstance(skeleton, dict):
        return ""
    if gtype == "question":
        entry = str(skeleton.get("question") or "").strip()
    elif gtype == "course":
        trunk = skeleton.get("trunk") or []
        entry = str(trunk[0] if trunk else skeleton.get("entry") or "").strip()
    else:
        entry = str(skeleton.get("entry") or "").strip()
    if not entry:
        return ""
    target = norm_key(entry)
    for c in payload.get("concepts") or []:
        if isinstance(c, dict) and norm_key(str(c.get("name") or "")) == target:
            return str(c.get("name"))
    return ""


def _consolidation_input(payload: dict, title: str, prompt: str,
                         graph_type: str = "knowledge", learner_profile: dict | None = None) -> str:
    """整合输入：给每个概念稳定 ID（c1、c2…），给完整定义与证据摘要，供模型按 ID 合并/补关系/删关系。"""
    gtype = _gtype(graph_type)
    concepts = [c for c in payload.get("concepts") or [] if isinstance(c, dict)]
    relations = [r for r in payload.get("relations") or [] if isinstance(r, dict)]
    id_of: dict[str, str] = {}
    for i, c in enumerate(concepts[:400]):
        id_of[norm_key(str(c.get("name") or ""))] = f"c{i + 1}"
    lines = [f"资料 / 脑图：{title or '未命名'}", f"现有概念（共 {len(concepts)} 个）：ID 稳定（c1、c2…），请用 ID 引用。"]
    for c in concepts[:400]:
        cid = id_of.get(norm_key(str(c.get("name") or "")), "?")
        d = str(c.get("definition") or "").strip().replace("\n", " ")[:220]
        ev_bits = []
        for e in (c.get("evidence") or [])[:2]:
            if isinstance(e, dict) and e.get("quote"):
                ev_bits.append(f"「{str(e['quote'])[:40]}」")
        extras = []
        if gtype == "course" and c.get("role"):
            extras.append(f"role={c['role']}")
        if gtype == "question":
            if c.get("node_kind") and c.get("node_kind") != "concept":
                extras.append(f"kind={c['node_kind']}")
            if c.get("mastery") == "known":
                extras.append("已掌握/边界")
        suffix = f"［{'，'.join(extras)}］" if extras else ""
        ev_text = f"（证据：{'；'.join(ev_bits)}）" if ev_bits else ""
        lines.append(f"- [{cid}] {c.get('name', '')}：{d or '（暂无解释）'}{ev_text}{suffix}")
    if len(concepts) > 400:
        lines.append(f"……其余 {len(concepts) - 400} 个概念未列出")
    lines.append(f"现有关系（共 {len(relations)} 条）：用 ID 引用。")
    for r in relations[:400]:
        s_id = id_of.get(norm_key(str(r.get("source") or "")), str(r.get("source") or ""))
        t_id = id_of.get(norm_key(str(r.get("target") or "")), str(r.get("target") or ""))
        e = str(r.get("explanation") or "").strip().replace("\n", " ")[:40]
        lines.append(f"- {s_id} -[{r.get('type', '')}]-> {t_id}：{e or '（暂无说明）'}")
    if len(relations) > 400:
        lines.append(f"……其余 {len(relations) - 400} 条关系未列出")
    lines.append("")
    lines.append(learner_brief(learner_profile, gtype))
    extra = (prompt or "").strip()
    if extra:
        lines.append(f"\n用户的额外要求（在不违背上述整合规则的前提下尽量满足）：\n{extra[:2000]}")
    if gtype == "course":
        lines.append("\n请输出整合 JSON：主干顺序建议 trunk（用 ID）、章节分组 groups（用 ID）、必要的合并 merges / 补关系 relations_add / 删关系 relations_remove；"
                     "drop_branches 只作为审阅建议给出（不会自动删除）。")
    elif gtype == "question":
        lines.append("\n请输出整合 JSON：必要的合并 merges（仅合并同一 node_kind 的重复知识）/ 补关系 relations_add / 删关系 relations_remove / 边界 boundary（用 ID）；remove_unrelated 只作为审阅建议给出（不会自动删除）。")
    else:
        lines.append("\n请输出整合 JSON：分组 groups（覆盖全部概念，用 ID）、入口概念 entry（用 ID）、必要的合并 merges / 补关系 relations_add / 删关系 relations_remove。")
    return "\n".join(lines)


def consolidate_payload(payload: dict, title: str = "", prompt: str = "", model: str | None = None,
                        graph_type: str = "knowledge", learner_profile: dict | None = None,
                        reasoning: str | None = None, trace=None) -> dict:
    """第三阶段：对整份提案做一次全局整合（分组 / 入口 / 合并重复 / 补跨段主干关系 / 删冗余关系）。"""
    gtype = _gtype(graph_type)
    if not isinstance(payload, dict) or not payload.get("concepts"):
        return payload
    _, _, consolidate_prompt = PROMPT_SETS[gtype]
    raw = llm.chat(
        [
            {"role": "system", "content": consolidate_prompt},
            {"role": "user", "content": _consolidation_input(payload, title, prompt, gtype, learner_profile)},
        ],
        json_mode=True,
        temperature=0.1,
        model=model,
        kind=f"consolidate:{gtype}",
        expected_completion=1100,
        reasoning=reasoning,
    )
    if trace is not None:
        try:
            trace(f"consolidate:{gtype}", "consolidate", raw)
        except Exception:
            pass
    try:
        data = llm.parse_json_object(raw)
    except ValueError as exc:
        raise llm.LLMError(f"全局整合结果无法解析为 JSON：{exc}") from exc
    return apply_consolidation(payload, data if isinstance(data, dict) else {}, gtype)


def apply_consolidation(payload: dict, data: dict, graph_type: str = "knowledge") -> dict:
    """把整合建议确定性地应用到提案上（端点 / 类型 / 自环 / 重复都再校验一遍）。

    v0.7：合并只针对模型显式给出的 merges；drop_branches / remove_unrelated / 主干重排
    不再静默执行，只写入 review_notes + warnings 交给人工审阅。
    """
    gtype = _gtype(graph_type)
    allowed_types = set(RELATION_TYPES_BY_GRAPH[gtype])
    if not isinstance(payload, dict) or not isinstance(data, dict):
        return payload
    concepts = [dict(c) for c in (payload.get("concepts") or []) if isinstance(c, dict) and c.get("name")]
    if not concepts:
        return payload
    relations = [dict(r) for r in (payload.get("relations") or []) if isinstance(r, dict)]
    warnings = list(payload.get("warnings") or [])
    review_notes = list(payload.get("review_notes") or [])
    # v0.8：整合建议结构化（审阅页可按建议勾选移除），同时保留原有 warning / review_note 文本
    review_suggestions = [dict(x) for x in (payload.get("review_suggestions") or []) if isinstance(x, dict)]

    def add_suggestion(kind: str, title: str, note: str, names: list[str], **extra) -> None:
        if not names:
            return
        item = {"kind": kind, "title": title, "note": note, "names": list(names)}
        item.update(extra)
        if not any(x.get("kind") == kind and x.get("names") == item["names"] for x in review_suggestions):
            review_suggestions.append(item)
    original_groups = [dict(g) for g in (payload.get("groups") or []) if isinstance(g, dict)]
    original_entry = str(payload.get("entry") or "")
    by_norm: dict[str, dict] = {}
    fold_to_norm: dict[str, str] = {}
    id_map: dict[str, str] = {f"c{i + 1}": norm_key(str(c["name"])) for i, c in enumerate(concepts)}

    def rebuild_lookup() -> None:
        by_norm.clear()
        fold_to_norm.clear()
        for c in concepts:
            by_norm[norm_key(c["name"])] = c
        for c in concepts:
            fold_to_norm.setdefault(fold_key(c["name"]), norm_key(c["name"]))

    def find(name) -> str | None:
        raw = str(name or "").strip()
        if raw.lower() in id_map:
            k = id_map[raw.lower()]
            if k in by_norm:
                return k
        k = norm_key(raw)
        if k in by_norm:
            return k
        fk = fold_to_norm.get(fold_key(raw))
        return fk if fk in by_norm else None

    rebuild_lookup()

    # 1) 合并重复 / 过细概念
    merged_pairs: list[tuple[str, str]] = []
    skipped_kind_merges = 0
    for item in data.get("merges") or []:
        if not isinstance(item, dict):
            continue
        keep_k = find(item.get("keep"))
        if keep_k is None:
            continue
        keep = by_norm[keep_k]
        for raw_drop in item.get("drop") or []:
            drop_k = find(raw_drop)
            if drop_k is None or drop_k == keep_k:
                continue
            drop = by_norm[drop_k]
            # 问题图：题目 / 答案 / 步骤 / 知识是不同节点种类，不能互相合并（否则步骤会被并成知识、has_step 关系失效）
            if gtype == "question" and str(keep.get("node_kind") or "concept") != str(drop.get("node_kind") or "concept"):
                skipped_kind_merges += 1
                continue
            if not keep.get("definition") and drop.get("definition"):
                keep["definition"] = drop["definition"]
            if drop.get("full_text") and len(str(drop.get("full_text"))) > len(str(keep.get("full_text") or "")):
                keep["full_text"] = drop["full_text"]
            if not keep.get("context") and drop.get("context"):
                keep["context"] = drop["context"]
            if not keep.get("group") and drop.get("group"):
                keep["group"] = drop["group"]
            if not keep.get("role") and drop.get("role"):
                keep["role"] = drop["role"]
            if drop.get("mastery") == "known":
                keep["mastery"] = "known"
            keep["evidence"] = _merge_evidence_lists(keep.get("evidence"), drop.get("evidence"))
            if keep.get("origin") != "source" and drop.get("origin") == "source":
                keep["origin"] = "source"
            merged_pairs.append((str(drop.get("name") or ""), str(keep.get("name") or "")))
            for r in relations:
                if norm_key(str(r.get("source") or "")) == drop_k:
                    r["source"] = keep["name"]
                if norm_key(str(r.get("target") or "")) == drop_k:
                    r["target"] = keep["name"]
            concepts = [c for c in concepts if c is not drop]
            rebuild_lookup()
            keep_k = find(keep.get("name"))
            if keep_k is None:
                break
        new_def = str(item.get("definition") or "").strip()[:MAX_DEF_CHARS]
        kk = find(item.get("keep"))
        if new_def and kk is not None:
            by_norm[kk]["definition"] = new_def
    if skipped_kind_merges:
        warnings.append(f"全局整合：跳过 {skipped_kind_merges} 组跨节点种类的合并（题目 / 答案 / 步骤 / 知识不能互并）。")

    # 1b) 课程：整合模型建议移除的枝节 → 只记录审阅建议，不自动删除
    if gtype == "course" and data.get("drop_branches"):
        suggested: list[str] = []
        for raw in data.get("drop_branches") or []:
            dk = find(raw)
            if dk is not None:
                suggested.append(str(by_norm[dk].get("name")))
        if suggested:
            note = f"整合建议移除枝节（未自动删除，请审阅）：{'、'.join(suggested[:8])}"
            warnings.append(note + "。")
            review_notes.append(note)
            add_suggestion("drop_branches", "整合建议移除枝节", note, suggested[:30])

    # 1c) 问题：整合模型建议移除的无关知识 → 只记录审阅建议，不自动删除
    if gtype == "question" and data.get("remove_unrelated"):
        suggested = []
        for raw in data.get("remove_unrelated") or []:
            dk = find(raw)
            if dk is not None and by_norm[dk].get("node_kind") == "concept":
                suggested.append(str(by_norm[dk].get("name")))
        if suggested:
            note = f"整合建议移除与解题无关的知识（未自动删除，请审阅）：{'、'.join(suggested[:8])}"
            warnings.append(note + "。")
            review_notes.append(note)
            add_suggestion("remove_unrelated", "整合建议移除与解题无关的知识", note, suggested[:30])

    # 1d) 问题：标记边界（已掌握）
    if gtype == "question" and data.get("boundary"):
        marked: list[str] = []
        for raw in data.get("boundary") or []:
            bk = find(raw)
            if bk is None:
                continue
            c = by_norm[bk]
            if c.get("node_kind") == "concept":
                c["mastery"] = "known"
                marked.append(str(c.get("name")))
        if marked:
            warnings.append(f"全局整合：按学习者边界标记已掌握：{'、'.join(marked[:8])}。")

    # 1e) 课程：主干顺序建议 → 只记录审阅建议，不自动重排主干（主干调整属于语义变更）
    if gtype == "course" and isinstance(data.get("trunk"), list):
        suggested_names: list[str] = []
        for raw in data.get("trunk") or []:
            fk = find(raw)
            if fk and by_norm[fk]["name"] not in suggested_names:
                suggested_names.append(by_norm[fk]["name"])
        if suggested_names:
            note = f"整合建议主干顺序（未自动重排，请审阅）：{' → '.join(suggested_names[:12])}"
            review_notes.append(note)

    # 2) 关系去重 / 自环 / 端点校验
    seen_rel: set[tuple[str, str, str]] = set()
    clean_rels: list[dict] = []
    for r in relations:
        sk = find(r.get("source"))
        tk = find(r.get("target"))
        if sk is None or tk is None or sk == tk:
            continue
        rtype = str(r.get("type") or "").strip().lower()
        if rtype not in RELATION_TYPES or rtype not in allowed_types:
            continue
        key = (sk, tk, rtype)
        if key in seen_rel:
            continue
        seen_rel.add(key)
        clean_rels.append({
            "source": by_norm[sk]["name"], "target": by_norm[tk]["name"],
            "type": rtype, "explanation": str(r.get("explanation") or "").strip()[:600],
            "origin": r.get("origin") if r.get("origin") in ("source", "inferred", "ai", "user") else "ai",
            "evidence": _merge_evidence_lists([], r.get("evidence")),
        })
    relations = clean_rels

    # 3) 删除关系
    removed = 0
    for item in data.get("relations_remove") or []:
        if not isinstance(item, dict):
            continue
        sk = find(item.get("source"))
        tk = find(item.get("target"))
        rtype = str(item.get("type") or "").strip().lower()
        if sk is None or tk is None:
            continue
        before = len(relations)
        relations = [
            r for r in relations
            if not (norm_key(r["source"]) == sk and norm_key(r["target"]) == tk
                    and (not rtype or r["type"] == rtype))
        ]
        removed += before - len(relations)
        for r in relations:
            seen_rel.add((norm_key(r["source"]), norm_key(r["target"]), r["type"]))

    # 4) 补充关系
    added = 0
    for item in data.get("relations_add") or []:
        if not isinstance(item, dict):
            continue
        sk = find(item.get("source"))
        tk = find(item.get("target"))
        rtype = str(item.get("type") or "").strip().lower()
        if sk is None or tk is None or sk == tk or rtype not in RELATION_TYPES or rtype not in allowed_types:
            continue
        key = (sk, tk, rtype)
        if key in seen_rel:
            continue
        seen_rel.add(key)
        relations.append({
            "source": by_norm[sk]["name"], "target": by_norm[tk]["name"],
            "type": rtype, "explanation": str(item.get("explanation") or "").strip()[:600],
            "origin": "ai", "evidence": [],
        })
        added += 1

    # 5) 分组：知识点 / 课程按学习顺序覆盖全部概念；问题图不强制分组
    parsed_groups: list[tuple[str, str, list[str]]] = []
    if gtype == "question":
        groups = original_groups
    else:
        parsed_groups = []
        used_group_names: set[str] = set()
        assigned_concepts: set[str] = set()
        for g in data.get("groups") or []:
            if not isinstance(g, dict):
                continue
            gname = _clean_group(g.get("name"))
            if not gname or gname in used_group_names:
                continue
            valid: list[str] = []
            for raw in g.get("concepts") or []:
                k = find(raw)
                if k is None or k in assigned_concepts:
                    continue
                assigned_concepts.add(k)
                valid.append(k)
            if not valid:
                continue
            used_group_names.add(gname)
            parsed_groups.append((gname, str(g.get("summary") or "").strip()[:120], valid))
        if parsed_groups:
            for c in concepts:
                c["group"] = ""
            groups = []
            for gname, summary, valid in parsed_groups:
                for k in valid:
                    by_norm[k]["group"] = gname
                groups.append({"name": gname, "summary": summary})
        else:
            groups = _groups_from_concepts(concepts, original_groups)
            valid_group_names = {x["name"] for x in groups}
            for c in concepts:
                if _clean_group(c.get("group")) not in valid_group_names:
                    c["group"] = ""

    # 6) 入口
    entry = ""
    ek = find(data.get("entry"))
    if ek is not None:
        entry = by_norm[ek]["name"]
    else:
        old_k = find(original_entry) if original_entry else None
        if old_k is not None:
            entry = by_norm[old_k]["name"]

    changed = bool(merged_pairs or removed or added or (parsed_groups if gtype != "question" else []))
    if changed:
        notes = []
        if merged_pairs:
            notes.append(f"合并重复/过细概念 {len(merged_pairs)} 组（如「{merged_pairs[0][0]}」→「{merged_pairs[0][1]}」）")
        if added:
            notes.append(f"补充 {added} 条主干关系")
        if removed:
            notes.append(f"删除 {removed} 条冗余关系")
        if gtype != "question" and parsed_groups:
            notes.append(f"划分为 {len(parsed_groups)} 个主题分组")
        warnings.append("全局整合：" + "；".join(notes) + "。")

    out = dict(payload)
    out["graph_type"] = gtype
    out["concepts"] = [
        {
            **c,
            "definition": c.get("definition", ""), "context": c.get("context", ""), "group": c.get("group", ""),
            "full_text": c.get("full_text", ""),
            "node_kind": c.get("node_kind", "concept"), "role": c.get("role", ""),
            "mastery": c.get("mastery", ""), "alias": c.get("alias", ""),
            "origin": c.get("origin", "ai"), "evidence": c.get("evidence", []),
        }
        for c in concepts
    ]
    out["relations"] = relations
    out["groups"] = groups
    out["entry"] = entry
    out["warnings"] = _dedupe(warnings)
    out["review_notes"] = _dedupe(review_notes)
    out["review_suggestions"] = review_suggestions
    return out


# ---------------------------------------------------------------- 分类型校验器

def _normalize_relation_base(relations: list[dict], concepts: list[dict], allowed_types: set[str],
                             warnings: list[str], graph_type: str) -> list[dict]:
    """通用关系清洗：类型白名单、端点存在、自环、重复。"""
    names = {norm_key(c["name"]): c["name"] for c in concepts}
    out: list[dict] = []
    seen: set[tuple[str, str, str]] = set()
    for r in relations:
        if not isinstance(r, dict):
            continue
        sk = norm_key(str(r.get("source") or ""))
        tk = norm_key(str(r.get("target") or ""))
        rtype = str(r.get("type") or "").strip().lower()
        if sk not in names or tk not in names:
            warnings.append(f"关系 {r.get('source', '')} -[{rtype}]-> {r.get('target', '')} 的端点不存在，已忽略。")
            continue
        if sk == tk:
            continue
        if rtype not in RELATION_TYPES or rtype not in allowed_types:
            warnings.append(f"关系类型「{rtype or '空'}」不适用于当前图类型，已忽略。")
            continue
        key = (sk, tk, rtype)
        if key in seen:
            continue
        seen.add(key)
        out.append({
            "source": names[sk], "target": names[tk], "type": rtype,
            "explanation": str(r.get("explanation") or "").strip()[:600],
            "origin": r.get("origin") if r.get("origin") in ("source", "inferred", "ai", "user") else "ai",
            "evidence": list(r.get("evidence") or []),
        })
    return out


def _normalize_concepts_base(concepts: list[dict], graph_type: str) -> list[dict]:
    out = []
    for c in concepts:
        if not isinstance(c, dict) or not str(c.get("name") or "").strip():
            continue
        item = dict(c)
        item["name"] = _clean_name(c.get("name"))
        item["full_text"] = str(c.get("full_text") or "").strip()[:MAX_FULL_CHARS]
        item.setdefault("definition", "")
        item.setdefault("context", "")
        item.setdefault("group", "")
        item["node_kind"] = item.get("node_kind") if graph_type == "question" and item.get("node_kind") in NODE_KINDS else "concept"
        display = str(item.get("display") or "normal").strip().lower()
        item["display"] = display if graph_type == "question" and display in ("normal", "small", "hidden") else "normal"
        item["role"] = item.get("role") if graph_type == "course" and item.get("role") in ("trunk", "branch") else ""
        item["mastery"] = "known" if str(item.get("mastery") or "").lower() == "known" else ""
        item["alias"] = item.get("alias") or ""
        item["origin"] = item.get("origin") if item.get("origin") in ("source", "inferred", "ai", "user") else "ai"
        item["evidence"] = list(item.get("evidence") or [])
        out.append(item)
    return out


def _dedupe_concepts_by_fold(concepts: list[dict], relations: list[dict], warnings: list[str]) -> tuple[list[dict], list[dict]]:
    """校验器兜底：去虚词同名折叠（合并证据、改写关系端点）。"""
    kept: list[dict] = []
    by_fold: dict[str, dict] = {}
    alias_map: dict[str, str] = {}
    for c in concepts:
        fk = fold_key(c["name"])
        if fk in by_fold:
            keep = by_fold[fk]
            if not keep.get("definition") and c.get("definition"):
                keep["definition"] = c["definition"]
            if not keep.get("context") and c.get("context"):
                keep["context"] = c["context"]
            if not keep.get("group") and c.get("group"):
                keep["group"] = c["group"]
            if not keep.get("role") and c.get("role"):
                keep["role"] = c["role"]
            if c.get("mastery") == "known":
                keep["mastery"] = "known"
            keep["evidence"] = _merge_evidence_lists(keep.get("evidence"), c.get("evidence"))
            if keep.get("origin") != "source" and c.get("origin") == "source":
                keep["origin"] = "source"
            alias_map[norm_key(c["name"])] = keep["name"]
            warnings.append(f"已合并同义概念：「{c['name']}」→「{keep['name']}」。")
            continue
        by_fold[fk] = c
        kept.append(c)
    if alias_map:
        new_rels = []
        for r in relations:
            src = alias_map.get(norm_key(r["source"]), r["source"])
            tgt = alias_map.get(norm_key(r["target"]), r["target"])
            if norm_key(src) == norm_key(tgt):
                continue
            nr = dict(r)
            nr["source"], nr["target"] = src, tgt
            new_rels.append(nr)
        relations = new_rels
    return kept, relations


def _clean_groups(groups: list[dict], concepts: list[dict], warnings: list[str], *,
                  dissolve_single: bool = False) -> list[dict]:
    """整理分组：去掉空组；可选解散单概念分组（知识点）。概念上的 group 字段同步清理。"""
    declared: dict[str, dict] = {}
    for g in groups or []:
        if not isinstance(g, dict):
            continue
        name = _clean_group(g.get("name"))
        if not name or name in declared:
            continue
        declared[name] = {"name": name, "summary": str(g.get("summary") or "").strip()[:120]}
    for c in concepts:
        gname = _clean_group(c.get("group"))
        if gname and gname not in declared:
            declared[gname] = {"name": gname, "summary": ""}
    counts: dict[str, int] = {}
    for c in concepts:
        gname = _clean_group(c.get("group"))
        if gname:
            counts[gname] = counts.get(gname, 0) + 1
    if dissolve_single:
        for gname, cnt in list(counts.items()):
            if cnt < 2 and gname in declared:
                for c in concepts:
                    if _clean_group(c.get("group")) == gname:
                        c["group"] = ""
                warnings.append(f"已解散单概念分组「{gname}」（组内概念不足 2 个）。")
                counts.pop(gname, None)
    out: list[dict] = []
    for name, meta in declared.items():
        if counts.get(name, 0) <= 0:
            continue
        out.append({"name": name, "summary": meta.get("summary", "")})
    valid_names = {g["name"] for g in out}
    for c in concepts:
        gname = _clean_group(c.get("group"))
        c["group"] = gname if gname in valid_names else ""
    return out


def _degree_warnings(concepts: list[dict], relations: list[dict], warnings: list[str], *,
                     threshold: int, label: str) -> None:
    deg: dict[str, int] = {}
    for r in relations:
        if r.get("type") == "related":
            continue
        s, t = norm_key(r["source"]), norm_key(r["target"])
        deg[s] = deg.get(s, 0) + 1
        deg[t] = deg.get(t, 0) + 1
    names = {norm_key(c["name"]): c["name"] for c in concepts}
    for key, count in sorted(deg.items(), key=lambda kv: (-kv[1], kv[0])):
        if count > threshold:
            warnings.append(f"「{names.get(key, key)}」直接连接了 {count} 个概念：{label}")


def _mk_concept(name, **kw):
    base = {"name": name, "definition": "", "context": "", "full_text": "", "group": "",
            "display": "normal", "node_kind": "concept", "role": "", "mastery": "", "alias": "",
            "origin": "ai", "evidence": []}
    base.update(kw)
    return base


def _issue(rule: str, target: str, message: str, allowed_actions: list[str]) -> dict:
    return {"rule": rule, "target": target, "message": message, "allowed_actions": list(allowed_actions)}


def _dedupe_issues(issues: list[dict]) -> list[dict]:
    seen: set[tuple] = set()
    out: list[dict] = []
    for it in issues or []:
        if not isinstance(it, dict):
            continue
        key = (it.get("rule"), it.get("target"), it.get("message"))
        if key in seen:
            continue
        seen.add(key)
        out.append(it)
    return out


def validate_knowledge(payload: dict) -> dict:
    """知识点校验（v0.7）：只做安全修复（格式、重复关系、非法类型、自环、空组）；语义问题进 quality_issues。"""
    warnings: list[str] = []
    dropped: list[str] = []
    issues: list[dict] = list(payload.get("quality_issues") or [])
    allowed = set(RELATION_TYPES_BY_GRAPH["knowledge"])
    concepts = _normalize_concepts_base(payload.get("concepts") or [], "knowledge")
    concepts, relations = _dedupe_concepts_by_fold(concepts, list(payload.get("relations") or []), warnings)
    relations = _normalize_relation_base(relations, concepts, allowed, warnings, "knowledge")
    groups = _clean_groups(payload.get("groups") or [], concepts, warnings, dissolve_single=False)
    _degree_warnings(concepts, relations, warnings, threshold=HUB_WARN_DEGREE_STRICT,
                     label="星型辐射不易读，建议增加中间分类概念或拆分。")
    counts: dict[str, int] = {}
    for c in concepts:
        g = _clean_group(c.get("group"))
        if g:
            counts[g] = counts.get(g, 0) + 1
    for g, cnt in counts.items():
        if cnt < 2:
            issues.append(_issue("single_concept_group", f"group:{g}",
                                 f"分组「{g}」只有 {cnt} 个概念", ["merge_group", "keep"]))
    names = {norm_key(c["name"]) for c in concepts}
    entry = str(payload.get("entry") or "")
    if entry and norm_key(entry) not in names:
        entry = ""
    if not entry and concepts:
        entry = concepts[0]["name"]
    out = dict(payload)
    out.update({"graph_type": "knowledge", "concepts": concepts, "relations": relations,
                "groups": groups, "entry": entry, "warnings": warnings,
                "quality_issues": _dedupe_issues(issues)})
    return {"payload": out, "warnings": warnings, "dropped": dropped}


def validate_course(payload: dict, learner_profile: dict | None = None) -> dict:
    """课程校验（v0.7）：安全修复（关系类型/端点/自环/重复、precedes 去环）；
    主干连通性/度/无关概念只记质检问题，不静默删改概念、不重排主干。"""
    warnings: list[str] = []
    dropped: list[str] = []
    issues: list[dict] = list(payload.get("quality_issues") or [])
    allowed = set(RELATION_TYPES_BY_GRAPH["course"])
    concepts = _normalize_concepts_base(payload.get("concepts") or [], "course")
    concepts, relations = _dedupe_concepts_by_fold(concepts, list(payload.get("relations") or []), warnings)
    relations = _normalize_relation_base(relations, concepts, allowed, warnings, "course")
    by_norm = {norm_key(c["name"]): c for c in concepts}

    # precedes 去环（安全修复：只删除成环的边）
    prec = [r for r in relations if r["type"] == "precedes"]
    others = [r for r in relations if r["type"] != "precedes"]
    kept: list[dict] = []
    adj: dict[str, set[str]] = {}

    def reachable(a: str, b: str) -> bool:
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

    for e in prec:
        s, t = norm_key(e["source"]), norm_key(e["target"])
        if s not in by_norm or t not in by_norm or s == t:
            continue
        if reachable(t, s):
            warnings.append(f"已删除成环的学习顺序关系：{e['source']} → {e['target']}。")
            continue
        kept.append(e)
        adj.setdefault(s, set()).add(t)
    relations = kept + others

    trunk_norm: list[str] = [norm_key(c["name"]) for c in concepts if c.get("role") == "trunk"]
    for r in kept:
        for n in (norm_key(r["source"]), norm_key(r["target"])):
            if n not in trunk_norm:
                trunk_norm.append(n)
    if not trunk_norm and concepts:
        trunk_norm = [norm_key(concepts[0]["name"])]
        warnings.append("课程图缺少学习顺序主干（precedes 关系不足 2 个概念），请重新生成或补充学习顺序关系。")
        issues.append(_issue("course_no_trunk", "graph", "缺少学习顺序主干（precedes）", ["regenerate", "manual"]))
    trunk_set = set(trunk_norm)
    for c in concepts:
        k = norm_key(c["name"])
        if c.get("role") not in ("trunk", "branch"):
            c["role"] = "trunk" if k in trunk_set else "branch"

    out_deg: dict[str, int] = {}
    in_deg: dict[str, int] = {}
    for e in kept:
        s, t = norm_key(e["source"]), norm_key(e["target"])
        out_deg[s] = out_deg.get(s, 0) + 1
        in_deg[t] = in_deg.get(t, 0) + 1
    sources = [n for n in trunk_norm if in_deg.get(n, 0) == 0]
    sinks = [n for n in trunk_norm if out_deg.get(n, 0) == 0]
    if len(sources) > 1 or len(sinks) > 1:
        msg = f"主干不是单源单汇单链（源 {len(sources)} 个 / 汇 {len(sinks)} 个）"
        warnings.append(msg + "，已记录为质检问题。")
        issues.append(_issue("course_trunk_branching", "trunk", msg, ["regen_trunk", "keep"]))
    for n, cnt in out_deg.items():
        if cnt > 3 and n in by_norm:
            issues.append(_issue("course_trunk_out_degree", f"concept:{by_norm[n]['name']}",
                                 f"主干概念「{by_norm[n]['name']}」学习顺序出度 {cnt} > 3", ["regen_trunk", "keep"]))
    for n, cnt in in_deg.items():
        if cnt > 3 and n in by_norm:
            issues.append(_issue("course_trunk_in_degree", f"concept:{by_norm[n]['name']}",
                                 f"主干概念「{by_norm[n]['name']}」学习顺序入度 {cnt} > 3", ["regen_trunk", "keep"]))

    if trunk_set:
        und: dict[str, set[str]] = {norm_key(c["name"]): set() for c in concepts}
        for r in relations:
            s, t = norm_key(r["source"]), norm_key(r["target"])
            if s in und and t in und:
                und[s].add(t)
                und[t].add(s)
        connected = set(trunk_set)
        stack = list(trunk_set)
        while stack:
            cur = stack.pop()
            for nxt in und.get(cur, ()):
                if nxt not in connected:
                    connected.add(nxt)
                    stack.append(nxt)
        for c in concepts:
            if norm_key(c["name"]) not in connected:
                msg = f"「{c['name']}」与主干无关（没有关系连到主干）"
                warnings.append(msg + "。")
                issues.append(_issue("course_unrelated", f"concept:{c['name']}", msg, ["remove", "connect", "keep"]))

    _degree_warnings(concepts, relations, warnings, threshold=COURSE_STAR_DEGREE,
                     label="结构度偏高（星型倾向），建议增加中间分支或减少并列直连。")
    groups = _clean_groups(payload.get("groups") or [], concepts, warnings, dissolve_single=False)
    entry = str(payload.get("entry") or "")
    if not entry or norm_key(entry) not in by_norm:
        entry = by_norm[trunk_norm[0]]["name"] if trunk_norm and trunk_norm[0] in by_norm else (
            concepts[0]["name"] if concepts else "")
    elif trunk_norm and norm_key(entry) not in trunk_set:
        entry = by_norm[trunk_norm[0]]["name"]
    out = dict(payload)
    out.update({"graph_type": "course", "concepts": concepts, "relations": relations,
                "groups": groups, "entry": entry, "warnings": warnings,
                "quality_issues": _dedupe_issues(issues)})
    return {"payload": out, "warnings": warnings, "dropped": dropped}


def validate_question(payload: dict, learner_profile: dict | None = None) -> dict:
    """问题校验（v0.7，多小问模式）：每个小问 1 个 question + 自己 1 个 answer + 自己 step_next 链；
    安全修复端点/类型/自环/重复/成环/单链；无关知识只记质检问题，不静默删除。
    带题干组/隐藏条件的新结构走 stem_question.validate_stem_question。"""
    from .stem_question import is_stem_question_payload, validate_stem_question
    if is_stem_question_payload(payload):
        return validate_stem_question(payload, learner_profile)
    warnings: list[str] = []
    dropped: list[str] = []
    issues: list[dict] = list(payload.get("quality_issues") or [])
    allowed = set(RELATION_TYPES_BY_GRAPH["question"])
    concepts = _normalize_concepts_base(payload.get("concepts") or [], "question")
    concepts, relations = _dedupe_concepts_by_fold(concepts, list(payload.get("relations") or []), warnings)
    relations = _normalize_relation_base(relations, concepts, allowed, warnings, "question")
    by_norm = {norm_key(c["name"]): c for c in concepts}

    def ensure_kind(kind: str, name: str) -> dict:
        c = _mk_concept(name, node_kind=kind)
        concepts.append(c)
        by_norm[norm_key(name)] = c
        return c

    questions = [c for c in concepts if c["node_kind"] == "question"]
    if not questions:
        q = ensure_kind("question", "题目")
        warnings.append("缺少问题节点，已补充「题目」节点。")
        questions = [q]
    answers = [c for c in concepts if c["node_kind"] == "answer"]
    kinds = {norm_key(c["name"]): c["node_kind"] for c in concepts}

    def endpoint_ok(rtype: str, sk: str, tk: str) -> bool:
        skind, tkind = kinds.get(sk), kinds.get(tk)
        if rtype == "has_answer":
            return skind == "question" and tkind == "answer"
        if rtype == "has_step":
            return skind == "question" and tkind == "step"
        if rtype == "step_next":
            return skind == "step" and tkind == "step"
        if rtype == "step_uses":
            return skind == "step" and tkind == "concept"
        if rtype == "requires":
            return skind in ("question", "step", "concept") and tkind in ("concept", "answer")
        if rtype == "precedes":
            return False
        return skind == "concept" and tkind == "concept"

    filtered: list[dict] = []
    for r in relations:
        sk, tk = norm_key(r["source"]), norm_key(r["target"])
        if not endpoint_ok(r["type"], sk, tk):
            warnings.append(f"关系 {r['source']} -[{r['type']}]-> {r['target']} 的端点不符合问题图语义，已忽略。")
            continue
        filtered.append(r)
    relations = filtered

    q_norms = [norm_key(q["name"]) for q in questions]
    has_answer = [r for r in relations if r["type"] == "has_answer"]
    others = [r for r in relations if r["type"] != "has_answer"]
    claimed_answers: set[str] = set()
    answer_of_q: dict[str, str] = {}
    kept_ha: list[dict] = []
    for qn in q_norms:
        cand = next((r for r in has_answer
                     if norm_key(r["source"]) == qn and norm_key(r["target"]) not in claimed_answers), None)
        if cand is not None:
            kept_ha.append(cand)
            claimed_answers.add(norm_key(cand["target"]))
            answer_of_q[qn] = norm_key(cand["target"])
    for qn in q_norms:
        if qn in answer_of_q:
            continue
        free = next((norm_key(a["name"]) for a in answers if norm_key(a["name"]) not in claimed_answers), None)
        if free is None:
            base = "答案" if len(q_norms) == 1 else f"{by_norm[qn]['name']}·答案"
            nm = base[:MAX_NAME_CHARS]
            if norm_key(nm) in by_norm:
                nm = (nm + "·答")[:MAX_NAME_CHARS]
            a = ensure_kind("answer", nm)
            answers.append(a)
            warnings.append(f"已为「{by_norm[qn]['name']}」补充答案节点。")
            free = norm_key(a["name"])
        claimed_answers.add(free)
        answer_of_q[qn] = free
        kept_ha.append({"source": by_norm[qn]["name"], "target": by_norm[free]["name"], "type": "has_answer",
                        "explanation": "问题与参考答案的对应", "origin": "ai", "evidence": []})
    for a in answers:
        if norm_key(a["name"]) not in claimed_answers:
            a["node_kind"] = "concept"
            warnings.append(f"答案节点「{a['name']}」没有对应小问，已改为知识概念。")
    relations = kept_ha + others
    kinds = {norm_key(c["name"]): c["node_kind"] for c in concepts}

    steps = [c for c in concepts if c["node_kind"] == "step"]
    step_norms = [norm_key(c["name"]) for c in steps]
    has_step = [r for r in relations if r["type"] == "has_step"]
    base_rels = [r for r in relations if r["type"] != "has_step"]
    step_parent: dict[str, str] = {}
    for r in has_step:
        s, t = norm_key(r["source"]), norm_key(r["target"])
        if s in q_norms and t in step_norms and t not in step_parent:
            step_parent[t] = s
    for sn in step_norms:
        if sn not in step_parent:
            step_parent[sn] = q_norms[0]
            has_step.append({"source": by_norm[q_norms[0]]["name"], "target": by_norm[sn]["name"],
                             "type": "has_step", "explanation": "关键步骤", "origin": "ai", "evidence": []})
            warnings.append(f"步骤「{by_norm[sn]['name']}」未归属小问，已挂到第一个小问。")
    seen_hs: set[tuple[str, str]] = set()
    hs_clean: list[dict] = []
    for r in has_step:
        key = (norm_key(r["source"]), norm_key(r["target"]))
        if key in seen_hs:
            continue
        seen_hs.add(key)
        hs_clean.append(r)
    relations = hs_clean + base_rels

    step_next = [r for r in relations if r["type"] == "step_next"]
    base_rels = [r for r in relations if r["type"] != "step_next"]
    new_chain: list[dict] = []
    for qn in q_norms:
        group_steps = [sn for sn in step_norms if step_parent.get(sn) == qn]
        if len(group_steps) < 2:
            continue
        gset = set(group_steps)
        nxt: dict[str, list[str]] = {}
        indeg = {n: 0 for n in group_steps}
        for r in step_next:
            s, t = norm_key(r["source"]), norm_key(r["target"])
            if s in gset and t in gset and s != t:
                nxt.setdefault(s, []).append(t)
                indeg[t] += 1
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
        if not order:
            order = list(group_steps)
        for i in range(len(order) - 1):
            new_chain.append({"source": by_norm[order[i]]["name"], "target": by_norm[order[i + 1]]["name"],
                              "type": "step_next", "explanation": "按解题顺序的下一步", "origin": "ai", "evidence": []})
    old_sig = {(norm_key(r["source"]), norm_key(r["target"])) for r in step_next}
    new_sig = {(norm_key(r["source"]), norm_key(r["target"])) for r in new_chain}
    if step_next and old_sig != new_sig:
        warnings.append("已按每个小问的步骤顺序重建 step_next 单链。")
    relations = base_rels + new_chain

    requires = [r for r in relations if r["type"] == "requires"]
    other_rels = [r for r in relations if r["type"] != "requires"]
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
    relations = other_rels + kept_requires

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
        if r["type"] in ("has_step", "step_uses", "requires", "step_next", "has_answer"):
            out_map.setdefault(norm_key(r["source"]), []).append(norm_key(r["target"]))
    reachable = set(q_norms)
    stack = list(q_norms)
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
            issues.append(_issue("question_unrelated", f"concept:{c['name']}", msg, ["remove", "connect", "keep"]))

    _degree_warnings(concepts, relations, warnings, threshold=COURSE_STAR_DEGREE,
                     label="结构度偏高，建议拆分中间步骤或知识节点。")
    groups = _clean_groups(payload.get("groups") or [], concepts, warnings, dissolve_single=False)
    qn0 = q_norms[0]
    entry = by_norm[qn0]["name"] if qn0 in by_norm else (concepts[0]["name"] if concepts else "")
    out = dict(payload)
    out.update({"graph_type": "question", "concepts": concepts, "relations": relations,
                "groups": groups, "entry": entry, "warnings": warnings,
                "quality_issues": _dedupe_issues(issues)})
    return {"payload": out, "warnings": warnings, "dropped": dropped}


def validate_payload(payload: dict, graph_type: str = "knowledge",
                     learner_profile: dict | None = None) -> dict:
    """按图类型调用校验器，并把警告合并进 payload.warnings；返回校验后的 payload。"""
    gtype = _gtype(graph_type)
    if gtype == "course":
        result = validate_course(payload, learner_profile)
    elif gtype == "question":
        result = validate_question(payload, learner_profile)
    else:
        result = validate_knowledge(payload)
    out = result["payload"]
    out["graph_type"] = gtype
    out["warnings"] = _dedupe(list(payload.get("warnings") or []) + list(result["warnings"]))
    return out


def quality_check(payload: dict, graph_type: str = "knowledge") -> list[dict]:
    """生成后质检：返回带错误定位的问题列表 [{rule, target, message, allowed_actions}]。"""
    gtype = _gtype(graph_type)
    issues: list[dict] = list(payload.get("quality_issues") or [])
    concepts = [c for c in payload.get("concepts") or [] if isinstance(c, dict)]
    for c in concepts:
        nm = str(c.get("name") or "")
        if len(nm) > MAX_NAME_CHARS:
            issues.append(_issue("name_too_long", f"concept:{nm[:MAX_NAME_CHARS]}",
                                 f"短标题「{nm[:30]}」超过 {MAX_NAME_CHARS} 字", ["shorten_title"]))
    if gtype == "question":
        qs = [c for c in concepts if c.get("node_kind") == "question"]
        if not qs:
            issues.append(_issue("missing_question", "graph", "问题图缺少 question 节点", ["regenerate"]))
        for c in concepts:
            if c.get("node_kind") in ("question", "answer") and not str(c.get("full_text") or "").strip():
                issues.append(_issue("missing_full_text", f"concept:{c.get('name')}",
                                     f"「{c.get('name')}」缺少完整文本 full_text", ["regenerate"]))
        has_stem_structure = any(c.get("node_kind") == "stem_group" for c in concepts)
        if has_stem_structure:
            # 新结构：答案通过“下一步骤”连在分支末端，不再要求 has_answer
            has_answer_node = any(c.get("node_kind") == "answer" for c in concepts)
            if not has_answer_node:
                for q in qs:
                    issues.append(_issue("question_no_answer", f"concept:{q.get('name')}",
                                         f"小问「{q.get('name')}」没有答案节点", ["regenerate"]))
            for g in [c for c in concepts if c.get("node_kind") == "stem_group"]:
                if not str(g.get("full_text") or "").strip():
                    issues.append(_issue("missing_stem_text", f"concept:{g.get('name')}",
                                         f"题干组「{g.get('name')}」缺少完整题干 full_text", ["regenerate"]))
        else:
            ha = {(norm_key(str(r.get("source") or "")), norm_key(str(r.get("target") or "")))
                  for r in payload.get("relations") or [] if isinstance(r, dict) and r.get("type") == "has_answer"}
            for q in qs:
                qk = norm_key(str(q.get("name") or ""))
                if not any(s == qk for s, _ in ha):
                    issues.append(_issue("question_no_answer", f"concept:{q.get('name')}",
                                         f"小问「{q.get('name')}」没有 has_answer 关系", ["regenerate"]))
    if gtype == "knowledge":
        for c in concepts:
            if not str(c.get("definition") or "").strip():
                issues.append(_issue("empty_definition", f"concept:{c.get('name')}",
                                     f"「{c.get('name')}」没有解释", ["add_definition"]))
    return _dedupe_issues(issues)


def repair_payload(payload: dict, issues: list[dict], *, title: str = "", prompt: str = "",
                   model: str | None = None, graph_type: str = "knowledge",
                   learner_profile: dict | None = None, reasoning: str | None = None,
                   trace=None) -> dict:
    """带错误定位的自动修复：只修 issues 指向的问题；返回修复后的 payload，并记录 repair 信息。"""
    gtype = _gtype(graph_type)
    if not issues or not payload.get("concepts"):
        return payload
    from .stem_question import is_stem_question_payload
    is_stem_q = gtype == "question" and is_stem_question_payload(payload)
    concepts = [c for c in payload.get("concepts") or [] if isinstance(c, dict)]
    id_of = {norm_key(str(c.get("name") or "")): f"c{i + 1}" for i, c in enumerate(concepts)}
    lines = [f"资料 / 脑图：{title or '未命名'}（类型：{gtype}）",
             "当前图（请只修复下列定位到的问题，其余节点/关系尽量原样保留）：", "概念（ID 稳定）："]
    for c in concepts:
        cid = id_of.get(norm_key(str(c.get("name") or "")), "?")
        kind = c.get("node_kind") or "concept"
        disp = str(c.get("display") or "normal")
        ft = str(c.get("full_text") or "").replace("\n", " ")[:160]
        lines.append(f"- [{cid}] {c.get('name')}（kind={kind}，display={disp}）定义：{str(c.get('definition') or '')[:120] or '（空）'}"
                     + (f"；full_text：{ft}" if ft else "") + (f"；group={c.get('group')}" if c.get("group") else ""))
    lines.append("关系（用 ID）：")
    for r in (payload.get("relations") or [])[:200]:
        s = id_of.get(norm_key(str(r.get("source") or "")), r.get("source"))
        t = id_of.get(norm_key(str(r.get("target") or "")), r.get("target"))
        lines.append(f"- {s} -[{r.get('type')}]-> {t}：{str(r.get('explanation') or '')[:50]}")
    lines.append("")
    lines.append("需要修复的问题（带定位与允许操作）：")
    for it in issues:
        lines.append(f"- 规则 {it.get('rule')} ｜ 定位 {it.get('target')} ｜ {it.get('message')} ｜ 允许操作：{', '.join(it.get('allowed_actions') or [])}")
    lines.append("")
    lines.append("请输出修复后的完整 JSON（保持原结构：concepts 用原短标题 name，relations 用概念 name 作为 source/target，"
                 "groups、entry；不要删除/合并概念，除非问题的允许操作明确要求；不要把完整题干/答案截断，短标题 ≤20 字，完整文本放 full_text）。")
    if gtype == "question" and is_stem_q:
        lines.append("问题图规则（新结构，必须完整保留）：每个大题 1 个 stem_group（题干组），完整题干放 full_text；"
                     "题干直接条件为 node_kind=condition、display=hidden 的节点，且各有 1 条 related 关系（题干组→条件，explanation=题干条件）；"
                     "派生条件为 display=normal 的 condition 节点；每个小问 1 个 question；问题由题干组经 contains_question 连接；"
                     "关键步骤只连 question→第一步，其后 step_next 组成直线链，最后一步经 step_next 连到 answer；"
                     "steps 使用条件为 step_uses（步骤→条件/知识），条件间推导为 derives（条件→条件）；requires 不能成环。"
                     "不要增删节点种类，不要改写 stem_group/condition 的 display 与 node_kind。")
    elif gtype == "question":
        lines.append("问题图规则：每个小问 1 个 question + 自己 1 个 answer + 自己的 step_next 链；共享知识只建一次；简单题允许 0 步 0 知识；requires 不能成环。")
    try:
        raw = llm.chat(
            [{"role": "system", "content": "你是严谨的脑图审校与修复助手，只输出修复后的 JSON 对象。"},
             {"role": "user", "content": "\n".join(lines)}],
            json_mode=True, temperature=0.0, model=model, kind=f"repair:{gtype}",
            expected_completion=1600, reasoning=reasoning,
        )
    except llm.BudgetExceeded:
        raise
    except Exception as exc:
        out = dict(payload)
        out["repair"] = {"attempted": 1, "fixed": False, "error": f"修复调用失败：{exc}"}
        return out
    if trace is not None:
        try:
            trace(f"repair:{gtype}", "repair", raw)
        except Exception:
            pass
    try:
        data = llm.parse_json_object(raw)
    except ValueError:
        out = dict(payload)
        out["repair"] = {"attempted": 1, "fixed": False, "error": "修复结果无法解析为 JSON"}
        return out
    if not isinstance(data, dict) or not data.get("concepts"):
        out = dict(payload)
        out["repair"] = {"attempted": 1, "fixed": False, "error": "修复结果缺少 concepts"}
        return out
    orig_by_norm = {norm_key(str(c.get("name") or "")): c for c in concepts}
    # 新问题图的结构节点（题干组 / 问题 / 答案 / 步骤 / 条件）不允许被修复模型丢掉或改种类；
    # 一旦修复结果缺了结构节点，宁可保留原结果等待人工审阅，也不能把已搭好的结构改坏。
    struct_kinds = ("stem_group", "question", "answer", "step", "condition")
    orig_struct = {
        norm_key(str(c.get("name") or "")): c for c in concepts
        if is_stem_q and str(c.get("node_kind") or "concept") in struct_kinds
        and str(c.get("display") or "normal") != "small"
    }
    if orig_struct:
        returned = {norm_key(str(c.get("name") or c.get("short_title") or "")) for c in data.get("concepts") or [] if isinstance(c, dict)}
        missing = [c["name"] for k, c in orig_struct.items() if k not in returned]
        if missing:
            out = dict(payload)
            out["repair"] = {"attempted": 1, "fixed": False,
                             "error": f"修复结果缺少 {len(missing)} 个原有结构节点（{('、'.join(missing[:6]))}），已保留原结果"}
            return out
    new_concepts = []
    for c in data.get("concepts") or []:
        if not isinstance(c, dict):
            continue
        nm = str(c.get("name") or c.get("short_title") or "").strip()
        if not nm:
            continue
        orig = orig_by_norm.get(norm_key(nm)) or {}
        merged_c = dict(orig)
        merged_c.update({k: v for k, v in c.items() if v not in (None, "", [])})
        if is_stem_q and orig:
            merged_c["node_kind"] = orig.get("node_kind") or "concept"
            merged_c["display"] = orig.get("display") or "normal"
        if not merged_c.get("evidence") and orig.get("evidence"):
            merged_c["evidence"] = orig.get("evidence")
        if not merged_c.get("full_text") and orig.get("full_text"):
            merged_c["full_text"] = orig.get("full_text")
        if not merged_c.get("origin") and orig.get("origin"):
            merged_c["origin"] = orig.get("origin")
        new_concepts.append(merged_c)
    repaired = dict(payload)
    repaired["concepts"] = new_concepts or payload.get("concepts")
    repaired["relations"] = data.get("relations") if isinstance(data.get("relations"), list) else payload.get("relations")
    repaired["groups"] = data.get("groups") if isinstance(data.get("groups"), list) else payload.get("groups")
    repaired["entry"] = data.get("entry") or payload.get("entry")
    repaired["quality_issues"] = []
    repaired["warnings"] = _dedupe(list(payload.get("warnings") or []) + ["已按质检问题进行一次带定位的自动修复。"])
    repaired = validate_payload(repaired, gtype, learner_profile)
    if orig_struct:
        now_by_norm = {norm_key(str(c.get("name") or "")): c for c in repaired.get("concepts") or []}
        broken = [c["name"] for k, c in orig_struct.items()
                  if k not in now_by_norm or str(now_by_norm[k].get("node_kind") or "concept") != str(c.get("node_kind") or "concept")
                  or str(now_by_norm[k].get("display") or "normal") != str(c.get("display") or "normal")]
        if broken:
            out = dict(payload)
            out["repair"] = {"attempted": 1, "fixed": False,
                             "error": f"修复结果改动了原有结构节点（{('、'.join(broken[:6]))}），已保留原结果"}
            return out
    repaired["repair"] = {"attempted": 1, "fixed": True}
    return repaired


# ---------------------------------------------------------------- 问题图 v0.7：分题分问 → 逐问求解

QUESTION_PLAN_MAX_CHARS = 12000


def _sanitize_plan(data: dict) -> dict:
    shared = str(data.get("shared_context") or "").strip()
    out: list[dict] = []
    for item in data.get("questions") or []:
        if not isinstance(item, dict):
            continue
        label = str(item.get("label") or "").strip()[:16]
        parent = str(item.get("parent") or "").strip()[:40]
        full_text = str(item.get("full_text") or "").strip()
        raw_title = str(item.get("short_title") or item.get("title") or item.get("question") or "").strip()
        if not full_text and raw_title:
            full_text = raw_title
        if not raw_title and full_text:
            raw_title = full_text
        title, over = _short_title(raw_title)
        if over and not full_text:
            full_text = raw_title
        if not title:
            continue
        deps = item.get("depends_on") or []
        if isinstance(deps, str):
            deps = [deps]
        out.append({
            "label": label, "parent": parent, "short_title": title,
            "full_text": full_text[:MAX_FULL_CHARS],
            "answer_hint": str(item.get("answer_hint") or item.get("answer") or "").strip()[:MAX_FULL_CHARS],
            "depends_on": [str(d).strip()[:16] for d in deps if str(d).strip()],
        })
    if not out:
        text = str(data.get("_fallback_text") or "").strip()
        if text:
            title, _ = _short_title(text)
            out.append({"label": "", "parent": "", "short_title": title or "题目", "full_text": text[:MAX_FULL_CHARS],
                        "answer_hint": "", "depends_on": []})
    stem_out: list[dict] = []
    for g in data.get("stem_groups") or []:
        if not isinstance(g, dict):
            continue
        raw_title = str(g.get("title") or g.get("short_title") or g.get("name") or "").strip()
        g_title, over = _short_title(raw_title or "题干组")
        full_text = str(g.get("full_text") or g.get("text") or "").strip()
        if over and not full_text:
            full_text = raw_title
        conds: list[dict] = []
        used_ids: set[str] = set()
        for idx, cond in enumerate(g.get("conditions") or []):
            if isinstance(cond, dict):
                text = str(cond.get("text") or cond.get("full_text") or cond.get("content") or "").strip()
                cid = str(cond.get("id") or cond.get("key") or f"c{idx + 1}").strip()[:16] or f"c{idx + 1}"
            else:
                text = str(cond or "").strip()
                cid = f"c{idx + 1}"
            if not text:
                continue
            base_cid = cid
            n = 2
            while cid in used_ids:
                cid = f"{base_cid}_{n}"
                n += 1
            used_ids.add(cid)
            conds.append({"id": cid, "text": text[:MAX_FULL_CHARS]})
        # 同一批里模型偶尔给两个大题起同名标题：合并为同一题干组（条件去重、保留更完整的题干），
        # 否则后续「大题标题 → 题干组」映射会互相覆盖，导致小题挂错题干或条件丢失。
        existing = next((x for x in stem_out if x["title"] == (g_title or "题干组")), None)
        if existing is not None:
            if len(full_text) > len(existing.get("full_text") or ""):
                existing["full_text"] = full_text[:MAX_FULL_CHARS]
            seen_texts = {c["text"] for c in existing.get("conditions") or []}
            for c in conds:
                if c["text"] not in seen_texts:
                    existing["conditions"].append({"id": f"c{len(existing['conditions']) + 1}", "text": c["text"]})
                    seen_texts.add(c["text"])
            continue
        stem_out.append({
            "title": g_title or "题干组",
            "full_text": full_text[:MAX_FULL_CHARS],
            "conditions": conds,
        })
    if not stem_out:
        parent0 = next((q["parent"] for q in out if q.get("parent")), "")
        base_title = parent0 or "题干组"
        g_title, _ = _short_title(base_title)
        full = shared or (out[0]["full_text"] if out else "")
        stem_out.append({"title": g_title or "题干组", "full_text": full[:MAX_FULL_CHARS], "conditions": []})
    # 小问 parent 对齐到某个题干组标题；没写 parent 时挂第一个题干组
    titles = [g["title"] for g in stem_out]
    for q in out:
        if q["parent"] not in titles:
            q["parent"] = titles[0]
    return {"shared_context": shared[:MAX_FULL_CHARS], "stem_groups": stem_out[:20], "questions": out[:40]}


def plan_questions(title: str, text: str, prompt: str = "", model: str | None = None,
                   learner_profile: dict | None = None, reasoning: str | None = None, trace=None) -> dict:
    """问题图第一步：分题分问（完整保留每个小问的题干 full_text，不截断；题集按整题分批）。"""
    from .prompts_question import QUESTION_PLAN_SYSTEM_PROMPT
    body = str(text or "").strip()
    if not body:
        return {"shared_context": "", "stem_groups": [], "questions": []}
    batches = [body]
    if len(body) > QUESTION_PLAN_MAX_CHARS:
        paras = [p.strip() for p in re.split(r"\n\s*\n", body) if p.strip()]
        batches = []
        buf = ""
        for p in paras:
            if buf and len(buf) + len(p) + 2 > QUESTION_PLAN_MAX_CHARS:
                batches.append(buf)
                buf = p
            else:
                buf = f"{buf}\n\n{p}" if buf else p
        if buf:
            batches.append(buf)
    shared_parts: list[str] = []
    stem_groups: list[dict] = []
    questions: list[dict] = []
    for bi, batch in enumerate(batches):
        user_content = (
            f"文档标题：{title}\n题面（第 {bi + 1}/{len(batches)} 批）：\n\n{batch}\n\n"
            f"{learner_brief(learner_profile, 'question')}\n\n"
            "请先按大题分题分问并只输出 JSON：stem_groups（每道大题：title、full_text 完整题干、"
            "conditions 题干条件数组 [{id,text}]，条件原样保留）、questions（每个小问：label、parent 填所属 "
            "stem_groups.title、short_title≤20字、full_text 完整题干不截断、answer_hint、depends_on）。"
        )
        extra = (prompt or "").strip()
        if extra:
            user_content += f"\n\n用户的额外要求：\n{extra[:2000]}"
        raw = llm.chat(
            [{"role": "system", "content": QUESTION_PLAN_SYSTEM_PROMPT}, {"role": "user", "content": user_content}],
            json_mode=True, temperature=0.1, model=model, kind="question_plan",
            expected_completion=1400, reasoning=reasoning,
        )
        if trace is not None:
            try:
                trace("question_plan", f"batch-{bi + 1}/{len(batches)}", raw)
            except Exception:
                pass
        try:
            data = llm.parse_json_object(raw)
        except ValueError as exc:
            raise llm.LLMError(f"分题分问结果无法解析为 JSON：{exc}") from exc
        if not isinstance(data, dict):
            data = {}
        if not data.get("questions") and not data.get("shared_context") and not data.get("stem_groups"):
            data["_fallback_text"] = batch
        plan = _sanitize_plan(data)
        if plan["shared_context"] and plan["shared_context"] not in shared_parts:
            shared_parts.append(plan["shared_context"])
        for g in plan.get("stem_groups") or []:
            # 多批出现同名大题时合并条件；不同名则追加
            hit = next((x for x in stem_groups if x["title"] == g["title"]), None)
            if hit is None:
                stem_groups.append(g)
            else:
                if not hit.get("full_text") and g.get("full_text"):
                    hit["full_text"] = g["full_text"]
                existing_texts = {c["text"] for c in hit.get("conditions") or []}
                for c in g.get("conditions") or []:
                    if c["text"] not in existing_texts:
                        hit["conditions"].append({"id": f"c{len(hit['conditions']) + 1}", "text": c["text"]})
        questions.extend(plan["questions"])
    seen: set[tuple] = set()
    uniq: list[dict] = []
    for q in questions:
        key = (q["label"], norm_key(q["full_text"][:120]))
        if key in seen:
            continue
        seen.add(key)
        uniq.append(q)
    if not stem_groups:
        g_title, _ = _short_title((uniq[0]["parent"] if uniq else "") or "题干组")
        stem_groups.append({"title": g_title or "题干组",
                            "full_text": (uniq[0]["full_text"] if uniq else "")[:MAX_FULL_CHARS],
                            "conditions": []})
    titles = [g["title"] for g in stem_groups]
    for q in uniq:
        if q.get("parent") not in titles:
            q["parent"] = titles[0]
    return {"shared_context": "\n\n".join(shared_parts)[:MAX_FULL_CHARS],
            "stem_groups": stem_groups[:20], "questions": uniq[:40]}


def solve_question(title: str, question: dict, shared_context: str = "", prior_answers: dict | None = None,
                   prompt: str = "", model: str | None = None, learner_profile: dict | None = None,
                   reasoning: str | None = None, trace=None, ref: str = "",
                   reserved_names: set[str] | None = None, stem_group: dict | None = None,
                   stem_conditions: list[dict] | None = None,
                   reserved_concepts: set[str] | None = None) -> dict:
    """问题图第二步：委派给 stem_solve 按新结构求解（保留旧实现为 _solve_question_legacy）。"""
    from .stem_solve import solve_question as _solve_new
    return _solve_new(
        title, question, shared_context=shared_context, prior_answers=prior_answers, prompt=prompt,
        model=model, learner_profile=learner_profile, reasoning=reasoning, trace=trace, ref=ref,
        reserved_names=reserved_names, stem_group=stem_group, stem_conditions=stem_conditions,
        reserved_concepts=reserved_concepts,
    )


def _solve_question_legacy(title: str, question: dict, shared_context: str = "", prior_answers: dict | None = None,
                   prompt: str = "", model: str | None = None, learner_profile: dict | None = None,
                   reasoning: str | None = None, trace=None, ref: str = "",
                   reserved_names: set[str] | None = None) -> dict:
    """问题图第二步：对单个小问求解并展开知识，返回标准 payload 片段（concepts/relations）。"""
    from .prompts_question import QUESTION_SOLVE_SYSTEM_PROMPT
    qtext = f"{shared_context}\n\n{question.get('full_text') or question.get('short_title')}".strip()
    numbered, sentences = ev.number_sentences(qtext)
    prior_lines = [f"- {label}：{ans}" for label, ans in (prior_answers or {}).items()]
    user_content = (
        f"文档标题：{title}\n公共题干与条件：\n{shared_context or '（无）'}\n\n"
        f"当前小问（{question.get('label') or '唯一小问'}）：{question.get('full_text') or question.get('short_title')}\n"
    )
    if prior_lines:
        user_content += "\n前面小问已得结论（用到时用 requires 指向其 answer 短标题）：\n" + "\n".join(prior_lines) + "\n"
    if question.get("answer_hint"):
        user_content += f"\n参考答案（供核对，以正确推导为准）：{question['answer_hint']}\n"
    user_content += (
        f"\n原文句子（含 [S#] 编号，evidence_ids 只能引用这些编号）：\n{numbered}\n\n"
        f"{learner_brief(learner_profile, 'question')}\n\n"
        "请只针对这一个小问求解并输出 JSON（question / answer / steps / concepts / relations）。"
        "短标题 ≤20 字，完整题干、完整答案、完整解答放 full_text，绝不截断。"
    )
    extra = (prompt or "").strip()
    if extra:
        user_content += f"\n\n用户的额外要求：\n{extra[:2000]}"
    raw = llm.chat(
        [{"role": "system", "content": QUESTION_SOLVE_SYSTEM_PROMPT}, {"role": "user", "content": user_content}],
        json_mode=True, temperature=0.1, model=model, kind="question_solve",
        expected_completion=1800, reasoning=reasoning,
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
    group_name = _clean_group((question.get("label") or "").strip() or str(question.get("short_title") or "")) or "题目"

    def node_from(obj, kind: str, fallback_name: str) -> dict:
        obj = obj if isinstance(obj, dict) else {}
        raw_title = str(obj.get("short_title") or obj.get("name") or obj.get("title") or fallback_name or "").strip()
        name, over = _short_title(raw_title or fallback_name)
        full = str(obj.get("full_text") or "").strip()
        if over and not full:
            full = raw_title
        return {
            "name": name or fallback_name[:MAX_NAME_CHARS],
            "definition": str(obj.get("definition") or "").strip()[:MAX_DEF_CHARS],
            "full_text": full[:MAX_FULL_CHARS],
            "group": group_name, "node_kind": kind,
            "mastery": "", "origin": obj.get("origin") or "inferred",
            "evidence": obj.get("evidence") or [], "evidence_ids": obj.get("evidence_ids") or [],
        }

    concepts_out: list[dict] = []
    q_node = node_from(data.get("question"), "question", question.get("short_title") or "题目")
    if not q_node["full_text"]:
        q_node["full_text"] = str(question.get("full_text") or "")[:MAX_FULL_CHARS]
    a_node = node_from(data.get("answer"), "answer", f"{q_node['name']}答案")
    concepts_out.append(q_node)
    concepts_out.append(a_node)
    step_nodes: list[dict] = []
    used = set(reserved_names or set())
    for i, st in enumerate(data.get("steps") or []):
        sn = node_from(st, "step", f"步骤{i + 1}")
        base_name = sn["name"]
        if norm_key(base_name) in used:
            suffix = f"·{question.get('label') or i + 1}"
            sn["name"] = (base_name[: MAX_NAME_CHARS - len(suffix)] + suffix)
        used.add(norm_key(sn["name"]))
        if reserved_names is not None:
            reserved_names.add(norm_key(sn["name"]))
        step_nodes.append(sn)
        concepts_out.append(sn)
    for item in data.get("concepts") or []:
        if not isinstance(item, dict):
            continue
        nm = str(item.get("name") or item.get("short_title") or "").strip()
        if not nm:
            continue
        short, over = _short_title(nm)
        full = str(item.get("full_text") or "").strip()
        if over and not full:
            full = nm
        concepts_out.append({
            "name": short, "definition": str(item.get("definition") or "").strip()[:MAX_DEF_CHARS],
            "full_text": full[:MAX_FULL_CHARS], "group": "", "node_kind": "concept",
            "mastery": "known" if item.get("boundary") in (True, 1, "1", "true", "True")
            or str(item.get("mastery") or "").lower() == "known" else "",
            "origin": item.get("origin") or "inferred",
            "evidence": item.get("evidence") or [], "evidence_ids": item.get("evidence_ids") or [],
        })
    relations_raw = [r for r in (data.get("relations") or []) if isinstance(r, dict)]
    for label, ans in (prior_answers or {}).items():
        aname, _ = _short_title(ans)
        for r in relations_raw:
            if norm_key(str(r.get("target") or "")) == norm_key(aname):
                if not any(norm_key(c["name"]) == norm_key(aname) for c in concepts_out):
                    concepts_out.append({"name": aname, "definition": "", "full_text": str(ans), "group": "",
                                         "node_kind": "answer", "mastery": "", "origin": "inferred", "evidence": []})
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

    for r in relations_raw:
        rtype = str(r.get("type") or "").strip().lower()
        if rtype not in RELATION_TYPES or rtype not in set(RELATION_TYPES_BY_GRAPH["question"]):
            continue
        add_rel(str(r.get("source") or ""), str(r.get("target") or ""), rtype,
                str(r.get("explanation") or "").strip()[:600], str(r.get("origin") or "inferred"),
                r.get("evidence") or [])
    add_rel(q_node["name"], a_node["name"], "has_answer", "问题与参考答案的对应", q_node["origin"])
    for sn in step_nodes:
        add_rel(q_node["name"], sn["name"], "has_step", "关键步骤", sn["origin"])
    for i in range(len(step_nodes) - 1):
        add_rel(step_nodes[i]["name"], step_nodes[i + 1]["name"], "step_next", "按解题顺序的下一步", step_nodes[i]["origin"])
    fragment = {"concepts": concepts_out, "relations": rels, "groups": [{"name": group_name, "summary": ""}]}
    return sanitize_chunk(fragment, title=title, graph_type="question", chunk_text=qtext, sentences=sentences)


def extract_question_document(title: str, text: str, prompt: str = "", model: str | None = None,
                              learner_profile: dict | None = None, reasoning: str | None = None,
                              trace=None) -> dict:
    """问题图新结构：分题分问（含题干组与题干条件）→ 逐问求解 → 合并 → 校验 → 质检 → 带定位修复。"""
    profile = normalize_learner_profile(learner_profile or {}, graph_type="question", strict=False)
    plan = plan_questions(title, text, prompt=prompt, model=model, learner_profile=profile,
                          reasoning=reasoning, trace=trace)
    questions = plan.get("questions") or []
    if not questions:
        raise llm.LLMError("未能从题目文本中拆出任何小问，请检查文档内容")
    raw_stems = plan.get("stem_groups") or []
    if not raw_stems:
        raw_stems = [{"title": "题干组", "full_text": plan.get("shared_context") or "", "conditions": []}]

    # 题干组与题干条件：先建共享基础片段（题干组、hidden 条件节点、related 关系）
    base_concepts: list[dict] = []
    base_rels: list[dict] = []
    reserved: set[str] = set()
    reserved_concepts: set[str] = set()
    processed: dict[str, dict] = {}
    for gi, g in enumerate(raw_stems):
        raw_title = str(g.get("title") or "题干组").strip()
        g_title, _ = _short_title(raw_title or "题干组")
        if norm_key(g_title) in reserved:
            g_title = (g_title[: max(1, MAX_NAME_CHARS - len(f"·{gi + 1}"))] + f"·{gi + 1}")
        reserved.add(norm_key(g_title))
        full = str(g.get("full_text") or "").strip()[:MAX_FULL_CHARS]
        base_concepts.append({
            "name": g_title, "definition": "题干组：承载整道大题的题干与条件", "full_text": full,
            "context": "", "group": "", "display": "normal", "node_kind": "stem_group",
            "mastery": "", "origin": "source", "evidence": [], "evidence_ids": [],
        })
        conds: list[dict] = []
        for ci, cond in enumerate(g.get("conditions") or []):
            text = str(cond.get("text") or "").strip()[:MAX_FULL_CHARS]
            if not text:
                continue
            c_raw = text.replace("\n", " ").strip()
            c_short, _ = _short_title(c_raw)
            cname = c_short or f"条件{ci + 1}"
            if norm_key(cname) in reserved:
                suffix = f"·{ci + 1}"
                cname = cname[: max(1, MAX_NAME_CHARS - len(suffix))] + suffix
                n = ci + 2
                while norm_key(cname) in reserved:
                    suffix = f"·{n}"
                    cname = cname[: max(1, MAX_NAME_CHARS - len(suffix))] + suffix
                    n += 1
            reserved.add(norm_key(cname))
            base_concepts.append({
                "name": cname, "definition": text[:MAX_DEF_CHARS], "full_text": text,
                "context": "", "group": "", "display": "hidden", "node_kind": "condition",
                "mastery": "", "origin": "source", "evidence": [], "evidence_ids": [],
            })
            base_rels.append({
                "source": g_title, "target": cname, "type": "related",
                "explanation": "题干条件", "origin": "ai", "evidence": [],
            })
            conds.append({"id": str(cond.get("id") or f"c{ci + 1}"), "text": text, "name": cname})
        processed[raw_title] = {"title": g_title, "full_text": full, "conditions": conds}
    first_stem = next(iter(processed.values()))
    fragments: list[dict] = [{"concepts": base_concepts, "relations": base_rels, "groups": []}]
    prior: dict[str, str] = {}
    for i, q in enumerate(questions):
        ref = q.get("label") or f"q{i + 1}"
        stem = processed.get(str(q.get("parent") or ""), first_stem)
        frag = solve_question(title, q, shared_context=plan.get("shared_context") or "",
                              prior_answers=prior, prompt=prompt, model=model,
                              learner_profile=profile, reasoning=reasoning, trace=trace,
                              ref=ref, reserved_names=reserved,
                              stem_group=stem, stem_conditions=stem.get("conditions") or [],
                              reserved_concepts=reserved_concepts)
        fragments.append(frag)
        label = q.get("label") or q.get("short_title") or ref
        ans_node = next((c for c in frag.get("concepts") or [] if c.get("node_kind") == "answer"), None)
        if ans_node:
            prior[label] = ans_node["name"]
        for c in frag.get("concepts") or []:
            reserved.add(norm_key(c["name"]))
            if c.get("node_kind") == "concept":
                reserved_concepts.add(norm_key(c["name"]))
    merged = merge_chunk_payloads(fragments, "question")
    q_nodes = [c for c in merged["concepts"] if c.get("node_kind") == "question"]
    sg_nodes = [c for c in merged["concepts"] if c.get("node_kind") == "stem_group"]
    merged["entry"] = sg_nodes[0]["name"] if sg_nodes else (q_nodes[0]["name"] if q_nodes else "")
    merged = validate_payload(merged, "question", profile)
    issues = quality_check(merged, "question")
    merged["quality_issues"] = issues
    if issues:
        repaired = repair_payload(merged, issues, title=title, prompt=prompt, model=model,
                                  graph_type="question", learner_profile=profile, reasoning=reasoning, trace=trace)
        if repaired.get("repair", {}).get("fixed"):
            merged = repaired
            remaining = quality_check(merged, "question")
            merged["quality_issues"] = remaining
            if remaining:
                merged["warnings"] = _dedupe(list(merged.get("warnings") or []) + [
                    f"自动修复后仍有 {len(remaining)} 个质检问题未解决，已保留在 quality_issues 中待审阅。"])
    return merged


def extract_document(title: str, text: str, prompt: str = "", model: str | None = None,
                     graph_type: str = "knowledge", learner_profile: dict | None = None,
                     reasoning: str | None = None, trace=None) -> dict:
    """同步抽取整篇文档（供脚本/测试/评测直接使用；服务层走 import_service 的检查点流程）。"""
    gtype = _gtype(graph_type)
    if gtype == "question":
        return extract_question_document(title, text, prompt=prompt, model=model,
                                         learner_profile=learner_profile, reasoning=reasoning, trace=trace)
    profile = normalize_learner_profile(learner_profile or {}, graph_type=gtype, strict=False)
    chunks = split_document(text)
    if not chunks:
        raise llm.LLMError("文档没有可抽取的文本内容")
    skeleton = None
    try:
        skeleton = extract_skeleton([(title, c) for c in chunks], prompt=prompt, model=model,
                                    graph_type=gtype, learner_profile=profile,
                                    reasoning=reasoning, trace=trace)
    except llm.BudgetExceeded:
        raise
    except Exception:
        skeleton = None
    payloads = [
        extract_chunk(title, chunk, i + 1, len(chunks), prompt=prompt, skeleton=skeleton, model=model,
                      graph_type=gtype, learner_profile=profile, reasoning=reasoning, trace=trace)
        for i, chunk in enumerate(chunks)
    ]
    merged = merge_chunk_payloads(payloads, gtype)
    merged["entry"] = skeleton_entry_in(merged, skeleton, gtype)
    try:
        merged = consolidate_payload(merged, title=title, prompt=prompt, model=model,
                                     graph_type=gtype, learner_profile=profile,
                                     reasoning=reasoning, trace=trace)
    except llm.BudgetExceeded:
        raise
    except Exception as exc:
        merged["warnings"] = _dedupe(list(merged.get("warnings") or []) + [f"全局整合未完成（{exc}），已保留分段抽取结果。"])
    merged = validate_payload(merged, gtype, profile)
    issues = quality_check(merged, gtype)
    merged["quality_issues"] = issues
    if issues:
        repaired = repair_payload(merged, issues, title=title, prompt=prompt, model=model,
                                  graph_type=gtype, learner_profile=profile, reasoning=reasoning, trace=trace)
        if repaired.get("repair", {}).get("fixed"):
            merged = repaired
            remaining = quality_check(merged, gtype)
            merged["quality_issues"] = remaining
            if remaining:
                merged["warnings"] = _dedupe(list(merged.get("warnings") or []) + [
                    f"自动修复后仍有 {len(remaining)} 个质检问题未解决，已保留在 quality_issues 中待审阅。"])
    if not merged["concepts"]:
        raise llm.LLMError("未能从文档中抽取到任何概念，请检查文档内容或模型配置后重试")
    return merged


def _dedupe(items: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result
