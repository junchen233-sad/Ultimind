#!/usr/bin/env python3
"""抽取质量评测：在一组资料上跑三阶段抽取（骨架 → 逐段 → 全局整合），输出指标表与 JSON。

用法（在项目根目录）：
  # 演示模式（三类图都使用内置 mock 模板）
  .venv/bin/python scripts/eval_extraction.py --mock
  .venv/bin/python scripts/eval_extraction.py --mock --graph-type course
  .venv/bin/python scripts/eval_extraction.py --mock --graph-type question --learner-known "会求导" --learner-goal 掌握

  # 真实模型：默认跑对应类型的样本（知识点：示例文档 + samples/eval/*.txt；
  # 课程：samples/eval/course/*.txt；问题：samples/eval/question/*.txt）；可指定模型做 A/B
  .venv/bin/python scripts/eval_extraction.py --model deepseek/deepseek-v4.1-flash-1214-discount
  .venv/bin/python scripts/eval_extraction.py --graph-type course --docs samples/eval/course/一次函数.txt
  .venv/bin/python scripts/eval_extraction.py --graph-type question --learner-known "会因式分解" --learner-detail 详细

通用指标（越小越好的项标了 ↓，其余越大越好）：
  concepts / relations   概念（节点）数、关系数
  max_deg / hubs / orphans   最大度数、星型枢纽数（度 > 6）、孤立概念数 ↓
  groups / group_cov / ungrouped   主题分组数、分组覆盖率、未分组概念数 ↓
  entry                  入口节点
  score                  综合启发式得分 0~100（按图类型口径不同，仅用于同口径对比）

知识点图（knowledge）：
  drawn / related        画在画布上的关系数、related 关系数
  cross_group            跨组画布关系占比 ↓（越低说明分组越内聚）
  hierarchy              层级关系（is_a + part_of）占画布关系比例

课程图（course）：
  trunk / branch         主干概念数、侧枝概念数
  trunk_conn             主干是否单一连通（1/0）
  sources / sinks        主干入度为 0 / 出度为 0 的节点数（应各为 1）
  branch_attached        能连到主干的侧枝占比

问题图（question）：
  question / answer / step / concept   四类节点数
  requires               前置关系数
  shared_prereq          被 ≥2 个节点共同依赖的共享前置知识数
  layers                 前置 DAG 最长链层数（-1 表示有环）
  boundary / boundary_ok 已掌握边界节点数、边界节点无出向前置（1/0）
  acyclic                requires 是否无环（1/0）
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections import Counter, deque
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DRAWN_TYPES = {"causal", "derives", "is_a", "part_of", "opposes", "institutional"}
HUB_DEGREE = 6


def _read_doc(path: Path) -> tuple[str, str]:
    title = path.stem
    text = path.read_text(encoding="utf-8", errors="ignore").strip()
    return title, text


def collect_docs(args) -> list[Path]:
    gtype = getattr(args, "graph_type", None) or "knowledge"
    if args.docs:
        return [Path(p) for p in args.docs]
    if args.dir:
        base = Path(args.dir)
        return sorted(p for p in base.iterdir() if p.suffix.lower() in (".txt", ".md") and p.is_file())
    if gtype == "knowledge":
        docs: list[Path] = []
        sample = ROOT / "samples" / "认知负荷理论.txt"
        if sample.exists():
            docs.append(sample)
        eval_dir = ROOT / "samples" / "eval"
        if eval_dir.exists():
            docs.extend(sorted(p for p in eval_dir.iterdir() if p.suffix.lower() in (".txt", ".md") and p.is_file()))
        return docs
    type_dir = ROOT / "samples" / "eval" / gtype
    if type_dir.exists():
        return sorted(p for p in type_dir.iterdir() if p.suffix.lower() in (".txt", ".md") and p.is_file())
    return []


def _longest_path(nodes: set[str], edges: list[tuple[str, str]]) -> int:
    """DAG 最长链节点数；有环返回 -1。"""
    indeg = {n: 0 for n in nodes}
    adj: dict[str, list[str]] = {}
    for s, t in edges:
        if s in indeg and t in indeg and s != t:
            adj.setdefault(s, []).append(t)
            indeg[t] += 1
    q = deque([n for n, d in indeg.items() if d == 0])
    depth = {n: 1 for n in nodes}
    seen = 0
    while q:
        cur = q.popleft()
        seen += 1
        for nxt in adj.get(cur, ()):
            if depth[cur] + 1 > depth.get(nxt, 1):
                depth[nxt] = depth[cur] + 1
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                q.append(nxt)
    if seen < len(nodes):
        return -1
    return max(depth.values()) if depth else 0


def score_knowledge(m: dict) -> float:
    """知识点图启发式综合分（0~100），只用于同一批资料 / 同一口径下的相对比较。"""
    score = 100.0
    score -= min(20.0, max(0.0, (m["concepts_per_1000"] - 5.0) * 3.0))
    score -= min(15.0, m["hubs"] * 5.0)
    score -= min(12.0, m["orphans"] * 4.0)
    score += 10.0 * m["group_cov"]
    score -= min(10.0, m["ungrouped"] * 2.0)
    if not m["entry"]:
        score -= 5.0
    if m["cross_group"] > 0.5:
        score -= 5.0
    return round(max(0.0, min(100.0, score)), 1)


def score_course(m: dict) -> float:
    """课程图：主干清晰、单源单汇、侧枝挂接、避免星型。"""
    score = 100.0
    score -= min(20.0, max(0.0, (m["concepts_per_1000"] - 6.0) * 3.0))
    score -= min(15.0, m["hubs"] * 5.0)
    score -= min(12.0, m["orphans"] * 4.0)
    if m["trunk"] < 3:
        score -= 25.0
    if not m["trunk_conn"]:
        score -= 25.0
    if m["sources"] != 1:
        score -= 10.0 * min(2, abs(m["sources"] - 1))
    if m["sinks"] != 1:
        score -= 10.0 * min(2, abs(m["sinks"] - 1))
    score += 10.0 * m["branch_attached"]
    if not m["entry"]:
        score -= 5.0
    return round(max(0.0, min(100.0, score)), 1)


def score_question(m: dict) -> float:
    """问题图：无环、共享前置、边界不展开、步骤完整。"""
    score = 100.0
    score -= min(20.0, max(0.0, (m["concepts_per_1000"] - 8.0) * 3.0))
    score -= min(15.0, m["hubs"] * 5.0)
    score -= min(12.0, m["orphans"] * 4.0)
    if not m["acyclic"]:
        score -= 30.0
    qn, an = m["kinds"].get("question", 0), m["kinds"].get("answer", 0)
    if qn == 0 or an == 0:
        score -= 15.0
    elif an < qn:
        score -= 8.0
    if m["steps"] == 0:
        score -= 10.0
    if not m["boundary_ok"]:
        score -= 10.0
    if m["shared_prereq"] == 0 and m["kinds"].get("concept", 0) >= 4:
        score -= 5.0
    if qn >= 2 and m.get("shared_used", 0) == 0:
        score -= 5.0
    if m.get("short_title_ratio", 1.0) < 1.0:
        score -= 5.0
    if qn >= 2 and m.get("fulltext", 0) == 0:
        score -= 5.0
    if not m["entry"]:
        score -= 5.0
    return round(max(0.0, min(100.0, score)), 1)


def _course_extra(concepts: list[dict], relations: list[dict]) -> dict:
    trunk = [c for c in concepts if str(c.get("role") or "") == "trunk"]
    branch = [c for c in concepts if str(c.get("role") or "") == "branch"]
    tnames = {str(c.get("name") or "") for c in trunk}
    tedges = [
        (str(r.get("source") or ""), str(r.get("target") or ""))
        for r in relations
        if str(r.get("type") or "") == "precedes"
        and str(r.get("source") or "") in tnames and str(r.get("target") or "") in tnames
    ]
    und: dict[str, set[str]] = {n: set() for n in tnames}
    outd = {n: 0 for n in tnames}
    ind = {n: 0 for n in tnames}
    for s, t in tedges:
        und[s].add(t)
        und[t].add(s)
        outd[s] += 1
        ind[t] += 1
    comps = 0
    seen: set[str] = set()
    for n in tnames:
        if n in seen:
            continue
        comps += 1
        stack = [n]
        seen.add(n)
        while stack:
            cur = stack.pop()
            for nxt in und[cur]:
                if nxt not in seen:
                    seen.add(nxt)
                    stack.append(nxt)
    sources = sum(1 for n in tnames if ind[n] == 0 and outd[n] > 0)
    sinks = sum(1 for n in tnames if outd[n] == 0 and ind[n] > 0)
    all_names = {str(c.get("name") or "") for c in concepts}
    touched: set[str] = set()
    for r in relations:
        touched.add(str(r.get("source") or ""))
        touched.add(str(r.get("target") or ""))
    branch_names = {str(c.get("name") or "") for c in branch}
    attached = sum(1 for n in branch_names if n in touched) if branch_names else 0
    return {
        "trunk": len(trunk),
        "branch": len(branch),
        "trunk_conn": 1 if (tnames and comps == 1) else 0,
        "sources": sources,
        "sinks": sinks,
        "branch_attached": round(attached / len(branch_names), 2) if branch_names else 1.0,
        "trunk_nodes": len(all_names & tnames),
    }


def _question_extra(concepts: list[dict], relations: list[dict]) -> dict:
    kinds = Counter(str(c.get("node_kind") or "concept") for c in concepts)
    concept_names = {str(c.get("name") or "") for c in concepts if str(c.get("node_kind") or "concept") == "concept"}
    req = [
        (str(r.get("source") or ""), str(r.get("target") or ""))
        for r in relations
        if str(r.get("type") or "") == "requires"
    ]
    in_src: dict[str, set[str]] = {}
    for s, t in req:
        in_src.setdefault(t, set()).add(s)
    shared = sum(1 for n in concept_names if len(in_src.get(n, set())) >= 2)
    all_nodes = {str(c.get("name") or "") for c in concepts}
    acyclic = _longest_path(all_nodes, req) > 0 if all_nodes else True
    concept_req = [(s, t) for s, t in req if s in concept_names and t in concept_names]
    layers = _longest_path(concept_names, concept_req) if concept_names else 0
    boundary_norms = {str(c.get("name") or "") for c in concepts if str(c.get("mastery") or "") == "known"}
    boundary_violations = sum(1 for s, _ in req if s in boundary_norms)
    # v0.7 多小问：每个小问 = question 短标题 + 自己的 answer + 自己的步骤链（has_step / step_next）
    qnames = [str(c.get("name") or "") for c in concepts if str(c.get("node_kind") or "concept") == "question"]
    has_answer = {
        (str(r.get("source") or ""), str(r.get("target") or ""))
        for r in relations if str(r.get("type") or "") == "has_answer"
    }
    answered = sum(1 for q in qnames if any(s == q and t in all_nodes for s, t in has_answer))
    has_step = {
        (str(r.get("source") or ""), str(r.get("target") or ""))
        for r in relations if str(r.get("type") or "") == "has_step"
    }
    step_next: dict[str, list[str]] = {}
    for r in relations:
        if str(r.get("type") or "") == "step_next":
            step_next.setdefault(str(r.get("source") or ""), []).append(str(r.get("target") or ""))
    step_uses: dict[str, set[str]] = {}
    for r in relations:
        if str(r.get("type") or "") == "step_uses":
            step_uses.setdefault(str(r.get("source") or ""), set()).add(str(r.get("target") or ""))
    req_from: dict[str, set[str]] = {}
    for s_, t_ in req:
        req_from.setdefault(s_, set()).add(t_)

    def _concepts_of_question(q: str) -> set[str]:
        out: set[str] = set()
        seen_steps: set[str] = set()
        stack = [t for s_, t in has_step if s_ == q]
        while stack:
            st = stack.pop()
            if st in seen_steps:
                continue
            seen_steps.add(st)
            for c in step_uses.get(st, set()):
                out.add(c)
            for nxt in step_next.get(st, []):
                stack.append(nxt)
        return out

    q_concepts = {q: _concepts_of_question(q) for q in qnames}

    def _closure(names: set[str]) -> set[str]:
        out = set(names)
        stack = list(names)
        while stack:
            cur = stack.pop()
            for nxt in req_from.get(cur, set()):
                if nxt not in out:
                    out.add(nxt)
                    stack.append(nxt)
        return out

    use_count: dict[str, int] = {}
    for q in qnames:
        for c in _closure(q_concepts.get(q, set())):
            use_count[c] = use_count.get(c, 0) + 1
    shared_used = sum(1 for c in concept_names if use_count.get(c, 0) >= 2)
    titles = [str(c.get("name") or "") for c in concepts]
    short_ok = sum(1 for t in titles if 0 < len(t) <= 20)
    fulltext = sum(1 for c in concepts if str(c.get("full_text") or "").strip())
    return {
        "kinds": dict(kinds),
        "question": kinds.get("question", 0),
        "answer": kinds.get("answer", 0),
        "step": kinds.get("step", 0),
        "concept": kinds.get("concept", 0),
        "steps": kinds.get("step", 0),
        "requires": len(req),
        "shared_prereq": shared,
        "layers": layers,
        "boundary": len(boundary_norms),
        "boundary_ok": 1 if boundary_violations == 0 else 0,
        "acyclic": 1 if acyclic else 0,
        "questions": len(qnames),
        "answered": answered,
        "shared_used": shared_used,
        "short_title_ratio": round(short_ok / len(titles), 2) if titles else 1.0,
        "fulltext": fulltext,
    }


def metrics_for(payload: dict, text: str, graph_type: str = "knowledge") -> dict:
    gtype = (graph_type or "knowledge").strip().lower()
    concepts = [c for c in (payload.get("concepts") or []) if isinstance(c, dict)]
    relations = [r for r in (payload.get("relations") or []) if isinstance(r, dict)]
    group_of = {str(c.get("name") or ""): str(c.get("group") or "") for c in concepts}
    type_counts: dict[str, int] = {}
    deg: dict[str, int] = {}
    cross = 0
    hierarchy = 0
    drawn = 0
    counted_types = DRAWN_TYPES if gtype == "knowledge" else None
    for r in relations:
        rtype = str(r.get("type") or "")
        type_counts[rtype] = type_counts.get(rtype, 0) + 1
        if counted_types is not None and rtype not in counted_types:
            continue
        drawn += 1
        s, t = str(r.get("source") or ""), str(r.get("target") or "")
        deg[s] = deg.get(s, 0) + 1
        deg[t] = deg.get(t, 0) + 1
        if rtype in ("is_a", "part_of"):
            hierarchy += 1
        gs, gt = group_of.get(s, ""), group_of.get(t, "")
        if gs and gt and gs != gt:
            cross += 1
    related = len(relations) - drawn
    degrees = [deg.get(str(c.get("name") or ""), 0) for c in concepts]
    hubs = sum(1 for d in degrees if d > HUB_DEGREE)
    orphans = sum(1 for d in degrees if d == 0)
    grouped = sum(1 for c in concepts if str(c.get("group") or "").strip())
    groups = [g for g in (payload.get("groups") or []) if isinstance(g, dict) and g.get("name")]
    chars = max(1, len(text))
    entry = str(payload.get("entry") or "")
    entry_ok = bool(entry) and any(str(c.get("name") or "") == entry for c in concepts)
    m = {
        "graph_type": gtype,
        "chars": len(text),
        "concepts": len(concepts),
        "relations": len(relations),
        "drawn": drawn,
        "related": related,
        "type_counts": type_counts,
        "max_deg": max(degrees) if degrees else 0,
        "avg_deg": round(sum(degrees) / len(degrees), 2) if degrees else 0.0,
        "hubs": hubs,
        "orphans": orphans,
        "groups": len(groups),
        "group_cov": round(grouped / len(concepts), 2) if concepts else 0.0,
        "ungrouped": len(concepts) - grouped,
        "cross_group": round(cross / drawn, 2) if drawn else 0.0,
        "hierarchy": round(hierarchy / drawn, 2) if drawn else 0.0,
        "entry": entry if entry_ok else "",
        "concepts_per_1000": round(len(concepts) * 1000.0 / chars, 2),
        "relations_per_concept": round(len(relations) / len(concepts), 2) if concepts else 0.0,
        "warnings": len(payload.get("warnings") or []),
    }
    if gtype == "course":
        m.update(_course_extra(concepts, relations))
        m["score"] = score_course(m)
    elif gtype == "question":
        m.update(_question_extra(concepts, relations))
        m["score"] = score_question(m)
    else:
        m["score"] = score_knowledge(m)
    return m


def _learner_from_args(args) -> dict:
    profile: dict = {}
    if args.learner_known:
        profile["known"] = args.learner_known
    if args.learner_goal:
        profile["goal"] = args.learner_goal
    if args.learner_detail:
        profile["detail"] = args.learner_detail
    if args.learner_methods:
        profile["methods"] = args.learner_methods
    if args.learner_stage:
        profile["stage"] = args.learner_stage
    return profile


def run_eval(args) -> list[dict]:
    from app import extraction

    if args.mock:
        os.environ["ULTIMIND_MOCK"] = "1"
    elif args.live:
        os.environ["ULTIMIND_MOCK"] = "0"
    gtype = (args.graph_type or "knowledge").strip().lower()
    profile = _learner_from_args(args)
    docs = collect_docs(args)
    if not docs:
        raise SystemExit("没有找到可评测的资料文件")
    results: list[dict] = []
    for path in docs:
        if not path.exists():
            print(f"跳过不存在的资料：{path}", file=sys.stderr)
            continue
        title, text = _read_doc(path)
        t0 = time.time()
        try:
            from app import llm as _llm
            _llm.start_usage()
            try:
                payload = extraction.extract_document(
                    title, text, prompt=args.prompt or "", model=args.model or None,
                    graph_type=gtype, learner_profile=profile or None,
                    reasoning=getattr(args, "reasoning", "") or None,
                )
            finally:
                used = _llm.stop_usage()
            m = metrics_for(payload, text, graph_type=gtype)
            m["status"] = "ok"
            m["seconds"] = round(time.time() - t0, 1)
            m["usage"] = used
            m["groups_detail"] = [
                {"name": g.get("name"), "summary": g.get("summary", ""),
                 "count": sum(1 for c in payload.get("concepts") or [] if c.get("group") == g.get("name"))}
                for g in payload.get("groups") or [] if isinstance(g, dict)
            ]
            m["warnings_detail"] = list(payload.get("warnings") or [])[:8]
        except Exception as exc:  # 单篇失败不影响其余资料
            m = {"title": title, "path": str(path), "status": "error", "error": str(exc)[:300],
                 "seconds": round(time.time() - t0, 1), "graph_type": gtype}
        m["title"] = title
        m["path"] = str(path)
        m["model"] = args.model or "(default)"
        m["reasoning"] = getattr(args, "reasoning", "") or "(default)"
        m["learner"] = profile
        results.append(m)
        print(f"[{m['status']}] {title}  ({gtype})  {m['seconds']}s  score={m.get('score', '-')}", flush=True)
    return results


COMMON_COLS = [("title", "资料"), ("status", "状态"), ("graph_type", "类型")]
TYPE_COLS = {
    "knowledge": [
        ("concepts", "概念"), ("drawn", "画布边"), ("related", "related"),
        ("max_deg", "最大度"), ("hubs", "枢纽"), ("orphans", "孤立"), ("groups", "分组"),
        ("group_cov", "分组覆盖"), ("cross_group", "跨组边"), ("hierarchy", "层级比"),
        ("entry", "入口"), ("score", "得分"),
    ],
    "course": [
        ("concepts", "概念"), ("relations", "关系"), ("trunk", "主干"), ("branch", "侧枝"),
        ("trunk_conn", "主干连通"), ("sources", "源"), ("sinks", "汇"),
        ("branch_attached", "侧枝挂接"), ("max_deg", "最大度"), ("hubs", "枢纽"),
        ("orphans", "孤立"), ("groups", "分组"), ("entry", "入口"), ("score", "得分"),
    ],
    "question": [
        ("concepts", "节点"), ("question", "题"), ("answer", "答"), ("answered", "题答齐"), ("step", "步骤"),
        ("concept", "知识"), ("requires", "前置边"), ("shared_prereq", "共享前置"), ("shared_used", "共享知识"),
        ("layers", "层数"), ("boundary", "边界"), ("boundary_ok", "边界无展开"),
        ("short_title_ratio", "短标题率"), ("fulltext", "完整文本"),
        ("acyclic", "无环"), ("max_deg", "最大度"), ("hubs", "枢纽"), ("orphans", "孤立"),
        ("entry", "入口"), ("score", "得分"),
    ],
}


def _table(results: list[dict], cols: list[tuple[str, str]]) -> list[str]:
    lines = ["| " + " | ".join(c[1] for c in cols) + " |", "| " + " | ".join("---" for _ in cols) + " |"]
    for r in results:
        row = []
        for key, _ in cols:
            val = r.get(key, "")
            if key == "entry" and val:
                val = f"✓ {val}"
            row.append(str(val))
        lines.append("| " + " | ".join(row) + " |")
    return lines


def format_markdown(results: list[dict]) -> str:
    parts: list[str] = []
    for gt in ("knowledge", "course", "question"):
        rs = [r for r in results if (r.get("graph_type") or "knowledge") == gt]
        if not rs:
            continue
        cols = COMMON_COLS + TYPE_COLS[gt] + [("seconds", "耗时s")]
        lines = _table(rs, cols)
        ok = [r for r in rs if r.get("status") == "ok"]
        if ok:
            avg = round(sum(r.get("score", 0) for r in ok) / len(ok), 1)
            lines.append("")
            lines.append(f"共 {len(ok)}/{len(rs)} 篇成功；平均得分 {avg}。")
        parts.append("\n".join(lines))
    return "\n\n".join(parts)


def main() -> None:
    parser = argparse.ArgumentParser(description="Ultimind 抽取质量评测（支持知识点 / 课程 / 问题三类图）")
    parser.add_argument("--docs", nargs="*", help="要评测的资料文件（.txt/.md）")
    parser.add_argument("--dir", help="评测目录（目录下所有 .txt/.md）")
    parser.add_argument("--graph-type", choices=["knowledge", "course", "question"], default="knowledge",
                        help="图类型：knowledge 知识点（默认）/ course 课程 / question 问题")
    parser.add_argument("--learner-known", default="", help="学习者参数：已有知识")
    parser.add_argument("--learner-goal", default="", choices=["", "了解", "理解", "掌握", "迁移"],
                        help="学习者参数：目标理解程度")
    parser.add_argument("--learner-detail", default="", choices=["", "精简", "标准", "详细"],
                        help="学习者参数：期望详细程度")
    parser.add_argument("--learner-methods", default="", help="学习者参数：允许使用的方法")
    parser.add_argument("--learner-stage", default="", help="学习者参数：学段（小学/初中/高中/大学/其他）")
    parser.add_argument("--mock", action="store_true", help="强制演示模式（使用内置 mock 模板）")
    parser.add_argument("--live", action="store_true", help="强制真实模型（忽略 .env 里的 ULTIMIND_MOCK）")
    parser.add_argument("--model", default="", help="覆盖生成模型（A/B 对比用）")
    parser.add_argument("--prompt", default="", help="附加提示词（同导入弹窗）")
    parser.add_argument("--reasoning", default="", choices=["", "off", "low", "medium", "high"],
                        help="思考档位（留空跟随 ULTIMIND_REASONING；可做档位 A/B 评测）")
    parser.add_argument("--out", default="", help="把 Markdown 报告写到这个文件（例如 /tmp/um/eval.md）")
    parser.add_argument("--json-out", default="", help="把完整指标 JSON 写到这个文件")
    args = parser.parse_args()

    results = run_eval(args)
    md = format_markdown(results)
    print("\n" + md)
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(md + "\n", encoding="utf-8")
    if args.json_out:
        json_path = Path(args.json_out)
        json_path.parent.mkdir(parents=True, exist_ok=True)
        json_path.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
