"""脑图与文件夹：嵌套文件夹树、多脑图 CRUD、简介页数据、软删除恢复。"""

from __future__ import annotations

import sqlite3

from . import map_store
import json

from .constants import GRAPH_TYPES, RELATION_TYPES
from .db import get_db, now_iso
from .errors import BadInput, Conflict, NotFound

MAX_TITLE_CHARS = 80
MAX_FOLDER_CHARS = 60

# 不画在画布上的关系类型（related）：统计画布边数时要排除
_HIDDEN_EDGE_TYPES = tuple(t for t, meta in RELATION_TYPES.items() if not meta.get("on_graph", True))


def _graph_edge_count(conn: sqlite3.Connection, map_id: int) -> int:
    if not _HIDDEN_EDGE_TYPES:
        return conn.execute("SELECT COUNT(*) FROM relations WHERE map_id = ?", (map_id,)).fetchone()[0]
    marks = ",".join("?" for _ in _HIDDEN_EDGE_TYPES)
    return conn.execute(
        f"SELECT COUNT(*) FROM relations WHERE map_id = ? AND type NOT IN ({marks})",
        (map_id, *_HIDDEN_EDGE_TYPES),
    ).fetchone()[0]


def _clean_title(value: str, fallback: str = "未命名脑图") -> str:
    text = " ".join(str(value or "").split())
    return (text or fallback)[:MAX_TITLE_CHARS]


def _clean_folder_name(value: str) -> str:
    text = " ".join(str(value or "").split())
    if not text:
        raise BadInput("文件夹名称不能为空")
    return text[:MAX_FOLDER_CHARS]


# ---------------------------------------------------------------- 文件夹

def _folder_children(conn: sqlite3.Connection, folder_id: int) -> tuple[list[dict], list[dict]]:
    folders = [dict(r) for r in conn.execute(
        "SELECT id, name FROM folders WHERE parent_id = ? ORDER BY sort_order, id", (folder_id,)
    )]
    maps = [dict(r) for r in conn.execute(
        "SELECT id, title FROM maps WHERE folder_id = ? AND deleted_at IS NULL ORDER BY id", (folder_id,)
    )]
    return folders, maps


def create_folder(name: str, parent_id: int | None = None) -> dict:
    name = _clean_folder_name(name)
    with get_db() as conn:
        if parent_id is not None:
            parent = conn.execute("SELECT 1 FROM folders WHERE id = ?", (parent_id,)).fetchone()
            if parent is None:
                raise NotFound("上级文件夹不存在")
        cur = conn.execute(
            "INSERT INTO folders(name, parent_id, sort_order, created_at) VALUES (?, ?, ?, ?)",
            (name, parent_id, 0, now_iso()),
        )
        return {"id": int(cur.lastrowid), "name": name, "parent_id": parent_id}


def update_folder(folder_id: int, *, name: str | None = None, parent_id: int | None = None,
                  parent_set: bool = False) -> dict:
    with get_db() as conn:
        row = conn.execute("SELECT * FROM folders WHERE id = ?", (folder_id,)).fetchone()
        if row is None:
            raise NotFound("文件夹不存在")
        new_name = _clean_folder_name(name) if name is not None else row["name"]
        new_parent = row["parent_id"]
        if parent_set:
            if parent_id is not None:
                if parent_id == folder_id:
                    raise BadInput("不能把文件夹移动到自身内部")
                target = conn.execute("SELECT 1 FROM folders WHERE id = ?", (parent_id,)).fetchone()
                if target is None:
                    raise NotFound("目标上级文件夹不存在")
                # 防止把父文件夹移进自己的后代
                cursor = parent_id
                seen = set()
                while cursor is not None and cursor not in seen:
                    if cursor == folder_id:
                        raise BadInput("不能把文件夹移动到自己的子文件夹里")
                    seen.add(cursor)
                    r = conn.execute("SELECT parent_id FROM folders WHERE id = ?", (cursor,)).fetchone()
                    cursor = r["parent_id"] if r else None
            new_parent = parent_id
        conn.execute("UPDATE folders SET name = ?, parent_id = ? WHERE id = ?", (new_name, new_parent, folder_id))
        return {"id": folder_id, "name": new_name, "parent_id": new_parent}


def delete_folder(folder_id: int, confirm: bool = False) -> dict:
    """删除文件夹：把其中的子文件夹与脑图移到上一级（不删除内容），需要确认。"""
    with get_db() as conn:
        row = conn.execute("SELECT * FROM folders WHERE id = ?", (folder_id,)).fetchone()
        if row is None:
            raise NotFound("文件夹不存在")
        children, maps = _folder_children(conn, folder_id)
        if (children or maps) and not confirm:
            raise Conflict(
                f"文件夹「{row['name']}」里还有 {len(maps)} 张脑图、{len(children)} 个子文件夹；"
                "删除后它们会移到上一级（内容不会丢失），请确认后再操作"
            )
        parent = row["parent_id"]
        conn.execute("UPDATE folders SET parent_id = ? WHERE parent_id = ?", (parent, folder_id))
        conn.execute("UPDATE maps SET folder_id = ? WHERE folder_id = ?", (parent, folder_id))
        conn.execute("DELETE FROM folders WHERE id = ?", (folder_id,))
        return {"ok": True, "name": row["name"], "moved_maps": len(maps), "moved_folders": len(children),
                "new_parent_id": parent}


# ---------------------------------------------------------------- 脑图基础

def _insert_map(conn: sqlite3.Connection, title: str, folder_id: int | None, description: str) -> int:
    now = now_iso()
    cur = conn.execute(
        "INSERT INTO maps(title, folder_id, description, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
        (_clean_title(title), folder_id, str(description or "")[:500], now, now),
    )
    return int(cur.lastrowid)


def create_map(title: str, folder_id: int | None = None, description: str = "") -> dict:
    with get_db() as conn:
        if folder_id is not None:
            if conn.execute("SELECT 1 FROM folders WHERE id = ?", (folder_id,)).fetchone() is None:
                raise NotFound("所属文件夹不存在")
        map_id = _insert_map(conn, title, folder_id, description)
        map_store.ensure_history(conn, map_id)
    return get_map(map_id)


def _row_to_map_brief(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    map_id = row["id"]
    node_count = conn.execute("SELECT COUNT(*) FROM concepts WHERE map_id = ?", (map_id,)).fetchone()[0]
    edge_count = _graph_edge_count(conn, map_id)
    doc_count = conn.execute("SELECT COUNT(*) FROM map_documents WHERE map_id = ?", (map_id,)).fetchone()[0]
    imports = _active_imports(conn, map_id)
    return {
        "id": map_id,
        "title": row["title"],
        "folder_id": row["folder_id"],
        "description": row["description"],
        "graph_type": row["graph_type"] if "graph_type" in row.keys() and row["graph_type"] else "knowledge",
        "node_count": node_count,
        "edge_count": edge_count,
        "doc_count": doc_count,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "active_imports": imports,
    }


def _active_imports(conn: sqlite3.Connection, map_id: int) -> list[dict]:
    rows = conn.execute(
        """SELECT i.id, i.document_id, i.kind,
                  CASE WHEN i.kind = 'regenerate' THEN '重新生成整张脑图' ELSE d.title END AS document_title,
                  i.status, i.stage, i.error, i.chunk_done, i.chunk_total, i.updated_at
           FROM imports i JOIN documents d ON d.id = i.document_id
           WHERE i.map_id = ? AND i.status IN ('queued', 'running', 'awaiting_review', 'failed')
           ORDER BY i.id DESC""",
        (map_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def get_map(map_id: int, *, include_deleted: bool = False) -> dict:
    with get_db() as conn:
        row = conn.execute("SELECT * FROM maps WHERE id = ?", (map_id,)).fetchone()
        if row is None or (row["deleted_at"] and not include_deleted):
            raise NotFound("脑图不存在或已被删除")
        folder = None
        if row["folder_id"] is not None:
            f = conn.execute("SELECT id, name FROM folders WHERE id = ?", (row["folder_id"],)).fetchone()
            folder = dict(f) if f else None
        brief = _row_to_map_brief(conn, row)
        docs_hidden = ""
        docs_params: tuple = (map_id,)
        if _HIDDEN_EDGE_TYPES:
            marks = ",".join("?" for _ in _HIDDEN_EDGE_TYPES)
            docs_hidden = f" AND r.type NOT IN ({marks})"
            docs_params = (*_HIDDEN_EDGE_TYPES, map_id)
        documents = [dict(r) for r in conn.execute(
            f"""SELECT d.id, d.title, d.filename, md.added_at,
                      (SELECT COUNT(*) FROM node_sources ns JOIN concepts c ON c.id = ns.node_id
                        WHERE c.map_id = md.map_id AND ns.document_id = d.id) AS node_count,
                      (SELECT COUNT(*) FROM relation_sources rs JOIN relations r ON r.id = rs.relation_id
                        WHERE r.map_id = md.map_id AND rs.document_id = d.id{docs_hidden}) AS relation_count
               FROM map_documents md JOIN documents d ON d.id = md.document_id
               WHERE md.map_id = ? ORDER BY md.added_at, d.id""",
            docs_params,
        )]
        imports = [dict(r) for r in conn.execute(
            """SELECT i.id, i.document_id, i.kind,
                      CASE WHEN i.kind = 'regenerate' THEN '重新生成整张脑图' ELSE d.title END AS document_title,
                      i.status, i.stage, i.error, i.chunk_done, i.chunk_total, i.created_at, i.updated_at
               FROM imports i JOIN documents d ON d.id = i.document_id
               WHERE i.map_id = ? ORDER BY i.id DESC""",
            (map_id,),
        )]
        groups = [dict(r) for r in conn.execute(
            """SELECT g.id, g.name, g.hub_id,
                      (SELECT COUNT(*) FROM concepts c WHERE c.group_id = g.id) AS member_count
               FROM map_groups g WHERE g.map_id = ? ORDER BY g.sort_order, g.id""",
            (map_id,),
        )]
        history = map_store.history_state(conn, map_id)

        def _json(text, fallback):
            try:
                value = json.loads(text or "")
                return value if isinstance(value, type(fallback)) else fallback
            except Exception:
                return fallback

        versions = map_store.list_versions(conn, map_id)
        return {
            **brief,
            "folder": folder,
            "folder_name": folder["name"] if folder else "",
            "documents": documents,
            "imports": imports,
            "groups": groups,
            "history": history,
            "deleted_at": row["deleted_at"],
            "type_source": row["type_source"] or "default",
            "type_evidence": _json(row["type_evidence_json"], {}),
            "learner_profile": _json(row["learner_profile_json"], {}),
            "limits": _json(row["limits_json"], {}),
            "versions": versions,
            "version_count": len(versions),
        }


def update_map(map_id: int, *, title: str | None = None, description: str | None = None,
               folder_id: int | None = None, folder_set: bool = False) -> dict:
    with get_db() as conn:
        row = conn.execute("SELECT * FROM maps WHERE id = ? AND deleted_at IS NULL", (map_id,)).fetchone()
        if row is None:
            raise NotFound("脑图不存在或已被删除")
        new_title = _clean_title(title) if title is not None else row["title"]
        new_desc = str(description)[:500] if description is not None else row["description"]
        new_folder = row["folder_id"]
        if folder_set:
            if folder_id is not None:
                if conn.execute("SELECT 1 FROM folders WHERE id = ?", (folder_id,)).fetchone() is None:
                    raise NotFound("目标文件夹不存在")
            new_folder = folder_id
        conn.execute(
            "UPDATE maps SET title = ?, description = ?, folder_id = ?, updated_at = ? WHERE id = ?",
            (new_title, new_desc, new_folder, now_iso(), map_id),
        )
    return get_map(map_id)


def _load_json_col(conn, map_id: int, col: str, fallback: dict) -> dict:
    row = conn.execute(f"SELECT {col} FROM maps WHERE id = ?", (map_id,)).fetchone()
    if row is None:
        return dict(fallback)
    try:
        value = json.loads(row[col] or "")
        return value if isinstance(value, dict) else dict(fallback)
    except Exception:
        return dict(fallback)


def set_map_type(map_id: int, graph_type: str, confirm: bool = False) -> dict:
    """切换脑图类型（简介页）：不自动重新生成；会清掉钉住坐标（布局由新类型接管）；需 confirm=true。"""
    graph_type = str(graph_type or "").strip().lower()
    if graph_type not in GRAPH_TYPES:
        raise BadInput(f"未知的脑图类型：{graph_type}")
    with get_db() as conn:
        row = conn.execute("SELECT * FROM maps WHERE id = ? AND deleted_at IS NULL", (map_id,)).fetchone()
        if row is None:
            raise NotFound("脑图不存在或已被删除")
        current = row["graph_type"] or "knowledge"
        if graph_type == current:
            return get_map(map_id)
        node_count = conn.execute("SELECT COUNT(*) FROM concepts WHERE map_id = ?", (map_id,)).fetchone()[0]
        if node_count > 0 and not confirm:
            raise Conflict(
                "切换脑图类型会切换布局模式并清除已钉住的坐标；不会自动重新生成，现有内容可能不符合新类型的结构。"
                "请确认后再操作（需要 confirm=true）"
            )
        map_store.ensure_history(conn, map_id)
        conn.execute(
            "UPDATE maps SET graph_type = ?, type_source = 'user', updated_at = ? WHERE id = ?",
            (graph_type, now_iso(), map_id),
        )
        # 钉住坐标清空：交给新类型的布局接管
        conn.execute("UPDATE concepts SET pos_x = NULL, pos_y = NULL WHERE map_id = ?", (map_id,))
        map_store.push_revision(conn, map_id, f"切换脑图类型为「{graph_type}」")
    return get_map(map_id)


def update_map_settings(map_id: int, *, learner_profile: dict | None = None,
                        limits: dict | None = None) -> dict:
    """更新按图保存的设置（学习者参数 / 规模费用上限），不触发重新生成、不记入撤销。"""
    with get_db() as conn:
        row = conn.execute("SELECT * FROM maps WHERE id = ? AND deleted_at IS NULL", (map_id,)).fetchone()
        if row is None:
            raise NotFound("脑图不存在或已被删除")
        sets, params = [], []
        if learner_profile is not None:
            if not isinstance(learner_profile, dict):
                raise BadInput("学习者参数格式不合法")
            sets.append("learner_profile_json = ?")
            params.append(json.dumps(learner_profile, ensure_ascii=False))
        if limits is not None:
            if not isinstance(limits, dict):
                raise BadInput("上限设置格式不合法")
            merged = _load_json_col(conn, map_id, "limits_json", {})
            for key in ("max_nodes", "max_cost"):
                if key in limits:
                    if limits[key] is None or limits[key] == "":
                        merged.pop(key, None)
                    else:
                        try:
                            merged[key] = max(0, int(limits[key])) if key == "max_nodes" else max(0.0, float(limits[key]))
                        except (TypeError, ValueError):
                            raise BadInput("上限设置不合法")
            sets.append("limits_json = ?")
            params.append(json.dumps(merged, ensure_ascii=False))
        if sets:
            params.append(map_id)
            conn.execute(f"UPDATE maps SET {', '.join(sets)}, updated_at = ? WHERE id = ?", params[:-1] + [now_iso(), map_id])
    return get_map(map_id)


def delete_map(map_id: int, confirm: bool = False) -> dict:
    """软删除脑图（deleted_at），支持立即恢复；需要确认。"""
    with get_db() as conn:
        row = conn.execute("SELECT * FROM maps WHERE id = ? AND deleted_at IS NULL", (map_id,)).fetchone()
        if row is None:
            raise NotFound("脑图不存在或已被删除")
        running = conn.execute(
            "SELECT COUNT(*) FROM imports WHERE map_id = ? AND status IN ('queued', 'running')", (map_id,)
        ).fetchone()[0]
        if running:
            raise Conflict("这张脑图还有正在处理的导入任务，请等待完成后再删除")
        if not confirm:
            nodes = conn.execute("SELECT COUNT(*) FROM concepts WHERE map_id = ?", (map_id,)).fetchone()[0]
            edges = _graph_edge_count(conn, map_id)
            docs = conn.execute("SELECT COUNT(*) FROM map_documents WHERE map_id = ?", (map_id,)).fetchone()[0]
            raise Conflict(
                f"删除脑图「{row['title']}」会同时隐藏它的 {nodes} 个概念、{edges} 条关系与 {docs} 份资料关联；"
                "删除后可在提示条里撤销恢复，请确认后再操作"
            )
        conn.execute("UPDATE maps SET deleted_at = ? WHERE id = ?", (now_iso(), map_id))
        return {"ok": True, "map_id": map_id, "title": row["title"], "restorable": True}


def restore_map(map_id: int) -> dict:
    with get_db() as conn:
        row = conn.execute("SELECT * FROM maps WHERE id = ?", (map_id,)).fetchone()
        if row is None:
            raise NotFound("脑图不存在")
        if row["deleted_at"] is None:
            raise Conflict("这张脑图没有被删除")
        folder_ok = row["folder_id"] is None or conn.execute(
            "SELECT 1 FROM folders WHERE id = ?", (row["folder_id"],)
        ).fetchone() is not None
        conn.execute(
            "UPDATE maps SET deleted_at = NULL, folder_id = ?, updated_at = ? WHERE id = ?",
            (row["folder_id"] if folder_ok else None, now_iso(), map_id),
        )
    return get_map(map_id)


def list_tree() -> dict:
    with get_db() as conn:
        folders = [dict(r) for r in conn.execute(
            "SELECT id, name, parent_id, sort_order FROM folders ORDER BY sort_order, id"
        )]
        maps = [
            _row_to_map_brief(conn, row)
            for row in conn.execute(
                "SELECT * FROM maps WHERE deleted_at IS NULL ORDER BY id"
            )
        ]
    return {"folders": folders, "maps": maps}


def list_deleted_maps() -> list[dict]:
    with get_db() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT id, title, deleted_at FROM maps WHERE deleted_at IS NOT NULL ORDER BY deleted_at DESC LIMIT 20"
        )]
