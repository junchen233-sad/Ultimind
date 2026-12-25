"""演示模式（ULTIMIND_MOCK=1）的离线替身：不访问网络，返回内置的示例数据。

只覆盖自带示例文档《认知负荷理论》；其他文档会提示配置真实 API Key。
真实环境不会导入本模块的路由逻辑，仅 llm.chat 在 mock 模式下调用。
"""

from __future__ import annotations

import json
import re

# 与 samples/认知负荷理论.txt 配套的抽取结果
MOCK_PROPOSAL: dict = {
    "concepts": [
        {
            "name": "认知负荷理论",
            "definition": "从人类认知架构的基本限制出发，解释学习材料为何有的容易掌握、有的令人不堪重负的理论。",
            "context": "全文的总框架，后续概念都在这一理论内部展开。",
        },
        {
            "name": "工作记忆",
            "definition": "在极短时间内同时加工少量新信息的认知系统，容量约为四到七个信息组块。",
            "context": "理论解释学习困难的起点——一切加工都要经过它的有限容量。",
        },
        {
            "name": "容量限制",
            "definition": "工作记忆只能在极短时间内同时处理少量新信息的固有限制。",
            "context": "三类认知负荷之所以会彼此冲突，根源就在于这一限制。",
        },
        {
            "name": "长时记忆",
            "definition": "容量几乎无限、保存个体已有知识结构的记忆系统。",
            "context": "与工作记忆的有限容量形成对照，是图式存储之处。",
        },
        {
            "name": "图式",
            "definition": "个体在长时记忆中建立的、经过组织的知识结构。",
            "context": "学习要构建的成品，也是自动化之后能被整体调用的单位。",
        },
        {
            "name": "自动化",
            "definition": "图式经充分练习后能作为一个整体被工作记忆直接调用的状态。",
            "context": "释放工作记忆容量的关键机制。",
        },
        {
            "name": "内在认知负荷",
            "definition": "由学习材料本身的复杂度与元素间交互程度决定的认知负荷。",
            "context": "与学习任务本身绑定，不能靠改进呈现方式随意消除。",
        },
        {
            "name": "外在认知负荷",
            "definition": "由不合理的教学设计（无关装饰、冗余说明、分散信息源）造成的认知负荷。",
            "context": "教学设计可以直接削减的那部分负荷，是全文的实践落点。",
        },
        {
            "name": "相关认知负荷",
            "definition": "学习者把认知资源用于构建图式的那部分负荷。",
            "context": "与外在认知负荷争夺同一份有限容量的“有效投入”。",
        },
        {
            "name": "元素交互性",
            "definition": "学习材料中需要同时处理、彼此关联的信息元素的程度。",
            "context": "决定内在认知负荷高低的核心材料属性。",
        },
        {
            "name": "教学设计",
            "definition": "对学习材料内容与呈现方式所作的安排。",
            "context": "既能制造外在负荷，也能通过优化呈现来降低它。",
        },
        {
            "name": "先备知识",
            "definition": "学习者已经具备的原有知识基础（已有图式）。",
            "context": "调节内在认知负荷高低的个体因素。",
        },
        {
            "name": "图式构建",
            "definition": "把进入工作记忆的新信息与已有图式建立联系、使图式不断完善的过程。",
            "context": "学习的核心动作，也是相关认知负荷的投向。",
        },
        {
            "name": "认知超载",
            "definition": "三种认知负荷的总和超过工作记忆容量时的状态，学习随之失效。",
            "context": "容量竞争失衡的结果，是理论对学习失败的解释。",
        },
    ],
    "relations": [
        {"source": "容量限制", "target": "工作记忆", "type": "part_of",
         "explanation": "容量限制是工作记忆的固有特征：它只能在极短时间内同时处理少量新信息。"},
        {"source": "工作记忆", "target": "长时记忆", "type": "opposes",
         "explanation": "工作记忆容量有限而短暂，长时记忆容量几乎无限，二者在容量与功能上形成鲜明对照。"},
        {"source": "图式", "target": "长时记忆", "type": "part_of",
         "explanation": "图式是个体保存在长时记忆中的知识结构。"},
        {"source": "图式构建", "target": "图式", "type": "related",
         "explanation": "图式构建就是新信息与已有图式建立联系、使图式不断完善的过程。"},
        {"source": "自动化", "target": "图式", "type": "related",
         "explanation": "图式经充分练习后达到自动化，能作为一个整体被工作记忆调用。"},
        {"source": "相关认知负荷", "target": "图式构建", "type": "related",
         "explanation": "相关认知负荷正是学习者投入于图式构建的那部分认知资源。"},
        {"source": "元素交互性", "target": "内在认知负荷", "type": "causal",
         "explanation": "学习材料中需要同时处理的元素及其交互越多，内在认知负荷就越高。"},
        {"source": "先备知识", "target": "内在认知负荷", "type": "causal",
         "explanation": "先备知识越不足，元素交互性带来的内在负荷越可能过高；随着图式建立，同样材料的内在负荷会相对下降。"},
        {"source": "教学设计", "target": "外在认知负荷", "type": "causal",
         "explanation": "不合理的教学设计——无关装饰、冗余说明、分散的信息源——直接制造了外在认知负荷。"},
        {"source": "内在认知负荷", "target": "认知超载", "type": "causal",
         "explanation": "内在认知负荷与另外两种负荷共同占用工作记忆容量，总和超过容量时便导致认知超载。"},
        {"source": "外在认知负荷", "target": "认知超载", "type": "causal",
         "explanation": "外在认知负荷挤占有限的工作记忆容量，推高总负荷，最终导致认知超载。"},
        {"source": "外在认知负荷", "target": "图式构建", "type": "causal",
         "explanation": "外在认知负荷占用工作记忆资源，挤压了用于图式构建的空间，从而妨碍图式构建。"},
        {"source": "外在认知负荷", "target": "相关认知负荷", "type": "opposes",
         "explanation": "二者争夺同一份有限的工作记忆容量：外在负荷越高，可用于相关认知负荷的资源越少。"},
        {"source": "认知超载", "target": "图式构建", "type": "causal",
         "explanation": "一旦认知超载，工作记忆没有余力再加工新信息，图式构建随之受阻。"},
        {"source": "认知负荷理论", "target": "教学设计", "type": "derives",
         "explanation": "由工作记忆容量有限与三类负荷的划分，可以推导出“减少外在负荷、管理内在负荷”的教学设计原则。"},
    ],
    "warnings": [],
}

# 骨架 / 分组（演示模式）：3 个主题分组 + 入口概念
MOCK_GROUPS: list[dict] = [
    {
        "name": "理论基础",
        "summary": "认知负荷理论的出发点：工作记忆容量有限，长时记忆与图式构成学习的终点。",
        "concepts": ["认知负荷理论", "工作记忆", "容量限制", "长时记忆", "图式", "自动化"],
    },
    {
        "name": "三类认知负荷",
        "summary": "内在、外在与相关认知负荷的划分，以及决定它们高低的因素。",
        "concepts": ["内在认知负荷", "外在认知负荷", "相关认知负荷", "元素交互性", "先备知识"],
    },
    {
        "name": "教学设计与图式构建",
        "summary": "把理论落到实践：通过教学设计降低外在负荷、促进图式构建，避免认知超载。",
        "concepts": ["教学设计", "图式构建", "认知超载"],
    },
]
MOCK_ENTRY = "认知负荷理论"
_GROUP_OF = {name: g["name"] for g in MOCK_GROUPS for name in g["concepts"]}
for _concept in MOCK_PROPOSAL["concepts"]:
    _concept["group"] = _GROUP_OF.get(_concept["name"], "")
MOCK_PROPOSAL["groups"] = [{"name": g["name"], "summary": g["summary"]} for g in MOCK_GROUPS]
MOCK_PROPOSAL["entry"] = MOCK_ENTRY


def chat(messages: list[dict[str, str]], kind: str | None = None) -> str:
    """按任务类型（kind）或提示词特征分派到离线模板。"""
    system = "\n".join(m["content"] for m in messages if m["role"] == "system")
    user = "\n".join(m["content"] for m in messages if m["role"] == "user")

    if kind:
        return _dispatch_kind(kind, system, user)

    if "脑图骨架规划" in system:
        return _skeleton(user)
    if "脑图整合审校" in system:
        return _consolidate(user)
    if "概念知识图谱抽取" in system:
        return _extract(user)
    if "脑图合并助手" in system:
        return '{"pairs": []}'
    # 思维链：通用提示含「请展开这条关系的思维链」，新问题图三类专属提示改为各自的重点问法，
    # 统一以输出结构里的 gist / caveat 字段识别。
    if "请展开这条关系的思维链" in user or ('"gist"' in user and '"caveat"' in user and '"steps"' in user):
        return _thought_chain(user)
    if "请解释从前提一步步推导出" in user:
        return _causal_analysis(user)
    raise RuntimeError("演示模式下没有对应的离线模板")


def _dispatch_kind(kind: str, system: str, user: str) -> str:
    if kind == "classify":
        return _classify(user)
    if kind.startswith("skeleton:"):
        gtype = kind.split(":", 1)[1]
        if gtype == "course":
            return _skeleton_course(user)
        if gtype == "question":
            return _skeleton_question(user)
        return _skeleton(user)
    if kind.startswith("chunk:"):
        gtype = kind.split(":", 1)[1]
        if gtype == "course":
            return _chunk_course(user)
        if gtype == "question":
            return _chunk_question(user)
        return _extract(user)
    if kind.startswith("consolidate:"):
        gtype = kind.split(":", 1)[1]
        if gtype == "course":
            return _consolidate_course(user)
        if gtype == "question":
            return _consolidate_question(user)
        return _consolidate(user)
    if kind == "question_plan":
        return _plan_question(user)
    if kind == "question_solve":
        return _solve_question(user)
    if kind == "ai_ask":
        return _ai_ask(user)
    if kind == "ai_explore":
        return _ai_explore(user)
    if kind == "ai_edit":
        return _ai_edit(user)
    if kind == "image_ocr":
        return _image_ocr()
    if kind.startswith("repair:"):
        return json.dumps({"concepts": []}, ensure_ascii=False)
    if kind.startswith("local_regen:"):
        return _local_regen(kind.split(":", 1)[1], user)
    raise RuntimeError("演示模式下没有对应的离线模板")


def _extract(user: str) -> str:
    if "认知负荷" not in user:
        raise RuntimeError(
            "演示模式（ULTIMIND_MOCK=1）只内置了示例文档《认知负荷理论》的抽取结果；"
            "导入其他资料前请在 ultimind/.env 中关闭 ULTIMIND_MOCK 并填写 API Key"
        )
    return json.dumps(MOCK_PROPOSAL, ensure_ascii=False)


def _skeleton(user: str) -> str:
    _extract(user)  # 复用演示模式的资料范围检查
    return json.dumps({"entry": MOCK_ENTRY, "groups": MOCK_GROUPS, "relations": []}, ensure_ascii=False)


def _consolidate(user: str) -> str:
    _extract(user)
    existing: set[str] = set()
    section = ""
    for raw_line in user.splitlines():
        line = raw_line.strip()
        if line.startswith("现有概念"):
            section = "concepts"
            continue
        if line.startswith("现有关系"):
            section = "relations"
            continue
        if section == "concepts" and line.startswith("- "):
            name, _, _ = line[2:].partition("：")
            name = re.sub(r"^\[c\d+\]\s*", "", name.strip())
            if name:
                existing.add(name)
    groups = []
    for g in MOCK_GROUPS:
        names = [n for n in g["concepts"] if n in existing]
        if names:
            groups.append({"name": g["name"], "summary": g["summary"], "concepts": names})
    entry = MOCK_ENTRY if MOCK_ENTRY in existing else next(iter(sorted(existing)), "")
    return json.dumps({
        "entry": entry,
        "groups": groups,
        "merges": [],
        "relations_add": [],
        "relations_remove": [],
    }, ensure_ascii=False)


def _line_field(text: str, prefix: str) -> str:
    for line in text.splitlines():
        line = line.strip()
        if line.startswith(prefix):
            return line[len(prefix):].strip()
    return ""


def _thought_chain(user: str) -> str:
    match = re.search(r"关系：(.+?) —\[(.+?)\]→ (.+)", user)
    if not match:
        raise RuntimeError("演示模式：无法解析思维链请求")
    a, label, b = match.group(1).strip(), match.group(2).strip(), match.group(3).strip()
    def_a = _line_field(user, f"{a} 的解释：").replace("（暂无）", "")
    ctx_a = _line_field(user, f"{a} 的语境：").replace("（暂无）", "")
    def_b = _line_field(user, f"{b} 的解释：").replace("（暂无）", "")
    ctx_b = _line_field(user, f"{b} 的语境：").replace("（暂无）", "")
    explanation = _line_field(user, "抽取时记录的关联说明：").replace("（暂无）", "")

    chain = {
        "gist": f"「{a}」与「{b}」之间是一条{label}关系：{explanation or '二者在文本中有实质联系'}",
        "steps": [
            {
                "title": "两端各是什么",
                "body": f"「{a}」：{def_a or '（暂无解释）'} 「{b}」：{def_b or '（暂无解释）'}",
            },
            {
                "title": "关系如何成立",
                "body": explanation or f"文本把「{a}」作为起点、「{b}」作为落点，二者在{label}意义上相互牵引。",
            },
            {
                "title": "放回语境",
                "body": " ".join(part for part in (ctx_a, ctx_b) if part) or "二者在文本中没有更具体的语境说明。",
            },
        ],
        "caveat": "（演示模式占位文本）这条关系由模型从文本中抽取，建议对照原文确认它在具体语境下的适用边界。",
    }
    return json.dumps(chain, ensure_ascii=False)


def _causal_analysis(user: str) -> str:
    target_match = re.search(r"推导出「(.+?)」", user)
    if not target_match:
        raise RuntimeError("演示模式：无法解析因果推导请求")
    target = target_match.group(1).strip()

    concepts: dict[str, str] = {}
    edges: list[tuple[str, str, str]] = []
    section = ""
    for raw_line in user.splitlines():
        line = raw_line.strip()
        if line.startswith("因果路径上的概念"):
            section = "concepts"
            continue
        if line.startswith("因果路径上的因果关系"):
            section = "edges"
            continue
        if not line.startswith("- "):
            continue
        item = line[2:].strip()
        if section == "concepts":
            name, _, definition = item.partition("：")
            concepts[name.strip()] = definition.strip().replace("（暂无解释）", "")
        elif section == "edges":
            m = re.match(r"(.+?) → (.+?)：(.*)$", item)
            if m:
                edges.append((m.group(1).strip(), m.group(2).strip(), m.group(3).strip().replace("（暂无说明）", "")))

    path_edges = _longest_path(edges, target)
    if not path_edges:
        path_edges = edges
    nodes_on_path = [path_edges[0][0]] + [edge[1] for edge in path_edges] if path_edges else [target]

    steps = []
    for src, dst, explanation in path_edges:
        steps.append(
            {
                "title": f"{src} → {dst}",
                "body": explanation or f"「{src}」作用于「{dst}」，把前一步的状态传导到下一步。",
            }
        )
    if len(steps) < 3 and len(nodes_on_path) >= 2:
        steps.append(
            {
                "title": "合起来看",
                "body": "把上面几环放在一起，就能看到前提如何一环扣一环地传导，最终把结果推到「" + target + "」。",
            }
        )

    analysis = {
        "conclusion": f"「{target}」并非凭空出现，而是沿着「{' → '.join(nodes_on_path)}」这条因果链被一步步推出来的。",
        "steps": steps,
        "takeaway": f"记住主线：{nodes_on_path[0]} 的变化会沿链条一路传导，最终影响「{target}」。",
    }
    return json.dumps(analysis, ensure_ascii=False)


def _longest_path(edges: list[tuple[str, str, str]], target: str) -> list[tuple[str, str, str]]:
    """在因果子图里挑出通往 target 的最长路径（演示模式用它演示“一步步推导”）。"""
    incoming: dict[str, list[tuple[str, str, str]]] = {}
    for edge in edges:
        incoming.setdefault(edge[1], []).append(edge)

    best: list[tuple[str, str, str]] = []

    def walk(node: str, trail: list[tuple[str, str, str]], seen: frozenset[str]) -> None:
        nonlocal best
        if len(trail) > len(best):
            best = list(trail)
        for edge in incoming.get(node, []):
            if edge[0] in seen:
                continue
            walk(edge[0], [edge] + trail, seen | {edge[0]})

    walk(target, [], frozenset({target}))
    return best


# ---------------------------------------------------------------- v0.6 三类图 / 分类 模板

def _parse_known(user: str) -> str:
    m = re.search(r"- 已有知识：(.+)", user)
    if not m:
        return ""
    val = m.group(1).strip()
    return "" if val.startswith("（") else val


def _question_depth(user: str) -> int:
    """按学习者已有知识粗略决定问题图展开深度：3 深（小学边界）/ 2 中（高中边界）/ 1 浅（大学/微积分）。"""
    known = _parse_known(user)
    if any(w in known for w in ("小学", "只掌握", "只学过", "没学", "没接触", "零基础", "刚开始")):
        return 3
    if any(w in known for w in ("大学", "微积分", "已学微积分", "高等数学")):
        return 1
    return 2


def _classify(user: str) -> str:
    from . import classify_service  # 延迟导入，避免循环依赖

    title_m = re.search(r"资料标题：(.+)", user)
    title = title_m.group(1).strip() if title_m else ""
    excerpt_m = re.search(r"正文摘录：\n(.*?)\n\n请判断资料类型", user, re.S)
    text = excerpt_m.group(1).strip() if excerpt_m else user
    res = classify_service.rule_classify(title, text)
    return json.dumps({
        "graph_type": res["graph_type"], "confidence": res["confidence"],
        "evidence": res["evidence"], "mixed": res["mixed"],
        "alternatives": res["alternatives"], "reason": res["reason"],
    }, ensure_ascii=False)


# ---- 课程示例：《一次函数》

_COURSE_TRUNK = ["变量与函数", "一次函数的概念", "一次函数的图象", "一次函数的性质", "待定系数法", "一次函数的应用"]
_COURSE_DEFS = {
    "变量与函数": "在一个变化过程中有两个变量，给定其中一个就能确定另一个，二者构成函数关系。",
    "一次函数的概念": "形如 y = kx + b（k ≠ 0）的函数，其中 k、b 为常数。",
    "一次函数的图象": "一次函数的图象是一条直线，由 k 与 b 共同决定位置与倾斜程度。",
    "一次函数的性质": "k > 0 时 y 随 x 增大而增大，k < 0 时 y 随 x 增大而减小。",
    "待定系数法": "把已知条件代入解析式，列方程求出 k、b 的方法。",
    "一次函数的应用": "用一次函数模型描述和解决实际问题（如行程、费用、方案选择）。",
    "平面直角坐标系": "用有序数对表示平面内点位置的坐标系，是画函数图象的工具。",
    "有序数对": "按顺序排列的两个数，用来确定平面内一个点的位置。",
    "一元一次方程": "只含一个未知数且未知数次数为 1 的方程，是求函数解析式的基础。",
    "斜率 k 的几何意义": "k 决定直线的倾斜方向与陡峭程度：|k| 越大直线越陡。",
    "截距 b 的意义": "b 是直线与 y 轴交点的纵坐标，决定直线上下平移的位置。",
    "正比例函数": "形如 y = kx（k ≠ 0）的特殊一次函数，图象过原点。",
}
_COURSE_BRANCHES = {
    "weak": [
        {"name": "平面直角坐标系", "attach_to": "一次函数的图象", "relation": "requires"},
        {"name": "有序数对", "attach_to": "平面直角坐标系", "relation": "requires"},
        {"name": "一元一次方程", "attach_to": "待定系数法", "relation": "requires"},
        {"name": "斜率 k 的几何意义", "attach_to": "一次函数的性质", "relation": "part_of"},
        {"name": "截距 b 的意义", "attach_to": "一次函数的图象", "relation": "part_of"},
        {"name": "正比例函数", "attach_to": "一次函数的概念", "relation": "is_a"},
    ],
    "normal": [
        {"name": "平面直角坐标系", "attach_to": "一次函数的图象", "relation": "requires"},
        {"name": "一元一次方程", "attach_to": "待定系数法", "relation": "requires"},
        {"name": "斜率 k 的几何意义", "attach_to": "一次函数的性质", "relation": "part_of"},
        {"name": "正比例函数", "attach_to": "一次函数的概念", "relation": "is_a"},
    ],
    "strong": [
        {"name": "斜率 k 的几何意义", "attach_to": "一次函数的性质", "relation": "part_of"},
        {"name": "正比例函数", "attach_to": "一次函数的概念", "relation": "is_a"},
    ],
}
_COURSE_GROUPS = [
    ("函数与变量", "从变量与函数出发，建立一次函数与正比例函数的概念。",
     ["变量与函数", "一次函数的概念", "正比例函数"]),
    ("图象与性质", "借助平面直角坐标系研究一次函数的图象、性质与 k、b 的几何意义。",
     ["一次函数的图象", "一次函数的性质", "斜率 k 的几何意义", "截距 b 的意义", "平面直角坐标系", "有序数对"]),
    ("求解与应用", "用待定系数法求解析式，并用一次函数模型解决实际问题。",
     ["待定系数法", "一次函数的应用", "一元一次方程"]),
]


def _course_branch_level(user: str) -> str:
    known = _parse_known(user)
    if not known:
        return "normal"
    if any(w in known for w in ("只学过", "没接触", "没学", "小学", "零基础", "只会", "不熟悉")):
        return "weak"
    if any(w in known for w in ("熟练", "已学完", "已掌握", "精通", "很熟")):
        return "strong"
    return "normal"


def _course_graph(user: str) -> dict:
    level = _course_branch_level(user)
    branches = _COURSE_BRANCHES[level]
    names = list(_COURSE_TRUNK) + [b["name"] for b in branches]
    group_of = {n: g[0] for g in _COURSE_GROUPS for n in g[2]}
    concepts = []
    for n in _COURSE_TRUNK:
        concepts.append({"name": n, "definition": _COURSE_DEFS.get(n, ""), "context": "学习主干",
                         "group": group_of.get(n, ""), "role": "trunk", "origin": "ai", "evidence": []})
    for b in branches:
        concepts.append({"name": b["name"], "definition": _COURSE_DEFS.get(b["name"], ""), "context": "服务主干的侧枝",
                         "group": group_of.get(b["name"], ""), "role": "branch", "origin": "ai", "evidence": []})
    relations = []
    for i in range(len(_COURSE_TRUNK) - 1):
        relations.append({"source": _COURSE_TRUNK[i], "target": _COURSE_TRUNK[i + 1], "type": "precedes",
                          "explanation": "学习主干：先学后学", "origin": "ai", "evidence": []})
    for b in branches:
        rel = b["relation"]
        if rel == "requires":
            src, tgt = b["attach_to"], b["name"]
        else:
            src, tgt = b["name"], b["attach_to"]
        relations.append({"source": src, "target": tgt, "type": rel,
                          "explanation": f"{b['name']} 为理解 {b['attach_to']} 提供支撑", "origin": "ai", "evidence": []})
    groups = []
    present = set(names)
    for gname, summary, members in _COURSE_GROUPS:
        kept = [m for m in members if m in present]
        if kept:
            groups.append({"name": gname, "summary": summary, "concepts": kept})
    return {"entry": _COURSE_TRUNK[0], "trunk": list(_COURSE_TRUNK), "branches": branches,
            "groups": groups, "relations": relations, "concepts": concepts}


def _skeleton_course(user: str) -> str:
    if "一次函数" not in user:
        raise RuntimeError("演示模式（ULTIMIND_MOCK=1）只内置了课程示例《一次函数》的抽取结果；"
                           "导入其他课程资料前请关闭 ULTIMIND_MOCK 并填写 API Key")
    g = _course_graph(user)
    return json.dumps({"entry": g["entry"], "trunk": g["trunk"], "branches": g["branches"],
                       "groups": g["groups"], "relations": []}, ensure_ascii=False)


def _chunk_course(user: str) -> str:
    if "一次函数" not in user:
        raise RuntimeError("演示模式（ULTIMIND_MOCK=1）只内置了课程示例《一次函数》的抽取结果；"
                           "导入其他课程资料前请关闭 ULTIMIND_MOCK 并填写 API Key")
    g = _course_graph(user)
    return json.dumps({"concepts": g["concepts"], "relations": g["relations"]}, ensure_ascii=False)


def _consolidate_course(user: str) -> str:
    if "一次函数" not in user:
        raise RuntimeError("演示模式（ULTIMIND_MOCK=1）只内置了课程示例《一次函数》的抽取结果")
    g = _course_graph(user)
    return json.dumps({"entry": g["entry"], "trunk": g["trunk"], "groups": g["groups"],
                       "merges": [], "relations_add": [], "relations_remove": [],
                       "drop_branches": []}, ensure_ascii=False)


# ---- 问题示例：求 lim(x→0) sin x / x

_SIN_Q = "求 lim(x→0) sin x / x"
_SIN_STEPS = ["识别 0/0 未定式", "单位圆面积构造夹逼", "应用夹逼定理", "取极限得 1"]
_SIN_DEFS = {
    "极限": "描述函数值在自变量趋近某一点时的变化趋势。",
    "0/0 未定式": "分子分母同时趋于 0 的极限形式，不能直接代入，需要另行变形或证明。",
    "弧度制": "用弧长与半径之比度量角大小的制度，是 sin x 与 x 可以直接比较的前提。",
    "三角函数": "以角为自变量、以单位圆上的坐标或比值为函数值的函数。",
    "夹逼定理": "若两个函数的极限相同，则夹在它们之间的函数极限也等于该值。",
    "单位圆面积": "半径为 1 的圆的面积，用于构造 sin x、x、tan x 之间的面积夹逼。",
    "不等式": "用不等号表示大小关系的式子，是夹逼定理成立的基础。",
    "函数与变量": "函数是两个变量之间的对应关系，极限建立在函数概念之上。",
    "圆与扇形面积": "圆的面积 πr² 与扇形面积公式，是单位圆面积计算的依据。",
    "实数大小比较": "比较实数大小的方法，是理解不等式与夹逼的基础。",
    "变量与对应关系": "变量之间按某种规则一一对应的关系。",
    "面积公式": "常见平面图形面积的计算公式。",
}


def _sin_graph(depth: int) -> dict:
    """按学习者边界生成不同展开深度的问题图（depth=1 浅 / 2 中 / 3 深）。"""
    nodes = [
        {"name": _SIN_Q, "kind": "question", "definition": "题目：求极限 lim(x→0) sin x / x 并说明为什么等于 1。", "boundary": False},
        {"name": "1", "kind": "answer", "definition": "参考答案：极限值为 1。", "boundary": False},
    ]
    for i, s in enumerate(_SIN_STEPS):
        nodes.append({"name": s, "kind": "step", "definition": f"关键步骤 {i + 1}：{s}", "boundary": False})

    if depth <= 1:
        concepts = [("极限", True), ("夹逼定理", True), ("单位圆面积", True)]
        requires = []
        step_uses = [("识别 0/0 未定式", "极限"), ("单位圆面积构造夹逼", "单位圆面积"),
                     ("应用夹逼定理", "夹逼定理"), ("取极限得 1", "极限")]
    elif depth == 2:
        concepts = [("极限", False), ("0/0 未定式", False), ("弧度制", False), ("三角函数", False),
                    ("夹逼定理", False), ("不等式", True), ("单位圆面积", False), ("函数与变量", True)]
        requires = [("极限", "函数与变量"), ("夹逼定理", "不等式"),
                    ("三角函数", "单位圆面积"), ("弧度制", "单位圆面积")]
        step_uses = [("识别 0/0 未定式", "0/0 未定式"), ("识别 0/0 未定式", "弧度制"),
                     ("单位圆面积构造夹逼", "单位圆面积"), ("单位圆面积构造夹逼", "三角函数"),
                     ("应用夹逼定理", "夹逼定理"), ("取极限得 1", "极限")]
    else:
        concepts = [("极限", False), ("0/0 未定式", False), ("弧度制", False), ("三角函数", False),
                    ("夹逼定理", False), ("单位圆面积", False),
                    ("不等式", False), ("函数与变量", False), ("圆与扇形面积", False),
                    ("实数大小比较", True), ("变量与对应关系", True), ("面积公式", True)]
        # requires 方向：需要者 → 直接前置知识（单位圆面积被三角函数与弧度制共享）
        requires = [("极限", "函数与变量"), ("夹逼定理", "不等式"),
                    ("三角函数", "单位圆面积"), ("弧度制", "单位圆面积"),
                    ("不等式", "实数大小比较"), ("函数与变量", "变量与对应关系"),
                    ("单位圆面积", "圆与扇形面积"), ("圆与扇形面积", "面积公式")]
        step_uses = [("识别 0/0 未定式", "0/0 未定式"), ("识别 0/0 未定式", "弧度制"),
                     ("单位圆面积构造夹逼", "单位圆面积"), ("单位圆面积构造夹逼", "三角函数"),
                     ("应用夹逼定理", "夹逼定理"), ("取极限得 1", "极限")]

    for name, boundary in concepts:
        nodes.append({"name": name, "kind": "concept", "definition": _SIN_DEFS.get(name, ""), "boundary": boundary})

    relations = [{"source": _SIN_Q, "target": "1", "type": "has_answer", "explanation": "题目与参考答案", "origin": "ai", "evidence": []}]
    for s in _SIN_STEPS:
        relations.append({"source": _SIN_Q, "target": s, "type": "has_step", "explanation": "关键步骤", "origin": "ai", "evidence": []})
    for i in range(len(_SIN_STEPS) - 1):
        relations.append({"source": _SIN_STEPS[i], "target": _SIN_STEPS[i + 1], "type": "step_next",
                          "explanation": "按解题顺序的下一步", "origin": "ai", "evidence": []})
    for s, c in step_uses:
        relations.append({"source": s, "target": c, "type": "step_uses", "explanation": "该步骤用到的知识", "origin": "ai", "evidence": []})
    for a, b in requires:
        relations.append({"source": a, "target": b, "type": "requires", "explanation": f"{a} 需要 {b}", "origin": "ai", "evidence": []})

    out_concepts = []
    for n in nodes:
        out_concepts.append({
            "name": n["name"], "definition": n["definition"], "context": "",
            "group": "", "node_kind": n["kind"], "boundary": n["boundary"],
            "origin": "ai", "evidence": [],
        })
    return {"question": _SIN_Q, "answer": "1", "steps": _SIN_STEPS, "concepts": out_concepts,
            "relations": relations}


def _generic_question_graph(title: str, depth: int) -> dict:
    q = title.strip()[:60] or "题目"
    steps = ["理解题意", "分析条件", "推导求解", "检验结论"]
    nodes = [
        {"name": q, "kind": "question", "definition": title or "题目", "boundary": False},
        {"name": "参考答案", "kind": "answer", "definition": "题目的参考答案要点。", "boundary": False},
    ]
    for s in steps:
        nodes.append({"name": s, "kind": "step", "definition": f"关键步骤：{s}", "boundary": False})
    concepts = [("核心概念", depth <= 1), ("关键条件", depth <= 1), ("基础工具", depth <= 1)]
    requires = []
    if depth >= 2:
        concepts += [("前置知识一", depth == 2), ("前置知识二", depth == 2), ("前置知识三", depth == 2)]
        requires = [("核心概念", "前置知识一"), ("关键条件", "前置知识二"), ("基础工具", "前置知识三")]
    for name, boundary in concepts:
        nodes.append({"name": name, "kind": "concept", "definition": f"{name} 的定义与作用。", "boundary": boundary})
    relations = [{"source": q, "target": "参考答案", "type": "has_answer", "explanation": "题目与参考答案", "origin": "ai", "evidence": []}]
    for s in steps:
        relations.append({"source": q, "target": s, "type": "has_step", "explanation": "关键步骤", "origin": "ai", "evidence": []})
    for i in range(len(steps) - 1):
        relations.append({"source": steps[i], "target": steps[i + 1], "type": "step_next",
                          "explanation": "按解题顺序的下一步", "origin": "ai", "evidence": []})
    uses = [("理解题意", "核心概念"), ("分析条件", "关键条件"), ("推导求解", "基础工具"), ("检验结论", "核心概念")]
    for s, c in uses:
        relations.append({"source": s, "target": c, "type": "step_uses", "explanation": "该步骤用到的知识", "origin": "ai", "evidence": []})
    for a, b in requires:
        relations.append({"source": a, "target": b, "type": "requires", "explanation": f"{a} 需要 {b}", "origin": "ai", "evidence": []})
    out_concepts = [{"name": n["name"], "definition": n["definition"], "context": "", "group": "",
                     "node_kind": n["kind"], "boundary": n["boundary"], "origin": "ai", "evidence": []} for n in nodes]
    return {"question": q, "answer": "参考答案", "steps": steps, "concepts": out_concepts, "relations": relations}


def _question_graph(user: str) -> dict:
    depth = _question_depth(user)
    title_m = re.search(r"文档标题：(.+)", user)
    title = title_m.group(1).strip() if title_m else ""
    is_sin = any(w in user for w in ("sin", "lim", "极限", "夹逼"))
    if is_sin:
        return _sin_graph(depth)
    return _generic_question_graph(title, depth)


def _skeleton_question(user: str) -> str:
    g = _question_graph(user)
    steps = [c["name"] for c in g["concepts"] if c["node_kind"] == "step"]
    concepts = [c["name"] for c in g["concepts"] if c["node_kind"] == "concept" and not c["boundary"]]
    boundary = [c["name"] for c in g["concepts"] if c["node_kind"] == "concept" and c["boundary"]]
    return json.dumps({"question": g["question"], "answer": g["answer"], "steps": steps,
                       "concepts": concepts, "boundary": boundary}, ensure_ascii=False)


def _chunk_question(user: str) -> str:
    g = _question_graph(user)
    return json.dumps({"concepts": g["concepts"], "relations": g["relations"]}, ensure_ascii=False)


def _consolidate_question(user: str) -> str:
    _question_graph(user)
    return json.dumps({"merges": [], "relations_add": [], "relations_remove": [],
                       "remove_unrelated": [], "boundary": []}, ensure_ascii=False)


def _plan_question(user: str) -> str:
    title_m = re.search(r"文档标题：(.+)", user)
    title = title_m.group(1).strip() if title_m else ""
    is_sin = any(w in user for w in ("sin", "lim", "极限", "夹逼"))
    if is_sin:
        gtitle = "求极限 sin x/x"
        full = "求极限 lim(x→0) sin x / x 并说明为什么等于 1"
        return json.dumps({
            "stem_groups": [{
                "title": gtitle, "full_text": full,
                "conditions": [
                    {"id": "c1", "text": "x→0"},
                    {"id": "c2", "text": "x 用弧度制度量"},
                ],
            }],
            "questions": [{"label": "", "parent": gtitle, "short_title": gtitle,
                           "full_text": full, "answer_hint": "1", "depends_on": []}],
        }, ensure_ascii=False)
    body = title or "题目"
    gtitle = body[:20]
    return json.dumps({
        "stem_groups": [{
            "title": gtitle, "full_text": body,
            "conditions": [
                {"id": "c1", "text": "题目给出的已知条件"},
                {"id": "c2", "text": "题目要求求解或证明的目标"},
            ],
        }],
        "questions": [{"label": "", "parent": gtitle, "short_title": body[:20],
                       "full_text": body, "answer_hint": "", "depends_on": []}],
    }, ensure_ascii=False)


def _solve_question(user: str) -> str:
    depth = _question_depth(user)
    is_sin = any(w in user for w in ("sin", "lim", "极限", "夹逼"))
    if is_sin:
        g = _sin_graph(depth)
        q_short = "求极限 sin x/x"
        a_short = "极限为 1"
        q_full = "求 lim(x→0) sin x / x 并说明为什么等于 1"
        a_full = "极限值为 1。"
        main_specs = [
            ("识别 0/0 未定式", ["c1"], []),
            ("应用夹逼不等式", [], ["d1"]),
            ("取极限得 1", ["c1"], []),
        ]
        derive_specs = [
            ("单位圆推导夹逼不等式", "d1", ["c1", "c2"]),
        ]
        derived = [{
            "key": "d1", "short_title": "几何夹逼不等式",
            "full_text": "在单位圆中由面积关系得到 sin x < x < tan x（x∈(0,π/2)），从而推出 sin x / x 夹在 cos x 与 1 之间。",
            "definition": "由单位圆面积关系推出的夹逼不等式，是重要极限的几何证明依据。",
            "derived_from": ["c1", "c2"], "origin": "inferred", "evidence_ids": [],
        }]
        step_rename = {
            "识别 0/0 未定式": "识别 0/0 未定式",
            "单位圆面积构造夹逼": "单位圆推导夹逼不等式",
            "应用夹逼定理": "应用夹逼不等式",
            "取极限得 1": "取极限得 1",
        }
        derived_step_name = "单位圆推导夹逼不等式"
    else:
        title_m = re.search(r"文档标题：(.+)", user)
        title = title_m.group(1).strip() if title_m else "题目"
        g = _generic_question_graph(title, depth)
        q_short = (title or "题目")[:20]
        a_short = "参考答案"
        q_full = title or "题目"
        a_full = "题目的参考答案要点。"
        main_specs = [
            ("理解题意", ["c1"], []),
            ("分析条件", ["c1", "c2"], []),
            ("推导求解", ["c2"], []),
            ("检验结论", [], []),
        ]
        derive_specs = []
        derived = []
        step_rename = {}
        derived_step_name = ""

    step_defs = {c["name"]: c for c in g["concepts"] if c["node_kind"] == "step"}
    steps = []
    for name, conds, derived_keys in main_specs:
        base = step_defs.get(name, {})
        steps.append({
            "short_title": name, "full_text": base.get("definition", name),
            "definition": base.get("definition", f"主步骤：{name}"),
            "kind": "main", "uses_conditions": conds, "uses_derived": derived_keys,
            "origin": "inferred", "evidence_ids": [],
        })
    for name, cond_key, conds in derive_specs:
        steps.append({
            "short_title": name, "full_text": f"推导步骤：由题干条件推出派生条件。",
            "definition": "推导步骤：只使用题干条件，得到派生条件，不放进主步骤链。",
            "kind": "derive", "condition": cond_key, "uses_conditions": conds,
            "uses_derived": [], "origin": "inferred", "evidence_ids": [],
        })
    concepts = []
    for c in g["concepts"]:
        if c["node_kind"] == "concept":
            concepts.append({"name": c["name"], "definition": c.get("definition", ""), "full_text": "",
                             "boundary": bool(c.get("boundary")), "origin": "inferred", "evidence_ids": []})
    relations = []
    for r in g["relations"]:
        rtype = r["type"]
        if rtype in ("has_answer", "has_step", "step_next", "contains_question"):
            continue
        src = step_rename.get(r["source"], r["source"])
        tgt = step_rename.get(r["target"], r["target"])
        if rtype == "step_uses" and derived_step_name and r["source"] == "单位圆面积构造夹逼":
            src = derived_step_name
        relations.append({
            "source": src, "target": tgt, "type": rtype,
            "explanation": r.get("explanation", ""), "origin": "inferred", "evidence_ids": [],
        })
    return json.dumps({
        "question": {"short_title": q_short, "full_text": q_full, "definition": "题目：" + q_full,
                     "origin": "inferred", "evidence_ids": []},
        "answer": {"short_title": a_short, "full_text": a_full, "definition": a_full,
                   "origin": "inferred", "evidence_ids": []},
        "steps": steps, "derived_conditions": derived, "concepts": concepts, "relations": relations,
    }, ensure_ascii=False)


# ---- 图片 OCR（演示模式）：不联网、不真正识别像素，固定返回一段与内置示例一致的可抽取文本

MOCK_OCR_TEXT = (
    "认知负荷理论认为，工作记忆的容量是有限的，学习者在同一时间只能加工少量新信息。\n"
    "学习材料本身带来的内在认知负荷、教学设计不当造成的外在认知负荷，"
    "以及用于构建图式的相关认知负荷，会共同占用有限的工作记忆容量。\n"
    "因此教学设计应当减少外在认知负荷，并通过图式构建与自动化提升学习效率。"
)


def _image_ocr() -> str:
    return MOCK_OCR_TEXT


# ---- 解题思路

# ---- 局部重生成（变更预览提案）：concept_explain / concept_prereqs / group

def _local_regen(kind: str, user: str) -> str:
    if kind == "concept_explain":
        return _local_concept_explain(user)
    if kind == "concept_prereqs":
        return _local_concept_prereqs(user)
    if kind == "group":
        return _local_group(user)
    raise RuntimeError("演示模式下没有对应的离线模板")


def _local_concept_explain(user: str) -> str:
    name = _line_field(user, "概念：") or "这个概念"
    old_def = _line_field(user, "当前解释：")
    if old_def.startswith("（"):
        old_def = ""
    if old_def:
        new_def = f"{old_def}（换个角度说，抓住「{name}」在知识网络中的位置与作用，就能理解它为什么重要。）"
    else:
        new_def = f"{name}是理解本主题需要掌握的关键概念，注意它与相邻概念之间的关系。"
    return json.dumps({"definition": new_def, "reason": "演示模式模板：换一种更强调知识网络位置的表述"}, ensure_ascii=False)


def _local_concept_prereqs(user: str) -> str:
    name = _line_field(user, "概念：") or "概念"
    known = _parse_known(user)
    if "三角函数" in name:
        prereqs = [
            {"name": "任意角", "definition": "按旋转方向与终边位置定义的角，把角从锐角推广到任意大小，是理解三角函数定义域的前提。",
             "mastery": "", "reason": "三角函数的定义需要建立在任意角的定义上。"},
            {"name": "弧度制", "definition": "用弧长与半径之比度量角的大小，使 sin x 与 x 可以直接比较。",
             "mastery": "known" if "弧度" in known else "", "reason": "三角函数的性质与极限需要弧度制。"},
        ]
    else:
        prereqs = [
            {"name": f"{name}的基础", "definition": f"理解「{name}」需要先掌握的基础知识。",
             "mastery": "", "reason": "演示模式模板：补充一个直接前置基础。"},
        ]
    return json.dumps({"prereqs": prereqs}, ensure_ascii=False)


def _local_group(user: str) -> str:
    gname = _line_field(user, "分组：") or "分组"
    adds: list[str] = []
    section = ""
    for raw_line in user.splitlines():
        line = raw_line.strip()
        if line.startswith("组外与成员有关联的概念"):
            section = "outside"
            continue
        if line.startswith("补充要求"):
            section = ""
            continue
        if section == "outside" and line.startswith("- "):
            name, _, _ = line[2:].partition("：")
            name = name.strip()
            if name and name not in adds:
                adds.append(name)
            if len(adds) >= 2:
                break
    return json.dumps({
        "name": gname, "add": adds, "remove": [],
        "reason": "演示模式模板：把与组内成员直接相关的概念并入本组。" if adds else "演示模式模板：暂未发现需要调整的成员。",
    }, ensure_ascii=False)


# ---------------------------------------------------------------- AI 编辑（v0.7）离线模板


def _parse_ai_context(user: str) -> dict:
    title = ""
    m = re.search(r"脑图：(.+?)（类型：", user)
    if m:
        title = m.group(1).strip()
    concepts: list[dict] = []
    groups: list[tuple[int, str]] = []
    relations: list[dict] = []
    section = ""
    for raw_line in user.splitlines():
        line = raw_line.strip()
        if line.startswith("分组："):
            for gm in re.finditer(r"\[g(\d+)\]\s*([^；]+)", line):
                groups.append((int(gm.group(1)), gm.group(2).strip()))
            continue
        if line.startswith("节点（"):
            section = "concepts"
            continue
        if line.startswith("关系（"):
            section = "relations"
            continue
        if line.startswith(("相关概念详情", "当前查看范围的概念详情", "可继续查看", "原文片段", "学习者基础")):
            section = ""
            continue
        if section == "concepts":
            cm = re.match(r"^- \[c(\d+)\]\s*(.+?)｜([^｜]+)｜(.+)$", line)
            if cm:
                concepts.append({"id": int(cm.group(1)), "name": cm.group(2).strip(),
                                 "group": cm.group(3).strip(), "flags": cm.group(4).strip()})
        elif section == "relations":
            rm = re.match(r"^- \[r(\d+)\] \[c(\d+)\] .+? -\[(\w+)\]-> \[c(\d+)\] ", line)
            if rm:
                relations.append({"id": int(rm.group(1)), "source": int(rm.group(2)),
                                  "type": rm.group(3), "target": int(rm.group(4))})
    return {"title": title, "concepts": concepts, "groups": groups, "relations": relations}


def _ai_frontier(user: str) -> list[dict]:
    """从聚焦上下文的「可继续查看的相邻概念」里解析候选概念。"""
    items: list[dict] = []
    in_sec = False
    for raw in user.splitlines():
        line = raw.strip()
        if line.startswith("可继续查看的相邻概念"):
            in_sec = True
            continue
        if not in_sec:
            continue
        if line.startswith("- "):
            m = re.match(r"^- \[c(\d+)\]\s*(.+?)（与", line)
            if m:
                items.append({"id": int(m.group(1)), "name": m.group(2).strip()})
        elif line and not line.startswith("原文片段") and not line.startswith("- "):
            in_sec = False
    return items


def _ai_explore(user: str) -> str:
    """演示模板：问句里提到相邻概念，或明确说「继续查看 / 相关概念」时，扩展一层查看范围。"""
    m = re.search(r"已查看扩展轮次：(\d+)", user)
    rounds = int(m.group(1)) if m else 0
    question = ""
    if "用户问题：" in user:
        tail = user.split("用户问题：", 1)[1]
        question = tail.split("\n\n", 1)[0].strip()
    if rounds > 0:
        return json.dumps({"explore": [], "reason": "演示模式：已扩展过一次，不再继续"}, ensure_ascii=False)
    frontier = _ai_frontier(user)
    picks: list[str] = []
    for it in frontier:
        if it["name"] and it["name"] in question:
            picks.append(it["name"])
    if not picks and any(k in question for k in (
            "继续查看", "继续", "相关概念", "关联概念", "相邻概念", "扩展", "顺藤摸瓜", "看看相关", "查看相连", "有哪些相关")):
        picks = [x["name"] for x in frontier[:1]]
    return json.dumps({"explore": picks[:3], "reason": "演示模式：沿相邻概念扩展查看范围" if picks else "当前范围已足够"},
                      ensure_ascii=False)


def _ai_ask(user: str) -> str:
    ctx = _parse_ai_context(user)
    question = user.split("用户问题：", 1)[1].strip() if "用户问题：" in user else ""
    hit = [c for c in ctx["concepts"] if c["name"] and c["name"] in question]
    if hit:
        by_id = {x["id"]: x["name"] for x in ctx["concepts"]}
        parts = []
        for c in hit[:3]:
            rels = [r for r in ctx["relations"] if r["source"] == c["id"] or r["target"] == c["id"]]
            near = []
            for r in rels[:4]:
                other = r["target"] if r["source"] == c["id"] else r["source"]
                direction = "→" if r["source"] == c["id"] else "←"
                near.append(f"{direction}「{by_id.get(other, '?')}」（{r['type']}）")
            tail = "；相关关系：" + "、".join(near) if near else "；暂未发现与其它概念的关系"
            parts.append(f"「{c['name']}」位于「{c['group']}」分组{tail}。")
        return "根据当前脑图：" + "".join(parts)
    if ctx["concepts"]:
        names = "、".join(f"「{c['name']}」" for c in ctx["concepts"][:10])
        return (f"当前脑图《{ctx['title'] or '未命名'}》当前查看范围包含 {len(ctx['concepts'])} 个概念：{names}"
                f"（{len(ctx['relations'])} 条关系）。可以告诉我你想了解哪一个概念，或让我继续查看某些相关概念。")
    return (f"当前脑图《{ctx['title'] or '未命名'}》共有 {len(ctx['concepts'])} 个节点、{len(ctx['relations'])} 条关系。"
            "我没有在图中找到与问题直接对应的概念，可以试着提到具体概念名，或直接告诉我要怎么改图。")


def _ai_edit(user: str) -> str:
    ctx = _parse_ai_context(user)
    m = re.search(r"用户要求：(.+?)(?:\n\n请只输出 JSON|\Z)", user, re.S)
    req = m.group(1).strip() if m else ""
    concepts = ctx["concepts"]
    by_name = {c["name"]: c for c in concepts if "自动出现" not in c["flags"]}
    quoted = re.findall(r"[「『\"“]([^」』\"”]+)[」』\"”]", req)
    mentioned = [c for c in concepts if c["name"] and c["name"] in req and "自动出现" not in c["flags"]]
    mentioned.sort(key=lambda c: req.find(c["name"]))
    ops: list[dict] = []
    notes: list[str] = []
    regen = "重新生成" in req

    def _new_name() -> str:
        for q in quoted:
            if q not in by_name:
                return q[:20]
        am = re.search(r"(?:概念|节点)\s*[「『\"“]?([^，。；、「」『』\"”\s]{1,20})", req)
        if am and am.group(1) not in ("的", "之间", "关系"):
            return am.group(1)[:20]
        return ""

    if regen:
        gtype = ""
        if "课程" in req or "course" in req:
            gtype = "course"
        elif "问题" in req or "question" in req:
            gtype = "question"
        elif "知识" in req or "knowledge" in req:
            gtype = "knowledge"
        ops.append({"op": "regenerate", "graph_type": gtype, "prompt": req})
        notes.append("触发整图重新生成")
    elif "整理" in req and not mentioned:
        ops.append({"op": "tidy"})
        notes.append("整图整理（重新布局）")

    if "小概念" in req and mentioned and not regen:
        display = "normal" if ("恢复" in req or "取消" in req or "普通" in req) else "small"
        for c in mentioned[:3]:
            ops.append({"op": "turn_small", "concept": c["id"], "display": display})
            notes.append(f"把「{c['name']}」{'转为小概念' if display == 'small' else '恢复为普通节点'}")

    if "掌握" in req and mentioned and not regen:
        for c in mentioned[:3]:
            ops.append({"op": "update_concept", "id": c["id"], "fields": {"mastery": "known"}})
            notes.append(f"把「{c['name']}」标记为已掌握")

    if any(k in req for k in ("删除", "删掉", "移除", "去掉")) and "关系" not in req and not regen:
        for c in mentioned[:5]:
            ops.append({"op": "delete_concept", "id": c["id"]})
            notes.append(f"删除概念「{c['name']}」")

    if "合并" in req and len(mentioned) >= 2 and not regen:
        ops.append({"op": "merge_concepts", "source": mentioned[0]["id"], "target": mentioned[1]["id"], "keep_definition": True})
        notes.append(f"把「{mentioned[0]['name']}」合并到「{mentioned[1]['name']}」")

    if ("改名" in req or "重命名" in req) and mentioned and not regen:
        new_name = ""
        nm = re.search(r"(?:改名为|重命名为|改为|改成|叫)\s*[「『\"“]?([^」』\"”，。；\s]{1,20})", req)
        if nm:
            new_name = nm.group(1)[:20]
        elif quoted:
            new_name = quoted[-1][:20]
        if new_name and new_name != mentioned[0]["name"]:
            ops.append({"op": "update_concept", "id": mentioned[0]["id"], "fields": {"name": new_name}})
            notes.append(f"把「{mentioned[0]['name']}」改名为「{new_name}」")

    add_kw = any(k in req for k in ("添加概念", "新增概念", "加一个概念", "加个概念", "新增一个概念", "添加一个概念"))
    if add_kw and not regen:
        new_name = _new_name()
        if new_name:
            gm = re.search(r"(?:到|在|放入|加入)\s*[「『\"“]?([^，。；、「」『』\"”\s]{1,12}?)[」』\"”]?(?:分组|组)", req)
            gname = gm.group(1) if gm else ""
            ops.append({"op": "add_concept", "name": new_name,
                        "definition": f"{new_name}（由 AI 编辑助手按用户要求新增）", "group": gname})
            notes.append(f"新增概念「{new_name}」")
            by_name[new_name] = {"id": 0, "name": new_name, "group": gname or "未分组", "flags": "正常"}

    rel_kw = any(w in req for w in ("关系", "连接", "连到", "连向", "关联", "指向", "需要"))
    if rel_kw and not any(k in req for k in ("删除", "删掉", "移除")) and not regen:
        cands: list[dict] = []
        for q in quoted:
            if any(x["name"] == q for x in cands):
                continue
            if q in by_name:
                cid = by_name[q]["id"]
                cands.append({"id": cid if cid else None, "name": q})
            elif any(c["name"] == q for c in concepts):
                cands.append({"id": None, "name": q})
        for c in mentioned:
            if all(x["name"] != c["name"] for x in cands):
                cands.append({"id": c["id"], "name": c["name"]})
        if len(cands) >= 2:
            rtype = "related"
            for key, val in (("需要", "requires"), ("前置", "requires"), ("导致", "causal"), ("因果", "causal"),
                             ("推导", "derives"), ("推出", "derives"), ("属于", "is_a"), ("一部分", "part_of"),
                             ("先于", "precedes"), ("对立", "opposes"), ("矛盾", "opposes")):
                if key in req:
                    rtype = val
                    break
            for t in ("requires", "causal", "derives", "is_a", "part_of", "precedes", "opposes", "related"):
                if t in req:
                    rtype = t
                    break
            pair = cands[:2]
            ops.append({"op": "add_relation",
                        "source": pair[0]["id"] if pair[0]["id"] is not None else pair[0]["name"],
                        "target": pair[1]["id"] if pair[1]["id"] is not None else pair[1]["name"],
                        "type": rtype, "explanation": "由 AI 编辑助手添加"})
            notes.append(f"添加关系「{pair[0]['name']}」-[{rtype}]->「{pair[1]['name']}」")

    if any(k in req for k in ("删除关系", "删掉关系", "移除关系")):
        ids = {c["id"] for c in mentioned}
        for r in ctx["relations"]:
            if r["source"] in ids or r["target"] in ids:
                ops.append({"op": "delete_relation", "id": r["id"]})
                notes.append(f"删除关系 r{r['id']}")

    if any(k in req for k in ("分组", "移到", "归到", "放入")) and mentioned and not regen and not add_kw             and not any(o["op"] in ("delete_concept", "merge_concepts") for o in ops):
        gm = re.search(r"分组\s*[「『\"“]?([^」』\"”，。；\s]{1,12})", req)
        if not gm:
            gm = re.search(r"(?:到|放入|归到|移到|加入|进)\s*[「『\"“]?([^，。；、「」『』\"”\s]{1,12}?)[」』\"”]?(?:分组|组)", req)
        gname = gm.group(1) if gm else ""
        if not gname:
            cand = [q for q in quoted if q not in [c["name"] for c in concepts]]
            if cand:
                gname = cand[-1]
        if gname:
            ops.append({"op": "assign_group", "concept": mentioned[0]["id"], "group": gname})
            notes.append(f"把「{mentioned[0]['name']}」移到分组「{gname}」")

    if not ops:
        return json.dumps({"reply": "演示模式下我只理解常见的改图指令（新增/删除概念、改名、添加/删除关系、合并、分组、转小概念、标记掌握、整理、重新生成）。",
                           "summary": "", "ops": []}, ensure_ascii=False)
    summary = "；".join(notes[:6])
    return json.dumps({"reply": f"已按你的要求执行 {len(ops)} 个操作：{summary}。", "summary": summary, "ops": ops},
                      ensure_ascii=False)
