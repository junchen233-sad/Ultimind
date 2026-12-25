"""新问题图结构测试：题干组 / 题干条件 / 直线步骤链 / 派生条件 / 小概念同步 / 专属思维链提示。"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="ultimind-v10-")
os.environ.setdefault("ULTIMIND_MOCK", "1")
os.environ.setdefault("ULTIMIND_DB", str(Path(_TMP) / "v10.db"))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import chain_service, extraction  # noqa: E402
from app.db import init_db  # noqa: E402
from app.main import app  # noqa: E402


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("ULTIMIND_DB", str(tmp_path / "ultimind-v10.db"))
    monkeypatch.setenv("ULTIMIND_MOCK", "1")
    init_db()
    with TestClient(app) as tc:
        yield tc


SIN_TEXT = (
    "题目：求极限 lim(x→0) sin x / x。\n"
    "解答：判断为 0/0 型未定式；由单位圆中的几何不等式和夹逼定理推出 sin x / x 的极限为 1，这里 x 用弧度制度量。\n"
    "答案：1。\n"
)


def test_mock_question_extraction_builds_new_structure(monkeypatch):
    monkeypatch.setenv("ULTIMIND_MOCK", "1")
    payload = extraction.extract_question_document("求极限sinx比x", SIN_TEXT)
    by_kind: dict[str, list[dict]] = {}
    for c in payload["concepts"]:
        by_kind.setdefault(c["node_kind"], []).append(c)
    assert len(by_kind.get("stem_group", [])) == 1
    assert len(by_kind.get("question", [])) == 1
    assert len(by_kind.get("answer", [])) == 1
    hidden_conds = [c for c in by_kind.get("condition", []) if c.get("display") == "hidden"]
    visible_conds = [c for c in by_kind.get("condition", []) if c.get("display") != "hidden"]
    assert len(hidden_conds) == 2 and len(visible_conds) == 1

    rels = payload["relations"]
    types = {r["type"] for r in rels}
    assert "has_answer" not in types
    assert "contains_question" in types
    has_step = [r for r in rels if r["type"] == "has_step"]
    assert len(has_step) == 1  # 关键步骤只连问题到第一步
    step_next = [r for r in rels if r["type"] == "step_next"]
    # 主步骤链（3 步）+ 最后一步 → 答案，共 3 条下一步骤
    assert len(step_next) == 3
    answer_name = by_kind["answer"][0]["name"]
    assert any(r["target"] == answer_name for r in step_next)
    assert all(r["source"] != by_kind["question"][0]["name"] for r in step_next)
    derives = [r for r in rels if r["type"] == "derives"]
    assert len(derives) == 2
    assert {r["source"] for r in derives} == {c["name"] for c in hidden_conds}
    assert all(r["target"] == visible_conds[0]["name"] for r in derives)
    assert not payload.get("quality_issues")


def test_import_confirm_syncs_question_smalls_and_stem_conditions(client):
    r = client.post("/api/imports/text", json={
        "title": "求极限sinx比x", "text": SIN_TEXT, "new_map_title": "新问题图",
        "graph_type": "question", "learner_profile": {"known": "高中", "goal": "理解", "detail": "标准"},
    })
    assert r.status_code == 200, r.text
    imp_id = r.json()["import_id"]
    b = client.get(f"/api/imports/{imp_id}").json()
    assert b["status"] == "awaiting_review", b
    # 审阅里已经带题干组/隐藏条件
    kinds = {c.get("node_kind") for c in b["concepts"]}
    assert {"stem_group", "condition", "question", "answer", "step"} <= kinds
    # 默认全选入库
    res = client.post(f"/api/imports/{imp_id}/confirm", json={
        "concepts": b["concepts"], "relations": b["relations"],
    })
    assert res.status_code == 200, res.text
    data = res.json()
    assert data.get("map_id")
    mid = data["map_id"]

    g = client.get(f"/api/maps/{mid}/graph").json()
    by_kind: dict[str, list[dict]] = {}
    for n in g["nodes"]:
        by_kind.setdefault(n["node_kind"], []).append(n)
    sg = by_kind["stem_group"][0]
    q = by_kind["question"][0]
    answer = by_kind["answer"][0]
    hidden = [n for n in by_kind["condition"] if n["display"] == "hidden"]
    visible_cond = [n for n in by_kind["condition"] if n["display"] == "normal"]
    smalls = [n for n in g["nodes"] if n["display"] == "small"]
    assert len(hidden) == 2 and len(visible_cond) == 1
    assert len(smalls) == 4  # 2 个主步骤直接条件 + 推导步骤 2 个隐藏条件
    assert all(n.get("stem_group_id") == sg["id"] for n in hidden + smalls)

    edges = g["edges"]
    assert any(e["type"] == "contains_question" and e["source"] == sg["id"] and e["target"] == q["id"] for e in edges)
    assert not any(e["type"] == "has_answer" for e in edges)
    has_step = [e for e in edges if e["type"] == "has_step"]
    assert len(has_step) == 1 and has_step[0]["source"] == q["id"]
    first_step = has_step[0]["target"]
    step_next = [e for e in edges if e["type"] == "step_next"]
    assert any(e["target"] == answer["id"] for e in step_next)
    assert any(e["type"] == "step_uses" and e["source"] == first_step and e["target"] in {s["id"] for s in smalls} for e in edges)
    assert any(e["type"] == "step_uses" and e["target"] == visible_cond[0]["id"] for e in edges)
    # 推导步骤在非主链上，其小概念 key 以 qh: 开头
    qh = [n for n in smalls if str(n["auto_key"]).startswith("qh:")]
    qs = [n for n in smalls if str(n["auto_key"]).startswith("qs:")]
    assert len(qh) == 2 and len(qs) == 2

    detail = client.get(f"/api/concepts/{sg['id']}").json()
    assert len(detail["conditions"]) == 2
    cond_texts = {c["text"] for c in detail["conditions"]}
    assert "x→0" in cond_texts and "x 用弧度制度量" in cond_texts
    assert all(any(rel["type"] == "derives" for rel in c["relations"]) for c in detail["conditions"])
    assert detail["related"] == []
    # 小概念点击要用的 stem_group_id 与条件条目实体一致（详情接口同样返回 stem_group_id）
    base_by_entity = {c["entity_id"]: c for c in detail["conditions"]}
    for sm in smalls:
        assert sm["entity_id"] in base_by_entity
        sm_detail = client.get(f"/api/concepts/{sm['id']}").json()
        assert sm_detail.get("stem_group_id") == sg["id"]


def test_relation_chain_prompts_specialize_by_node_kind():
    def brief(name, kind):
        return {"name": name, "definition": "定义", "context": "", "full_text": "完整内容", "node_kind": kind}

    rel = {"type": "step_next", "explanation": ""}
    p = chain_service._thought_chain_prompt(rel, brief("步骤甲", "step"), brief("步骤乙", "step"), {"label": "下一步"})
    assert "为什么能想到下一步" in p and "gist" in p and "caveat" in p
    # 最后一步 → 答案沿用通用提示（不算下一步骤专属）
    p_answer = chain_service._thought_chain_prompt(rel, brief("步骤乙", "step"), brief("答案", "answer"), {"label": "下一步"})
    assert "为什么能想到下一步" not in p_answer
    p_use = chain_service._thought_chain_prompt({"type": "step_uses", "explanation": ""},
                                               brief("步骤甲", "step"), brief("条件甲", "condition"), {"label": "用到条件"})
    assert "为什么由这个条件想到这一步" in p_use
    p_derive = chain_service._thought_chain_prompt({"type": "derives", "explanation": ""},
                                                  brief("条件甲", "condition"), brief("条件乙", "condition"), {"label": "推导"})
    assert "为什么能由这个条件看出或推出那个条件" in p_derive
    p_generic = chain_service._thought_chain_prompt({"type": "requires", "explanation": ""},
                                                   brief("甲", "concept"), brief("乙", "concept"), {"label": "前置"})
    assert "两端各自在说什么" in p_generic


def test_specialized_chain_prompts_dispatch_in_mock(monkeypatch):
    """专属提示不含旧标记句，mock 仍需识别为思维链请求并返回 gist / steps / caveat。"""
    import json as _json

    from app import mock_llm

    monkeypatch.setenv("ULTIMIND_MOCK", "1")

    def brief(name, kind):
        return {"name": name, "definition": "定义", "context": "", "full_text": "完整内容", "node_kind": kind}

    cases = [
        ({"type": "step_next", "explanation": "按顺序"}, brief("步骤甲", "step"), brief("步骤乙", "step"), {"label": "下一步"}),
        ({"type": "step_uses", "explanation": "用到条件"}, brief("步骤甲", "step"), brief("条件甲", "condition"), {"label": "用到条件"}),
        ({"type": "derives", "explanation": "由它推出"}, brief("条件甲", "condition"), brief("条件乙", "condition"), {"label": "推导"}),
    ]
    for rel, src, tgt, meta in cases:
        prompt = chain_service._thought_chain_prompt(rel, src, tgt, meta)
        assert "请展开这条关系的思维链" not in prompt
        raw = mock_llm.chat([
            {"role": "system", "content": chain_service.THOUGHT_CHAIN_SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ])
        data = _json.loads(raw)
        assert data["gist"] and isinstance(data["steps"], list) and len(data["steps"]) >= 1 and data["caveat"]
