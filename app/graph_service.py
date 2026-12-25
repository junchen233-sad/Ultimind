"""脑图查询与编辑：图谱读取、概念/关系详情、编辑操作、分组、移除资料贡献。

所有改图操作都走 `_mutate(map_id, label, fn)`：
  ensure_history（首次改动前把当前状态记为基线）→ 执行修改 → push_revision（写入新快照）。
因此撤销 / 重做对这里的每个动作都生效（包括级联删除、分组、移除资料贡献）。

v0.7：旧「引用传送门 / 粘贴引用（map_refs）」已整体移除，跨组引用改由「小概念」出现位置表达
（display='small' 的概念行，与正常节点共用同一 entity_id）。
"""

from __future__ import annotations

import json

from . import map_store, small_concepts
from .constants import GRAPH_TYPES, NODE_KINDS, RELATION_TYPES
from .db import get_db, now_iso
from .errors import BadInput, Conflict, NotFound
from .extraction import fold_key, norm_key

MAX_NAME = 60
MAX_TEXT = 600
# 概念详情里相邻概念的阅读顺序：先看整体/上位，再看推导与因果，最后对立/制度（related 单独展示）
# 优先级统一由 constants.RELATION_TYPES[*]["priority"] 提供（v0.6 起新增 precedes/requires/问题结构关系）
RELATION_PRIORITY = {t: int(meta.get("priority", 9)) for t, meta in RELATION_TYPES.items()}


# ---------------------------------------------------------------- 基础读取

def _require_map(conn, map_id: int):
    row = conn.execute("SELECT * FROM maps WHERE id = ? AND deleted_at IS NULL", (map_id,)).fetchone()
    if row is None:
        raise NotFound("脑图不存在或已被删除")
    return row


def _require_concept(conn, map_id: int, concept_id: int):
    row = conn.execute("SELECT * FROM concepts WHERE id = ? AND map_id = ?", (concept_id, map_id)).fetchone()
    if row is None:
        raise NotFound("概念不存在")
    return row


def _require_relation(conn, map_id: int, relation_id: int):
    row = conn.execute("SELECT * FROM relations WHERE id = ? AND map_id = ?", (relation_id, map_id)).fetchone()
    if row is None:
        raise NotFound("关系不存在")
    return row


def _require_group(conn, map_id: int, group_id: int):
    row = conn.execute("SELECT * FROM map_groups WHERE id = ? AND map_id = ?", (group_id, map_id)).fetchone()
    if row is None:
        raise NotFound("分组不存在")
    return row


def _require_entity(conn, map_id: int, entity_id: int):
    row = conn.execute(
        "SELECT * FROM concept_entities WHERE id = ? AND map_id = ?", (entity_id, map_id)
    ).fetchone()
    if row is None:
        raise NotFound("概念本体不存在")
    return row


def _evidence_for(conn, owner_kind: str, owner_ids: list[int]) -> dict[int, list[dict]]:
    if not owner_ids:
        return {}
    marks = ",".join("?" for _ in owner_ids)
    rows = conn.execute(
        f"""SELECT e.id, e.owner_id, e.document_id, e.chunk_index, e.quote, e.verified, e.created_at,
                   d.title AS document_title
            FROM evidence e LEFT JOIN documents d ON d.id = e.document_id
            WHERE e.owner_kind = ? AND e.owner_id IN ({marks}) ORDER BY e.id""",
        (owner_kind, *owner_ids),
    ).fetchall()
    out: dict[int, list[dict]] = {}
    for r in rows:
        out.setdefault(r["owner_id"], []).append({
            "id": r["id"], "document_id": r["document_id"], "document_title": r["document_title"] or "",
            "chunk_index": r["chunk_index"], "quote": r["quote"], "verified": bool(r["verified"]),
        })
    return out


def _delete_relations(conn, map_id: int, rel_ids: list[int]) -> None:
    for rid in rel_ids:
        conn.execute("DELETE FROM evidence WHERE owner_kind = 'relation' AND owner_id = ?", (rid,))
        conn.execute("DELETE FROM relations WHERE id = ?", (rid,))


def _delete_occurrences(conn, map_id: int, concept_ids: list[int]) -> dict:
    """删除一批出现位置及其相连关系、证据、分组枢纽/入口引用。返回计数。"""
    ids = sorted({int(c) for c in concept_ids})
    if not ids:
        return {"relations_deleted": 0, "occurrences_deleted": 0}
    marks = ",".join("?" for _ in ids)
    rel_ids = [r["id"] for r in conn.execute(
        f"SELECT id FROM relations WHERE map_id = ? AND (source_id IN ({marks}) OR target_id IN ({marks}))",
        (map_id, *ids, *ids),
    )]
    _delete_relations(conn, map_id, rel_ids)
    conn.execute(f"DELETE FROM evidence WHERE map_id = ? AND owner_kind = 'node' AND owner_id IN ({marks})", (map_id, *ids))
    conn.execute(
        f"UPDATE map_groups SET hub_id = NULL WHERE map_id = ? AND hub_id IN ({marks})", (map_id, *ids)
    )
    conn.execute(
        f"UPDATE maps SET entry_concept_id = NULL WHERE id = ? AND entry_concept_id IN ({marks})", (map_id, *ids)
    )
    conn.execute(f"DELETE FROM concepts WHERE map_id = ? AND id IN ({marks})", (map_id, *ids))
    return {"relations_deleted": len(rel_ids), "occurrences_deleted": len(ids)}


def _ensure_entity_for_concept(conn, map_id: int, row):
    """自愈：旧数据 / 异常数据里出现位置没有对应本体时，按它 1:1 补一条。"""
    now = now_iso()
    cur = conn.execute(
        "INSERT INTO concept_entities(map_id, kind, name, norm_key, definition, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (map_id, row["node_kind"] or "concept", row["name"], row["norm_key"], row["definition"], now, now),
    )
    eid = int(cur.lastrowid)
    conn.execute("UPDATE concepts SET entity_id = ? WHERE id = ?", (eid, row["id"]))
    return _require_entity(conn, map_id, eid)


def _entity_occurrences(conn, map_id: int, entity_id: int, include_auto: bool = False) -> list[dict]:
    """本体的出现位置；默认不含自动生成的小概念 / 替身节点（v0.7：它们不是真实出现位置）。"""
    auto_sql = "" if include_auto else " AND c.auto_created = 0"
    rows = conn.execute(
        f"""SELECT c.id, c.name, c.alias, c.group_id, c.origin, c.mastery, c.role, c.node_kind, c.definition,
                  g.name AS group_name
           FROM concepts c LEFT JOIN map_groups g ON g.id = c.group_id AND g.map_id = c.map_id
           WHERE c.map_id = ? AND c.entity_id = ?{auto_sql} ORDER BY c.id""",
        (map_id, entity_id),
    ).fetchall()
    return [dict(r) for r in rows]


def _aggregate_entity_relations(conn, map_id: int, entity_id: int) -> list[dict]:
    """本体详情：把各出现位置的关系按（对端本体、类型、方向）聚合去重，标出出现在哪些语境。"""
    occ = _entity_occurrences(conn, map_id, entity_id, include_auto=True)
    if not occ:
        return []
    occ_ids = [o["id"] for o in occ]
    occ_group = {o["id"]: (o["group_name"] or "") for o in occ}
    marks = ",".join("?" for _ in occ_ids)
    rows = conn.execute(
        f"""SELECT r.id, r.source_id, r.target_id, r.type, r.explanation,
                   s.entity_id AS source_entity, t.entity_id AS target_entity,
                   s.name AS source_name, t.name AS target_name
            FROM relations r JOIN concepts s ON s.id = r.source_id JOIN concepts t ON t.id = r.target_id
            WHERE r.map_id = ? AND (r.source_id IN ({marks}) OR r.target_id IN ({marks})) ORDER BY r.id""",
        (map_id, *occ_ids, *occ_ids),
    ).fetchall()
    grouped: dict[tuple, dict] = {}
    for r in rows:
        out = r["source_id"] in occ_group
        other_entity = r["target_entity"] if out else r["source_entity"]
        other_name = r["target_name"] if out else r["source_name"]
        local_id = r["source_id"] if out else r["target_id"]
        key = (other_entity, r["type"], "out" if out else "in")
        item = grouped.get(key)
        if item is None:
            item = {
                "key": f"{other_entity}:{r['type']}:{'out' if out else 'in'}",
                "other_entity_id": other_entity, "other_name": other_name,
                "type": r["type"], "direction": "out" if out else "in",
                "explanation": r["explanation"], "relation_ids": [], "occurrences": [],
            }
            grouped[key] = item
        item["relation_ids"].append(r["id"])
        ctx = {"concept_id": local_id, "group_name": occ_group.get(local_id, "")}
        if ctx not in item["occurrences"]:
            item["occurrences"].append(ctx)
    items = list(grouped.values())
    items.sort(key=lambda it: (
        RELATION_PRIORITY.get(it["type"], 9), 0 if it["direction"] == "out" else 1, it["other_entity_id"] or 0,
    ))
    return items


def _docs_by_node(conn, map_id: int) -> dict[int, list[dict]]:
    rows = conn.execute(
        """SELECT ns.node_id, d.id AS doc_id, d.title
           FROM node_sources ns JOIN concepts c ON c.id = ns.node_id JOIN documents d ON d.id = ns.document_id
           WHERE c.map_id = ? ORDER BY d.id""",
        (map_id,),
    ).fetchall()
    out: dict[int, list[dict]] = {}
    for r in rows:
        out.setdefault(r["node_id"], []).append({"id": r["doc_id"], "title": r["title"]})
    return out


def _docs_by_relation(conn, map_id: int) -> dict[int, list[dict]]:
    rows = conn.execute(
        """SELECT rs.relation_id, d.id AS doc_id, d.title
           FROM relation_sources rs JOIN relations r ON r.id = rs.relation_id JOIN documents d ON d.id = rs.document_id
           WHERE r.map_id = ? ORDER BY d.id""",
        (map_id,),
    ).fetchall()
    out: dict[int, list[dict]] = {}
    for r in rows:
        out.setdefault(r["relation_id"], []).append({"id": r["doc_id"], "title": r["title"]})
    return out


def get_graph(map_id: int) -> dict:
    with get_db() as conn:
        _require_map(conn, map_id)
        concept_rows = conn.execute(
            "SELECT * FROM concepts WHERE map_id = ? ORDER BY id", (map_id,)
        ).fetchall()
        relation_rows = conn.execute(
            "SELECT * FROM relations WHERE map_id = ? ORDER BY id", (map_id,)
        ).fetchall()
        group_rows = conn.execute(
            "SELECT g.*, c.name AS hub_name FROM map_groups g "
            "LEFT JOIN concepts c ON c.id = g.hub_id AND c.map_id = g.map_id "
            "WHERE g.map_id = ? ORDER BY g.sort_order, g.id",
            (map_id,),
        ).fetchall()
        ref_rows = None  # v0.7：旧传送门引用已移除
        map_meta = conn.execute(
            "SELECT graph_type, type_source, type_evidence_json, learner_profile_json, limits_json "
            "FROM maps WHERE id = ?", (map_id,),
        ).fetchone()
        evidence_by_owner = _evidence_for(conn, "node", [r["id"] for r in concept_rows])
        docs_node = _docs_by_node(conn, map_id)
        docs_rel = _docs_by_relation(conn, map_id)
        chained = {r["relation_id"] for r in conn.execute(
            "SELECT tc.relation_id FROM thought_chains tc JOIN relations r ON r.id = tc.relation_id WHERE r.map_id = ?",
            (map_id,),
        )}
        analyzed = {r["relation_id"] for r in conn.execute(
            "SELECT ca.relation_id FROM causal_analyses ca JOIN relations r ON r.id = ca.relation_id WHERE r.map_id = ?",
            (map_id,),
        )}
        degree: dict[int, int] = {}
        for rel in relation_rows:
            if not RELATION_TYPES.get(rel["type"], {}).get("on_graph", True):
                continue
            degree[rel["source_id"]] = degree.get(rel["source_id"], 0) + 1
            degree[rel["target_id"]] = degree.get(rel["target_id"], 0) + 1
        # 新问题图：题干组 → related → hidden 条件条目；给条件及其小概念出现位置标出所属题干组
        concept_by_id = {int(r["id"]): r for r in concept_rows}
        stem_group_ids = {
            int(r["id"]) for r in concept_rows
            if (r["node_kind"] or "concept") == "stem_group"
        }
        stem_by_node: dict[int, int] = {}
        stem_by_entity: dict[int, int] = {}
        if stem_group_ids:
            for rel in relation_rows:
                if rel["type"] != "related" or int(rel["source_id"]) not in stem_group_ids:
                    continue
                tgt = concept_by_id.get(int(rel["target_id"]))
                if tgt is None or (tgt["node_kind"] or "concept") != "condition":
                    continue
                stem_by_node[int(tgt["id"])] = int(rel["source_id"])
                if tgt["entity_id"] is not None:
                    stem_by_entity[int(tgt["entity_id"])] = int(rel["source_id"])
        nodes = [
            {
                "id": row["id"],
                "name": row["name"],
                "definition": row["definition"],
                "context": row["context"],
                "degree": degree.get(row["id"], 0),
                "group_id": row["group_id"],
                "user_edited": row["user_edited"],
                "pinned": row["pos_x"] is not None and row["pos_y"] is not None,
                "pos_x": row["pos_x"],
                "pos_y": row["pos_y"],
                "documents": docs_node.get(row["id"], []),
                "entity_id": row["entity_id"],
                "node_kind": row["node_kind"] or "concept",
                "alias": row["alias"],
                "definition_custom": row["definition_custom"],
                "origin": row["origin"] or "ai",
                "mastery": row["mastery"] or "",
                "role": row["role"] or "",
                "full_text": row["full_text"] or "",
                "display": row["display"] or "normal",
                "auto_created": int(row["auto_created"] or 0),
                "auto_key": row["auto_key"] or "",
                "stem_group_id": stem_by_node.get(int(row["id"])) or (
                    stem_by_entity.get(int(row["entity_id"]))
                    if row["entity_id"] is not None else None
                ),
                "evidence_count": len(evidence_by_owner.get(row["id"], [])),
            }
            for row in concept_rows
        ]
        edges = [
            {
                "id": row["id"],
                "source": row["source_id"],
                "target": row["target_id"],
                "type": row["type"],
                "explanation": row["explanation"],
                "curve": row["curve"],
                "origin": row["origin"] or "ai",
                "user_edited": row["user_edited"],
                "has_chain": row["id"] in chained,
                "has_causal_analysis": row["id"] in analyzed,
                "documents": docs_rel.get(row["id"], []),
            }
            for row in relation_rows
            # related（on_graph=False）不画在画布上：只出现在概念详情的「相关概念」里
            if RELATION_TYPES.get(row["type"], {}).get("on_graph", True)
        ]
        groups = [
            {
                "id": g["id"], "name": g["name"], "hub_id": g["hub_id"], "hub_name": g["hub_name"] or "",
                "sort_order": g["sort_order"],
                "member_count": sum(1 for n in nodes if n["group_id"] == g["id"]),
            }
            for g in group_rows
        ]
        refs: list[dict] = []
        entry_row = conn.execute(
            "SELECT c.id, c.name FROM maps m JOIN concepts c ON c.id = m.entry_concept_id AND c.map_id = m.id "
            "WHERE m.id = ?",
            (map_id,),
        ).fetchone()
        entry = {"id": entry_row["id"], "name": entry_row["name"]} if entry_row is not None else None

        def _json(text, fallback):
            try:
                value = json.loads(text or "")
                return value if isinstance(value, type(fallback)) else fallback
            except Exception:
                return fallback

        graph_type = map_meta["graph_type"] if map_meta is not None and map_meta["graph_type"] in GRAPH_TYPES else "knowledge"
        cur_row = conn.execute("SELECT history_cursor FROM maps WHERE id = ?", (map_id,)).fetchone()
        return {
            "map_id": map_id, "nodes": nodes, "edges": edges, "groups": groups, "refs": refs, "entry": entry,
            "seq": int(cur_row["history_cursor"]) if cur_row is not None else 0,
            "graph_type": graph_type,
            "type_source": (map_meta["type_source"] if map_meta is not None else "default"),
            "type_evidence": _json(map_meta["type_evidence_json"], {}) if map_meta is not None else {},
            "learner_profile": _json(map_meta["learner_profile_json"], {}) if map_meta is not None else {},
            "limits": _json(map_meta["limits_json"], {}) if map_meta is not None else {},
        }


def get_concept(concept_id: int) -> dict:
    with get_db() as conn:
        row = conn.execute(
            "SELECT c.*, g.name AS group_name FROM concepts c "
            "LEFT JOIN map_groups g ON g.id = c.group_id AND g.map_id = c.map_id WHERE c.id = ?",
            (concept_id,),
        ).fetchone()
        if row is None:
            raise NotFound("概念不存在")
        docs = conn.execute(
            """SELECT d.id, d.title FROM node_sources ns JOIN documents d ON d.id = ns.document_id
               WHERE ns.node_id = ? ORDER BY d.id""",
            (concept_id,),
        ).fetchall()
        # v0.7：同一概念本体（entity）的多个出现位置（含小概念）共享详情：关系按本体聚合
        entity_ids = [int(concept_id)]
        if row["entity_id"] is not None:
            entity_ids = [int(x["id"]) for x in conn.execute(
                "SELECT id FROM concepts WHERE map_id = ? AND entity_id = ?", (row["map_id"], row["entity_id"])
            ).fetchall()]
        ent_marks = ",".join("?" for _ in entity_ids)
        relations = conn.execute(
            f"""SELECT r.id, r.source_id, r.target_id, r.type, r.explanation, r.curve, r.user_edited,
                      s.name AS source_name, t.name AS target_name,
                      COALESCE(s.entity_id, s.id) AS source_entity,
                      COALESCE(t.entity_id, t.id) AS target_entity
               FROM relations r
               JOIN concepts s ON s.id = r.source_id
               JOIN concepts t ON t.id = r.target_id
               WHERE r.source_id IN ({ent_marks}) OR r.target_id IN ({ent_marks})
               ORDER BY r.id""",
            tuple(entity_ids) + tuple(entity_ids),
        ).fetchall()
        ent_id_set = set(entity_ids)
        rel_items: list[dict] = []
        related_items: list[dict] = []
        seen_rel_keys: set[tuple] = set()
        hidden_rows = conn.execute(
            "SELECT id, entity_id, name, definition, full_text FROM concepts "
            "WHERE map_id = ? AND node_kind = 'condition' AND display = 'hidden' ORDER BY id",
            (row["map_id"],),
        ).fetchall()
        hidden_ids = {int(x["id"]) for x in hidden_rows}
        hidden_by_id = {int(x["id"]): x for x in hidden_rows}
        for r in relations:
            on_graph = RELATION_TYPES.get(r["type"], {}).get("on_graph", True)
            out = int(r["source_id"]) in ent_id_set
            # 同一本体的多个出现位置（含小概念）可能各自带一份同义关系：详情里按 (方向, 类型, 对端本体) 去重
            other_entity = r["target_entity"] if out else r["source_entity"]
            rel_key = (r["type"], "out" if out else "in", other_entity)
            if rel_key in seen_rel_keys:
                continue
            seen_rel_keys.add(rel_key)
            item = {
                "id": r["id"], "source": r["source_id"], "target": r["target_id"],
                "source_name": r["source_name"], "target_name": r["target_name"],
                "type": r["type"], "explanation": r["explanation"], "curve": r["curve"],
                "user_edited": r["user_edited"],
                "direction": "out" if out else "in",
            }
            if on_graph:
                rel_items.append(item)
            else:
                companion = int(r["target_id"]) if out else int(r["source_id"])
                if companion in hidden_ids and (row["node_kind"] or "concept") != "stem_group":
                    continue
                if companion in hidden_ids and r["type"] == "related":
                    # 题干条件条目由 conditions 字段单独返回，不混进通用「相关概念」列表
                    continue
                related_items.append({
                    "id": r["id"],
                    "concept_id": r["target_id"] if out else r["source_id"],
                    "concept_name": r["target_name"] if out else r["source_name"],
                    "type": r["type"],
                    "explanation": r["explanation"],
                    "direction": "out" if out else "in",
                })
        # 相邻概念按学习顺序排：上位/整体 → 推导 → 因果 → 对立/制度；同类里以本概念为起点的在前
        rel_items.sort(key=lambda it: (
            RELATION_PRIORITY.get(it["type"], 9), 0 if it["direction"] == "out" else 1, it["id"],
        ))
        related_items.sort(key=lambda it: (0 if it["direction"] == "out" else 1, it["id"]))

        conditions: list[dict] = []
        if (row["node_kind"] or "concept") == "stem_group" and entity_ids:
            marks = ",".join("?" for _ in entity_ids)
            cond_rows = conn.execute(
                f"""SELECT c.id, c.entity_id, c.name, c.definition, c.full_text
                    FROM relations r JOIN concepts c ON c.id = r.target_id
                    WHERE r.map_id = ? AND r.type = 'related' AND r.source_id IN ({marks})
                      AND c.node_kind = 'condition' AND c.display = 'hidden'
                    ORDER BY r.id""",
                (row["map_id"], *entity_ids),
            ).fetchall()
            seen_cond: set[int] = set()
            for cr in cond_rows:
                cid = int(cr["id"])
                if cid in seen_cond:
                    continue
                seen_cond.add(cid)
                cond_rels = []
                for rr in conn.execute(
                    """SELECT r.id, r.source_id, r.target_id, r.type, r.explanation,
                              s.name AS source_name, t.name AS target_name,
                              s.node_kind AS source_kind, t.node_kind AS target_kind,
                              s.display AS source_display, t.display AS target_display
                       FROM relations r JOIN concepts s ON s.id = r.source_id JOIN concepts t ON t.id = r.target_id
                       WHERE r.map_id = ? AND (r.source_id = ? OR r.target_id = ?)
                         AND s.node_kind = 'condition' AND t.node_kind = 'condition'
                       ORDER BY r.id""",
                    (row["map_id"], cid, cid),
                ).fetchall():
                    out_dir = int(rr["source_id"]) == cid
                    cond_rels.append({
                        "id": rr["id"], "type": rr["type"],
                        "direction": "out" if out_dir else "in",
                        "other_id": rr["target_id"] if out_dir else rr["source_id"],
                        "other_name": rr["target_name"] if out_dir else rr["source_name"],
                        "other_display": rr["target_display"] if out_dir else rr["source_display"],
                        "explanation": rr["explanation"],
                    })
                conditions.append({
                    "id": cid,
                    "entity_id": cr["entity_id"],
                    "name": cr["name"],
                    "text": cr["full_text"] or cr["definition"] or cr["name"],
                    "relations": cond_rels,
                })
        ref_count = 0
        entity_id = row["entity_id"]
        # 新问题图：条件及其小概念标出所属题干组，供详情/跳转定位题干组（与 get_graph 的 stem_group_id 一致）
        stem_group_id = None
        if (row["node_kind"] or "concept") == "condition":
            sg_row = conn.execute(
                "SELECT r.source_id FROM relations r JOIN concepts c ON c.id = r.target_id "
                "WHERE r.map_id = ? AND r.type = 'related' AND c.node_kind = 'condition' AND c.display = 'hidden' "
                "AND (c.id = ? OR (c.entity_id IS NOT NULL AND c.entity_id = ?)) ORDER BY r.id LIMIT 1",
                (row["map_id"], int(row["id"]), entity_id if entity_id is not None else -1),
            ).fetchone()
            if sg_row is not None and sg_row["source_id"] is not None:
                stem_group_id = int(sg_row["source_id"])
        entity_row = None
        if entity_id is not None:
            entity_row = conn.execute(
                "SELECT * FROM concept_entities WHERE id = ? AND map_id = ?", (entity_id, row["map_id"])
            ).fetchone()
        occurrences = _entity_occurrences(conn, row["map_id"], entity_id) if entity_row is not None else []
        evidence = _evidence_for(conn, "node", [concept_id]).get(concept_id, [])
        return {
            "id": row["id"],
            "map_id": row["map_id"],
            "name": row["name"],
            "definition": row["definition"],
            "context": row["context"],
            "group_id": row["group_id"],
            "group_name": row["group_name"] or "",
            "user_edited": row["user_edited"],
            "pinned": row["pos_x"] is not None and row["pos_y"] is not None,
            "pos_x": row["pos_x"],
            "pos_y": row["pos_y"],
            "ref_count": ref_count,
            "documents": [{"id": d["id"], "title": d["title"]} for d in docs],
            "relations": rel_items,
            "related": related_items,
            "conditions": conditions,
            "entity_id": entity_id,
            "node_kind": row["node_kind"] or "concept",
            "alias": row["alias"],
            "definition_custom": row["definition_custom"],
            "origin": row["origin"] or "ai",
            "mastery": row["mastery"] or "",
            "role": row["role"] or "",
            "full_text": row["full_text"] or "",
            "display": row["display"] or "normal",
            "auto_created": int(row["auto_created"] or 0),
            "auto_key": row["auto_key"] or "",
            "stem_group_id": stem_group_id,
            "evidence": evidence,
            "entity": {
                "id": entity_row["id"], "kind": entity_row["kind"], "name": entity_row["name"],
                "definition": entity_row["definition"], "occurrence_count": len(occurrences),
            } if entity_row is not None else None,
            "occurrences": [
                {
                    "id": o["id"], "name": o["name"], "alias": o["alias"], "group_id": o["group_id"],
                    "group_name": o["group_name"] or "", "origin": o["origin"], "mastery": o["mastery"] or "",
                    "role": o["role"] or "", "is_current": o["id"] == concept_id,
                }
                for o in occurrences
            ],
            "entity_relations": _aggregate_entity_relations(conn, row["map_id"], entity_id) if entity_row is not None else [],
        }


def get_relation(relation_id: int) -> dict:
    with get_db() as conn:
        row = conn.execute(
            """SELECT r.*, s.name AS source_name, s.definition AS source_definition, s.context AS source_context,
                      t.name AS target_name, t.definition AS target_definition, t.context AS target_context
               FROM relations r
               JOIN concepts s ON s.id = r.source_id
               JOIN concepts t ON t.id = r.target_id
               WHERE r.id = ?""",
            (relation_id,),
        ).fetchone()
        if row is None:
            raise NotFound("关系不存在")
        docs = [dict(d) for d in conn.execute(
            """SELECT d.id, d.title FROM relation_sources rs JOIN documents d ON d.id = rs.document_id
               WHERE rs.relation_id = ? ORDER BY d.id""",
            (relation_id,),
        )]
        has_chain = conn.execute("SELECT 1 FROM thought_chains WHERE relation_id = ?", (relation_id,)).fetchone() is not None
        has_causal = conn.execute("SELECT 1 FROM causal_analyses WHERE relation_id = ?", (relation_id,)).fetchone() is not None
        evidence = _evidence_for(conn, "relation", [relation_id]).get(relation_id, [])
        return {
            "id": row["id"],
            "map_id": row["map_id"],
            "source": row["source_id"],
            "target": row["target_id"],
            "source_name": row["source_name"],
            "target_name": row["target_name"],
            "type": row["type"],
            "explanation": row["explanation"],
            "curve": row["curve"],
            "origin": row["origin"] or "ai",
            "user_edited": row["user_edited"],
            "evidence": evidence,
            "document_id": None,
            "documents": docs,
            "source_definition": row["source_definition"],
            "source_context": row["source_context"],
            "target_definition": row["target_definition"],
            "target_context": row["target_context"],
            "has_chain": has_chain,
            "has_causal_analysis": has_causal,
        }


# ---------------------------------------------------------------- 通用修改包装

def _mutate(map_id: int, label: str, fn):
    with get_db() as conn:
        _require_map(conn, map_id)
        map_store.ensure_history(conn, map_id)
        result = fn(conn)
        small_concepts.sync_small_concepts(conn, map_id)
        map_store.push_revision(conn, map_id, label)
        return result


def _clean_name(raw) -> str:
    name = " ".join(str(raw or "").split())[:MAX_NAME]
    if not name:
        raise BadInput("概念名称不能为空")
    return name


def _valid_type(raw) -> str:
    value = str(raw or "").strip().lower()
    if value not in RELATION_TYPES:
        raise BadInput(f"未知的关系类型：{raw}")
    return value


def _require_type_for_map(conn, map_id: int, relation_type: str) -> None:
    """关系类型必须属于当前脑图类型的白名单（知识点 / 课程 / 问题 各自允许的关系不同）。"""
    row = conn.execute("SELECT graph_type FROM maps WHERE id = ?", (map_id,)).fetchone()
    graph_type = (row["graph_type"] if row is not None and row["graph_type"] else "knowledge")
    graphs = RELATION_TYPES.get(relation_type, {}).get("graphs") or list(GRAPH_TYPES)
    if graph_type not in graphs:
        label = RELATION_TYPES.get(relation_type, {}).get("label", relation_type)
        raise BadInput(f"「{label}」关系不适用于当前类型的脑图（{graph_type}）")


# ---------------------------------------------------------------- 概念编辑

def create_concept(map_id: int, *, name: str, definition: str = "", context: str = "",
                   group_id: int | None = None, x: float | None = None, y: float | None = None,
                   entity_id: int | None = None, alias: str | None = None,
                   node_kind: str = "concept", origin: str = "user", mastery: str = "") -> dict:
    """新建概念：默认新建本体 + 出现位置；传 entity_id 则引用已有本体新增一个出现位置。"""
    node_kind = str(node_kind or "concept").strip().lower()
    if node_kind not in NODE_KINDS:
        raise BadInput(f"未知的节点种类：{node_kind}")
    name = _clean_name(name) if name else ""
    definition = str(definition or "").strip()[:MAX_TEXT]
    context = str(context or "").strip()[:MAX_TEXT]
    alias_clean = " ".join(str(alias or "").split())[:MAX_NAME] or None
    mastery_clean = str(mastery or "").strip().lower()
    if mastery_clean not in ("", "known"):
        raise BadInput("掌握状态不合法")

    def op(conn):
        if group_id is not None:
            _require_group(conn, map_id, group_id)
        px = py = None
        if x is not None and y is not None:
            try:
                px, py = float(x), float(y)
            except (TypeError, ValueError):
                raise BadInput("粘贴位置不合法")
            if px != px or py != py or abs(px) > 1e7 or abs(py) > 1e7:
                raise BadInput("粘贴位置不合法")
        now = now_iso()
        display_name = name or alias_clean
        if entity_id is not None:
            try:
                eid = int(entity_id)
            except (TypeError, ValueError):
                raise BadInput("概念 ID 不合法")
            entity = _require_entity(conn, map_id, eid)
            if entity["kind"] != node_kind:
                raise BadInput("引用的已有概念与当前节点种类不一致")
            display_name = name or alias_clean or entity["name"]
            if not display_name:
                raise BadInput("概念名称不能为空")
            eff_alias = alias_clean if alias_clean and alias_clean != entity["name"] else (
                display_name if display_name != entity["name"] else None
            )
            eff_def = definition or entity["definition"]
            custom = 1 if eff_def != entity["definition"] else 0
            cur = conn.execute(
                """INSERT INTO concepts(map_id, entity_id, node_kind, name, norm_key, alias, definition,
                                        definition_custom, context, group_id, origin, mastery, user_edited,
                                        pos_x, pos_y, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?)""",
                (map_id, eid, node_kind, display_name, norm_key(display_name), eff_alias, eff_def, custom,
                 context, group_id, origin, mastery_clean, px, py, now, now),
            )
            return int(cur.lastrowid), f"引用已有概念「{entity['name']}」新建出现位置"
        if not display_name:
            raise BadInput("概念名称不能为空")
        ecur = conn.execute(
            "INSERT INTO concept_entities(map_id, kind, name, norm_key, definition, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (map_id, node_kind, display_name, norm_key(display_name), definition, now, now),
        )
        eid = int(ecur.lastrowid)
        eff_alias = alias_clean if alias_clean and alias_clean != display_name else None
        cur = conn.execute(
            """INSERT INTO concepts(map_id, entity_id, node_kind, name, norm_key, alias, definition,
                                    definition_custom, context, group_id, origin, mastery, user_edited,
                                    pos_x, pos_y, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, 1, ?, ?, ?, ?)""",
            (map_id, eid, node_kind, display_name, norm_key(display_name), eff_alias, definition,
             context, group_id, origin, mastery_clean, px, py, now, now),
        )
        return int(cur.lastrowid), f"新建概念「{display_name}」"

    holder: dict = {}

    def op_wrap(conn):
        cid, label = op(conn)
        holder["label"] = label
        return cid

    with get_db() as conn:
        _require_map(conn, map_id)
        map_store.ensure_history(conn, map_id)
        concept_id = op_wrap(conn)
        small_concepts.sync_small_concepts(conn, map_id)
        map_store.push_revision(conn, map_id, holder["label"])
    return get_concept(concept_id)


def update_concept(map_id: int, concept_id: int, fields: dict) -> dict:
    """编辑出现位置 / 本体。

    fields 支持：
      - name / definition：配合 scope='occurrence'（默认，仅当前语境）或 scope='entity'（改本体并同步未覆盖的位置）
      - alias：当前语境别名（空 = 清除别名、跟随本体名）
      - context / group_id：当前语境
      - entity_id：改概念 ID（并入已有本体；拆出请用拆分接口）
      - mastery：'' | 'known'
    """
    fields = fields or {}
    scope = str(fields.get("scope") or "occurrence").strip().lower()
    if scope not in ("occurrence", "entity"):
        raise BadInput("scope 只能是 occurrence 或 entity")

    with get_db() as conn:
        _require_map(conn, map_id)
        map_store.ensure_history(conn, map_id)
        row = _require_concept(conn, map_id, concept_id)
        entity = None
        if row["entity_id"] is not None:
            entity = conn.execute(
                "SELECT * FROM concept_entities WHERE id = ? AND map_id = ?", (row["entity_id"], map_id)
            ).fetchone()
        if entity is None:
            entity = _ensure_entity_for_concept(conn, map_id, row)
        now = now_iso()
        labels: list[str] = []

        def reload():
            nonlocal row, entity
            row = _require_concept(conn, map_id, concept_id)
            entity = _require_entity(conn, map_id, int(row["entity_id"]))

        # ---- 概念 ID（身份）：并入另一个已有本体
        if fields.get("entity_id") is not None:
            try:
                new_eid = int(fields["entity_id"])
            except (TypeError, ValueError):
                raise BadInput("概念 ID 不合法")
            if new_eid != int(row["entity_id"]):
                target = _require_entity(conn, map_id, new_eid)
                if target["kind"] != (row["node_kind"] or "concept"):
                    raise BadInput("不能把出现位置并入不同种类的概念（例如把概念并入步骤）")
                old_display = row["name"]
                old_def = row["definition"] or ""
                conn.execute(
                    "UPDATE concepts SET entity_id = ?, updated_at = ? WHERE id = ? AND map_id = ?",
                    (new_eid, now, concept_id, map_id),
                )
                reload()
                # 并入后保留原显示名与当前语境定义：原名不等于新本体名时记为别名
                if old_display != target["name"] and not (row["alias"] or "").strip():
                    conn.execute(
                        "UPDATE concepts SET alias = ?, updated_at = ? WHERE id = ? AND map_id = ?",
                        (old_display, now, concept_id, map_id),
                    )
                if old_def != (target["definition"] or "") and not row["definition_custom"]:
                    conn.execute(
                        "UPDATE concepts SET definition_custom = 1, updated_at = ? WHERE id = ? AND map_id = ?",
                        (now, concept_id, map_id),
                    )
                reload()
                labels.append(f"把出现位置并入概念「{target['name']}」")

        # ---- 掌握状态
        if "mastery" in fields:
            m = str(fields["mastery"] or "").strip().lower()
            if m not in ("", "known"):
                raise BadInput("掌握状态不合法")
            if m != (row["mastery"] or ""):
                conn.execute(
                    "UPDATE concepts SET mastery = ?, updated_at = ? WHERE id = ? AND map_id = ?",
                    (m, now, concept_id, map_id),
                )
                labels.append("标记为已掌握" if m == "known" else "取消已掌握标记")

        # ---- 名称（当前语境 / 概念本体）
        if "name" in fields:
            new_name = _clean_name(fields["name"])
            if scope == "entity":
                if new_name != entity["name"]:
                    old_entity_name = entity["name"]
                    conn.execute(
                        "UPDATE concept_entities SET name = ?, norm_key = ?, updated_at = ? WHERE id = ?",
                        (new_name, norm_key(new_name), now, entity["id"]),
                    )
                    # 同步所有未设别名的出现位置；设了别名的保持自己的叫法
                    conn.execute(
                        "UPDATE concepts SET name = ?, norm_key = ?, updated_at = ? "
                        "WHERE map_id = ? AND entity_id = ? AND (alias IS NULL OR alias = '')",
                        (new_name, norm_key(new_name), now, map_id, entity["id"]),
                    )
                    reload()
                    labels.append(f"重命名概念本体「{old_entity_name}」→「{new_name}」（同步所有未设别名的位置）")
            else:
                if new_name != row["name"]:
                    alias_val = None if new_name == entity["name"] else new_name
                    conn.execute(
                        "UPDATE concepts SET name = ?, norm_key = ?, alias = ?, user_edited = 1, updated_at = ? "
                        "WHERE id = ? AND map_id = ?",
                        (new_name, norm_key(new_name), alias_val, now, concept_id, map_id),
                    )
                    labels.append(
                        f"重命名概念「{row['name']}」→「{new_name}」"
                        + ("（仅当前语境，设为别名）" if alias_val else "（跟随本体名）")
                    )

        # ---- 别名（显式设置 / 清除）
        if "alias" in fields:
            a = " ".join(str(fields["alias"] or "").split())[:MAX_NAME] or None
            if a is not None and a == entity["name"]:
                a = None
            new_name = a or entity["name"]
            if a != row["alias"] or new_name != row["name"]:
                conn.execute(
                    "UPDATE concepts SET alias = ?, name = ?, norm_key = ?, user_edited = 1, updated_at = ? "
                    "WHERE id = ? AND map_id = ?",
                    (a, new_name, norm_key(new_name), now, concept_id, map_id),
                )
                labels.append(f"设置别名「{a}」" if a else "清除别名（跟随本体名）")

        # ---- 定义（当前语境 / 概念本体）
        if "definition" in fields:
            new_def = str(fields["definition"] or "").strip()[:MAX_TEXT]
            if scope == "entity":
                if new_def != entity["definition"]:
                    conn.execute(
                        "UPDATE concept_entities SET definition = ?, updated_at = ? WHERE id = ?",
                        (new_def, now, entity["id"]),
                    )
                    conn.execute(
                        "UPDATE concepts SET definition = ?, updated_at = ? "
                        "WHERE map_id = ? AND entity_id = ? AND definition_custom = 0",
                        (new_def, now, map_id, entity["id"]),
                    )
                    labels.append(f"更新概念「{entity['name']}」的本体定义（同步未覆盖的位置）")
            else:
                if new_def != row["definition"]:
                    custom = 1 if new_def != entity["definition"] else 0
                    conn.execute(
                        "UPDATE concepts SET definition = ?, definition_custom = ?, user_edited = 1, updated_at = ? "
                        "WHERE id = ? AND map_id = ?",
                        (new_def, custom, now, concept_id, map_id),
                    )
                    labels.append("更新当前语境的解释")

        # ---- 语境
        if "context" in fields:
            new_ctx = str(fields["context"] or "").strip()[:MAX_TEXT]
            if new_ctx != row["context"]:
                conn.execute(
                    "UPDATE concepts SET context = ?, user_edited = 1, updated_at = ? WHERE id = ? AND map_id = ?",
                    (new_ctx, now, concept_id, map_id),
                )
                labels.append("更新语境说明")

        # ---- 分组
        if "group_id" in fields:
            new_group = fields["group_id"]
            if new_group is not None:
                try:
                    new_group = int(new_group)
                except (TypeError, ValueError):
                    raise BadInput("分组 id 不合法")
                _require_group(conn, map_id, new_group)
            if new_group != row["group_id"]:
                px, py = row["pos_x"], row["pos_y"]
                if new_group is not None:
                    px = py = None  # 进入分组后由布局接管位置
                conn.execute(
                    "UPDATE concepts SET group_id = ?, pos_x = ?, pos_y = ?, user_edited = 1, updated_at = ? "
                    "WHERE id = ? AND map_id = ?",
                    (new_group, px, py, now, concept_id, map_id),
                )
                labels.append(
                    f"移动概念「{row['name']}」到分组" if new_group is not None
                    else f"取消概念「{row['name']}」的分组"
                )

        if labels:
            conn.execute(
                "UPDATE concepts SET user_edited = 1, updated_at = ? WHERE id = ? AND map_id = ?",
                (now, concept_id, map_id),
            )
            small_concepts.sync_small_concepts(conn, map_id)
            map_store.push_revision(conn, map_id, "；".join(labels))
    return get_concept(concept_id)


def delete_concept_preview(map_id: int, concept_id: int) -> dict:
    with get_db() as conn:
        _require_map(conn, map_id)
        row = _require_concept(conn, map_id, concept_id)
        rels = conn.execute(
            """SELECT r.id, r.type, r.explanation,
                      s.name AS source_name, t.name AS target_name
               FROM relations r JOIN concepts s ON s.id = r.source_id JOIN concepts t ON t.id = r.target_id
               WHERE r.source_id = ? OR r.target_id = ? ORDER BY r.id""",
            (concept_id, concept_id),
        ).fetchall()
        docs = [dict(r) for r in conn.execute(
            """SELECT d.id, d.title FROM node_sources ns JOIN documents d ON d.id = ns.document_id
               WHERE ns.node_id = ? ORDER BY d.id""", (concept_id,)
        )]
        rel_ids = [r["id"] for r in rels]
        chains = causals = 0
        if rel_ids:
            marks = ",".join("?" for _ in rel_ids)
            chains = conn.execute(f"SELECT COUNT(*) FROM thought_chains WHERE relation_id IN ({marks})", rel_ids).fetchone()[0]
            causals = conn.execute(f"SELECT COUNT(*) FROM causal_analyses WHERE relation_id IN ({marks})", rel_ids).fetchone()[0]
        entity = None
        others: list[dict] = []
        if row["entity_id"] is not None:
            erow = conn.execute(
                "SELECT * FROM concept_entities WHERE id = ? AND map_id = ?", (row["entity_id"], map_id)
            ).fetchone()
            if erow is not None:
                entity = {"id": erow["id"], "name": erow["name"], "kind": erow["kind"]}
                others = [
                    {"id": o["id"], "name": o["name"], "group_name": o["group_name"] or ""}
                    for o in _entity_occurrences(conn, map_id, erow["id"]) if o["id"] != concept_id
                ]
        is_last = len(others) == 0
        # 同时删本体会影响的范围（本体全部出现位置的关系 / 引用）
        entity_scope = None
        if entity is not None and not is_last:
            all_ids = [o["id"] for o in _entity_occurrences(conn, map_id, entity["id"], include_auto=True)]
            marks = ",".join("?" for _ in all_ids)
            e_rels = conn.execute(
                f"SELECT COUNT(*) FROM relations WHERE map_id = ? AND (source_id IN ({marks}) OR target_id IN ({marks}))",
                (map_id, *all_ids, *all_ids),
            ).fetchone()[0]
            entity_scope = {"occurrences": len(all_ids), "relations": e_rels}
        msg = (
            f"删除当前出现位置「{row['name']}」将同时删除 {len(rels)} 条相连关系"
            + (f"、{chains + causals} 条已生成的讲解缓存" if (chains + causals) else "")
            + ("。本体「" + entity["name"] + "」与其他出现位置保留。" if (entity is not None and not is_last) else "。")
            + "此操作可用 Ctrl+Z 撤销。"
        )
        return {
            "concept": {
                "id": row["id"], "name": row["name"], "user_edited": row["user_edited"],
                "entity_id": row["entity_id"], "node_kind": row["node_kind"],
            },
            "relations": [
                {
                    "id": r["id"], "type": r["type"],
                    "label": RELATION_TYPES.get(r["type"], {}).get("label", r["type"]),
                    "source_name": r["source_name"], "target_name": r["target_name"],
                }
                for r in rels
            ],
            "relation_count": len(rels),
            "ref_count": 0,
            "documents": docs,
            "cached_chain_count": chains,
            "cached_causal_count": causals,
            "entity": entity,
            "is_last_occurrence": is_last,
            "other_occurrences": others,
            "occurrence_count": len(others) + 1,
            "delete_entity_scope": entity_scope,
            "message": msg,
        }


def delete_concept(map_id: int, concept_id: int, delete_entity: bool = False) -> dict:
    """删除出现位置（默认保留本体与其他位置）；delete_entity=True 时同时删除本体与它的全部出现位置。"""
    with get_db() as conn:
        _require_map(conn, map_id)
        map_store.ensure_history(conn, map_id)
        row = _require_concept(conn, map_id, concept_id)
        entity = None
        if row["entity_id"] is not None:
            entity = conn.execute(
                "SELECT * FROM concept_entities WHERE id = ? AND map_id = ?", (row["entity_id"], map_id)
            ).fetchone()
        if delete_entity and entity is not None:
            occ_ids = [o["id"] for o in _entity_occurrences(conn, map_id, entity["id"], include_auto=True)]
            counts = _delete_occurrences(conn, map_id, occ_ids)
            conn.execute("DELETE FROM concept_entities WHERE id = ? AND map_id = ?", (entity["id"], map_id))
            label = f"删除概念「{entity['name']}」及其 {len(occ_ids)} 个出现位置"
            result = {
                "deleted": True, "id": concept_id, "name": row["name"], "entity_deleted": True,
                "entity_id": entity["id"], "entity_name": entity["name"],
                "occurrences_deleted": counts["occurrences_deleted"],
                "relations_deleted": counts["relations_deleted"], "refs_deleted": 0,
            }
        else:
            counts = _delete_occurrences(conn, map_id, [concept_id])
            result = {
                "deleted": True, "id": concept_id, "name": row["name"], "entity_deleted": False,
                "entity_id": row["entity_id"],
                "relations_deleted": counts["relations_deleted"], "refs_deleted": 0,
            }
            label = f"删除出现位置「{row['name']}」"
            if entity is not None:
                result["entity_kept"] = True
                result["entity_name"] = entity["name"]
        small_concepts.sync_small_concepts(conn, map_id)
        map_store.push_revision(conn, map_id, label)
    return result


def delete_entity_preview(map_id: int, entity_id: int) -> dict:
    with get_db() as conn:
        _require_map(conn, map_id)
        entity = _require_entity(conn, map_id, entity_id)
        occ = _entity_occurrences(conn, map_id, entity_id)
        ids = [o["id"] for o in occ]
        rel_count = 0
        if ids:
            marks = ",".join("?" for _ in ids)
            rel_count = conn.execute(
                f"SELECT COUNT(*) FROM relations WHERE map_id = ? AND (source_id IN ({marks}) OR target_id IN ({marks}))",
                (map_id, *ids, *ids),
            ).fetchone()[0]
        return {
            "entity": {"id": entity["id"], "name": entity["name"], "kind": entity["kind"]},
            "occurrences": [{"id": o["id"], "name": o["name"], "group_name": o["group_name"] or ""} for o in occ],
            "occurrence_count": len(occ),
            "relation_count": rel_count,
            "ref_count": 0,
            "message": (
                f"删除概念本体「{entity['name']}」将同时删除它的 {len(occ)} 个出现位置、"
                f"{rel_count} 条相连关系。此操作可用 Ctrl+Z 撤销。"
            ),
        }


def delete_entity(map_id: int, entity_id: int) -> dict:
    with get_db() as conn:
        _require_map(conn, map_id)
        map_store.ensure_history(conn, map_id)
        entity = _require_entity(conn, map_id, entity_id)
        occ = _entity_occurrences(conn, map_id, entity_id, include_auto=True)
        ids = [o["id"] for o in occ]
        counts = _delete_occurrences(conn, map_id, ids)
        conn.execute("DELETE FROM concept_entities WHERE id = ? AND map_id = ?", (entity_id, map_id))
        small_concepts.sync_small_concepts(conn, map_id)
        map_store.push_revision(conn, map_id, f"删除概念「{entity['name']}」及其 {len(ids)} 个出现位置")
    return {
        "deleted": True, "entity_id": entity_id, "entity_name": entity["name"],
        "occurrences_deleted": counts["occurrences_deleted"],
        "relations_deleted": counts["relations_deleted"], "refs_deleted": 0,
    }


# ---------------------------------------------------------------- 本体（概念 ID）管理

def list_entities(map_id: int, q: str = "") -> list[dict]:
    with get_db() as conn:
        _require_map(conn, map_id)
        rows = conn.execute(
            """SELECT e.id, e.kind, e.name, e.definition, e.updated_at,
                      (SELECT COUNT(*) FROM concepts c WHERE c.map_id = e.map_id AND c.entity_id = e.id AND c.auto_created = 0) AS occurrence_count
               FROM concept_entities e WHERE e.map_id = ? ORDER BY e.id""",
            (map_id,),
        ).fetchall()
        keyword = (q or "").strip().lower()
        out = []
        for r in rows:
            if keyword and keyword not in r["name"].lower() and keyword not in (r["definition"] or "").lower():
                continue
            out.append({
                "id": r["id"], "kind": r["kind"], "name": r["name"], "definition": (r["definition"] or "")[:120],
                "occurrence_count": r["occurrence_count"], "updated_at": r["updated_at"],
            })
        return out


def get_entity(map_id: int, entity_id: int) -> dict:
    with get_db() as conn:
        _require_map(conn, map_id)
        entity = _require_entity(conn, map_id, entity_id)
        occ = _entity_occurrences(conn, map_id, entity_id)
        occ_ids = [o["id"] for o in occ]
        rel_counts: dict[int, int] = {}
        if occ_ids:
            marks = ",".join("?" for _ in occ_ids)
            for r in conn.execute(
                f"SELECT source_id, target_id FROM relations WHERE map_id = ? AND (source_id IN ({marks}) OR target_id IN ({marks}))",
                (map_id, *occ_ids, *occ_ids),
            ):
                rel_counts[r["source_id"]] = rel_counts.get(r["source_id"], 0) + 1
                rel_counts[r["target_id"]] = rel_counts.get(r["target_id"], 0) + 1
        return {
            "id": entity["id"], "map_id": map_id, "kind": entity["kind"], "name": entity["name"],
            "definition": entity["definition"], "occurrence_count": len(occ),
            "occurrences": [
                {
                    "id": o["id"], "name": o["name"], "alias": o["alias"], "group_id": o["group_id"],
                    "group_name": o["group_name"] or "", "origin": o["origin"], "mastery": o["mastery"] or "",
                    "relation_count": rel_counts.get(o["id"], 0),
                }
                for o in occ
            ],
            "entity_relations": _aggregate_entity_relations(conn, map_id, entity_id),
        }


def merge_entities_preview(map_id: int, source_id: int, target_id: int, collapse_same_group: bool = True) -> dict:
    with get_db() as conn:
        _require_map(conn, map_id)
        source = _require_entity(conn, map_id, source_id)
        target = _require_entity(conn, map_id, target_id)
        if source_id == target_id:
            raise BadInput("不能把概念合并到它自己")
        if source["kind"] != target["kind"]:
            raise BadInput("只能合并同一种类的概念（概念与概念、步骤与步骤）")
        s_occ = _entity_occurrences(conn, map_id, source_id)
        t_occ = _entity_occurrences(conn, map_id, target_id)
        t_groups = {o["group_id"] for o in t_occ if o["group_id"] is not None}
        duplicates, moves = [], []
        for o in s_occ:
            dup = bool(collapse_same_group and o["group_id"] is not None and o["group_id"] in t_groups)
            rec = {
                "id": o["id"], "name": o["name"], "alias": o["alias"], "group_id": o["group_id"],
                "group_name": o["group_name"] or "", "action": "collapse" if dup else "move",
                "name_after": o["name"] if o["name"] != target["name"] else target["name"],
                "alias_after": (o["name"] if o["name"] != target["name"] else None),
            }
            (duplicates if dup else moves).append(rec)
        return {
            "source": {"id": source["id"], "name": source["name"], "occurrence_count": len(s_occ)},
            "target": {"id": target["id"], "name": target["name"], "occurrence_count": len(t_occ)},
            "occurrences": moves,
            "collapsed_occurrences": duplicates,
            "collapse_same_group": bool(collapse_same_group),
            "message": (
                f"把概念「{source['name']}」并入「{target['name']}」：{len(moves)} 个出现位置改为同一概念"
                + (f"，{len(duplicates)} 个同组重复位置折叠" if duplicates else "")
                + "；异名位置保留原显示名作为别名。应用前会自动保存版本快照。"
            ),
        }


def merge_entities(map_id: int, source_id: int, target_id: int, collapse_same_group: bool = True) -> dict:
    with get_db() as conn:
        _require_map(conn, map_id)
        map_store.ensure_history(conn, map_id)
        source = _require_entity(conn, map_id, source_id)
        target = _require_entity(conn, map_id, target_id)
        if source_id == target_id:
            raise BadInput("不能把概念合并到它自己")
        if source["kind"] != target["kind"]:
            raise BadInput("只能合并同一种类的概念")
        now = now_iso()
        map_store.create_version(conn, map_id, f"合并概念「{source['name']}」→「{target['name']}」前",
                                 "before_entity_merge", auto=True)
        s_occ = _entity_occurrences(conn, map_id, source_id)
        t_occ = _entity_occurrences(conn, map_id, target_id)
        t_groups = {o["group_id"] for o in t_occ if o["group_id"] is not None}
        stats = {"occurrences_moved": 0, "occurrences_collapsed": 0, "relations_deduped": 0,
                 "sources_merged": 0, "refs_moved": 0, "evidence_moved": 0}
        kept_group_occ: dict[int, int] = {o["group_id"]: o["id"] for o in t_occ if o["group_id"] is not None}

        def merge_occ_into(dup_id: int, keep_id: int) -> None:
            # 关系：把 dup 的关系迁到 keep；同 (source,target,type) 已存在则合并来源/证据后删除
            rels = conn.execute(
                "SELECT * FROM relations WHERE map_id = ? AND (source_id = ? OR target_id = ?) ORDER BY id",
                (map_id, dup_id, dup_id),
            ).fetchall()
            for r in rels:
                s_new = keep_id if r["source_id"] == dup_id else r["source_id"]
                t_new = keep_id if r["target_id"] == dup_id else r["target_id"]
                if s_new == t_new:
                    conn.execute("DELETE FROM evidence WHERE owner_kind = 'relation' AND owner_id = ?", (r["id"],))
                    conn.execute("DELETE FROM relations WHERE id = ?", (r["id"],))
                    stats["relations_deduped"] += 1
                    continue
                existing = conn.execute(
                    "SELECT id FROM relations WHERE map_id = ? AND source_id = ? AND target_id = ? AND type = ? AND id != ? ORDER BY id LIMIT 1",
                    (map_id, s_new, t_new, r["type"], r["id"]),
                ).fetchone()
                if existing is not None:
                    keep_rid = int(existing["id"])
                    for sr in conn.execute("SELECT document_id, import_id, created_at FROM relation_sources WHERE relation_id = ?", (r["id"],)).fetchall():
                        conn.execute(
                            "INSERT OR IGNORE INTO relation_sources(relation_id, document_id, import_id, created_at) VALUES (?, ?, ?, ?)",
                            (keep_rid, sr["document_id"], sr["import_id"], sr["created_at"]),
                        )
                    for ev in conn.execute("SELECT document_id, import_id, chunk_index, quote, verified, created_at FROM evidence WHERE owner_kind = 'relation' AND owner_id = ?", (r["id"],)).fetchall():
                        conn.execute(
                            "INSERT INTO evidence(map_id, owner_kind, owner_id, document_id, import_id, chunk_index, quote, verified, created_at) VALUES (?, 'relation', ?, ?, ?, ?, ?, ?, ?)",
                            (map_id, keep_rid, ev["document_id"], ev["import_id"], ev["chunk_index"], ev["quote"], ev["verified"], ev["created_at"]),
                        )
                    conn.execute("DELETE FROM evidence WHERE owner_kind = 'relation' AND owner_id = ?", (r["id"],))
                    conn.execute("DELETE FROM relations WHERE id = ?", (r["id"],))
                    stats["relations_deduped"] += 1
                else:
                    conn.execute("UPDATE relations SET source_id = ?, target_id = ? WHERE id = ?", (s_new, t_new, r["id"]))
            # 来源 / 证据 / 传送门 / 入口 / 分组枢纽
            for ns in conn.execute("SELECT document_id, import_id, created_at FROM node_sources WHERE node_id = ?", (dup_id,)).fetchall():
                conn.execute(
                    "INSERT OR IGNORE INTO node_sources(node_id, document_id, import_id, created_at) VALUES (?, ?, ?, ?)",
                    (keep_id, ns["document_id"], ns["import_id"], ns["created_at"]),
                )
                stats["sources_merged"] += 1
            for ev in conn.execute("SELECT document_id, import_id, chunk_index, quote, verified, created_at FROM evidence WHERE owner_kind = 'node' AND owner_id = ?", (dup_id,)).fetchall():
                conn.execute(
                    "INSERT INTO evidence(map_id, owner_kind, owner_id, document_id, import_id, chunk_index, quote, verified, created_at) VALUES (?, 'node', ?, ?, ?, ?, ?, ?, ?)",
                    (map_id, keep_id, ev["document_id"], ev["import_id"], ev["chunk_index"], ev["quote"], ev["verified"], ev["created_at"]),
                )
                stats["evidence_moved"] += 1
            stats["refs_moved"] += 0
            conn.execute("UPDATE map_groups SET hub_id = ? WHERE map_id = ? AND hub_id = ?", (keep_id, map_id, dup_id))
            conn.execute("UPDATE maps SET entry_concept_id = ? WHERE id = ? AND entry_concept_id = ?", (keep_id, map_id, dup_id))
            conn.execute("DELETE FROM concepts WHERE id = ? AND map_id = ?", (dup_id, map_id))

        for o in s_occ:
            dup = bool(collapse_same_group and o["group_id"] is not None and o["group_id"] in kept_group_occ)
            if dup:
                merge_occ_into(o["id"], kept_group_occ[o["group_id"]])
                stats["occurrences_collapsed"] += 1
                continue
            new_alias = o["name"] if o["name"] != target["name"] else None
            new_custom = 0 if o["definition"] == target["definition"] else 1
            conn.execute(
                "UPDATE concepts SET entity_id = ?, alias = ?, definition_custom = ?, updated_at = ? WHERE id = ? AND map_id = ?",
                (target_id, new_alias, new_custom, now, o["id"], map_id),
            )
            stats["occurrences_moved"] += 1
            if o["group_id"] is not None:
                kept_group_occ[o["group_id"]] = o["id"]
        conn.execute("DELETE FROM concept_entities WHERE id = ? AND map_id = ?", (source_id, map_id))
        label = f"合并概念「{source['name']}」→「{target['name']}」"
        small_concepts.sync_small_concepts(conn, map_id)
        map_store.push_revision(conn, map_id, label)
    return {"ok": True, "map_id": map_id, "source_id": source_id, "target_id": target_id, "stats": stats, **get_entity(map_id, target_id)}


def split_entity_preview(map_id: int, entity_id: int, occurrence_ids: list[int], name: str | None = None) -> dict:
    with get_db() as conn:
        _require_map(conn, map_id)
        entity = _require_entity(conn, map_id, entity_id)
        occ = _entity_occurrences(conn, map_id, entity_id)
        occ_ids = [o["id"] for o in occ]
        wanted = sorted({int(x) for x in (occurrence_ids or [])})
        if not wanted:
            raise BadInput("请选择要拆出的出现位置")
        unknown = [x for x in wanted if x not in occ_ids]
        if unknown:
            raise BadInput("所选出现位置不属于这个本体")
        if len(wanted) >= len(occ_ids):
            raise BadInput("至少要保留一个出现位置在本体里；若要把全部位置变成新概念，请直接改名或新建")
        moving = [o for o in occ if o["id"] in wanted]
        new_name = " ".join(str(name or "").split())[:MAX_NAME] or moving[0]["name"] or entity["name"]
        return {
            "entity": {"id": entity["id"], "name": entity["name"], "occurrence_count": len(occ_ids)},
            "occurrences": [{"id": o["id"], "name": o["name"], "group_name": o["group_name"] or ""} for o in moving],
            "remaining": len(occ_ids) - len(wanted),
            "new_entity_name": new_name,
            "message": f"把 {len(moving)} 个出现位置拆出为独立概念「{new_name}」，原本体「{entity['name']}」保留其余 {len(occ_ids) - len(wanted)} 个位置。",
        }


def split_entity(map_id: int, entity_id: int, occurrence_ids: list[int], name: str | None = None) -> dict:
    with get_db() as conn:
        _require_map(conn, map_id)
        map_store.ensure_history(conn, map_id)
        entity = _require_entity(conn, map_id, entity_id)
        occ = _entity_occurrences(conn, map_id, entity_id)
        occ_ids = [o["id"] for o in occ]
        wanted = sorted({int(x) for x in (occurrence_ids or [])})
        if not wanted:
            raise BadInput("请选择要拆出的出现位置")
        if any(x not in occ_ids for x in wanted):
            raise BadInput("所选出现位置不属于这个本体")
        if len(wanted) >= len(occ_ids):
            raise BadInput("至少要保留一个出现位置在本体里")
        moving = [o for o in occ if o["id"] in wanted]
        new_name = _clean_name(name or moving[0]["name"] or entity["name"])
        new_def = moving[0]["definition"]
        now = now_iso()
        map_store.create_version(conn, map_id, f"拆分概念「{entity['name']}」前", "before_entity_split", auto=True)
        cur = conn.execute(
            "INSERT INTO concept_entities(map_id, kind, name, norm_key, definition, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (map_id, entity["kind"], new_name, norm_key(new_name), new_def, now, now),
        )
        new_eid = int(cur.lastrowid)
        for o in moving:
            new_alias = o["name"] if o["name"] != new_name else None
            new_custom = 0 if o["definition"] == new_def else 1
            conn.execute(
                "UPDATE concepts SET entity_id = ?, alias = ?, definition_custom = ?, updated_at = ? WHERE id = ? AND map_id = ?",
                (new_eid, new_alias, new_custom, now, o["id"], map_id),
            )
        small_concepts.sync_small_concepts(conn, map_id)
        map_store.push_revision(conn, map_id, f"拆分概念「{entity['name']}」→「{new_name}」")
    return {"ok": True, "map_id": map_id, "new_entity_id": new_eid, "new_entity_name": new_name,
            "moved_occurrence_ids": wanted, **get_entity(map_id, new_eid)}


MAX_CURVE = 2000.0


def _clean_curve(raw) -> float | None:
    """连线弧度（垂直偏移像素）：None 表示由前端自动排线；数字表示手动拖出的弧度。"""
    if raw is None:
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise BadInput("连线弧度不合法")
    if value != value or abs(value) > MAX_CURVE:
        raise BadInput("连线弧度不合法")
    return round(value, 2)


# ---------------------------------------------------------------- 关系编辑

def create_relation(map_id: int, *, source_id: int, target_id: int, type: str,
                    explanation: str = "", curve: float | None = None) -> dict:
    try:
        source_id, target_id = int(source_id), int(target_id)
    except (TypeError, ValueError):
        raise BadInput("源概念或目标概念不合法")
    relation_type = _valid_type(type)
    if source_id == target_id:
        raise BadInput("不能把概念连接到它自己")
    explanation = str(explanation or "").strip()[:MAX_TEXT]
    curve = _clean_curve(curve)

    def op(conn):
        srow = _require_concept(conn, map_id, source_id)
        trow = _require_concept(conn, map_id, target_id)
        if srow["entity_id"] is not None and srow["entity_id"] == trow["entity_id"]:
            raise BadInput("同一概念的两个出现位置之间不能建立关系（它们指向同一个概念本体）")
        _require_type_for_map(conn, map_id, relation_type)
        exists = conn.execute(
            "SELECT id FROM relations WHERE map_id = ? AND source_id = ? AND target_id = ? AND type = ?",
            (map_id, source_id, target_id, relation_type),
        ).fetchone()
        if exists is not None:
            raise Conflict("这两个概念之间已经存在同类型的关系")
        now = now_iso()
        cur = conn.execute(
            """INSERT INTO relations(map_id, source_id, target_id, type, explanation, origin, curve, user_edited, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, 'user', ?, 1, ?, ?)""",
            (map_id, source_id, target_id, relation_type, explanation, curve, now, now),
        )
        return int(cur.lastrowid)

    rid = _mutate(map_id, "新建关系", op)
    return get_relation(rid)


def update_relation(map_id: int, relation_id: int, fields: dict) -> dict:
    fields = fields or {}

    def op(conn):
        row = _require_relation(conn, map_id, relation_id)
        new_type = _valid_type(fields["type"]) if "type" in fields else row["type"]
        new_exp = str(fields["explanation"] or "").strip()[:MAX_TEXT] if "explanation" in fields else row["explanation"]
        curve_set = "curve" in fields
        new_curve = _clean_curve(fields.get("curve")) if curve_set else row["curve"]
        content_changed = new_type != row["type"] or new_exp != row["explanation"]
        curve_changed = curve_set and new_curve != row["curve"]
        if not content_changed and not curve_changed:
            raise BadInput("关系内容没有变化")
        if new_type != row["type"]:
            _require_type_for_map(conn, map_id, new_type)
        now = now_iso()
        if content_changed:
            conn.execute(
                "UPDATE relations SET type = ?, explanation = ?, curve = ?, user_edited = 1, updated_at = ? WHERE id = ?",
                (new_type, new_exp, new_curve, now, relation_id),
            )
            # 类型 / 说明变了，旧的思维链与因果推导已经过期
            conn.execute("DELETE FROM thought_chains WHERE relation_id = ?", (relation_id,))
            conn.execute("DELETE FROM causal_analyses WHERE relation_id = ?", (relation_id,))
            return f"修改关系（{RELATION_TYPES.get(new_type, {}).get('label', new_type)}）"
        # 只调整了连线弧度：不动内容，也不清讲解缓存
        conn.execute("UPDATE relations SET curve = ?, updated_at = ? WHERE id = ?", (new_curve, now, relation_id))
        return "调整连线弧度"

    with get_db() as conn:
        _require_map(conn, map_id)
        map_store.ensure_history(conn, map_id)
        label = op(conn)
        small_concepts.sync_small_concepts(conn, map_id)
        map_store.push_revision(conn, map_id, label)
    return get_relation(relation_id)


def delete_relation_preview(map_id: int, relation_id: int) -> dict:
    with get_db() as conn:
        _require_map(conn, map_id)
        row = _require_relation(conn, map_id, relation_id)
        s = conn.execute("SELECT name FROM concepts WHERE id = ?", (row["source_id"],)).fetchone()
        t = conn.execute("SELECT name FROM concepts WHERE id = ?", (row["target_id"],)).fetchone()
        has_chain = conn.execute("SELECT 1 FROM thought_chains WHERE relation_id = ?", (relation_id,)).fetchone() is not None
        has_causal = conn.execute("SELECT 1 FROM causal_analyses WHERE relation_id = ?", (relation_id,)).fetchone() is not None
        meta = RELATION_TYPES.get(row["type"], {"label": row["type"]})
        return {
            "relation": {
                "id": row["id"], "type": row["type"], "label": meta.get("label", row["type"]),
                "source_name": s["name"] if s else "?", "target_name": t["name"] if t else "?",
                "explanation": row["explanation"], "user_edited": row["user_edited"],
            },
            "has_chain": has_chain, "has_causal_analysis": has_causal,
            "message": f"将删除「{s['name'] if s else '?'} — {meta.get('label', row['type'])} → {t['name'] if t else '?'}」"
                       + ("及其已生成的讲解缓存" if (has_chain or has_causal) else "")
                       + "。此操作可用 Ctrl+Z 撤销。",
        }


def delete_relation(map_id: int, relation_id: int) -> dict:
    def op(conn):
        row = _require_relation(conn, map_id, relation_id)
        conn.execute("DELETE FROM relations WHERE id = ?", (relation_id,))
        return f"删除关系"

    _mutate(map_id, "删除关系", op)
    return {"deleted": True, "id": relation_id}


# ---------------------------------------------------------------- 分组

def create_group(map_id: int, *, name: str, hub_id: int | None = None) -> dict:
    name = " ".join(str(name or "").split())[:60]
    if not name:
        raise BadInput("分组名称不能为空")

    def op(conn):
        if hub_id is not None:
            _require_concept(conn, map_id, int(hub_id))
        order = conn.execute(
            "SELECT COALESCE(MAX(sort_order), -1) + 1 FROM map_groups WHERE map_id = ?", (map_id,)
        ).fetchone()[0]
        cur = conn.execute(
            "INSERT INTO map_groups(map_id, name, hub_id, sort_order, created_at) VALUES (?, ?, ?, ?, ?)",
            (map_id, name, hub_id, order, now_iso()),
        )
        return int(cur.lastrowid)

    group_id = _mutate(map_id, f"新建分组「{name}」", op)
    return {"id": group_id, "map_id": map_id, "name": name, "hub_id": hub_id}


def materialize_groups(map_id: int, groups: list[dict]) -> dict:
    """把自动布局（Louvain）算出来的分组固化为可编辑的持久分组（进入编辑模式时调用）。"""
    with get_db() as conn:
        _require_map(conn, map_id)
        candidates = []
        for item in groups or []:
            if not isinstance(item, dict):
                continue
            name = " ".join(str(item.get("name") or "").split())[:60]
            ids = item.get("node_ids") or item.get("ids") or []
            if not name or not isinstance(ids, list):
                continue
            clean_ids: list[int] = []
            for raw in ids:
                try:
                    cid = int(raw)
                except (TypeError, ValueError):
                    continue
                row = conn.execute(
                    "SELECT id, group_id FROM concepts WHERE id = ? AND map_id = ?", (cid, map_id)
                ).fetchone()
                if row is not None and row["group_id"] is None and cid not in clean_ids:
                    clean_ids.append(cid)
            if not clean_ids:
                continue
            hub_id = item.get("hub_id")
            if hub_id is not None:
                try:
                    hub_id = int(hub_id)
                except (TypeError, ValueError):
                    hub_id = None
                if hub_id not in clean_ids:
                    hub_id = None
            candidates.append({"name": name, "node_ids": clean_ids, "hub_id": hub_id})
        if not candidates:
            return {"created": 0, "assigned": 0}
        map_store.ensure_history(conn, map_id)
        created = 0
        assigned = 0
        order = conn.execute(
            "SELECT COALESCE(MAX(sort_order), -1) + 1 FROM map_groups WHERE map_id = ?", (map_id,)
        ).fetchone()[0]
        now = now_iso()
        for item in candidates:
            cur = conn.execute(
                "INSERT INTO map_groups(map_id, name, hub_id, sort_order, created_at) VALUES (?, ?, ?, ?, ?)",
                (map_id, item["name"], item["hub_id"], order, now),
            )
            gid = int(cur.lastrowid)
            order += 1
            marks = ",".join("?" for _ in item["node_ids"])
            conn.execute(
                f"UPDATE concepts SET group_id = ?, pos_x = NULL, pos_y = NULL, updated_at = ? "
                f"WHERE map_id = ? AND id IN ({marks})",
                [gid, now, map_id] + item["node_ids"],
            )
            created += 1
            assigned += len(item["node_ids"])
        small_concepts.sync_small_concepts(conn, map_id)
        map_store.push_revision(conn, map_id, f"固定分组（{created} 组）")
        return {"created": created, "assigned": assigned}


def update_group(map_id: int, group_id: int, fields: dict) -> dict:
    fields = fields or {}

    def op(conn):
        row = _require_group(conn, map_id, group_id)
        new_name = row["name"]
        if "name" in fields:
            new_name = " ".join(str(fields["name"] or "").split())[:60]
            if not new_name:
                raise BadInput("分组名称不能为空")
        new_hub = row["hub_id"]
        if "hub_id" in fields:
            new_hub = fields["hub_id"]
            if new_hub is not None:
                try:
                    new_hub = int(new_hub)
                except (TypeError, ValueError):
                    raise BadInput("枢纽概念不合法")
                _require_concept(conn, map_id, new_hub)
        conn.execute("UPDATE map_groups SET name = ?, hub_id = ? WHERE id = ?", (new_name, new_hub, group_id))
        if new_name != row["name"]:
            return f"重命名分组「{row['name']}」→「{new_name}」"
        return f"编辑分组「{new_name}」"

    with get_db() as conn:
        _require_map(conn, map_id)
        map_store.ensure_history(conn, map_id)
        label = op(conn)
        small_concepts.sync_small_concepts(conn, map_id)
        map_store.push_revision(conn, map_id, label)
    return {"id": group_id, "name": fields.get("name"), "hub_id": fields.get("hub_id")}


def delete_group_preview(map_id: int, group_id: int) -> dict:
    with get_db() as conn:
        _require_map(conn, map_id)
        row = _require_group(conn, map_id, group_id)
        members = [dict(r) for r in conn.execute(
            "SELECT id, name FROM concepts WHERE map_id = ? AND group_id = ? ORDER BY id", (map_id, group_id)
        )]
        return {
            "group": {"id": row["id"], "name": row["name"]},
            "members": members,
            "member_count": len(members),
            "message": (
                f"删除分组「{row['name']}」后，其中的 {len(members)} 个概念不会被删除，"
                "只是不再属于手动分组（会回到自动分组/未分组池）。此操作可用 Ctrl+Z 撤销。"
            ),
        }


def delete_group(map_id: int, group_id: int) -> dict:
    def op(conn):
        row = _require_group(conn, map_id, group_id)
        count = conn.execute(
            "SELECT COUNT(*) FROM concepts WHERE map_id = ? AND group_id = ?", (map_id, group_id)
        ).fetchone()[0]
        conn.execute("UPDATE concepts SET group_id = NULL WHERE map_id = ? AND group_id = ?", (map_id, group_id))
        conn.execute("DELETE FROM map_groups WHERE id = ?", (group_id,))
        return f"删除分组「{row['name']}」", {"deleted": True, "id": group_id, "name": row["name"], "released": count}

    with get_db() as conn:
        _require_map(conn, map_id)
        map_store.ensure_history(conn, map_id)
        label, result = op(conn)
        small_concepts.sync_small_concepts(conn, map_id)
        map_store.push_revision(conn, map_id, label)
    return result


# ---------------------------------------------------------------- 移除某份资料的贡献

def _analyze_doc_removal(conn, map_id: int, doc_id: int) -> dict:
    _require_map(conn, map_id)
    doc = conn.execute("SELECT id, title FROM documents WHERE id = ?", (doc_id,)).fetchone()
    if doc is None:
        raise NotFound("资料不存在")
    linked = conn.execute("SELECT 1 FROM map_documents WHERE map_id = ? AND document_id = ?", (map_id, doc_id)).fetchone()
    concept_rows = conn.execute(
        """SELECT c.* FROM concepts c JOIN node_sources ns ON ns.node_id = c.id
           WHERE c.map_id = ? AND ns.document_id = ? ORDER BY c.id""", (map_id, doc_id)
    ).fetchall()
    relation_rows = conn.execute(
        """SELECT r.* FROM relations r JOIN relation_sources rs ON rs.relation_id = r.id
           WHERE r.map_id = ? AND rs.document_id = ? ORDER BY r.id""", (map_id, doc_id)
    ).fetchall()
    if linked is None and not concept_rows and not relation_rows:
        raise NotFound("这份资料没有导入到这张脑图")

    name_of = {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM concepts WHERE map_id = ?", (map_id,))}
    rel_infos: list[dict] = []
    kept_rel_ids: set[int] = set()
    for rel in relation_rows:
        others = [dict(r) for r in conn.execute(
            """SELECT DISTINCT d.id, d.title FROM relation_sources rs JOIN documents d ON d.id = rs.document_id
               WHERE rs.relation_id = ? AND rs.document_id != ? ORDER BY d.id""", (rel["id"], doc_id)
        )]
        reasons = []
        if others:
            reasons.append("还来自其他资料：" + "、".join(f"「{o['title']}」" for o in others[:3]))
        if rel["user_edited"]:
            reasons.append("已被你编辑过")
        keep = bool(reasons)
        if keep:
            kept_rel_ids.add(rel["id"])
        meta = RELATION_TYPES.get(rel["type"], {"label": rel["type"]})
        rel_infos.append({
            "id": rel["id"],
            "action": "keep" if keep else "delete",
            "reasons": reasons,
            "type": rel["type"],
            "label": meta.get("label", rel["type"]),
            "source_id": rel["source_id"], "target_id": rel["target_id"],
            "source_name": name_of.get(rel["source_id"], "?"),
            "target_name": name_of.get(rel["target_id"], "?"),
        })
    rel_by_id = {i["id"]: i for i in rel_infos}

    concept_infos: list[dict] = []
    for c in concept_rows:
        others = [dict(r) for r in conn.execute(
            """SELECT DISTINCT d.id, d.title FROM node_sources ns JOIN documents d ON d.id = ns.document_id
               WHERE ns.node_id = ? AND ns.document_id != ? ORDER BY d.id""", (c["id"], doc_id)
        )]
        reasons = []
        if others:
            reasons.append("还来自其他资料：" + "、".join(f"「{o['title']}」" for o in others[:3]))
        if c["user_edited"]:
            reasons.append("已被你编辑过")
        kept_rels = [
            r for r in rel_infos
            if r["id"] in kept_rel_ids and (r["source_id"] == c["id"] or r["target_id"] == c["id"])
        ]
        if kept_rels:
            samples = []
            for r in kept_rels[:3]:
                other = r["target_name"] if r["source_id"] == c["id"] else r["source_name"]
                samples.append(f"「{r['label']}」→「{other}」")
            reasons.append("仍被保留的关系引用：" + "、".join(samples))
        keep = bool(reasons)
        concept_infos.append({
            "id": c["id"],
            "name": c["name"],
            "action": "keep" if keep else "delete",
            "reasons": reasons,
            "definition": c["definition"][:80],
            "user_edited": c["user_edited"],
        })

    deletes_c = [c for c in concept_infos if c["action"] == "delete"]
    keeps_c = [c for c in concept_infos if c["action"] == "keep"]
    deletes_r = [r for r in rel_infos if r["action"] == "delete"]
    keeps_r = [r for r in rel_infos if r["action"] == "keep"]
    return {
        "map_id": map_id,
        "document": {"id": doc["id"], "title": doc["title"]},
        "concepts": concept_infos,
        "relations": rel_infos,
        "summary": {
            "concepts_delete": len(deletes_c), "concepts_keep": len(keeps_c),
            "relations_delete": len(deletes_r), "relations_keep": len(keeps_r),
            "doc_unlinked": linked is not None,
        },
    }


def doc_removal_preview(map_id: int, doc_id: int) -> dict:
    with get_db() as conn:
        return _analyze_doc_removal(conn, map_id, doc_id)


def remove_document_contribution(map_id: int, doc_id: int) -> dict:
    with get_db() as conn:
        _require_map(conn, map_id)
        map_store.ensure_history(conn, map_id)
        analysis = _analyze_doc_removal(conn, map_id, doc_id)
        doc_title = analysis["document"]["title"]
        map_store.create_version(conn, map_id, f"移除资料「{doc_title}」前", "before_doc_removal", auto=True)
        delete_rel_ids = [r["id"] for r in analysis["relations"] if r["action"] == "delete"]
        delete_concept_ids = [c["id"] for c in analysis["concepts"] if c["action"] == "delete"]
        keep_concept_ids = [c["id"] for c in analysis["concepts"] if c["action"] == "keep"]
        keep_rel_ids = [r["id"] for r in analysis["relations"] if r["action"] == "keep"]
        for rid in delete_rel_ids:
            conn.execute("DELETE FROM evidence WHERE owner_kind = 'relation' AND owner_id = ?", (rid,))
            conn.execute("DELETE FROM relations WHERE id = ?", (rid,))
        for cid in delete_concept_ids:
            conn.execute("UPDATE map_groups SET hub_id = NULL WHERE map_id = ? AND hub_id = ?", (map_id, cid))
            conn.execute("UPDATE maps SET entry_concept_id = NULL WHERE id = ? AND entry_concept_id = ?", (map_id, cid))
            conn.execute("DELETE FROM evidence WHERE owner_kind = 'node' AND owner_id = ?", (cid,))
            conn.execute("DELETE FROM concepts WHERE id = ? AND map_id = ?", (cid, map_id))
        for cid in keep_concept_ids:
            conn.execute("DELETE FROM node_sources WHERE node_id = ? AND document_id = ?", (cid, doc_id))
        for rid in keep_rel_ids:
            conn.execute("DELETE FROM relation_sources WHERE relation_id = ? AND document_id = ?", (rid, doc_id))
        conn.execute("DELETE FROM evidence WHERE map_id = ? AND document_id = ?", (map_id, doc_id))
        conn.execute("DELETE FROM map_documents WHERE map_id = ? AND document_id = ?", (map_id, doc_id))
        # 贡献移除后不再有任何出现位置的本体一并清理（避免留下无意义的空壳）
        conn.execute(
            "DELETE FROM concept_entities WHERE map_id = ? AND id NOT IN "
            "(SELECT DISTINCT entity_id FROM concepts WHERE map_id = ? AND entity_id IS NOT NULL)",
            (map_id, map_id),
        )
        # 文档若已不在任何脑图里，回到“未入库”状态
        remaining = conn.execute("SELECT 1 FROM map_documents WHERE document_id = ? LIMIT 1", (doc_id,)).fetchone()
        if remaining is None:
            conn.execute("UPDATE documents SET status = 'pending' WHERE id = ?", (doc_id,))
        small_concepts.sync_small_concepts(conn, map_id)
        map_store.push_revision(conn, map_id, f"移除资料「{doc_title}」的贡献")
    return {**analysis["summary"], "map_id": map_id, "document": analysis["document"]}
