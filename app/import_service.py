"""导入任务与文档库：可断点续传的抽取流水线、审阅、入库、来源记录、文档列表。

生命周期（imports.status / stage）：
  queued → running(extracting → merging) → awaiting_review → committed
                   ↘ failed（已完成片段保留在 import_chunks，可 resume）
  resume：只补做未完成的片段；retry：清空检查点从头再来。

imports.kind：
  - import（默认）：把一份资料导入某张脑图；确认时按同名/折叠复用已有概念、追加关系。
  - regenerate：整图重新生成。把这张脑图关联的全部来源资料（meta_json.doc_ids）逐份重新分片抽取，
    合并成一份提案；确认时**整图替换**当前脑图的概念/关系/分组/引用/讲解缓存（可撤销）。
    document_id 记录第一份来源资料（满足外键），全部来源以 meta_json.doc_ids 为准。

检查点与幂等：
- 每个片段抽取成功后写 import_chunks(import_id, chunk_index, payload_json, status='done')；
  同一片段重复执行只会覆盖同一行，续传跳过 done 片段（LLM 不会被重复调用）。
- regenerate 的 chunk_index 是按「doc_ids 顺序 + 每份资料内片段顺序」铺平后的全局序号；
  计划是确定性的（来源资料与分块配置不变则序号含义不变），续传/重试时重新计算即可。
- 合并、校验、来源映射全部由程序确定性完成（见 extraction.merge_chunk_payloads / confirm_import）。
"""

from __future__ import annotations

import json
import threading
from datetime import datetime

from . import classify_service, extraction, llm, map_service, map_store, params, small_concepts
from . import evidence as ev
from .config import get_settings
from .constants import (
    DEFAULT_MAX_NODES,
    GRAPH_TYPES,
    GRAPH_TYPE_LABELS,
    MAX_TEXT_CHARS,
    NODE_KINDS,
    RELATION_TYPES,
    RELATION_TYPES_BY_GRAPH,
)
from .db import get_conn, get_db, now_iso
from .errors import BadInput, Conflict, NotFound

_ACTIVE: set[int] = set()
_ACTIVE_LOCK = threading.Lock()

REGEN_KIND = "regenerate"
REGEN_TITLE = "重新生成整张脑图"
MAX_PROMPT_CHARS = 2000


def _clean_prompt(prompt) -> str:
    """用户在导入 / 重新生成时填写的附加要求（截断，去掉首尾空白）。"""
    return str(prompt or "").strip()[:MAX_PROMPT_CHARS]


def _kind_of(imp) -> str:
    try:
        return imp["kind"] or "import"
    except (IndexError, KeyError):
        return "import"


def _col(imp, name: str, default=None):
    """安全读取 imports 行的某个列（旧代码/测试构造的假行可能没有新列）。"""
    try:
        if name in imp.keys():
            return imp[name]
    except Exception:
        pass
    return default


def _graph_type_of(imp) -> str:
    g = str(_col(imp, "graph_type", "knowledge") or "knowledge").strip().lower()
    return g if g in GRAPH_TYPES else "knowledge"


def _load_json(text: str | None) -> dict:
    try:
        data = json.loads(text or "{}")
    except (json.JSONDecodeError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def _learner_of_row(imp) -> dict:
    return params.normalize_learner_profile(
        _load_json(_col(imp, "learner_profile_json", "{}")), graph_type=None, strict=False
    )


def _limits_of_row(imp, graph_type: str) -> dict:
    return params.normalize_limits(
        _load_json(_col(imp, "limits_json", "{}")), graph_type, strict=False
    )


def _type_evidence_of_row(imp) -> dict:
    return _load_json(_col(imp, "type_evidence_json", "{}"))


def _type_evidence_payload(classification: dict | None) -> dict:
    """分类结果里需要长期保存的部分（依据、置信度、混合提示、备选类型）。"""
    c = classification if isinstance(classification, dict) else {}
    return {
        "confidence": c.get("confidence", 0),
        "evidence": c.get("evidence") or [],
        "mixed": bool(c.get("mixed")),
        "alternatives": c.get("alternatives") or [],
        "reason": c.get("reason") or "",
        "source": c.get("source") or "",
        "suggested_type": c.get("graph_type") or "",
    }


def _validate_graph_type(graph_type) -> str:
    g = str(graph_type or "").strip().lower()
    if g not in GRAPH_TYPES:
        raise BadInput(f"图类型只能是：{' / '.join(GRAPH_TYPE_LABELS[t] + '（' + t + '）' for t in GRAPH_TYPES)}")
    return g


def _ensure_map_type_for_import(conn, map_id: int, graph_type: str, type_source: str,
                                type_evidence: dict, learner_profile: dict, limits: dict, now: str) -> None:
    """一图一类型：空图或默认类型直接采用本次类型；已有内容且类型不同则拒绝。"""
    row = conn.execute(
        "SELECT id, graph_type, type_source FROM maps WHERE id = ?", (map_id,)
    ).fetchone()
    if row is None:
        raise NotFound("目标脑图不存在或已被删除")
    content_count = int(conn.execute(
        "SELECT (SELECT COUNT(*) FROM concepts WHERE map_id = ?) + (SELECT COUNT(*) FROM relations WHERE map_id = ?)",
        (map_id, map_id),
    ).fetchone()[0])
    cur_type = row["graph_type"] or "knowledge"
    if content_count == 0 or row["type_source"] == "default":
        conn.execute(
            "UPDATE maps SET graph_type = ?, type_source = ?, type_evidence_json = ?, learner_profile_json = ?, "
            "limits_json = ?, updated_at = ? WHERE id = ?",
            (graph_type, type_source, json.dumps(type_evidence, ensure_ascii=False),
             json.dumps(learner_profile, ensure_ascii=False), json.dumps(limits, ensure_ascii=False), now, map_id),
        )
        return
    if cur_type != graph_type:
        raise Conflict(
            f"目标脑图是「{GRAPH_TYPE_LABELS.get(cur_type, cur_type)}」类型，不能导入「{GRAPH_TYPE_LABELS.get(graph_type, graph_type)}」"
            "类型的内容；请新建脑图，或在简介页确认修改该脑图的类型后再试"
        )
    conn.execute(
        "UPDATE maps SET learner_profile_json = ?, limits_json = ?, updated_at = ? WHERE id = ?",
        (json.dumps(learner_profile, ensure_ascii=False), json.dumps(limits, ensure_ascii=False), now, map_id),
    )


# ---------------------------------------------------------------- 后台任务注册

def is_active(import_id: int) -> bool:
    with _ACTIVE_LOCK:
        return import_id in _ACTIVE


def active_import_ids() -> list[int]:
    with _ACTIVE_LOCK:
        return sorted(_ACTIVE)


def reconcile_stale_running() -> None:
    """把“状态还是 running/queued 但本进程没有在跑”的任务标成中断，保留已完成片段。"""
    active = set(active_import_ids())
    now = now_iso()
    with get_db() as conn:
        rows = conn.execute(
            "SELECT id, status, stage, chunk_done, chunk_total, updated_at FROM imports "
            "WHERE status IN ('queued', 'running')"
        ).fetchall()
        for row in rows:
            iid = row["id"]
            if iid in active:
                continue
            if row["status"] == "queued" and _age_seconds(row["updated_at"]) < 30:
                continue
            done, total = row["chunk_done"], row["chunk_total"]
            msg = (
                f"处理中断（服务重启或任务被终止）。已保留 {done}/{total} 个已完成片段，"
                "点击“继续处理”从断点接着抽取。"
            )
            conn.execute(
                "UPDATE imports SET status = 'failed', stage = 'interrupted', error = ?, updated_at = ? WHERE id = ?",
                (msg, now, iid),
            )


def _age_seconds(iso: str) -> float:
    try:
        dt = datetime.fromisoformat(iso)
        return max(0.0, (datetime.now().astimezone() - dt).total_seconds())
    except Exception:
        return 9999.0


def add_document_import(document_id: int, *, map_id: int | None = None,
                        new_map_title: str | None = None, folder_id: int | None = None,
                        prompt: str = "", graph_type: str | None = None,
                        learner_profile: dict | None = None, limits: dict | None = None,
                        type_source: str | None = None,
                        reasoning: str | None = None,
                        classification: dict | None = None) -> dict:
    """把文档库里已有的资料再导入到另一张脑图（同一文档 ↔ 多张脑图）。"""
    with get_db() as conn:
        if conn.execute("SELECT 1 FROM documents WHERE id = ?", (document_id,)).fetchone() is None:
            raise NotFound("文档不存在")
    return create_import_for_document(
        document_id, map_id=map_id, new_map_title=new_map_title, folder_id=folder_id,
        allow_existing=True, prompt=prompt, graph_type=graph_type, learner_profile=learner_profile,
        limits=limits, type_source=type_source, reasoning=reasoning,
        classification=classification,
    )


def mark_all_interrupted_on_startup() -> None:
    """服务启动时，把上次残留的 queued/running 导入统一标为中断（保留已完成片段）。"""
    now = now_iso()
    with get_db() as conn:
        rows = conn.execute(
            "SELECT id, chunk_done, chunk_total FROM imports WHERE status IN ('queued', 'running')"
        ).fetchall()
        for row in rows:
            conn.execute(
                "UPDATE imports SET status = 'failed', stage = 'interrupted', error = ?, updated_at = ? WHERE id = ?",
                (
                    f"处理中断（服务重启）。已保留 {row['chunk_done']}/{row['chunk_total']} 个已完成片段，"
                    "点击“继续处理”从断点接着抽取。",
                    now, row["id"],
                ),
            )


# ---------------------------------------------------------------- 创建导入

def _resolve_destination(conn, map_id: int | None, new_map_title: str | None, folder_id: int | None) -> int:
    if map_id is not None:
        row = conn.execute("SELECT id, deleted_at FROM maps WHERE id = ?", (map_id,)).fetchone()
        if row is None or row["deleted_at"]:
            raise NotFound("目标脑图不存在或已被删除")
        return int(map_id)
    title = (new_map_title or "").strip()
    if title:
        if folder_id is not None:
            if conn.execute("SELECT 1 FROM folders WHERE id = ?", (folder_id,)).fetchone() is None:
                raise NotFound("所属文件夹不存在")
        map_id = map_service._insert_map(conn, title, folder_id, "")
        map_store.ensure_history(conn, map_id)
        return map_id
    raise BadInput("请选择要导入到的脑图，或填写新建脑图的标题")


def _insert_import_row(conn, *, doc_id: int, map_id: int, kind: str = "import", status: str, stage: str,
                       prompt: str, meta: dict, graph_type: str, type_source: str, type_evidence: dict,
                       learner_profile: dict, limits: dict, now: str) -> int:
    cur = conn.execute(
        """INSERT INTO imports(document_id, map_id, kind, status, stage, chunk_total, chunk_done,
                               payload_json, meta_json, prompt, graph_type, type_source, type_evidence_json,
                               learner_profile_json, limits_json, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, 0, 0, '{}', ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (doc_id, map_id, kind, status, stage, json.dumps(meta, ensure_ascii=False), prompt, graph_type,
         type_source, json.dumps(type_evidence, ensure_ascii=False),
         json.dumps(learner_profile, ensure_ascii=False), json.dumps(limits, ensure_ascii=False), now, now),
    )
    return int(cur.lastrowid)


def _make_trace(import_id: int, map_id: int):
    """收集模型原始输出，稍后统一写入 ai_traces（stage / ref / raw_text），避免与外层事务死锁。"""
    buf: list[tuple[str, str, str]] = []

    def _trace(stage: str, ref: str, raw_text: str) -> None:
        buf.append((stage, ref, raw_text))

    def _flush() -> None:
        if not buf:
            return
        rows = [(map_id, import_id, stage, ref, raw_text, now_iso()) for stage, ref, raw_text in buf]
        buf.clear()
        try:
            with get_db() as conn:
                conn.executemany(
                    "INSERT INTO ai_traces(map_id, import_id, stage, ref, raw_text, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                    rows,
                )
        except Exception:
            pass

    return _trace, _flush


def _clean_reasoning(reasoning) -> str:
    """生成档位：off（默认）/ low / medium / high；非法值当作 off。"""
    lv = str(reasoning or "").strip().lower()
    return lv if lv in ("off", "low", "medium", "high") else "off"


def create_import(title: str, filename: str, text: str, *,
                  map_id: int | None = None, new_map_title: str | None = None,
                  folder_id: int | None = None, prompt: str = "",
                  graph_type: str | None = None, learner_profile: dict | None = None,
                  limits: dict | None = None, type_source: str | None = None,
                  reasoning: str | None = None,
                  classification: dict | None = None) -> dict:
    """创建导入任务。

    未带 graph_type：只做分类并返回 awaiting_type（不启动抽取，等用户确认类型后走 confirm-type）；
    带 graph_type：校验学习者参数与上限后直接排队启动。
    """
    text = (text or "").strip()
    if len(text) < 20:
        raise BadInput("文本太短（少于 20 个字符），没有可抽取的内容")
    if len(text) > MAX_TEXT_CHARS:
        raise BadInput(f"文本过长（超过 {MAX_TEXT_CHARS} 个字符），请拆分成更小的资料后导入")
    title = " ".join(str(title or "").split())[:80] or "未命名资料"
    prompt = _clean_prompt(prompt)
    now = now_iso()
    reasoning_level = _clean_reasoning(reasoning)
    with get_db() as conn:
        target_map = _resolve_destination(conn, map_id, new_map_title, folder_id)
        cur = conn.execute(
            "INSERT INTO documents(title, filename, raw_text, status, created_at) VALUES (?, ?, ?, 'pending', ?)",
            (title, filename or "", text, now),
        )
        doc_id = int(cur.lastrowid)
        if not graph_type:
            classification = classify_service.classify(title, text)
            gtype = _validate_graph_type(classification["graph_type"])
            profile = params.normalize_learner_profile(learner_profile or {}, graph_type=None, strict=False)
            lim = params.normalize_limits(limits, gtype, strict=False)
            tev = _type_evidence_payload(classification)
            meta: dict = {"classification": classification}
            if reasoning_level:
                meta["reasoning"] = reasoning_level
            import_id = _insert_import_row(
                conn, doc_id=doc_id, map_id=target_map, status="awaiting_type", stage="awaiting_type",
                prompt=prompt, meta=meta, graph_type=gtype, type_source="default", type_evidence=tev,
                learner_profile=profile, limits=lim, now=now,
            )
            return {
                "import_id": import_id, "document_id": doc_id, "map_id": target_map,
                "status": "awaiting_type", "classification": classification,
            }
        gtype = _validate_graph_type(graph_type)
        profile = params.normalize_learner_profile(learner_profile or {}, graph_type=gtype, strict=True)
        lim = params.normalize_limits(limits, gtype, strict=True)
        ts = type_source if type_source in ("user", "auto", "default") else "user"
        meta = {}
        cls = classification if isinstance(classification, dict) and classification.get("graph_type") else None
        if cls is None and ts == "auto":
            cls = classify_service.classify(title, text)
        if cls is not None:
            # 保留分类依据（含混合提示与自动识别建议）；用户改选类型时 type_source 仍记为 user
            tev = _type_evidence_payload(cls)
            meta["classification"] = cls
        else:
            tev = _type_evidence_payload({"graph_type": gtype, "source": "explicit"})
        if reasoning_level:
            meta["reasoning"] = reasoning_level
        _ensure_map_type_for_import(conn, target_map, gtype, ts, tev, profile, lim, now)
        import_id = _insert_import_row(
            conn, doc_id=doc_id, map_id=target_map, status="queued", stage="queued",
            prompt=prompt, meta=meta, graph_type=gtype, type_source=ts, type_evidence=tev,
            learner_profile=profile, limits=lim, now=now,
        )
    return {"import_id": import_id, "document_id": doc_id, "map_id": target_map,
            "status": "queued", "graph_type": gtype}


def create_import_for_document(document_id: int, *,
                               map_id: int | None = None, new_map_title: str | None = None,
                               folder_id: int | None = None, allow_existing: bool = True,
                               prompt: str = "", graph_type: str | None = None,
                               learner_profile: dict | None = None, limits: dict | None = None,
                               type_source: str | None = None,
                               reasoning: str | None = None,
                               classification: dict | None = None) -> dict:
    """把已有文档再导入到另一张脑图（文档 ↔ 脑图多对多）；同样遵守类型确认门禁。"""
    prompt = _clean_prompt(prompt)
    now = now_iso()
    reasoning_level = _clean_reasoning(reasoning)
    with get_db() as conn:
        doc = conn.execute("SELECT * FROM documents WHERE id = ?", (document_id,)).fetchone()
        if doc is None:
            raise NotFound("文档不存在")
        target_map = _resolve_destination(conn, map_id, new_map_title, folder_id)
        if allow_existing:
            exists = conn.execute(
                "SELECT 1 FROM imports WHERE document_id = ? AND map_id = ? "
                "AND status IN ('committed', 'awaiting_review', 'queued', 'running', 'paused_limit', 'awaiting_type')",
                (document_id, target_map),
            ).fetchone()
            if exists is not None:
                raise Conflict("这份资料已经在这张脑图里了")
        if not graph_type:
            classification = classify_service.classify(doc["title"], doc["raw_text"])
            gtype = _validate_graph_type(classification["graph_type"])
            profile = params.normalize_learner_profile(learner_profile or {}, graph_type=None, strict=False)
            lim = params.normalize_limits(limits, gtype, strict=False)
            tev = _type_evidence_payload(classification)
            meta: dict = {"classification": classification}
            if reasoning_level:
                meta["reasoning"] = reasoning_level
            import_id = _insert_import_row(
                conn, doc_id=document_id, map_id=target_map, status="awaiting_type", stage="awaiting_type",
                prompt=prompt, meta=meta, graph_type=gtype, type_source="default", type_evidence=tev,
                learner_profile=profile, limits=lim, now=now,
            )
            return {"import_id": import_id, "document_id": document_id, "map_id": target_map,
                    "status": "awaiting_type", "classification": classification}
        gtype = _validate_graph_type(graph_type)
        profile = params.normalize_learner_profile(learner_profile or {}, graph_type=gtype, strict=True)
        lim = params.normalize_limits(limits, gtype, strict=True)
        ts = type_source if type_source in ("user", "auto", "default") else "user"
        meta = {}
        cls = classification if isinstance(classification, dict) and classification.get("graph_type") else None
        if cls is None and ts == "auto":
            cls = classify_service.classify(doc["title"], doc["raw_text"])
        if cls is not None:
            tev = _type_evidence_payload(cls)
            meta["classification"] = cls
        else:
            tev = _type_evidence_payload({"graph_type": gtype, "source": "explicit"})
        if reasoning_level:
            meta["reasoning"] = reasoning_level
        _ensure_map_type_for_import(conn, target_map, gtype, ts, tev, profile, lim, now)
        import_id = _insert_import_row(
            conn, doc_id=document_id, map_id=target_map, status="queued", stage="queued",
            prompt=prompt, meta=meta, graph_type=gtype, type_source=ts, type_evidence=tev,
            learner_profile=profile, limits=lim, now=now,
        )
    return {"import_id": import_id, "document_id": document_id, "map_id": target_map,
            "status": "queued", "graph_type": gtype}


def create_regenerate(map_id: int, prompt: str = "", *, graph_type: str | None = None,
                      learner_profile: dict | None = None, limits: dict | None = None,
                      type_source: str | None = None, reasoning: str | None = None) -> dict:
    """为一整张脑图创建「重新生成」任务：重新抽取它关联的全部来源资料，审阅确认后整图替换。"""
    prompt = _clean_prompt(prompt)
    with get_db() as conn:
        map_row = conn.execute(
            "SELECT id, title, deleted_at, graph_type, type_source, type_evidence_json, "
            "learner_profile_json, limits_json FROM maps WHERE id = ?", (map_id,)
        ).fetchone()
        if map_row is None or map_row["deleted_at"]:
            raise NotFound("脑图不存在或已被删除")
        docs = [dict(r) for r in conn.execute(
            """SELECT d.id, d.title, length(d.raw_text) AS text_length
               FROM map_documents md JOIN documents d ON d.id = md.document_id
               WHERE md.map_id = ? ORDER BY md.added_at, d.id""",
            (map_id,),
        )]
        if not docs:
            raise BadInput("这张脑图还没有来源资料（可能是手动创建的），无法重新生成")
        pending = conn.execute(
            "SELECT id, status FROM imports WHERE map_id = ? AND kind = ? "
            "AND status IN ('queued', 'running', 'awaiting_review', 'paused_limit') ORDER BY id DESC LIMIT 1",
            (map_id, REGEN_KIND),
        ).fetchone()
        if pending is not None:
            if pending["status"] == "awaiting_review":
                raise Conflict("这张脑图已经有一份待审阅的重新生成结果，请先去审阅或放弃它")
            if pending["status"] == "paused_limit":
                raise Conflict("这张脑图有一次重新生成因上限暂停，请先追加继续或停止查看已生成部分")
            raise Conflict("这张脑图正在重新生成中，请等待完成")
        busy = conn.execute(
            "SELECT 1 FROM imports WHERE map_id = ? AND status IN ('queued', 'running') LIMIT 1", (map_id,)
        ).fetchone()
        if busy is not None:
            raise Conflict("这张脑图还有正在处理的导入任务，请等待完成后再重新生成")
        now = now_iso()
        doc_ids = [int(d["id"]) for d in docs]
        old_type = map_row["graph_type"] or "knowledge"
        gtype = _validate_graph_type(graph_type) if graph_type else _graph_type_of(map_row)
        raw_profile = learner_profile if learner_profile is not None else _load_json(map_row["learner_profile_json"])
        profile = params.normalize_learner_profile(raw_profile, graph_type=gtype, strict=True)
        raw_limits = limits if limits is not None else _load_json(map_row["limits_json"])
        lim = params.normalize_limits(raw_limits, gtype, strict=True)
        ts = type_source if type_source in ("user", "auto", "default") else (map_row["type_source"] or "default")
        if gtype != old_type:
            ts = "user"
            # 切换类型：清除钉住坐标（布局重算），不自动重新生成
            conn.execute("UPDATE concepts SET pos_x = NULL, pos_y = NULL WHERE map_id = ?", (map_id,))
        tev = _load_json(map_row["type_evidence_json"])
        conn.execute(
            "UPDATE maps SET graph_type = ?, type_source = ?, learner_profile_json = ?, limits_json = ?, "
            "updated_at = ? WHERE id = ?",
            (gtype, ts, json.dumps(profile, ensure_ascii=False), json.dumps(lim, ensure_ascii=False), now, map_id),
        )
        meta = {"doc_ids": doc_ids}
        reasoning_level = _clean_reasoning(reasoning)
        if reasoning_level:
            meta["reasoning"] = reasoning_level
        cur = conn.execute(
            """INSERT INTO imports(document_id, map_id, kind, status, stage, chunk_total, chunk_done,
                                   payload_json, meta_json, prompt, graph_type, type_source, type_evidence_json,
                                   learner_profile_json, limits_json, created_at, updated_at)
               VALUES (?, ?, ?, 'queued', 'queued', 0, 0, '{}', ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (doc_ids[0], map_id, REGEN_KIND, json.dumps(meta, ensure_ascii=False), prompt, gtype, ts,
             json.dumps(tev, ensure_ascii=False), json.dumps(profile, ensure_ascii=False),
             json.dumps(lim, ensure_ascii=False), now, now),
        )
        import_id = int(cur.lastrowid)
    return {
        "import_id": import_id,
        "map_id": map_id,
        "kind": REGEN_KIND,
        "graph_type": gtype,
        "document_ids": doc_ids,
        "document_count": len(doc_ids),
        "text_length": sum(int(d["text_length"] or 0) for d in docs),
    }


def confirm_type(import_id: int, *, graph_type: str, learner_profile: dict | None = None,
                 limits: dict | None = None, prompt: str | None = None,
                 reasoning: str | None = None) -> dict:
    """用户确认 / 修改分类结果后启动抽取：写入类型（来源 auto/user）、学习者参数、上限与题目信息。"""
    gtype = _validate_graph_type(graph_type)
    with get_db() as conn:
        imp = conn.execute("SELECT * FROM imports WHERE id = ?", (import_id,)).fetchone()
        if imp is None:
            raise NotFound("导入任务不存在")
        if imp["status"] != "awaiting_type":
            raise Conflict("这个导入当前不在等待确认类型状态（可能已启动、失败或已入库）")
        meta = _load_json(imp["meta_json"])
        classification = meta.get("classification") if isinstance(meta.get("classification"), dict) else {}
        suggested = str(classification.get("graph_type") or imp["graph_type"] or "knowledge").lower()
        tev = _load_json(imp["type_evidence_json"]) or _type_evidence_payload(classification)
        tev["suggested_type"] = suggested
        profile = params.normalize_learner_profile(
            learner_profile if learner_profile is not None else _load_json(imp["learner_profile_json"]),
            graph_type=gtype, strict=True,
        )
        lim = params.normalize_limits(
            limits if limits is not None else _load_json(imp["limits_json"]), gtype, strict=True
        )
        ts = "auto" if gtype == suggested else "user"
        map_id = int(imp["map_id"])
        now = now_iso()
        _ensure_map_type_for_import(conn, map_id, gtype, ts, tev, profile, lim, now)
        if reasoning is not None:
            rl = _clean_reasoning(reasoning)
            if rl:
                meta["reasoning"] = rl
            else:
                meta.pop("reasoning", None)
        new_prompt = _clean_prompt(prompt) if prompt is not None else (imp["prompt"] or "")
        conn.execute(
            """UPDATE imports SET graph_type = ?, type_source = ?, type_evidence_json = ?, learner_profile_json = ?,
                                  limits_json = ?, prompt = ?, meta_json = ?, status = 'queued', stage = 'queued',
                                  error = NULL, updated_at = ? WHERE id = ?""",
            (gtype, ts, json.dumps(tev, ensure_ascii=False), json.dumps(profile, ensure_ascii=False),
             json.dumps(lim, ensure_ascii=False), new_prompt, json.dumps(meta, ensure_ascii=False), now, import_id),
        )
    return get_import_bundle(import_id)


def _regen_plan(conn, doc_ids: list[int]) -> list[dict]:
    """把多份来源资料铺平成一条确定性的分片计划（全局 chunk_index = 列表下标）。"""
    plan: list[dict] = []
    for did in doc_ids:
        doc = conn.execute("SELECT id, title, raw_text FROM documents WHERE id = ?", (did,)).fetchone()
        if doc is None:
            continue
        chunks = extraction.split_document(doc["raw_text"])
        total = len(chunks)
        for i, chunk in enumerate(chunks):
            plan.append({
                "doc_id": int(doc["id"]),
                "doc_title": doc["title"],
                "chunk": chunk,
                "index": i + 1,
                "total": total,
            })
    return plan


# ---------------------------------------------------------------- 后台执行

def run_import_job(import_id: int) -> None:
    with _ACTIVE_LOCK:
        if import_id in _ACTIVE:
            return
        _ACTIVE.add(import_id)
    try:
        _run(import_id)
    finally:
        with _ACTIVE_LOCK:
            _ACTIVE.discard(import_id)


def _fail(import_id: int, message: str, stage: str = "failed", meta: dict | None = None) -> None:
    with get_db() as conn:
        conn.execute(
            "UPDATE imports SET status = 'failed', stage = ?, error = ?, meta_json = ?, updated_at = ? WHERE id = ?",
            (stage, message[:500], json.dumps(meta or {}, ensure_ascii=False), now_iso(), import_id),
        )


def _merge_regenerate(plan: list[dict], payload_by_index: dict[int, dict],
                      graph_type: str = "knowledge") -> dict:
    """重新生成的合并：按资料分组各自合并，再跨资料合并；同时记录每份资料贡献了哪些概念/关系（provenance）。"""
    doc_order: list[int] = []
    doc_titles: dict[int, str] = {}
    doc_payloads: dict[int, list[dict]] = {}
    for idx, item in enumerate(plan):
        did = item["doc_id"]
        if did not in doc_payloads:
            doc_payloads[did] = []
            doc_order.append(did)
            doc_titles[did] = item["doc_title"]
        payload = payload_by_index.get(idx)
        if payload is not None:
            doc_payloads[did].append(payload)
    per_doc: list[dict] = []
    docs_meta: list[dict] = []
    for did in doc_order:
        doc_merged = extraction.merge_chunk_payloads(doc_payloads.get(did, []), graph_type)
        per_doc.append(doc_merged)
        docs_meta.append({
            "document_id": did,
            "title": doc_titles[did],
            "concepts": [c["name"] for c in doc_merged["concepts"]],
            "relations": [[r["source"], r["target"], r["type"]] for r in doc_merged["relations"]],
        })
    merged = extraction.merge_chunk_payloads(per_doc, graph_type)
    merged["provenance"] = {"docs": docs_meta}
    return merged


def _count_done_concepts(import_id: int) -> int:
    """已完成片段里去重后的概念数（用于规模上限检查）。"""
    try:
        with get_db() as conn:
            rows = conn.execute(
                "SELECT payload_json FROM import_chunks WHERE import_id = ? AND status = 'done'", (import_id,)
            ).fetchall()
        keys: set[str] = set()
        for r in rows:
            try:
                payload = json.loads(r["payload_json"] or "{}")
            except json.JSONDecodeError:
                continue
            for c in payload.get("concepts") or []:
                if isinstance(c, dict) and c.get("name"):
                    keys.add(extraction.norm_key(str(c["name"])))
        return len(keys)
    except Exception:
        return 0


def _make_budget(import_id: int, graph_type: str) -> llm.Budget:
    with get_db() as conn:
        row = conn.execute("SELECT limits_json, meta_json FROM imports WHERE id = ?", (import_id,)).fetchone()
    lim = params.normalize_limits(_load_json(row["limits_json"] if row else "{}"), graph_type, strict=False)
    meta = _load_json(row["meta_json"] if row else "{}")
    usage = meta.get("usage") if isinstance(meta.get("usage"), dict) else {}
    spent_base = float(usage.get("cost", 0.0) or 0.0)
    return llm.Budget(
        max_cost=lim["max_cost"], max_nodes=lim["max_nodes"], spent_base=spent_base,
        node_counter=lambda: _count_done_concepts(import_id), expected_completion=1200,
    )


def _merge_meta(import_id: int, updates: dict) -> None:
    """合并更新 imports.meta_json 的若干键（不清掉其他键，如 usage / skeleton）。"""
    try:
        with get_db() as conn:
            row = conn.execute("SELECT meta_json FROM imports WHERE id = ?", (import_id,)).fetchone()
            if row is None:
                return
            meta = _load_json(row["meta_json"])
            meta.update(updates)
            conn.execute(
                "UPDATE imports SET meta_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(meta, ensure_ascii=False), now_iso(), import_id),
            )
    except Exception:
        pass


def _run(import_id: int) -> None:
    """后台任务入口：包一层用量收集与费用/规模预算；触线暂停（不发起下一次调用、不截断数据）。"""
    llm.start_usage()
    with get_db() as conn:
        row = conn.execute("SELECT graph_type FROM imports WHERE id = ?", (import_id,)).fetchone()
    gtype = _graph_type_of(row) if row is not None else "knowledge"
    budget = _make_budget(import_id, gtype)
    llm.set_budget(budget)
    paused_info: dict | None = None
    try:
        _run_inner(import_id)
    except llm.BudgetExceeded as exc:
        paused_info = exc.info
    finally:
        llm.clear_budget()
        used = llm.stop_usage()
        if used.get("calls"):
            _save_usage(import_id, used)
    if paused_info is not None:
        _mark_paused(import_id, paused_info)


def _save_usage(import_id: int, used: dict) -> None:
    """把一次运行的模型用量累加到 imports.meta_json.usage（续传/重试会继续累加）。"""
    try:
        with get_db() as conn:
            row = conn.execute("SELECT meta_json FROM imports WHERE id = ?", (import_id,)).fetchone()
            if row is None:
                return
            meta = _load_json(row["meta_json"])
            prev = meta.get("usage") if isinstance(meta.get("usage"), dict) else {}
            merged = {
                "calls": int(prev.get("calls", 0) or 0) + int(used.get("calls", 0) or 0),
                "prompt_tokens": int(prev.get("prompt_tokens", 0) or 0) + int(used.get("prompt_tokens", 0) or 0),
                "completion_tokens": int(prev.get("completion_tokens", 0) or 0) + int(used.get("completion_tokens", 0) or 0),
                "reasoning_tokens": int(prev.get("reasoning_tokens", 0) or 0) + int(used.get("reasoning_tokens", 0) or 0),
                "cached_tokens": int(prev.get("cached_tokens", 0) or 0) + int(used.get("cached_tokens", 0) or 0),
                "cost": round(float(prev.get("cost", 0.0) or 0) + float(used.get("cost", 0.0) or 0), 6),
                "reasoning_applied": bool(prev.get("reasoning_applied", True)) and bool(used.get("reasoning_applied", True)),
            }
            meta["usage"] = merged
            conn.execute("UPDATE imports SET meta_json = ? WHERE id = ?", (json.dumps(meta, ensure_ascii=False), import_id))
    except Exception:
        pass


def _mark_paused(import_id: int, info: dict) -> None:
    """触线暂停：写 status=paused_limit 与 meta.pause（记录原因 / 已用 / 上限 / 进度），等待用户决定。"""
    with get_db() as conn:
        row = conn.execute(
            "SELECT meta_json, chunk_done, chunk_total, graph_type, limits_json FROM imports WHERE id = ?", (import_id,)
        ).fetchone()
        if row is None:
            return
        meta = _load_json(row["meta_json"])
        usage = meta.get("usage") if isinstance(meta.get("usage"), dict) else {}
        lim = params.normalize_limits(_load_json(row["limits_json"]), _graph_type_of(row), strict=False)
        done = int(row["chunk_done"] or 0)
        total = int(row["chunk_total"] or 0)
        reason = info.get("reason") or "cost"
        pause = {
            "reason": reason,
            "spent": round(float(usage.get("cost", info.get("spent", 0.0)) or 0.0), 4),
            "cap": info.get("cap"),
            "max_cost": lim["max_cost"],
            "max_nodes": lim["max_nodes"],
            "nodes": int(info.get("nodes") or _count_done_concepts(import_id)),
            "estimated": info.get("estimated"),
            "done": done,
            "total": total,
            "message": info.get("message") or "已达到生成上限",
        }
        meta["pause"] = pause
        msg = (
            f"已达到生成上限（{pause['message']}），已生成 {done}/{total} 段并暂停；"
            "可追加继续，或停止并查看已生成部分（不会静默截断）。"
        )
        conn.execute(
            "UPDATE imports SET status = 'paused_limit', stage = 'paused_limit', error = ?, meta_json = ?, "
            "updated_at = ? WHERE id = ?",
            (msg[:500], json.dumps(meta, ensure_ascii=False), now_iso(), import_id),
        )


def _run_inner(import_id: int) -> None:
    conn = get_conn()
    try:
        imp = conn.execute("SELECT * FROM imports WHERE id = ?", (import_id,)).fetchone()
        if imp is None:
            return
        kind = _kind_of(imp)
        meta = _load_json(imp["meta_json"])
        gtype = _graph_type_of(imp)
        profile = _learner_of_row(imp)
        doc = None
        doc_ids: list[int] = []
        if kind == REGEN_KIND:
            doc_ids = [int(x) for x in (meta.get("doc_ids") or [])]
        else:
            doc = conn.execute("SELECT * FROM documents WHERE id = ?", (imp["document_id"],)).fetchone()
        map_row = conn.execute("SELECT id, title, deleted_at FROM maps WHERE id = ?", (imp["map_id"],)).fetchone()
    finally:
        conn.close()
    if map_row is None or map_row["deleted_at"] or (kind != REGEN_KIND and doc is None):
        _fail(import_id, "目标脑图或资料已被删除，无法继续处理")
        return
    if imp["status"] not in ("queued", "running", "failed"):
        return

    keep_meta: dict = {}
    if kind == REGEN_KIND:
        keep_meta["doc_ids"] = doc_ids
    for key in ("classification", "reasoning", "usage", "last_pause"):
        if key in meta:
            keep_meta[key] = meta[key]
    plan: list[dict] = []
    chunks: list[str] = []
    if kind == REGEN_KIND:
        with get_db() as conn:
            plan = _regen_plan(conn, doc_ids)
        total = len(plan)
        if total == 0:
            _fail(import_id, "这张脑图的来源资料已不存在或没有可抽取的文本内容")
            return
    else:
        chunks = extraction.split_document(doc["raw_text"])
        total = len(chunks)
        if total == 0:
            _fail(import_id, "文档没有可抽取的文本内容")
            return

    extra_prompt = _clean_prompt(imp["prompt"]) if "prompt" in imp.keys() else ""
    reasoning_level = _clean_reasoning(meta.get("reasoning"))
    reasoning_arg = reasoning_level if reasoning_level != "off" else None
    trace, flush_trace = _make_trace(import_id, int(imp["map_id"]))
    # 问题图 v0.7：分题分问 → 逐问求解 → 合并共享知识 → 校验 → 质检修复（不走逐段检查点）
    if gtype == "question":
        try:
            with get_db() as conn:
                conn.execute(
                    "UPDATE imports SET status = 'running', stage = 'extracting', error = NULL, updated_at = ? WHERE id = ?",
                    (now_iso(), import_id),
                )
            if kind == REGEN_KIND:
                q_title = map_row["title"] or "题目"
                q_text = "\n\n".join(item["chunk"] for item in plan if item.get("chunk"))
            else:
                q_title = doc["title"] or "题目"
                q_text = doc["raw_text"] or ""
            q_payload = extraction.extract_question_document(
                q_title, q_text, prompt=extra_prompt, learner_profile=profile,
                reasoning=reasoning_arg, trace=trace,
            )
            q_payload["graph_type"] = "question"
            flush_trace()
            with get_db() as conn:
                conn.execute(
                    "UPDATE imports SET status = 'awaiting_review', stage = 'awaiting_review', error = NULL, "
                    "payload_json = ?, chunk_total = 1, chunk_done = 1, updated_at = ? WHERE id = ?",
                    (json.dumps(q_payload, ensure_ascii=False), now_iso(), import_id),
                )
        except llm.BudgetExceeded:
            raise
        except Exception as exc:
            _fail(import_id, str(exc) or "问题图生成失败")
        return
    # 第一阶段：整篇骨架（分类型规划）；失败不致命，降级为直接逐段抽取
    skeleton = meta.get("skeleton") if isinstance(meta.get("skeleton"), dict) else None
    if not skeleton:
        try:
            if kind == REGEN_KIND:
                skel_sources = [(item["doc_title"], item["chunk"]) for item in plan]
            else:
                skel_sources = [(doc["title"], chunk) for chunk in chunks]
            skeleton = extraction.extract_skeleton(
                skel_sources, prompt=extra_prompt, graph_type=gtype, learner_profile=profile,
                reasoning=reasoning_arg, trace=trace,
            )
            keep_meta["skeleton"] = skeleton
        except llm.BudgetExceeded:
            raise
        except Exception:
            skeleton = None

    with get_db() as conn:
        row = conn.execute("SELECT chunk_total FROM imports WHERE id = ?", (import_id,)).fetchone()
        # 分块配置变化导致片段数变化时，旧检查点不可复用
        if row is not None and row["chunk_total"] not in (0, total):
            conn.execute("DELETE FROM import_chunks WHERE import_id = ?", (import_id,))
            conn.execute("UPDATE imports SET chunk_done = 0 WHERE id = ?", (import_id,))
        conn.execute(
            "UPDATE imports SET status = 'running', stage = 'extracting', error = NULL, chunk_total = ?, "
            "meta_json = ?, updated_at = ? WHERE id = ?",
            (total, json.dumps(keep_meta, ensure_ascii=False), now_iso(), import_id),
        )
        done_rows = {
            int(r["chunk_index"]) for r in conn.execute(
                "SELECT chunk_index FROM import_chunks WHERE import_id = ? AND status = 'done'", (import_id,)
            )
        }
        done_count = len([i for i in done_rows if i < total])
        conn.execute(
            "UPDATE imports SET chunk_done = ?, updated_at = ? WHERE id = ?", (done_count, now_iso(), import_id)
        )

    for idx in range(total):
        if idx in done_rows:
            continue
        try:
            if kind == REGEN_KIND:
                item = plan[idx]
                payload = extraction.extract_chunk(
                    item["doc_title"], item["chunk"], item["index"], item["total"],
                    prompt=extra_prompt, skeleton=skeleton, graph_type=gtype, learner_profile=profile,
                    reasoning=reasoning_arg, trace=trace,
                )
            else:
                payload = extraction.extract_chunk(
                    doc["title"], chunks[idx], idx + 1, total, prompt=extra_prompt, skeleton=skeleton,
                    graph_type=gtype, learner_profile=profile, reasoning=reasoning_arg, trace=trace,
                )
        except llm.BudgetExceeded:
            raise
        except Exception as exc:  # LLMError / 网络 / 解析失败
            message = str(exc) or exc.__class__.__name__
            _fail(
                import_id,
                f"第 {idx + 1}/{total} 段处理失败：{message}。已完成的片段已保存，可点击“继续处理”。",
                stage="failed",
                meta={**keep_meta, "failed_chunk": idx, "chunk_done": len(done_rows), "chunk_total": total},
            )
            return
        with get_db() as conn:
            conn.execute(
                """INSERT INTO import_chunks(import_id, chunk_index, payload_json, status, error, updated_at)
                   VALUES (?, ?, ?, 'done', NULL, ?)
                   ON CONFLICT(import_id, chunk_index) DO UPDATE SET
                       payload_json = excluded.payload_json, status = 'done', error = NULL,
                       updated_at = excluded.updated_at""",
                (import_id, idx, json.dumps(payload, ensure_ascii=False), now_iso()),
            )
            done_rows.add(idx)
            conn.execute(
                "UPDATE imports SET chunk_done = ?, stage = 'extracting', updated_at = ? WHERE id = ?",
                (len([i for i in done_rows if i < total]), now_iso(), import_id),
            )
        # 调用后按实际用量 / 概念数检查上限：触线立即暂停，不发起下一次调用
        budget = llm.current_budget()
        if budget is not None:
            nodes = _count_done_concepts(import_id)
            if budget.max_nodes is not None and nodes > budget.max_nodes:
                raise llm.BudgetExceeded({
                    "reason": "nodes", "nodes": nodes, "cap": budget.max_nodes,
                    "message": f"概念数已超过上限（{nodes}/{budget.max_nodes}）",
                })
            if budget.spent > budget.max_cost:
                raise llm.BudgetExceeded({
                    "reason": "cost", "spent": round(budget.spent, 4), "cap": budget.max_cost,
                    "message": f"费用已超过上限（已用 ¥{budget.spent:.4f}，上限 ¥{budget.max_cost:.4f}）",
                })

    # 全部片段完成 → 确定性合并 / 整合 / 分类型校验
    try:
        with get_db() as conn:
            conn.execute("UPDATE imports SET stage = 'merging', updated_at = ? WHERE id = ?", (now_iso(), import_id))
            rows = conn.execute(
                "SELECT chunk_index, payload_json FROM import_chunks WHERE import_id = ? AND status = 'done' ORDER BY chunk_index",
                (import_id,),
            ).fetchall()
            payload_by_index: dict[int, dict] = {}
            for r in rows:
                try:
                    payload_by_index[int(r["chunk_index"])] = json.loads(r["payload_json"])
                except json.JSONDecodeError:
                    continue
            if kind == REGEN_KIND:
                merged = _merge_regenerate(plan, payload_by_index, gtype)
            else:
                merged = extraction.merge_chunk_payloads(
                    [payload_by_index[k] for k in sorted(payload_by_index)], gtype
                )
            # 骨架入口兜底：即使整合失败或没给出入口，也保留骨架规划的入口（必须落在概念里）
            merged["entry"] = extraction.skeleton_entry_in(merged, skeleton, gtype)
            # 第三阶段：全局整合（分组 / 主干 / 边界 / 合并过细概念 / 补跨段关系 / 删冗余）；失败不致命
            if merged.get("concepts"):
                try:
                    merged = extraction.consolidate_payload(
                        merged,
                        title=(map_row["title"] or "") if kind == REGEN_KIND else (doc["title"] or ""),
                        prompt=extra_prompt, graph_type=gtype, learner_profile=profile,
                        reasoning=reasoning_arg, trace=trace,
                    )
                except llm.BudgetExceeded:
                    raise
                except Exception as exc:
                    merged["warnings"] = list(merged.get("warnings") or []) + [
                        f"全局整合未完成（{exc}），已保留分段抽取结果。"
                    ]
            merged = extraction.validate_payload(merged, gtype, profile)
            issues = extraction.quality_check(merged, gtype)
            merged["quality_issues"] = issues
            if issues:
                repaired = extraction.repair_payload(
                    merged, issues, title=(map_row["title"] or "") if kind == REGEN_KIND else (doc["title"] or ""),
                    prompt=extra_prompt, graph_type=gtype, learner_profile=profile,
                    reasoning=reasoning_arg, trace=trace,
                )
                if repaired.get("repair", {}).get("fixed"):
                    merged = repaired
                    remaining = extraction.quality_check(merged, gtype)
                    merged["quality_issues"] = remaining
                    if remaining:
                        merged["warnings"] = list(merged.get("warnings") or []) + [
                            f"自动修复后仍有 {len(remaining)} 个质检问题未解决，已保留在 quality_issues 中待审阅。"
                        ]
            merged["graph_type"] = gtype
            if not merged["concepts"]:
                raise RuntimeError("未能从文档中抽取到任何概念，请检查文档内容或模型配置后重试")
            conn.execute(
                "UPDATE imports SET status = 'awaiting_review', stage = 'awaiting_review', error = NULL, "
                "payload_json = ?, chunk_done = ?, chunk_total = ?, updated_at = ? WHERE id = ?",
                (json.dumps(merged, ensure_ascii=False), total, total, now_iso(), import_id),
            )
        flush_trace()
    except llm.BudgetExceeded:
        flush_trace()
        raise
    except Exception as exc:
        flush_trace()
        _fail(import_id, str(exc) or "合并抽取结果失败")
        return



def resume_limit(import_id: int, *, extra_cost=None, extra_nodes=None, stop: bool = False) -> dict:
    """因上限暂停后的两种选择：追加并继续（extra_cost / extra_nodes），或停止并查看已生成部分（stop=True）。"""
    with get_db() as conn:
        row = conn.execute("SELECT * FROM imports WHERE id = ?", (import_id,)).fetchone()
        if row is None:
            raise NotFound("导入任务不存在")
        if is_active(import_id) or row["status"] == "running":
            raise Conflict("这个导入正在处理中，请稍候")
        if row["status"] != "paused_limit":
            raise Conflict("这个导入当前没有因上限暂停")
        kind = _kind_of(row)
        gtype = _graph_type_of(row)
        meta = _load_json(row["meta_json"])
        lim = params.normalize_limits(_load_json(row["limits_json"]), gtype, strict=False)
        total = int(row["chunk_total"] or 0)
        done_rows = {
            int(r["chunk_index"]) for r in conn.execute(
                "SELECT chunk_index FROM import_chunks WHERE import_id = ? AND status = 'done'", (import_id,)
            )
        }
        if stop:
            if not done_rows:
                raise BadInput("还没有已完成的片段，无法查看已生成部分；请追加上限继续，或放弃该任务")
            payload_rows = conn.execute(
                "SELECT chunk_index, payload_json FROM import_chunks WHERE import_id = ? AND status = 'done' ORDER BY chunk_index",
                (import_id,),
            ).fetchall()
            payload_by_index: dict[int, dict] = {}
            for r in payload_rows:
                try:
                    payload_by_index[int(r["chunk_index"])] = json.loads(r["payload_json"])
                except json.JSONDecodeError:
                    continue
            plan: list[dict] = []
            if kind == REGEN_KIND:
                doc_ids = [int(x) for x in (meta.get("doc_ids") or [])]
                plan = _regen_plan(conn, doc_ids)
                merged = _merge_regenerate(plan, payload_by_index, gtype)
            else:
                merged = extraction.merge_chunk_payloads(
                    [payload_by_index[k] for k in sorted(payload_by_index)], gtype
                )
            skeleton = meta.get("skeleton") if isinstance(meta.get("skeleton"), dict) else None
            merged["entry"] = extraction.skeleton_entry_in(merged, skeleton, gtype)
            profile = _learner_of_row(row)
            merged = extraction.validate_payload(merged, gtype, profile)
            merged["graph_type"] = gtype
            merged["incomplete"] = True
            merged["warnings"] = list(merged.get("warnings") or []) + [
                f"因达到上限提前结束：仅使用已完成的 {len(done_rows)}/{total} 个片段生成，"
                "未执行全局整合，结果可能不完整。"
            ]
            fragments: list[dict] = []
            for idx in range(total):
                if idx in done_rows:
                    continue
                frag = {"index": idx, "index_1based": idx + 1}
                if kind == REGEN_KIND and idx < len(plan):
                    item = plan[idx]
                    frag.update({"document_id": item["doc_id"], "title": item["doc_title"],
                                 "chunk_in_doc": item["index"]})
                fragments.append(frag)
            meta["incomplete_fragments"] = fragments
            pause = meta.get("pause") if isinstance(meta.get("pause"), dict) else {}
            pause["stopped"] = True
            meta["pause"] = pause
            conn.execute(
                "UPDATE imports SET status = 'awaiting_review', stage = 'awaiting_review', error = NULL, "
                "payload_json = ?, meta_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(merged, ensure_ascii=False), json.dumps(meta, ensure_ascii=False), now_iso(), import_id),
            )
            # 先提交再读 bundle（否则新连接看不到刚写入的 awaiting_review 状态）
            conn.commit()
            return get_import_bundle(import_id)
        try:
            add_cost = float(extra_cost or 0)
            add_nodes = int(extra_nodes or 0)
        except (TypeError, ValueError):
            raise BadInput("追加的上限必须是数字")
        if add_cost < 0 or add_nodes < 0:
            raise BadInput("追加的上限不能为负数")
        if add_cost <= 0 and add_nodes <= 0:
            raise BadInput("请填写要追加的费用上限或概念数上限（至少一项大于 0）")
        lim["max_cost"] = round(lim["max_cost"] + add_cost, 6)
        lim["max_nodes"] = lim["max_nodes"] + add_nodes
        pause = meta.get("pause") if isinstance(meta.get("pause"), dict) else {}
        if pause:
            meta["last_pause"] = pause
        meta.pop("pause", None)
        now = now_iso()
        conn.execute(
            "UPDATE imports SET limits_json = ?, meta_json = ?, status = 'queued', stage = 'queued', error = NULL, "
            "updated_at = ? WHERE id = ?",
            (json.dumps(lim, ensure_ascii=False), json.dumps(meta, ensure_ascii=False), now, import_id),
        )
        conn.execute(
            "UPDATE maps SET limits_json = ?, updated_at = ? WHERE id = ?",
            (json.dumps(lim, ensure_ascii=False), now, row["map_id"]),
        )
    return get_import_bundle(import_id)


def resume_import(import_id: int) -> dict:
    """把失败/中断的导入重新排入队列（只补做未完成片段）。"""
    with get_db() as conn:
        row = conn.execute("SELECT * FROM imports WHERE id = ?", (import_id,)).fetchone()
        if row is None:
            raise NotFound("导入任务不存在")
        if is_active(import_id) or row["status"] == "running":
            raise Conflict("这个导入正在处理中，请稍候")
        if row["status"] in ("awaiting_review", "committed"):
            raise Conflict("这个导入已经处理完成，无需继续")
        if row["status"] == "awaiting_type":
            raise Conflict("这个导入还没有确认图类型，请先确认类型再开始生成")
        if row["status"] == "paused_limit":
            raise Conflict("这个导入因达到生成上限已暂停，请追加继续或停止并查看已生成部分")
        conn.execute(
            "UPDATE imports SET status = 'queued', stage = 'queued', error = NULL, updated_at = ? WHERE id = ?",
            (now_iso(), import_id),
        )
    return get_import_bundle(import_id)


def retry_import(import_id: int) -> dict:
    """清空检查点，从头重新抽取。"""
    with get_db() as conn:
        row = conn.execute("SELECT * FROM imports WHERE id = ?", (import_id,)).fetchone()
        if row is None:
            raise NotFound("导入任务不存在")
        if is_active(import_id) or row["status"] == "running":
            raise Conflict("这个导入正在处理中，请稍候")
        if row["status"] in ("awaiting_review", "committed"):
            raise Conflict("这个导入已经处理完成，无需重新抽取")
        if row["status"] == "awaiting_type":
            raise Conflict("这个导入还没有确认图类型，请先确认类型再开始生成")
        if row["status"] == "paused_limit":
            raise Conflict("这个导入因达到生成上限已暂停，请追加继续或停止并查看已生成部分")
        keep_meta: dict = {}
        if _kind_of(row) == REGEN_KIND:
            keep_meta = {"doc_ids": _load_json(row["meta_json"]).get("doc_ids") or []}
        conn.execute("DELETE FROM import_chunks WHERE import_id = ?", (import_id,))
        conn.execute(
            """UPDATE imports SET status = 'queued', stage = 'queued', error = NULL, chunk_done = 0,
                                  chunk_total = 0, payload_json = '{}', meta_json = ?, updated_at = ?
               WHERE id = ?""",
            (json.dumps(keep_meta, ensure_ascii=False), now_iso(), import_id),
        )
    return get_import_bundle(import_id)


# ---------------------------------------------------------------- 查询导入

def get_import_bundle(import_id: int) -> dict:
    if not is_active(import_id):
        with get_db() as conn:
            row = conn.execute(
                "SELECT status, updated_at, chunk_done, chunk_total FROM imports WHERE id = ?", (import_id,)
            ).fetchone()
            if row is not None and row["status"] in ("queued", "running"):
                stale = row["status"] == "running" or _age_seconds(row["updated_at"]) >= 30
                if stale:
                    conn.execute(
                        "UPDATE imports SET status = 'failed', stage = 'interrupted', error = ?, updated_at = ? WHERE id = ?",
                        (
                            f"处理中断（服务重启或任务被终止）。已保留 {row['chunk_done']}/{row['chunk_total']} 个已完成片段，"
                            "点击“继续处理”从断点接着抽取。",
                            now_iso(), import_id,
                        ),
                    )
    with get_db() as conn:
        row = conn.execute(
            """SELECT i.*, d.title AS doc_title, d.filename AS doc_filename, length(d.raw_text) AS text_length,
                      m.title AS map_title, m.deleted_at AS map_deleted_at
               FROM imports i
               JOIN documents d ON d.id = i.document_id
               JOIN maps m ON m.id = i.map_id
               WHERE i.id = ?""",
            (import_id,),
        ).fetchone()
        if row is None:
            raise NotFound("导入任务不存在")
        payload = {}
        try:
            payload = json.loads(row["payload_json"] or "{}")
        except json.JSONDecodeError:
            payload = {}
        meta = _load_json(row["meta_json"])
        status, stage = row["status"], row["stage"]
        kind = _kind_of(row)
        is_regen = kind == REGEN_KIND
        title = REGEN_TITLE if is_regen else row["doc_title"]
        filename = "" if is_regen else row["doc_filename"]
        doc_ids = [int(x) for x in (meta.get("doc_ids") or [])] if is_regen else [row["document_id"]]
        if is_regen:
            text_length = 0
            if doc_ids:
                placeholders = ",".join("?" for _ in doc_ids)
                text_length = int(conn.execute(
                    f"SELECT COALESCE(SUM(length(raw_text)), 0) FROM documents WHERE id IN ({placeholders})",
                    tuple(doc_ids),
                ).fetchone()[0])
        else:
            text_length = row["text_length"]
        gtype = _graph_type_of(row)
        show_payload = status in ("awaiting_review", "committed")
        classification = meta.get("classification") if isinstance(meta.get("classification"), dict) else None
        pause = meta.get("pause") if isinstance(meta.get("pause"), dict) else None
        return {
            "id": row["id"],
            "document_id": row["document_id"],
            "map_id": row["map_id"],
            "kind": kind,
            "document_ids": doc_ids,
            "map_title": row["map_title"],
            "title": title,
            "filename": filename,
            "text_length": text_length,
            "prompt": row["prompt"] or "",
            "status": status,
            "stage": stage,
            "error": row["error"],
            "chunk_done": row["chunk_done"],
            "chunk_total": row["chunk_total"],
            "meta": meta,
            "graph_type": gtype,
            "graph_type_label": GRAPH_TYPE_LABELS.get(gtype, gtype),
            "type_source": _col(row, "type_source", "default") or "default",
            "type_evidence": _type_evidence_of_row(row),
            "classification": classification,
            "learner_profile": _learner_of_row(row),
            "limits": _limits_of_row(row, gtype),
            "incomplete": bool(payload.get("incomplete")) if show_payload else False,
            "incomplete_fragments": (meta.get("incomplete_fragments") or []) if show_payload else [],
            "pause": pause,
            "reasoning": meta.get("reasoning") or "off",
            "concepts": payload.get("concepts", []) if show_payload else [],
            "relations": payload.get("relations", []) if show_payload else [],
            "groups": payload.get("groups", []) if show_payload else [],
            "entry": payload.get("entry", "") if show_payload else "",
            "warnings": payload.get("warnings", []) if show_payload else [],
            "quality_issues": payload.get("quality_issues", []) if show_payload else [],
            "review_notes": payload.get("review_notes", []) if show_payload else [],
            "review_suggestions": payload.get("review_suggestions", []) if show_payload else [],
            "repair": payload.get("repair") if show_payload else None,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "can_resume": status == "failed",
            "can_retry": status == "failed",
            "can_confirm_type": status == "awaiting_type",
            "can_resume_limit": status == "paused_limit",
            "map_deleted": bool(row["map_deleted_at"]),
        }


# ---------------------------------------------------------------- 审阅确认 / 放弃

def _apply_payload_groups(conn, map_id: int, payload: dict, selected: dict, resolve, now: str,
                          *, replace_existing: bool = False) -> tuple[int, int]:
    """把提案里的 AI 分组与入口概念落到 map_groups / concepts.group_id / maps.entry_concept_id。

    - 已有同名分组会复用；已有手动分组（group_id 非空）的概念不覆盖（replace_existing=True 时全图重建）。
    - 每个分组优先用入口概念当枢纽，否则用组内度数最高的概念；入口所在分组排在最前。
    """
    groups_payload = [g for g in (payload.get("groups") or []) if isinstance(g, dict)]
    order: list[str] = []
    for g in groups_payload:
        name = extraction._clean_group(g.get("name"))
        if name and name not in order:
            order.append(name)
    group_of: dict[str, str] = {}
    for item in selected.get("concepts") or []:
        if not isinstance(item, dict):
            continue
        cid = resolve(str(item.get("name") or ""))
        if cid is None:
            continue
        gname = extraction._clean_group(item.get("group"))
        if not gname:
            continue
        if gname not in order:
            order.append(gname)
        group_of[str(cid)] = gname
    if not group_of:
        return 0, 0
    entry_name = str(payload.get("entry") or "")
    entry_id = resolve(entry_name) if entry_name else None
    existing = {
        r["name"]: int(r["id"])
        for r in conn.execute("SELECT id, name FROM map_groups WHERE map_id = ? ORDER BY id", (map_id,))
    }
    deg: dict[int, int] = {}
    for item in selected.get("relations") or []:
        if not isinstance(item, dict):
            continue
        s = resolve(str(item.get("source") or ""))
        t = resolve(str(item.get("target") or ""))
        if s is None or t is None or s == t:
            continue
        deg[s] = deg.get(s, 0) + 1
        deg[t] = deg.get(t, 0) + 1
    members: dict[str, list[int]] = {}
    for cid_str, gname in group_of.items():
        cid = int(cid_str)
        row = conn.execute("SELECT group_id FROM concepts WHERE id = ? AND map_id = ?", (cid, map_id)).fetchone()
        if row is None:
            continue
        if row["group_id"] is not None and not replace_existing:
            continue
        members.setdefault(gname, []).append(cid)
    ordered_names = [n for n in order if n in members]
    if entry_id is not None and str(entry_id) in group_of:
        entry_group = group_of[str(entry_id)]
        if entry_group in ordered_names:
            ordered_names = [entry_group] + [n for n in ordered_names if n != entry_group]
    next_order = int(conn.execute(
        "SELECT COALESCE(MAX(sort_order), -1) + 1 FROM map_groups WHERE map_id = ?", (map_id,)
    ).fetchone()[0])
    created = 0
    assigned = 0
    for gname in ordered_names:
        ids = members[gname]
        gid = existing.get(gname)
        if gid is None:
            hub = entry_id if entry_id in ids else max(ids, key=lambda c: (deg.get(c, 0), -c))
            cur = conn.execute(
                "INSERT INTO map_groups(map_id, name, hub_id, sort_order, created_at) VALUES (?, ?, ?, ?, ?)",
                (map_id, gname, hub, next_order, now),
            )
            gid = int(cur.lastrowid)
            next_order += 1
            existing[gname] = gid
            created += 1
        for cid in ids:
            conn.execute(
                "UPDATE concepts SET group_id = ?, updated_at = ? WHERE id = ? AND map_id = ? AND group_id IS NULL",
                (gid, now, cid, map_id),
            )
            assigned += 1
    if entry_id is not None:
        if replace_existing:
            conn.execute("UPDATE maps SET entry_concept_id = ? WHERE id = ?", (entry_id, map_id))
        else:
            row = conn.execute("SELECT entry_concept_id FROM maps WHERE id = ?", (map_id,)).fetchone()
            cur_entry = row["entry_concept_id"] if row is not None else None
            alive = cur_entry is not None and conn.execute(
                "SELECT 1 FROM concepts WHERE id = ? AND map_id = ?", (cur_entry, map_id)
            ).fetchone() is not None
            if not alive:
                conn.execute("UPDATE maps SET entry_concept_id = ? WHERE id = ?", (entry_id, map_id))
    return created, assigned


def _find_existing_relation(conn, map_id: int, source_id: int, target_id: int, relation_type: str):
    """同一 (本体, 本体, 类型) 的关系视为已存在：小概念会把关系端点改写到出现位置节点，
    所以不能只按概念 id 匹配，必须按 entity_id 归并。"""
    def _ent(cid: int) -> int | None:
        row = conn.execute("SELECT id, entity_id FROM concepts WHERE id = ?", (cid,)).fetchone()
        if row is None:
            return None
        return int(row["entity_id"]) if row["entity_id"] is not None else int(row["id"])

    src_ent, tgt_ent = _ent(source_id), _ent(target_id)
    if src_ent is None or tgt_ent is None:
        return None
    return conn.execute(
        "SELECT r.id, r.origin FROM relations r "
        "JOIN concepts s ON s.id = r.source_id JOIN concepts t ON t.id = r.target_id "
        "WHERE r.map_id = ? AND r.type = ? "
        "AND COALESCE(s.entity_id, s.id) = ? AND COALESCE(t.entity_id, t.id) = ? "
        "ORDER BY r.id LIMIT 1",
        (map_id, relation_type, src_ent, tgt_ent),
    ).fetchone()


def _find_existing_concept(conn, map_id: int, name: str):
    key = extraction.norm_key(name)
    row = conn.execute(
        "SELECT * FROM concepts WHERE map_id = ? AND norm_key = ? ORDER BY id LIMIT 1", (map_id, key)
    ).fetchone()
    if row is not None:
        return row, False
    # 折叠匹配（只遍历本图概念，百级节点成本可接受）
    fkey = extraction.fold_key(name)
    for cand in conn.execute("SELECT * FROM concepts WHERE map_id = ? ORDER BY id", (map_id,)):
        if extraction.fold_key(cand["name"]) == fkey:
            return cand, True
    return None, False


def _payload_lookup(payload: dict) -> tuple[dict, dict]:
    """按名称 / 端点索引提案里的概念与关系（审阅页只回传部分字段时用来补齐证据、种类、角色等）。"""
    concepts: dict[str, dict] = {}
    for c in payload.get("concepts") or []:
        if isinstance(c, dict) and c.get("name"):
            concepts.setdefault(extraction.norm_key(str(c["name"])), c)
    relations: dict[tuple[str, str, str], dict] = {}
    for r in payload.get("relations") or []:
        if isinstance(r, dict):
            relations.setdefault((
                extraction.norm_key(str(r.get("source") or "")),
                extraction.norm_key(str(r.get("target") or "")),
                str(r.get("type") or "").strip().lower(),
            ), r)
    return concepts, relations


def _clean_alias(raw_alias, display_name: str) -> str | None:
    a = " ".join(str(raw_alias or "").split())[:extraction.MAX_NAME_CHARS]
    if not a or a == display_name:
        return None
    return a


def _norm_evidence_for(raw_ev, raw_origin, doc_texts: list[tuple[int, str]], default_doc_id: int | None):
    """对引文按来源资料原文重新校验：返回 (evidence, origin, warnings, evidence_doc_id)。"""
    evidence: list[dict] = []
    seen: set[str] = set()
    doc_id = default_doc_id
    for item in ev.normalize_evidence(raw_ev, None):
        quote = item["quote"]
        key = ev.normalize_text(quote)
        if not key or key in seen:
            continue
        seen.add(key)
        ok = 0
        hit_doc = default_doc_id
        for did, text in doc_texts:
            if ev.verify_quote(quote, text):
                ok = 1
                hit_doc = did
                break
        evidence.append({"quote": quote, "verified": ok})
        if ok:
            doc_id = hit_doc
        if len(evidence) >= ev.EVIDENCE_MAX_PER_OWNER:
            break
    origin, notes = ev.resolve_origin(raw_origin, evidence, default="ai")
    return evidence, origin, notes, doc_id


def _insert_evidence(conn, *, map_id: int, owner_kind: str, owner_id: int, import_id: int,
                     evidence: list[dict], doc_id: int | None, chunk_index: int | None,
                     now: str) -> tuple[int, int]:
    """写入原文证据行（去重）；返回 (新增条数, 命中原文条数)。"""
    added = verified = 0
    for item in evidence or []:
        quote = str(item.get("quote") or "").strip()
        if not quote:
            continue
        dup = conn.execute(
            "SELECT 1 FROM evidence WHERE map_id = ? AND owner_kind = ? AND owner_id = ? AND quote = ? LIMIT 1",
            (map_id, owner_kind, owner_id, quote),
        ).fetchone()
        if dup is not None:
            continue
        ok = 1 if item.get("verified") else 0
        conn.execute(
            "INSERT INTO evidence(map_id, owner_kind, owner_id, document_id, import_id, chunk_index, quote, verified, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (map_id, owner_kind, owner_id, doc_id, import_id, chunk_index, quote, ok, now),
        )
        added += 1
        verified += ok
    return added, verified


def confirm_import(import_id: int, selected: dict) -> dict:
    """把用户在审阅页保留的概念 / 关系写入目标脑图，并记录来源（文档、导入任务）、证据与 origin。

    kind=regenerate 时走整图替换（见 _confirm_regenerate）。
    """
    with get_db() as conn:
        imp = conn.execute("SELECT * FROM imports WHERE id = ?", (import_id,)).fetchone()
        if imp is None:
            raise NotFound("导入任务不存在")
        if _kind_of(imp) == REGEN_KIND:
            return _confirm_regenerate(conn, imp, selected)
        if imp["status"] != "awaiting_review":
            raise Conflict("这个导入当前不在待审阅状态（可能已入库、失败或正在处理）")
        doc = conn.execute("SELECT * FROM documents WHERE id = ?", (imp["document_id"],)).fetchone()
        map_row = conn.execute("SELECT * FROM maps WHERE id = ?", (imp["map_id"],)).fetchone()
        if doc is None or map_row is None or map_row["deleted_at"]:
            raise Conflict("目标脑图或资料已被删除，无法入库")
        map_id = int(imp["map_id"])
        doc_id = int(imp["document_id"])
        gtype = _graph_type_of(imp)
        payload = _load_json(imp["payload_json"])
        payload_concepts, payload_relations = _payload_lookup(payload)
        doc_texts = [(doc_id, doc["raw_text"] or "")]
        now = now_iso()
        stats = {
            "concepts_added": 0, "concepts_reused": 0,
            "relations_added": 0, "relations_skipped": 0,
            "variants_folded": 0, "groups_created": 0, "groups_assigned": 0,
            "entities_created": 0, "evidence_added": 0, "evidence_verified": 0,
            "origin_source": 0, "origin_ai": 0,
        }
        map_id_by_name: dict[str, int] = {}   # norm_key(选中名称) -> concept id
        map_id_by_fold: dict[str, int] = {}

        def resolve_any(name: str) -> int | None:
            key = extraction.norm_key(name)
            if key in map_id_by_name:
                return map_id_by_name[key]
            if extraction.fold_key(name) in map_id_by_fold:
                return map_id_by_fold[extraction.fold_key(name)]
            row, _ = _find_existing_concept(conn, map_id, name)
            return int(row["id"]) if row is not None else None

        seen_selected: set[str] = set()
        for item in selected.get("concepts") or []:
            if not isinstance(item, dict):
                continue
            raw_name = " ".join(str(item.get("name") or "").split())
            name, name_over = extraction._short_title(raw_name)
            if not name:
                continue
            key = extraction.norm_key(name)
            if key in seen_selected:
                continue
            seen_selected.add(key)
            definition = str(item.get("definition") or "").strip()[:extraction.MAX_DEF_CHARS]
            context = str(item.get("context") or "").strip()[:extraction.MAX_CONTEXT_CHARS]
            meta_c = payload_concepts.get(key) or {}
            full_text = str(item.get("full_text") or meta_c.get("full_text") or "").strip()
            if name_over and not full_text:
                full_text = raw_name
            full_text = full_text[:extraction.MAX_FULL_CHARS]
            node_kind = str(item.get("node_kind") or meta_c.get("node_kind") or "concept").strip().lower()
            if node_kind not in NODE_KINDS:
                node_kind = "concept"
            display = str(item.get("display") or meta_c.get("display") or "normal").strip().lower()
            if gtype != "question" or display not in ("normal", "small", "hidden"):
                display = "normal"
            role = str(item.get("role") or meta_c.get("role") or "").strip().lower()
            if gtype != "course" or role not in ("trunk", "branch"):
                role = ""
            mastery = str(item.get("mastery") or meta_c.get("mastery") or "").strip().lower()
            if gtype != "question" or mastery != "known":
                mastery = ""
            raw_alias = item.get("alias") if item.get("alias") is not None else meta_c.get("alias")
            alias = _clean_alias(raw_alias, name)
            raw_origin = item.get("origin") if item.get("origin") else meta_c.get("origin")
            raw_ev = item.get("evidence") if item.get("evidence") is not None else meta_c.get("evidence")
            evidence, origin, _notes, ev_doc_id = _norm_evidence_for(raw_ev, raw_origin, doc_texts, doc_id)

            existing, folded_match = _find_existing_concept(conn, map_id, name)
            if existing is not None:
                concept_id = int(existing["id"])
                stats["concepts_reused"] += 1
                if folded_match and extraction.norm_key(existing["name"]) != key:
                    stats["variants_folded"] += 1
                new_def = existing["definition"] or definition
                new_ctx = existing["context"] or context
                sets: list[str] = []
                vals: list = []
                if new_def != existing["definition"] or new_ctx != existing["context"]:
                    sets += ["definition = ?", "context = ?"]
                    vals += [new_def, new_ctx]
                if full_text and not (existing["full_text"] or ""):
                    sets.append("full_text = ?")
                    vals.append(full_text)
                if mastery == "known" and (existing["mastery"] or "") != "known":
                    sets.append("mastery = ?")
                    vals.append("known")
                if role and not (existing["role"] or ""):
                    sets.append("role = ?")
                    vals.append(role)
                if display != (existing["display"] or "normal") and gtype == "question":
                    sets.append("display = ?")
                    vals.append(display)
                if alias and not (existing["alias"] or ""):
                    sets.append("alias = ?")
                    vals.append(alias)
                if origin == "source" and (existing["origin"] or "ai") == "ai":
                    sets.append("origin = ?")
                    vals.append("source")
                if sets:
                    conn.execute(
                        f"UPDATE concepts SET {', '.join(sets)}, updated_at = ? WHERE id = ?",
                        (*vals, now, concept_id),
                    )
                    if new_def != existing["definition"] and not existing["definition_custom"] and existing["entity_id"] is not None:
                        conn.execute(
                            "UPDATE concept_entities SET definition = ?, updated_at = ? WHERE id = ? AND map_id = ?",
                            (new_def, now, existing["entity_id"], map_id),
                        )
            else:
                ecur = conn.execute(
                    "INSERT INTO concept_entities(map_id, kind, name, norm_key, definition, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (map_id, node_kind, name, key, definition, now, now),
                )
                entity_id = int(ecur.lastrowid)
                stats["entities_created"] += 1
                cur = conn.execute(
                    """INSERT INTO concepts(map_id, entity_id, node_kind, name, norm_key, alias, definition,
                                            definition_custom, context, group_id, origin, mastery, role, user_edited,
                                            full_text, display, auto_created, auto_key,
                                            pos_x, pos_y, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, NULL, ?, ?, ?, 0, ?, ?, 0, '', NULL, NULL, ?, ?)""",
                    (map_id, entity_id, node_kind, name, key, alias, definition, context, origin, mastery, role,
                     full_text, display, now, now),
                )
                concept_id = int(cur.lastrowid)
                stats["concepts_added"] += 1
            if origin == "source":
                stats["origin_source"] += 1
            else:
                stats["origin_ai"] += 1
            map_id_by_name[key] = concept_id
            map_id_by_fold[extraction.fold_key(name)] = concept_id
            conn.execute(
                """INSERT INTO node_sources(node_id, document_id, import_id, created_at) VALUES (?, ?, ?, ?)
                   ON CONFLICT(node_id, document_id) DO UPDATE SET import_id = excluded.import_id""",
                (concept_id, doc_id, import_id, now),
            )
            ev_added, ev_verified = _insert_evidence(
                conn, map_id=map_id, owner_kind="node", owner_id=concept_id, import_id=import_id,
                evidence=evidence, doc_id=ev_doc_id, chunk_index=None, now=now,
            )
            stats["evidence_added"] += ev_added
            stats["evidence_verified"] += ev_verified

        for item in selected.get("relations") or []:
            if not isinstance(item, dict):
                continue
            relation_type = str(item.get("type") or "").strip().lower()
            if relation_type not in RELATION_TYPES:
                stats["relations_skipped"] += 1
                continue
            source_name = str(item.get("source") or "")
            target_name = str(item.get("target") or "")
            source_id = resolve_any(source_name)
            target_id = resolve_any(target_name)
            if source_id is None or target_id is None or source_id == target_id:
                stats["relations_skipped"] += 1
                continue
            for cid in (source_id, target_id):
                conn.execute(
                    """INSERT INTO node_sources(node_id, document_id, import_id, created_at) VALUES (?, ?, ?, ?)
                       ON CONFLICT(node_id, document_id) DO UPDATE SET import_id = excluded.import_id""",
                    (cid, doc_id, import_id, now),
                )
            meta_r = payload_relations.get((
                extraction.norm_key(source_name), extraction.norm_key(target_name), relation_type,
            )) or {}
            raw_origin = item.get("origin") if item.get("origin") else meta_r.get("origin")
            raw_ev = item.get("evidence") if item.get("evidence") is not None else meta_r.get("evidence")
            evidence, origin, _notes, ev_doc_id = _norm_evidence_for(raw_ev, raw_origin, doc_texts, doc_id)
            existing_rel = _find_existing_relation(conn, map_id, source_id, target_id, relation_type)
            if existing_rel is not None:
                rel_id = int(existing_rel["id"])
                conn.execute(
                    """INSERT INTO relation_sources(relation_id, document_id, import_id, created_at) VALUES (?, ?, ?, ?)
                       ON CONFLICT(relation_id, document_id) DO UPDATE SET import_id = excluded.import_id""",
                    (rel_id, doc_id, import_id, now),
                )
                if origin == "source" and (existing_rel["origin"] or "ai") == "ai":
                    conn.execute("UPDATE relations SET origin = 'source' WHERE id = ?", (rel_id,))
                stats["relations_skipped"] += 1
            else:
                explanation = str(item.get("explanation") or "").strip()[:600]
                cur = conn.execute(
                    """INSERT INTO relations(map_id, source_id, target_id, type, explanation, origin, user_edited, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?)""",
                    (map_id, source_id, target_id, relation_type, explanation, origin, now, now),
                )
                rel_id = int(cur.lastrowid)
                conn.execute(
                    "INSERT INTO relation_sources(relation_id, document_id, import_id, created_at) VALUES (?, ?, ?, ?)",
                    (rel_id, doc_id, import_id, now),
                )
                stats["relations_added"] += 1
            ev_added, ev_verified = _insert_evidence(
                conn, map_id=map_id, owner_kind="relation", owner_id=rel_id, import_id=import_id,
                evidence=evidence, doc_id=ev_doc_id, chunk_index=None, now=now,
            )
            stats["evidence_added"] += ev_added
            stats["evidence_verified"] += ev_verified

        groups_created, groups_assigned = _apply_payload_groups(
            conn, map_id, payload, selected, resolve_any, now,
        )
        stats["groups_created"] = groups_created
        stats["groups_assigned"] = groups_assigned
        small_concepts.sync_small_concepts(conn, map_id)

        conn.execute(
            "INSERT OR IGNORE INTO map_documents(map_id, document_id, added_at) VALUES (?, ?, ?)",
            (map_id, doc_id, now),
        )
        conn.execute("UPDATE documents SET status = 'confirmed' WHERE id = ?", (doc_id,))
        conn.execute(
            "UPDATE imports SET status = 'committed', stage = 'committed', error = NULL, updated_at = ? WHERE id = ?",
            (now, import_id),
        )
        conn.execute("UPDATE maps SET updated_at = ? WHERE id = ?", (now, map_id))
        # 导入入库是一个明确的基线动作：重置撤销历史（之后的编辑 / 合并 / 移除资料都可撤销）
        map_store.reset_history(conn, map_id, f"导入了「{doc['title']}」")
        return {"import_id": import_id, "map_id": map_id, "document_id": doc_id, "stats": stats}


def _confirm_regenerate(conn, imp, selected: dict) -> dict:
    """整图替换：清空当前脑图内容，写入新提案，并按来源资料记录归属；整次替换记入撤销历史。"""
    if imp["status"] != "awaiting_review":
        raise Conflict("这个重新生成任务当前不在待审阅状态（可能已替换、失败或正在处理）")
    map_id = int(imp["map_id"])
    map_row = conn.execute("SELECT * FROM maps WHERE id = ?", (map_id,)).fetchone()
    if map_row is None or map_row["deleted_at"]:
        raise Conflict("目标脑图已被删除，无法替换")
    meta = _load_json(imp["meta_json"])
    gtype = _graph_type_of(imp)
    doc_ids = [int(x) for x in (meta.get("doc_ids") or [])]
    if not doc_ids:
        raise Conflict("这次重新生成没有记录来源资料，请放弃后重试")
    current_doc_ids = sorted(int(r[0]) for r in conn.execute(
        "SELECT document_id FROM map_documents WHERE map_id = ?", (map_id,)
    ))
    if current_doc_ids != sorted(set(doc_ids)):
        raise Conflict("这张脑图在重新生成期间关联的资料发生了变化（新增或移除了资料），请放弃这次重新生成后重试")
    existing_docs = {int(r[0]) for r in conn.execute("SELECT id FROM documents")}
    if not all(did in existing_docs for did in doc_ids):
        raise Conflict("来源资料已被删除，无法替换")

    # 至少保留一个概念才允许替换（避免把整张图清空）
    seen_names: set[str] = set()
    for item in selected.get("concepts") or []:
        if isinstance(item, dict):
            nm = " ".join(str(item.get("name") or "").split())[:extraction.MAX_NAME_CHARS]
            if nm:
                seen_names.add(extraction.norm_key(nm))
    if not seen_names:
        raise BadInput("至少保留一个概念，才能替换当前脑图")

    payload = _load_json(imp["payload_json"])
    payload_concepts, payload_relations = _payload_lookup(payload)
    marks = ",".join("?" for _ in doc_ids)
    doc_rows = conn.execute(
        f"SELECT id, raw_text FROM documents WHERE id IN ({marks})", tuple(doc_ids)
    ).fetchall()
    doc_texts = [(int(r["id"]), r["raw_text"] or "") for r in doc_rows]
    docs_meta = [d for d in (((payload.get("provenance") or {}).get("docs")) or [])
                 if isinstance(d, dict) and int(d.get("document_id", 0)) in existing_docs]

    # 来源归属索引：概念按 norm_key / fold_key，关系按 (source, target, type)
    concept_docs: dict[str, set[int]] = {}
    rel_docs: dict[tuple[str, str, str], set[int]] = {}
    for d in docs_meta:
        did = int(d["document_id"])
        for name in d.get("concepts") or []:
            concept_docs.setdefault(extraction.norm_key(str(name)), set()).add(did)
            concept_docs.setdefault("fold:" + extraction.fold_key(str(name)), set()).add(did)
        for rel in d.get("relations") or []:
            if isinstance(rel, (list, tuple)) and len(rel) >= 3:
                src, tgt, rtype = str(rel[0]), str(rel[1]), str(rel[2])
                rel_docs.setdefault((extraction.norm_key(src), extraction.norm_key(tgt), rtype), set()).add(did)
                rel_docs.setdefault(
                    ("fold:" + extraction.fold_key(src), "fold:" + extraction.fold_key(tgt), rtype), set()
                ).add(did)

    def docs_for_concept(name: str) -> list[int]:
        ids = concept_docs.get(extraction.norm_key(name)) or concept_docs.get("fold:" + extraction.fold_key(name)) or set()
        return sorted(ids) or list(doc_ids)

    def docs_for_relation(src: str, tgt: str, rtype: str) -> list[int]:
        ids = (rel_docs.get((extraction.norm_key(src), extraction.norm_key(tgt), rtype))
               or rel_docs.get(("fold:" + extraction.fold_key(src), "fold:" + extraction.fold_key(tgt), rtype))
               or set())
        return sorted(ids) or list(doc_ids)

    old_nodes = int(conn.execute("SELECT COUNT(*) FROM concepts WHERE map_id = ?", (map_id,)).fetchone()[0])
    old_edges = int(conn.execute("SELECT COUNT(*) FROM relations WHERE map_id = ?", (map_id,)).fetchone()[0])
    now = now_iso()
    stats = {
        "concepts_added": 0, "concepts_reused": 0, "relations_added": 0, "relations_skipped": 0,
        "variants_folded": 0, "concepts_removed": old_nodes, "relations_removed": old_edges,
        "groups_created": 0, "groups_assigned": 0,
        "entities_created": 0, "evidence_added": 0, "evidence_verified": 0,
        "origin_source": 0, "origin_ai": 0,
    }

    # 清空当前图内容。旧状态在快照历史里：ensure_history 保证有基线，替换完成后 push_revision 压入新状态
    map_store.ensure_history(conn, map_id)
    # 整图重新生成前自动保存版本检查点（历史版本面板可一键恢复）
    map_store.create_version(conn, map_id, "整图重新生成前", "before_regenerate", auto=True)
    conn.execute("DELETE FROM causal_analyses WHERE relation_id IN (SELECT id FROM relations WHERE map_id = ?)", (map_id,))
    conn.execute("DELETE FROM thought_chains WHERE relation_id IN (SELECT id FROM relations WHERE map_id = ?)", (map_id,))
    conn.execute("DELETE FROM relation_sources WHERE relation_id IN (SELECT id FROM relations WHERE map_id = ?)", (map_id,))
    conn.execute("DELETE FROM node_sources WHERE node_id IN (SELECT id FROM concepts WHERE map_id = ?)", (map_id,))
    conn.execute("DELETE FROM evidence WHERE map_id = ?", (map_id,))
    conn.execute("DELETE FROM relations WHERE map_id = ?", (map_id,))
    conn.execute("DELETE FROM concepts WHERE map_id = ?", (map_id,))
    conn.execute("DELETE FROM concept_entities WHERE map_id = ?", (map_id,))
    conn.execute("DELETE FROM map_groups WHERE map_id = ?", (map_id,))
    conn.execute("DELETE FROM map_documents WHERE map_id = ?", (map_id,))

    map_id_by_name: dict[str, int] = {}
    map_id_by_fold: dict[str, int] = {}

    def resolve_any(name: str) -> int | None:
        key = extraction.norm_key(name)
        if key in map_id_by_name:
            return map_id_by_name[key]
        if extraction.fold_key(name) in map_id_by_fold:
            return map_id_by_fold[extraction.fold_key(name)]
        row, _ = _find_existing_concept(conn, map_id, name)
        return int(row["id"]) if row is not None else None

    seen_selected: set[str] = set()
    for item in selected.get("concepts") or []:
        if not isinstance(item, dict):
            continue
        raw_name = " ".join(str(item.get("name") or "").split())
        name, name_over = extraction._short_title(raw_name)
        if not name:
            continue
        key = extraction.norm_key(name)
        if key in seen_selected:
            continue
        seen_selected.add(key)
        definition = str(item.get("definition") or "").strip()[:extraction.MAX_DEF_CHARS]
        context = str(item.get("context") or "").strip()[:extraction.MAX_CONTEXT_CHARS]
        meta_c = payload_concepts.get(key) or {}
        full_text = str(item.get("full_text") or meta_c.get("full_text") or "").strip()
        if name_over and not full_text:
            full_text = raw_name
        full_text = full_text[:extraction.MAX_FULL_CHARS]
        node_kind = str(item.get("node_kind") or meta_c.get("node_kind") or "concept").strip().lower()
        if node_kind not in NODE_KINDS:
            node_kind = "concept"
        display = str(item.get("display") or meta_c.get("display") or "normal").strip().lower()
        if gtype != "question" or display not in ("normal", "small", "hidden"):
            display = "normal"
        role = str(item.get("role") or meta_c.get("role") or "").strip().lower()
        if gtype != "course" or role not in ("trunk", "branch"):
            role = ""
        mastery = str(item.get("mastery") or meta_c.get("mastery") or "").strip().lower()
        if gtype != "question" or mastery != "known":
            mastery = ""
        raw_alias = item.get("alias") if item.get("alias") is not None else meta_c.get("alias")
        alias = _clean_alias(raw_alias, name)
        raw_origin = item.get("origin") if item.get("origin") else meta_c.get("origin")
        raw_ev = item.get("evidence") if item.get("evidence") is not None else meta_c.get("evidence")
        owner_docs = docs_for_concept(name)
        evidence, origin, _notes, ev_doc_id = _norm_evidence_for(raw_ev, raw_origin, doc_texts, owner_docs[0])

        existing, folded_match = _find_existing_concept(conn, map_id, name)
        if existing is not None:
            concept_id = int(existing["id"])
            stats["concepts_reused"] += 1
            if folded_match and extraction.norm_key(existing["name"]) != key:
                stats["variants_folded"] += 1
            new_def = existing["definition"] or definition
            new_ctx = existing["context"] or context
            if new_def != existing["definition"] or new_ctx != existing["context"]:
                conn.execute(
                    "UPDATE concepts SET definition = ?, context = ?, updated_at = ? WHERE id = ?",
                    (new_def, new_ctx, now, concept_id),
                )
            if full_text and not (existing["full_text"] or ""):
                conn.execute("UPDATE concepts SET full_text = ? WHERE id = ?", (full_text, concept_id))
        else:
            ecur = conn.execute(
                "INSERT INTO concept_entities(map_id, kind, name, norm_key, definition, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (map_id, node_kind, name, key, definition, now, now),
            )
            entity_id = int(ecur.lastrowid)
            stats["entities_created"] += 1
            cur = conn.execute(
                """INSERT INTO concepts(map_id, entity_id, node_kind, name, norm_key, alias, definition,
                                        definition_custom, context, group_id, origin, mastery, role, user_edited,
                                        full_text, display, auto_created, auto_key,
                                        pos_x, pos_y, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, NULL, ?, ?, ?, 0, ?, ?, 0, '', NULL, NULL, ?, ?)""",
                (map_id, entity_id, node_kind, name, key, alias, definition, context, origin, mastery, role,
                 full_text, display, now, now),
            )
            concept_id = int(cur.lastrowid)
            stats["concepts_added"] += 1
        if origin == "source":
            stats["origin_source"] += 1
        else:
            stats["origin_ai"] += 1
        map_id_by_name[key] = concept_id
        map_id_by_fold[extraction.fold_key(name)] = concept_id
        for did in owner_docs:
            conn.execute(
                "INSERT OR REPLACE INTO node_sources(node_id, document_id, import_id, created_at) VALUES (?, ?, ?, ?)",
                (concept_id, did, imp["id"], now),
            )
        ev_added, ev_verified = _insert_evidence(
            conn, map_id=map_id, owner_kind="node", owner_id=concept_id, import_id=int(imp["id"]),
            evidence=evidence, doc_id=ev_doc_id, chunk_index=None, now=now,
        )
        stats["evidence_added"] += ev_added
        stats["evidence_verified"] += ev_verified

    for item in selected.get("relations") or []:
        if not isinstance(item, dict):
            continue
        relation_type = str(item.get("type") or "").strip().lower()
        if relation_type not in RELATION_TYPES:
            stats["relations_skipped"] += 1
            continue
        source_name = str(item.get("source") or "")
        target_name = str(item.get("target") or "")
        source_id = resolve_any(source_name)
        target_id = resolve_any(target_name)
        if source_id is None or target_id is None or source_id == target_id:
            stats["relations_skipped"] += 1
            continue
        rel_doc_ids = docs_for_relation(source_name, target_name, relation_type)
        meta_r = payload_relations.get((
            extraction.norm_key(source_name), extraction.norm_key(target_name), relation_type,
        )) or {}
        raw_origin = item.get("origin") if item.get("origin") else meta_r.get("origin")
        raw_ev = item.get("evidence") if item.get("evidence") is not None else meta_r.get("evidence")
        evidence, origin, _notes, ev_doc_id = _norm_evidence_for(raw_ev, raw_origin, doc_texts, rel_doc_ids[0])
        existing_rel = _find_existing_relation(conn, map_id, source_id, target_id, relation_type)
        if existing_rel is not None:
            rel_id = int(existing_rel["id"])
            for did in rel_doc_ids:
                conn.execute(
                    "INSERT OR REPLACE INTO relation_sources(relation_id, document_id, import_id, created_at) VALUES (?, ?, ?, ?)",
                    (rel_id, did, imp["id"], now),
                )
            stats["relations_skipped"] += 1
        else:
            explanation = str(item.get("explanation") or "").strip()[:600]
            cur = conn.execute(
                """INSERT INTO relations(map_id, source_id, target_id, type, explanation, origin, user_edited, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?)""",
                (map_id, source_id, target_id, relation_type, explanation, origin, now, now),
            )
            rel_id = int(cur.lastrowid)
            for did in rel_doc_ids:
                conn.execute(
                    "INSERT OR REPLACE INTO relation_sources(relation_id, document_id, import_id, created_at) VALUES (?, ?, ?, ?)",
                    (rel_id, did, imp["id"], now),
                )
            stats["relations_added"] += 1
        ev_added, ev_verified = _insert_evidence(
            conn, map_id=map_id, owner_kind="relation", owner_id=rel_id, import_id=int(imp["id"]),
            evidence=evidence, doc_id=ev_doc_id, chunk_index=None, now=now,
        )
        stats["evidence_added"] += ev_added
        stats["evidence_verified"] += ev_verified

    groups_created, groups_assigned = _apply_payload_groups(
        conn, map_id, payload, selected, resolve_any, now, replace_existing=True,
    )
    stats["groups_created"] = groups_created
    stats["groups_assigned"] = groups_assigned
    small_concepts.sync_small_concepts(conn, map_id)

    for did in doc_ids:
        conn.execute("INSERT OR IGNORE INTO map_documents(map_id, document_id, added_at) VALUES (?, ?, ?)", (map_id, did, now))
        conn.execute("UPDATE documents SET status = 'confirmed' WHERE id = ?", (did,))
    conn.execute(
        "UPDATE imports SET status = 'committed', stage = 'committed', error = NULL, updated_at = ? WHERE id = ?",
        (now, imp["id"]),
    )
    map_store.push_revision(conn, map_id, "重新生成脑图")
    return {
        "import_id": imp["id"], "map_id": map_id, "kind": REGEN_KIND, "replaced": True,
        "document_id": doc_ids[0], "document_ids": doc_ids, "stats": stats,
    }


def discard_import(import_id: int) -> dict:
    if is_active(import_id):
        raise Conflict("这个导入正在处理中，请等待完成后再放弃")
    with get_db() as conn:
        imp = conn.execute("SELECT * FROM imports WHERE id = ?", (import_id,)).fetchone()
        if imp is None:
            raise NotFound("导入任务不存在")
        if imp["status"] == "committed":
            if _kind_of(imp) == REGEN_KIND:
                raise Conflict("这次重新生成已经替换入库；如需回退，请在画布上按 Ctrl+Z 撤销")
            raise Conflict("这份资料已入库；如需移除它对脑图的贡献，请到脑图简介页操作")
        doc_id = int(imp["document_id"])
        conn.execute("DELETE FROM imports WHERE id = ?", (import_id,))
        if _kind_of(imp) == REGEN_KIND:
            # 重新生成任务只是提案，不删除任何来源资料
            return {"ok": True, "document_deleted": False}
        remaining_maps = conn.execute("SELECT COUNT(*) FROM map_documents WHERE document_id = ?", (doc_id,)).fetchone()[0]
        remaining_imports = conn.execute("SELECT COUNT(*) FROM imports WHERE document_id = ?", (doc_id,)).fetchone()[0]
        document_deleted = False
        if remaining_maps == 0 and remaining_imports == 0:
            conn.execute("DELETE FROM documents WHERE id = ?", (doc_id,))
            document_deleted = True
    return {"ok": True, "document_deleted": document_deleted}


# ---------------------------------------------------------------- 文档库

def list_documents() -> list[dict]:
    with get_db() as conn:
        docs = [dict(r) for r in conn.execute(
            "SELECT id, title, filename, status, created_at, length(raw_text) AS text_length "
            "FROM documents ORDER BY id DESC"
        )]
        for doc in docs:
            did = doc["id"]
            maps = [dict(r) for r in conn.execute(
                """SELECT m.id, m.title, md.added_at
                   FROM map_documents md JOIN maps m ON m.id = md.map_id
                   WHERE md.document_id = ? AND m.deleted_at IS NULL ORDER BY m.id""",
                (did,),
            )]
            imports = [dict(r) for r in conn.execute(
                """SELECT i.id, i.map_id, m.title AS map_title, i.status, i.stage, i.error,
                          i.chunk_done, i.chunk_total, i.created_at, i.updated_at
                   FROM imports i JOIN maps m ON m.id = i.map_id
                   WHERE i.document_id = ? AND i.kind = 'import' ORDER BY i.id DESC""",
                (did,),
            )]
            node_count = conn.execute(
                """SELECT COUNT(DISTINCT ns.node_id) FROM node_sources ns
                   JOIN concepts c ON c.id = ns.node_id JOIN maps m ON m.id = c.map_id
                   WHERE ns.document_id = ? AND m.deleted_at IS NULL""",
                (did,),
            ).fetchone()[0]
            relation_count = conn.execute(
                """SELECT COUNT(DISTINCT rs.relation_id) FROM relation_sources rs
                   JOIN relations r ON r.id = rs.relation_id JOIN maps m ON m.id = r.map_id
                   WHERE rs.document_id = ? AND m.deleted_at IS NULL""",
                (did,),
            ).fetchone()[0]
            docs_entry = {
                **doc,
                "maps": maps,
                "imports": imports,
                "node_count": node_count,
                "relation_count": relation_count,
                # 兼容旧字段名
                "concept_count": node_count,
            }
            doc.clear()
            doc.update(docs_entry)
    return docs


def get_document_detail(doc_id: int) -> dict:
    with get_db() as conn:
        row = conn.execute(
            "SELECT id, title, filename, status, created_at, length(raw_text) AS text_length "
            "FROM documents WHERE id = ?", (doc_id,)
        ).fetchone()
        if row is None:
            raise NotFound("文档不存在")
        maps = [dict(r) for r in conn.execute(
            """SELECT m.id, m.title, md.added_at, m.deleted_at
               FROM map_documents md JOIN maps m ON m.id = md.map_id
               WHERE md.document_id = ? ORDER BY m.id""",
            (doc_id,),
        )]
        imports = [dict(r) for r in conn.execute(
            """SELECT i.id, i.map_id, m.title AS map_title, i.status, i.stage, i.error,
                      i.chunk_done, i.chunk_total, i.created_at, i.updated_at
               FROM imports i JOIN maps m ON m.id = i.map_id
               WHERE i.document_id = ? AND i.kind = 'import' ORDER BY i.id DESC""",
            (doc_id,),
        )]
        return {**dict(row), "maps": maps, "imports": imports}


def get_document_text(doc_id: int) -> dict:
    """返回资料原文全文（供「查看原文」定位证据引文）。"""
    with get_db() as conn:
        row = conn.execute(
            "SELECT id, title, filename, raw_text FROM documents WHERE id = ?", (doc_id,)
        ).fetchone()
        if row is None:
            raise NotFound("文档不存在")
        text = row["raw_text"] or ""
        return {
            "id": int(row["id"]),
            "title": row["title"],
            "filename": row["filename"],
            "text": text,
            "length": len(text),
        }


def prepare_sample_import(sample_stem: str, sample_filename: str, sample_text: str, *,
                          map_id: int | None = None, new_map_title: str | None = None,
                          folder_id: int | None = None, graph_type: str = "knowledge",
                          learner_profile: dict | None = None, limits: dict | None = None) -> dict:
    """载入内置示例：已入库过就直接复用；指定了新的目标图则用同一份文档再导入一次。"""
    with get_db() as conn:
        doc = conn.execute(
            "SELECT * FROM documents WHERE filename = ? ORDER BY id DESC LIMIT 1", (sample_filename,)
        ).fetchone()
        linked = []
        if doc is not None:
            linked = [dict(r) for r in conn.execute(
                """SELECT m.id, m.title FROM map_documents md JOIN maps m ON m.id = md.map_id
                   WHERE md.document_id = ? AND m.deleted_at IS NULL ORDER BY m.id""",
                (doc["id"],),
            )]
    if doc is None:
        result = create_import(
            sample_stem, sample_filename, sample_text,
            map_id=map_id, new_map_title=new_map_title or sample_stem, folder_id=folder_id,
            graph_type=graph_type or "knowledge", learner_profile=learner_profile, limits=limits,
            type_source="default",
        )
        return {**result, "already_exists": False}
    doc_id = int(doc["id"])
    # 没有指定目标：已有脑图直接复用
    if map_id is None and not (new_map_title or "").strip() and linked:
        return {"already_exists": True, "document_id": doc_id, "map_id": linked[0]["id"], "maps": linked}
    # 指定目标或新建
    if map_id is not None and any(m["id"] == map_id for m in linked):
        return {"already_exists": True, "document_id": doc_id, "map_id": map_id, "maps": linked}
    result = create_import_for_document(
        doc_id, map_id=map_id, new_map_title=new_map_title or (None if map_id else sample_stem),
        folder_id=folder_id, allow_existing=False,
        graph_type=graph_type or "knowledge", learner_profile=learner_profile, limits=limits,
        type_source="default",
    )
    return {**result, "already_exists": False}


def delete_document(doc_id: int) -> dict:
    with get_db() as conn:
        doc = conn.execute("SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchone()
        if doc is None:
            raise NotFound("文档不存在")
        maps = [dict(r) for r in conn.execute(
            """SELECT m.id, m.title, m.deleted_at FROM map_documents md JOIN maps m ON m.id = md.map_id
               WHERE md.document_id = ? ORDER BY m.id""",
            (doc_id,),
        )]
        active_maps = [m for m in maps if not m["deleted_at"]]
        if active_maps:
            names = "、".join(f"「{m['title']}」" for m in active_maps[:4])
            raise Conflict(f"这份资料已导入脑图 {names}；请先在对应脑图的简介页移除它的贡献，再删除资料")
        for iid in active_import_ids():
            row = conn.execute("SELECT document_id FROM imports WHERE id = ?", (iid,)).fetchone()
            if row is not None and row["document_id"] == doc_id:
                raise Conflict("这份资料正在后台处理中，请等待完成后再删除")
        conn.execute("DELETE FROM documents WHERE id = ?", (doc_id,))
    return {"ok": True, "document_id": doc_id}
