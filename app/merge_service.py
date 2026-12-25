"""脑图合并：预览（同名 / 近名 / AI 语义建议 + 冲突提示）→ 按用户勾选的配对应用。

规则：
- 合并前必须预览；「同名」只是候选，不自动强行合并（同名不一定是同一概念）；
- 配对由用户勾选（preview 里的候选 key）；应用时用并查集处理传递合并；
- 关系合并去重、自环跳过、多类型共存；来源追踪（node_sources / relation_sources）与
  文档关联随合并写入目标图；整次合并记为一个可撤销的快照版本。
"""

from __future__ import annotations

import json

from . import llm, map_store
from .constants import RELATION_TYPES
from .db import get_db, now_iso
from .errors import BadInput, Conflict, NotFound
from .extraction import fold_key, norm_key

MERGE_SYSTEM_PROMPT = (
    "你是一位严谨的脑图合并助手。你的任务是判断两张概念图里的概念是否指同一个概念，"
    "只输出一个 JSON 对象。同名不一定是同一概念，必须结合解释与语境判断。"
)
MAX_AI_CONCEPTS = 300
MAX_AI_PAIRS = 40


def _load_map_full(conn, map_id: int, *, allow_deleted: bool = False):
    row = conn.execute("SELECT * FROM maps WHERE id = ?", (map_id,)).fetchone()
    if row is None or (row["deleted_at"] and not allow_deleted):
        raise NotFound("脑图不存在或已被删除")
    concepts = [dict(r) for r in conn.execute(
        "SELECT id, entity_id, node_kind, name, alias, definition, definition_custom, context, group_id, origin, "
        "mastery, user_edited FROM concepts WHERE map_id = ? ORDER BY id",
        (map_id,),
    )]
    relations = [dict(r) for r in conn.execute(
        "SELECT id, source_id, target_id, type, explanation, origin, user_edited FROM relations WHERE map_id = ? ORDER BY id",
        (map_id,),
    )]
    return dict(row), concepts, relations


def _candidate_ref(map_row: dict, concept: dict) -> dict:
    return {
        "map_id": map_row["id"], "map_title": map_row["title"],
        "concept_id": concept["id"], "name": concept["name"],
        "definition": (concept.get("definition") or "")[:120],
    }


def _deterministic_candidates(target_row, target_concepts, source_maps) -> list[dict]:
    canon: list[tuple[dict, dict]] = [(target_row, c) for c in target_concepts]
    candidates: list[dict] = []
    seen_pairs: set[tuple] = set()

    def add(kind: str, confidence: float, reason: str, src_row: dict, src_concept: dict, canon_row: dict, canon_concept: dict):
        pair = tuple(sorted([(src_row["id"], src_concept["id"]), (canon_row["id"], canon_concept["id"])]))
        if pair in seen_pairs:
            return
        seen_pairs.add(pair)
        candidates.append({
            "key": f"c{len(candidates) + 1}",
            "kind": kind,
            "confidence": confidence,
            "reason": reason,
            "a": _candidate_ref(src_row, src_concept),
            "b": _candidate_ref(canon_row, canon_concept),
        })

    for src_row, src_concepts, _rels in source_maps:
        for concept in src_concepts:
            nk = norm_key(concept["name"])
            fk = fold_key(concept["name"])
            for canon_row, canon_concept in canon:
                cnk = norm_key(canon_concept["name"])
                if nk == cnk:
                    add(
                        "same_name", 1.0,
                        "名称完全相同。同名不一定代表同一概念，请结合两侧解释确认后再勾选合并。",
                        src_row, concept, canon_row, canon_concept,
                    )
                elif fold_key(canon_concept["name"]) == fk:
                    add(
                        "near_name", 0.85,
                        "去掉“的/之”等虚词后写法相同（如“物质的转化 / 物质转化”），大概率是同一概念。",
                        src_row, concept, canon_row, canon_concept,
                    )
        # 后一张源图的同名/近名也可以与前面源图的概念比对（由前一张作为 canonical）
        for concept in src_concepts:
            nk = norm_key(concept["name"])
            fk = fold_key(concept["name"])
            for canon_row, canon_concept in canon:
                cnk = norm_key(canon_concept["name"])
                if nk == cnk:
                    add(
                        "same_name", 1.0,
                        "名称完全相同。同名不一定代表同一概念，请结合两侧解释确认后再勾选合并。",
                        src_row, concept, canon_row, canon_concept,
                    )
                elif fold_key(canon_concept["name"]) == fk:
                    add(
                        "near_name", 0.85,
                        "去掉“的/之”等虚词后写法相同（如“物质的转化 / 物质转化”），大概率是同一概念。",
                        src_row, concept, canon_row, canon_concept,
                    )
        canon.extend([(src_row, c) for c in src_concepts])
    return candidates


def _ai_suggest(target_row, target_concepts, source_maps) -> tuple[list[dict], str | None]:
    """调用模型给出“异名同义”候选；失败不影响预览（返回错误说明）。"""
    lines: list[str] = []
    refs: dict[tuple[int, int], dict] = {}
    total = 0

    def describe(row: dict, concept: dict):
        nonlocal total
        total += 1
        lines.append(
            f"- M{row['id']}:C{concept['id']} {concept['name']}：{(concept.get('definition') or '（暂无解释）')[:90]}"
        )
        refs[(row["id"], concept["id"])] = _candidate_ref(row, concept)

    lines.append(f"目标脑图 M{target_row['id']}「{target_row['title']}」的概念：")
    for c in target_concepts[:MAX_AI_CONCEPTS]:
        describe(target_row, c)
    for src_row, src_concepts, _ in source_maps:
        lines.append(f"待合并脑图 M{src_row['id']}「{src_row['title']}」的概念：")
        for c in src_concepts[:MAX_AI_CONCEPTS]:
            describe(src_row, c)
    if total > MAX_AI_CONCEPTS:
        return [], "脑图规模较大，已跳过 AI 语义建议（仍可使用同名 / 近名候选或手动合并）"

    user_prompt = "\n".join(lines) + """

请判断上面这些跨脑图的概念里，哪些可能指同一个概念（同义、简称/全称、错别字、写法差异等）。
要求：
1. 只在确实可能同义时配对；仅仅名字相同但解释明显不同，不要配对。
2. 每组配对给出 0~1 的置信度与一句中文理由。
3. 只输出 JSON：{"pairs":[{"a":"M3:C5","b":"M0:C12","confidence":0.86,"reason":""}]}
4. 最多给 30 对，宁缺毋滥。"""
    try:
        raw = llm.chat(
            [
                {"role": "system", "content": MERGE_SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
            json_mode=True,
            temperature=0.1,
        )
        data = llm.parse_json_object(raw)
    except Exception as exc:
        return [], f"AI 语义合并建议不可用：{exc}"

    out: list[dict] = []
    seen: set[tuple] = set()
    for item in data.get("pairs") or []:
        if not isinstance(item, dict):
            continue
        a, b = _parse_ref(item.get("a")), _parse_ref(item.get("b"))
        if a is None or b is None or a == b:
            continue
        if a not in refs or b not in refs:
            continue
        if a[0] == b[0] and a[0] == target_row["id"]:
            continue
        # 必须至少一端来自待合并脑图
        source_ids = {row["id"] for row, _, _ in source_maps}
        if a[0] not in source_ids and b[0] not in source_ids:
            continue
        pair_tuple = tuple(sorted([a, b]))
        if pair_tuple in seen:
            continue
        seen.add(pair_tuple)
        try:
            confidence = max(0.0, min(1.0, float(item.get("confidence", 0.5))))
        except (TypeError, ValueError):
            confidence = 0.5
        reason = str(item.get("reason") or "").strip()[:200] or "AI 认为这两个概念可能同义"
        out.append({
            "kind": "ai",
            "confidence": round(confidence, 2),
            "reason": f"AI 语义建议：{reason}",
            "a": refs[a], "b": refs[b],
        })
        if len(out) >= MAX_AI_PAIRS:
            break
    return out, None


def _parse_ref(value) -> tuple[int, int] | None:
    if not isinstance(value, str):
        return None
    try:
        left, right = value.strip().split(":")
        if not left.startswith("M") or not right.startswith("C"):
            return None
        return int(left[1:]), int(right[1:])
    except Exception:
        return None


def merge_preview(target_id: int, source_ids: list[int], use_ai: bool = True) -> dict:
    try:
        cleaned_sources = []
        for raw in source_ids or []:
            sid = int(raw)
            if sid != target_id and sid not in cleaned_sources:
                cleaned_sources.append(sid)
    except (TypeError, ValueError):
        raise BadInput("来源脑图 id 不合法")
    if not cleaned_sources:
        raise BadInput("请选择至少一张要合并进来的脑图")
    with get_db() as conn:
        target_row, target_concepts, target_relations = _load_map_full(conn, target_id)
        source_maps = []
        for sid in cleaned_sources:
            row, concepts, relations = _load_map_full(conn, sid)
            source_maps.append((row, concepts, relations))
        candidates = _deterministic_candidates(target_row, target_concepts, source_maps)
        ai_warnings: list[str] = []
        if use_ai:
            ai_pairs, ai_error = _ai_suggest(target_row, target_concepts, source_maps)
            if ai_error:
                ai_warnings.append(ai_error)
            existing = {
                tuple(sorted([(c["a"]["map_id"], c["a"]["concept_id"]), (c["b"]["map_id"], c["b"]["concept_id"])]))
                for c in candidates
            }
            for pair in ai_pairs:
                pair_tuple = tuple(sorted([(pair["a"]["map_id"], pair["a"]["concept_id"]),
                                           (pair["b"]["map_id"], pair["b"]["concept_id"])]))
                if pair_tuple in existing:
                    continue
                existing.add(pair_tuple)
                pair["key"] = f"c{len(candidates) + 1}"
                candidates.append(pair)

        source_concept_count = sum(len(c) for _, c, _ in source_maps)
        source_relation_count = sum(len(r) for _, _, r in source_maps)
        target_doc_ids = {r[0] for r in conn.execute(
            "SELECT document_id FROM map_documents WHERE map_id = ?", (target_id,)
        )}
        source_doc_ids = {r[0] for r in conn.execute(
            "SELECT document_id FROM map_documents WHERE map_id IN (%s)" % ",".join("?" for _ in cleaned_sources),
            cleaned_sources,
        )}
        groups_to_copy = conn.execute(
            "SELECT COUNT(*) FROM map_groups WHERE map_id IN (%s)" % ",".join("?" for _ in cleaned_sources),
            cleaned_sources,
        ).fetchone()[0]
        # 按名称粗判“重复关系”（仅作提示；应用时会按映射后的真实 id 去重）
        target_pairs = set()
        name_by_id_t = {c["id"]: c["name"] for c in target_concepts}
        for rel in target_relations:
            target_pairs.add((name_by_id_t.get(rel["source_id"]), name_by_id_t.get(rel["target_id"]), rel["type"]))
        duplicate_by_name = 0
        for _row, concepts, relations in source_maps:
            names = {c["id"]: c["name"] for c in concepts}
            for rel in relations:
                if (names.get(rel["source_id"]), names.get(rel["target_id"]), rel["type"]) in target_pairs:
                    duplicate_by_name += 1

        by_kind = {"same_name": 0, "near_name": 0, "ai": 0}
        for c in candidates:
            by_kind[c["kind"]] = by_kind.get(c["kind"], 0) + 1

        payload = {
            "target": {"id": target_row["id"], "title": target_row["title"]},
            "sources": [
                {
                    "id": row["id"], "title": row["title"],
                    "concept_count": len(concepts), "relation_count": len(relations),
                }
                for row, concepts, relations in source_maps
            ],
            "candidates": candidates,
            "summary": {
                "target_concept_count": len(target_concepts),
                "source_concept_count": source_concept_count,
                "source_relation_count": source_relation_count,
                "documents_to_link": len(source_doc_ids - target_doc_ids),
                "groups_to_copy": groups_to_copy,
                "candidate_counts": by_kind,
                "exact_duplicate_relation_names": duplicate_by_name,
            },
            "warnings": ai_warnings + ([
                f"合并后会新增约 {source_concept_count} 个概念、{source_relation_count} 条关系（已勾选合并的候选会按配对折叠）；"
                "可稍后用 Ctrl+Z 一键撤销。"
            ] if source_concept_count else []),
        }
        cur = conn.execute(
            "INSERT INTO merge_previews(target_map_id, source_ids_json, payload_json, created_at) VALUES (?, ?, ?, ?)",
            (target_id, json.dumps(cleaned_sources), json.dumps(payload, ensure_ascii=False), now_iso()),
        )
        preview_id = int(cur.lastrowid)
    return {"preview_id": preview_id, "target_id": target_id, "source_ids": cleaned_sources, **payload}


def apply_merge(target_id: int, preview_id: int, selected_keys: list[str]) -> dict:
    selected_set = {str(k) for k in (selected_keys or [])}
    with get_db() as conn:
        preview = conn.execute("SELECT * FROM merge_previews WHERE id = ?", (preview_id,)).fetchone()
        if preview is None:
            raise NotFound("合并预览不存在，请重新生成预览")
        if preview["target_map_id"] != target_id:
            raise BadInput("合并预览与目标脑图不匹配")
        payload = json.loads(preview["payload_json"])
        source_ids = [int(x) for x in json.loads(preview["source_ids_json"])]
        candidates = {c["key"]: c for c in payload.get("candidates", [])}
        unknown = selected_set - set(candidates.keys())
        if unknown:
            raise BadInput("选择的合并配对已失效，请重新生成预览")
        return _apply_merge_conn(conn, target_id, source_ids, candidates, selected_set, payload)


def _apply_merge_conn(conn, target_id: int, source_ids: list[int], candidates: dict,
                      selected_set: set[str], payload: dict) -> dict:
    map_store.ensure_history(conn, target_id)
    # 合并脑图前自动保存版本检查点
    map_store.create_version(conn, target_id, f"合并脑图前（{len(source_ids)} 张来源图）", "before_merge_maps", auto=True)
    _target_row, target_concepts, _target_relations = _load_map_full(conn, target_id)
    source_maps = []
    for sid in source_ids:
        row, concepts, relations = _load_map_full(conn, sid)
        source_maps.append((dict(row), concepts, relations))

    existing_concepts = {(target_id, c["id"]): c for c in target_concepts}
    for row, concepts, _ in source_maps:
        for c in concepts:
            existing_concepts[(row["id"], c["id"])] = c

    # 并查集（ref = (map_id, concept_id)）
    parent: dict[tuple[int, int], tuple[int, int]] = {ref: ref for ref in existing_concepts}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for key in selected_set:
        cand = candidates[key]
        a = (cand["a"]["map_id"], cand["a"]["concept_id"])
        b = (cand["b"]["map_id"], cand["b"]["concept_id"])
        if a not in parent or b not in parent:
            raise Conflict("预览中的概念已被删除或修改，请重新生成合并预览")
        union(a, b)

    # 按连通分量归组
    comps: dict[tuple[int, int], list[tuple[int, int]]] = {}
    for ref in parent:
        comps.setdefault(find(ref), []).append(ref)
    for root, members in comps.items():
        target_members = {ref[1] for ref in members if ref[0] == target_id}
        if len(target_members) > 1:
            raise BadInput("所选的合并配对会把目标脑图里的两个不同概念合并到一起，请拆分处理")

    source_order = {sid: idx for idx, sid in enumerate(source_ids)}
    now = now_iso()
    mapping: dict[tuple[int, int], int] = {}
    stats = {
        "concepts_added": 0, "concepts_merged_into_existing": 0, "concepts_folded": 0,
        "relations_added": 0, "relations_merged": 0, "relations_skipped_self": 0,
        "documents_linked": 0, "groups_created": 0,
    }
    target_group_by_name = {
        r["name"]: r["id"] for r in conn.execute(
            "SELECT id, name FROM map_groups WHERE map_id = ? ORDER BY id", (target_id,)
        )
    }
    group_mapping: dict[tuple[int, int], int] = {}
    new_group_ids: list[int] = []

    def target_group_for(source_map_id: int, group_id: int | None) -> int | None:
        if group_id is None:
            return None
        key = (source_map_id, group_id)
        if key in group_mapping:
            return group_mapping[key]
        g = conn.execute("SELECT * FROM map_groups WHERE id = ? AND map_id = ?", (group_id, source_map_id)).fetchone()
        if g is None:
            return None
        existing = target_group_by_name.get(g["name"])
        if existing is None:
            order = conn.execute(
                "SELECT COALESCE(MAX(sort_order), -1) + 1 FROM map_groups WHERE map_id = ?", (target_id,)
            ).fetchone()[0]
            cur = conn.execute(
                "INSERT INTO map_groups(map_id, name, hub_id, sort_order, created_at) VALUES (?, ?, NULL, ?, ?)",
                (target_id, g["name"], order, now),
            )
            existing = int(cur.lastrowid)
            target_group_by_name[g["name"]] = existing
            new_group_ids.append(existing)
            stats["groups_created"] += 1
        group_mapping[key] = existing
        return existing

    def copy_sources(src_concept_id: int, dst_concept_id: int, src_map_id: int | None = None):
        rows = conn.execute(
            "SELECT document_id, import_id, created_at FROM node_sources WHERE node_id = ?", (src_concept_id,)
        ).fetchall()
        for r in rows:
            conn.execute(
                """INSERT INTO node_sources(node_id, document_id, import_id, created_at) VALUES (?, ?, ?, ?)
                   ON CONFLICT(node_id, document_id) DO NOTHING""",
                (dst_concept_id, r["document_id"], r["import_id"], r["created_at"]),
            )
        # 原文证据随概念一起复制到目标图
        evs = conn.execute(
            "SELECT document_id, import_id, chunk_index, quote, verified, created_at FROM evidence "
            "WHERE owner_kind = 'node' AND owner_id = ? AND map_id = ?", (src_concept_id, src_map_id),
        ).fetchall()
        for ev in evs:
            conn.execute(
                "INSERT INTO evidence(map_id, owner_kind, owner_id, document_id, import_id, chunk_index, quote, verified, created_at) "
                "VALUES (?, 'node', ?, ?, ?, ?, ?, ?, ?)",
                (target_id, dst_concept_id, ev["document_id"], ev["import_id"], ev["chunk_index"], ev["quote"],
                 ev["verified"], ev["created_at"]),
            )

    def create_target_concept(src_map_id: int, src_concept: dict, group_id: int | None) -> int:
        node_kind = src_concept.get("node_kind") or "concept"
        ecur = conn.execute(
            "INSERT INTO concept_entities(map_id, kind, name, norm_key, definition, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (target_id, node_kind, src_concept["name"], norm_key(src_concept["name"]),
             src_concept.get("definition", ""), now, now),
        )
        entity_id = int(ecur.lastrowid)
        cur = conn.execute(
            """INSERT INTO concepts(map_id, entity_id, node_kind, name, norm_key, alias, definition, definition_custom,
                                    context, group_id, origin, mastery, user_edited, pos_x, pos_y, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?)""",
            (target_id, entity_id, node_kind, src_concept["name"], norm_key(src_concept["name"]),
             src_concept.get("alias"), src_concept.get("definition", ""), src_concept.get("definition_custom", 0),
             src_concept.get("context", ""), group_id, src_concept.get("origin") or "ai",
             src_concept.get("mastery") or "", src_concept.get("user_edited", 0), now, now),
        )
        stats["concepts_added"] += 1
        return int(cur.lastrowid)

    # 每个连通分量决定最终概念
    for root, members in comps.items():
        target_refs = [ref for ref in members if ref[0] == target_id]
        source_refs = [ref for ref in members if ref[0] != target_id]
        if not source_refs:
            continue  # 目标图自己的概念，无需处理
        if target_refs:
            final_id = target_refs[0][1]
            # 如果目标概念还没有分组，而来源概念有分组，则补一个分组
            trow = conn.execute("SELECT group_id FROM concepts WHERE id = ?", (final_id,)).fetchone()
            for smap, scid in source_refs:
                mapping[(smap, scid)] = final_id
                copy_sources(scid, final_id, smap)
                stats["concepts_merged_into_existing"] += 1
                if len(source_refs) > 1:
                    stats["concepts_folded"] += 1
                if trow is not None and trow["group_id"] is None:
                    src_row = existing_concepts[(smap, scid)]
                    if src_row.get("group_id") is not None:
                        gid = target_group_for(smap, src_row["group_id"])
                        if gid is not None:
                            conn.execute("UPDATE concepts SET group_id = ? WHERE id = ?", (gid, final_id))
                            trow = conn.execute("SELECT group_id FROM concepts WHERE id = ?", (final_id,)).fetchone()
        else:
            # 选一个来源概念作为规范概念（按来源顺序、id 从小到大）
            ordered = sorted(source_refs, key=lambda ref: (source_order.get(ref[0], 999), ref[1]))
            canonical = existing_concepts[ordered[0]]
            gid = None
            for ref in ordered:
                cand = existing_concepts[ref]
                if cand.get("group_id") is not None:
                    gid = target_group_for(ref[0], cand["group_id"])
                    if gid is not None:
                        break
            final_id = create_target_concept(
                ordered[0][0], canonical, gid
            )
            if len(source_refs) > 1:
                stats["concepts_folded"] += len(source_refs) - 1
            for ref in source_refs:
                mapping[ref] = final_id
                copy_sources(ref[1], final_id, ref[0])
                # 合并进来的其它概念如果带来未分配的分组，后面不再单独建组
    # 不在任何配对里的来源概念：逐个复制
    for row, concepts, _ in source_maps:
        for c in concepts:
            ref = (row["id"], c["id"])
            if ref in mapping:
                continue
            gid = target_group_for(row["id"], c.get("group_id")) if c.get("group_id") is not None else None
            new_id = create_target_concept(row["id"], c, gid)
            mapping[ref] = new_id
            copy_sources(c["id"], new_id, row["id"])

    # 合并来源文档关联
    for sid in source_ids:
        docs = conn.execute("SELECT document_id, added_at FROM map_documents WHERE map_id = ?", (sid,)).fetchall()
        for d in docs:
            exists = conn.execute(
                "SELECT 1 FROM map_documents WHERE map_id = ? AND document_id = ?", (target_id, d["document_id"])
            ).fetchone()
            if exists is None:
                conn.execute(
                    "INSERT INTO map_documents(map_id, document_id, added_at) VALUES (?, ?, ?)",
                    (target_id, d["document_id"], now),
                )
                stats["documents_linked"] += 1

    # 关系合并
    for row, concepts, relations in source_maps:
        for rel in relations:
            s_new = mapping.get((row["id"], rel["source_id"]))
            t_new = mapping.get((row["id"], rel["target_id"]))
            if s_new is None or t_new is None:
                continue
            if s_new == t_new:
                stats["relations_skipped_self"] += 1
                continue
            existing = conn.execute(
                "SELECT id FROM relations WHERE map_id = ? AND source_id = ? AND target_id = ? AND type = ? ORDER BY id LIMIT 1",
                (target_id, s_new, t_new, rel["type"]),
            ).fetchone()
            if existing is not None:
                rel_id = int(existing["id"])
                stats["relations_merged"] += 1
            else:
                cur = conn.execute(
                    """INSERT INTO relations(map_id, source_id, target_id, type, explanation, origin, user_edited, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (target_id, s_new, t_new, rel["type"], rel.get("explanation", ""), rel.get("origin") or "ai",
                     rel.get("user_edited", 0), now, now),
                )
                rel_id = int(cur.lastrowid)
                stats["relations_added"] += 1
            src_rows = conn.execute(
                "SELECT document_id, import_id, created_at FROM relation_sources WHERE relation_id = ?", (rel["id"],)
            ).fetchall()
            for sr in src_rows:
                conn.execute(
                    """INSERT INTO relation_sources(relation_id, document_id, import_id, created_at) VALUES (?, ?, ?, ?)
                       ON CONFLICT(relation_id, document_id) DO NOTHING""",
                    (rel_id, sr["document_id"], sr["import_id"], sr["created_at"]),
                )
            for ev in conn.execute(
                "SELECT document_id, import_id, chunk_index, quote, verified, created_at FROM evidence "
                "WHERE owner_kind = 'relation' AND owner_id = ? AND map_id = ?", (rel["id"], row["id"]),
            ).fetchall():
                conn.execute(
                    "INSERT INTO evidence(map_id, owner_kind, owner_id, document_id, import_id, chunk_index, quote, verified, created_at) "
                    "VALUES (?, 'relation', ?, ?, ?, ?, ?, ?, ?)",
                    (target_id, rel_id, ev["document_id"], ev["import_id"], ev["chunk_index"], ev["quote"],
                     ev["verified"], ev["created_at"]),
                )

    # 清理复制后没有任何成员的新分组
    for gid in new_group_ids:
        count = conn.execute("SELECT COUNT(*) FROM concepts WHERE map_id = ? AND group_id = ?", (target_id, gid)).fetchone()[0]
        if count == 0:
            conn.execute("DELETE FROM map_groups WHERE id = ?", (gid,))

    conn.execute("UPDATE maps SET updated_at = ? WHERE id = ?", (now, target_id))
    titles = "、".join(row["title"] for row, _, _ in source_maps)
    map_store.push_revision(conn, target_id, f"合并脑图「{titles}」")
    return {
        "ok": True, "map_id": target_id,
        "merged_maps": [{"id": row["id"], "title": row["title"]} for row, _, _ in source_maps],
        "stats": stats,
        "selected": sorted(selected_set),
    }
