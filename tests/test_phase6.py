"""Phase 6 测试：历史版本（检查点）与自动快照接入、一键恢复（恢复前自动备份 + 撤销撤回）。

覆盖：
- 手动保存版本 / 列表字段 / 删除 / 不存在的版本 404 / 恢复前必须 confirm
- 一键恢复：先自动存「恢复前自动备份」检查点 → 恢复快照 → 记入撤销历史（undo 撤回恢复、redo 再恢复）
- 自动检查点：整图重新生成前、移除资料贡献前、合并概念前、拆分概念前（reason / auto / label）
- 自动检查点只保留最近 30 个，手动保存不受裁剪
- 旧图撤销/重做在版本功能加入后不受影响（撤销重做仍按快照栈工作，版本表不参与裁剪）
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="ultimind-p6-")
os.environ.setdefault("ULTIMIND_MOCK", "1")
os.environ.setdefault("ULTIMIND_DB", str(Path(_TMP) / "p6.db"))
os.environ.setdefault("ULTIMIND_CHUNK_CHARS", "500")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import map_store  # noqa: E402
from app.db import init_db  # noqa: E402
from app.main import app  # noqa: E402


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("ULTIMIND_DB", str(tmp_path / "ultimind-p6.db"))
    monkeypatch.setenv("ULTIMIND_MOCK", "1")
    monkeypatch.setenv("ULTIMIND_CHUNK_CHARS", "500")
    init_db()
    with TestClient(app) as test_client:
        yield test_client


def _graph(client, map_id) -> dict:
    r = client.get(f"/api/maps/{map_id}/graph")
    assert r.status_code == 200, r.text
    return r.json()


def _versions(client, map_id) -> list[dict]:
    r = client.get(f"/api/maps/{map_id}/versions")
    assert r.status_code == 200, r.text
    return r.json()["versions"]


def _sample_map(client, title="版本测试图") -> int:
    """用示例文档建一张 14 概念的知识点图（mock 同步完成抽取）。"""
    mid = client.post("/api/maps", json={"title": title}).json()["id"]
    payload = client.post("/api/imports/sample", json={"map_id": mid}).json()
    imp = client.get(f"/api/imports/{payload['import_id']}").json()
    assert imp["status"] == "awaiting_review", imp.get("error")
    res = client.post(f"/api/imports/{imp['id']}/confirm", json={"concepts": imp["concepts"], "relations": imp["relations"]})
    assert res.status_code == 200, res.text
    return mid


# ---------------------------------------------------------------- 手动保存 / 列表 / 删除

def test_versions_manual_save_list_and_delete(client):
    mid = _sample_map(client)
    assert _versions(client, mid) == []
    detail = client.get(f"/api/maps/{mid}").json()
    assert detail["versions"] == [] and detail["version_count"] == 0

    r = client.post(f"/api/maps/{mid}/versions", json={"label": "整理分组前"})
    assert r.status_code == 200, r.text
    ver = r.json()
    assert ver["label"] == "整理分组前" and ver["reason"] == "manual" and ver["auto"] is False
    assert ver["node_count"] == 18 and ver["edge_count"] == 15 and ver["group_count"] == 3
    assert len(ver["versions"]) == 1

    # 不填名称默认「手动保存」
    r2 = client.post(f"/api/maps/{mid}/versions")
    assert r2.status_code == 200, r2.text
    assert r2.json()["label"] == "手动保存"

    vers = _versions(client, mid)
    assert [v["label"] for v in vers] == ["手动保存", "整理分组前"]  # 倒序
    assert all(v["reason"] == "manual" and v["auto"] is False for v in vers)
    assert all({"node_count", "edge_count", "group_count", "created_at"} <= set(v) for v in vers)

    # 简介页摘要包含版本
    detail = client.get(f"/api/maps/{mid}").json()
    assert detail["version_count"] == 2 and len(detail["versions"]) == 2

    # 删除
    vid = ver["id"]
    d = client.delete(f"/api/maps/{mid}/versions/{vid}")
    assert d.status_code == 200 and d.json()["deleted"] is True
    assert [v["id"] for v in _versions(client, mid)] == [r2.json()["id"]]
    assert client.delete(f"/api/maps/{mid}/versions/{vid}").status_code == 404

    # 不存在的脑图 / 版本
    assert client.post("/api/maps/99999/versions", json={"label": "x"}).status_code == 404
    assert client.get("/api/maps/99999/versions").status_code == 404
    assert client.post(f"/api/maps/{mid}/versions/99999/restore", json={"confirm": True}).status_code == 404


# ---------------------------------------------------------------- 一键恢复：自动备份 + 撤销撤回

def test_versions_restore_backup_and_undo(client):
    mid = _sample_map(client)
    g0 = _graph(client, mid)
    assert sum(1 for n in g0["nodes"] if not n["auto_created"]) == 14
    snap = client.post(f"/api/maps/{mid}/versions", json={"label": "十四概念版"}).json()
    vid = snap["id"]

    # 改动图：新增一个概念（同时进入撤销历史）
    r = client.post(f"/api/maps/{mid}/concepts", json={"name": "新增临时概念", "definition": "用于测试恢复"})
    assert r.status_code == 200, r.text
    g1 = _graph(client, mid)
    assert sum(1 for n in g1["nodes"] if not n["auto_created"]) == 15

    # 恢复前必须 confirm=true
    bad = client.post(f"/api/maps/{mid}/versions/{vid}/restore", json={})
    assert bad.status_code == 400
    assert sum(1 for n in _graph(client, mid)["nodes"] if not n["auto_created"]) == 15

    # 一键恢复：先自动备份当前（15 概念），再恢复快照（14 概念）
    res = client.post(f"/api/maps/{mid}/versions/{vid}/restore", json={"confirm": True})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["ok"] is True and body["restored_version_id"] == vid and body["restored_label"] == "十四概念版"
    backup_id = body["backup_version_id"]
    assert body["history"]["can_undo"] is True and "恢复到版本" in (body["history"]["undo_label"] or "")

    g2 = _graph(client, mid)
    assert sum(1 for n in g2["nodes"] if not n["auto_created"]) == 14
    assert all(n["name"] != "新增临时概念" for n in g2["nodes"])
    # 恢复后仍可打开概念 / 关系（图完整）
    some_node = g2["nodes"][0]
    assert client.get(f"/api/concepts/{some_node['id']}").status_code == 200

    # 版本列表：出现「恢复前自动备份」（自动、记录的是恢复前的 15 概念状态）
    vers = _versions(client, mid)
    backup = next(v for v in vers if v["id"] == backup_id)
    assert backup["label"] == "恢复前自动备份" and backup["reason"] == "before_restore" and backup["auto"] is True
    assert backup["node_count"] == 19

    # Ctrl+Z 撤回恢复：回到恢复前的 15 概念状态
    undo = client.post(f"/api/maps/{mid}/undo")
    assert undo.status_code == 200, undo.text
    g3 = _graph(client, mid)
    assert sum(1 for n in g3["nodes"] if not n["auto_created"]) == 15 and any(n["name"] == "新增临时概念" for n in g3["nodes"])
    assert undo.json()["can_redo"] is True

    # Ctrl+Y 重做恢复：又回到 14 概念
    redo = client.post(f"/api/maps/{mid}/redo")
    assert redo.status_code == 200, redo.text
    assert sum(1 for n in _graph(client, mid)["nodes"] if not n["auto_created"]) == 14

    # 恢复自动备份本身也可作为版本再恢复（15 概念）
    res2 = client.post(f"/api/maps/{mid}/versions/{backup_id}/restore", json={"confirm": True})
    assert res2.status_code == 200, res2.text
    assert sum(1 for n in _graph(client, mid)["nodes"] if not n["auto_created"]) == 15
    # 每次恢复都会新增一条「恢复前自动备份」
    assert sum(1 for v in _versions(client, mid) if v["reason"] == "before_restore") == 2


# ---------------------------------------------------------------- 自动检查点：整图重新生成 / 移除资料 / 合并拆分概念

def test_versions_auto_checkpoints_on_regenerate_doc_removal_and_entity_ops(client):
    mid = _sample_map(client)
    # 1) 整图重新生成：确认替换前自动保存「整图重新生成前」
    info = client.post(f"/api/maps/{mid}/regenerate").json()
    bundle = client.get(f"/api/imports/{info['import_id']}").json()
    assert bundle["status"] == "awaiting_review"
    res = client.post(
        f"/api/imports/{info['import_id']}/confirm",
        json={"concepts": bundle["concepts"], "relations": bundle["relations"]},
    )
    assert res.status_code == 200 and res.json()["replaced"] is True
    vers = _versions(client, mid)
    regen_ver = next(v for v in vers if v["reason"] == "before_regenerate")
    assert regen_ver["label"] == "整图重新生成前" and regen_ver["auto"] is True and regen_ver["node_count"] == 18

    # 2) 移除资料贡献前：自动保存「移除资料「…」前」
    detail = client.get(f"/api/maps/{mid}").json()
    doc_id = detail["documents"][0]["id"]
    r = client.post(f"/api/maps/{mid}/documents/{doc_id}/remove?confirm=true")
    assert r.status_code == 200, r.text
    vers = _versions(client, mid)
    doc_ver = next(v for v in vers if v["reason"] == "before_doc_removal")
    assert doc_ver["label"].startswith("移除资料「") and doc_ver["auto"] is True and doc_ver["node_count"] == 18

    # 3) 合并概念前：自动保存 before_entity_merge（新建两个概念后把 A 并入 B）
    a = client.post(f"/api/maps/{mid}/concepts", json={"name": "概念甲", "definition": "甲的说明"}).json()
    b = client.post(f"/api/maps/{mid}/concepts", json={"name": "概念乙", "definition": "乙的说明"}).json()
    g = _graph(client, mid)
    ea = next(n for n in g["nodes"] if n["id"] == a["id"])["entity_id"]
    eb = next(n for n in g["nodes"] if n["id"] == b["id"])["entity_id"]
    pv = client.post(f"/api/maps/{mid}/entity-merge-preview", json={"source_id": ea, "target_id": eb, "collapse_same_group": True})
    assert pv.status_code == 200, pv.text
    mg = client.post(f"/api/maps/{mid}/entity-merge", json={"source_id": ea, "target_id": eb, "collapse_same_group": True})
    assert mg.status_code == 200, mg.text
    vers = _versions(client, mid)
    merge_ver = next(v for v in vers if v["reason"] == "before_entity_merge")
    assert merge_ver["label"].startswith("合并概念「概念甲」") and merge_ver["auto"] is True

    # 4) 拆分概念前：先把概念乙拆出一个出现位置再合并回来太绕——直接造两个同本体位置后拆分
    #    用概念乙与新增概念丙建同一本体（通过 PATCH entity_id 并入），再拆分其中一处
    c = client.post(f"/api/maps/{mid}/concepts", json={"name": "概念丙", "definition": "丙的说明"}).json()
    # 合并概念乙与丙（丙并入乙），再拆分：得到两个出现位置后执行拆分
    g = _graph(client, mid)
    eb2 = next(n for n in g["nodes"] if n["id"] == b["id"])["entity_id"]
    ec = next(n for n in g["nodes"] if n["id"] == c["id"])["entity_id"]
    mg2 = client.post(f"/api/maps/{mid}/entity-merge", json={"source_id": ec, "target_id": eb2, "collapse_same_group": True})
    assert mg2.status_code == 200, mg2.text
    ent = client.get(f"/api/maps/{mid}/entities/{eb2}").json()
    occs = ent.get("occurrences") or []
    assert len(occs) >= 2, ent
    sp = client.post(
        f"/api/maps/{mid}/entity-split",
        json={"entity_id": eb2, "occurrence_ids": [occs[-1]["id"]], "name": "概念丙（拆出）"},
    )
    assert sp.status_code == 200, sp.text
    vers = _versions(client, mid)
    split_ver = next(v for v in vers if v["reason"] == "before_entity_split")
    assert split_ver["label"].startswith("拆分概念「") and split_ver["auto"] is True
    # 版本倒序：最新的在最前
    assert vers[0]["id"] == split_ver["id"] or vers[0]["id"] > split_ver["id"]


# ---------------------------------------------------------------- 自动检查点裁剪（30 个）与手动不受限

def test_versions_auto_trim_30_manual_unlimited(client):
    mid = _sample_map(client)
    # 直接通过 map_store 造 33 个自动检查点 + 2 个手动检查点
    from app.db import get_db
    with get_db() as conn:
        for i in range(33):
            map_store.create_version(conn, mid, f"自动 {i}", "manual", auto=True)
        for i in range(2):
            map_store.create_version(conn, mid, f"手动 {i}", "manual", auto=False)
    vers = _versions(client, mid)
    autos = [v for v in vers if v["auto"]]
    manuals = [v for v in vers if not v["auto"]]
    assert len(autos) == 30, len(autos)
    assert len(manuals) == 2, len(manuals)
    # 保留最近的 30 个自动检查点（自动 3..32）
    assert {v["label"] for v in autos} == {f"自动 {i}" for i in range(3, 33)}
    assert {v["label"] for v in manuals} == {"手动 0", "手动 1"}

    # 旧图撤销重做不受影响：新增概念 → 撤销 → 重做，版本表不变
    before_ids = [v["id"] for v in _versions(client, mid)]
    client.post(f"/api/maps/{mid}/concepts", json={"name": "撤销测试概念"})
    assert client.post(f"/api/maps/{mid}/undo").status_code == 200
    assert all(n["name"] != "撤销测试概念" for n in _graph(client, mid)["nodes"])
    assert client.post(f"/api/maps/{mid}/redo").status_code == 200
    assert any(n["name"] == "撤销测试概念" for n in _graph(client, mid)["nodes"])
    assert [v["id"] for v in _versions(client, mid)] == before_ids
