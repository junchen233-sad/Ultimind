"""Phase 5 测试：解题思路 SSE/缓存/全局历史、思考强度能力探测与显式档位不降级、
局部重生成四类提案与变更预览应用（版本快照 + 撤销）。

全部在 mock 或本地 monkeypatch 下运行，不访问外网；每个用例独立临时数据库。
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="ultimind-p5-")
os.environ.setdefault("ULTIMIND_MOCK", "1")
os.environ.setdefault("ULTIMIND_DB", str(Path(_TMP) / "p5.db"))
os.environ.setdefault("ULTIMIND_CHUNK_CHARS", "500")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import capability_service, llm, local_regen_service  # noqa: E402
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
SIN_PROBLEM = "求 lim_{x->0} sin x / x"
PROFILE = {"known": "知道极限与三角函数", "goal": "理解", "detail": "标准", "stage": "高中"}


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("ULTIMIND_DB", str(tmp_path / "ultimind-p5.db"))
    monkeypatch.setenv("ULTIMIND_MOCK", "1")
    monkeypatch.setenv("ULTIMIND_CHUNK_CHARS", "500")
    init_db()
    with TestClient(app) as test_client:
        yield test_client


def _set_fake_chat(monkeypatch, handler):
    """把所有 LLM 调用换成本地假实现：handler(system, user, kind) -> dict / str。"""
    def fake_chat(messages, json_mode=False, temperature=0.2, model=None, **kwargs):
        system = "\n".join(m["content"] for m in messages if m["role"] == "system")
        user = "\n".join(m["content"] for m in messages if m["role"] == "user")
        result = handler(system, user, kwargs.get("kind"))
        return result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
    monkeypatch.setattr(llm, "chat", fake_chat)


def _sse_events(resp) -> list[dict]:
    assert resp.status_code == 200, resp.text
    events = []
    for line in resp.text.splitlines():
        line = line.strip()
        if line.startswith("data:"):
            events.append(json.loads(line[5:].strip()))
    return events


def _import_confirm(client, payload):
    r = client.post("/api/imports/text", json=payload)
    assert r.status_code == 200, r.text
    imp_id = r.json()["import_id"]
    b = client.get(f"/api/imports/{imp_id}").json()
    assert b["status"] == "awaiting_review", b
    res = client.post(f"/api/imports/{imp_id}/confirm", json={"concepts": b["concepts"], "relations": b["relations"]})
    assert res.status_code == 200, res.text
    return b["map_id"]


def _make_question_map(client, title="问题图", known="知道极限与三角函数", answer="1", stage="高中"):
    return _import_confirm(client, {
        "title": "sinx比x的极限", "text": QUESTION_TEXT, "new_map_title": title,
        "graph_type": "question", "problem_text": SIN_PROBLEM, "answer_text": answer,
        "learner_profile": {"known": known, "goal": "理解", "detail": "标准", "stage": stage},
    })


def _make_knowledge_map(client, title="知识图"):
    return _import_confirm(client, {
        "title": "认知负荷理论笔记", "text": SAMPLE_TEXT, "new_map_title": title,
        "graph_type": "knowledge",
        "learner_profile": {"known": "教育技术专业本科生", "goal": "理解", "detail": "标准"},
    })


def _make_course_map(client, title="课程图"):
    return _import_confirm(client, {
        "title": "一次函数讲义", "text": COURSE_TEXT, "new_map_title": title,
        "graph_type": "course",
        "learner_profile": {"known": "已学过代数式", "goal": "掌握", "detail": "标准"},
    })


def _graph(client, map_id) -> dict:
    r = client.get(f"/api/maps/{map_id}/graph")
    assert r.status_code == 200, r.text
    return r.json()


def _node_by_name(graph, name):
    for n in graph["nodes"]:
        if n["name"] == name:
            return n
    return None


class _FakeResp:
    def __init__(self, status_code=200, text="", payload=None):
        self.status_code = status_code
        self.text = text if text else json.dumps(payload or {}, ensure_ascii=False)
        self._payload = payload

    def json(self):
        if self._payload is not None:
            return self._payload
        return json.loads(self.text)


# ---------------------------------------------------------------- 能力探测与模型列表

def test_capabilities_hidden_in_mock_and_models(client):
    m = client.get("/api/models").json()
    assert m["source"] == "mock"
    assert m["default"] in m["models"] and m["default"] == "deepseek-chat"

    c = client.get("/api/capabilities", params={"model": "anything"}).json()
    assert c["mock"] is True and c["hidden"] is True and c["probed"] is False and c["levels"] == {}
    # mock 下探测/解锁都不发请求，直接返回隐藏态
    p = client.post("/api/capabilities/probe", json={"model": "anything"}).json()
    assert p["hidden"] is True and p["probed"] is False
    u = client.post("/api/capabilities/unlock", json={"model": "anything", "level": "high"}).json()
    assert u["hidden"] is True


def test_capabilities_probe_cache_unlock_and_models_remote(client, monkeypatch):
    monkeypatch.setenv("ULTIMIND_MOCK", "0")
    monkeypatch.setenv("ULTIMIND_API_KEY", "sk-test")
    monkeypatch.setenv("ULTIMIND_BASE_URL", "http://fake.local/v1")
    monkeypatch.setenv("ULTIMIND_MODEL", "fake-main")

    posts: list[dict] = []
    state = {"reject_high": True}

    def fake_post(url, headers=None, json=None, timeout=None):
        posts.append({"url": url, "json": json})
        effort = json.get("reasoning_effort")
        if effort == "high" and state["reject_high"]:
            return _FakeResp(400, text='{"error":{"message":"reasoning_effort is not supported"}}')
        return _FakeResp(200, payload={"choices": [{"message": {"content": "pong"}}]})

    monkeypatch.setattr(capability_service.httpx, "post", fake_post)

    # 未探测过：probed=False
    c0 = client.get("/api/capabilities", params={"model": "m1"}).json()
    assert c0["hidden"] is False and c0["probed"] is False and c0["levels"] == {}
    assert posts == []

    # 逐档探测全部四档
    r = client.post("/api/capabilities/probe", json={"model": "m1"})
    assert r.status_code == 200, r.text
    c1 = r.json()
    assert c1["probed"] is True and c1["probed_at"]
    assert [p["json"]["reasoning_effort"] for p in posts] == ["none", "low", "medium", "high"]
    assert all(p["json"]["max_tokens"] == 8 for p in posts)
    assert c1["levels"]["off"]["supported"] is True
    assert c1["levels"]["low"]["supported"] is True
    assert c1["levels"]["high"]["supported"] is False
    assert "HTTP 400" in c1["levels"]["high"]["reason"]

    # 读取缓存不探测
    n = len(posts)
    c2 = client.get("/api/capabilities", params={"model": "m1"}).json()
    assert c2["probed"] is True and c2["levels"]["high"]["supported"] is False and len(posts) == n
    # 按模型缓存：另一个模型未探测
    c3 = client.get("/api/capabilities", params={"model": "m2"}).json()
    assert c3["probed"] is False

    # 长按解锁某档 → 清掉该档缓存，重新探测时只测该档
    u = client.post("/api/capabilities/unlock", json={"model": "m1", "level": "high"}).json()
    assert "high" not in u["levels"] and "low" in u["levels"]
    state["reject_high"] = False
    r2 = client.post("/api/capabilities/probe", json={"model": "m1", "levels": ["high"]}).json()
    assert r2["levels"]["high"]["supported"] is True and len(posts) == n + 1
    assert posts[-1]["json"]["reasoning_effort"] == "high"

    # 运行中 400 标记不可用
    capability_service.mark_unsupported("m1", "medium", "服务商拒绝了该档位")
    c4 = capability_service.get_capabilities("m1")
    assert c4["levels"]["medium"]["supported"] is False
    assert "服务商拒绝了该档位" in c4["levels"]["medium"]["reason"]

    # 解锁全部
    u2 = client.post("/api/capabilities/unlock", json={"model": "m1"}).json()
    assert u2["levels"] == {}

    # 模型列表：代理 /models
    gets: list[str] = []

    def fake_get(url, headers=None, timeout=None):
        gets.append(url)
        return _FakeResp(200, payload={"data": [{"id": "vendor/b"}, {"id": "vendor/a"}, {"id": "vendor/a"}]})

    monkeypatch.setattr(capability_service.httpx, "get", fake_get)
    m = client.get("/api/models").json()
    assert m["source"] == "remote"
    assert m["models"][:2] == ["vendor/a", "vendor/b"]
    assert "fake-main" in m["models"] and m["default"] == "fake-main"
    assert gets and gets[0].endswith("/models")

    # /models 非 2xx → 内置候选 + note
    monkeypatch.setattr(capability_service.httpx, "get", lambda *a, **k: _FakeResp(500, text="boom"))
    m2 = client.get("/api/models").json()
    assert m2["source"] == "fallback" and "500" in m2.get("note", "")
    assert "fake-main" in m2["models"]

    # 未配置 API Key → fallback
    monkeypatch.setenv("ULTIMIND_API_KEY", "")
    m3 = client.get("/api/models").json()
    assert m3["source"] == "fallback" and "API Key" in m3.get("note", "")


# ---------------------------------------------------------------- 显式思考强度不静默降级

class _FakeClient:
    """模拟 httpx.Client：记录每次 post 的 payload，并按需返回 400/200。"""

    def __init__(self, responder, log):
        self._responder = responder
        self._log = log

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def post(self, url, headers=None, json=None):
        self._log.append(dict(json))
        return self._responder(json)


def test_llm_explicit_reasoning_does_not_silently_downgrade(monkeypatch):
    monkeypatch.setenv("ULTIMIND_MOCK", "0")
    monkeypatch.setenv("ULTIMIND_API_KEY", "sk-test")
    monkeypatch.setenv("ULTIMIND_BASE_URL", "http://fake.local/v1")
    monkeypatch.setenv("ULTIMIND_REASONING", "off")
    llm.clear_budget()

    def responder(payload):
        if "response_format" in payload or "reasoning_effort" in payload:
            return _FakeResp(400, text='{"error":"unsupported parameter"}')
        return _FakeResp(200, payload={
            "choices": [{"message": {"content": "ok"}}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 1},
        })

    log: list[dict] = []
    monkeypatch.setattr(llm.httpx, "Client", lambda *a, **k: _FakeClient(responder, log))

    # 显式档位：去掉 response_format 重试后仍遇 reasoning_effort 400 → 抛 ReasoningUnsupported，不降级
    with pytest.raises(llm.ReasoningUnsupported) as ei:
        llm.chat([{"role": "user", "content": "hi"}], json_mode=True, reasoning="low")
    assert ei.value.level == "low" and ei.value.status == 400
    assert "思考强度" in str(ei.value)
    assert len(log) == 2
    assert log[0].get("reasoning_effort") == "low" and "response_format" in log[0]
    assert log[1].get("reasoning_effort") == "low" and "response_format" not in log[1]

    # 未显式传档位：沿用全局（off → none），400 时按旧逻辑去掉重试成功
    log.clear()
    out = llm.chat([{"role": "user", "content": "hi"}], json_mode=True)
    assert out == "ok"
    assert len(log) == 3
    assert log[0].get("reasoning_effort") == "none" and "response_format" in log[0]
    assert "response_format" not in log[1] and log[1].get("reasoning_effort") == "none"
    assert "response_format" not in log[2] and "reasoning_effort" not in log[2]

    # 显式档位映射
    p: dict = {}
    assert llm._apply_explicit_reasoning(p, "off") == "off" and p["reasoning_effort"] == "none"
    p = {}
    assert llm._apply_explicit_reasoning(p, "medium") == "medium" and p["reasoning_effort"] == "medium"
    p = {}
    assert llm._apply_explicit_reasoning(p, None) is None and "reasoning_effort" not in p
    p = {}
    assert llm._apply_explicit_reasoning(p, "auto") is None and "reasoning_effort" not in p


# ---------------------------------------------------------------- 局部重生成：概念解释 / 前置知识

def test_local_regen_concept_explain_apply_and_undo(client):
    qmap = _make_question_map(client)
    g = _graph(client, qmap)
    node = _node_by_name(g, "三角函数")
    assert node is not None, [n["name"] for n in g["nodes"]]
    old_def = node["definition"]

    r = client.post(f"/api/maps/{qmap}/local-regen", json={
        "kind": "concept_explain", "target": {"concept_id": node["id"]}, "instruction": "更通俗一点",
    })
    assert r.status_code == 200, r.text
    regen = r.json()
    assert regen["status"] == "ready" and regen["kind"] == "concept_explain"
    prop = regen["proposal"]
    assert prop["title"] == "重新生成解释：三角函数"
    assert len(prop["ops"]) == 1
    op = prop["ops"][0]
    assert op["op"] == "update" and op["kind"] == "concept" and op["concept_id"] == node["id"]
    assert op["before"]["definition"] == old_def and op["after"]["definition"] != old_def
    # 提案阶段不改图
    assert _node_by_name(_graph(client, qmap), "三角函数")["definition"] == old_def

    ap = client.post(f"/api/local-regens/{regen['id']}/apply").json()
    assert ap["applied"] is True and ap["counts"]["update"] == 1
    assert ap["version"]["reason"] == "before_local_regen"
    assert "局部重生成：重新生成解释：三角函数" in ap["history"]["undo_label"]
    new_def = _node_by_name(_graph(client, qmap), "三角函数")["definition"]
    assert new_def == op["after"]["definition"] and new_def != old_def
    # 同步本体（仅一处出现位置）
    with get_db() as conn:
        ent = conn.execute("SELECT definition FROM concept_entities WHERE id = ?", (node["entity_id"],)).fetchone()
    assert ent["definition"] == new_def

    # 撤销恢复原解释
    assert client.post(f"/api/maps/{qmap}/undo").status_code == 200
    assert _node_by_name(_graph(client, qmap), "三角函数")["definition"] == old_def

    # 错误输入
    assert client.post(f"/api/maps/{qmap}/local-regen", json={"kind": "concept_explain", "target": {}}).status_code == 400
    assert client.post(f"/api/maps/{qmap}/local-regen", json={
        "kind": "concept_explain", "target": {"concept_id": 99999}}).status_code == 404
    assert client.post(f"/api/maps/{qmap}/local-regen", json={"kind": "nope", "target": {}}).status_code == 400
    assert client.post("/api/maps/99999/local-regen", json={"kind": "concept_explain", "target": {"concept_id": 1}}).status_code == 404


def test_local_regen_concept_explain_same_definition_note(client, monkeypatch):
    qmap = _make_question_map(client)
    node = _node_by_name(_graph(client, qmap), "极限")
    _set_fake_chat(monkeypatch, lambda s, u, k: {"definition": node["definition"], "reason": "无改动"})
    regen = client.post(f"/api/maps/{qmap}/local-regen", json={
        "kind": "concept_explain", "target": {"concept_id": node["id"]},
    }).json()
    assert regen["status"] == "ready" and regen["proposal"]["ops"] == []
    assert any("相同" in n for n in regen["proposal"]["notes"])
    assert client.post(f"/api/local-regens/{regen['id']}/apply").status_code == 400

    # 模型调用失败 → status=failed，apply 400
    def boom(s, u, k):
        raise llm.LLMError("模拟模型失败")
    _set_fake_chat(monkeypatch, boom)
    regen2 = client.post(f"/api/maps/{qmap}/local-regen", json={
        "kind": "concept_explain", "target": {"concept_id": node["id"]},
    }).json()
    assert regen2["status"] == "failed" and "模拟模型失败" in (regen2.get("error") or "")
    assert client.post(f"/api/local-regens/{regen2['id']}/apply").status_code == 400


def test_local_regen_concept_prereqs_filters_applies_and_type_rules(client, monkeypatch):
    qmap = _make_question_map(client)
    kmap = _make_knowledge_map(client)
    cmap = _make_course_map(client)
    g = _graph(client, qmap)
    node = _node_by_name(g, "三角函数")
    existing_name = "极限"

    # 1) mock 模板：三角函数 → 任意角 + 弧度制（弧度制已在图中，被过滤并写 notes）
    regen = client.post(f"/api/maps/{qmap}/local-regen", json={
        "kind": "concept_prereqs", "target": {"concept_id": node["id"]},
    }).json()
    assert regen["status"] == "ready"
    prop = regen["proposal"]
    assert prop["title"] == "补充前置知识：三角函数"
    concept_adds = [op for op in prop["ops"] if op["op"] == "add" and op["kind"] == "concept"]
    rel_adds = [op for op in prop["ops"] if op["op"] == "add" and op["kind"] == "relation"]
    add_names = [op["name"] for op in concept_adds]
    assert "任意角" in add_names
    assert "弧度制" not in add_names  # 已在图中
    assert any("弧度制" in n and "跳过" in n for n in prop["notes"])
    assert all(op["type"] == "requires" and op["source_id"] == node["id"] for op in rel_adds)
    assert {op["target"] for op in rel_adds} == set(add_names)
    assert all(op["mastery"] in ("", "known") for op in concept_adds)

    # 应用 → 新节点 + requires 边 + 版本快照
    n0 = len(g["nodes"])
    ap = client.post(f"/api/local-regens/{regen['id']}/apply").json()
    assert ap["applied"] is True
    assert ap["counts"]["add"] == len(prop["ops"])
    g1 = _graph(client, qmap)
    assert len(g1["nodes"]) == n0 + len(concept_adds)
    added = _node_by_name(g1, "任意角")
    assert added is not None and added["node_kind"] == "concept"
    with get_db() as conn:
        rel = conn.execute(
            "SELECT * FROM relations WHERE map_id = ? AND source_id = ? AND target_id = ? AND type = 'requires'",
            (qmap, node["id"], added["id"]),
        ).fetchone()
        row = conn.execute("SELECT origin, mastery, definition FROM concepts WHERE id = ?", (added["id"],)).fetchone()
    assert rel is not None and rel["origin"] == "ai"
    assert row["origin"] == "ai" and row["definition"]

    # 2) 自定义假模型：给出一个已在图里的名字（过滤）+ 一个新名字（mastery=known）
    _set_fake_chat(monkeypatch, lambda s, u, k: {"prereqs": [
        {"name": existing_name, "definition": "x", "mastery": "", "reason": "重复"},
        {"name": "单位圆定义", "definition": "用单位圆上的坐标定义三角函数。", "mastery": "known", "reason": "基础"},
    ]})
    regen2 = client.post(f"/api/maps/{qmap}/local-regen", json={
        "kind": "concept_prereqs", "target": {"concept_id": node["id"]},
    }).json()
    prop2 = regen2["proposal"]
    assert any(existing_name in n and "跳过" in n for n in prop2["notes"])
    assert [op["name"] for op in prop2["ops"] if op["kind"] == "concept"] == ["单位圆定义"]
    assert [op["mastery"] for op in prop2["ops"] if op["kind"] == "concept"] == ["known"]
    client.post(f"/api/local-regens/{regen2['id']}/apply")
    g2 = _graph(client, qmap)
    unit = _node_by_name(g2, "单位圆定义")
    with get_db() as conn:
        row2 = conn.execute("SELECT mastery, origin FROM concepts WHERE id = ?", (unit["id"],)).fetchone()
    assert row2["mastery"] == "known" and row2["origin"] == "ai"

    # 3) 知识图不允许补充前置知识 → 400
    knode = _graph(client, kmap)["nodes"][0]
    r = client.post(f"/api/maps/{kmap}/local-regen", json={
        "kind": "concept_prereqs", "target": {"concept_id": knode["id"]},
    })
    assert r.status_code == 400 and "问题图或课程图" in r.text

    # 4) 课程图：新增前置为侧枝（role=branch）且并入目标所在分组
    cg = _graph(client, cmap)
    cnode = next(n for n in cg["nodes"] if n["group_id"])
    _set_fake_chat(monkeypatch, lambda s, u, k: {"prereqs": [
        {"name": "课程前置知识A", "definition": "课程前置定义", "mastery": "", "reason": "基础"},
    ]})
    regen3 = client.post(f"/api/maps/{cmap}/local-regen", json={
        "kind": "concept_prereqs", "target": {"concept_id": cnode["id"]},
    }).json()
    add_op = next(op for op in regen3["proposal"]["ops"] if op["kind"] == "concept")
    assert add_op["role"] == "branch" and add_op["group_id"] == cnode["group_id"]
    assert client.post(f"/api/local-regens/{regen3['id']}/apply").status_code == 200
    new_course_node = _node_by_name(_graph(client, cmap), "课程前置知识A")
    assert new_course_node["group_id"] == cnode["group_id"]


# ---------------------------------------------------------------- 局部重生成：分组整理

def test_local_regen_group_rename_add_remove_and_notes(client, monkeypatch):
    kmap = _make_knowledge_map(client)
    g = _graph(client, kmap)
    assert g["groups"], "mock 知识图应有分组"
    # 找一个包含「跨组小概念/自动出现节点」的组，其组外本体就是可并入的候选
    base_by_id = {n["id"]: n for n in g["nodes"] if not n["auto_created"]}
    base_by_entity = {n["entity_id"]: n for n in base_by_id.values() if n["entity_id"] is not None}
    group = None
    candidate = None
    for gtry in g["groups"]:
        for n in g["nodes"]:
            if n["auto_created"] and n["group_id"] == gtry["id"]:
                base = base_by_entity.get(n["entity_id"])
                if base is not None and base["group_id"] != gtry["id"]:
                    group, candidate = gtry, base
                    break
        if candidate:
            break
    assert candidate is not None, "应存在组外相关概念"
    members = [n for n in g["nodes"] if n["group_id"] == group["id"] and not n["auto_created"]]
    assert members
    name_counts = {}
    for n in g["nodes"]:
        name_counts[n["name"]] = name_counts.get(n["name"], 0) + 1
    removed = members[0]

    _set_fake_chat(monkeypatch, lambda s, u, k: {
        "name": group["name"] + "（整理）",
        "add": [candidate["name"], "不存在的概念"],
        "remove": [removed["name"], "不在组内的概念"],
        "reason": "把相关概念并入并移出不合适的成员",
    })
    r = client.post(f"/api/maps/{kmap}/local-regen", json={
        "kind": "group", "target": {"group_id": group["id"]}, "instruction": "更紧凑",
    })
    assert r.status_code == 200, r.text
    regen = r.json()
    assert regen["status"] == "ready" and regen["kind"] == "group"
    prop = regen["proposal"]
    assert prop["title"] == f"整理分组：{group['name']}"
    kinds = [(op["op"], op["kind"]) for op in prop["ops"]]
    assert ("update", "group") in kinds
    gop = next(op for op in prop["ops"] if op["kind"] == "group")
    assert gop["before"]["name"] == group["name"] and gop["after"]["name"] == group["name"] + "（整理）"
    cop_add = next(op for op in prop["ops"] if op["kind"] == "concept" and op["after"].get("group_id") == group["id"])
    assert cop_add["concept_id"] == candidate["id"]
    cop_rem = next(op for op in prop["ops"] if op["kind"] == "concept" and op["after"].get("group_id") is None)
    assert cop_rem["concept_id"] == removed["id"]
    assert any("不存在的概念" in n and "跳过" in n for n in prop["notes"])
    assert any("不在组内的概念" in n and "跳过" in n for n in prop["notes"])
    assert len(prop["ops"]) == 3

    ap = client.post(f"/api/local-regens/{regen['id']}/apply")
    assert ap.status_code == 200, ap.text
    assert ap.json()["counts"]["update"] == 3
    g1 = _graph(client, kmap)
    grp = next(x for x in g1["groups"] if x["id"] == group["id"])
    assert grp["name"] == group["name"] + "（整理）"
    assert next(n for n in g1["nodes"] if n["id"] == candidate["id"])["group_id"] == group["id"]
    assert next(n for n in g1["nodes"] if n["id"] == removed["id"])["group_id"] is None

    # 目标错误
    assert client.post(f"/api/maps/{kmap}/local-regen", json={"kind": "group", "target": {}}).status_code == 400
    assert client.post(f"/api/maps/{kmap}/local-regen", json={
        "kind": "group", "target": {"group_id": 99999}}).status_code == 404
    # 模型认为无需调整 → notes + 无 ops
    _set_fake_chat(monkeypatch, lambda s, u, k: {"name": grp["name"], "add": [], "remove": [], "reason": "无需调整"})
    regen2 = client.post(f"/api/maps/{kmap}/local-regen", json={
        "kind": "group", "target": {"group_id": group["id"]},
    }).json()
    assert regen2["proposal"]["ops"] == [] and any("无需调整" in n for n in regen2["proposal"]["notes"])


# ---------------------------------------------------------------- _apply_ops 跳过非法/失效操作

def test_apply_ops_skips_invalid_and_handles_delete():
    # 需要数据库已初始化：借用任意 client fixture 的库不现实，这里直接建临时库
    tmp = tempfile.mkdtemp(prefix="ultimind-p5-ops-")
    os.environ["ULTIMIND_DB"] = str(Path(tmp) / "ops.db")
    os.environ["ULTIMIND_MOCK"] = "1"
    try:
        init_db()
        with get_db() as conn:
            now = "2026-01-01T00:00:00Z"
            conn.execute("INSERT INTO maps(title, created_at, updated_at, graph_type) VALUES ('t', ?, ?, 'question')", (now, now))
            map_id = conn.execute("SELECT id FROM maps ORDER BY id DESC LIMIT 1").fetchone()["id"]
            e1 = conn.execute(
                "INSERT INTO concept_entities(map_id, kind, name, norm_key, definition, created_at, updated_at) "
                "VALUES (?, 'concept', 'A', 'a', 'defA', ?, ?)", (map_id, now, now)).lastrowid
            e2 = conn.execute(
                "INSERT INTO concept_entities(map_id, kind, name, norm_key, definition, created_at, updated_at) "
                "VALUES (?, 'concept', 'B', 'b', 'defB', ?, ?)", (map_id, now, now)).lastrowid
            c1 = conn.execute(
                "INSERT INTO concepts(map_id, entity_id, node_kind, name, norm_key, definition, definition_custom, "
                "context, origin, mastery, created_at, updated_at) VALUES (?, ?, 'concept', 'A', 'a', 'defA', 0, '', 'ai', '', ?, ?)",
                (map_id, e1, now, now)).lastrowid
            c2 = conn.execute(
                "INSERT INTO concepts(map_id, entity_id, node_kind, name, norm_key, definition, definition_custom, "
                "context, origin, mastery, created_at, updated_at) VALUES (?, ?, 'concept', 'B', 'b', 'defB', 0, '', 'ai', '', ?, ?)",
                (map_id, e2, now, now)).lastrowid
            r1 = conn.execute(
                "INSERT INTO relations(map_id, source_id, target_id, type, explanation, origin, created_at, updated_at) "
                "VALUES (?, ?, ?, 'requires', '', 'ai', ?, ?)", (map_id, c1, c2, now, now)).lastrowid
            ops = [
                {"op": "add", "kind": "concept", "name": "A", "definition": "dup"},            # 已存在 → skipped
                {"op": "add", "kind": "concept", "name": "", "definition": "x"},                # 无名 → skipped
                {"op": "add", "kind": "concept", "name": "C", "definition": "defC", "node_kind": "bogus",
                 "mastery": "weird", "origin": "hacker", "group_id": 99999},                    # 规范化
                {"op": "add", "kind": "relation", "source": "A", "target": "C", "type": "bogus"},  # 未知类型 → skipped
                {"op": "add", "kind": "relation", "source": "A", "target": "C", "type": "precedes"},  # 不适用问题图 → skipped
                {"op": "add", "kind": "relation", "source": "A", "target": "不存在", "type": "requires"},  # 端点缺失 → skipped
                {"op": "add", "kind": "relation", "source": "A", "target": "A", "type": "requires"},  # 自环 → skipped
                {"op": "add", "kind": "relation", "source": "A", "target": "C", "type": "requires"},  # ok
                {"op": "add", "kind": "relation", "source": "A", "target": "B", "type": "requires"},  # 重复 → skipped
                {"op": "update", "kind": "concept", "concept_id": 99999, "after": {"definition": "x"}},  # 不存在 → skipped
                {"op": "update", "kind": "concept", "concept_id": c1, "after": {"definition": "defA"}},  # 未变化 → skipped
                {"op": "update", "kind": "concept", "concept_id": c1, "after": {"mastery": "known", "context": "ctx"}},
                {"op": "update", "kind": "group", "group_id": 99999, "after": {"name": "x"}},   # 不存在 → skipped
                {"op": "delete", "kind": "relation", "relation_id": 99999},                     # 不存在 → skipped
                {"op": "delete", "kind": "concept", "concept_id": 99999},                       # 不存在 → skipped
                {"op": "delete", "kind": "concept", "concept_id": c2},                          # ok（连带删 r1）
                "not-a-dict",
            ]
            counts, notes = local_regen_service._apply_ops(conn, map_id, ops, "question")
            assert counts == {"add": 2, "update": 1, "delete": 1, "skipped": 12}, (counts, notes)
            c_row = conn.execute("SELECT id, node_kind, mastery, origin, context, definition FROM concepts WHERE name = 'C'").fetchone()
            assert c_row["node_kind"] == "concept" and c_row["mastery"] == "" and c_row["origin"] == "ai"
            assert c_row["definition"] == "defC" and c_row["context"] == ""
            a_row = conn.execute("SELECT mastery, context FROM concepts WHERE id = ?", (c1,)).fetchone()
            assert a_row["mastery"] == "known" and a_row["context"] == "ctx"
            assert conn.execute("SELECT COUNT(*) FROM concepts WHERE name = 'B'").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM relations WHERE id = ?", (r1,)).fetchone()[0] == 0
            assert any("端点不在图中" in n for n in notes)
            assert any("不适用于当前图类型" in n for n in notes)
            # 删除概念 C 后 requires 边级联删除
            counts2, _ = local_regen_service._apply_ops(
                conn, map_id, [{"op": "delete", "kind": "concept", "concept_id": c_row["id"]}], "question")
            assert counts2["delete"] == 1
            assert conn.execute("SELECT COUNT(*) FROM relations WHERE map_id = ?", (map_id,)).fetchone()[0] == 0
    finally:
        os.environ.pop("ULTIMIND_DB", None)
