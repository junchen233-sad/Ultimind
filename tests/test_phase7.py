"""Phase 7 测试：提示词调优配套的整合护栏。

覆盖：
- 问题图全局整合 merges 跳过跨 node_kind 的合并（题目 / 答案 / 步骤 / 知识不能互并），
  步骤不会被并进知识导致 has_step / step_uses 失效；同时给出警告
- 同 node_kind 的合并仍正常执行（关系端点随之重映射）
- 非问题图（知识点 / 课程）不受该护栏影响，照常合并
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="ultimind-p7-")
os.environ.setdefault("ULTIMIND_MOCK", "1")
os.environ.setdefault("ULTIMIND_DB", str(Path(_TMP) / "p7.db"))

from app import extraction  # noqa: E402


def _question_payload() -> dict:
    return {
        "concepts": [
            {"name": "求极限 sin x / x", "definition": "", "node_kind": "question", "role": "", "mastery": ""},
            {"name": "极限", "definition": "趋近的值", "node_kind": "concept", "role": "", "mastery": ""},
            {"name": "夹逼定理", "definition": "夹逼准则", "node_kind": "concept", "role": "", "mastery": "known"},
            {"name": "使用夹逼定理", "definition": "构造不等式后夹逼", "node_kind": "step", "role": "", "mastery": ""},
        ],
        "relations": [
            {"source": "求极限 sin x / x", "target": "极限", "type": "requires", "explanation": "r1"},
            {"source": "求极限 sin x / x", "target": "使用夹逼定理", "type": "has_step", "explanation": "r2"},
            {"source": "使用夹逼定理", "target": "夹逼定理", "type": "step_uses", "explanation": "r3"},
        ],
        "groups": [],
        "warnings": [],
    }


def test_question_consolidation_skips_cross_kind_merge():
    payload = _question_payload()
    data = {
        "entry": "",
        "groups": [],
        # 知识「极限」想并掉步骤「使用夹逼定理」→ 跨 node_kind，必须跳过
        "merges": [{"keep": "极限", "drop": ["使用夹逼定理"], "definition": ""}],
        "relations_add": [],
        "relations_remove": [],
    }
    out = extraction.apply_consolidation(payload, data, "question")
    names = [c["name"] for c in out["concepts"]]
    assert names == ["求极限 sin x / x", "极限", "夹逼定理", "使用夹逼定理"]
    kinds = {c["name"]: c["node_kind"] for c in out["concepts"]}
    assert kinds["使用夹逼定理"] == "step" and kinds["极限"] == "concept"
    rels = {(r["source"], r["target"], r["type"]) for r in out["relations"]}
    assert ("求极限 sin x / x", "使用夹逼定理", "has_step") in rels
    assert ("使用夹逼定理", "夹逼定理", "step_uses") in rels
    assert any("跳过 1 组跨节点种类的合并" in w for w in out["warnings"]), out["warnings"]


def test_question_consolidation_still_merges_same_kind():
    payload = _question_payload()
    data = {
        "entry": "",
        "groups": [],
        # 同是 concept：极限 并入 夹逼定理（保留已掌握），requires 端点应重映射
        "merges": [{"keep": "夹逼定理", "drop": ["极限"], "definition": "合并后的说明"}],
        "relations_add": [],
        "relations_remove": [],
    }
    out = extraction.apply_consolidation(payload, data, "question")
    names = [c["name"] for c in out["concepts"]]
    assert "极限" not in names and "夹逼定理" in names and "使用夹逼定理" in names
    merged = next(c for c in out["concepts"] if c["name"] == "夹逼定理")
    assert merged["mastery"] == "known" and merged["definition"] == "合并后的说明"
    rels = {(r["source"], r["target"], r["type"]) for r in out["relations"]}
    assert ("求极限 sin x / x", "夹逼定理", "requires") in rels
    assert not any("跨节点种类" in w for w in out["warnings"])


def test_non_question_consolidation_merges_freely():
    payload = {
        "concepts": [
            {"name": "物质的转化", "definition": "A", "context": "", "group": ""},
            {"name": "物质转化", "definition": "B", "context": "", "group": ""},
            {"name": "盐", "definition": "盐类", "context": "", "group": ""},
        ],
        "relations": [
            {"source": "物质转化", "target": "盐", "type": "related", "explanation": "r1"},
        ],
        "groups": [],
        "warnings": [],
    }
    data = {
        "entry": "",
        "groups": [],
        "merges": [{"keep": "物质的转化", "drop": ["物质转化"], "definition": ""}],
        "relations_add": [],
        "relations_remove": [],
    }
    out = extraction.apply_consolidation(payload, data, "knowledge")
    assert [c["name"] for c in out["concepts"]] == ["物质的转化", "盐"]
    rels = {(r["source"], r["target"], r["type"]) for r in out["relations"]}
    assert rels == {("物质的转化", "盐", "related")}
    assert not any("跨节点种类" in w for w in out["warnings"])
