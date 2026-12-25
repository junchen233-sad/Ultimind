"""后端测试：多脑图 / 文件夹 / 可续传导入 / 抽取质量护栏 / 来源保护 / 合并 / 编辑与撤销。

全部在 mock 或本地 monkeypatch 下运行，不访问外网；每个用例独立临时数据库。
"""

from __future__ import annotations

import io
import json
import os
import sqlite3
import tempfile
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="ultimind-test-")
os.environ["ULTIMIND_MOCK"] = "1"
os.environ["ULTIMIND_DB"] = str(Path(_TMP) / "test.db")
os.environ["ULTIMIND_CHUNK_CHARS"] = "500"

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import extraction, llm  # noqa: E402
from app.db import init_db  # noqa: E402
from app.llm import parse_json_object  # noqa: E402
from app.main import app  # noqa: E402


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_file = tmp_path / "ultimind-test.db"
    monkeypatch.setenv("ULTIMIND_DB", str(db_file))
    monkeypatch.setenv("ULTIMIND_MOCK", "1")
    monkeypatch.setenv("ULTIMIND_CHUNK_CHARS", "500")
    init_db()
    with TestClient(app) as test_client:
        yield test_client


def _set_fake_chat(monkeypatch, handler, stages=False):
    """把所有 LLM 调用换成本地假实现：handler(system, user) -> dict / str。

    骨架规划 / 全局整合两次调用默认直接返回空结果（不影响原有逐段抽取用例）；
    stages=True 时才把它们也交给 handler（按「脑图骨架规划」「脑图整合审校」分派）。
    """
    def neutral(system):
        if "脑图骨架规划" in system:
            return json.dumps({"entry": "", "groups": [], "relations": []}, ensure_ascii=False)
        return json.dumps({
            "entry": "", "groups": [], "merges": [], "relations_add": [], "relations_remove": [],
        }, ensure_ascii=False)

    def fake_chat(messages, json_mode=False, temperature=0.2, model=None, **kwargs):
        system = "\n".join(m["content"] for m in messages if m["role"] == "system")
        user = "\n".join(m["content"] for m in messages if m["role"] == "user")
        if not stages and ("脑图骨架规划" in system or "脑图整合审校" in system):
            return neutral(system)
        result = handler(system, user)
        return result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
    monkeypatch.setattr(llm, "chat", fake_chat)


def _concept_detail(client, concept_id):
    resp = client.get(f"/api/concepts/{concept_id}")
    assert resp.status_code == 200, resp.text
    return resp.json()


def _related_names(client, graph, name):
    """概念详情里的「相关概念」名称集合（related 关系不画在画布上）。"""
    detail = _concept_detail(client, _node_by_name(graph, name)["id"])
    return {r["concept_name"] for r in detail["related"]}


def _extract_response(concepts, relations):
    return {"concepts": concepts, "relations": relations}


def _import_doc(client, map_id, title, text):
    if len(text.strip()) < 20:
        text = text + "，这里是补充的正文内容用于满足最短长度"
    resp = client.post("/api/imports/text", json={"title": title, "text": text, "map_id": map_id, "graph_type": "knowledge"})
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    imp = client.get(f"/api/imports/{payload['import_id']}").json()
    return payload, imp


def _confirm_import(client, imp):
    resp = client.post(
        f"/api/imports/{imp['id']}/confirm",
        json={"concepts": imp["concepts"], "relations": imp["relations"]},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def _graph(client, map_id):
    resp = client.get(f"/api/maps/{map_id}/graph")
    assert resp.status_code == 200, resp.text
    return resp.json()


def _names(graph):
    return {n["id"]: n["name"] for n in graph["nodes"]}


def _node_by_name(graph, name):
    for n in graph["nodes"]:
        if n["name"] == name:
            return n
    raise AssertionError(f"找不到概念：{name}")


def _edge(graph, source_name, target_name, type_=None):
    names = _names(graph)
    for e in graph["edges"]:
        if names[e["source"]] != source_name or names[e["target"]] != target_name:
            continue
        if type_ and e["type"] != type_:
            continue
        return e
    raise AssertionError(f"找不到关系：{source_name} -> {target_name} ({type_})")


# ---------------------------------------------------------------- 示例全流程

def test_sample_import_confirm_and_edit_flow(client):
    m = client.post("/api/maps", json={"title": "认知负荷"}).json()
    mid = m["id"]
    resp = client.post("/api/imports/sample", json={"map_id": mid})
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["already_exists"] is False
    imp = client.get(f"/api/imports/{payload['import_id']}").json()
    assert imp["status"] == "awaiting_review"
    assert imp["chunk_done"] == imp["chunk_total"] >= 1
    assert len(imp["concepts"]) == 14 and len(imp["relations"]) == 15

    stats = _confirm_import(client, imp)["stats"]
    assert stats["concepts_added"] == 14 and stats["relations_added"] == 15
    graph = _graph(client, mid)
    # related 关系不画在画布上：15 条关系里有 3 条 related → 画布上 12 条边
    assert sum(1 for n in graph["nodes"] if not n["auto_created"]) == 14 and len(graph["edges"]) == 12
    assert all(e["type"] != "related" for e in graph["edges"])
    assert all("curve" in e for e in graph["edges"])
    # 相关概念记入概念详情的 related 列表
    assert "图式构建" in _related_names(client, graph, "图式")
    assert "自动化" in _related_names(client, graph, "图式")
    assert "图式" in _related_names(client, graph, "图式构建")
    # 度数与画布边一致（不计 related）
    degree_sum = sum(n["degree"] for n in graph["nodes"])
    assert degree_sum == 2 * len(graph["edges"])

    # 重复确认 / 放弃已入库导入都会被拒绝
    again = client.post(f"/api/imports/{imp['id']}/confirm", json={"concepts": [], "relations": []})
    assert again.status_code == 409
    assert client.delete(f"/api/imports/{imp['id']}").status_code == 409

    # 同一示例再次导入到同一张图：直接复用文档，不重复处理
    again_sample = client.post("/api/imports/sample", json={"map_id": mid}).json()
    assert again_sample.get("already_exists") is True
    assert again_sample["map_id"] == mid

    map_detail = client.get(f"/api/maps/{mid}").json()
    assert len(map_detail["documents"]) == 1
    assert map_detail["documents"][0]["node_count"] == 14
    assert map_detail["history"]["can_undo"] is False


def test_import_can_target_new_map_and_review_discard(client):
    resp = client.post("/api/imports/sample", json={"new_map_title": "新建脑图"})
    assert resp.status_code == 200
    payload = resp.json()
    mid = payload["map_id"]
    tree = client.get("/api/tree").json()
    assert any(m["id"] == mid and m["title"] == "新建脑图" for m in tree["maps"])
    imp = client.get(f"/api/imports/{payload['import_id']}").json()
    assert imp["status"] == "awaiting_review"
    # 放弃：文档也不再有其他引用 → 文档与导入一起移除
    res = client.delete(f"/api/imports/{imp['id']}").json()
    assert res["document_deleted"] is True
    assert client.get("/api/documents").json()["documents"] == []
    # 没有实例可撤销（空图基线）
    assert client.post(f"/api/maps/{mid}/undo").status_code == 409


# ---------------------------------------------------------------- 抽取质量护栏

def test_extraction_filters_boilerplate_and_folds_variants(monkeypatch):
    data = _extract_response(
        [
            {"name": "必修一", "definition": "教材", "context": ""},
            {"name": "必修二", "definition": "教材", "context": ""},
            {"name": "高一化学", "definition": "课程", "context": ""},
            {"name": "大合集", "definition": "视频", "context": ""},
            {"name": "题型一", "definition": "题型", "context": ""},
            {"name": "物质的转化", "definition": "A 定义", "context": "A 语境"},
            {"name": "物质转化", "definition": "B 定义", "context": ""},
            {"name": "盐", "definition": "盐类", "context": ""},
        ],
        [
            {"source": "必修一", "target": "高一化学", "type": "part_of", "explanation": "meta"},
            {"source": "物质的转化", "target": "盐", "type": "related", "explanation": "r1"},
            {"source": "物质转化", "target": "盐", "type": "related", "explanation": "r2"},
        ],
    )
    result = extraction.sanitize_chunk(data, title="高一化学 必修一")
    names = [c["name"] for c in result["concepts"]]
    assert "必修一" not in names and "必修二" not in names and "高一化学" not in names
    assert "大合集" not in names and "题型一" not in names
    # 去虚词同名折叠：只保留一个概念，两条关系合并为一条
    folded = [n for n in names if "物质" in n and "转化" in n]
    assert len(folded) == 1
    assert len(result["relations"]) == 1
    assert result["relations"][0]["source"] == folded[0]
    assert any("元信息" in w for w in result["warnings"])


def test_extraction_warns_on_hub_and_bad_type():
    concepts = [{"name": f"概念{i}", "definition": "", "context": ""} for i in range(1, 11)]
    concepts.append({"name": "中心", "definition": "", "context": ""})
    relations = [{"source": "中心", "target": f"概念{i}", "type": "related", "explanation": ""} for i in range(1, 10)]
    relations.append({"source": "中心", "target": "概念10", "type": "weird", "explanation": ""})
    result = extraction.sanitize_chunk({"concepts": concepts, "relations": relations})
    assert all(r["type"] == "related" for r in result["relations"])
    assert any("星型辐射" in w for w in result["warnings"])
    assert any("未知关系类型" in w for w in result["warnings"])


def test_merge_chunk_payloads_dedupes_across_chunks():
    chunk1 = {"concepts": [{"name": "物质的转化", "definition": "定义一", "context": ""}, {"name": "盐", "definition": "", "context": ""}],
              "relations": [{"source": "物质的转化", "target": "盐", "type": "related", "explanation": ""}], "warnings": []}
    chunk2 = {"concepts": [{"name": "物质转化", "definition": "定义二", "context": ""}, {"name": "酸", "definition": "", "context": ""}],
              "relations": [{"source": "物质转化", "target": "酸", "type": "related", "explanation": ""}], "warnings": []}
    merged = extraction.merge_chunk_payloads([chunk1, chunk2])
    names = [c["name"] for c in merged["concepts"]]
    assert len([n for n in names if "物质" in n]) == 1
    assert {r["source"] for r in merged["relations"]} == {next(n for n in names if "物质" in n)}
    assert len(merged["relations"]) == 2


# ---------------------------------------------------------------- 断点续传 / 完整长文档

def test_resumable_import_checkpoints_and_processes_all_chunks(client, monkeypatch):
    # 6 个段落，每段约 300 字 → ULTIMIND_CHUNK_CHARS=500 下切成 6 段
    paragraphs = [f"第{i}段主题{i}：" + ("这是用于测试断点续传的内容。" * 20) for i in range(1, 7)]
    text = "\n\n".join(paragraphs)
    calls = {"extract": 0, "fail_once": True}

    def handler(system, user):
        if "概念知识图谱抽取" in system:
            calls["extract"] += 1
            idx = int(user.split("第 ")[1].split("/")[0])
            if idx == 3 and calls["fail_once"]:
                calls["fail_once"] = False
                raise llm.LLMError("模拟第 3 段网络超时")
            return _extract_response(
                [{"name": f"概念{idx}", "definition": f"第{idx}段的概念", "context": ""}],
                [{"source": f"概念{idx}", "target": "概念1", "type": "related", "explanation": ""}],
            )
        raise AssertionError("意外调用：" + system[:30])

    _set_fake_chat(monkeypatch, handler)
    mid = client.post("/api/maps", json={"title": "长文档"}).json()["id"]
    payload, imp = _import_doc(client, mid, "长文档", text)
    assert imp["status"] == "failed"
    assert imp["chunk_total"] == 6
    assert imp["chunk_done"] == 2  # 前两段检查点已完成
    assert "第 3/6 段" in imp["error"]
    assert imp["can_resume"] is True
    first_calls = calls["extract"]
    assert first_calls == 3  # 第 3 段失败也算一次调用

    # 续传：只补做未完成的第 3~6 段，不会重复调用前两段
    resumed = client.post(f"/api/imports/{imp['id']}/resume")
    assert resumed.status_code == 200
    imp2 = client.get(f"/api/imports/{imp['id']}").json()
    assert imp2["status"] == "awaiting_review"
    assert imp2["chunk_done"] == 6 and imp2["chunk_total"] == 6
    assert calls["extract"] == 3 + 4
    names = {c["name"] for c in imp2["concepts"]}
    assert names == {f"概念{i}" for i in range(1, 7)}  # 36 段也不会被截断；这里是 6 段全部处理

    stats = _confirm_import(client, imp2)["stats"]
    assert stats["concepts_added"] == 6


def test_retry_import_clears_checkpoints(client, monkeypatch):
    calls = {"n": 0}

    def handler(system, user):
        calls["n"] += 1
        idx = int(user.split("第 ")[1].split("/")[0])
        if calls["n"] == 2:
            raise llm.LLMError("首次失败")
        return _extract_response([{"name": f"概念{idx}", "definition": "", "context": ""}], [])

    _set_fake_chat(monkeypatch, handler)
    text = "\n\n".join([("段落内容" * 80) + f"标记{i}" for i in range(3)])
    mid = client.post("/api/maps", json={"title": "重试图"}).json()["id"]
    _, imp = _import_doc(client, mid, "重试", text)
    assert imp["status"] == "failed"
    assert imp["chunk_done"] == 1
    retried = client.post(f"/api/imports/{imp['id']}/retry")
    assert retried.status_code == 200
    imp2 = client.get(f"/api/imports/{imp['id']}").json()
    assert imp2["status"] == "awaiting_review"
    assert calls["n"] >= 4  # 第 1 段失败后重试从 0 开始：又跑了全部 3 段


# ---------------------------------------------------------------- 多脑图 & 同一文档多图

def test_document_in_multiple_maps_and_protected_removal(client, monkeypatch):
    responses = {}

    def handler(system, user):
        if "概念知识图谱抽取" in system:
            if "认知负荷" in user:
                return _extract_response(
                    [{"name": "认知负荷理论", "definition": "解释学习困难的理论", "context": ""},],
                    [],
                )
            if "资料一" in user:
                return _extract_response(
                    [
                        {"name": "甲", "definition": "甲概念", "context": ""},
                        {"name": "乙", "definition": "乙概念", "context": ""},
                        {"name": "丙", "definition": "丙概念", "context": ""},
                        {"name": "丁", "definition": "丁概念", "context": ""},
                    ],
                    [
                        {"source": "甲", "target": "乙", "type": "causal", "explanation": "甲乙"},
                        {"source": "乙", "target": "丙", "type": "related", "explanation": "乙丙"},
                        {"source": "丙", "target": "丁", "type": "related", "explanation": "丙丁"},
                    ],
                )
            if "资料二" in user:
                return _extract_response(
                    [
                        {"name": "乙", "definition": "乙概念补充", "context": ""},
                        {"name": "戊", "definition": "戊概念", "context": ""},
                    ],
                    [
                        {"source": "乙", "target": "戊", "type": "causal", "explanation": "乙戊"},
                        {"source": "乙", "target": "丙", "type": "related", "explanation": "乙丙重复"},
                    ],
                )
        raise AssertionError("未知请求")

    _set_fake_chat(monkeypatch, handler)
    mid = client.post("/api/maps", json={"title": "共用图"}).json()["id"]
    _, imp1 = _import_doc(client, mid, "资料一", "资料一的内容比较长一些用于抽取概念")
    _confirm_import(client, imp1)
    _, imp2 = _import_doc(client, mid, "资料二", "资料二的内容比较长一些用于抽取概念")
    _confirm_import(client, imp2)

    graph = _graph(client, mid)
    names = _names(graph)
    assert len(graph["nodes"]) == 5  # 乙被复用
    assert sum(1 for n in graph["nodes"] if n["id"] == _node_by_name(graph, "乙")["id"]) == 1

    # 用户编辑：把甲乙关系改成 related（保护），编辑丙的定义（保护）
    e_ab = _edge(graph, "甲", "乙", "causal")
    assert client.patch(f"/api/maps/{mid}/relations/{e_ab['id']}", json={"type": "related"}).status_code == 200
    c_bing = _node_by_name(graph, "丙")
    assert client.patch(f"/api/maps/{mid}/concepts/{c_bing['id']}", json={"definition": "用户改写的丙"}).status_code == 200

    preview = client.get(f"/api/maps/{mid}/documents/{imp1['document_id']}/removal-preview").json()
    actions = {c["name"]: c for c in preview["concepts"]}
    assert set(actions) == {"甲", "乙", "丙", "丁"}
    assert actions["甲"]["action"] == "keep"  # 被保留的关系（已编辑）引用
    assert any("仍被保留的关系引用" in r for r in actions["甲"]["reasons"])
    assert actions["乙"]["action"] == "keep"
    assert any("其他资料" in r for r in actions["乙"]["reasons"])
    assert actions["丙"]["action"] == "keep" and any("编辑" in r for r in actions["丙"]["reasons"])
    assert actions["丁"]["action"] == "delete" or actions["丁"]["action"] == "keep"
    # 丁若其唯一来源关系 丙-丁 被删且未被引用则应删除；这里丙-丁无保护 → 丁应可删
    assert actions["丁"]["action"] == "delete"
    rel_actions = {(r["source_name"], r["target_name"], r["type"]): r for r in preview["relations"]}
    assert rel_actions[("甲", "乙", "related")]["action"] == "keep"
    assert any("编辑" in r for r in rel_actions[("甲", "乙", "related")]["reasons"])
    assert rel_actions[("乙", "丙", "related")]["action"] == "keep"
    assert any("其他资料" in r for r in rel_actions[("乙", "丙", "related")]["reasons"])
    assert rel_actions[("丙", "丁", "related")]["action"] == "delete"

    # 未确认时拒绝执行
    bad = client.post(f"/api/maps/{mid}/documents/{imp1['document_id']}/remove")
    assert bad.status_code == 400

    res = client.post(f"/api/maps/{mid}/documents/{imp1['document_id']}/remove?confirm=true").json()
    assert res["concepts_delete"] == 1 and res["relations_delete"] == 1
    after = _graph(client, mid)
    assert "丁" not in _names(after).values()
    assert {"甲", "乙", "丙", "戊"}.issubset(set(_names(after).values()))
    # 资料一仍留在文档库，但已不在这张图里
    doc1 = client.get(f"/api/documents/{imp1['document_id']}").json()
    assert doc1["maps"] == []
    assert doc1["status"] == "pending"

    # 撤销恢复：丁、关系、来源、文档状态全部回来
    undo = client.post(f"/api/maps/{mid}/undo").json()
    assert undo["ok"] is True
    restored = _graph(client, mid)
    assert "丁" in _names(restored).values()
    assert client.get(f"/api/documents/{imp1['document_id']}").json()["status"] == "confirmed"

    # 同一文档导入第二张图
    mid2 = client.post("/api/maps", json={"title": "第二张图"}).json()["id"]
    resp = client.post("/api/imports/sample", json={"map_id": mid2})
    assert resp.status_code == 200
    # 使用示例文档验证同一文档可进多图（新库里的示例）
    payload = resp.json()
    if not payload.get("already_exists"):
        imp3 = client.get(f"/api/imports/{payload['import_id']}").json()
        _confirm_import(client, imp3)
        doc_id = payload["document_id"]
    else:
        doc_id = payload["document_id"]
    # 把这个示例文档再导入到另一张新图
    payload2 = client.post("/api/imports/sample", json={"new_map_title": "第三张图"}).json()
    if not payload2.get("already_exists"):
        imp4 = client.get(f"/api/imports/{payload2['import_id']}").json()
        _confirm_import(client, imp4)
    doc = client.get(f"/api/documents/{doc_id}").json()
    assert len(doc["maps"]) >= 2
    # 已关联脑图的文档禁止直接删除，并说明关联图
    blocked = client.delete(f"/api/documents/{doc_id}")
    assert blocked.status_code == 409 and "脑图" in blocked.json()["detail"]


def test_delete_document_only_when_unlinked(client, monkeypatch):
    _set_fake_chat(monkeypatch, lambda system, user: _extract_response(
        [{"name": "概念A", "definition": "", "context": ""}], []))
    mid = client.post("/api/maps", json={"title": "图"}).json()["id"]
    payload, imp = _import_doc(client, mid, "资料", "一段足够长的资料内容用于测试删除流程")
    # 待审阅导入放弃后，文档也被清理
    res = client.delete(f"/api/imports/{imp['id']}").json()
    assert res["document_deleted"] is True
    # 手动建一个未导入的文档：通过导入后保留文档再移除？直接验证：已关联图不能删，前面用例已覆盖
    assert client.get("/api/documents").json()["documents"] == []


# ---------------------------------------------------------------- 合并脑图

def _make_two_maps_for_merge(client, monkeypatch):
    def handler(system, user):
        if "概念知识图谱抽取" in system:
            if "图一资料" in user:
                return _extract_response(
                    [
                        {"name": "物质的转化", "definition": "酸碱盐之间的转化规律", "context": ""},
                        {"name": "酸碱盐性质", "definition": "酸、碱、盐的化学性质", "context": ""},
                    ],
                    [{"source": "酸碱盐性质", "target": "物质的转化", "type": "related", "explanation": "决定转化"}],
                )
            if "图二资料" in user:
                return _extract_response(
                    [
                        {"name": "物质转化", "definition": "物质转化规律", "context": ""},
                        {"name": "酸碱盐性质", "definition": "酸、碱、盐性质", "context": ""},
                        {"name": "盐", "definition": "盐类", "context": ""},
                    ],
                    [
                        {"source": "酸碱盐性质", "target": "物质转化", "type": "related", "explanation": "决定转化"},
                        {"source": "盐", "target": "酸碱盐性质", "type": "part_of", "explanation": "盐属于酸碱盐"},
                    ],
                )
        if "脑图合并助手" in system:
            return {"pairs": []}
        raise AssertionError("未知请求：" + system[:30])

    _set_fake_chat(monkeypatch, handler)
    m1 = client.post("/api/maps", json={"title": "图一"}).json()["id"]
    m2 = client.post("/api/maps", json={"title": "图二"}).json()["id"]
    _, imp1 = _import_doc(client, m1, "图一资料", "图一资料的正文内容足够长用于概念抽取测试")
    _confirm_import(client, imp1)
    _, imp2 = _import_doc(client, m2, "图二资料", "图二资料的正文内容足够长用于概念抽取测试")
    _confirm_import(client, imp2)
    return m1, m2


def test_merge_preview_apply_and_undo(client, monkeypatch):
    m1, m2 = _make_two_maps_for_merge(client, monkeypatch)
    preview = client.post(f"/api/maps/{m1}/merge-preview", json={"source_ids": [m2], "use_ai": True}).json()
    kinds = {(c["a"]["name"], c["b"]["name"]): c["kind"] for c in preview["candidates"]}
    assert kinds[("物质转化", "物质的转化")] == "near_name"
    assert kinds[("酸碱盐性质", "酸碱盐性质")] == "same_name"
    # 候选默认不自动合并：不勾选时全部新增
    keys = [c["key"] for c in preview["candidates"]]
    applied = client.post(f"/api/maps/{m1}/merge", json={"preview_id": preview["preview_id"], "selected_keys": keys}).json()
    assert applied["stats"]["concepts_added"] == 1  # 盐
    assert applied["stats"]["concepts_merged_into_existing"] == 2
    g = _graph(client, m1)
    names = sorted(_names(g).values())
    assert names == ["物质的转化", "盐", "酸碱盐性质"]
    # 画布边：盐->酸碱盐性质 1 条（related 的 酸碱盐性质->物质转化 去重后不画线，只进相关概念）
    assert len(g["edges"]) == 1 and g["edges"][0]["type"] == "part_of"
    acid_detail = _concept_detail(client, _node_by_name(g, "酸碱盐性质")["id"])
    assert "物质的转化" in {r["concept_name"] for r in acid_detail["related"]}
    # 合并后文档关联包含两篇资料
    docs = client.get(f"/api/maps/{m1}").json()["documents"]
    assert len(docs) == 2

    undo = client.post(f"/api/maps/{m1}/undo").json()
    assert undo["ok"] is True
    g_after = _graph(client, m1)
    assert sorted(_names(g_after).values()) == ["物质的转化", "酸碱盐性质"]
    assert len(client.get(f"/api/maps/{m1}").json()["documents"]) == 1
    redo = client.post(f"/api/maps/{m1}/redo").json()
    assert redo["ok"] is True
    assert len(_graph(client, m1)["nodes"]) == 3


def test_merge_preview_ai_suggestions_and_validation(client, monkeypatch):
    m1, m2 = _make_two_maps_for_merge(client, monkeypatch)
    salt_id = _raw_id(client, m2, "盐")
    acid_id = _raw_id(client, m1, "酸碱盐性质")

    def ai_handler(system, user):
        if "脑图合并助手" in system:
            # 构造一个合法 AI 建议 + 一个引用不存在概念的非法项
            return {"pairs": [
                {"a": f"M{m2}:C{salt_id}", "b": f"M{m1}:C{acid_id}",
                 "confidence": 0.4, "reason": "可能相关"},
                {"a": "M999:C1", "b": "M0:C1", "confidence": 0.9, "reason": "无效"},
            ]}
        if "概念知识图谱抽取" in system:
            raise AssertionError("不应抽取")
        raise AssertionError("未知")

    _set_fake_chat(monkeypatch, ai_handler)
    preview = client.post(f"/api/maps/{m1}/merge-preview", json={"source_ids": [m2], "use_ai": True}).json()
    ai = [c for c in preview["candidates"] if c["kind"] == "ai"]
    assert len(ai) == 1 and ai[0]["confidence"] == 0.4
    assert "AI 语义建议" in ai[0]["reason"]
    # 选择该 AI 建议：把盐并进酸碱盐性质
    res = client.post(
        f"/api/maps/{m1}/merge",
        json={"preview_id": preview["preview_id"], "selected_keys": [ai[0]["key"]]},
    )
    assert res.status_code == 200, res.text
    assert res.json()["stats"]["concepts_merged_into_existing"] == 1


def _raw_id(client, map_id, name):
    g = _graph(client, map_id)
    return _node_by_name(g, name)["id"]


# ---------------------------------------------------------------- 编辑、分组、引用、撤销

def _make_simple_map(client, monkeypatch):
    def handler(system, user):
        if "概念知识图谱抽取" in system:
            return _extract_response(
                [
                    {"name": "A", "definition": "a", "context": ""},
                    {"name": "B", "definition": "b", "context": ""},
                    {"name": "C", "definition": "c", "context": ""},
                ],
                [{"source": "A", "target": "B", "type": "causal", "explanation": "ab"}],
            )
        if "请展开这条关系的思维链" in user:
            return {"gist": "g", "steps": [{"title": "t", "body": "b"}], "caveat": ""}
        if "请解释从前提一步步推导出" in user:
            return {"conclusion": "c", "steps": [{"title": "t", "body": "b"}], "takeaway": "k"}
        raise AssertionError("未知请求")

    _set_fake_chat(monkeypatch, handler)
    mid = client.post("/api/maps", json={"title": "简单图"}).json()["id"]
    _, imp = _import_doc(client, mid, "简单资料", "简单资料的正文内容足够长用于抽取测试")
    _confirm_import(client, imp)
    return mid


def test_edit_rename_create_relation_and_undo_redo(client, monkeypatch):
    mid = _make_simple_map(client, monkeypatch)
    g = _graph(client, mid)
    a = _node_by_name(g, "A")
    # 重命名
    renamed = client.patch(f"/api/maps/{mid}/concepts/{a['id']}", json={"name": "A2"}).json()
    assert renamed["name"] == "A2" and renamed["user_edited"] == 1
    assert "A2" in _names(_graph(client, mid)).values()
    undo = client.post(f"/api/maps/{mid}/undo").json()
    assert undo["undone"].startswith("重命名概念")
    assert "A" in _names(_graph(client, mid)).values()
    redo = client.post(f"/api/maps/{mid}/redo").json()
    assert "A2" in _names(_graph(client, mid)).values()

    # 同名副本（Ctrl+Shift+C）：允许同名、无关系、钉住坐标
    dup = client.post(f"/api/maps/{mid}/concepts", json={"name": "A2", "x": 120, "y": -80}).json()
    assert dup["pinned"] is True
    g2 = _graph(client, mid)
    assert sum(1 for n in g2["nodes"] if n["name"] == "A2") == 2

    # 新建关系 + 重复冲突 + 改类型 + 删除预览 + 撤销
    b = _node_by_name(g2, "B")
    c = _node_by_name(g2, "C")
    rel = client.post(f"/api/maps/{mid}/relations", json={
        "source_id": b["id"], "target_id": c["id"], "type": "related", "explanation": "手动连"
    }).json()
    assert rel["id"]
    conflict = client.post(f"/api/maps/{mid}/relations", json={
        "source_id": b["id"], "target_id": c["id"], "type": "related", "explanation": ""
    })
    assert conflict.status_code == 409

    # 给因果边生成缓存，再做一次普通编辑（让快照包含缓存），然后改类型 → 缓存失效
    ab = _edge(_graph(client, mid), "A2", "B", "causal")
    assert client.post(f"/api/relations/{ab['id']}/causal-analysis").status_code == 200
    assert client.get(f"/api/relations/{ab['id']}").json()["has_causal_analysis"] is True
    baseline_ctx = client.patch(f"/api/maps/{mid}/concepts/{_node_by_name(g2, 'C')['id']}", json={"context": "改语境"})
    assert baseline_ctx.status_code == 200
    changed = client.patch(f"/api/maps/{mid}/relations/{ab['id']}", json={"type": "related", "explanation": "改了"}).json()
    assert changed["type"] == "related" and changed["has_causal_analysis"] is False
    # 改类型后可撤销，缓存应恢复（快照包含讲解缓存）
    client.post(f"/api/maps/{mid}/undo")
    assert client.get(f"/api/relations/{ab['id']}").json()["type"] == "causal"
    assert client.get(f"/api/relations/{ab['id']}").json()["has_causal_analysis"] is True
    assert len(_graph(client, mid)["nodes"]) == 4

    # 删除关系：先预览再确认
    prev = client.get(f"/api/maps/{mid}/relations/{rel['id']}/delete-preview").json()
    assert "将删除" in prev["message"]
    del_rel = client.delete(f"/api/maps/{mid}/relations/{rel['id']}")
    assert del_rel.status_code == 400  # 没确认
    assert client.delete(f"/api/maps/{mid}/relations/{rel['id']}?confirm=true").status_code == 200
    client.post(f"/api/maps/{mid}/undo")
    assert client.get(f"/api/relations/{rel['id']}").json()["type"] == "related"
    g_after_undo = _graph(client, mid)
    assert "C" in _related_names(client, g_after_undo, "B")


def test_delete_concept_cascades_refs_and_undo(client, monkeypatch):
    mid = _make_simple_map(client, monkeypatch)
    g = _graph(client, mid)
    a = _node_by_name(g, "A")
    b = _node_by_name(g, "B")
    c = _node_by_name(g, "C")
    # 创建 C->A 的关系与 A->C 的相关关系（related 不画线）
    client.post(f"/api/maps/{mid}/relations", json={
        "source_id": c["id"], "target_id": a["id"], "type": "related", "explanation": ""})
    client.post(f"/api/maps/{mid}/relations", json={
        "source_id": a["id"], "target_id": c["id"], "type": "related", "explanation": ""})
    preview = client.get(f"/api/maps/{mid}/concepts/{a['id']}/delete-preview").json()
    assert preview["relation_count"] == 3  # A-B、C-A、A-C
    assert preview["ref_count"] == 0
    # 未确认拒绝
    assert client.delete(f"/api/maps/{mid}/concepts/{a['id']}").status_code == 400
    res = client.delete(f"/api/maps/{mid}/concepts/{a['id']}?confirm=true").json()
    assert res["relations_deleted"] == 3 and res["refs_deleted"] == 0
    g2 = _graph(client, mid)
    assert "A" not in _names(g2).values()
    assert g2["refs"] == [] and len(g2["edges"]) == 0
    # 撤销全部恢复：A-B 因果边重新画出，两条 related 回到 A 的相关概念里
    client.post(f"/api/maps/{mid}/undo")
    g3 = _graph(client, mid)
    assert "A" in _names(g3).values()
    assert len(g3["edges"]) == 1 and g3["edges"][0]["type"] == "causal"
    assert _related_names(client, g3, "A") == {"C"}


def test_groups_materialize_rename_delete_and_undo(client, monkeypatch):
    mid = _make_simple_map(client, monkeypatch)
    g = _graph(client, mid)
    a = _node_by_name(g, "A")
    b = _node_by_name(g, "B")
    c = _node_by_name(g, "C")
    # 进入编辑模式时固化自动分组
    mat = client.post(f"/api/maps/{mid}/groups/materialize", json={"groups": [
        {"name": "AB 组", "hub_id": a["id"], "node_ids": [a["id"], b["id"]]},
        {"name": "C 组", "node_ids": [c["id"]]},
    ]}).json()
    assert mat == {"created": 2, "assigned": 3}
    g = _graph(client, mid)
    assert len(g["groups"]) == 2
    assert _node_by_name(g, "A")["group_id"] is not None

    # 移动概念到另一分组 / 取消分组
    cgroup = next(grp for grp in g["groups"] if grp["name"] == "C 组")
    moved = client.patch(f"/api/maps/{mid}/concepts/{b['id']}", json={"group_id": cgroup["id"]}).json()
    assert moved["group_id"] == cgroup["id"]
    cleared = client.patch(f"/api/maps/{mid}/concepts/{b['id']}", json={"group_id": None}).json()
    assert cleared["group_id"] is None

    # 重命名分组
    renamed = client.patch(f"/api/maps/{mid}/groups/{cgroup['id']}", json={"name": "C 独立组"}).json()
    assert renamed["name"] == "C 独立组"

    # 删除分组：预览 + 确认 + 撤销
    prev = client.get(f"/api/maps/{mid}/groups/{cgroup['id']}/delete-preview").json()
    assert prev["member_count"] == 1 and "不会被删除" in prev["message"]
    assert client.delete(f"/api/maps/{mid}/groups/{cgroup['id']}").status_code == 400
    res = client.delete(f"/api/maps/{mid}/groups/{cgroup['id']}?confirm=true").json()
    assert res["released"] == 1
    assert all(grp["id"] != cgroup["id"] for grp in _graph(client, mid)["groups"])
    assert _node_by_name(_graph(client, mid), "C")["group_id"] is None
    client.post(f"/api/maps/{mid}/undo")
    g_undo = _graph(client, mid)
    assert any(grp["id"] == cgroup["id"] for grp in g_undo["groups"])
    assert _node_by_name(g_undo, "C")["group_id"] == cgroup["id"]


def test_folders_tree_map_soft_delete_restore(client):
    f1 = client.post("/api/folders", json={"name": "化学"}).json()
    f2 = client.post("/api/folders", json={"name": "必修一", "parent_id": f1["id"]}).json()
    m = client.post("/api/maps", json={"title": "物质的转化", "folder_id": f2["id"]}).json()
    tree = client.get("/api/tree").json()
    assert {f["id"] for f in tree["folders"]} == {f1["id"], f2["id"]}
    assert next(x for x in tree["maps"] if x["id"] == m["id"])["folder_id"] == f2["id"]

    # 文件夹有内容时删除需要确认
    assert client.delete(f"/api/folders/{f1['id']}").status_code == 409
    res = client.delete(f"/api/folders/{f1['id']}?confirm=true").json()
    assert res["moved_folders"] == 1
    tree2 = client.get("/api/tree").json()
    assert next(f for f in tree2["folders"] if f["id"] == f2["id"])["parent_id"] is None
    assert next(x for x in tree2["maps"] if x["id"] == m["id"])["folder_id"] == f2["id"]

    # 脑图软删除需要确认，可在删除后恢复
    assert client.delete(f"/api/maps/{m['id']}").status_code == 409
    deleted = client.delete(f"/api/maps/{m['id']}?confirm=true").json()
    assert deleted["restorable"] is True
    assert client.get(f"/api/maps/{m['id']}").status_code == 404
    assert all(x["id"] != m["id"] for x in client.get("/api/tree").json()["maps"])
    restored = client.post(f"/api/maps/{m['id']}/restore").json()
    assert restored["id"] == m["id"]
    assert any(x["id"] == m["id"] for x in client.get("/api/tree").json()["maps"])

    # 批量导入内置示例（模拟旧示例接口）：已入库复用
    got = client.post("/api/imports/sample", json={"new_map_title": "尝试示例"}).json()
    assert got["already_exists"] is False
    imp = client.get(f"/api/imports/{got['import_id']}").json()
    assert imp["status"] == "awaiting_review"


# ---------------------------------------------------------------- v1 → v2 迁移

def test_v1_database_migration(tmp_path, monkeypatch):
    db_file = tmp_path / "old.db"
    monkeypatch.setenv("ULTIMIND_DB", str(db_file))
    monkeypatch.setenv("ULTIMIND_MOCK", "1")
    conn = sqlite3.connect(db_file)
    conn.executescript("""
    CREATE TABLE documents (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, filename TEXT NOT NULL DEFAULT '',
      raw_text TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending', created_at TEXT NOT NULL);
    CREATE TABLE proposals (document_id INTEGER PRIMARY KEY, payload_json TEXT NOT NULL DEFAULT '{}',
      status TEXT NOT NULL DEFAULT 'pending', error TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
    CREATE TABLE concepts (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, norm_key TEXT NOT NULL UNIQUE,
      definition TEXT NOT NULL DEFAULT '', context TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
    CREATE TABLE document_concepts (document_id INTEGER NOT NULL, concept_id INTEGER NOT NULL, PRIMARY KEY (document_id, concept_id));
    CREATE TABLE relations (id INTEGER PRIMARY KEY AUTOINCREMENT, source_id INTEGER NOT NULL, target_id INTEGER NOT NULL,
      type TEXT NOT NULL, explanation TEXT NOT NULL DEFAULT '', document_id INTEGER, created_at TEXT NOT NULL);
    CREATE TABLE thought_chains (relation_id INTEGER PRIMARY KEY, content TEXT NOT NULL, model TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL);
    CREATE TABLE causal_analyses (relation_id INTEGER PRIMARY KEY, content TEXT NOT NULL, highlighted_json TEXT NOT NULL DEFAULT '{}',
      model TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL);
    """)
    now = "2026-01-01T00:00:00+08:00"
    conn.execute("INSERT INTO documents VALUES (1,'化学','a.md','化学资料内容', 'confirmed', ?)", (now,))
    conn.execute("INSERT INTO documents VALUES (2,'数学','b.md','数学资料内容', 'confirmed', ?)", (now,))
    conn.execute("INSERT INTO documents VALUES (3,'草稿','c.md','草稿内容', 'pending', ?)", (now,))
    conn.execute("INSERT INTO proposals VALUES (3,'{\"concepts\":[{\"name\":\"草稿概念\",\"definition\":\"\"}],\"relations\":[],\"warnings\":[]}','pending',NULL,?,?)", (now, now))
    conn.execute("INSERT INTO concepts VALUES (1,'酸','酸','定义酸','', ?, ?)", (now, now))
    conn.execute("INSERT INTO concepts VALUES (2,'碱','碱','定义碱','', ?, ?)", (now, now))
    conn.execute("INSERT INTO concepts VALUES (3,'函数','函数','定义函数','', ?, ?)", (now, now))
    conn.execute("INSERT INTO document_concepts VALUES (1,1)")
    conn.execute("INSERT INTO document_concepts VALUES (1,2)")
    conn.execute("INSERT INTO document_concepts VALUES (2,3)")
    conn.execute("INSERT INTO relations VALUES (1,1,2,'related','酸碱关系',1,?)", (now,))
    conn.execute("INSERT INTO thought_chains VALUES (1,'{\"gist\":\"g\",\"steps\":[{\"title\":\"t\",\"body\":\"b\"}],\"caveat\":\"\"}','m1',?)", (now,))
    conn.commit()
    conn.close()

    init_db()
    from app.db import get_db
    with get_db() as c:
        maps = [dict(r) for r in c.execute("SELECT id, title FROM maps ORDER BY id")]
        assert [m["title"] for m in maps] == ["化学", "数学", "待整理资料"]
        g1 = c.execute("SELECT COUNT(*) FROM concepts WHERE map_id = ?", (maps[0]["id"],)).fetchone()[0]
        g2 = c.execute("SELECT COUNT(*) FROM concepts WHERE map_id = ?", (maps[1]["id"],)).fetchone()[0]
        assert (g1, g2) == (2, 1)
        assert c.execute("SELECT COUNT(*) FROM relations WHERE map_id = ?", (maps[0]["id"],)).fetchone()[0] == 1
        chain = c.execute("SELECT * FROM thought_chains WHERE relation_id = 1").fetchone()
        assert chain is not None and chain["model"] == "m1"
        imp = c.execute("SELECT * FROM imports").fetchone()
        assert imp["status"] == "awaiting_review" and imp["map_id"] == maps[2]["id"]
        # 历史基线快照存在
        assert c.execute("SELECT COUNT(*) FROM map_revisions WHERE map_id = ?", (maps[0]["id"],)).fetchone()[0] == 1
        # 文档 3 仍是 pending
        assert c.execute("SELECT status FROM documents WHERE id = 3").fetchone()[0] == "pending"


# ---------------------------------------------------------------- 工具函数 / LLM 兼容

def test_llm_openai_compatible_http(monkeypatch):
    """用本地假服务验证真实（非 mock）调用路径：鉴权头、JSON 模式、400 降级重试、错误处理。"""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    calls = []
    state = {"reject_json_mode": False, "status": 200}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length))
            calls.append({"path": self.path, "auth": self.headers.get("Authorization"), "body": body})
            if state["status"] != 200:
                self.send_response(state["status"])
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"error":{"message":"bad key"}}')
                return
            if state["reject_json_mode"] and "response_format" in body:
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"error":{"message":"response_format unsupported"}}')
                return
            payload = {"choices": [{"message": {"role": "assistant", "content": '{"ok": true, "echo": "hi"}'}}]}
            data = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setenv("ULTIMIND_MOCK", "0")
        monkeypatch.setenv("ULTIMIND_API_KEY", "test-key")
        monkeypatch.setenv("ULTIMIND_BASE_URL", f"http://127.0.0.1:{server.server_port}")
        monkeypatch.setenv("ULTIMIND_MODEL", "test-model")

        text = llm.chat([{"role": "user", "content": "hi"}], json_mode=True)
        assert llm.parse_json_object(text) == {"ok": True, "echo": "hi"}
        first = calls[-1]
        assert first["path"] == "/chat/completions"
        assert first["auth"] == "Bearer test-key"
        assert first["body"]["model"] == "test-model"
        assert first["body"]["response_format"] == {"type": "json_object"}

        state["reject_json_mode"] = True
        before = len(calls)
        text = llm.chat([{"role": "user", "content": "hi again"}], json_mode=True)
        assert llm.parse_json_object(text)["ok"] is True
        assert len(calls) - before == 2
        assert "response_format" in calls[-2]["body"] and "response_format" not in calls[-1]["body"]

        state["reject_json_mode"] = False
        state["status"] = 401
        with pytest.raises(llm.LLMError) as excinfo:
            llm.chat([{"role": "user", "content": "hi"}])
        assert "401" in str(excinfo.value)
    finally:
        server.shutdown()
        server.server_close()
        monkeypatch.setenv("ULTIMIND_MOCK", "1")


def test_llm_reasoning_off_fallback_and_usage_collection(client, monkeypatch):
    """思考开关：默认传 reasoning_effort=none 关闭思考；auto 不传；服务商 400 时自动去掉重试；用量收集（含缓存命中/思考 token/费用）。"""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    calls = []
    state = {"reject_reasoning": False}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length))
            calls.append(body)
            if state["reject_reasoning"] and "reasoning_effort" in body:
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"error":{"message":"reasoning_effort unsupported"}}')
                return
            payload = {
                "choices": [{"message": {"role": "assistant", "content": '{"ok": true}'}}],
                "usage": {
                    "prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150, "cost": 0.0012,
                    "prompt_tokens_details": {"cached_tokens": 60},
                    "completion_tokens_details": {"reasoning_tokens": 0},
                },
            }
            data = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setenv("ULTIMIND_MOCK", "0")
        monkeypatch.setenv("ULTIMIND_API_KEY", "test-key")
        monkeypatch.setenv("ULTIMIND_BASE_URL", f"http://127.0.0.1:{server.server_port}")
        monkeypatch.setenv("ULTIMIND_MODEL", "test-model")
        monkeypatch.delenv("ULTIMIND_REASONING", raising=False)

        # 默认 off：关闭思考 + 收集用量
        acc = llm.start_usage()
        text = llm.chat([{"role": "user", "content": "hi"}])
        used = llm.stop_usage()
        assert llm.parse_json_object(text)["ok"] is True
        assert calls[-1].get("reasoning_effort") == "none"
        assert used == {"calls": 1, "prompt_tokens": 100, "completion_tokens": 50, "reasoning_tokens": 0, "cached_tokens": 60, "cost": 0.0012, "reasoning_applied": True}
        assert acc is used

        # auto：不传思考参数
        monkeypatch.setenv("ULTIMIND_REASONING", "auto")
        llm.chat([{"role": "user", "content": "hi"}])
        assert "reasoning_effort" not in calls[-1]

        # low：显式低强度
        monkeypatch.setenv("ULTIMIND_REASONING", "low")
        llm.chat([{"role": "user", "content": "hi"}])
        assert calls[-1].get("reasoning_effort") == "low"

        # 服务商不支持 reasoning_effort：400 后去掉字段重试成功
        monkeypatch.setenv("ULTIMIND_REASONING", "off")
        state["reject_reasoning"] = True
        before = len(calls)
        text = llm.chat([{"role": "user", "content": "hi"}])
        assert llm.parse_json_object(text)["ok"] is True
        assert len(calls) - before == 2
        assert "reasoning_effort" in calls[-2] and "reasoning_effort" not in calls[-1]

        # 用量累计到 imports.meta_json.usage（续传/重试会继续累加）
        from app import import_service
        from app.db import get_db
        with get_db() as conn:
            doc_id = int(conn.execute(
                "INSERT INTO documents(title, filename, raw_text, status, created_at) VALUES ('用量资料', '', '正文', 'pending', '2026-01-01')"
            ).lastrowid)
            mid = int(conn.execute(
                "INSERT INTO maps(title, created_at, updated_at) VALUES ('用量图', '2026-01-01', '2026-01-01')"
            ).lastrowid)
            imp_id = int(conn.execute(
                "INSERT INTO imports(map_id, document_id, status, stage, chunk_done, chunk_total, payload_json, meta_json, created_at, updated_at) "
                "VALUES (?, ?, 'awaiting_review', 'awaiting_review', 1, 1, '{}', '{}', '2026-01-01', '2026-01-01')",
                (mid, doc_id),
            ).lastrowid)
        import_service._save_usage(imp_id, {"calls": 2, "prompt_tokens": 200, "completion_tokens": 100, "reasoning_tokens": 0, "cached_tokens": 120, "cost": 0.0024})
        import_service._save_usage(imp_id, {"calls": 1, "prompt_tokens": 100, "completion_tokens": 50, "reasoning_tokens": 10, "cached_tokens": 0, "cost": 0.001})
        with get_db() as conn:
            meta = json.loads(conn.execute("SELECT meta_json FROM imports WHERE id = ?", (imp_id,)).fetchone()["meta_json"])
        assert meta["usage"] == {"calls": 3, "prompt_tokens": 300, "completion_tokens": 150, "reasoning_tokens": 10, "cached_tokens": 120, "cost": 0.0034, "reasoning_applied": True}
    finally:
        server.shutdown()
        server.server_close()
        monkeypatch.setenv("ULTIMIND_MOCK", "1")
        monkeypatch.delenv("ULTIMIND_REASONING", raising=False)


def test_helpers():
    from app.extraction import chunk_text, fold_key, is_boilerplate, norm_key
    assert norm_key("  工作 记忆 AbC ") == "工作记忆abc"
    assert fold_key("物质的转化") == fold_key("物质转化") == "物质转化"
    assert is_boilerplate("必修一") and is_boilerplate("高一化学") and is_boilerplate("大合集")
    assert not is_boilerplate("物质的转化") and not is_boilerplate("三角函数")

    long_text = "\n\n".join(f"第{i}段：" + "内容" * 400 for i in range(5))
    chunks = chunk_text(long_text, 1000)
    assert len(chunks) == 5 and all(len(c) <= 1000 for c in chunks)
    # 小标题不再强制断块：短文档即使有多个 # 标题也合成一块
    heading_text = "# 标题一\n\n内容一\n\n# 标题二\n\n内容二"
    assert chunk_text(heading_text, 1000) == ["# 标题一\n\n内容一\n\n# 标题二\n\n内容二"]
    # 真实笔记式密集小标题（大量 100 字左右小节）不会碎成几十段
    dense = "\n\n".join(f"### 小节{i}\n\n" + "知识点说明" * 20 for i in range(30))
    dense_chunks = chunk_text(dense, 3500)
    assert len(dense_chunks) <= 4 and all(len(c) <= 3500 for c in dense_chunks), [len(c) for c in dense_chunks]
    assert "".join(c.replace("\n", "") for c in dense_chunks).count("知识点说明") == 30 * 20
    assert parse_json_object('```json\n{"a": 1}\n```') == {"a": 1}
    assert parse_json_object('好的，结果如下：{"a": {"b": 2}} 希望有帮助') == {"a": {"b": 2}}
    with pytest.raises(ValueError):
        parse_json_object("没有 JSON")


def test_add_document_import_to_another_map(client, monkeypatch):
    _set_fake_chat(monkeypatch, lambda system, user: _extract_response(
        [{"name": "概念A", "definition": "a", "context": ""}, {"name": "概念B", "definition": "b", "context": ""}],
        [{"source": "概念A", "target": "概念B", "type": "related", "explanation": "ab"}],
    ))
    m1 = client.post("/api/maps", json={"title": "图一"}).json()["id"]
    m2 = client.post("/api/maps", json={"title": "图二"}).json()["id"]
    payload, imp = _import_doc(client, m1, "资料甲", "资料甲的正文内容足够长用于测试同一文档导入多张脑图")
    _confirm_import(client, imp)
    doc_id = payload["document_id"]

    # 同一文档再导入另一张已有脑图 → 审阅 → 入库
    r = client.post(f"/api/documents/{doc_id}/imports", json={"map_id": m2, "graph_type": "knowledge"})
    assert r.status_code == 200, r.text
    imp2 = client.get(f"/api/imports/{r.json()['import_id']}").json()
    assert imp2["status"] == "awaiting_review" and imp2["map_id"] == m2
    _confirm_import(client, imp2)
    detail = client.get(f"/api/documents/{doc_id}").json()
    assert {m["id"] for m in detail["maps"]} == {m1, m2}
    assert {i["status"] for i in detail["imports"]} == {"committed"}
    assert len(client.get(f"/api/maps/{m2}").json()["documents"]) == 1

    # 已入库到同一张图 → 409
    assert client.post(f"/api/documents/{doc_id}/imports", json={"map_id": m2}).status_code == 409

    # 再导入到新建脑图（放进文件夹）
    folder = client.post("/api/folders", json={"name": "化学"}).json()
    r3 = client.post(f"/api/documents/{doc_id}/imports", json={"new_map_title": "图三", "folder_id": folder["id"], "graph_type": "knowledge"})
    assert r3.status_code == 200, r3.text
    imp3 = client.get(f"/api/imports/{r3.json()['import_id']}").json()
    m3 = next(m for m in client.get("/api/tree").json()["maps"] if m["id"] == imp3["map_id"])
    assert m3["title"] == "图三" and m3["folder_id"] == folder["id"]

    # 放弃未入库导入：文档仍保留原有两张图的关联
    assert client.delete(f"/api/imports/{imp3['id']}").json()["document_deleted"] is False
    assert {m["id"] for m in client.get(f"/api/documents/{doc_id}").json()["maps"]} == {m1, m2}

    # 参数校验
    assert client.post("/api/documents/9999/imports", json={"map_id": m1}).status_code == 404
    assert client.post(f"/api/documents/{doc_id}/imports", json={}).status_code == 400


# ---------------------------------------------------------------- 整图重新生成（kind=regenerate）

def test_regenerate_replaces_map_and_undo(client):
    """示例文档：导入入库 → 重新生成（mock 同步跑完）→ 审阅 → 整图替换 → 撤销 / 重做。"""
    mid = client.post("/api/maps", json={"title": "重新生成图"}).json()["id"]
    payload = client.post("/api/imports/sample", json={"map_id": mid}).json()
    _confirm_import(client, client.get(f"/api/imports/{payload['import_id']}").json())
    old_ids = {n["id"] for n in _graph(client, mid)["nodes"]}
    assert len(old_ids) == 18

    # 没有来源资料的图不能重新生成；不存在的图 404
    empty_map = client.post("/api/maps", json={"title": "空图"}).json()["id"]
    assert client.post(f"/api/maps/{empty_map}/regenerate").status_code == 400
    assert client.post("/api/maps/99999/regenerate").status_code == 404

    r = client.post(f"/api/maps/{mid}/regenerate")
    assert r.status_code == 200, r.text
    info = r.json()
    assert info["kind"] == "regenerate" and info["document_count"] == 1
    bundle = client.get(f"/api/imports/{info['import_id']}").json()
    assert bundle["kind"] == "regenerate" and bundle["title"] == "重新生成整张脑图"
    assert bundle["status"] == "awaiting_review"
    assert bundle["chunk_done"] == bundle["chunk_total"] >= 1
    assert bundle["document_ids"] == info["document_ids"]
    assert len(bundle["concepts"]) == 14 and len(bundle["relations"]) == 15

    # 待审阅期间：重复重新生成 409；旧图保持不变
    assert client.post(f"/api/maps/{mid}/regenerate").status_code == 409
    assert {n["id"] for n in _graph(client, mid)["nodes"]} == old_ids

    # 审阅时取消一个概念（及其关系）再替换
    drop = "认知超载"
    concepts = [c for c in bundle["concepts"] if c["name"] != drop]
    relations = [x for x in bundle["relations"] if x["source"] != drop and x["target"] != drop]
    res = client.post(
        f"/api/imports/{info['import_id']}/confirm",
        json={"concepts": concepts, "relations": relations},
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["replaced"] is True and body["kind"] == "regenerate"
    stats = body["stats"]
    assert stats["concepts_added"] == 13 and stats["relations_added"] == len(relations)
    assert stats["concepts_removed"] == 18 and stats["relations_removed"] == 15

    new_graph = _graph(client, mid)
    drawn_relations = [r for r in relations if r["type"] != "related"]
    assert sum(1 for n in new_graph["nodes"] if not n["auto_created"]) == 13 and len(new_graph["edges"]) == len(drawn_relations)
    assert all(e["type"] != "related" for e in new_graph["edges"])
    assert drop not in _names(new_graph).values()
    new_ids = {n["id"] for n in new_graph["nodes"]}
    assert new_ids.isdisjoint(old_ids)  # 整图替换：概念是新写入的

    # 简介页：资料贡献按新图重算；导入记录里有重新生成任务；文档库只把普通导入算在资料名下
    detail = client.get(f"/api/maps/{mid}").json()
    assert detail["documents"][0]["node_count"] == 13
    assert any(i["kind"] == "regenerate" and i["status"] == "committed" for i in detail["imports"])
    doc_list = client.get("/api/documents").json()["documents"]
    assert len(doc_list[0]["imports"]) == 1

    # 已替换入库的任务不能再放弃
    assert client.delete(f"/api/imports/{info['import_id']}").status_code == 409

    # 撤销 → 旧图（旧 id、14 概念 / 12 条画布边）恢复；重做 → 新图
    undo = client.post(f"/api/maps/{mid}/undo").json()
    assert "重新生成" in undo["undone"]
    restored = _graph(client, mid)
    assert {n["id"] for n in restored["nodes"]} == old_ids
    assert sum(1 for n in restored["nodes"] if not n["auto_created"]) == 14 and len(restored["edges"]) == 12
    assert "图式构建" in _related_names(client, restored, "图式")
    client.post(f"/api/maps/{mid}/redo")
    assert {n["id"] for n in _graph(client, mid)["nodes"]} == new_ids


def test_regenerate_multi_doc_provenance_and_discard(client, monkeypatch):
    """两份资料同图：重新生成合并两份并保留逐份来源归属；放弃不删资料、不动旧图。"""
    def handler(system, user):
        if "概念知识图谱抽取" in system:
            if "资料一" in user:
                return _extract_response(
                    [{"name": "甲", "definition": "甲概念", "context": ""},
                     {"name": "乙", "definition": "乙概念", "context": ""},
                     {"name": "丙", "definition": "丙概念", "context": ""}],
                    [{"source": "甲", "target": "乙", "type": "causal", "explanation": "甲乙"}],
                )
            if "资料二" in user:
                return _extract_response(
                    [{"name": "乙", "definition": "乙概念补充", "context": ""},
                     {"name": "丁", "definition": "丁概念", "context": ""}],
                    [{"source": "乙", "target": "丁", "type": "causal", "explanation": "乙丁"}],
                )
        raise AssertionError("未知请求")

    _set_fake_chat(monkeypatch, handler)
    mid = client.post("/api/maps", json={"title": "多资料图"}).json()["id"]
    _, imp1 = _import_doc(client, mid, "资料一", "资料一的正文内容足够长用于重新生成测试")
    _confirm_import(client, imp1)
    _, imp2 = _import_doc(client, mid, "资料二", "资料二的正文内容足够长用于重新生成测试")
    _confirm_import(client, imp2)
    assert len(_graph(client, mid)["nodes"]) == 4

    # 手动加一个概念：整图替换后应被清掉，撤销后回来
    manual = client.post(f"/api/maps/{mid}/concepts", json={"name": "手写概念", "definition": "x"}).json()
    assert manual["id"]

    r = client.post(f"/api/maps/{mid}/regenerate")
    assert r.status_code == 200, r.text
    info = r.json()
    assert info["document_count"] == 2
    bundle = client.get(f"/api/imports/{info['import_id']}").json()
    assert bundle["status"] == "awaiting_review"
    assert bundle["chunk_done"] == bundle["chunk_total"] >= 2
    assert {c["name"] for c in bundle["concepts"]} == {"甲", "乙", "丙", "丁"}

    # 放弃这次重新生成：任务删除、资料保留、图不变
    disc = client.delete(f"/api/imports/{info['import_id']}")
    assert disc.status_code == 200 and disc.json()["document_deleted"] is False
    assert client.get(f"/api/imports/{info['import_id']}").status_code == 404
    assert len(client.get("/api/documents").json()["documents"]) == 2
    assert "手写概念" in _names(_graph(client, mid)).values()

    # 再次重新生成并确认替换
    info2 = client.post(f"/api/maps/{mid}/regenerate").json()
    bundle2 = client.get(f"/api/imports/{info2['import_id']}").json()
    res = client.post(
        f"/api/imports/{info2['import_id']}/confirm",
        json={"concepts": bundle2["concepts"], "relations": bundle2["relations"]},
    )
    assert res.status_code == 200, res.text
    stats = res.json()["stats"]
    assert stats["concepts_added"] == 4 and stats["relations_added"] == 2
    graph = _graph(client, mid)
    assert set(_names(graph).values()) == {"甲", "乙", "丙", "丁"}
    assert "手写概念" not in _names(graph).values()

    # 来源归属：甲 / 丙只来自资料一，丁只来自资料二，乙由两份资料共同贡献
    detail = client.get(f"/api/maps/{mid}").json()
    by_title = {d["title"]: d for d in detail["documents"]}
    assert by_title["资料一"]["node_count"] == 3 and by_title["资料二"]["node_count"] == 2
    assert by_title["资料一"]["relation_count"] == 1 and by_title["资料二"]["relation_count"] == 1

    # 撤销恢复手写概念
    client.post(f"/api/maps/{mid}/undo")
    assert "手写概念" in _names(_graph(client, mid)).values()


def test_regenerate_failure_resume_and_retry_keep_plan(client, monkeypatch):
    """重新生成中途失败：检查点与来源资料清单（doc_ids）都保留；续传只补未完成片段，重试从头再来。"""
    mid = client.post("/api/maps", json={"title": "续传图"}).json()["id"]
    payload = client.post("/api/imports/sample", json={"map_id": mid}).json()
    _confirm_import(client, client.get(f"/api/imports/{payload['import_id']}").json())
    old_ids = {n["id"] for n in _graph(client, mid)["nodes"]}

    real_extract = extraction.extract_chunk
    calls = {"n": 0}

    def flaky(title, chunk, index, total, prompt="", skeleton=None, model=None, graph_type="knowledge", learner_profile=None, reasoning=None, trace=None, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise llm.LLMError("模拟网络中断")
        return real_extract(title, chunk, index, total, prompt=prompt, skeleton=skeleton, model=model,
                            graph_type=graph_type, learner_profile=learner_profile, reasoning=reasoning, trace=trace)

    monkeypatch.setattr(extraction, "extract_chunk", flaky)
    info = client.post(f"/api/maps/{mid}/regenerate").json()
    bundle = client.get(f"/api/imports/{info['import_id']}").json()
    assert bundle["status"] == "failed" and bundle["can_resume"] and bundle["can_retry"]
    assert bundle["meta"]["doc_ids"] == info["document_ids"]
    assert bundle["meta"]["failed_chunk"] == 0
    assert bundle["chunk_total"] >= 2 and bundle["chunk_done"] == 0
    assert {n["id"] for n in _graph(client, mid)["nodes"]} == old_ids  # 失败期间旧图不变

    # 续传：只补未完成的片段（第 1 段真实执行，其余跳过/补做），最终进入待审阅
    monkeypatch.setattr(extraction, "extract_chunk", real_extract)
    client.post(f"/api/imports/{info['import_id']}/resume")
    bundle = client.get(f"/api/imports/{info['import_id']}").json()
    assert bundle["status"] == "awaiting_review"
    assert bundle["chunk_done"] == bundle["chunk_total"]
    res = client.post(
        f"/api/imports/{info['import_id']}/confirm",
        json={"concepts": bundle["concepts"], "relations": bundle["relations"]},
    )
    assert res.status_code == 200 and res.json()["replaced"] is True
    assert sum(1 for n in _graph(client, mid)["nodes"] if not n["auto_created"]) == 14

    # 第二次重新生成：第 2 段失败（第 1 段成功）→ 检查点保留 1 段 → 重新抽取（retry）从头来
    calls["n"] = 0
    fail_at = {"n": 2}

    def flaky_second(title, chunk, index, total, prompt="", skeleton=None, model=None, graph_type="knowledge", learner_profile=None, reasoning=None, trace=None, **kw):
        calls["n"] += 1
        if calls["n"] == fail_at["n"]:
            raise llm.LLMError("模拟第二次失败")
        return real_extract(title, chunk, index, total, prompt=prompt, skeleton=skeleton, model=model,
                            graph_type=graph_type, learner_profile=learner_profile, reasoning=reasoning, trace=trace)

    monkeypatch.setattr(extraction, "extract_chunk", flaky_second)
    info2 = client.post(f"/api/maps/{mid}/regenerate").json()
    b2 = client.get(f"/api/imports/{info2['import_id']}").json()
    assert b2["status"] == "failed" and b2["chunk_done"] == 1 and b2["meta"]["failed_chunk"] == 1
    assert b2["meta"]["doc_ids"] == info2["document_ids"]

    monkeypatch.setattr(extraction, "extract_chunk", real_extract)
    client.post(f"/api/imports/{info2['import_id']}/retry")
    b2 = client.get(f"/api/imports/{info2['import_id']}").json()
    assert b2["status"] == "awaiting_review" and b2["chunk_done"] == b2["chunk_total"]
    res2 = client.post(
        f"/api/imports/{info2['import_id']}/confirm",
        json={"concepts": b2["concepts"], "relations": b2["relations"]},
    )
    assert res2.status_code == 200 and res2.json()["replaced"] is True


def test_regenerate_confirm_rejected_when_docs_changed(client):
    """待审阅期间又导入了新资料 → 确认替换被拒绝（避免悄悄丢掉新资料的贡献）。"""
    mid = client.post("/api/maps", json={"title": "变更图"}).json()["id"]
    payload = client.post("/api/imports/sample", json={"map_id": mid}).json()
    _confirm_import(client, client.get(f"/api/imports/{payload['import_id']}").json())
    info = client.post(f"/api/maps/{mid}/regenerate").json()
    bundle = client.get(f"/api/imports/{info['import_id']}").json()
    # 模拟图在待审阅期间又多关联了一份资料
    doc2 = client.post("/api/imports/text", json={"title": "新资料", "text": "新资料正文内容足够长用于测试资料变化的情况", "map_id": mid}).json()
    # 该导入任务尚未确认，不改变 map_documents；直接往 map_documents 写一条模拟已入库关联
    from app.db import get_db
    with get_db() as conn:
        conn.execute("INSERT OR IGNORE INTO map_documents(map_id, document_id, added_at) VALUES (?, ?, '2026-01-01T00:00:00+08:00')", (mid, doc2["document_id"]))
    res = client.post(
        f"/api/imports/{info['import_id']}/confirm",
        json={"concepts": bundle["concepts"], "relations": bundle["relations"]},
    )
    assert res.status_code == 409 and "资料发生了变化" in res.json()["detail"]
    # 放弃后旧图完好
    assert client.delete(f"/api/imports/{info['import_id']}").status_code == 200
    assert sum(1 for n in _graph(client, mid)["nodes"] if not n["auto_created"]) == 14


# ---------------------------------------------------------------- 思维链 / 因果推导流式输出

def _set_fake_stream(monkeypatch, handler):
    """把 llm.stream_chat 换成本地假实现：按小块产出 handler 的结果文本。"""
    def fake_stream(messages, json_mode=False, temperature=0.2, model=None):
        system = "\n".join(m["content"] for m in messages if m["role"] == "system")
        user = "\n".join(m["content"] for m in messages if m["role"] == "user")
        result = handler(system, user)
        text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
        for i in range(0, len(text), 7):
            yield text[i:i + 7]
    monkeypatch.setattr(llm, "stream_chat", fake_stream)


def _sse_events(client, path, body=None):
    events = []
    with client.stream("POST", path, json=body or {}) as resp:
        assert resp.status_code == 200, resp.read()
        assert resp.headers["content-type"].startswith("text/event-stream")
        for line in resp.iter_lines():
            if line.startswith("data:"):
                events.append(json.loads(line[5:].strip()))
    return events


def test_thought_chain_and_causal_stream(client, monkeypatch):
    """SSE 流式思维链 / 因果推导：start → delta* → done；命中缓存只回 done；错误以 error 事件返回。"""
    mid = _make_simple_map(client, monkeypatch)
    g = _graph(client, mid)
    ab = _edge(g, "A", "B", "causal")
    rid = ab["id"]

    # 让 stream_chat 与 chat 共用同一套假模型输出
    handler_calls = {"n": 0}

    def handler(system, user):
        if "请展开这条关系的思维链" in user:
            return {"gist": "g", "steps": [{"title": "t", "body": "b"}, {"title": "t2", "body": "b2"}], "caveat": "cv"}
        if "请解释从前提一步步推导出" in user:
            return {"conclusion": "c", "steps": [{"title": "t", "body": "b"}], "takeaway": "k"}
        raise AssertionError("未知请求")

    _set_fake_stream(monkeypatch, handler)

    events = _sse_events(client, f"/api/relations/{rid}/thought-chain/stream", {})
    types = [e["type"] for e in events]
    assert types[0] == "start" and types[-1] == "done" and types.count("delta") >= 2
    assert events[0]["model"] and events[0]["cached"] is False
    raw = "".join(e["text"] for e in events if e["type"] == "delta")
    done = events[-1]["data"]
    assert done["cached"] is False and done["raw"] == raw
    assert done["chain"]["gist"] == "g" and len(done["chain"]["steps"]) == 2
    assert done["chain"]["caveat"] == "cv"

    # 第二次（不带 force）：命中缓存，只回一个 done 事件
    events2 = _sse_events(client, f"/api/relations/{rid}/thought-chain/stream", {})
    assert [e["type"] for e in events2] == ["done"]
    assert events2[0]["data"]["cached"] is True and events2[0]["data"]["chain"]["gist"] == "g"
    # 同步接口读到同一份缓存
    sync = client.post(f"/api/relations/{rid}/thought-chain", json={}).json()
    assert sync["cached"] is True and sync["chain"]["gist"] == "g"

    # force 重新生成：再次流式输出
    events3 = _sse_events(client, f"/api/relations/{rid}/thought-chain/stream", {"force": True})
    assert [e["type"] for e in events3][0] == "start" and events3[-1]["type"] == "done"

    # 因果推导流式：start 带高亮 id，done 带 analysis 与同样的 id
    cevents = _sse_events(client, f"/api/relations/{rid}/causal-analysis/stream", {})
    ctypes = [e["type"] for e in cevents]
    assert ctypes[0] == "start" and ctypes[-1] == "done" and "delta" in ctypes
    start = cevents[0]
    assert start["node_ids"] and rid in start["edge_ids"]
    cdone = cevents[-1]["data"]
    assert cdone["analysis"]["conclusion"] == "c" and cdone["analysis"]["steps"][0]["body"] == "b"
    assert cdone["node_ids"] == start["node_ids"] and cdone["edge_ids"] == start["edge_ids"]
    assert client.get(f"/api/relations/{rid}").json()["has_causal_analysis"] is True

    # 缓存命中：只回 done
    cevents2 = _sse_events(client, f"/api/relations/{rid}/causal-analysis/stream", {})
    assert [e["type"] for e in cevents2] == ["done"] and cevents2[0]["data"]["cached"] is True

    # 错误：不存在的关系 → error 事件；非因果关系做因果推导 → error 事件
    err = _sse_events(client, "/api/relations/999999/thought-chain/stream", {})
    assert len(err) == 1 and err[0]["type"] == "error" and "关系不存在" in err[0]["message"]
    b = _node_by_name(g, "B")
    c = _node_by_name(g, "C")
    rel = client.post(f"/api/maps/{mid}/relations", json={
        "source_id": b["id"], "target_id": c["id"], "type": "related", "explanation": ""}).json()
    err2 = _sse_events(client, f"/api/relations/{rel['id']}/causal-analysis/stream", {})
    assert len(err2) == 1 and err2[0]["type"] == "error" and "只有因果关系" in err2[0]["message"]


def test_llm_stream_openai_compatible_http(monkeypatch):
    """真实（非 mock）流式调用：stream=true、只取 content、400 去 response_format 重试、非 SSE 降级、连接失败报 LLMError。"""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    calls = []
    state = {"reject_json_mode": False, "mode": "sse"}

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def _send(self, code, ctype, data: bytes):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length))
            calls.append({"auth": self.headers.get("Authorization"), "body": body})
            if state["reject_json_mode"] and "response_format" in body:
                self._send(400, "application/json", b'{"error":{"message":"response_format unsupported"}}')
                return
            if state["mode"] == "plain":
                self._send(200, "application/json", json.dumps(
                    {"choices": [{"message": {"role": "assistant", "content": '{"plain": true}'}}]}
                ).encode("utf-8"))
                return
            chunks = [
                {"choices": [{"delta": {"reasoning_content": "先想一想"}}]},
                {"choices": [{"delta": {"content": '{"gist":'}}]},
                {"choices": [{"delta": {"content": ' "g"}'}}]},
            ]
            payload = "".join(f"data: {json.dumps(c, ensure_ascii=False)}\n\n" for c in chunks) + "data: [DONE]\n\n"
            self._send(200, "text/event-stream; charset=utf-8", payload.encode("utf-8"))

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setenv("ULTIMIND_MOCK", "0")
        monkeypatch.setenv("ULTIMIND_API_KEY", "test-key")
        monkeypatch.setenv("ULTIMIND_BASE_URL", f"http://127.0.0.1:{server.server_port}")
        monkeypatch.setenv("ULTIMIND_MODEL", "test-model")

        pieces = list(llm.stream_chat([{"role": "user", "content": "hi"}], json_mode=True))
        assert pieces == ['{"gist":', ' "g"}']  # reasoning_content 被忽略
        assert calls[-1]["body"]["stream"] is True
        assert calls[-1]["body"]["response_format"] == {"type": "json_object"}
        assert calls[-1]["auth"] == "Bearer test-key"
        assert llm.parse_json_object("".join(pieces)) == {"gist": "g"}

        # 400 → 去掉 response_format 重试一次，仍然 stream
        state["reject_json_mode"] = True
        before = len(calls)
        pieces = list(llm.stream_chat([{"role": "user", "content": "hi"}], json_mode=True))
        assert "".join(pieces) == '{"gist": "g"}'
        assert len(calls) - before == 2
        assert calls[-1]["body"]["stream"] is True and "response_format" not in calls[-1]["body"]
        state["reject_json_mode"] = False

        # 服务端忽略 stream、直接返回整段 JSON → 一次性产出
        state["mode"] = "plain"
        assert list(llm.stream_chat([{"role": "user", "content": "hi"}])) == ['{"plain": true}']
        state["mode"] = "sse"

        # 连不上服务 → LLMError
        monkeypatch.setenv("ULTIMIND_BASE_URL", "http://127.0.0.1:1")
        with pytest.raises(llm.LLMError):
            list(llm.stream_chat([{"role": "user", "content": "hi"}]))
    finally:
        server.shutdown()
        server.server_close()
        monkeypatch.setenv("ULTIMIND_MOCK", "1")


# ---------------------------------------------------------------- 模型设置 / 提示词 / 连线弧度

def test_settings_dual_model_and_env_write(client, monkeypatch, tmp_path):
    """设置接口：读写 .env 的两个模型与接口地址；API Key 只写不读；/api/status 同步显示。"""
    from app import chain_service, config

    env_file = tmp_path / ".env"
    env_file.write_text(
        "# 注释保留\nULTIMIND_MODEL=old-model\nULTIMIND_API_KEY=sk-secret-123456\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(config, "ENV_FILE", env_file)
    for key in ("ULTIMIND_MODEL", "ULTIMIND_CHAIN_MODEL", "ULTIMIND_BASE_URL", "ULTIMIND_API_KEY"):
        monkeypatch.delenv(key, raising=False)

    got = client.get("/api/settings").json()
    assert got["model"] == "old-model" and got["chain_model"] == "old-model"
    assert got["chain_model_custom"] is False
    assert got["api_key_configured"] is True and "secret" not in json.dumps(got)

    resp = client.put("/api/settings", json={
        "base_url": "https://router.bumo.cc/v1/", "model": "gen-model",
        "chain_model": "chain-model", "api_key": "",
    })
    assert resp.status_code == 200, resp.text
    pub = resp.json()
    assert pub["base_url"] == "https://router.bumo.cc/v1"
    assert pub["model"] == "gen-model" and pub["chain_model"] == "chain-model"
    assert pub["chain_model_custom"] is True
    text = env_file.read_text(encoding="utf-8")
    assert "# 注释保留" in text
    assert "ULTIMIND_MODEL=gen-model" in text and "ULTIMIND_CHAIN_MODEL=chain-model" in text
    assert "ULTIMIND_API_KEY=sk-secret-123456" in text  # 留空不覆盖 Key
    assert client.get("/api/status").json()["chain_model"] == "chain-model"

    # 只改生成模型，思维链模型保持不变
    client.put("/api/settings", json={"model": "gen-2"})
    got2 = client.get("/api/settings").json()
    assert got2["model"] == "gen-2" and got2["chain_model"] == "chain-model"

    # 校验
    assert client.put("/api/settings", json={"model": "   "}).status_code == 400
    assert client.put("/api/settings", json={"chain_model": ""}).status_code == 400
    assert client.put("/api/settings", json={"base_url": "ftp://x"}).status_code == 400

    # 角色模型解析：非 mock 时 main/chain 各用各的；mock 时不参与调用
    monkeypatch.setenv("ULTIMIND_MOCK", "0")
    monkeypatch.setenv("ULTIMIND_MODEL", "gen-env")
    monkeypatch.setenv("ULTIMIND_CHAIN_MODEL", "chain-env")
    assert llm.active_model("main") == "gen-env" and llm.active_model("chain") == "chain-env"
    assert chain_service._chain_model() == "chain-env"
    monkeypatch.setenv("ULTIMIND_MOCK", "1")
    assert llm.active_model("main") == "mock" and chain_service._chain_model() is None


def test_import_and_regenerate_prompt_passed_to_model(client, monkeypatch):
    """导入 / 重新生成时填写的附加提示词：写入任务、随接口返回、拼进抽取请求。"""
    seen_users: list[str] = []

    def handler(system, user):
        seen_users.append(user)
        if "概念知识图谱抽取" in system:
            return _extract_response(
                [{"name": "概念A", "definition": "a", "context": ""},
                 {"name": "概念B", "definition": "b", "context": ""}],
                [{"source": "概念A", "target": "概念B", "type": "causal", "explanation": "ab"}],
            )
        raise AssertionError("未知请求")

    _set_fake_chat(monkeypatch, handler)
    mid = client.post("/api/maps", json={"title": "提示词图"}).json()["id"]
    prompt = "重点抽取化学平衡；概念名不超过 6 个字；多建层级分支"
    resp = client.post("/api/imports/text", json={
        "title": "资料", "text": "资料正文内容足够长用于测试提示词透传功能", "map_id": mid, "prompt": prompt,
        "graph_type": "knowledge",
    })
    assert resp.status_code == 200, resp.text
    imp = client.get(f"/api/imports/{resp.json()['import_id']}").json()
    assert imp["prompt"] == prompt
    assert prompt in seen_users[-1]
    _confirm_import(client, imp)

    # 重新生成也带提示词
    seen_users.clear()
    regen_prompt = "整理成三大分支，删掉重复概念"
    r = client.post(f"/api/maps/{mid}/regenerate", json={"prompt": regen_prompt})
    assert r.status_code == 200, r.text
    bundle = client.get(f"/api/imports/{r.json()['import_id']}").json()
    assert bundle["prompt"] == regen_prompt
    assert seen_users and regen_prompt in seen_users[-1]

    # 超长提示词截断到 2000 字
    long_prompt = "提" * 2500
    r2 = client.post("/api/imports/text", json={
        "title": "资料二", "text": "另一份正文内容足够长用于测试提示词截断功能", "new_map_title": "截断图",
        "prompt": long_prompt, "graph_type": "knowledge",
    })
    assert r2.status_code == 200, r2.text
    imp2 = client.get(f"/api/imports/{r2.json()['import_id']}").json()
    assert len(imp2["prompt"]) == 2000


def test_relation_curve_patch_keep_cache_and_undo(client, monkeypatch):
    """连线弧度：PATCH curve 保存/恢复自动（null）、不影响关系内容与讲解缓存、可撤销。"""
    mid = _make_simple_map(client, monkeypatch)
    g = _graph(client, mid)
    ab = _edge(g, "A", "B", "causal")
    rid = ab["id"]
    assert ab["curve"] is None

    # 生成一份思维链缓存，调弧度不应清掉它
    chain = client.post(f"/api/relations/{rid}/thought-chain", json={})
    assert chain.status_code == 200, chain.text
    assert chain.json()["cached"] is False

    patched = client.patch(f"/api/maps/{mid}/relations/{rid}", json={"curve": 64.5})
    assert patched.status_code == 200, patched.text
    body = patched.json()
    assert body["curve"] == 64.5 and body["type"] == "causal" and body["has_chain"] is True
    assert _edge(_graph(client, mid), "A", "B", "causal")["curve"] == 64.5
    # 只改弧度不把关系标成“用户编辑过内容”
    assert client.get(f"/api/relations/{rid}").json()["user_edited"] == 0

    # 同样的弧度再提交 → 400；非法值 → 400
    assert client.patch(f"/api/maps/{mid}/relations/{rid}", json={"curve": 64.5}).status_code == 400
    assert client.patch(f"/api/maps/{mid}/relations/{rid}", json={"curve": 99999}).status_code == 400

    # 撤销 → 回到自动；重做 → 恢复弧度
    undo = client.post(f"/api/maps/{mid}/undo").json()
    assert "弧度" in undo["undone"]
    assert client.get(f"/api/relations/{rid}").json()["curve"] is None
    client.post(f"/api/maps/{mid}/redo")
    assert client.get(f"/api/relations/{rid}").json()["curve"] == 64.5

    # 传 null 恢复自动排线
    reset = client.patch(f"/api/maps/{mid}/relations/{rid}", json={"curve": None})
    assert reset.status_code == 200 and reset.json()["curve"] is None
    assert client.get(f"/api/relations/{rid}").json()["has_chain"] is True



# ---------------------------------------------------------------- 两阶段抽取（骨架 + 全局整合）与学习顺序

def test_consolidate_apply_merges_groups_and_relations():
    """整合建议的确定性应用：合并重复概念、端点重映射、删冗余、补关系、分组与入口，非法项忽略。"""
    payload = {
        "concepts": [
            {"name": "物质的转化", "definition": "A", "context": "", "group": ""},
            {"name": "物质转化", "definition": "B", "context": "", "group": ""},
            {"name": "盐", "definition": "盐类", "context": "", "group": ""},
            {"name": "酸", "definition": "", "context": "", "group": ""},
        ],
        "relations": [
            {"source": "物质转化", "target": "盐", "type": "related", "explanation": "r1"},
            {"source": "盐", "target": "酸", "type": "causal", "explanation": "r2"},
            {"source": "盐", "target": "盐", "type": "causal", "explanation": "self"},
        ],
        "groups": [],
        "warnings": [],
    }
    data = {
        "entry": "物质的转化",
        "groups": [
            {"name": "核心", "summary": "s1", "concepts": ["物质的转化", "盐"]},
            {"name": "扩展", "summary": "s2", "concepts": ["酸", "不存在的概念"]},
            {"name": "空组", "summary": "", "concepts": ["不存在"]},
        ],
        "merges": [{"keep": "物质的转化", "drop": ["物质转化"], "definition": "合并后的解释"}],
        "relations_add": [
            {"source": "物质的转化", "target": "酸", "type": "derives", "explanation": "补"},
            {"source": "物质的转化", "target": "酸", "type": "derives", "explanation": "重复"},
            {"source": "物质的转化", "target": "物质的转化", "type": "causal", "explanation": "自环"},
            {"source": "物质的转化", "target": "酸", "type": "weird", "explanation": "未知类型"},
        ],
        "relations_remove": [{"source": "盐", "target": "酸", "type": "causal"}],
    }
    out = extraction.apply_consolidation(payload, data)
    names = [c["name"] for c in out["concepts"]]
    assert names == ["物质的转化", "盐", "酸"]
    merged = next(c for c in out["concepts"] if c["name"] == "物质的转化")
    assert merged["definition"] == "合并后的解释" and merged["group"] == "核心"
    assert [g["name"] for g in out["groups"]] == ["核心", "扩展"]
    assert next(c for c in out["concepts"] if c["name"] == "酸")["group"] == "扩展"
    rels = {(r["source"], r["target"], r["type"]) for r in out["relations"]}
    assert rels == {("物质的转化", "盐", "related"), ("物质的转化", "酸", "derives")}
    assert out["entry"] == "物质的转化"
    assert any("全局整合" in w for w in out["warnings"])
    # 空整合结果不应破坏原提案（不丢分组）
    unchanged = extraction.apply_consolidation(
        {**payload, "groups": [{"name": "原组", "summary": ""}],
         "concepts": [dict(c, group="原组") for c in payload["concepts"]]},
        {"entry": "", "groups": [], "merges": [], "relations_add": [], "relations_remove": []},
    )
    assert [g["name"] for g in unchanged["groups"]] == ["原组"]
    assert all(c["group"] == "原组" for c in unchanged["concepts"])


def test_two_stage_extraction_groups_entry_and_confirm(client, monkeypatch):
    """骨架阶段把分组喂给逐段抽取；整合阶段补跨组关系；入库后分组与入口落库。"""
    calls = {"skeleton": 0, "extract": 0, "consolidate": 0}

    def handler(system, user):
        if "脑图骨架规划" in system:
            calls["skeleton"] += 1
            assert "文档标题：骨架测试" in user
            return {
                "entry": "总主题",
                "groups": [
                    {"name": "基础", "summary": "基础组", "concepts": ["总主题", "概念甲"]},
                    {"name": "应用", "summary": "应用组", "concepts": ["概念乙", "概念丙"]},
                ],
                "relations": [{"source": "总主题", "target": "概念甲", "type": "is_a", "explanation": "骨架主干"}],
            }
        if "脑图整合审校" in system:
            calls["consolidate"] += 1
            assert "现有概念（共 4 个）" in user
            return {
                "entry": "总主题",
                "groups": [
                    {"name": "基础", "summary": "基础组", "concepts": ["总主题", "概念甲"]},
                    {"name": "应用", "summary": "应用组", "concepts": ["概念乙", "概念丙"]},
                ],
                "merges": [],
                "relations_add": [{"source": "总主题", "target": "概念乙", "type": "derives", "explanation": "跨组主干"}],
                "relations_remove": [],
            }
        if "概念知识图谱抽取" in system:
            calls["extract"] += 1
            assert "整张脑图的骨架" in user and "分组「基础」" in user
            return _extract_response(
                [{"name": "总主题", "definition": "总", "context": "", "group": "基础"},
                 {"name": "概念甲", "definition": "甲", "context": "", "group": "基础"},
                 {"name": "概念乙", "definition": "乙", "context": "", "group": "应用"},
                 {"name": "概念丙", "definition": "丙", "context": "", "group": "应用"}],
                [{"source": "总主题", "target": "概念甲", "type": "is_a", "explanation": "主干"}],
            )
        raise AssertionError("未知请求")

    _set_fake_chat(monkeypatch, handler, stages=True)
    mid = client.post("/api/maps", json={"title": "骨架图"}).json()["id"]
    _, imp = _import_doc(client, mid, "骨架测试", "这是一段足够长的正文内容，用于验证骨架阶段与全局整合阶段。")
    assert imp["status"] == "awaiting_review", imp
    assert calls == {"skeleton": 1, "extract": 1, "consolidate": 1}
    assert [g["name"] for g in imp["groups"]] == ["基础", "应用"]
    assert imp["entry"] == "总主题"
    assert all(c["group"] for c in imp["concepts"])
    res = _confirm_import(client, imp)
    assert res["stats"]["groups_created"] == 2 and res["stats"]["groups_assigned"] == 4

    g = _graph(client, mid)
    assert g["entry"]["name"] == "总主题"
    assert [x["name"] for x in g["groups"]] == ["基础", "应用"]
    assert next(x for x in g["groups"] if x["name"] == "基础")["hub_name"] == "总主题"
    by_name = {n["name"]: n for n in g["nodes"] if not n["auto_created"]}
    app_group = next(x for x in g["groups"] if x["name"] == "应用")
    base_group = next(x for x in g["groups"] if x["name"] == "基础")
    assert by_name["概念乙"]["group_id"] == app_group["id"]
    # v0.7：基础组引用应用组的概念乙（跨组单引用）→ 在基础组生成概念乙的小概念出现节点，关系就近改写
    small_yi = [n for n in g["nodes"] if n["auto_created"] and n["name"] == "概念乙"]
    assert small_yi and small_yi[0]["entity_id"] == by_name["概念乙"]["entity_id"]
    assert small_yi[0]["group_id"] == base_group["id"] and small_yi[0]["display"] == "small"
    assert any(
        e["source"] == by_name["总主题"]["id"] and e["target"] == small_yi[0]["id"] and e["type"] == "derives"
        for e in g["edges"]
    )


def test_skeleton_and_consolidation_failure_degrades_gracefully(client, monkeypatch):
    """骨架 / 整合阶段失败不致命：仍按逐段结果进入审阅，并给出提示。"""
    def handler(system, user):
        if "脑图骨架规划" in system or "脑图整合审校" in system:
            raise llm.LLMError("模拟阶段失败")
        return _extract_response(
            [{"name": "概念一", "definition": "", "context": ""}, {"name": "概念二", "definition": "", "context": ""}],
            [{"source": "概念一", "target": "概念二", "type": "causal", "explanation": "x"}],
        )

    _set_fake_chat(monkeypatch, handler, stages=True)
    mid = client.post("/api/maps", json={"title": "降级图"}).json()["id"]
    _, imp = _import_doc(client, mid, "降级测试", "这是一段足够长的正文内容，用于验证骨架或整合失败时仍能完成抽取。")
    assert imp["status"] == "awaiting_review", imp
    assert any("全局整合未完成" in w for w in imp["warnings"])
    assert len(imp["concepts"]) == 2 and imp["groups"] == []


def test_concept_detail_orders_relations_for_learning(client):
    """示例图：AI 分组 / 入口落库；概念详情的相邻概念按学习顺序（先因果后对立）且带方向。"""
    mid = client.post("/api/maps", json={"title": "排序图"}).json()["id"]
    payload = client.post("/api/imports/sample", json={"map_id": mid}).json()
    imp = client.get(f"/api/imports/{payload['import_id']}").json()
    res = _confirm_import(client, imp)
    assert res["stats"]["groups_created"] == 3 and res["stats"]["groups_assigned"] == 14

    g = _graph(client, mid)
    assert g["entry"]["name"] == "认知负荷理论"
    assert [x["name"] for x in g["groups"]] == ["理论基础", "三类认知负荷", "教学设计与图式构建"]
    assert all(n["group_id"] is not None for n in g["nodes"])

    cid = _node_by_name(g, "外在认知负荷")["id"]
    detail = _concept_detail(client, cid)
    seq = [(r["type"], r["direction"]) for r in detail["relations"]]
    assert seq == [("causal", "out"), ("causal", "out"), ("causal", "in"), ("opposes", "out")]
    ent_ids = {n["id"] for n in g["nodes"] if n["entity_id"] == _node_by_name(g, "外在认知负荷")["entity_id"]}
    assert all((r["direction"] == "out") == (r["source"] in ent_ids) for r in detail["relations"])

    # 删除入口概念后入口回退为空；撤销恢复概念后入口仍在
    preview = client.get(f"/api/maps/{mid}/concepts/{_node_by_name(g, '认知负荷理论')['id']}/delete-preview").json()
    assert preview["concept"]["name"] == "认知负荷理论"
    client.delete(f"/api/maps/{mid}/concepts/{_node_by_name(g, '认知负荷理论')['id']}?confirm=true")
    assert _graph(client, mid)["entry"] is None
    client.post(f"/api/maps/{mid}/undo")
    assert _graph(client, mid)["entry"]["name"] == "认知负荷理论"


# ================================================================ v0.6：v3 数据模型 / 迁移 / 身份 / 版本


_V2_DDL = """
CREATE TABLE folders (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
    parent_id INTEGER, sort_order INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL);
CREATE TABLE maps (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, folder_id INTEGER,
    description TEXT NOT NULL DEFAULT '', entry_concept_id INTEGER,
    history_cursor INTEGER NOT NULL DEFAULT 0, deleted_at TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE documents (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, filename TEXT NOT NULL DEFAULT '',
    raw_text TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending', created_at TEXT NOT NULL);
CREATE TABLE map_documents (map_id INTEGER NOT NULL, document_id INTEGER NOT NULL, added_at TEXT NOT NULL,
    PRIMARY KEY (map_id, document_id));
CREATE TABLE imports (id INTEGER PRIMARY KEY AUTOINCREMENT, document_id INTEGER NOT NULL, map_id INTEGER NOT NULL,
    kind TEXT NOT NULL DEFAULT 'import', status TEXT NOT NULL DEFAULT 'queued', stage TEXT NOT NULL DEFAULT 'queued',
    error TEXT, chunk_total INTEGER NOT NULL DEFAULT 0, chunk_done INTEGER NOT NULL DEFAULT 0,
    payload_json TEXT NOT NULL DEFAULT '{}', meta_json TEXT NOT NULL DEFAULT '{}', prompt TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE import_chunks (import_id INTEGER NOT NULL, chunk_index INTEGER NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}', status TEXT NOT NULL DEFAULT 'done', error TEXT, updated_at TEXT NOT NULL,
    PRIMARY KEY (import_id, chunk_index));
CREATE TABLE map_groups (id INTEGER PRIMARY KEY AUTOINCREMENT, map_id INTEGER NOT NULL, name TEXT NOT NULL,
    hub_id INTEGER, sort_order INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL);
CREATE TABLE concepts (id INTEGER PRIMARY KEY AUTOINCREMENT, map_id INTEGER NOT NULL, name TEXT NOT NULL,
    norm_key TEXT NOT NULL, definition TEXT NOT NULL DEFAULT '', context TEXT NOT NULL DEFAULT '',
    group_id INTEGER, user_edited INTEGER NOT NULL DEFAULT 0, pos_x REAL, pos_y REAL,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE relations (id INTEGER PRIMARY KEY AUTOINCREMENT, map_id INTEGER NOT NULL, source_id INTEGER NOT NULL,
    target_id INTEGER NOT NULL, type TEXT NOT NULL, explanation TEXT NOT NULL DEFAULT '',
    user_edited INTEGER NOT NULL DEFAULT 0, curve REAL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE node_sources (node_id INTEGER NOT NULL, document_id INTEGER NOT NULL, import_id INTEGER,
    created_at TEXT NOT NULL, PRIMARY KEY (node_id, document_id));
CREATE TABLE relation_sources (relation_id INTEGER NOT NULL, document_id INTEGER NOT NULL, import_id INTEGER,
    created_at TEXT NOT NULL, PRIMARY KEY (relation_id, document_id));
CREATE TABLE map_refs (id INTEGER PRIMARY KEY AUTOINCREMENT, map_id INTEGER NOT NULL, concept_id INTEGER NOT NULL,
    x REAL NOT NULL DEFAULT 0, y REAL NOT NULL DEFAULT 0, created_at TEXT NOT NULL);
CREATE TABLE thought_chains (relation_id INTEGER PRIMARY KEY, content TEXT NOT NULL, model TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL);
CREATE TABLE causal_analyses (relation_id INTEGER PRIMARY KEY, content TEXT NOT NULL,
    highlighted_json TEXT NOT NULL DEFAULT '{}', model TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL);
CREATE TABLE map_revisions (id INTEGER PRIMARY KEY AUTOINCREMENT, map_id INTEGER NOT NULL, seq INTEGER NOT NULL,
    label TEXT NOT NULL DEFAULT '', snapshot_json TEXT NOT NULL, created_at TEXT NOT NULL, UNIQUE (map_id, seq));
CREATE TABLE merge_previews (id INTEGER PRIMARY KEY AUTOINCREMENT, target_map_id INTEGER NOT NULL,
    source_ids_json TEXT NOT NULL, payload_json TEXT NOT NULL, created_at TEXT NOT NULL);
"""


def test_v2_to_v3_migration_backup_entities_and_no_auto_merge(tmp_path, monkeypatch):
    from app import db as db_mod

    db_file = tmp_path / "legacy-v2.db"
    conn = sqlite3.connect(str(db_file))
    conn.executescript(_V2_DDL)
    conn.execute("PRAGMA user_version = 2")
    now = "2026-12-20T10:00:00+08:00"
    conn.execute("INSERT INTO maps(id, title, description, created_at, updated_at) VALUES (1, '旧图', '', ?, ?)", (now, now))
    conn.execute("INSERT INTO documents(id, title, raw_text, status, created_at) VALUES (1, '旧资料', '正文', 'confirmed', ?)", (now,))
    conn.execute("INSERT INTO map_documents(map_id, document_id, added_at) VALUES (1, 1, ?)", (now,))
    # 三个旧概念：1 有来源；2 用户编辑过；3 普通；4 与 1 同名（不自动合并）
    rows = [
        (1, 1, "光合作用", "光合作用", "植物把光能转成化学能", "", 0, now, now),
        (2, 1, "光反应", "光反应", "需要光", "", 1, now, now),
        (3, 1, "暗反应", "暗反应", "不需要光", "", 0, now, now),
        (4, 1, "光合作用", "光合作用", "另一处同名", "", 0, now, now),
    ]
    conn.executemany(
        "INSERT INTO concepts(id, map_id, name, norm_key, definition, context, user_edited, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", rows,
    )
    conn.execute("INSERT INTO node_sources(node_id, document_id, import_id, created_at) VALUES (1, 1, NULL, ?)", (now,))
    conn.execute(
        "INSERT INTO relations(id, map_id, source_id, target_id, type, explanation, user_edited, created_at, updated_at) "
        "VALUES (1, 1, 2, 3, 'causal', '光反应驱动暗反应', 0, ?, ?)", (now, now))
    conn.execute(
        "INSERT INTO relations(id, map_id, source_id, target_id, type, explanation, user_edited, created_at, updated_at) "
        "VALUES (2, 1, 1, 2, 'part_of', '组成', 0, ?, ?)", (now, now))
    conn.execute("INSERT INTO relation_sources(relation_id, document_id, import_id, created_at) VALUES (2, 1, NULL, ?)", (now,))
    conn.execute("INSERT INTO map_refs(id, map_id, concept_id, x, y, created_at) VALUES (1, 1, 1, 10, 20, ?)", (now,))
    conn.commit()
    conn.close()

    monkeypatch.setenv("ULTIMIND_DB", str(db_file))
    monkeypatch.setenv("ULTIMIND_MOCK", "1")
    db_mod.init_db()

    backups = list(tmp_path.glob("legacy-v2.v2.bak-*.db"))
    assert len(backups) == 1 and backups[0].stat().st_size > 0
    # 备份里仍是旧结构（没有 concept_entities 表）
    bconn = sqlite3.connect(str(backups[0]))
    assert bconn.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='concept_entities'").fetchone()[0] == 0
    bconn.close()

    conn = sqlite3.connect(str(db_file))
    conn.row_factory = sqlite3.Row
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 4
    ents = conn.execute("SELECT id, name, kind FROM concept_entities ORDER BY id").fetchall()
    assert [(e["id"], e["name"], e["kind"]) for e in ents] == [
        (1, "光合作用", "concept"), (2, "光反应", "concept"), (3, "暗反应", "concept"), (4, "光合作用", "concept"),
    ]
    cs = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM concepts ORDER BY id")}
    assert all(cs[i]["entity_id"] == i for i in (1, 2, 3, 4))
    assert cs[1]["origin"] == "source" and cs[2]["origin"] == "user" and cs[3]["origin"] == "ai"
    assert cs[1]["alias"] is None and cs[1]["definition_custom"] == 0 and cs[1]["mastery"] == ""
    assert cs[1]["definition"] == "植物把光能转成化学能" and cs[1]["name"] == "光合作用"
    rels = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM relations ORDER BY id")}
    assert rels[1]["origin"] == "ai" and rels[2]["origin"] == "source"
    m = dict(conn.execute("SELECT * FROM maps WHERE id = 1").fetchone())
    assert m["graph_type"] == "knowledge" and m["type_source"] == "default" and m["entry_concept_id"] is None
    # v4：旧传送门表已删除；新列带默认值
    assert conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='map_refs'").fetchone()[0] == 0
    assert cs[1]["display"] == "normal" and cs[1]["full_text"] == "" and cs[1]["auto_created"] == 0
    conn.close()

    # 幂等：再次 init_db 不产生新备份、不重复建本体
    db_mod.init_db()
    assert len(list(tmp_path.glob("legacy-v2.v2.bak-*.db"))) == 1
    conn = sqlite3.connect(str(db_file))
    assert conn.execute("SELECT COUNT(*) FROM concept_entities").fetchone()[0] == 4
    conn.close()


def test_entity_occurrences_alias_definition_sync_and_concept_id(client):
    mid = client.post("/api/maps", json={"title": "身份图"}).json()["id"]
    g = client.post(f"/api/maps/{mid}/groups", json={"name": "第二语境"}).json()
    a = client.post(f"/api/maps/{mid}/concepts", json={"name": "光合作用", "definition": "本体定义"}).json()
    assert a["entity_id"] == a["entity"]["id"] and a["origin"] == "user"
    assert a["entity"]["occurrence_count"] == 1 and a["alias"] is None

    # 引用已有本体 → 新出现位置（不同语境，用别名）
    b = client.post(f"/api/maps/{mid}/concepts", json={
        "entity_id": a["entity_id"], "name": "光合作用过程", "group_id": g["id"], "context": "第二语境",
    }).json()
    assert b["entity_id"] == a["entity_id"] and b["alias"] == "光合作用过程"
    assert b["entity"]["occurrence_count"] == 2 and b["group_id"] == g["id"]
    # 同名引用不产生别名
    c = client.post(f"/api/maps/{mid}/concepts", json={"entity_id": a["entity_id"], "name": "光合作用"}).json()
    assert c["alias"] is None and c["name"] == "光合作用"

    # 改当前语境名 → 仅该位置设别名，本体与其他位置不变
    a2 = client.patch(f"/api/maps/{mid}/concepts/{a['id']}", json={"name": "光合作用（总）", "scope": "occurrence"}).json()
    assert a2["name"] == "光合作用（总）" and a2["alias"] == "光合作用（总）"
    assert a2["entity"]["name"] == "光合作用"
    assert _concept_detail(client, c["id"])["name"] == "光合作用"

    # 改本体名 → 只同步未设别名的位置
    a3 = client.patch(f"/api/maps/{mid}/concepts/{a['id']}", json={"name": "光合作用总论", "scope": "entity"}).json()
    # a 本身设过别名，改本体名时它保持自己的叫法；未设别名的 c 跟随
    assert a3["entity"]["name"] == "光合作用总论" and a3["name"] == "光合作用（总）" and a3["alias"] == "光合作用（总）"
    assert _concept_detail(client, c["id"])["name"] == "光合作用总论"
    assert _concept_detail(client, b["id"])["name"] == "光合作用过程"

    # 清除别名 → 跟随本体名
    b2 = client.patch(f"/api/maps/{mid}/concepts/{b['id']}", json={"alias": ""}).json()
    assert b2["alias"] is None and b2["name"] == "光合作用总论"

    # 定义：先改当前语境（覆盖），再改本体 → 只同步未覆盖的位置
    b3 = client.patch(f"/api/maps/{mid}/concepts/{b['id']}", json={"definition": "第二语境的解释"}).json()
    assert b3["definition_custom"] == 1
    a4 = client.patch(f"/api/maps/{mid}/concepts/{a['id']}", json={"definition": "新的本体定义", "scope": "entity"}).json()
    assert a4["definition"] == "新的本体定义" and a4["entity"]["definition"] == "新的本体定义"
    assert _concept_detail(client, c["id"])["definition"] == "新的本体定义"
    assert _concept_detail(client, b["id"])["definition"] == "第二语境的解释"

    # 本体详情：出现位置列表 + 关系聚合去重
    rel = client.post(f"/api/maps/{mid}/relations", json={"source_id": a["id"], "target_id": b["id"], "type": "derives"})
    assert rel.status_code == 400  # 同本体不能自连
    other = client.post(f"/api/maps/{mid}/concepts", json={"name": "叶绿体"}).json()
    client.post(f"/api/maps/{mid}/relations", json={"source_id": a["id"], "target_id": other["id"], "type": "part_of", "explanation": "在叶绿体中进行"})
    client.post(f"/api/maps/{mid}/relations", json={"source_id": b["id"], "target_id": other["id"], "type": "part_of", "explanation": "第二语境里也这么说"})
    ent = client.get(f"/api/maps/{mid}/entities/{a['entity_id']}").json()
    assert ent["occurrence_count"] == 3
    agg = [r for r in ent["entity_relations"] if r["other_entity_id"] == other["entity_id"] and r["type"] == "part_of"]
    assert len(agg) == 1 and agg[0]["direction"] == "out" and len(agg[0]["relation_ids"]) == 2

    # 编辑模式改概念 ID：把 c 并入 other 的本体
    moved = client.patch(f"/api/maps/{mid}/concepts/{c['id']}", json={"entity_id": other["entity_id"]}).json()
    assert moved["entity_id"] == other["entity_id"] and moved["name"] == "光合作用总论"
    assert moved["alias"] == "光合作用总论"  # 并入后原名保留为别名
    assert client.get(f"/api/maps/{mid}/entities/{a['entity_id']}").json()["occurrence_count"] == 2


def test_delete_occurrence_vs_entity_and_previews(client):
    mid = client.post("/api/maps", json={"title": "删除语义"}).json()["id"]
    a = client.post(f"/api/maps/{mid}/concepts", json={"name": "概念甲"}).json()
    g = client.post(f"/api/maps/{mid}/groups", json={"name": "G"}).json()
    b = client.post(f"/api/maps/{mid}/concepts", json={"entity_id": a["entity_id"], "name": "概念甲别名", "group_id": g["id"]}).json()
    other = client.post(f"/api/maps/{mid}/concepts", json={"name": "概念乙"}).json()
    client.post(f"/api/maps/{mid}/relations", json={"source_id": a["id"], "target_id": other["id"], "type": "derives"})
    client.post(f"/api/maps/{mid}/relations", json={"source_id": b["id"], "target_id": other["id"], "type": "causal"})

    prev = client.get(f"/api/maps/{mid}/concepts/{a['id']}/delete-preview").json()
    assert prev["occurrence_count"] == 2 and prev["is_last_occurrence"] is False
    assert [o["id"] for o in prev["other_occurrences"]] == [b["id"]]
    assert "保留" in prev["message"] and prev["entity"]["id"] == a["entity_id"]

    # 默认只删出现位置：本体、其他位置、另一条关系都保留
    res = client.delete(f"/api/maps/{mid}/concepts/{a['id']}?confirm=true").json()
    assert res["entity_deleted"] is False and res["relations_deleted"] == 1
    g_now = _graph(client, mid)
    assert a["id"] not in [n["id"] for n in g_now["nodes"]] and b["id"] in [n["id"] for n in g_now["nodes"]]
    assert client.get(f"/api/maps/{mid}/entities/{a['entity_id']}").status_code == 200

    # 撤销恢复被删的位置
    client.post(f"/api/maps/{mid}/undo")
    assert a["id"] in [n["id"] for n in _graph(client, mid)["nodes"]]

    # 删除最后一个出现位置并勾选「同时删除概念本体」
    client.delete(f"/api/maps/{mid}/concepts/{b['id']}?confirm=true")
    prev_last = client.get(f"/api/maps/{mid}/concepts/{a['id']}/delete-preview").json()
    assert prev_last["is_last_occurrence"] is True
    res2 = client.delete(f"/api/maps/{mid}/concepts/{a['id']}?confirm=true&delete_entity=true").json()
    assert res2["entity_deleted"] is True and res2["occurrences_deleted"] == 1 and res2["refs_deleted"] == 0
    assert client.get(f"/api/maps/{mid}/entities/{a['entity_id']}").status_code == 404
    # 删本体不影响其他概念
    assert other["id"] in [n["id"] for n in _graph(client, mid)["nodes"]]

    # 本体删除独立入口：先预览列出全部位置，再删
    x = client.post(f"/api/maps/{mid}/concepts", json={"name": "概念丙"}).json()
    g2 = client.post(f"/api/maps/{mid}/groups", json={"name": "G2"}).json()
    y = client.post(f"/api/maps/{mid}/concepts", json={"entity_id": x["entity_id"], "name": "概念丙二", "group_id": g2["id"]}).json()
    ep = client.get(f"/api/maps/{mid}/entities/{x['entity_id']}/delete-preview").json()
    assert ep["occurrence_count"] == 2 and len(ep["occurrences"]) == 2
    assert client.delete(f"/api/maps/{mid}/entities/{x['entity_id']}").status_code == 400
    done = client.delete(f"/api/maps/{mid}/entities/{x['entity_id']}?confirm=true").json()
    assert done["occurrences_deleted"] == 2
    assert x["id"] not in [n["id"] for n in _graph(client, mid)["nodes"]] and y["id"] not in [n["id"] for n in _graph(client, mid)["nodes"]]


def test_entity_merge_and_split_with_previews(client):
    mid = client.post("/api/maps", json={"title": "合并拆分"}).json()["id"]
    g1 = client.post(f"/api/maps/{mid}/groups", json={"name": "G1"}).json()
    g2 = client.post(f"/api/maps/{mid}/groups", json={"name": "G2"}).json()
    x = client.post(f"/api/maps/{mid}/concepts", json={"name": "光能的捕获", "definition": "捕获光能", "group_id": g1["id"]}).json()
    y = client.post(f"/api/maps/{mid}/concepts", json={"name": "光能转化", "definition": "把光能转成化学能", "group_id": g1["id"]}).json()
    z = client.post(f"/api/maps/{mid}/concepts", json={"entity_id": x["entity_id"], "name": "光能捕获（语境二）", "group_id": g2["id"]}).json()
    other = client.post(f"/api/maps/{mid}/concepts", json={"name": "叶绿体"}).json()
    client.post(f"/api/maps/{mid}/relations", json={"source_id": x["id"], "target_id": other["id"], "type": "part_of"})
    client.post(f"/api/maps/{mid}/relations", json={"source_id": y["id"], "target_id": other["id"], "type": "part_of", "explanation": "同一条关系"})

    # 预览：X 在 G1 与 Y 同组 → 折叠；Z 在 G2 → 迁移
    pv = client.post(f"/api/maps/{mid}/entity-merge-preview", json={"source_id": x["entity_id"], "target_id": y["entity_id"]}).json()
    assert len(pv["occurrences"]) == 1 and pv["occurrences"][0]["id"] == z["id"]
    assert len(pv["collapsed_occurrences"]) == 1 and pv["collapsed_occurrences"][0]["id"] == x["id"]
    assert "版本快照" in pv["message"]

    merged = client.post(f"/api/maps/{mid}/entity-merge", json={"source_id": x["entity_id"], "target_id": y["entity_id"]}).json()
    st = merged["stats"]
    assert st["occurrences_collapsed"] == 1 and st["occurrences_moved"] == 1 and st["relations_deduped"] == 1
    g = _graph(client, mid)
    names = _names(g)
    assert x["id"] not in names and y["id"] in names and z["id"] in names
    # Z 保留原名作为别名，不随本体改名
    zd = _concept_detail(client, z["id"])
    assert zd["entity_id"] == y["entity_id"] and zd["alias"] == "光能捕获（语境二）"
    assert zd["entity"]["name"] == "光能转化"
    # X 的关系已迁移到 Y：只剩一条 Y→other 的 part_of
    rels = [e for e in g["edges"] if e["target"] == other["id"] and e["type"] == "part_of"]
    assert len(rels) == 1 and rels[0]["source"] == y["id"]
    # 自动检查点
    vers = client.get(f"/api/maps/{mid}/versions").json()["versions"]
    assert any(v["reason"] == "before_entity_merge" and v["auto"] for v in vers)

    # 拆分：把 Z 拆成独立概念
    sp = client.post(f"/api/maps/{mid}/entity-split-preview", json={"entity_id": y["entity_id"], "occurrence_ids": [z["id"]], "name": "光能捕获"}).json()
    assert sp["new_entity_name"] == "光能捕获" and sp["remaining"] == 1 and len(sp["occurrences"]) == 1
    split = client.post(f"/api/maps/{mid}/entity-split", json={"entity_id": y["entity_id"], "occurrence_ids": [z["id"]], "name": "光能捕获"}).json()
    assert split["new_entity_id"] != y["entity_id"] and split["occurrence_count"] == 1
    zd2 = _concept_detail(client, z["id"])
    # 拆分出的出现位置保留原显示名作为别名，新本体名是「光能捕获」
    assert zd2["entity_id"] == split["new_entity_id"] and zd2["name"] == "光能捕获（语境二）" and zd2["alias"] == "光能捕获（语境二）"
    assert zd2["entity"]["name"] == "光能捕获"
    # 全部拆出被拒绝
    bad = client.post(f"/api/maps/{mid}/entity-split", json={"entity_id": split["new_entity_id"], "occurrence_ids": [z["id"]]})
    assert bad.status_code == 400


def test_versions_restore_and_refs_removed(client):
    mid = client.post("/api/maps", json={"title": "版本与引用"}).json()["id"]
    a = client.post(f"/api/maps/{mid}/concepts", json={"name": "A"}).json()
    b = client.post(f"/api/maps/{mid}/concepts", json={"name": "B"}).json()
    # 旧传送门接口已移除
    assert client.post(f"/api/maps/{mid}/refs", json={"concept_id": a["id"], "x": 1, "y": 2}).status_code in (404, 405)
    assert _graph(client, mid)["refs"] == []
    # 手动保存版本 → 修改 → 恢复（先自动备份、恢复记入撤销历史）
    c = client.post(f"/api/maps/{mid}/concepts", json={"name": "C"}).json()
    ver = client.post(f"/api/maps/{mid}/versions", json={"label": "只有 A、B 和 C"}).json()
    assert ver["auto"] is False and ver["node_count"] == 3
    client.post(f"/api/maps/{mid}/concepts", json={"name": "D"})
    assert len(_graph(client, mid)["nodes"]) == 4
    assert client.post(f"/api/maps/{mid}/versions/{ver['id']}/restore", json={}).status_code == 400
    restored = client.post(f"/api/maps/{mid}/versions/{ver['id']}/restore", json={"confirm": True}).json()
    assert restored["ok"] is True and restored["backup_version_id"]
    g = _graph(client, mid)
    assert sorted(n["name"] for n in g["nodes"]) == ["A", "B", "C"]
    vers = client.get(f"/api/maps/{mid}/versions").json()["versions"]
    assert any(v["reason"] == "before_restore" and v["auto"] for v in vers)
    assert any(v["id"] == ver["id"] for v in vers)
    # 恢复本身可撤销：撤销回到恢复前（A、B、C、D）
    client.post(f"/api/maps/{mid}/undo")
    assert sorted(n["name"] for n in _graph(client, mid)["nodes"]) == ["A", "B", "C", "D"]

    # 恢复 version=1 的旧快照：自动 1:1 补本体
    from app import map_store
    from app.db import get_db
    ts = "2026-12-01T00:00:00+08:00"
    snap_v1 = {
        "version": 1, "entry_concept_id": 9001,
        "concepts": [{
            "id": 9001, "name": "旧快照概念", "norm_key": "旧快照概念", "definition": "来自旧快照",
            "context": "", "group_id": None, "user_edited": 0, "pos_x": None, "pos_y": None,
            "created_at": ts, "updated_at": ts,
        }],
        "relations": [], "groups": [], "refs": [], "node_sources": [], "relation_sources": [],
        "documents": [], "chains": [], "causals": [],
    }
    with get_db() as conn:
        map_store.restore_snapshot(conn, mid, snap_v1)
    g2 = _graph(client, mid)
    assert [n["name"] for n in g2["nodes"]] == ["旧快照概念"]
    assert g2["nodes"][0]["entity_id"] == 9001 and g2["entry"]["id"] == 9001
    d = _concept_detail(client, 9001)
    assert d["entity"]["id"] == 9001 and d["entity"]["occurrence_count"] == 1 and d["origin"] == "ai"

    # 类型切换：有内容时必须确认；确认后清钉住、type_source=user、不自动重生成
    pinned = client.post(f"/api/maps/{mid}/concepts", json={"name": "钉住概念", "x": 100, "y": 200}).json()
    assert client.patch(f"/api/maps/{mid}", json={"graph_type": "course"}).status_code == 409
    switched = client.patch(f"/api/maps/{mid}", json={"graph_type": "course", "type_confirm": True}).json()
    assert switched["graph_type"] == "course" and switched["type_source"] == "user"
    assert all(n["pinned"] is False for n in _graph(client, mid)["nodes"])
