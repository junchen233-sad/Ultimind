"""脑图快照、撤销 / 重做与历史版本检查点。

设计（参考编辑器的 snapshot / command 双模式，这里统一用「整图快照」保证任何编辑、
删除、合并、移除资料贡献都能一键回退；单图规模在百级节点，快照 JSON 很小）：

- map_revisions(map_id, seq) 保存每个状态的完整快照，maps.history_cursor 指向当前状态；
- 每个会改图的动作：先 ensure_history（没有则把当前状态记为 seq=0 基线）→ 执行修改 →
  push_revision 压入新快照；撤销 = 恢复 cursor 前一个快照，重做 = 恢复后一个；
- 撤销后再修改会截断 redo 分支（seq > cursor 的记录删除）；
- map_versions 是独立的命名检查点（整图重新生成 / 合并脑图 / 批量整理 / 恢复前自动创建，
  或用户手动保存），不受撤销栈裁剪影响；一键恢复前会再自动备份当前状态并记入撤销历史。

快照版本：version=3（v4 schema，含本体、出现位置新字段 full_text/display/auto_created/auto_key、证据、meta）。
恢复 version=1 的旧快照时自动为每个概念 1:1 补本体与默认值；version=2 的旧快照忽略已废弃的 refs / map_solutions。
"""

from __future__ import annotations

import json
import sqlite3

from .db import get_db, now_iso
from .errors import NotFound

MAX_REVISIONS = 80
MAX_AUTO_VERSIONS = 30

_MAP_META_COLS = (
    "graph_type", "type_source", "type_evidence_json",
    "learner_profile_json", "limits_json",
)


def snapshot_map(conn: sqlite3.Connection, map_id: int) -> dict:
    """抓取一张脑图的完整可恢复状态（不含标题/所属文件夹等元信息）。"""
    concepts = [dict(r) for r in conn.execute(
        "SELECT id, entity_id, node_kind, name, norm_key, alias, definition, definition_custom, context, "
        "full_text, display, auto_created, auto_key, "
        "group_id, origin, mastery, role, user_edited, pos_x, pos_y, created_at, updated_at "
        "FROM concepts WHERE map_id = ? ORDER BY id", (map_id,)
    )]
    entities = [dict(r) for r in conn.execute(
        "SELECT id, kind, name, norm_key, definition, created_at, updated_at "
        "FROM concept_entities WHERE map_id = ? ORDER BY id", (map_id,)
    )]
    relations = [dict(r) for r in conn.execute(
        "SELECT id, source_id, target_id, type, explanation, origin, curve, user_edited, created_at, updated_at "
        "FROM relations WHERE map_id = ? ORDER BY id", (map_id,)
    )]
    groups = [dict(r) for r in conn.execute(
        "SELECT id, name, hub_id, sort_order, created_at FROM map_groups WHERE map_id = ? ORDER BY id", (map_id,)
    )]
    evidence = [dict(r) for r in conn.execute(
        "SELECT id, owner_kind, owner_id, document_id, import_id, chunk_index, quote, verified, created_at "
        "FROM evidence WHERE map_id = ? ORDER BY id", (map_id,)
    )]
    node_sources = [dict(r) for r in conn.execute(
        "SELECT ns.node_id, ns.document_id, ns.import_id, ns.created_at FROM node_sources ns "
        "JOIN concepts c ON c.id = ns.node_id WHERE c.map_id = ? ORDER BY ns.node_id, ns.document_id", (map_id,)
    )]
    relation_sources = [dict(r) for r in conn.execute(
        "SELECT rs.relation_id, rs.document_id, rs.import_id, rs.created_at FROM relation_sources rs "
        "JOIN relations r ON r.id = rs.relation_id WHERE r.map_id = ? ORDER BY rs.relation_id, rs.document_id", (map_id,)
    )]
    documents = [dict(r) for r in conn.execute(
        "SELECT document_id, added_at FROM map_documents WHERE map_id = ? ORDER BY document_id", (map_id,)
    )]
    chains = [dict(r) for r in conn.execute(
        "SELECT tc.relation_id, tc.content, tc.model, tc.created_at FROM thought_chains tc "
        "JOIN relations r ON r.id = tc.relation_id WHERE r.map_id = ? ORDER BY tc.relation_id", (map_id,)
    )]
    causals = [dict(r) for r in conn.execute(
        "SELECT ca.relation_id, ca.content, ca.highlighted_json, ca.model, ca.created_at FROM causal_analyses ca "
        "JOIN relations r ON r.id = ca.relation_id WHERE r.map_id = ? ORDER BY ca.relation_id", (map_id,)
    )]
    map_row = conn.execute(
        "SELECT entry_concept_id, graph_type, type_source, type_evidence_json, learner_profile_json, "
        "limits_json FROM maps WHERE id = ?", (map_id,)
    ).fetchone()
    meta = {}
    if map_row is not None:
        meta = {k: map_row[k] for k in _MAP_META_COLS}
    return {
        "version": 3,
        "entry_concept_id": map_row["entry_concept_id"] if map_row is not None else None,
        "meta": meta,
        "entities": entities,
        "concepts": concepts,
        "relations": relations,
        "groups": groups,
        "evidence": evidence,
        "node_sources": node_sources,
        "relation_sources": relation_sources,
        "documents": documents,
        "chains": chains,
        "causals": causals,
    }


def restore_snapshot(conn: sqlite3.Connection, map_id: int, snap: dict) -> None:
    """把脑图恢复到快照状态：清空当前图数据后按原 id 逐表写回。兼容 version=1 旧快照。"""
    version = int(snap.get("version") or 1)
    # 依赖顺序：缓存 / 证据 / 来源 / 关系 / 概念 / 本体 / 分组 / 文档关联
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

    existing_docs = {r[0] for r in conn.execute("SELECT id FROM documents")}
    existing_imports = {r[0] for r in conn.execute("SELECT id FROM imports")}

    # 本体：v2 快照直接用；v1 快照按概念 1:1 合成
    entities = [dict(e) for e in (snap.get("entities") or [])]
    if version < 2 or not entities:
        entities = [
            {
                "id": c["id"], "kind": "concept", "name": c["name"], "norm_key": c.get("norm_key", ""),
                "definition": c.get("definition", ""), "created_at": c["created_at"], "updated_at": c["updated_at"],
            }
            for c in snap.get("concepts", [])
        ]
    entity_ids = {int(e["id"]) for e in entities}

    # v1 快照没有 origin：按来源记录推断
    source_nodes = {int(ns["node_id"]) for ns in (snap.get("node_sources") or [])}
    source_rels = {int(rs["relation_id"]) for rs in (snap.get("relation_sources") or [])}

    for g in snap.get("groups", []):
        conn.execute(
            "INSERT INTO map_groups(id, map_id, name, hub_id, sort_order, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (g["id"], map_id, g["name"], g.get("hub_id"), g.get("sort_order", 0), g["created_at"]),
        )
    for e in entities:
        conn.execute(
            "INSERT INTO concept_entities(id, map_id, kind, name, norm_key, definition, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (e["id"], map_id, e.get("kind", "concept"), e["name"], e.get("norm_key", ""), e.get("definition", ""),
             e["created_at"], e["updated_at"]),
        )
    for c in snap.get("concepts", []):
        cid = int(c["id"])
        entity_id = c.get("entity_id")
        if entity_id is None or int(entity_id) not in entity_ids:
            entity_id = cid
        origin = c.get("origin") or ("source" if cid in source_nodes else ("user" if c.get("user_edited", 0) else "ai"))
        conn.execute(
            """INSERT INTO concepts(id, map_id, entity_id, node_kind, name, norm_key, alias, definition,
                                    definition_custom, context, full_text, display, auto_created, auto_key,
                                    group_id, origin, mastery, role, user_edited,
                                    pos_x, pos_y, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (cid, map_id, int(entity_id), c.get("node_kind", "concept"), c["name"], c.get("norm_key", ""),
             c.get("alias"), c.get("definition", ""), c.get("definition_custom", 0), c.get("context", ""),
             c.get("full_text", ""), c.get("display") or "normal", int(c.get("auto_created") or 0),
             c.get("auto_key") or "",
             c.get("group_id"), origin, c.get("mastery", ""), c.get("role", ""), c.get("user_edited", 0),
             c.get("pos_x"), c.get("pos_y"), c["created_at"], c["updated_at"]),
        )
    for r in snap.get("relations", []):
        rid = int(r["id"])
        origin = r.get("origin") or ("source" if rid in source_rels else ("user" if r.get("user_edited", 0) else "ai"))
        conn.execute(
            """INSERT INTO relations(id, map_id, source_id, target_id, type, explanation, origin, curve,
                                     user_edited, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (rid, map_id, r["source_id"], r["target_id"], r["type"], r.get("explanation", ""), origin,
             r.get("curve"), r.get("user_edited", 0), r["created_at"], r["updated_at"]),
        )
    restored_ids = {int(c["id"]) for c in snap.get("concepts", [])}
    entry_id = snap.get("entry_concept_id")
    if entry_id not in restored_ids:
        entry_id = None
    conn.execute("UPDATE maps SET entry_concept_id = ? WHERE id = ?", (entry_id, map_id))
    if version >= 2 and isinstance(snap.get("meta"), dict):
        meta = snap["meta"]
        sets, params = [], []
        for col in _MAP_META_COLS:
            if col in meta and meta[col] is not None:
                sets.append(f"{col} = ?")
                params.append(meta[col])
        if sets:
            params.append(map_id)
            conn.execute(f"UPDATE maps SET {', '.join(sets)} WHERE id = ?", params)

    for ev in (snap.get("evidence") or []):
        doc_id = ev.get("document_id") if ev.get("document_id") in existing_docs else None
        imp_id = ev.get("import_id") if ev.get("import_id") in existing_imports else None
        conn.execute(
            "INSERT INTO evidence(id, map_id, owner_kind, owner_id, document_id, import_id, chunk_index, quote, verified, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (ev["id"], map_id, ev["owner_kind"], ev["owner_id"], doc_id, imp_id, ev.get("chunk_index"),
             ev.get("quote", ""), ev.get("verified", 0), ev["created_at"]),
        )
    for ns in snap.get("node_sources", []):
        if ns["document_id"] not in existing_docs:
            continue
        imp = ns.get("import_id") if ns.get("import_id") in existing_imports else None
        conn.execute(
            "INSERT OR REPLACE INTO node_sources(node_id, document_id, import_id, created_at) VALUES (?, ?, ?, ?)",
            (ns["node_id"], ns["document_id"], imp, ns["created_at"]),
        )
    for rs in snap.get("relation_sources", []):
        if rs["document_id"] not in existing_docs:
            continue
        imp = rs.get("import_id") if rs.get("import_id") in existing_imports else None
        conn.execute(
            "INSERT OR REPLACE INTO relation_sources(relation_id, document_id, import_id, created_at) VALUES (?, ?, ?, ?)",
            (rs["relation_id"], rs["document_id"], imp, rs["created_at"]),
        )
    for doc in snap.get("documents", []):
        if doc["document_id"] not in existing_docs:
            continue
        conn.execute(
            "INSERT OR IGNORE INTO map_documents(map_id, document_id, added_at) VALUES (?, ?, ?)",
            (map_id, doc["document_id"], doc["added_at"]),
        )
    for tc in snap.get("chains", []):
        conn.execute(
            "INSERT OR REPLACE INTO thought_chains(relation_id, content, model, created_at) VALUES (?, ?, ?, ?)",
            (tc["relation_id"], tc["content"], tc.get("model", ""), tc["created_at"]),
        )
    for ca in snap.get("causals", []):
        conn.execute(
            "INSERT OR REPLACE INTO causal_analyses(relation_id, content, highlighted_json, model, created_at) VALUES (?, ?, ?, ?, ?)",
            (ca["relation_id"], ca["content"], ca.get("highlighted_json", "{}"), ca.get("model", ""), ca["created_at"]),
        )
    # 文档状态与“是否仍被某张脑图引用”保持一致（撤销/重做移除资料贡献后也能恢复）
    conn.execute(
        "UPDATE documents SET status = CASE WHEN EXISTS ("
        "  SELECT 1 FROM map_documents md JOIN maps m ON m.id = md.map_id "
        "  WHERE md.document_id = documents.id AND m.deleted_at IS NULL"
        ") THEN 'confirmed' ELSE 'pending' END"
    )


def ensure_history(conn: sqlite3.Connection, map_id: int) -> None:
    """没有历史记录时，把当前状态记为 seq=0 基线（在修改前调用）。"""
    row = conn.execute("SELECT history_cursor FROM maps WHERE id = ?", (map_id,)).fetchone()
    if row is None:
        return
    exists = conn.execute("SELECT 1 FROM map_revisions WHERE map_id = ? LIMIT 1", (map_id,)).fetchone()
    if exists is not None:
        return
    snap = snapshot_map(conn, map_id)
    conn.execute(
        "INSERT INTO map_revisions(map_id, seq, label, snapshot_json, created_at) VALUES (?, 0, '初始状态', ?, ?)",
        (map_id, json.dumps(snap, ensure_ascii=False), now_iso()),
    )
    conn.execute("UPDATE maps SET history_cursor = 0 WHERE id = ?", (map_id,))


def reset_history(conn: sqlite3.Connection, map_id: int, label: str = "初始状态") -> None:
    """丢弃旧历史，以当前状态作为新的基线（用于导入入库 / 迁移 / 合并后重新开始）。"""
    conn.execute("DELETE FROM map_revisions WHERE map_id = ?", (map_id,))
    snap = snapshot_map(conn, map_id)
    conn.execute(
        "INSERT INTO map_revisions(map_id, seq, label, snapshot_json, created_at) VALUES (?, 0, ?, ?, ?)",
        (map_id, label, json.dumps(snap, ensure_ascii=False), now_iso()),
    )
    conn.execute("UPDATE maps SET history_cursor = 0 WHERE id = ?", (map_id,))


def push_revision(conn: sqlite3.Connection, map_id: int, label: str) -> int:
    """压入修改后的新快照，截断 redo 分支；返回新 seq。调用前必须已 ensure_history。"""
    row = conn.execute("SELECT history_cursor FROM maps WHERE id = ?", (map_id,)).fetchone()
    if row is None:
        return 0
    cursor = int(row["history_cursor"])
    conn.execute("DELETE FROM map_revisions WHERE map_id = ? AND seq > ?", (map_id, cursor))
    max_seq = conn.execute("SELECT COALESCE(MAX(seq), 0) FROM map_revisions WHERE map_id = ?", (map_id,)).fetchone()[0]
    seq = int(max_seq) + 1
    snap = snapshot_map(conn, map_id)
    conn.execute(
        "INSERT INTO map_revisions(map_id, seq, label, snapshot_json, created_at) VALUES (?, ?, ?, ?, ?)",
        (map_id, seq, label, json.dumps(snap, ensure_ascii=False), now_iso()),
    )
    conn.execute("UPDATE maps SET history_cursor = ?, updated_at = ? WHERE id = ?", (seq, now_iso(), map_id))
    # 只保留最近 MAX_REVISIONS 个状态，但始终保留基线前的一段
    count = conn.execute("SELECT COUNT(*) FROM map_revisions WHERE map_id = ?", (map_id,)).fetchone()[0]
    if count > MAX_REVISIONS:
        excess = count - MAX_REVISIONS
        conn.execute(
            "DELETE FROM map_revisions WHERE map_id = ? AND seq IN "
            "(SELECT seq FROM map_revisions WHERE map_id = ? ORDER BY seq ASC LIMIT ?)",
            (map_id, map_id, excess),
        )
    return seq


def history_state(conn: sqlite3.Connection, map_id: int) -> dict:
    row = conn.execute("SELECT history_cursor FROM maps WHERE id = ?", (map_id,)).fetchone()
    if row is None:
        return {"can_undo": False, "can_redo": False, "undo_label": "", "redo_label": "", "cursor": 0}
    cursor = int(row["history_cursor"])
    prev = conn.execute(
        "SELECT seq, label FROM map_revisions WHERE map_id = ? AND seq < ? ORDER BY seq DESC LIMIT 1",
        (map_id, cursor),
    ).fetchone()
    nxt = conn.execute(
        "SELECT seq, label FROM map_revisions WHERE map_id = ? AND seq > ? ORDER BY seq ASC LIMIT 1",
        (map_id, cursor),
    ).fetchone()
    cur = conn.execute("SELECT label FROM map_revisions WHERE map_id = ? AND seq = ?", (map_id, cursor)).fetchone()
    return {
        "can_undo": prev is not None,
        "can_redo": nxt is not None,
        "undo_label": cur["label"] if (prev is not None and cur is not None) else "",
        "redo_label": nxt["label"] if nxt is not None else "",
        "cursor": cursor,
    }


def undo(conn: sqlite3.Connection, map_id: int) -> dict | None:
    row = conn.execute("SELECT history_cursor FROM maps WHERE id = ?", (map_id,)).fetchone()
    if row is None:
        return None
    cursor = int(row["history_cursor"])
    prev = conn.execute(
        "SELECT seq, label, snapshot_json FROM map_revisions WHERE map_id = ? AND seq < ? ORDER BY seq DESC LIMIT 1",
        (map_id, cursor),
    ).fetchone()
    if prev is None:
        return None
    cur = conn.execute("SELECT label FROM map_revisions WHERE map_id = ? AND seq = ?", (map_id, cursor)).fetchone()
    snap = json.loads(prev["snapshot_json"])
    restore_snapshot(conn, map_id, snap)
    conn.execute("UPDATE maps SET history_cursor = ?, updated_at = ? WHERE id = ?", (int(prev["seq"]), now_iso(), map_id))
    return {"undone": cur["label"] if cur is not None else "", "restored": prev["label"], **history_state(conn, map_id)}


def redo(conn: sqlite3.Connection, map_id: int) -> dict | None:
    row = conn.execute("SELECT history_cursor FROM maps WHERE id = ?", (map_id,)).fetchone()
    if row is None:
        return None
    cursor = int(row["history_cursor"])
    nxt = conn.execute(
        "SELECT seq, label, snapshot_json FROM map_revisions WHERE map_id = ? AND seq > ? ORDER BY seq ASC LIMIT 1",
        (map_id, cursor),
    ).fetchone()
    if nxt is None:
        return None
    snap = json.loads(nxt["snapshot_json"])
    restore_snapshot(conn, map_id, snap)
    conn.execute("UPDATE maps SET history_cursor = ?, updated_at = ? WHERE id = ?", (int(nxt["seq"]), now_iso(), map_id))
    return {"redone": nxt["label"], **history_state(conn, map_id)}


# ---------------------------------------------------------------- 历史版本（检查点）

def _trim_auto_versions(conn: sqlite3.Connection, map_id: int) -> None:
    rows = conn.execute(
        "SELECT id FROM map_versions WHERE map_id = ? AND auto = 1 ORDER BY id DESC", (map_id,)
    ).fetchall()
    extra = [r["id"] for r in rows[MAX_AUTO_VERSIONS:]]
    for vid in extra:
        conn.execute("DELETE FROM map_versions WHERE id = ?", (vid,))


def create_version(conn: sqlite3.Connection, map_id: int, label: str, reason: str = "manual",
                   auto: bool = True) -> dict:
    """保存一个命名检查点（当前状态的完整快照）；自动检查点只保留最近 MAX_AUTO_VERSIONS 个。"""
    now = now_iso()
    snap = snapshot_map(conn, map_id)
    text = json.dumps(snap, ensure_ascii=False)
    cur = conn.execute(
        "INSERT INTO map_versions(map_id, label, reason, auto, snapshot_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (map_id, str(label or "")[:120], reason, 1 if auto else 0, text, now),
    )
    if auto:
        _trim_auto_versions(conn, map_id)
    return {
        "id": int(cur.lastrowid), "map_id": map_id, "label": str(label or "")[:120], "reason": reason,
        "auto": bool(auto), "created_at": now, "node_count": len(snap.get("concepts", [])),
        "edge_count": len(snap.get("relations", [])), "group_count": len(snap.get("groups", [])),
    }


def list_versions(conn: sqlite3.Connection, map_id: int) -> list[dict]:
    rows = conn.execute(
        "SELECT id, label, reason, auto, snapshot_json, created_at FROM map_versions "
        "WHERE map_id = ? ORDER BY id DESC", (map_id,)
    ).fetchall()
    out = []
    for r in rows:
        try:
            snap = json.loads(r["snapshot_json"])
            nodes = len(snap.get("concepts", []))
            edges = len(snap.get("relations", []))
            groups = len(snap.get("groups", []))
        except Exception:
            nodes = edges = groups = 0
        out.append({
            "id": r["id"], "map_id": map_id, "label": r["label"], "reason": r["reason"],
            "auto": bool(r["auto"]), "created_at": r["created_at"],
            "node_count": nodes, "edge_count": edges, "group_count": groups,
        })
    return out


def delete_version(map_id: int, version_id: int) -> dict:
    with get_db() as conn:
        row = conn.execute("SELECT id FROM map_versions WHERE id = ? AND map_id = ?", (version_id, map_id)).fetchone()
        if row is None:
            raise NotFound("历史版本不存在")
        conn.execute("DELETE FROM map_versions WHERE id = ?", (version_id,))
    return {"deleted": True, "id": version_id}


def restore_version(map_id: int, version_id: int) -> dict:
    """一键恢复到指定版本：先自动备份当前状态，再恢复；恢复本身记入撤销历史（可 Ctrl+Z 撤回恢复）。"""
    with get_db() as conn:
        map_row = conn.execute("SELECT * FROM maps WHERE id = ? AND deleted_at IS NULL", (map_id,)).fetchone()
        if map_row is None:
            raise NotFound("脑图不存在或已被删除")
        ver = conn.execute(
            "SELECT * FROM map_versions WHERE id = ? AND map_id = ?", (version_id, map_id)
        ).fetchone()
        if ver is None:
            raise NotFound("历史版本不存在")
        snap = json.loads(ver["snapshot_json"])
        ensure_history(conn, map_id)
        backup = create_version(conn, map_id, "恢复前自动备份", "before_restore", auto=True)
        restore_snapshot(conn, map_id, snap)
        label = f"恢复到版本「{ver['label'] or ver['created_at']}」"
        push_revision(conn, map_id, label)
        return {
            "ok": True, "map_id": map_id, "restored_version_id": version_id,
            "restored_label": ver["label"], "backup_version_id": backup["id"],
            "history": history_state(conn, map_id),
        }
