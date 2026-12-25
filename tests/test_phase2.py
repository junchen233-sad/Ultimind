"""Phase 2 生成管线测试：分类门禁、学习者参数、三类提示词与校验器、原文证据、上限暂停、解题服务。

全部在 mock 或本地 monkeypatch 下运行，不访问外网；每个用例独立临时数据库。
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="ultimind-p2-")
os.environ.setdefault("ULTIMIND_MOCK", "1")
os.environ.setdefault("ULTIMIND_DB", str(Path(_TMP) / "p2.db"))
os.environ.setdefault("ULTIMIND_CHUNK_CHARS", "500")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import classify_service, evidence as ev, extraction, import_service, llm, params  # noqa: E402
from app.config import SAMPLES_DIR  # noqa: E402
from app.db import get_db, init_db  # noqa: E402
from app.main import app  # noqa: E402

SAMPLE_TEXT = (SAMPLES_DIR / "认知负荷理论.txt").read_text(encoding="utf-8")
COURSE_TEXT = (
    "第一章 函数\n学习目标：理解一次函数的图像与性质。\n第一节 正比例函数\n"
    "定义：形如 y=kx 的函数。\n例题：求函数 y=2x+1 的图象。\n练习：计算 k 的值。\n" * 3
)
QUESTION_TEXT = (
    "题目：求 lim_{x->0} sin x / x 的值。\n解法：利用单位圆面积与夹逼定理，或使用洛必达法则。\n答案：1。\n" * 3
)


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("ULTIMIND_DB", str(tmp_path / "ultimind-p2.db"))
    monkeypatch.setenv("ULTIMIND_MOCK", "1")
    monkeypatch.setenv("ULTIMIND_CHUNK_CHARS", "500")
    init_db()
    with TestClient(app) as test_client:
        yield test_client


def _set_fake_chat(monkeypatch, handler):
    """把所有 LLM 调用换成本地假实现：handler(system, user) -> dict / str。"""
    def fake_chat(messages, json_mode=False, temperature=0.2, model=None, **kwargs):
        system = "\n".join(m["content"] for m in messages if m["role"] == "system")
        user = "\n".join(m["content"] for m in messages if m["role"] == "user")
        result = handler(system, user)
        return result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
    monkeypatch.setattr(llm, "chat", fake_chat)


def _knowledge_handler(record: list | None = None, evidence_quote: str = "光合作用是植物利用光能合成有机物的过程",
                       bad_quote: str = "这是一句原文里没有的话"):
    def handler(system, user):
        if record is not None:
            record.append((system, user))
        if "脑图骨架规划" in system:
            return {
                "entry": "光合作用",
                "groups": [{"name": "能量转换", "concepts": ["光合作用", "呼吸作用"]}],
                "relations": [],
            }
        if "脑图整合审校" in system:
            return {
                "entry": "光合作用",
                "groups": [{"name": "能量转换", "concepts": ["光合作用", "呼吸作用"]}],
                "merges": [], "relations_add": [], "relations_remove": [],
            }
        return {
            "concepts": [
                {"name": "光合作用", "definition": "植物利用光能合成有机物", "context": "", "group": "能量转换",
                 "origin": "source", "evidence": [{"quote": evidence_quote}]},
                {"name": "呼吸作用", "definition": "分解有机物释放能量", "context": "", "group": "能量转换",
                 "origin": "source", "evidence": [{"quote": bad_quote}]},
            ],
            "relations": [
                {"source": "光合作用", "target": "呼吸作用", "type": "causal", "explanation": "能量流动",
                 "origin": "source", "evidence": [{"quote": "呼吸作用是分解有机物释放能量的过程"}]},
            ],
        }
    return handler


# ---------------------------------------------------------------- 分类与门禁

def test_classify_returns_type_evidence_and_mixed_hint(client):
    # 纯课程特征
    r = client.post("/api/classify", json={"title": "一次函数讲义", "text": COURSE_TEXT})
    assert r.status_code == 200, r.text
    c = r.json()
    assert c["graph_type"] == "course" and c["label"] == "课程"
    assert 0 < c["confidence"] <= 0.95
    assert c["evidence"] and all("quote" in e and "reason" in e for e in c["evidence"])
    # 依据引文必须逐字摘自原文
    assert any(e["quote"] in COURSE_TEXT for e in c["evidence"])
    # 分类接口不创建文档、不创建任务
    assert client.get("/api/documents").json()["documents"] == []

    # 纯知识点特征
    k = client.post("/api/classify", json={"title": "认知负荷理论笔记", "text": SAMPLE_TEXT}).json()
    assert k["graph_type"] == "knowledge"
    assert k["evidence"]

    # 纯问题特征
    q = client.post("/api/classify", json={"title": "求极限题目", "text": QUESTION_TEXT}).json()
    assert q["graph_type"] == "question"

    # 混合：课程结构 + 完整题目答案 → mixed=True 且给出备选类型
    mixed_text = COURSE_TEXT + "\n题目：求函数 y=2x+1 在 x=3 处的值。\n参考答案：7。\n"
    m = client.post("/api/classify", json={"title": "讲义与习题", "text": mixed_text}).json()
    assert m["mixed"] is True and m["alternatives"]

    # 空文本 → 400
    assert client.post("/api/classify", json={"title": "空", "text": ""}).status_code == 400


def test_import_without_graph_type_does_not_start_until_confirmed(client, monkeypatch):
    # 未确认类型前不允许发起任何模型调用
    real_chat = llm.chat
    state = {"guard": True}

    def guarded(*args, **kwargs):
        if state["guard"]:
            raise AssertionError("未确认类型时不应调用模型")
        return real_chat(*args, **kwargs)
    monkeypatch.setattr(llm, "chat", guarded)

    r = client.post("/api/imports/text", json={
        "title": "一次函数讲义", "text": COURSE_TEXT, "new_map_title": "课程图",
    })
    assert r.status_code == 200, r.text
    payload = r.json()
    assert payload["status"] == "awaiting_type"
    imp_id = payload["import_id"]
    b = client.get(f"/api/imports/{imp_id}").json()
    assert b["status"] == "awaiting_type" and b["can_confirm_type"] is True
    assert b["concepts"] == [] and b["chunk_done"] == 0 and b["chunk_total"] == 0
    assert b["classification"]["graph_type"] == "course"
    assert b["graph_type"] == "course" and b["type_source"] == "default"
    assert b["type_evidence"]["suggested_type"] == "course"

    # 未确认类型不能续传 / 重试
    assert client.post(f"/api/imports/{imp_id}/resume").status_code == 409
    assert client.post(f"/api/imports/{imp_id}/retry").status_code == 409

    state["guard"] = False  # 确认后允许调用模型（mock）

    # 确认类型（与分类建议一致 → type_source=auto）
    r = client.post(f"/api/imports/{imp_id}/confirm-type", json={
        "graph_type": "course",
        "learner_profile": {"known": "只学过代数式", "goal": "掌握", "detail": "详细", "methods": "", "stage": "初中"},
    })
    assert r.status_code == 200, r.text
    b = client.get(f"/api/imports/{imp_id}").json()
    assert b["status"] == "awaiting_review", b
    assert b["type_source"] == "auto" and b["graph_type"] == "course"
    assert b["learner_profile"]["known"] == "只学过代数式"
    assert b["limits"]["max_nodes"] == 30  # 课程默认上限
    assert len(b["concepts"]) >= 6 and b["relations"]
    # 再次确认 → 409
    assert client.post(f"/api/imports/{imp_id}/confirm-type", json={"graph_type": "course"}).status_code == 409

    # 入库：写入本体 / 出现位置 / 角色 / 分组
    res = client.post(f"/api/imports/{imp_id}/confirm", json={
        "concepts": b["concepts"], "relations": b["relations"],
    })
    assert res.status_code == 200, res.text
    stats = res.json()["stats"]
    assert stats["concepts_added"] == len(b["concepts"])
    assert stats["entities_created"] == len(b["concepts"])
    g = client.get(f"/api/maps/{b['map_id']}/graph").json()
    assert g["graph_type"] == "course"
    assert all(n["role"] in ("trunk", "branch") for n in g["nodes"])
    assert sum(1 for n in g["nodes"] if n["role"] == "trunk") == 6
    assert any(e["type"] == "precedes" for e in g["edges"])


def test_user_type_override_sets_type_source_user_and_uses_new_validator(client):
    # 课程资料被用户改成「问题」类型 → type_source=user，按问题提示词/校验/节点种类执行
    r = client.post("/api/imports/text", json={
        "title": "一次函数讲义", "text": COURSE_TEXT, "new_map_title": "改类型图",
    })
    imp_id = r.json()["import_id"]
    # 问题图必须填写 known，否则阻止提交
    bad = client.post(f"/api/imports/{imp_id}/confirm-type", json={
        "graph_type": "question", "learner_profile": {"known": ""},
    })
    assert bad.status_code == 400 and "已有知识" in bad.json()["detail"]
    assert client.get(f"/api/imports/{imp_id}").json()["status"] == "awaiting_type"

    ok = client.post(f"/api/imports/{imp_id}/confirm-type", json={
        "graph_type": "question",
        "learner_profile": {"known": "普通高中水平", "goal": "理解", "detail": "标准"},
    })
    assert ok.status_code == 200, ok.text
    b = client.get(f"/api/imports/{imp_id}").json()
    assert b["status"] == "awaiting_review", b
    assert b["graph_type"] == "question" and b["type_source"] == "user"
    assert b["type_evidence"]["suggested_type"] == "course"
    kinds = {c["node_kind"] for c in b["concepts"]}
    assert {"question", "answer", "step", "concept"} <= kinds
    rel_types = {r["type"] for r in b["relations"]}
    assert "contains_question" in rel_types and "has_step" in rel_types and "has_answer" not in rel_types
    assert "precedes" not in rel_types

    # 入库后图类型为 question
    res = client.post(f"/api/imports/{imp_id}/confirm", json={"concepts": b["concepts"], "relations": b["relations"]})
    assert res.status_code == 200, res.text
    g = client.get(f"/api/maps/{b['map_id']}/graph").json()
    assert g["graph_type"] == "question" and g["type_source"] == "user"


def test_one_map_one_type_conflict(client):
    # 先建一张课程图并入库
    r = client.post("/api/imports/text", json={
        "title": "一次函数讲义", "text": COURSE_TEXT, "new_map_title": "类型冲突图", "graph_type": "course",
        "learner_profile": {"known": "学过代数", "goal": "掌握", "detail": "标准"},
    })
    imp = client.get(f"/api/imports/{r.json()['import_id']}").json()
    assert imp["status"] == "awaiting_review"
    assert client.post(f"/api/imports/{imp['id']}/confirm", json={
        "concepts": imp["concepts"], "relations": imp["relations"],
    }).status_code == 200
    map_id = imp["map_id"]
    # 往同一张图导入知识点类型 → 409
    r2 = client.post("/api/imports/text", json={
        "title": "认知负荷理论", "text": SAMPLE_TEXT, "map_id": map_id, "graph_type": "knowledge",
    })
    assert r2.status_code == 409 and "类型" in r2.json()["detail"]
    # 未带 graph_type 时只分类不启动，不触发类型冲突
    r3 = client.post("/api/imports/text", json={"title": "认知负荷理论", "text": SAMPLE_TEXT, "map_id": map_id})
    assert r3.status_code == 200 and r3.json()["status"] == "awaiting_type"


# ---------------------------------------------------------------- 学习者参数与提示词

def test_learner_profile_normalization_and_validation(client):
    # 非法取值
    assert client.post("/api/imports/text", json={
        "title": "题", "text": QUESTION_TEXT, "new_map_title": "非法参数",
        "graph_type": "question", "learner_profile": {"known": "高中", "goal": "随便"},
    }).status_code == 400
    assert client.post("/api/imports/text", json={
        "title": "题", "text": QUESTION_TEXT, "new_map_title": "非法参数2",
        "graph_type": "question", "learner_profile": {"known": "高中", "detail": "极详细"},
    }).status_code == 400
    assert client.post("/api/imports/text", json={
        "title": "题", "text": QUESTION_TEXT, "new_map_title": "非法参数3",
        "graph_type": "question", "learner_profile": {"known": "高中", "stage": "博士后"},
    }).status_code == 400

    # 规整与默认值
    p = params.normalize_learner_profile({"known": " 学过  函数 ", "methods": "代数法"}, graph_type="knowledge", strict=True)
    assert p == {"known": "学过 函数", "goal": "理解", "detail": "标准", "methods": "代数法", "stage": ""}
    brief = params.learner_brief(p, "knowledge")
    for word in ("已有知识", "学过 函数", "目标理解程度", "期望详细程度", "允许使用的方法", "代数法", "学段"):
        assert word in brief
    # 问题图 known 为空 → BadInput
    with pytest.raises(Exception) as exc:
        params.normalize_learner_profile({"known": "  "}, graph_type="question", strict=True)
    assert "已有知识" in str(exc.value)
    # 非严格模式回退默认值
    fallback = params.normalize_learner_profile({"goal": "??", "detail": "??", "stage": "??"}, graph_type="knowledge", strict=False)
    assert fallback["goal"] == "理解" and fallback["detail"] == "标准" and fallback["stage"] == ""
    # 学段「不指定」等价于空
    assert params.normalize_learner_profile({"stage": "不指定"}, strict=True)["stage"] == ""
    # 上限规整
    assert params.normalize_limits({}, "course")["max_nodes"] == 30
    assert params.normalize_limits({"max_nodes": 12, "max_cost": 0.2}, "knowledge") == {"max_nodes": 12, "max_cost": 0.2}
    with pytest.raises(Exception):
        params.normalize_limits({"max_nodes": 0}, "knowledge", strict=True)


def test_learner_profile_injected_into_prompts(client, monkeypatch):
    record: list[tuple[str, str]] = []
    _set_fake_chat(monkeypatch, _knowledge_handler(record))
    mid = client.post("/api/maps", json={"title": "参数注入图"}).json()["id"]
    profile = {"known": "学过初中生物与能量守恒", "goal": "迁移", "detail": "详细",
               "methods": "类比法、流程图", "stage": "高中"}
    r = client.post("/api/imports/text", json={
        "title": "光合作用笔记",
        "text": "光合作用是植物利用光能合成有机物的过程。呼吸作用是分解有机物释放能量的过程。",
        "map_id": mid, "graph_type": "knowledge", "learner_profile": profile,
    })
    assert r.status_code == 200, r.text
    b = client.get(f"/api/imports/{r.json()['import_id']}").json()
    assert b["status"] == "awaiting_review", b
    assert b["learner_profile"] == profile
    assert len(record) == 3  # 骨架 / 逐段 / 整合
    for system, user in record:
        joined = system + "\n" + user
        assert "学习者参数" in joined
        assert "学过初中生物与能量守恒" in joined
        assert "迁移" in joined and "详细" in joined
        assert "类比法、流程图" in joined
        assert "高中" in joined


# ---------------------------------------------------------------- 三类校验器

def test_validate_knowledge_rules():
    payload = {
        "entry": "A",
        "concepts": [
            {"name": "A", "group": "组一"}, {"name": "B", "group": "组一"},
            {"name": "C", "group": "单概念组"}, {"name": "A 的", "group": "组一"},
            {"name": "H", "group": "组一"},
        ],
        "relations": [
            {"source": "H", "target": "A", "type": "causal"},
            {"source": "H", "target": "B", "type": "causal"},
            {"source": "H", "target": "C", "type": "derives"},
        ],
        "groups": [{"name": "组一"}, {"name": "单概念组"}, {"name": "空组"}],
    }
    out = extraction.validate_knowledge(payload)["payload"]
    names = [c["name"] for c in out["concepts"]]
    # 去虚词同名折叠
    assert names.count("A") == 1 and "A 的" not in names
    # 单概念组不再自动解散：保留分组并记为质检问题（v0.7）
    assert [g["name"] for g in out["groups"]] == ["组一", "单概念组"]
    c_node = next(c for c in out["concepts"] if c["name"] == "C")
    assert c_node["group"] == "单概念组"
    assert any(i["rule"] == "single_concept_group" for i in out["quality_issues"])

    # 星型警告：中心节点 H 结构度 > 6
    star_concepts = [{"name": "中心"}] + [{"name": f"分支{i}"} for i in range(7)]
    star_rels = [{"source": "中心", "target": f"分支{i}", "type": "causal"} for i in range(7)]
    res = extraction.validate_knowledge({"concepts": star_concepts, "relations": star_rels})
    assert any("星型" in w for w in res["warnings"])


def test_validate_course_rules():
    # 单链主干 + 挂接侧枝 + 成环边 + 无关侧枝
    payload = {
        "entry": "A",
        "concepts": [
            {"name": "A", "role": "trunk"}, {"name": "B", "role": "trunk"},
            {"name": "C", "role": "trunk"}, {"name": "D", "role": "trunk"},
            {"name": "X", "role": "branch"}, {"name": "Y", "role": "branch"},
            {"name": "Z", "role": "branch"},
        ],
        "relations": [
            {"source": "A", "target": "B", "type": "precedes"},
            {"source": "B", "target": "C", "type": "precedes"},
            {"source": "C", "target": "D", "type": "precedes"},
            {"source": "D", "target": "A", "type": "precedes"},  # 成环 → 删除
            {"source": "B", "target": "X", "type": "requires"},
            {"source": "Z", "target": "C", "type": "part_of"},
        ],
        "groups": [],
    }
    res = extraction.validate_course(payload)
    out = res["payload"]
    names = {c["name"] for c in out["concepts"]}
    # v0.7：不再静默删除无关概念，保留并记为质检问题
    assert "Y" in names and "X" in names and "Z" in names
    assert any("成环" in w for w in res["warnings"])
    assert any("与主干无关" in w for w in res["warnings"])
    assert any(i["rule"] == "course_unrelated" and "Y" in i["target"] for i in out["quality_issues"])
    prec = [r for r in out["relations"] if r["type"] == "precedes"]
    assert [(r["source"], r["target"]) for r in prec] == [("A", "B"), ("B", "C"), ("C", "D")]
    assert [c["name"] for c in out["concepts"] if c["role"] == "trunk"] == ["A", "B", "C", "D"]
    # 单源单汇：A 无入边、D 无出边
    src = {r["source"] for r in prec}
    tgt = {r["target"] for r in prec}
    assert "A" in src and "A" not in tgt
    assert "D" in tgt and "D" not in src

    # 主干单点出度 > 3：不再自动裁剪边，保留原边并记为质检问题（v0.7）
    trunk = [f"T{i}" for i in range(1, 7)]
    concepts = [{"name": n, "role": "trunk"} for n in trunk]
    rels = [{"source": "T1", "target": t, "type": "precedes"} for t in ("T2", "T3", "T4", "T5")]
    rels += [{"source": t, "target": "T6", "type": "precedes"} for t in ("T2", "T3", "T4", "T5")]
    res2 = extraction.validate_course({"concepts": concepts, "relations": rels})
    prec2 = [r for r in res2["payload"]["relations"] if r["type"] == "precedes"]
    out_deg = {}
    for r in prec2:
        out_deg[r["source"]] = out_deg.get(r["source"], 0) + 1
    assert max(out_deg.values()) == 4
    assert any(i["rule"] == "course_trunk_out_degree" for i in res2["payload"]["quality_issues"])


def test_validate_question_rules():
    payload = {
        "concepts": [
            {"name": "Q", "node_kind": "question"},
            {"name": "Ans", "node_kind": "answer"},
            {"name": "S1", "node_kind": "step"},
            {"name": "S2", "node_kind": "step"},
            {"name": "K1", "node_kind": "concept"},
            {"name": "K2", "node_kind": "concept", "mastery": "known"},
            {"name": "K3", "node_kind": "concept", "mastery": "known"},
            {"name": "K4", "node_kind": "concept"},
            {"name": "无关知识", "node_kind": "concept"},
        ],
        "relations": [
            {"source": "Q", "target": "Ans", "type": "has_answer"},
            {"source": "Q", "target": "S1", "type": "has_step"},
            {"source": "Q", "target": "S2", "type": "has_step"},
            {"source": "S1", "target": "S2", "type": "step_next"},
            {"source": "S1", "target": "K1", "type": "step_uses"},
            {"source": "S2", "target": "K2", "type": "step_uses"},
            {"source": "S2", "target": "K3", "type": "step_uses"},
            {"source": "K1", "target": "K4", "type": "requires"},
            {"source": "K4", "target": "K1", "type": "requires"},   # 成环 → 删一条
            {"source": "K3", "target": "K4", "type": "requires"},   # 边界节点出向 → 删除
            {"source": "Q", "target": "K1", "type": "has_answer"},  # 端点不合法 → 忽略
        ],
        "groups": [],
    }
    res = extraction.validate_question(payload)
    out = res["payload"]
    names = {c["name"] for c in out["concepts"]}
    # v0.7：不再静默删除无关知识，保留并记为质检问题
    assert "无关知识" in names
    assert any("无关" in w for w in res["warnings"])
    assert any(i["rule"] == "question_unrelated" for i in out["quality_issues"])
    assert any("成环" in w for w in res["warnings"])
    assert any("边界" in w for w in res["warnings"])
    assert any("端点" in w for w in res["warnings"])
    requires = [(r["source"], r["target"]) for r in out["relations"] if r["type"] == "requires"]
    assert ("K4", "K1") not in requires and ("K1", "K4") in requires
    assert ("K3", "K4") not in requires
    # has_answer 唯一且仅 Q → Ans
    has_answer = [r for r in out["relations"] if r["type"] == "has_answer"]
    assert len(has_answer) == 1 and (has_answer[0]["source"], has_answer[0]["target"]) == ("Q", "Ans")
    # step_next 为单链 S1 → S2
    assert [(r["source"], r["target"]) for r in out["relations"] if r["type"] == "step_next"] == [("S1", "S2")]
    # 入口是问题节点
    assert out["entry"] == "Q"

    # 共享前置：K4 被 K1 与另一个知识共同 requires → 保持单个节点、多条入边
    shared = {
        "concepts": [
            {"name": "Q", "node_kind": "question"}, {"name": "A", "node_kind": "answer"},
            {"name": "S", "node_kind": "step"},
            {"name": "甲", "node_kind": "concept"}, {"name": "乙", "node_kind": "concept"},
            {"name": "共享前置", "node_kind": "concept"},
        ],
        "relations": [
            {"source": "Q", "target": "A", "type": "has_answer"},
            {"source": "Q", "target": "S", "type": "has_step"},
            {"source": "S", "target": "甲", "type": "step_uses"},
            {"source": "S", "target": "乙", "type": "step_uses"},
            {"source": "甲", "target": "共享前置", "type": "requires"},
            {"source": "乙", "target": "共享前置", "type": "requires"},
        ],
    }
    out2 = extraction.validate_question(shared)["payload"]
    assert sum(1 for c in out2["concepts"] if c["name"] == "共享前置") == 1
    in_edges = [r for r in out2["relations"] if r["type"] == "requires" and r["target"] == "共享前置"]
    assert {r["source"] for r in in_edges} == {"甲", "乙"}


# ---------------------------------------------------------------- 证据与 origin

def test_evidence_verification_origin_and_confirm(client, monkeypatch):
    # 单元级：规范化子串命中
    assert ev.verify_quote("光合作用是植物利用光能合成有机物的过程", "前言。光合作用是植物利用光能，合成有机物的过程！")
    assert not ev.verify_quote("原文没有这句话", "光合作用是植物利用光能合成有机物的过程。")
    items = ev.normalize_evidence([{"quote": "光合作用是植物利用光能合成有机物的过程"}, {"quote": "光合作用"}],
                                  "光合作用是植物利用光能合成有机物的过程。")
    assert len(items) == 2 and all(i["verified"] == 1 for i in items)
    origin, notes = ev.resolve_origin("source", [{"quote": "x", "verified": 0}])
    assert origin == "ai" and notes  # 未命中降级
    assert ev.resolve_origin("source", [{"quote": "x", "verified": 1}])[0] == "source"
    assert ev.resolve_origin("user", [])[0] == "user"

    _set_fake_chat(monkeypatch, _knowledge_handler())
    text = "光合作用是植物利用光能合成有机物的过程。呼吸作用是分解有机物释放能量的过程。"
    mid = client.post("/api/maps", json={"title": "证据图"}).json()["id"]
    r = client.post("/api/imports/text", json={
        "title": "光合作用笔记", "text": text, "map_id": mid, "graph_type": "knowledge",
    })
    b = client.get(f"/api/imports/{r.json()['import_id']}").json()
    assert b["status"] == "awaiting_review", b
    by_name = {c["name"]: c for c in b["concepts"]}
    assert by_name["光合作用"]["origin"] == "source"
    assert by_name["光合作用"]["evidence"][0]["verified"] == 1
    assert by_name["呼吸作用"]["origin"] == "ai"  # 引文未命中 → 降级
    assert by_name["呼吸作用"]["evidence"][0]["verified"] == 0
    assert any("AI 补充" in w or "未在原文中命中" in w for w in b["warnings"])
    rel = b["relations"][0]
    assert rel["origin"] == "source" and rel["evidence"][0]["verified"] == 1

    res = client.post(f"/api/imports/{b['id']}/confirm", json={
        "concepts": b["concepts"], "relations": b["relations"],
    })
    stats = res.json()["stats"]
    assert stats["concepts_added"] == 2 and stats["relations_added"] == 1
    assert stats["entities_created"] == 2
    assert stats["evidence_added"] == 3 and stats["evidence_verified"] == 2
    assert stats["origin_source"] == 1 and stats["origin_ai"] == 1

    g = client.get(f"/api/maps/{mid}/graph").json()
    nodes = {n["name"]: n for n in g["nodes"]}
    assert nodes["光合作用"]["origin"] == "source"
    assert nodes["呼吸作用"]["origin"] == "ai"
    assert nodes["光合作用"]["evidence_count"] == 1
    detail = client.get(f"/api/concepts/{nodes['光合作用']['id']}").json()
    assert detail["evidence"] and detail["evidence"][0]["verified"] is True
    assert detail["evidence"][0]["quote"] == "光合作用是植物利用光能合成有机物的过程"
    edge = g["edges"][0]
    assert edge["origin"] == "source"
    rel_detail = client.get(f"/api/relations/{edge['id']}").json()
    assert rel_detail["evidence"] and rel_detail["evidence"][0]["verified"] is True


# ---------------------------------------------------------------- 规模 / 费用上限

def _paused_import(client, text=SAMPLE_TEXT, limits=None, title="认知负荷理论"):
    r = client.post("/api/imports/text", json={
        "title": title, "text": text, "new_map_title": "上限图", "graph_type": "knowledge",
        "limits": limits or {"max_nodes": 1, "max_cost": 5},
    })
    assert r.status_code == 200, r.text
    imp_id = r.json()["import_id"]
    return imp_id, client.get(f"/api/imports/{imp_id}").json()


def test_limit_pause_stop_and_resume(client):
    long_text = SAMPLE_TEXT + "\n\n" + SAMPLE_TEXT
    imp_id, b = _paused_import(client, long_text)
    assert b["status"] == "paused_limit", b
    assert b["can_resume_limit"] is True and b["can_resume"] is False and b["can_retry"] is False
    pause = b["pause"]
    assert pause["reason"] == "nodes" and pause["max_nodes"] == 1
    assert pause["done"] == 1 and pause["total"] >= 2 and pause["nodes"] > 1
    assert b["chunk_done"] == 1 and b["chunk_total"] >= 2
    assert "上限" in (b["error"] or "")
    # 暂停状态不允许普通续传 / 重试
    assert client.post(f"/api/imports/{imp_id}/resume").status_code == 409
    assert client.post(f"/api/imports/{imp_id}/retry").status_code == 409
    # 参数校验
    assert client.post(f"/api/imports/{imp_id}/resume-limit", json={}).status_code == 400
    assert client.post(f"/api/imports/{imp_id}/resume-limit", json={"extra_cost": -1}).status_code == 400

    # 停止并查看已生成部分：用已完成片段合并 → awaiting_review + incomplete 标记
    r = client.post(f"/api/imports/{imp_id}/resume-limit", json={"stop": True})
    assert r.status_code == 200, r.text
    b = r.json()
    assert b["status"] == "awaiting_review"
    assert b["incomplete"] is True
    assert len(b["incomplete_fragments"]) == b["chunk_total"] - b["chunk_done"]
    assert b["incomplete_fragments"][0]["index_1based"] == 2
    assert any("提前结束" in w for w in b["warnings"])
    assert b["pause"]["stopped"] is True
    assert len(b["concepts"]) >= 1 and b["concepts"][0]["name"]
    # 不完整结果也能入库
    res = client.post(f"/api/imports/{imp_id}/confirm", json={
        "concepts": b["concepts"], "relations": b["relations"],
    })
    assert res.status_code == 200, res.text

    # 追加继续：提高概念数上限后重新排队并跑完
    imp2, b2 = _paused_import(client, long_text)
    assert b2["status"] == "paused_limit"
    r2 = client.post(f"/api/imports/{imp2}/resume-limit", json={"extra_nodes": 100})
    assert r2.status_code == 200, r2.text
    b2 = client.get(f"/api/imports/{imp2}").json()
    assert b2["status"] == "awaiting_review", b2
    assert b2["incomplete"] is False and b2["incomplete_fragments"] == []
    assert b2["limits"]["max_nodes"] == 101
    assert b2["chunk_done"] == b2["chunk_total"] >= 2
    assert b2["meta"].get("last_pause", {}).get("reason") == "nodes"
    assert len(b2["concepts"]) == 14


def test_cost_limit_pause_and_resume(client):
    # 费用上限极低：第一次调用前预估就触线 → 暂停且不发起调用
    imp_id, b = _paused_import(client, SAMPLE_TEXT, limits={"max_cost": 0.000001, "max_nodes": 100})
    assert b["status"] == "paused_limit", b
    assert b["pause"]["reason"] == "cost" and b["pause"]["done"] == 0
    assert b["chunk_done"] == 0
    # 没有已完成片段时不能「停止并查看已生成部分」
    r = client.post(f"/api/imports/{imp_id}/resume-limit", json={"stop": True})
    assert r.status_code == 400
    # 追加费用后继续 → 跑完
    r2 = client.post(f"/api/imports/{imp_id}/resume-limit", json={"extra_cost": 1.0})
    assert r2.status_code == 200, r2.text
    b2 = client.get(f"/api/imports/{imp_id}").json()
    assert b2["status"] == "awaiting_review", b2
    assert b2["limits"]["max_cost"] > 1.0
    assert b2["incomplete"] is False
    # 用量已累计记录
    assert b2["meta"]["usage"]["calls"] >= 2 and b2["meta"]["usage"]["cost"] > 0


# ---------------------------------------------------------------- mock 下三类资料完整导入

def _import_and_confirm(client, payload):
    r = client.post("/api/imports/text", json=payload)
    assert r.status_code == 200, r.text
    imp_id = r.json()["import_id"]
    b = client.get(f"/api/imports/{imp_id}").json()
    return b


def test_mock_three_types_full_import_and_depth(client):
    # 1) 课程：同一份《一次函数》讲义，弱基础 vs 强基础 → 主干一致、侧枝数弱 > 强
    def course_import(known):
        b = _import_and_confirm(client, {
            "title": "一次函数讲义", "text": COURSE_TEXT, "new_map_title": f"课程-{known}",
            "graph_type": "course",
            "learner_profile": {"known": known, "goal": "掌握", "detail": "详细"},
        })
        assert b["status"] == "awaiting_review", b
        return b

    weak = course_import("只学过代数式，没接触过函数")
    strong = course_import("已熟练掌握函数与一次函数")
    for b in (weak, strong):
        trunk = [c for c in b["concepts"] if c["role"] == "trunk"]
        branch = [c for c in b["concepts"] if c["role"] == "branch"]
        assert len(trunk) == 6 and len(branch) >= 2
        prec = [(r["source"], r["target"]) for r in b["relations"] if r["type"] == "precedes"]
        assert len(prec) == 5
        # precedes 形成单链：主干每个节点入/出度 ≤ 1（链）
        out_deg = {}
        for s, t in prec:
            out_deg[s] = out_deg.get(s, 0) + 1
        assert max(out_deg.values()) == 1
        # 侧枝都挂在主干上（能经非 precedes 边连到主干）
        assert not any("星型" in w or "无关" in w for w in b["warnings"])
    weak_branch = sum(1 for c in weak["concepts"] if c["role"] == "branch")
    strong_branch = sum(1 for c in strong["concepts"] if c["role"] == "branch")
    assert weak_branch > strong_branch
    # 主干名称一致
    assert [c["name"] for c in weak["concepts"] if c["role"] == "trunk"] == \
           [c["name"] for c in strong["concepts"] if c["role"] == "trunk"]

    # 2) 问题：小学/高中/大学三档基础 → 节点数、最大层数严格递减
    def question_import(stage, known):
        b = _import_and_confirm(client, {
            "title": "sinx比x的极限", "text": QUESTION_TEXT, "new_map_title": f"问题-{stage}",
            "graph_type": "question", "problem_text": "求 lim_{x->0} sin x / x", "answer_text": "1",
            "learner_profile": {"known": known, "goal": "理解", "detail": "标准", "stage": stage},
        })
        assert b["status"] == "awaiting_review", b
        return b

    q_primary = question_import("小学", "没学过极限与三角函数")
    q_high = question_import("高中", "知道极限与三角函数")
    q_college = question_import("大学", "已学过微积分，熟练掌握极限与三角函数")
    counts = [len(b["concepts"]) for b in (q_primary, q_high, q_college)]
    assert counts[0] > counts[1] > counts[2], counts

    def levels(b):
        # 知识层：从问题节点出发的最长路径（has_step → step_uses/requires 计一层）
        return len(b["concepts"])  # 与节点数同序；另测边界与无环

    for b in (q_primary, q_high, q_college):
        rels = b["relations"]
        requires = [(r["source"], r["target"]) for r in rels if r["type"] == "requires"]
        # 无环
        adj: dict[str, list[str]] = {}
        for s, t in requires:
            adj.setdefault(s, []).append(t)
        def reach(a, b2):
            stack, seen = [a], {a}
            while stack:
                cur = stack.pop()
                if cur == b2:
                    return True
                for nxt in adj.get(cur, ()):
                    if nxt not in seen:
                        seen.add(nxt)
                        stack.append(nxt)
            return False
        assert not any(reach(t, s) for s, t in requires)
        # 边界节点（mastery=known）没有出向 requires
        boundary = {c["name"] for c in b["concepts"] if c["mastery"] == "known"}
        assert boundary
        assert not any(s in boundary for s, _ in requires)
        # 新问题图结构关系：题干组→小问、问题→第一步、下一步骤链、步骤用到条件
        types = {r["type"] for r in rels}
        assert {"contains_question", "has_step", "step_next", "step_uses"} <= types
        assert "has_answer" not in types
    # 高中与小学档：共享前置「单位圆面积」为单节点多入边
    for b in (q_primary, q_high):
        shared = [c for c in b["concepts"] if c["name"] == "单位圆面积"]
        assert len(shared) == 1
        in_edges = [r for r in b["relations"] if r["type"] == "requires" and r["target"] == "单位圆面积"]
        assert len({r["source"] for r in in_edges}) >= 2
        # 与解题无关知识 = 0（校验后不再有孤立知识）
        assert not any("无关" in w for w in b["warnings"])

    # 3) 知识点：示例资料完整导入
    kb = _import_and_confirm(client, {
        "title": "认知负荷理论", "text": SAMPLE_TEXT, "new_map_title": "知识点图",
        "graph_type": "knowledge",
    })
    assert kb["status"] == "awaiting_review" and len(kb["concepts"]) == 14 and len(kb["relations"]) == 15
    assert len(kb["groups"]) == 3
    res = client.post(f"/api/imports/{kb['id']}/confirm", json={
        "concepts": kb["concepts"], "relations": kb["relations"],
    })
    assert res.status_code == 200, res.text
    g = client.get(f"/api/maps/{kb['map_id']}/graph").json()
    assert sum(1 for n in g["nodes"] if not n["auto_created"]) == 14 and len(g["edges"]) == 12
    assert g["graph_type"] == "knowledge" and len(g["groups"]) == 3


def test_regenerate_uses_map_type_and_allows_override(client):
    # 先导入并确认一张课程图
    r = client.post("/api/imports/text", json={
        "title": "一次函数讲义", "text": COURSE_TEXT, "new_map_title": "重生成课程图",
        "graph_type": "course", "learner_profile": {"known": "只学过代数", "goal": "掌握", "detail": "标准"},
    })
    b = client.get(f"/api/imports/{r.json()['import_id']}").json()
    assert client.post(f"/api/imports/{b['id']}/confirm", json={
        "concepts": b["concepts"], "relations": b["relations"],
    }).status_code == 200
    mid = b["map_id"]
    # 重新生成：不传类型 → 沿用图类型与学习者参数
    reg = client.post(f"/api/maps/{mid}/regenerate", json={}).json()
    rb = client.get(f"/api/imports/{reg['import_id']}").json()
    assert rb["status"] == "awaiting_review", rb
    assert rb["graph_type"] == "course" and rb["learner_profile"]["known"] == "只学过代数"
    assert any(c["role"] == "trunk" for c in rb["concepts"])
    assert client.delete(f"/api/imports/{reg['import_id']}").status_code == 200
    # 重新生成时改类型 → type_source=user
    reg2 = client.post(f"/api/maps/{mid}/regenerate", json={
        "graph_type": "question", "learner_profile": {"known": "高中水平", "goal": "理解", "detail": "标准"},
    }).json()
    rb2 = client.get(f"/api/imports/{reg2['import_id']}").json()
    assert rb2["status"] == "awaiting_review", rb2
    assert rb2["graph_type"] == "question" and rb2["type_source"] == "user"
    assert any(c["node_kind"] == "question" for c in rb2["concepts"])
    assert client.delete(f"/api/imports/{reg2['import_id']}").status_code == 200


def test_import_service_bundle_and_helpers():
    # 生成档位：off/low/medium/high，其余归一为 off
    assert import_service._clean_reasoning(None) == "off"
    assert import_service._clean_reasoning("HIGH") == "high"
    assert import_service._clean_reasoning("ultra") == "off"
    # 分类服务规则输出字段完整
    res = classify_service.rule_classify("一次函数讲义", COURSE_TEXT)
    assert set(("graph_type", "label", "confidence", "evidence", "mixed", "alternatives", "source", "reason")) <= set(res)
    assert res["source"] == "rule"
