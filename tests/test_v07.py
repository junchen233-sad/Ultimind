"""v0.7 测试：小概念确定性视图层 / 问题图分题分问 / 三来源证据 / 质检修复 / AI 编辑（提问·改图·撤销·幂等·冲突·预览）。"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="ultimind-v07-")
os.environ["ULTIMIND_MOCK"] = "1"
os.environ["ULTIMIND_DB"] = str(Path(_TMP) / "test.db")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import ai_edit_service, extraction, llm  # noqa: E402
from app.db import SCHEMA_VERSION, get_db, init_db  # noqa: E402
from app.errors import BadInput  # noqa: E402
from app.main import app  # noqa: E402


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_file = tmp_path / "ultimind-v07.db"
    monkeypatch.setenv("ULTIMIND_DB", str(db_file))
    monkeypatch.setenv("ULTIMIND_MOCK", "1")
    init_db()
    with TestClient(app) as test_client:
        yield test_client


def _seed(client):
    m = client.post("/api/maps", json={"title": "AI 编辑测试"}).json()
    mid = m["id"]
    g = client.post(f"/api/maps/{mid}/groups", json={"name": "基础"}).json()
    a = client.post(f"/api/maps/{mid}/concepts",
                    json={"name": "工作记忆", "definition": "有限容量", "group_id": g["id"]}).json()
    b = client.post(f"/api/maps/{mid}/concepts",
                    json={"name": "认知负荷", "definition": "三类负荷", "group_id": g["id"]}).json()
    r = client.post(f"/api/maps/{mid}/relations",
                    json={"source_id": b["id"], "target_id": a["id"], "type": "part_of"}).json()
    return {"map_id": mid, "group": g, "a": a, "b": b, "rel": r}


def _graph(client, mid):
    return client.get(f"/api/maps/{mid}/graph").json()


def _sse_types(resp):
    types = []
    for line in resp.text.splitlines():
        if line.startswith("data: "):
            types.append(json.loads(line[6:]).get("type"))
    return types


def _sse_events(resp):
    out = []
    for line in resp.text.splitlines():
        if line.startswith("data: "):
            out.append(json.loads(line[6:]))
    return out


# ---------------------------------------------------------------- 数据库 v4


def test_db_v4_schema_and_removed_tables(client):
    assert SCHEMA_VERSION == 4
    with get_db() as conn:
        tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(concepts)")}
    for gone in ("problem_solutions", "map_solutions", "map_refs"):
        assert gone not in tables
    for kept in ("ai_traces", "map_chats", "chat_messages", "ai_edits"):
        assert kept in tables
    for col in ("full_text", "display", "auto_created", "auto_key"):
        assert col in cols


# ---------------------------------------------------------------- 小概念确定性规则


def test_small_concepts_deterministic_normal_vs_small(client):
    m = client.post("/api/maps", json={"title": "小概念规则"}).json()
    mid = m["id"]
    g_base = client.post(f"/api/maps/{mid}/groups", json={"name": "基础"}).json()
    g_adv = client.post(f"/api/maps/{mid}/groups", json={"name": "进阶"}).json()
    A = client.post(f"/api/maps/{mid}/concepts", json={"name": "甲", "definition": "甲定义", "group_id": g_base["id"]}).json()
    B = client.post(f"/api/maps/{mid}/concepts", json={"name": "乙", "definition": "乙定义", "group_id": g_base["id"]}).json()
    C = client.post(f"/api/maps/{mid}/concepts", json={"name": "丙", "definition": "丙定义", "group_id": g_adv["id"]}).json()
    D = client.post(f"/api/maps/{mid}/concepts", json={"name": "丁", "definition": "丁定义", "group_id": g_adv["id"]}).json()
    E = client.post(f"/api/maps/{mid}/concepts", json={"name": "戊", "definition": "戊定义", "group_id": g_adv["id"]}).json()
    r1 = client.post(f"/api/maps/{mid}/relations", json={"source_id": C["id"], "target_id": A["id"], "type": "part_of"}).json()
    r2 = client.post(f"/api/maps/{mid}/relations", json={"source_id": D["id"], "target_id": A["id"], "type": "part_of"}).json()
    r3 = client.post(f"/api/maps/{mid}/relations", json={"source_id": E["id"], "target_id": B["id"], "type": "part_of"}).json()

    g = _graph(client, mid)
    nodes = g["nodes"]
    autos = [n for n in nodes if n["auto_created"]]
    assert len(nodes) == 7 and len(autos) == 2
    # 甲 被 进阶 组两个概念引用 → 在进阶组放一个同名同 ID 的正常节点
    n_a = next(n for n in autos if n["entity_id"] == A["entity_id"])
    assert n_a["name"] == "甲" and n_a["display"] == "normal" and n_a["group_id"] == g_adv["id"]
    # 乙 只被 戊 一个概念引用 → 在戊旁放小概念
    s_b = next(n for n in autos if n["entity_id"] == B["entity_id"])
    assert s_b["name"] == "乙" and s_b["display"] == "small" and s_b["group_id"] == g_adv["id"]
    assert s_b["auto_key"] == f"s:{g_adv['id']}:{B['entity_id']}:{E['id']}"
    # 关系端点改写到对应出现节点
    edges = {e["id"]: e for e in g["edges"]}
    assert edges[r1["id"]]["target"] == n_a["id"]
    assert edges[r2["id"]]["target"] == n_a["id"]
    assert edges[r3["id"]]["target"] == s_b["id"]

    # 再加一个概念 己 也 requires 乙 → 引用数变成 2：小概念回收，换成正常节点
    F = client.post(f"/api/maps/{mid}/concepts", json={"name": "己", "definition": "己定义", "group_id": g_adv["id"]}).json()
    r4 = client.post(f"/api/maps/{mid}/relations", json={"source_id": F["id"], "target_id": B["id"], "type": "part_of"}).json()
    g2 = _graph(client, mid)
    autos2 = [n for n in g2["nodes"] if n["auto_created"]]
    assert len(g2["nodes"]) == 8 and len(autos2) == 2
    n_b = next(n for n in autos2 if n["entity_id"] == B["entity_id"])
    assert n_b["display"] == "normal" and n_b["id"] != s_b["id"]
    edges2 = {e["id"]: e for e in g2["edges"]}
    assert edges2[r3["id"]]["target"] == n_b["id"]
    assert edges2[r4["id"]]["target"] == n_b["id"]

    # 删除 己→乙 后回到小概念
    client.delete(f"/api/maps/{mid}/relations/{r4['id']}?confirm=true")
    g3 = _graph(client, mid)
    autos3 = [n for n in g3["nodes"] if n["auto_created"]]
    assert len(g3["nodes"]) == 8 and len(autos3) == 2
    s_b2 = next(n for n in autos3 if n["entity_id"] == B["entity_id"])
    assert s_b2["display"] == "small"


def test_small_concept_detail_shares_entity_relations(client):
    m = client.post("/api/maps", json={"title": "小概念详情"}).json()
    mid = m["id"]
    g_base = client.post(f"/api/maps/{mid}/groups", json={"name": "基础"}).json()
    g_adv = client.post(f"/api/maps/{mid}/groups", json={"name": "进阶"}).json()
    A = client.post(f"/api/maps/{mid}/concepts", json={"name": "甲", "definition": "甲定义", "group_id": g_base["id"]}).json()
    C = client.post(f"/api/maps/{mid}/concepts", json={"name": "丙", "definition": "丙定义", "group_id": g_adv["id"]}).json()
    client.post(f"/api/maps/{mid}/relations", json={"source_id": C["id"], "target_id": A["id"], "type": "part_of"})
    g = _graph(client, mid)
    s_a = next(n for n in g["nodes"] if n["auto_created"] and n["entity_id"] == A["entity_id"])
    assert s_a["display"] == "small"
    detail = client.get(f"/api/concepts/{s_a['id']}").json()
    assert detail["name"] == "甲"
    assert any(r["type"] == "part_of" for r in detail["relations"])


# ---------------------------------------------------------------- 三来源证据


def test_evidence_three_sources_and_origin(client):
    text = "工作记忆容量有限。认知负荷分为三类。组块化可以减轻负担。"
    numbered, sentences = extraction.ev.number_sentences(text)
    assert "[S1]" in numbered and len(sentences) == 3
    data = {
        "concepts": [
            {"short_title": "工作记忆", "definition": "容量有限", "origin": "explicit", "evidence_ids": [1]},
            {"short_title": "认知负荷", "definition": "分为三类", "origin": "inferred",
             "evidence": [{"quote": "认知负荷分为三类", "source": "inferred"}]},
            {"short_title": "组块化", "definition": "外部知识补充", "origin": "external", "evidence_ids": []},
            {"short_title": "容量限制", "definition": "没给出证据", "origin": "explicit", "evidence_ids": []},
        ],
        "relations": [
            {"source": "认知负荷", "target": "工作记忆", "type": "requires", "origin": "explicit", "evidence_ids": [2]},
        ],
    }
    out = extraction.sanitize_chunk(data, "证据测试", "knowledge", text, sentences)
    by_name = {c["name"]: c for c in out["concepts"]}
    wm = by_name["工作记忆"]
    assert wm["origin"] == "source"
    assert wm["evidence"][0]["source"] == "explicit" and wm["evidence"][0]["verified"] == 1
    assert wm["evidence"][0]["sentence_ids"] == [1]
    assert "工作记忆容量有限" in wm["evidence"][0]["quote"]

    cl = by_name["认知负荷"]
    assert cl["origin"] == "inferred"
    assert cl["evidence"][0]["source"] == "inferred"

    zk = by_name["组块化"]
    assert zk["origin"] == "ai"
    assert zk["evidence"] == []

    # 声称 explicit 但没有命中引文 → 降级为 ai，并给出 warning
    xz = by_name["容量限制"]
    assert xz["origin"] == "ai"
    assert any("未在原文中命中" in w for w in out["warnings"])


def test_short_title_never_truncates_full_text(client):
    long_name = "这是一段非常非常长的完整题干内容包含三个小问的全部条件与数值并且远超二十个字"
    data = {"concepts": [{"short_title": long_name, "definition": "短解释"}], "relations": []}
    out = extraction.sanitize_chunk(data, "长标题", "knowledge", "")
    c = out["concepts"][0]
    assert len(c["name"]) <= extraction.MAX_NAME_CHARS
    assert c["full_text"] == long_name
    assert any("full_text" in w for w in out["warnings"])


# ---------------------------------------------------------------- 问题图分题分问校验


def test_validate_question_multi_subquestion_chains():
    payload = {
        "concepts": [
            {"name": "求sin值", "definition": "", "node_kind": "question", "full_text": "完整题干：求 sin 值"},
            {"name": "小问1", "definition": "", "node_kind": "question", "full_text": "小问1全文"},
            {"name": "小问2", "definition": "", "node_kind": "question", "full_text": "小问2全文"},
            {"name": "答案1", "definition": "", "node_kind": "answer", "full_text": "答案1全文"},
            {"name": "答案2", "definition": "", "node_kind": "answer", "full_text": "答案2全文"},
            {"name": "步骤1甲", "definition": "", "node_kind": "step"},
            {"name": "步骤1乙", "definition": "", "node_kind": "step"},
            {"name": "步骤2甲", "definition": "", "node_kind": "step"},
            {"name": "步骤2乙", "definition": "", "node_kind": "step"},
            {"name": "共享知识", "definition": "定义", "node_kind": "concept"},
            {"name": "无关知识", "definition": "定义", "node_kind": "concept"},
        ],
        "relations": [
            {"source": "小问1", "target": "答案1", "type": "has_answer"},
            {"source": "小问2", "target": "答案2", "type": "has_answer"},
            {"source": "小问1", "target": "步骤1甲", "type": "has_step"},
            {"source": "小问1", "target": "步骤1乙", "type": "has_step"},
            {"source": "小问2", "target": "步骤2甲", "type": "has_step"},
            {"source": "小问2", "target": "步骤2乙", "type": "has_step"},
            {"source": "步骤1甲", "target": "步骤1乙", "type": "step_next"},
            {"source": "步骤2甲", "target": "步骤2乙", "type": "step_next"},
            {"source": "步骤1甲", "target": "共享知识", "type": "step_uses"},
            {"source": "小问2", "target": "答案1", "type": "requires"},
            {"source": "步骤1甲", "target": "共享知识", "type": "requires"},
        ],
    }
    res = extraction.validate_question(payload)
    out = res["payload"]
    names = {c["name"] for c in out["concepts"]}
    assert "无关知识" in names and "共享知识" in names
    rels = [(r["source"], r["type"], r["target"]) for r in out["relations"]]
    # 每个小问各自一条 step_next 单链，不跨小问
    assert ("步骤1甲", "step_next", "步骤1乙") in rels
    assert ("步骤2甲", "step_next", "步骤2乙") in rels
    assert sum(1 for r in rels if r[1] == "step_next") == 2
    # 小问依赖允许 requires → answer
    assert ("小问2", "requires", "答案1") in rels
    assert ("步骤1甲", "requires", "共享知识") in rels
    # 无关知识只记质检问题，不删除
    rules = {(i["rule"], i["target"]) for i in out["quality_issues"]}
    assert ("question_unrelated", "concept:无关知识") in rules

    # 多余答案（没有对应小问）降级为知识概念
    p2 = {
        "concepts": [
            {"name": "小问甲", "node_kind": "question", "full_text": "甲"},
            {"name": "小问乙", "node_kind": "question", "full_text": "乙"},
            {"name": "答案甲", "node_kind": "answer", "full_text": "答甲"},
            {"name": "答案乙", "node_kind": "answer", "full_text": "答乙"},
            {"name": "多余答案", "node_kind": "answer", "full_text": "多余"},
        ],
        "relations": [
            {"source": "小问甲", "target": "答案甲", "type": "has_answer"},
            {"source": "小问乙", "target": "答案乙", "type": "has_answer"},
        ],
    }
    out2 = extraction.validate_question(p2)["payload"]
    extra = next(c for c in out2["concepts"] if c["name"] == "多余答案")
    assert extra["node_kind"] == "concept"

    # 缺答案的小问自动补答案
    p3 = {
        "concepts": [
            {"name": "小问甲", "node_kind": "question", "full_text": "甲"},
            {"name": "小问乙", "node_kind": "question", "full_text": "乙"},
            {"name": "答案甲", "node_kind": "answer", "full_text": "答甲"},
        ],
        "relations": [{"source": "小问甲", "target": "答案甲", "type": "has_answer"}],
    }
    out3 = extraction.validate_question(p3)["payload"]
    assert len([c for c in out3["concepts"] if c["node_kind"] == "answer"]) == 2
    assert sum(1 for r in out3["relations"] if r["type"] == "has_answer") == 2


def test_quality_check_and_localized_repair(client, monkeypatch):
    payload = {
        "concepts": [
            {"name": "这是一个超过二十个字限制的超长概念名称用来触发质检规则", "definition": "有解释"},
            {"name": "没有解释", "definition": ""},
        ],
        "relations": [],
    }
    issues = extraction.quality_check(payload, "knowledge")
    rules = {i["rule"] for i in issues}
    assert "name_too_long" in rules and "empty_definition" in rules
    assert all(i["target"] and i["allowed_actions"] for i in issues)

    seen = {}

    def fake_chat(messages, **kwargs):
        seen["kind"] = kwargs.get("kind")
        seen["user"] = "\n".join(m["content"] for m in messages if m["role"] == "user")
        return json.dumps({
            "concepts": [
                {"name": "超长概念", "definition": "有解释", "full_text": "这是一个超过二十个字限制的超长概念名称用来触发质检规则"},
                {"name": "没有解释", "definition": "补上的解释"},
            ],
            "relations": [],
        }, ensure_ascii=False)

    monkeypatch.setattr(llm, "chat", fake_chat)
    repaired = extraction.repair_payload(payload, issues, title="修复测试", graph_type="knowledge")
    assert seen["kind"] == "repair:knowledge"
    assert "name_too_long" in seen["user"] and "concept:没有解释" in seen["user"]
    assert repaired["repair"] == {"attempted": 1, "fixed": True}
    assert repaired["concepts"][0]["name"] == "超长概念"
    assert repaired["concepts"][1]["definition"] == "补上的解释"
    assert extraction.quality_check(repaired, "knowledge") == []


# ---------------------------------------------------------------- AI 编辑：提问 / 改图 / 撤销


def test_ai_ask_is_read_only(client):
    seed = _seed(client)
    mid = seed["map_id"]
    before = _graph(client, mid)
    res = client.post(f"/api/maps/{mid}/ai/chat", json={"message": "「工作记忆」是什么？"})
    assert res.status_code == 200
    body = res.json()
    assert body["mode"] == "ask"
    assert body["reply"] and "工作记忆" in body["reply"]
    assert body["actions"] == [] and body["edit_id"] is None
    after = _graph(client, mid)
    assert len(after["nodes"]) == len(before["nodes"]) and after["seq"] == before["seq"]
    # 对话已按图保存
    chats = client.get(f"/api/maps/{mid}/ai/chats").json()
    assert len(chats) == 1 and chats[0]["message_count"] == 2
    detail = client.get(f"/api/maps/{mid}/ai/chats/{chats[0]['id']}").json()
    assert [m["role"] for m in detail["messages"]] == ["user", "assistant"]


def test_ai_edit_add_concept_idempotent_version_and_undo(client):
    seed = _seed(client)
    mid = seed["map_id"]
    gid = seed["group"]["id"]
    before = _graph(client, mid)
    body = {"message": "添加概念「容量限制」到「基础」分组", "request_id": "req-add-1", "base_seq": before["seq"]}
    res = client.post(f"/api/maps/{mid}/ai/chat", json=body)
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["mode"] == "edit" and data["changed_count"] == 1 and data["edit_id"]
    assert data["actions"][0]["op"] == "add_concept"
    g = _graph(client, mid)
    node = next(n for n in g["nodes"] if n["name"] == "容量限制")
    assert node["group_id"] == gid and node["definition"]
    assert g["seq"] != before["seq"]
    # 自动 before_ai_edit 版本快照
    versions = client.get(f"/api/maps/{mid}/versions").json()
    vlist = versions["versions"] if isinstance(versions, dict) else versions
    assert any(v.get("reason") == "before_ai_edit" for v in vlist)

    # 同一 request_id 重发：幂等，不重复写入
    again = client.post(f"/api/maps/{mid}/ai/chat", json=body).json()
    assert again["edit_id"] == data["edit_id"] and again["changed_count"] == 1
    assert sum(1 for n in _graph(client, mid)["nodes"] if n["name"] == "容量限制") == 1

    # 一步撤销回到编辑前
    undo = client.post(f"/api/maps/{mid}/ai/undo", json={"edit_id": data["edit_id"]})
    assert undo.status_code == 200, undo.text
    g2 = _graph(client, mid)
    assert all(n["name"] != "容量限制" for n in g2["nodes"])
    assert len(g2["nodes"]) == len(before["nodes"])


def test_ai_edit_rename_group_relation_merge_and_mastery(client):
    seed = _seed(client)
    mid = seed["map_id"]
    a, b = seed["a"], seed["b"]

    r1 = client.post(f"/api/maps/{mid}/ai/chat", json={"message": "把「工作记忆」改名为「短时记忆」"}).json()
    assert r1["mode"] == "edit" and r1["changed_count"] == 1
    names = {n["id"]: n["name"] for n in _graph(client, mid)["nodes"]}
    assert names[a["id"]] == "短时记忆"

    r2 = client.post(f"/api/maps/{mid}/ai/chat", json={"message": "把「认知负荷」移到分组「进阶」"}).json()
    assert r2["changed_count"] == 1
    g = _graph(client, mid)
    node_b = next(n for n in g["nodes"] if n["id"] == b["id"])
    adv = next(x for x in g["groups"] if x["name"] == "进阶")
    assert node_b["group_id"] == adv["id"]

    r3 = client.post(f"/api/maps/{mid}/ai/chat", json={"message": "把「短时记忆」标记为已掌握"}).json()
    assert r3["changed_count"] == 1
    node_a = next(n for n in _graph(client, mid)["nodes"] if n["id"] == a["id"])
    assert node_a["mastery"] == "known"

    # 新增概念 + 与已有概念建立关系（同一批操作）
    r4 = client.post(f"/api/maps/{mid}/ai/chat",
                     json={"message": "添加概念「组块化」到「基础」分组，并把「组块化」连接到「短时记忆」"}).json()
    assert r4["changed_count"] == 2, r4
    g4 = _graph(client, mid)
    zk = next(n for n in g4["nodes"] if n["name"] == "组块化")
    with get_db() as conn:
        linked = conn.execute(
            "SELECT COUNT(*) FROM relations WHERE map_id = ? AND source_id = ? AND target_id = ? AND type = 'related'",
            (mid, zk["id"], a["id"]),
        ).fetchone()[0]
    assert linked == 1

    # 合并概念
    before_n = len(g4["nodes"])
    r5 = client.post(f"/api/maps/{mid}/ai/chat", json={"message": "把「组块化」和「短时记忆」合并"}).json()
    assert r5["changed_count"] == 1
    g5 = _graph(client, mid)
    assert len(g5["nodes"]) == before_n - 1
    assert all(n["name"] != "组块化" for n in g5["nodes"])

    # 删除概念
    r6 = client.post(f"/api/maps/{mid}/ai/chat", json={"message": "删除概念「认知负荷」"}).json()
    assert r6["changed_count"] == 1
    assert all(n["name"] != "认知负荷" for n in _graph(client, mid)["nodes"])


def test_ai_edit_invalid_batch_rolls_back(client):
    seed = _seed(client)
    mid = seed["map_id"]
    before = _graph(client, mid)
    versions_before = client.get(f"/api/maps/{mid}/versions").json()
    with pytest.raises(BadInput):
        ai_edit_service.apply_edit_batch(mid, [
            {"op": "add_concept", "name": "临时概念", "definition": "不应保留"},
            {"op": "delete_concept", "id": 999999},
        ])
    after = _graph(client, mid)
    assert len(after["nodes"]) == len(before["nodes"])
    assert all(n["name"] != "临时概念" for n in after["nodes"])
    assert after["seq"] == before["seq"]
    versions_after = client.get(f"/api/maps/{mid}/versions").json()
    assert len(versions_after.get("versions", [])) == len(versions_before.get("versions", []))
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM ai_edits WHERE map_id = ?", (mid,)).fetchone()[0] == 0


def test_ai_edit_preview_and_base_seq_conflict(client):
    seed = _seed(client)
    mid = seed["map_id"]
    before = _graph(client, mid)

    pv = client.post(f"/api/maps/{mid}/ai/chat",
                     json={"message": "添加概念「预览概念」到「基础」分组", "preview": True}).json()
    assert pv["preview"] is True and pv["edit_id"] is None and pv["changed_count"] == 1
    g = _graph(client, mid)
    assert all(n["name"] != "预览概念" for n in g["nodes"]) and g["seq"] == before["seq"]

    bad = client.post(f"/api/maps/{mid}/ai/chat",
                      json={"message": "添加概念「冲突概念」到「基础」分组", "base_seq": before["seq"] - 1})
    assert bad.status_code == 409
    assert all(n["name"] != "冲突概念" for n in _graph(client, mid)["nodes"])

    bad_reasoning = client.post(f"/api/maps/{mid}/ai/chat", json={"message": "你好", "reasoning": "ultra"})
    assert bad_reasoning.status_code == 400


def test_ai_edit_regenerate_op_creates_import(client):
    seed = _seed(client)
    mid = seed["map_id"]
    with get_db() as conn:
        cur = conn.execute(
            "INSERT INTO documents(title, filename, raw_text, status, created_at) VALUES (?, ?, ?, 'confirmed', ?)",
            ("来源资料", "src.txt", "工作记忆容量有限。认知负荷分为三类。", "2026-01-01T00:00:00"),
        )
        conn.execute("INSERT INTO map_documents(map_id, document_id, added_at) VALUES (?, ?, ?)",
                     (mid, int(cur.lastrowid), "2026-01-01T00:00:00"))
    before = _graph(client, mid)
    res = client.post(f"/api/maps/{mid}/ai/chat", json={"message": "请重新生成这张图"})
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["import_id"]
    assert any(a["op"] == "regenerate" for a in data["actions"])
    # 图本身在审阅确认前不变
    assert len(_graph(client, mid)["nodes"]) == len(before["nodes"])
    imp = client.get(f"/api/imports/{data['import_id']}")
    assert imp.status_code == 200


def test_ai_chat_stream_ask_and_edit(client):
    seed = _seed(client)
    mid = seed["map_id"]
    ask = client.post(f"/api/maps/{mid}/ai/chat/stream", json={"message": "「工作记忆」是什么？"})
    assert ask.status_code == 200
    assert ask.headers["content-type"].startswith("text/event-stream")
    types = _sse_types(ask)
    assert types[0] == "start" and "delta" in types and types[-1] == "done"
    done = _sse_events(ask)[-1]
    assert done["mode"] == "ask" and "工作记忆" in done["reply"]

    edit = client.post(f"/api/maps/{mid}/ai/chat/stream", json={"message": "把「工作记忆」标记为已掌握"})
    assert edit.status_code == 200
    etypes = _sse_types(edit)
    assert etypes == ["start", "actions", "done"]
    events = _sse_events(edit)
    assert events[1]["changed_count"] == 1 and events[2]["edit_id"]
    node = next(n for n in _graph(client, mid)["nodes"] if n["name"] == "工作记忆")
    assert node["mastery"] == "known"

    empty = client.post(f"/api/maps/{mid}/ai/chat/stream", json={"message": "   "})
    assert empty.status_code == 400
    missing = client.post("/api/maps/99999/ai/chat/stream", json={"message": "你好"})
    assert missing.status_code == 404


def test_ai_chats_crud(client):
    seed = _seed(client)
    mid = seed["map_id"]
    c = client.post(f"/api/maps/{mid}/ai/chats", json={"title": "我的对话"}).json()
    assert c["title"] == "我的对话"
    assert any(x["id"] == c["id"] for x in client.get(f"/api/maps/{mid}/ai/chats").json())
    got = client.get(f"/api/maps/{mid}/ai/chats/{c['id']}").json()
    assert got["messages"] == []
    assert client.delete(f"/api/maps/{mid}/ai/chats/{c['id']}").json()["deleted"] is True
    assert client.get(f"/api/maps/{mid}/ai/chats/{c['id']}").status_code == 404
    # 不存在的图
    assert client.post("/api/maps/99999/ai/chats", json={"title": "x"}).status_code == 404


# ---------------------------------------------------------------- v0.8：审阅建议勾选 + AI 聚焦查看范围


def test_consolidation_exposes_structured_remove_suggestions(client):
    """整合建议（移除枝节 / 与解题无关知识）同时给出结构化 review_suggestions，供审阅页勾选移除。"""
    payload = {
        "concepts": [
            {"name": "主干甲", "definition": "", "context": "", "node_kind": "concept"},
            {"name": "枝节乙", "definition": "", "context": "", "node_kind": "concept"},
            {"name": "无关丙", "definition": "", "context": "", "node_kind": "concept"},
        ],
        "relations": [], "groups": [], "warnings": [],
    }
    out = extraction.apply_consolidation(payload, {"drop_branches": ["枝节乙"]}, "course")
    assert out["review_suggestions"] == [{
        "kind": "drop_branches", "title": "整合建议移除枝节",
        "note": "整合建议移除枝节（未自动删除，请审阅）：枝节乙",
        "names": ["枝节乙"],
    }]
    assert any("整合建议移除枝节" in w for w in out["warnings"])
    assert all(c["name"] != "枝节乙" or c["name"] == "枝节乙" for c in out["concepts"])  # 不自动删除
    assert len(out["concepts"]) == 3

    out2 = extraction.apply_consolidation(payload, {"remove_unrelated": ["c3"]}, "question")
    assert out2["review_suggestions"] == [{
        "kind": "remove_unrelated", "title": "整合建议移除与解题无关的知识",
        "note": "整合建议移除与解题无关的知识（未自动删除，请审阅）：无关丙",
        "names": ["无关丙"],
    }]
    assert len(out2["concepts"]) == 3


def _ai_chain(client):
    seed = _seed(client)
    mid = seed["map_id"]
    a, b = seed["a"], seed["b"]
    c = client.post(f"/api/maps/{mid}/concepts", json={"name": "组块化", "definition": "把零散信息合并为组块"}).json()
    d = client.post(f"/api/maps/{mid}/concepts", json={"name": "长时记忆", "definition": "长期存储"}).json()
    e = client.post(f"/api/maps/{mid}/concepts", json={"name": "无关概念", "definition": "和焦点没有连接"}).json()
    r_bc = client.post(f"/api/maps/{mid}/relations",
                       json={"source_id": b["id"], "target_id": c["id"], "type": "causal"}).json()
    r_cd = client.post(f"/api/maps/{mid}/relations",
                       json={"source_id": c["id"], "target_id": d["id"], "type": "related"}).json()
    return {"map_id": mid, "a": a, "b": b, "c": c, "d": d, "e": e, "r_bc": r_bc, "r_cd": r_cd}


def test_ai_focus_default_scope_and_explore_adjacent(client, monkeypatch):
    seed = _ai_chain(client)
    mid, a, b, c, d, e = seed["map_id"], seed["a"], seed["b"], seed["c"], seed["d"], seed["e"]
    before = _graph(client, mid)
    asks: list[str] = []
    orig_chat = llm.chat

    def spy(messages, **kw):
        if kw.get("kind") == "ai_ask":
            asks.append("\n".join(str(m.get("content") or "") for m in messages))
        return orig_chat(messages, **kw)

    monkeypatch.setattr(llm, "chat", spy)

    # 1) 选中概念后默认只读：焦点概念 + 直接相邻概念（不含二级 / 无关概念）
    body = client.post(f"/api/maps/{mid}/ai/chat",
                       json={"message": "「工作记忆」是什么？", "focus_concept_id": a["id"]}).json()
    assert body["mode"] == "ask" and body["focus_id"] == a["id"]
    assert body["concept_ids"] == sorted([a["id"], b["id"]])
    assert body["explore_steps"] == []
    sent = asks[-1]
    assert "工作记忆" in sent and "认知负荷" in sent
    assert "用户当前选中的概念：[c%d] 工作记忆" % a["id"] in sent
    assert "把零散信息合并为组块" not in sent and "长期存储" not in sent and "无关概念" not in sent
    chats = client.get(f"/api/maps/{mid}/ai/chats").json()
    detail = client.get(f"/api/maps/{mid}/ai/chats/{chats[0]['id']}").json()
    meta = detail["messages"][-1]["actions"]
    assert meta["mode"] == "ask" and meta["concept_ids"] == sorted([a["id"], b["id"]]) and meta["explore_trace"] == []

    # 2) AI 按需查看相邻概念：查看「组块化」时同时选中它相邻的「长时记忆」
    body2 = client.post(f"/api/maps/{mid}/ai/chat",
                        json={"message": "继续查看相关概念，看看还有什么相关", "focus_concept_id": a["id"]}).json()
    assert body2["mode"] == "ask" and len(body2["explore_steps"]) == 1
    trace_msg = body2["explore_steps"][0]
    assert "组块化" in trace_msg and "长时记忆" in trace_msg
    assert body2["concept_ids"] == sorted([a["id"], b["id"], c["id"], d["id"]])
    sent2 = asks[-1]
    assert "把零散信息合并为组块" in sent2 and "长期存储" in sent2 and "无关概念" not in sent2
    chats = client.get(f"/api/maps/{mid}/ai/chats").json()
    detail = client.get(f"/api/maps/{mid}/ai/chats/{chats[0]['id']}").json()
    meta2 = detail["messages"][-1]["actions"]
    assert meta2["concept_ids"] == sorted([a["id"], b["id"], c["id"], d["id"]])
    assert len(meta2["explore_trace"]) == 1 and "组块化" in meta2["explore_trace"][0]
    # 只读提问不改图
    after = _graph(client, mid)
    assert len(after["nodes"]) == len(before["nodes"]) and after["seq"] == before["seq"]

    # 3) 流式：start 先带初始范围（焦点+相邻），explore 事件携带扩展后的范围，done 带最终范围与过程
    resp = client.post(f"/api/maps/{mid}/ai/chat/stream",
                       json={"message": "继续查看相连的概念", "focus_concept_id": a["id"]})
    assert resp.status_code == 200
    types = _sse_types(resp)
    assert types[0] == "start" and "explore" in types and "delta" in types and types[-1] == "done"
    events = _sse_events(resp)
    start = events[0]
    assert start["concept_ids"] == sorted([a["id"], b["id"]])
    exp = next(x for x in events if x["type"] == "explore")
    assert exp["concept_ids"] == sorted([a["id"], b["id"], c["id"], d["id"]])
    assert "组块化" in exp["message"]
    done = events[-1]
    assert done["concept_ids"] == sorted([a["id"], b["id"], c["id"], d["id"]])
    assert len(done["explore_trace"]) == 1
    assert e["id"] not in done["concept_ids"]


def test_ai_focus_multi_round_explore(client, monkeypatch):
    """真实模型可连续多轮扩展：第 1 轮查看 C 同时拉入 C 的邻居 D，第 2 轮再查看 D 的邻居 E。"""
    seed = _seed(client)
    mid, a, b = seed["map_id"], seed["a"], seed["b"]
    c = client.post(f"/api/maps/{mid}/concepts", json={"name": "二级概念", "definition": "二级"}).json()
    d = client.post(f"/api/maps/{mid}/concepts", json={"name": "三级概念", "definition": "三级"}).json()
    e = client.post(f"/api/maps/{mid}/concepts", json={"name": "四级概念", "definition": "四级"}).json()
    client.post(f"/api/maps/{mid}/relations", json={"source_id": b["id"], "target_id": c["id"], "type": "causal"})
    client.post(f"/api/maps/{mid}/relations", json={"source_id": c["id"], "target_id": d["id"], "type": "derives"})
    client.post(f"/api/maps/{mid}/relations", json={"source_id": d["id"], "target_id": e["id"], "type": "is_a"})

    rounds = {"n": 0}
    prompts: list[str] = []

    def fake_chat(messages, **kw):
        kind = kw.get("kind")
        if kind == "ai_explore":
            rounds["n"] += 1
            prompts.append(messages[-1]["content"])
            if rounds["n"] == 1:
                return json.dumps({"explore": ["二级概念"], "reason": "先看直接相关的二级"}, ensure_ascii=False)
            if rounds["n"] == 2:
                # 此时二级、三级已在范围里；再请模型查看「四级概念」
                return json.dumps({"explore": ["四级概念"], "reason": "继续向前看一层"}, ensure_ascii=False)
            return json.dumps({"explore": [], "reason": "足够回答"}, ensure_ascii=False)
        if kind == "ai_ask":
            return "基于扩展后的查看范围回答。"
        raise AssertionError(f"unexpected kind {kind}")

    monkeypatch.setattr(llm, "chat", fake_chat)
    body = client.post(f"/api/maps/{mid}/ai/chat",
                       json={"message": "顺着关联继续看，解释整条链", "focus_concept_id": a["id"]}).json()
    assert body["mode"] == "ask"
    assert len(body["explore_steps"]) == 2
    assert "二级概念" in body["explore_steps"][0] and "三级概念" in body["explore_steps"][0]
    assert "四级概念" in body["explore_steps"][1]
    assert body["concept_ids"] == sorted([a["id"], b["id"], c["id"], d["id"], e["id"]])
    assert rounds["n"] == 3
    # 第二轮提示里应已包含第一轮新拉进来的概念
    assert "二级概念" in prompts[1] and "三级概念" in prompts[1]
    assert "四级概念" in prompts[2] or "四级概念" in prompts[1]


def test_parse_json_object_preserves_latex_single_backslashes():
    """模型 JSON 里的单反斜杠 LaTeX 不应被 \\f、\\t、\\n 等控制字符转义吞掉。"""
    raw = r"""{"gist":"公式 $f(x)=x \frac{f(x)}{x}$","steps":[{"title":"t","body":"$\alpha+\beta\neq\gamma$、$\textbf{R}$、$\tau+\theta+\nabla$"}],"caveat":"$\sqrt{2}\le 2$"}"""
    obj = llm.parse_json_object(raw)
    assert obj["gist"] == r"公式 $f(x)=x \frac{f(x)}{x}$"
    assert obj["steps"][0]["body"] == r"$\alpha+\beta\neq\gamma$、$\textbf{R}$、$\tau+\theta+\nabla$"
    assert obj["caveat"] == r"$\sqrt{2}\le 2$"
    # 已正确转义的 JSON 反斜杠、真正的换行/制表符、引号都要保持原样
    good = json.dumps({"body": "第一行\n第二行\t$\\frac{1}{2}$ 引号 \"ok\""}, ensure_ascii=False)
    obj2 = llm.parse_json_object(good)
    assert obj2["body"] == "第一行\n第二行\t$\\frac{1}{2}$ 引号 \"ok\""


def test_cached_thought_chain_repairs_legacy_latex_controls():
    """旧缓存里已被转成换页/退格/制表符的 LaTeX，在读取时恢复为公式。"""
    from app import chain_service

    legacy_obj = {
        "gist": "旧缓存",
        "steps": [{
            "title": "推导",
            "body": "$f(x) = x \x0crac{f(x)}{x}$，$-\x0crac{1}{2}x$，在 $\x08oldsymbol{R}$ 上，$f(\text{某表达式})$，$\tau$",
        }],
        "caveat": "边界",
    }
    legacy_content = json.dumps(legacy_obj, ensure_ascii=False)  # 缓存序列化后与模型误写单反斜杠的 JSON 相同
    chain = chain_service._safe_chain(legacy_content)
    body = chain["steps"][0]["body"]
    assert r"\frac{f(x)}{x}" in body and r"-\frac{1}{2}x" in body
    assert r"\boldsymbol{R}" in body and r"\text{某表达式}" in body and r"\tau" in body
    assert not any(ch in body for ch in ("\x0c", "\x08", "\t"))
