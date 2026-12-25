"""关系类型、节点种类、图类型等全局常量。新增关系类型只需改这里，前端通过 /api/meta 自动获取。"""

from __future__ import annotations

# 关系类型元数据：
#   label/color/desc/directed/on_graph  现有字段（前端通用）
#   graphs   允许出现的图类型（knowledge 知识点 | course 课程 | question 问题）
#   priority 概念详情「相邻概念」的学习顺序优先级（越小越靠前）
#   trunk    True = 课程主干关系（precedes）
RELATION_TYPES: dict[str, dict] = {
    "precedes": {
        "label": "学习顺序", "color": "#3f7f5f", "desc": "先学 → 后学（课程主干）", "directed": True,
        "graphs": ["course"], "priority": 0, "trunk": True,
    },
    "requires": {
        "label": "前置", "color": "#5b7fb8", "desc": "需要者 → 直接前置知识", "directed": True,
        "graphs": ["course", "question"], "priority": 0,
    },
    "has_answer": {
        "label": "答案", "color": "#b9821a", "desc": "问题 → 参考答案", "directed": True,
        "graphs": ["question"], "priority": 0,
    },
    "has_step": {
        "label": "关键步骤", "color": "#8a5a2b", "desc": "问题 → 解题第一步", "directed": True,
        "graphs": ["question"], "priority": 0,
    },
    "contains_question": {
        "label": "包含小问", "color": "#3f6ea8", "desc": "题干组 → 小问问题", "directed": True,
        "graphs": ["question"], "priority": 0,
    },
    "step_next": {
        "label": "下一步", "color": "#8a5a2b", "desc": "当前步骤 → 下一步骤", "directed": True,
        "graphs": ["question"], "priority": 0,
    },
    "step_uses": {
        "label": "用到知识", "label_by_graph": {"question": "用到条件"},
        "color": "#5b7fb8", "desc": "步骤 → 用到的知识或条件", "directed": True,
        "graphs": ["question"], "priority": 1,
    },
    "causal": {
        "label": "因果", "color": "#c94f4f", "desc": "原因 → 结果", "directed": True,
        "graphs": ["knowledge", "course", "question"], "priority": 4,
    },
    "derives": {
        "label": "推导", "color": "#7a5cc7", "desc": "前提 → 结论", "directed": True,
        "graphs": ["knowledge", "course", "question"], "priority": 3,
    },
    "is_a": {
        "label": "上下位", "color": "#2f6fb0", "desc": "下位 → 上位", "directed": True,
        "graphs": ["knowledge", "course", "question"], "priority": 1,
    },
    "part_of": {
        "label": "组成", "color": "#2a9d8f", "desc": "部分 → 整体", "directed": True,
        "graphs": ["knowledge", "course", "question"], "priority": 2,
    },
    "opposes": {
        "label": "对立", "color": "#bf5f9e", "desc": "对立 / 对比", "directed": False,
        "graphs": ["knowledge", "course", "question"], "priority": 5,
    },
    "institutional": {
        "label": "制度", "color": "#b9821a", "desc": "制度 / 规范约束", "directed": True,
        "graphs": ["knowledge", "course"], "priority": 6,
    },
    # related 不画在画布上（on_graph=False）：只在概念详情的「相关概念」里展示
    "related": {
        "label": "相关", "color": "#8a93a3", "desc": "其他实质关联（不画线，记入概念的相关概念）", "directed": False,
        "on_graph": False, "graphs": ["knowledge", "course", "question"], "priority": 9,
    },
}

DEFAULT_RELATION_TYPE = "related"

GRAPH_TYPES = ("knowledge", "course", "question")
GRAPH_TYPE_LABELS = {"knowledge": "知识点", "course": "课程", "question": "问题"}

NODE_KINDS = ("concept", "question", "answer", "step", "condition", "stem_group")
NODE_KIND_LABELS = {
    "concept": "概念", "question": "问题", "answer": "答案", "step": "步骤",
    "condition": "条件", "stem_group": "题干组",
}

REASONING_LEVELS = ("off", "low", "medium", "high")
REASONING_LEVEL_LABELS = {"off": "关闭", "low": "低", "medium": "中", "high": "高"}

# 局部重生成（提案 → 变更预览 → 应用）三类目标（v0.7 移除 solution_block）
LOCAL_REGEN_KINDS = ("concept_explain", "concept_prereqs", "group")
LOCAL_REGEN_LABELS = {
    "concept_explain": "重新生成解释",
    "concept_prereqs": "补充前置知识",
    "group": "整理分组",
}

# 每种图类型允许的关系类型（由 RELATION_TYPES.graphs 推导）
RELATION_TYPES_BY_GRAPH: dict[str, list[str]] = {
    g: [t for t, meta in RELATION_TYPES.items() if g in (meta.get("graphs") or GRAPH_TYPES)]
    for g in GRAPH_TYPES
}

TEXT_DOC_EXTENSIONS = (".txt", ".md", ".markdown", ".docx")
IMAGE_DOC_EXTENSIONS = (".png", ".jpg", ".jpeg")
ALLOWED_DOC_EXTENSIONS = TEXT_DOC_EXTENSIONS + IMAGE_DOC_EXTENSIONS

MAX_UPLOAD_BYTES = 3 * 1024 * 1024
MAX_IMAGE_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_TEXT_CHARS = 120_000

# 学习者参数（结构化知识边界；问题图 known 必填）
LEARNER_GOALS = ("了解", "理解", "掌握", "迁移")
LEARNER_DETAILS = ("精简", "标准", "详细")
LEARNER_STAGES = ("", "小学", "初中", "高中", "大学", "其他", "不指定")
LEARNER_DEFAULTS = {"known": "", "goal": "理解", "detail": "标准", "methods": "", "stage": ""}

# 生成规模 / 费用上限默认值（按图类型）
DEFAULT_MAX_NODES = {"knowledge": 20, "course": 30, "question": 50}
DEFAULT_MAX_COST = 0.5  # 元 / 任务；真实默认值由 ULTIMIND_MAX_COST 覆盖

# 原文证据
EVIDENCE_QUOTE_MAX_CHARS = 80
EVIDENCE_MAX_PER_OWNER = 3
ORIGIN_LABELS = {"source": "原文", "inferred": "AI 推断", "ai": "AI 补充", "user": "用户手建"}
# 证据三种来源：explicit=原文明确写出（引原文句编号）；inferred=由原文推断；external=模型自带的外部知识
EVIDENCE_SOURCES = ("explicit", "inferred", "external")

# 抽取数量约束（v0.7 起一律为「软范围」：只作提示词引导，不再硬性裁剪；由内容决定，简单题可 0 步 0 知识）
KNOWLEDGE_NODE_RANGE = (3, 15)
COURSE_TRUNK_RANGE = (3, 12)
COURSE_BRANCH_RANGE = {"精简": (0, 2), "标准": (0, 4), "详细": (0, 6)}
COURSE_TOTAL_MAX = 30
QUESTION_SOFT_RANGE = (3, 35)
QUESTION_MAX_DEFAULT = 50
