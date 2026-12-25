"""SQLite 数据层：建表、v1→v2 自动迁移、连接管理与时间工具。

表关系总览：
  folders                    嵌套文件夹树（parent_id 自引用）
  maps                       多张脑图（可软删除，deleted_at 非空表示已删可恢复）
  documents                  文档库（原始资料；一份文档可导入多张脑图）
  map_documents              N─N：某文档被哪些脑图引用（含入库时间）
  imports                    一次“导入到某张脑图”的任务；保存提案、进度与错误，可断点续传
  import_chunks              导入任务的逐片段检查点（幂等：片段完成落盘，续传跳过）
  map_groups                 脑图内的持久分组（可在编辑模式改名/删组/移入概念）
  concepts                   属于某张脑图的概念节点（同名节点允许存在；不强制唯一）
  relations                  属于某张脑图的关系（source_id → target_id）
  node_sources               概念来源文档（支持“删除某文档贡献”时保护仍需保留的节点）
  relation_sources           关系来源文档
  map_revisions              脑图快照历史（撤销 / 重做；含来源、分组、讲解缓存）
  thought_chains             每条关系一条思维链缓存（主键 relation_id）
  causal_analyses            每条因果关系的推导详解缓存（主键 relation_id）
  merge_previews             脑图合并预览（含 AI 建议的候选对，供确认后应用）
  concept_entities           v3：稳定概念本体（图内共享的身份；概念 ID 不可见，仅编辑模式可改）
  evidence                   v3：节点 / 关系的原文证据引文（verified=1 表示在原文中命中）
  model_capabilities         v3：按 base_url + model 缓存的思考强度逐档能力
  local_regens               v3：局部重生成提案（未应用不落图）
  map_versions               v3：命名历史版本检查点（与撤销栈分开）
  ai_traces                  v4：AI 原始输出留痕（模型原始输出 → 清洗 → 校验 → 最终结果）
  map_chats / chat_messages  v4：AI 编辑模块的按图对话记录

schema 版本记录在 PRAGMA user_version（当前 4）；旧库启动时先自动备份再迁移。
v4：删除解题记录表（problem_solutions / map_solutions）与旧传送门引用表（map_refs）；
    concepts 增加 full_text（完整题干/答案，永不截断）、display（normal|small 小概念）、
    auto_created / auto_key（程序按跨组引用计数自动生成的出现节点）。
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from .config import get_settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS folders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    parent_id INTEGER REFERENCES folders(id) ON DELETE SET NULL,
    sort_order INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS maps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    folder_id INTEGER REFERENCES folders(id) ON DELETE SET NULL,
    description TEXT NOT NULL DEFAULT '',
    entry_concept_id INTEGER,                     -- AI 规划的入口概念（从它开始学）；NULL = 布局自动选加权度最高
    graph_type TEXT NOT NULL DEFAULT 'knowledge', -- knowledge 知识点 | course 课程 | question 问题
    type_source TEXT NOT NULL DEFAULT 'default',  -- default | auto | user
    type_evidence_json TEXT NOT NULL DEFAULT '{}', -- 分类依据 {confidence, evidence, mixed, alternatives}
    learner_profile_json TEXT NOT NULL DEFAULT '{}', -- {known, goal, detail, methods, stage}
    solver_config_json TEXT NOT NULL DEFAULT '{}',   -- 解题面板按图保存：{model, reasoning}
    limits_json TEXT NOT NULL DEFAULT '{}',          -- 生成规模 / 费用上限：{max_nodes, max_cost}
    history_cursor INTEGER NOT NULL DEFAULT 0,
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS documents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    filename TEXT NOT NULL DEFAULT '',
    raw_text TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',      -- pending 尚未入库 | confirmed 至少入库到一张图
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS map_documents (
    map_id INTEGER NOT NULL REFERENCES maps(id) ON DELETE CASCADE,
    document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    added_at TEXT NOT NULL,
    PRIMARY KEY (map_id, document_id)
);

CREATE TABLE IF NOT EXISTS imports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    map_id INTEGER NOT NULL REFERENCES maps(id) ON DELETE CASCADE,
    kind TEXT NOT NULL DEFAULT 'import',          -- import 导入一份资料 | regenerate 整图重新生成（document_id 记第一份来源资料，全部来源在 meta_json.doc_ids）
    status TEXT NOT NULL DEFAULT 'queued',        -- queued|running|awaiting_review|committed|failed
    stage TEXT NOT NULL DEFAULT 'queued',         -- queued|extracting|merging|awaiting_review|committed|failed|interrupted
    error TEXT,
    chunk_total INTEGER NOT NULL DEFAULT 0,
    chunk_done INTEGER NOT NULL DEFAULT 0,
    payload_json TEXT NOT NULL DEFAULT '{}',
    meta_json TEXT NOT NULL DEFAULT '{}',
    prompt TEXT NOT NULL DEFAULT '',              -- 用户为这次抽取填写的额外提示词（拼进每段的 user 提示）
    graph_type TEXT NOT NULL DEFAULT 'knowledge',
    type_source TEXT NOT NULL DEFAULT 'default',
    type_evidence_json TEXT NOT NULL DEFAULT '{}',
    learner_profile_json TEXT NOT NULL DEFAULT '{}',
    limits_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_imports_map ON imports(map_id);
CREATE INDEX IF NOT EXISTS idx_imports_doc ON imports(document_id);

CREATE TABLE IF NOT EXISTS import_chunks (
    import_id INTEGER NOT NULL REFERENCES imports(id) ON DELETE CASCADE,
    chunk_index INTEGER NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'done',
    error TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (import_id, chunk_index)
);

CREATE TABLE IF NOT EXISTS map_groups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    map_id INTEGER NOT NULL REFERENCES maps(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    hub_id INTEGER,
    sort_order INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_map_groups_map ON map_groups(map_id);

CREATE TABLE IF NOT EXISTS concept_entities (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    map_id INTEGER NOT NULL REFERENCES maps(id) ON DELETE CASCADE,
    kind TEXT NOT NULL DEFAULT 'concept',         -- concept | question | answer | step
    name TEXT NOT NULL,                           -- 规范名（本体名）
    norm_key TEXT NOT NULL,
    definition TEXT NOT NULL DEFAULT '',          -- 规范定义（未被出现位置覆盖时同步）
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_entities_map ON concept_entities(map_id);
CREATE INDEX IF NOT EXISTS idx_entities_norm ON concept_entities(map_id, norm_key);

-- concepts 在 v3 的语义是「出现位置 / 画布节点」：必属一个本体（entity_id）
CREATE TABLE IF NOT EXISTS concepts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    map_id INTEGER NOT NULL REFERENCES maps(id) ON DELETE CASCADE,
    entity_id INTEGER,
    node_kind TEXT NOT NULL DEFAULT 'concept',    -- concept | question | answer | step
    name TEXT NOT NULL,                           -- 显示名（设了 alias 时 = alias）
    norm_key TEXT NOT NULL,
    alias TEXT,                                   -- 非空 = 该出现位置使用别名，不随本体改名
    definition TEXT NOT NULL DEFAULT '',          -- 显示定义
    definition_custom INTEGER NOT NULL DEFAULT 0, -- 1 = 当前语境自定义，不随本体定义同步
    context TEXT NOT NULL DEFAULT '',
    group_id INTEGER REFERENCES map_groups(id) ON DELETE SET NULL,
    origin TEXT NOT NULL DEFAULT 'ai',            -- source 原文 | inferred AI 推导 | ai AI 补充 | user 手建
    mastery TEXT NOT NULL DEFAULT '',             -- '' 未知 | known 已掌握（问题图边界节点）
    role TEXT NOT NULL DEFAULT '',                -- '' | trunk 主干 | branch 侧枝（课程图）
    full_text TEXT NOT NULL DEFAULT '',           -- 完整题干 / 完整答案 / 完整解答过程（永不截断；节点上只显示短标题 name）
    display TEXT NOT NULL DEFAULT 'normal',       -- normal 正常节点 | small 小概念（跨组单引用的视觉替身）
    auto_created INTEGER NOT NULL DEFAULT 0,      -- 1 = 由程序按跨组引用计数自动生成的出现节点
    auto_key TEXT NOT NULL DEFAULT '',            -- 自动节点的稳定键（s:组:本体:引用者 / n:组:本体），同步时复用 id 与坐标
    user_edited INTEGER NOT NULL DEFAULT 0,
    pos_x REAL,
    pos_y REAL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_concepts_map ON concepts(map_id);
CREATE INDEX IF NOT EXISTS idx_concepts_group ON concepts(group_id);
CREATE INDEX IF NOT EXISTS idx_concepts_norm ON concepts(map_id, norm_key);

CREATE TABLE IF NOT EXISTS relations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    map_id INTEGER NOT NULL REFERENCES maps(id) ON DELETE CASCADE,
    source_id INTEGER NOT NULL REFERENCES concepts(id) ON DELETE CASCADE,
    target_id INTEGER NOT NULL REFERENCES concepts(id) ON DELETE CASCADE,
    type TEXT NOT NULL,
    explanation TEXT NOT NULL DEFAULT '',
    origin TEXT NOT NULL DEFAULT 'ai',             -- source 原文 | ai 补充 | user 手建
    user_edited INTEGER NOT NULL DEFAULT 0,
    curve REAL,                                    -- 手动/自动弧度（垂直偏移像素，NULL=自动排线）
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_relations_map ON relations(map_id);
CREATE INDEX IF NOT EXISTS idx_relations_source ON relations(source_id);
CREATE INDEX IF NOT EXISTS idx_relations_target ON relations(target_id);

CREATE TABLE IF NOT EXISTS node_sources (
    node_id INTEGER NOT NULL REFERENCES concepts(id) ON DELETE CASCADE,
    document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    import_id INTEGER REFERENCES imports(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (node_id, document_id)
);
CREATE INDEX IF NOT EXISTS idx_node_sources_doc ON node_sources(document_id);

CREATE TABLE IF NOT EXISTS relation_sources (
    relation_id INTEGER NOT NULL REFERENCES relations(id) ON DELETE CASCADE,
    document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    import_id INTEGER REFERENCES imports(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (relation_id, document_id)
);
CREATE INDEX IF NOT EXISTS idx_relation_sources_doc ON relation_sources(document_id);

CREATE TABLE IF NOT EXISTS thought_chains (
    relation_id INTEGER PRIMARY KEY REFERENCES relations(id) ON DELETE CASCADE,
    content TEXT NOT NULL,
    model TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS causal_analyses (
    relation_id INTEGER PRIMARY KEY REFERENCES relations(id) ON DELETE CASCADE,
    content TEXT NOT NULL,
    highlighted_json TEXT NOT NULL DEFAULT '{}',
    model TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS map_revisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    map_id INTEGER NOT NULL REFERENCES maps(id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    label TEXT NOT NULL DEFAULT '',
    snapshot_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (map_id, seq)
);

CREATE TABLE IF NOT EXISTS merge_previews (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    target_map_id INTEGER NOT NULL REFERENCES maps(id) ON DELETE CASCADE,
    source_ids_json TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS evidence (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    map_id INTEGER NOT NULL REFERENCES maps(id) ON DELETE CASCADE,
    owner_kind TEXT NOT NULL,                     -- node | relation
    owner_id INTEGER NOT NULL,
    document_id INTEGER REFERENCES documents(id) ON DELETE SET NULL,
    import_id INTEGER REFERENCES imports(id) ON DELETE SET NULL,
    chunk_index INTEGER,
    quote TEXT NOT NULL DEFAULT '',
    verified INTEGER NOT NULL DEFAULT 0,          -- 1 = 引文在原文中按规范化空白后命中
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_evidence_owner ON evidence(owner_kind, owner_id);
CREATE INDEX IF NOT EXISTS idx_evidence_map ON evidence(map_id);

CREATE TABLE IF NOT EXISTS model_capabilities (
    base_url TEXT NOT NULL,
    model TEXT NOT NULL,
    levels_json TEXT NOT NULL DEFAULT '{}',
    probed_at TEXT NOT NULL,
    PRIMARY KEY (base_url, model)
);

CREATE TABLE IF NOT EXISTS local_regens (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    map_id INTEGER NOT NULL REFERENCES maps(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,                           -- concept_explain | concept_prereqs | group | solution_block
    target_json TEXT NOT NULL DEFAULT '{}',
    instruction TEXT NOT NULL DEFAULT '',
    proposal_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'ready',         -- running | ready | applied | discarded | failed
    model TEXT NOT NULL DEFAULT '',
    reasoning TEXT NOT NULL DEFAULT '',
    usage_json TEXT NOT NULL DEFAULT '{}',
    error TEXT,
    created_at TEXT NOT NULL,
    applied_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_local_regens_map ON local_regens(map_id);

CREATE TABLE IF NOT EXISTS map_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    map_id INTEGER NOT NULL REFERENCES maps(id) ON DELETE CASCADE,
    label TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',              -- manual | before_regenerate | before_merge_maps | before_restore | ...
    auto INTEGER NOT NULL DEFAULT 1,              -- 1 自动检查点（保留最近 N 个）| 0 手动保存
    snapshot_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_map_versions_map ON map_versions(map_id);

-- v4：AI 原始输出留痕（导入任务 / 修复 / AI 编辑等）
CREATE TABLE IF NOT EXISTS ai_traces (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    map_id INTEGER REFERENCES maps(id) ON DELETE CASCADE,
    import_id INTEGER,
    stage TEXT NOT NULL DEFAULT '',               -- skeleton | chunk | consolidate | repair | question_plan | ai_edit
    ref TEXT NOT NULL DEFAULT '',                 -- 段号 / 目标 id 等
    raw_text TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ai_traces_map ON ai_traces(map_id, created_at);

-- v4：AI 编辑模块的按图对话
CREATE TABLE IF NOT EXISTS map_chats (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    map_id INTEGER NOT NULL REFERENCES maps(id) ON DELETE CASCADE,
    title TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_map_chats_map ON map_chats(map_id, updated_at);

CREATE TABLE IF NOT EXISTS chat_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL REFERENCES map_chats(id) ON DELETE CASCADE,
    role TEXT NOT NULL,                           -- user | assistant
    content TEXT NOT NULL DEFAULT '',
    actions_json TEXT NOT NULL DEFAULT '[]',      -- 本轮 AI 实际执行的编辑操作与结果（用于展示与撤销）
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chat_messages_chat ON chat_messages(chat_id, id);

-- v0.7：AI 编辑的原子操作批记录（幂等标识、改动摘要、一步撤销）
CREATE TABLE IF NOT EXISTS ai_edits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    map_id INTEGER NOT NULL REFERENCES maps(id) ON DELETE CASCADE,
    request_id TEXT NOT NULL DEFAULT '',
    chat_id INTEGER,
    message_id INTEGER,
    label TEXT NOT NULL DEFAULT '',
    actions_json TEXT NOT NULL DEFAULT '[]',
    summary TEXT NOT NULL DEFAULT '',
    changed_count INTEGER NOT NULL DEFAULT 0,
    undone INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ai_edits_map ON ai_edits(map_id, id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_ai_edits_req ON ai_edits(map_id, request_id) WHERE request_id != '';
"""


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _connect() -> sqlite3.Connection:
    settings = get_settings()
    settings.db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(settings.db_path, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 8000")
    return conn


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


SCHEMA_VERSION = 4
# 最近一次启动迁移前的备份路径（测试与启动日志用）
LAST_BACKUP_PATH: str | None = None


def _backup_before_migration(conn: sqlite3.Connection, from_version: int) -> Path:
    """迁移前自动备份（SQLite backup API，写到同目录 <name>.v{旧版本}.bak-<时间戳><suffix>）。"""
    global LAST_BACKUP_PATH
    src = get_settings().db_path
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    target = src.with_name(f"{src.stem}.v{from_version}.bak-{stamp}{src.suffix}")
    dest = sqlite3.connect(str(target))
    try:
        conn.backup(dest)
    finally:
        dest.close()
    LAST_BACKUP_PATH = str(target)
    return target


def init_db() -> None:
    conn = _connect()
    try:
        tables = _tables(conn)
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        # v0.1/v0.2 老库：有 concepts 但还没有 maps → 先迁移，再补齐新表
        if "concepts" in tables and "maps" not in tables:
            _migrate_v1(conn)
            version = 2
        has_maps = "maps" in _tables(conn)
        if has_maps and version < SCHEMA_VERSION:
            _backup_before_migration(conn, version)
        conn.executescript(SCHEMA)
        _ensure_columns(conn)
        if has_maps and version < 3:
            _migrate_v2_to_v3(conn)
        if has_maps and version < 4:
            _migrate_v3_to_v4(conn)
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        conn.commit()
    finally:
        conn.close()


def _ensure_columns(conn) -> None:
    """给旧库补列（CREATE TABLE IF NOT EXISTS 不会改已有表）。只加列、不改已有数据。"""
    def add(table: str, col: str, ddl: str) -> None:
        cols = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
        if cols and col not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")

    add("imports", "kind", "TEXT NOT NULL DEFAULT 'import'")
    add("imports", "prompt", "TEXT NOT NULL DEFAULT ''")
    add("imports", "graph_type", "TEXT NOT NULL DEFAULT 'knowledge'")
    add("imports", "type_source", "TEXT NOT NULL DEFAULT 'default'")
    add("imports", "type_evidence_json", "TEXT NOT NULL DEFAULT '{}'")
    add("imports", "learner_profile_json", "TEXT NOT NULL DEFAULT '{}'")
    add("imports", "limits_json", "TEXT NOT NULL DEFAULT '{}'")
    add("relations", "curve", "REAL")
    add("relations", "origin", "TEXT NOT NULL DEFAULT 'ai'")
    add("maps", "entry_concept_id", "INTEGER")
    add("maps", "graph_type", "TEXT NOT NULL DEFAULT 'knowledge'")
    add("maps", "type_source", "TEXT NOT NULL DEFAULT 'default'")
    add("maps", "type_evidence_json", "TEXT NOT NULL DEFAULT '{}'")
    add("maps", "learner_profile_json", "TEXT NOT NULL DEFAULT '{}'")
    add("maps", "solver_config_json", "TEXT NOT NULL DEFAULT '{}'")
    add("maps", "limits_json", "TEXT NOT NULL DEFAULT '{}'")
    add("concepts", "entity_id", "INTEGER")
    add("concepts", "node_kind", "TEXT NOT NULL DEFAULT 'concept'")
    add("concepts", "alias", "TEXT")
    add("concepts", "definition_custom", "INTEGER NOT NULL DEFAULT 0")
    add("concepts", "origin", "TEXT NOT NULL DEFAULT 'ai'")
    add("concepts", "mastery", "TEXT NOT NULL DEFAULT ''")
    add("concepts", "role", "TEXT NOT NULL DEFAULT ''")
    add("concepts", "full_text", "TEXT NOT NULL DEFAULT ''")
    add("concepts", "display", "TEXT NOT NULL DEFAULT 'normal'")
    add("concepts", "auto_created", "INTEGER NOT NULL DEFAULT 0")
    add("concepts", "auto_key", "TEXT NOT NULL DEFAULT ''")


def _migrate_v2_to_v3(conn) -> None:
    """v2 → v3：概念拆成「本体 concept_entities + 出现位置 concepts」。只增不删、不自动合并同名。

    - 每个旧概念 1:1 补一条本体（本体 id 沿用旧概念 id）；
    - 出现位置默认 alias=NULL / definition_custom=0 / mastery=''；
    - origin：有来源记录 → source；用户编辑过 → user；否则 ai；
    - 旧图全部默认「知识点」；旧传送门 kind='portal'；旧导入任务 graph_type='knowledge'。
    """
    conn.execute(
        "INSERT OR IGNORE INTO concept_entities(id, map_id, kind, name, norm_key, definition, created_at, updated_at) "
        "SELECT id, map_id, 'concept', name, norm_key, definition, created_at, updated_at "
        "FROM concepts WHERE entity_id IS NULL"
    )
    conn.execute("UPDATE concepts SET entity_id = id WHERE entity_id IS NULL")
    conn.execute("UPDATE concepts SET node_kind = 'concept' WHERE node_kind IS NULL OR node_kind = ''")
    conn.execute("UPDATE concepts SET alias = NULL WHERE alias = ''")
    conn.execute("UPDATE concepts SET definition_custom = 0 WHERE definition_custom IS NULL")
    conn.execute("UPDATE concepts SET mastery = '' WHERE mastery IS NULL")
    conn.execute(
        "UPDATE concepts SET origin = CASE "
        "WHEN EXISTS (SELECT 1 FROM node_sources ns WHERE ns.node_id = concepts.id) THEN 'source' "
        "WHEN user_edited = 1 THEN 'user' ELSE 'ai' END"
    )
    conn.execute(
        "UPDATE relations SET origin = CASE "
        "WHEN EXISTS (SELECT 1 FROM relation_sources rs WHERE rs.relation_id = relations.id) THEN 'source' "
        "WHEN user_edited = 1 THEN 'user' ELSE 'ai' END"
    )
    conn.execute("UPDATE maps SET graph_type = 'knowledge' WHERE graph_type IS NULL OR graph_type = ''")
    conn.execute("UPDATE maps SET type_source = 'default' WHERE type_source IS NULL OR type_source = ''")
    ref_cols = {row["name"] for row in conn.execute("PRAGMA table_info(map_refs)")}
    if ref_cols and "kind" in ref_cols:
        conn.execute("UPDATE map_refs SET kind = 'portal' WHERE kind IS NULL OR kind = ''")
    conn.execute("UPDATE imports SET graph_type = 'knowledge' WHERE graph_type IS NULL OR graph_type = ''")
    conn.execute("UPDATE imports SET type_source = 'default' WHERE type_source IS NULL OR type_source = ''")


def _migrate_v3_to_v4(conn) -> None:
    """v3 → v4：删除解题记录与旧传送门引用；补齐 v4 新列默认值。

    - 删除 problem_solutions / map_solutions / map_refs 三张表（旧解题记录与旧传送门引用全部作废）；
    - 删除 local_regens 里 kind='solution_block' 的遗留提案；
    - concepts 新列由 _ensure_columns 补齐（full_text='' / display='normal' / auto_created=0 / auto_key=''）。
    """
    conn.execute("DROP TABLE IF EXISTS map_solutions")
    conn.execute("DROP TABLE IF EXISTS problem_solutions")
    conn.execute("DROP TABLE IF EXISTS map_refs")
    conn.execute("DELETE FROM local_regens WHERE kind = 'solution_block'")
    conn.execute("UPDATE concepts SET display = 'normal' WHERE display IS NULL OR display = ''")
    conn.execute("UPDATE concepts SET full_text = '' WHERE full_text IS NULL")
    conn.execute("UPDATE concepts SET auto_created = 0 WHERE auto_created IS NULL")
    conn.execute("UPDATE concepts SET auto_key = '' WHERE auto_key IS NULL")


# ---------------------------------------------------------------- v1 → v2 迁移

def _migrate_v1(conn: sqlite3.Connection) -> None:
    """把旧的“单图谱”数据库迁移成“每份已入库资料一张脑图”的多脑图结构。

    - 保留原来的文档、概念文本、关系、关系类型与讲解缓存；
    - 已入库文档 → 各自一张脑图（标题 = 文档标题），概念按文档拆分复制，关系保持原 id；
    - 待审阅 / 失败的提案 → 迁移为指向“待整理资料”脑图的 import；
    - 属于多篇文档的同一概念会在每张图里各有一份副本（来源记录在 node_sources）。
    """
    conn.execute("PRAGMA foreign_keys = OFF")
    docs = [dict(r) for r in conn.execute("SELECT * FROM documents ORDER BY id")]
    props = {r["document_id"]: dict(r) for r in conn.execute("SELECT * FROM proposals")}
    old_concepts = [dict(r) for r in conn.execute("SELECT * FROM concepts ORDER BY id")]
    old_dc = [dict(r) for r in conn.execute("SELECT * FROM document_concepts")]
    old_relations = [dict(r) for r in conn.execute("SELECT * FROM relations ORDER BY id")]
    old_chains = {r["relation_id"]: dict(r) for r in conn.execute("SELECT * FROM thought_chains")}
    old_causals = {r["relation_id"]: dict(r) for r in conn.execute("SELECT * FROM causal_analyses")}

    for table in ("causal_analyses", "thought_chains", "relations", "document_concepts",
                  "proposals", "concepts", "documents"):
        conn.execute(f"DROP TABLE IF EXISTS {table}")
    conn.executescript(SCHEMA)

    now = now_iso()
    old_concept_by_id = {c["id"]: c for c in old_concepts}
    dc_by_doc: dict[int, list[int]] = {}
    for row in old_dc:
        dc_by_doc.setdefault(row["document_id"], []).append(row["concept_id"])

    # 1) 写入文档（保留 id）
    for d in docs:
        conn.execute(
            "INSERT INTO documents(id, title, filename, raw_text, status, created_at) VALUES (?, ?, ?, ?, 'pending', ?)",
            (d["id"], d["title"], d.get("filename", ""), d["raw_text"], d["created_at"]),
        )

    created_concepts = 0
    maps_by_doc: dict[int, int] = {}
    doc_maps: dict[int, list[int]] = {}
    relation_map: dict[int, int] = {}
    used_relation_ids: set[int] = set()

    def insert_concept(map_id: int, old: dict) -> int:
        nonlocal created_concepts
        cur = conn.execute(
            """INSERT INTO concepts(map_id, name, norm_key, definition, context, group_id, user_edited,
                                   pos_x, pos_y, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, NULL, 0, NULL, NULL, ?, ?)""",
            (map_id, old["name"], old["norm_key"], old.get("definition", ""), old.get("context", ""),
             old.get("created_at", now), old.get("updated_at", now)),
        )
        created_concepts += 1
        return int(cur.lastrowid)

    def create_map(title: str, created_at: str, description: str = "") -> int:
        cur = conn.execute(
            "INSERT INTO maps(title, folder_id, description, created_at, updated_at) VALUES (?, NULL, ?, ?, ?)",
            (title, description, created_at, now),
        )
        return int(cur.lastrowid)

    # 2) 已入库文档：一份文档一张脑图
    for d in docs:
        if d["status"] != "confirmed":
            continue
        map_id = create_map(d["title"], d["created_at"], "由旧版单图谱迁移：本资料对应的脑图")
        maps_by_doc[d["id"]] = map_id
        doc_maps.setdefault(d["id"], []).append(map_id)
        conn.execute(
            "INSERT OR IGNORE INTO map_documents(map_id, document_id, added_at) VALUES (?, ?, ?)",
            (map_id, d["id"], d["created_at"]),
        )
        doc_relations = [r for r in old_relations if r["document_id"] == d["id"]]
        concept_old_ids: list[int] = []
        seen_old: set[int] = set()
        for cid in dc_by_doc.get(d["id"], []):
            if cid in old_concept_by_id and cid not in seen_old:
                seen_old.add(cid)
                concept_old_ids.append(cid)
        for r in doc_relations:
            for cid in (r["source_id"], r["target_id"]):
                if cid in old_concept_by_id and cid not in seen_old:
                    seen_old.add(cid)
                    concept_old_ids.append(cid)
        new_by_old: dict[int, int] = {}
        for old_id in concept_old_ids:
            new_id = insert_concept(map_id, old_concept_by_id[old_id])
            new_by_old[old_id] = new_id
            conn.execute(
                "INSERT OR IGNORE INTO node_sources(node_id, document_id, import_id, created_at) VALUES (?, ?, NULL, ?)",
                (new_id, d["id"], d["created_at"]),
            )
        for r in doc_relations:
            s = new_by_old.get(r["source_id"])
            t = new_by_old.get(r["target_id"])
            if not s or not t or s == t:
                continue
            rid = r["id"]
            if rid in used_relation_ids:
                cur = conn.execute(
                    """INSERT INTO relations(map_id, source_id, target_id, type, explanation, user_edited, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, 0, ?, ?)""",
                    (map_id, s, t, r["type"], r.get("explanation", ""), r.get("created_at", now), r.get("created_at", now)),
                )
                rid = int(cur.lastrowid)
            else:
                conn.execute(
                    """INSERT INTO relations(id, map_id, source_id, target_id, type, explanation, user_edited, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?)""",
                    (r["id"], map_id, s, t, r["type"], r.get("explanation", ""),
                     r.get("created_at", now), r.get("created_at", now)),
                )
            used_relation_ids.add(rid)
            relation_map[r["id"]] = rid
            conn.execute(
                "INSERT OR IGNORE INTO relation_sources(relation_id, document_id, import_id, created_at) VALUES (?, ?, NULL, ?)",
                (rid, d["id"], r.get("created_at", now)),
            )

    # 3) 未归属的概念 / 关系（没有对应已入库文档）→ 单张“未归属图谱”
    orphan_concepts = [c for c in old_concepts if c["id"] not in {
        cid for d in docs if d["status"] == "confirmed" for cid in dc_by_doc.get(d["id"], [])
    } and not any(r["source_id"] == c["id"] or r["target_id"] == c["id"] for r in old_relations if r["document_id"] in maps_by_doc)]
    orphan_relations = [r for r in old_relations if r["document_id"] is None or r["document_id"] not in maps_by_doc]
    if orphan_concepts or orphan_relations:
        map_id = create_map("未归属图谱", now, "旧版数据中无法归属到具体资料的图谱内容")
        new_by_old: dict[int, int] = {}
        for old in orphan_concepts:
            new_by_old[old["id"]] = insert_concept(map_id, old)
        for r in orphan_relations:
            for cid in (r["source_id"], r["target_id"]):
                if cid not in new_by_old and cid in old_concept_by_id:
                    new_by_old[cid] = insert_concept(map_id, old_concept_by_id[cid])
            s, t = new_by_old.get(r["source_id"]), new_by_old.get(r["target_id"])
            if not s or not t or s == t:
                continue
            rid = r["id"]
            if rid in used_relation_ids:
                cur = conn.execute(
                    """INSERT INTO relations(map_id, source_id, target_id, type, explanation, user_edited, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, 0, ?, ?)""",
                    (map_id, s, t, r["type"], r.get("explanation", ""), r.get("created_at", now), r.get("created_at", now)),
                )
                rid = int(cur.lastrowid)
            else:
                conn.execute(
                    """INSERT INTO relations(id, map_id, source_id, target_id, type, explanation, user_edited, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?)""",
                    (r["id"], map_id, s, t, r["type"], r.get("explanation", ""),
                     r.get("created_at", now), r.get("created_at", now)),
                )
            used_relation_ids.add(rid)
            relation_map[r["id"]] = rid

    # 4) 待审阅 / 失败的旧提案 → import（落到同一张“待整理资料”图）
    pending_docs = [d for d in docs if d["status"] != "confirmed" and d["id"] in props]
    if pending_docs:
        draft_map = create_map("待整理资料", now, "旧版中尚未确认入库的资料")
        for d in pending_docs:
            p = props[d["id"]]
            payload_text = p.get("payload_json") or "{}"
            if not payload_text.strip():
                payload_text = "{}"
            failed = bool(p.get("error"))
            has_payload = False
            try:
                has_payload = bool(json.loads(payload_text).get("concepts"))
            except Exception:
                has_payload = False
            status = "failed" if failed else "awaiting_review"
            stage = "failed" if failed else "awaiting_review"
            conn.execute(
                """INSERT INTO imports(document_id, map_id, status, stage, error, chunk_total, chunk_done,
                                       payload_json, meta_json, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, 1, ?, ?, '{}', ?, ?)""",
                (d["id"], draft_map, status, stage, p.get("error"), 1 if has_payload else 0,
                 payload_text, p.get("created_at", now), p.get("updated_at", now)),
            )

    # 5) 讲解缓存：关系 id 未变的直接保留
    for old_rid, new_rid in relation_map.items():
        if old_rid in old_chains:
            c = old_chains[old_rid]
            conn.execute(
                "INSERT OR REPLACE INTO thought_chains(relation_id, content, model, created_at) VALUES (?, ?, ?, ?)",
                (new_rid, c["content"], c.get("model", ""), c["created_at"]),
            )
        if old_rid in old_causals:
            c = old_causals[old_rid]
            conn.execute(
                "INSERT OR REPLACE INTO causal_analyses(relation_id, content, highlighted_json, model, created_at) VALUES (?, ?, ?, ?, ?)",
                (new_rid, c["content"], c.get("highlighted_json", "{}"), c.get("model", ""), c["created_at"]),
            )

    # 6) 已入库文档状态 + 每张图的历史基线快照
    for d in docs:
        if d["status"] == "confirmed":
            conn.execute("UPDATE documents SET status = 'confirmed' WHERE id = ?", (d["id"],))

    conn.commit()
    # 历史基线依赖 map_store（延迟导入避免循环）
    from . import map_store
    for map_id in [r["id"] for r in conn.execute("SELECT id FROM maps")]:
        map_store.reset_history(conn, map_id, "迁移自旧版数据")
    conn.commit()
    conn.execute("PRAGMA foreign_keys = ON")


@contextmanager
def get_db():
    """一次请求一个连接；正常退出自动 commit，异常自动 rollback。"""
    conn = _connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_conn() -> sqlite3.Connection:
    """给需要独立连接的调用方（如后台导入线程）手工关闭的连接。"""
    return _connect()
