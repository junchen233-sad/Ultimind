"""小概念（v0.7）：按分组与跨组引用计数确定性计算的视图层出现节点。

规则（与需求一致，全部确定性，可重复执行）：
- 某个分组 G 内有 ≥2 个概念引用别组概念 C → 在 G 内放一个 C 的正常节点（同 entity_id / 同名，auto_key=n:G:本体）；
- 某个分组 G 内只有 1 个概念引用别组概念 C → 在该引用者旁放一个小概念（display=small，auto_key=s:G:本体:引用者）；
- 只被 1 个概念引用的前置叶子概念也做成小概念（同组内，auto_key=leaf:本体:引用者）；
- 自动节点同步时复用原 id 与坐标；关系端点改写到对应出现节点（同一组内就近显示，不再跨组拉长线）；
- 本体概念（auto_created=0）始终保留；取消引用后自动节点被回收（其关系回退到本体节点）。
"""

from __future__ import annotations

from .constants import RELATION_TYPES
from .db import get_db, now_iso

_REQUIRES_TYPES = ("requires", "step_uses")


def sync_small_concepts(conn, map_id: int) -> dict:
    """在已有事务连接上同步一张图的小概念出现节点；返回统计。"""
    now = now_iso()
    rows = [dict(r) for r in conn.execute(
        "SELECT id, entity_id, node_kind, name, norm_key, alias, definition, context, group_id, origin, mastery, "
        "role, full_text, display, auto_created, auto_key, pos_x, pos_y FROM concepts WHERE map_id = ? ORDER BY id",
        (map_id,),
    )]
    if not rows:
        return {"created": 0, "updated": 0, "removed": 0}
    by_id = {int(r["id"]): r for r in rows}
    if any(r["node_kind"] == "stem_group" and not int(r["auto_created"] or 0) for r in rows):
        return _sync_stem_question(conn, map_id, rows, now)
    base_rows = [r for r in rows if not int(r["auto_created"] or 0) and r["entity_id"] is not None]
    auto_rows = [r for r in rows if int(r["auto_created"] or 0)]
    if not base_rows:
        return {"created": 0, "updated": 0, "removed": 0}

    # 每个本体的代表出现位置（优先有分组的）
    entity_base: dict[int, dict] = {}
    entity_group: dict[int, int | None] = {}
    for r in base_rows:
        eid = int(r["entity_id"])
        cur = entity_base.get(eid)
        if cur is None or (cur["group_id"] is None and r["group_id"] is not None):
            entity_base[eid] = r
    for eid, r in entity_base.items():
        entity_group[eid] = int(r["group_id"]) if r["group_id"] is not None else None

    def entity_of(row: dict) -> int | None:
        if row.get("entity_id") is None:
            return None
        return int(row["entity_id"])

    relations = [dict(r) for r in conn.execute(
        "SELECT id, source_id, target_id, type FROM relations WHERE map_id = ? ORDER BY id", (map_id,)
    )]
    relations = [r for r in relations if RELATION_TYPES.get(r["type"], {}).get("on_graph", True)]

    def group_of_row(row: dict) -> int | None:
        if row["group_id"] is not None:
            return int(row["group_id"])
        eid = entity_of(row)
        return entity_group.get(eid) if eid is not None else None

    # 1) 统计跨组引用： (group_id, target_entity) -> {source_row_id: source_row}
    refs: dict[tuple[int, int], dict[int, dict]] = {}
    for rel in relations:
        src = by_id.get(int(rel["source_id"]))
        tgt = by_id.get(int(rel["target_id"]))
        if src is None or tgt is None:
            continue
        if int(src["auto_created"] or 0):
            # 自动出现节点不作为引用者：用其本体在组内的代表节点
            eid = entity_of(src)
            src = entity_base.get(eid) if eid is not None else None
            if src is None:
                continue
        teid = entity_of(tgt)
        if teid is None:
            continue
        g = group_of_row(src)
        if g is None:
            continue
        home = entity_group.get(teid)
        if home is None or home == g:
            continue
        if teid == entity_of(src):
            continue
        refs.setdefault((g, teid), {})[int(src["id"])] = src

    # 2) 期望的自动节点
    desired: dict[str, dict] = {}
    for (g, teid), sources in refs.items():
        base = entity_base.get(teid)
        if base is None:
            continue
        if len(sources) >= 2:
            desired[f"n:{g}:{teid}"] = {
                "entity_id": teid, "group_id": g, "display": "normal",
                "source_ids": set(sources.keys()),
            }
        elif len(sources) == 1:
            src_id = next(iter(sources))
            desired[f"s:{g}:{teid}:{src_id}"] = {
                "entity_id": teid, "group_id": g, "display": "small",
                "source_ids": {src_id},
            }

    # 3) 前置叶子规则（同组内只被 1 个概念 requires/step_uses 引用、自己没有 requires 的知识叶子）
    in_req: dict[int, list[dict]] = {}
    out_req: dict[int, int] = {}
    for rel in relations:
        src = by_id.get(int(rel["source_id"]))
        tgt = by_id.get(int(rel["target_id"]))
        if src is None or tgt is None:
            continue
        if int(src["auto_created"] or 0) or int(tgt["auto_created"] or 0):
            continue
        if rel["type"] == "requires":
            out_req[int(src["id"])] = out_req.get(int(src["id"]), 0) + 1
        if rel["type"] in _REQUIRES_TYPES:
            in_req.setdefault(int(tgt["id"]), []).append(src)
    leaf_small: dict[int, str] = {}
    for r in base_rows:
        if r["node_kind"] != "concept" or r["role"] == "trunk":
            continue
        eid = entity_of(r)
        if eid is None:
            continue
        # 每个本体只有一个本体现节点时才考虑
        if sum(1 for x in base_rows if entity_of(x) == eid) != 1:
            continue
        callers = in_req.get(int(r["id"]), [])
        if len(callers) != 1 or out_req.get(int(r["id"]), 0) > 0:
            continue
        caller = callers[0]
        if group_of_row(caller) is None or group_of_row(caller) != group_of_row(r):
            continue
        leaf_small[int(r["id"])] = f"leaf:{eid}:{int(caller['id'])}"

    # 4) 同步自动节点（复用 id 与坐标）
    existing_by_key = {str(r["auto_key"]): r for r in auto_rows if r["auto_key"]}
    key_to_id: dict[str, int] = {}
    created = updated = 0
    for key, spec in desired.items():
        base = entity_base[spec["entity_id"]]
        cur = existing_by_key.get(key)
        if cur is not None:
            key_to_id[key] = int(cur["id"])
            if (cur["display"] != spec["display"] or cur["group_id"] != spec["group_id"]
                    or cur["name"] != base["name"] or cur["entity_id"] != spec["entity_id"]):
                conn.execute(
                    "UPDATE concepts SET entity_id = ?, group_id = ?, display = ?, name = ?, norm_key = ?, "
                    "definition = ?, context = ?, origin = ?, mastery = ?, role = ?, full_text = ?, "
                    "node_kind = ?, alias = ?, updated_at = ? WHERE id = ?",
                    (spec["entity_id"], spec["group_id"], spec["display"], base["name"], base["norm_key"],
                     base["definition"], base["context"], base["origin"], base["mastery"],
                     ("branch" if base["role"] in ("trunk", "branch") else ""),
                     base["full_text"], base["node_kind"], base["alias"], now, int(cur["id"])),
                )
                updated += 1
        else:
            cur_row = conn.execute(
                """INSERT INTO concepts(map_id, entity_id, node_kind, name, norm_key, alias, definition,
                                        definition_custom, context, group_id, origin, mastery, role, user_edited,
                                        full_text, display, auto_created, auto_key, pos_x, pos_y, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, 0, ?, ?, 1, ?, NULL, NULL, ?, ?)""",
                (map_id, spec["entity_id"], base["node_kind"], base["name"], base["norm_key"], base["alias"],
                 base["definition"], base["context"], spec["group_id"], base["origin"], base["mastery"],
                 ("branch" if base["role"] in ("trunk", "branch") else ""), base["full_text"], spec["display"], key, now, now),
            )
            new_id = int(cur_row.lastrowid)
            key_to_id[key] = new_id
            by_id[new_id] = {
                "id": new_id, "entity_id": spec["entity_id"], "group_id": spec["group_id"],
                "auto_created": 1, "auto_key": key, "display": spec["display"], "name": base["name"],
            }
            created += 1

    # 5) 回收不再需要的自动节点：先把指向它们的关系改回本体节点
    removed = 0
    for cur in auto_rows:
        key = str(cur["auto_key"] or "")
        if key in key_to_id:
            continue
        eid = entity_of(cur)
        fallback = int(entity_base[eid]["id"]) if eid in entity_base else None
        if fallback is not None:
            conn.execute("UPDATE relations SET target_id = ? WHERE map_id = ? AND target_id = ?",
                         (fallback, map_id, int(cur["id"])))
            conn.execute("UPDATE relations SET source_id = ? WHERE map_id = ? AND source_id = ?",
                         (fallback, map_id, int(cur["id"])))
        conn.execute("DELETE FROM concepts WHERE id = ? AND map_id = ?", (int(cur["id"]), map_id))
        removed += 1

    # 6) 关系端点改写到对应出现节点
    for rel in relations:
        src = by_id.get(int(rel["source_id"]))
        tgt = by_id.get(int(rel["target_id"]))
        if src is None or tgt is None:
            continue
        if int(src["auto_created"] or 0):
            eid = entity_of(src)
            src = entity_base.get(eid) if eid is not None else None
            if src is None:
                continue
        teid = entity_of(tgt)
        if teid is None:
            continue
        g = group_of_row(src)
        if g is None:
            continue
        if teid == entity_of(src):
            continue
        want_id = None
        if f"n:{g}:{teid}" in key_to_id:
            want_id = key_to_id[f"n:{g}:{teid}"]
        elif f"s:{g}:{teid}:{int(src['id'])}" in key_to_id:
            want_id = key_to_id[f"s:{g}:{teid}:{int(src['id'])}"]
        if want_id is not None and int(rel["target_id"]) != want_id:
            conn.execute("UPDATE relations SET target_id = ? WHERE id = ?", (want_id, int(rel["id"])))
            rel["target_id"] = want_id
        elif want_id is not None and int(rel["source_id"]) != int(src["id"]) and int(src["auto_created"] or 0) == 0:
            pass

    # 7) 前置叶子小概念标记（只动 auto_key 以 leaf: 开头的本体现节点）
    for r in base_rows:
        key = leaf_small.get(int(r["id"]))
        cur_key = str(r["auto_key"] or "")
        if key is not None:
            if r["display"] != "small" or cur_key != key:
                conn.execute("UPDATE concepts SET display = 'small', auto_key = ?, updated_at = ? WHERE id = ?",
                             (key, now, int(r["id"])))
                updated += 1
        elif cur_key.startswith("leaf:"):
            if r["display"] != "normal" or cur_key != "":
                conn.execute("UPDATE concepts SET display = 'normal', auto_key = '', updated_at = ? WHERE id = ?",
                             (now, int(r["id"])))
                updated += 1

    return {"created": created, "updated": updated, "removed": removed}


def _sync_stem_question(conn, map_id: int, rows: list[dict], now: str) -> dict:
    """新问题图的小概念：题干条件（hidden condition）在主步骤/推导步骤旁各生成一个小概念出现节点。
    - 主步骤直接使用题干条件：qs:步骤:条件（默认可见）；
    - 推导步骤使用题干条件：qh:步骤:条件（默认隐藏，点击推导步骤时由前端显示）；
    - 步骤使用派生条件（可见 condition）不生成小概念，直接连可见条件节点。
    """
    by_id = {int(r["id"]): r for r in rows}

    def base_row(row: dict | None) -> dict | None:
        if row is None:
            return None
        if int(row.get("auto_created") or 0) and row.get("entity_id") is not None:
            for r in rows:
                if not int(r.get("auto_created") or 0) and r.get("entity_id") == row.get("entity_id"):
                    return r
        return row

    base_rows = [r for r in rows if not int(r.get("auto_created") or 0)]
    relations = [dict(r) for r in conn.execute(
        "SELECT id, source_id, target_id, type FROM relations WHERE map_id = ? ORDER BY id", (map_id,)
    )]
    relations = [r for r in relations if RELATION_TYPES.get(r["type"], {}).get("on_graph", True)]
    base_by_id = {int(r["id"]): r for r in base_rows}
    base_by_entity = {}
    for r in base_rows:
        if r.get("entity_id") is not None:
            base_by_entity[int(r["entity_id"])] = r

    # 主步骤集合：question --has_step--> step --step_next--> step
    has_step: dict[int, list[int]] = {}
    step_next: dict[int, list[int]] = {}
    for rel in relations:
        if rel["type"] == "has_step":
            has_step.setdefault(int(rel["source_id"]), []).append(int(rel["target_id"]))
        elif rel["type"] == "step_next":
            step_next.setdefault(int(rel["source_id"]), []).append(int(rel["target_id"]))
    main_steps: set[int] = set()
    stack: list[int] = []
    for q in base_rows:
        if q["node_kind"] == "question":
            for sid in has_step.get(int(q["id"]), []):
                if sid in base_by_id and base_by_id[sid]["node_kind"] == "step":
                    stack.append(sid)
    while stack:
        cur = stack.pop()
        if cur in main_steps:
            continue
        main_steps.add(cur)
        for nxt in step_next.get(cur, []):
            if nxt in base_by_id and base_by_id[nxt]["node_kind"] == "step" and nxt not in main_steps:
                stack.append(nxt)
    steps = {int(r["id"]) for r in base_rows if r["node_kind"] == "step"}

    # 期望的小概念：主步骤/推导步骤 step_uses 指向 hidden 题干条件
    desired: dict[str, dict] = {}
    for rel in relations:
        if rel["type"] != "step_uses":
            continue
        src = base_row(by_id.get(int(rel["source_id"])))
        tgt = base_row(by_id.get(int(rel["target_id"])))
        if src is None or tgt is None:
            continue
        if src["node_kind"] != "step" or tgt["node_kind"] != "condition":
            continue
        if src["entity_id"] is None or tgt["entity_id"] is None:
            continue
        if (tgt.get("display") or "normal") != "hidden":
            continue
        sid, cid = int(src["id"]), int(tgt["id"])
        prefix = "qs" if sid in main_steps else "qh"
        key = f"{prefix}:{sid}:{cid}"
        desired[key] = {
            "entity_id": int(tgt["entity_id"]), "base": tgt, "display": "small",
            "step_id": sid, "cond_id": cid, "auto_key": key,
        }

    auto_rows = [r for r in rows if int(r.get("auto_created") or 0)]
    existing_by_key = {str(r["auto_key"]): r for r in auto_rows if r.get("auto_key")}
    key_to_id: dict[str, int] = {}
    created = updated = 0
    for key, spec in desired.items():
        base = spec["base"]
        cur = existing_by_key.get(key)
        if cur is not None:
            key_to_id[key] = int(cur["id"])
            if (cur["display"] != spec["display"] or cur["name"] != base["name"]
                    or cur["entity_id"] != spec["entity_id"] or cur["node_kind"] != "condition"
                    or (cur["group_id"] != base["group_id"])):
                conn.execute(
                    "UPDATE concepts SET entity_id = ?, group_id = ?, display = ?, name = ?, norm_key = ?, "
                    "definition = ?, context = ?, origin = ?, mastery = ?, role = ?, full_text = ?, "
                    "node_kind = ?, alias = ?, updated_at = ? WHERE id = ?",
                    (spec["entity_id"], base["group_id"], spec["display"], base["name"], base["norm_key"],
                     base["definition"], base["context"], base["origin"], base["mastery"], "",
                     base["full_text"], "condition", base["alias"], now, int(cur["id"])),
                )
                updated += 1
        else:
            cur_row = conn.execute(
                """INSERT INTO concepts(map_id, entity_id, node_kind, name, norm_key, alias, definition,
                                        definition_custom, context, group_id, origin, mastery, role, user_edited,
                                        full_text, display, auto_created, auto_key, pos_x, pos_y, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, 0, ?, ?, 1, ?, NULL, NULL, ?, ?)""",
                (map_id, spec["entity_id"], "condition", base["name"], base["norm_key"], base["alias"],
                 base["definition"], base["context"], base["group_id"], base["origin"], base["mastery"], "",
                 base["full_text"], spec["display"], key, now, now),
            )
            new_id = int(cur_row.lastrowid)
            key_to_id[key] = new_id
            created += 1

    removed = 0
    for cur in auto_rows:
        key = str(cur["auto_key"] or "")
        if key in key_to_id:
            continue
        fallback = None
        if cur.get("entity_id") is not None:
            b = base_by_entity.get(int(cur["entity_id"]))
            fallback = int(b["id"]) if b is not None else None
        if fallback is not None:
            conn.execute("UPDATE relations SET target_id = ? WHERE map_id = ? AND target_id = ?",
                         (fallback, map_id, int(cur["id"])))
            conn.execute("UPDATE relations SET source_id = ? WHERE map_id = ? AND source_id = ?",
                         (fallback, map_id, int(cur["id"])))
        conn.execute("DELETE FROM concepts WHERE id = ? AND map_id = ?", (int(cur["id"]), map_id))
        removed += 1

    # 关系端点改写到小概念出现节点
    for rel in relations:
        if rel["type"] != "step_uses":
            continue
        src = base_row(by_id.get(int(rel["source_id"])))
        tgt = base_row(by_id.get(int(rel["target_id"])))
        if src is None or tgt is None:
            continue
        if src["node_kind"] != "step" or tgt["node_kind"] != "condition":
            continue
        if (tgt.get("display") or "normal") != "hidden":
            continue
        sid, cid = int(src["id"]), int(tgt["id"])
        prefix = "qs" if sid in main_steps else "qh"
        want_id = key_to_id.get(f"{prefix}:{sid}:{cid}")
        if want_id is not None and int(rel["target_id"]) != want_id:
            conn.execute("UPDATE relations SET target_id = ? WHERE id = ?", (want_id, int(rel["id"])))
    return {"created": created, "updated": updated, "removed": removed}


def sync_map_small_concepts(map_id: int) -> dict:
    """独立事务版本：在导入入库 / 合并 / 删除之后调用。"""
    with get_db() as conn:
        return sync_small_concepts(conn, map_id)
