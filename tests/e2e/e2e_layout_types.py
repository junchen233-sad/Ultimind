"""Phase 3 e2e：三类图（课程 course-flow / 问题 question-dag / 知识点 islands）经后端生成入库后前端渲染检查。"""
import json
import os
import sys
import time
import traceback
import urllib.request

from playwright.sync_api import sync_playwright

BASE = os.environ.get("ULTIMIND_E2E_BASE", "http://127.0.0.1:8766")
OUT = os.environ.get("ULTIMIND_E2E_OUT", os.path.join(os.path.dirname(os.path.abspath(__file__)), "shots"))
os.makedirs(OUT, exist_ok=True)
RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (f" :: {detail}" if detail else ""), flush=True)
    return bool(cond)


def api(method, path, body=None):
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(BASE + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        raw = resp.read().decode("utf-8")
        return json.loads(raw) if raw else {}


def wait_status(import_id, wanted, timeout=30.0):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        last = api("GET", f"/api/imports/{import_id}")
        if last.get("status") in wanted:
            return last
        time.sleep(0.25)
    raise RuntimeError(f"import {import_id} 未在 {timeout}s 内进入 {wanted}，当前 {last.get('status') if last else '?'}: {last.get('error') if last else ''}")


def make_map(kind):
    if kind == "course":
        body = {
            "title": "一次函数",
            "text": "一次函数单元讲义：变量与函数、一次函数的概念、图象、性质、待定系数法与应用。",
            "graph_type": "course",
            "type_source": "user",
            "learner_profile": {"known": "只学过一元一次方程，没接触过坐标系", "goal": "理解", "detail": "标准"},
            "new_map_title": "一次函数 · 课程",
        }
    elif kind == "question":
        body = {
            "title": "求极限 sinx/x",
            "text": "题目：求极限 lim(x→0) sin x / x。参考答案：该极限等于 1。解答过程：识别 0/0 型未定式，用单位圆面积构造夹逼，应用夹逼定理，取极限得 1。",
            "graph_type": "question",
            "type_source": "user",
            "learner_profile": {"known": "已学高中函数、三角、不等式", "goal": "掌握", "detail": "标准"},
            "new_map_title": "求极限 · 问题",
        }
    else:
        body = {
            "title": "认知负荷理论",
            "text": "认知负荷理论认为工作记忆容量有限，教学设计应减少外在认知负荷、管理内在认知负荷并促进相关认知负荷。",
            "graph_type": "knowledge",
            "type_source": "user",
            "new_map_title": "认知负荷 · 知识点",
        }
    created = api("POST", "/api/imports/text", body)
    import_id = created["import_id"]
    bundle = wait_status(import_id, {"awaiting_review", "failed"})
    if bundle.get("status") == "failed":
        raise RuntimeError(f"{kind} 导入失败：{bundle.get('error')}")
    selected = {
        "concepts": [{
            "name": c.get("name", ""), "definition": c.get("definition", ""), "context": c.get("context", ""),
            "group": c.get("group", ""), "node_kind": c.get("node_kind"), "role": c.get("role"),
            "mastery": c.get("mastery"), "alias": c.get("alias"), "origin": c.get("origin"),
            "evidence": c.get("evidence"),
        } for c in bundle.get("concepts") or []],
        "relations": [{
            "source": r.get("source", ""), "target": r.get("target", ""), "type": r.get("type", ""),
            "explanation": r.get("explanation", ""), "origin": r.get("origin"), "evidence": r.get("evidence"),
        } for r in bundle.get("relations") or []],
    }
    res = api("POST", f"/api/imports/{import_id}/confirm", selected)
    return {
        "import_id": import_id, "map_id": res.get("map_id") or bundle.get("map_id"),
        "concepts": len(bundle.get("concepts") or []), "relations": len(bundle.get("relations") or []),
        "bundle": bundle,
    }


def main():
    made = {k: make_map(k) for k in ("course", "question", "knowledge")}
    for k, info in made.items():
        print(f"{k}: map={info['map_id']} concepts={info['concepts']} relations={info['relations']}", flush=True)
        check(f"{k} 导入并入库成功", bool(info["map_id"]) and info["concepts"] > 0 and info["relations"] > 0)

    course_id = made["course"]["map_id"]
    question_id = made["question"]["map_id"]
    knowledge_id = made["knowledge"]["map_id"]

    with sync_playwright() as p:
        browser = p.chromium.launch()
        context = browser.new_context(viewport={"width": 1440, "height": 900}, device_scale_factor=1)
        page = context.new_page()
        errors = []
        page.on("console", lambda m: errors.append(f"console.{m.type}: {m.text}") if (m.type == "error" and "Failed to load resource" not in m.text) else None)
        page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))

        page.goto(BASE, wait_until="domcontentloaded")
        page.wait_for_selector("#tree-root [data-open-map]", timeout=8000)

        def open_map(map_id):
            page.click(f'#tree-root [data-open-map="{map_id}"]')
            page.wait_for_function(
                f"() => __ultimind.currentMapId === {map_id} && __ultimind.cy && __ultimind.graph.nodes.length > 0",
                timeout=10000,
            )
            page.wait_for_timeout(600)

        def canvas_info():
            return page.evaluate("""() => {
              const cy = __ultimind.cy;
              const L = __ultimind.layout;
              const conceptNodes = cy.nodes('[kind = "concept"]');
              const bb = conceptNodes.boundingBox();
              const pos = {};
              conceptNodes.forEach((n) => { const p = n.position(); pos[n.data('nid')] = { x: p.x, y: p.y }; });
              return {
                mode: L.mode, degraded: !!L.degraded, graphType: L.graphType,
                entry: L.entry, trunkIds: L.trunkIds || [], layers: L.layers || {},
                boundaryIds: L.boundaryIds || [], foldableIds: L.foldableIds || [],
                clusters: (L.clusters || []).map((c) => ({ name: c.name, label: c.label, n: c.nodeIds.length, band: !!c.band })),
                nodeCount: conceptNodes.length,
                edgeCount: cy.edges('[kind = "edge"]').length,
                portalCount: cy.nodes('[kind = "portal"]').length,
                crossEdgeCount: cy.edges('edge.cross-edge').length,
                clusterCount: cy.nodes('[kind = "cluster"]').length,
                badgeCount: cy.nodes('[kind = "badge"].boundary-badge').length,
                boundaryCls: conceptNodes.filter((n) => n.hasClass('boundary')).map((n) => n.data('nid')),
                trunkCls: conceptNodes.filter((n) => n.hasClass('trunk')).map((n) => n.data('nid')),
                qCls: conceptNodes.filter((n) => n.hasClass('q-question')).length,
                aCls: conceptNodes.filter((n) => n.hasClass('q-answer')).length,
                sCls: conceptNodes.filter((n) => n.hasClass('q-step')).length,
                stemCls: conceptNodes.filter((n) => n.hasClass('q-stem_group')).length,
                condCls: conceptNodes.filter((n) => n.hasClass('q-condition') && !n.hasClass('small')).length,
                smallCount: conceptNodes.filter((n) => n.hasClass('small')).length,
                hiddenSmallCount: conceptNodes.filter((n) => n.hasClass('hidden-small')).length,
                hiddenSmallAllHidden: conceptNodes.filter((n) => n.hasClass('hidden-small')).every((n) => n.style('display') === 'none'),
                visibleSmallCount: conceptNodes.filter((n) => n.hasClass('small') && !n.hasClass('hidden-small')).length,
                bb: { w: bb.w, h: bb.h },
                pos,
                warnings: L.warnings || [],
              };
            }""")

        # ---------------- 课程图 ----------------
        open_map(course_id)
        ci = canvas_info()
        graph_c = api("GET", f"/api/maps/{course_id}/graph")
        check("课程图前端分派到 course-flow", ci["mode"] == "course-flow" and ci["degraded"] is False, f"{ci['mode']}/{ci['degraded']}")
        check("课程图节点数与边数正确",
              ci["nodeCount"] == len(graph_c["nodes"]) and ci["edgeCount"] == len(graph_c["edges"]),
              f"nodes {ci['nodeCount']}/{len(graph_c['nodes'])} edges {ci['edgeCount']}/{len(graph_c['edges'])}")
        check("课程图无旧传送门节点", ci["portalCount"] == 0, str(ci["portalCount"]))
        check("课程图主干 6 个节点且带 trunk 样式",
              len(ci["trunkIds"]) == 6 and sorted(ci["trunkCls"]) == sorted(ci["trunkIds"]),
              f"trunkIds={ci['trunkIds']} cls={ci['trunkCls']}")
        trunk_pos = [ci["pos"][str(t)] for t in ci["trunkIds"]]
        mono = all(trunk_pos[i]["y"] < trunk_pos[i + 1]["y"] for i in range(len(trunk_pos) - 1))
        check("课程图主干自上而下单调（y 递增）", mono, " ".join(f"{round(p['y'])}" for p in trunk_pos))
        ratio = ci["bb"]["h"] / ci["bb"]["w"] if ci["bb"]["w"] else 0
        # v0.7：小概念贴在引用者右侧会略增包围盒宽度，阈值放宽到 1.6（布局内部仍按 courseMinAspect=1.8 拉长）
        check("课程图画布纵向狭长（高/宽 ≥ 1.6）", ratio >= 1.6, f"w={ci['bb']['w']:.0f} h={ci['bb']['h']:.0f} ratio={ratio:.2f}")
        check("课程图章节背景带已渲染（3 个）", ci["clusterCount"] == 3 and all(c["band"] for c in ci["clusters"]),
              str([c["name"] for c in ci["clusters"]]))
        page.screenshot(path=f"{OUT}/E8_course_flow.png")

        # ---------------- 问题图（v0.10 新结构：题干组 → 小问直线步骤链 → 答案；派生条件小圈；底部知识网格） ----------------
        open_map(question_id)
        qi = canvas_info()
        graph_q = api("GET", f"/api/maps/{question_id}/graph")
        hidden_q = {n["id"] for n in graph_q["nodes"] if (n.get("display") or "normal") == "hidden"}
        visible_nodes_q = [n for n in graph_q["nodes"] if n["id"] not in hidden_q]
        visible_edges_q = [e for e in graph_q["edges"] if e["source"] not in hidden_q and e["target"] not in hidden_q]
        check("问题图前端分派到 question-dag", qi["mode"] == "question-dag" and qi["degraded"] is False, f"{qi['mode']}/{qi['degraded']}")
        check("问题图节点数与边数正确（隐藏题干条件不进画布）",
              qi["nodeCount"] == len(visible_nodes_q) and qi["edgeCount"] == len(visible_edges_q),
              f"nodes {qi['nodeCount']}/{len(visible_nodes_q)} edges {qi['edgeCount']}/{len(visible_edges_q)}")
        check("问题图无传送门节点", qi["portalCount"] == 0, str(qi["portalCount"]))
        sg_node = next((n for n in graph_q["nodes"] if n["node_kind"] == "stem_group"), None)
        q_node = next((n for n in graph_q["nodes"] if n["node_kind"] == "question"), None)
        a_node = next((n for n in graph_q["nodes"] if n["node_kind"] == "answer"), None)
        steps = [n for n in graph_q["nodes"] if n["node_kind"] == "step"]
        conds_vis = [n for n in graph_q["nodes"] if n["node_kind"] == "condition" and (n.get("display") or "normal") == "normal"]
        smalls = [n for n in graph_q["nodes"] if n.get("display") == "small"]
        check("问题图节点种类样式：1 题干组 / 1 题 / 1 答 / 多步骤 / 派生条件 / 4 个条件小概念",
              sg_node and q_node and a_node and qi["stemCls"] == 1 and qi["qCls"] == 1 and qi["aCls"] == 1
              and qi["sCls"] == len(steps) and qi["condCls"] == len(conds_vis) == 1
              and qi["smallCount"] == len(smalls) == 4,
              f"stem={qi['stemCls']} q={qi['qCls']} a={qi['aCls']} s={qi['sCls']}/{len(steps)} cond={qi['condCls']}/{len(conds_vis)} small={qi['smallCount']}/{len(smalls)}")
        # 主步骤链：question --has_step--> 首步 --step_next--> ... --step_next--> 答案
        step_ids = {n["id"] for n in steps}
        has_step = [e for e in graph_q["edges"] if e["type"] == "has_step" and e["source"] == q_node["id"]]
        first_id = has_step[0]["target"] if len(has_step) == 1 else None
        next_map = {}
        for e in graph_q["edges"]:
            if e["type"] == "step_next" and e["source"] in step_ids:
                next_map.setdefault(e["source"], []).append(e["target"])
        main_chain, cur, guard = [], first_id, 0
        while cur in step_ids and guard < 20:
            main_chain.append(cur)
            nxt = next((v for v in next_map.get(cur, []) if v in step_ids), None)
            if nxt is None:
                break
            cur = nxt
            guard += 1
        answer_from = next((v for v in next_map.get(cur, []) if v == a_node["id"]), None) if cur in step_ids else None
        check("主步骤链只用「关键步骤」连首步，其余步骤与答案用「下一步」串联（无 has_answer 边）",
              len(has_step) == 1 and len(main_chain) >= 2 and answer_from == a_node["id"]
              and not any(e["type"] == "has_answer" for e in graph_q["edges"])
              and len([e for e in graph_q["edges"] if e["type"] == "step_next" and e["source"] in step_ids]) == len(main_chain),
              f"chain={main_chain} answer_from={answer_from} has_step={len(has_step)}")
        qp = qi["pos"][str(q_node["id"])]
        ap = qi["pos"][str(a_node["id"])]
        sp = qi["pos"][str(sg_node["id"])]
        chain_x = [qi["pos"][str(s)]["x"] for s in main_chain]
        chain_y = [qi["pos"][str(s)]["y"] for s in main_chain]
        check("题干组在最左（圆形节点），小问分支横向直线：小问 → 主步骤链 → 答案同排且 x 递增",
              sp["x"] < qp["x"] and abs(sp["y"] - qp["y"]) < 0.5
              and abs(ap["y"] - qp["y"]) < 0.5 and all(abs(y - qp["y"]) < 0.5 for y in chain_y)
              and all(chain_x[i] < chain_x[i + 1] for i in range(len(chain_x) - 1))
              and (not chain_x or chain_x[-1] < ap["x"]) and qp["x"] < chain_x[0],
              f"stem=({sp['x']},{sp['y']}) q=({qp['x']},{qp['y']}) steps={[(round(x), round(y)) for x, y in zip(chain_x, chain_y)]} a=({ap['x']},{ap['y']})")
        cond = conds_vis[0]
        cp = qi["pos"][str(cond["id"])]
        derive_step = next((n for n in steps if n["id"] not in main_chain), None)
        dp = qi["pos"][str(derive_step["id"])] if derive_step else None
        main_step_for_cond = next((e["source"] for e in graph_q["edges"] if e["type"] == "step_uses" and e["target"] == cond["id"] and e["source"] in main_chain), None)
        msp = qi["pos"][str(main_step_for_cond)] if main_step_for_cond else None
        check("派生条件小圈：派生条件在用到它的主步骤右下方，推导步骤在派生条件下方（最多一层）",
              msp is not None and cp["y"] > qp["y"] + 40 and abs(cp["x"] - msp["x"]) < 120
              and dp is not None and dp["y"] > cp["y"] + 30 and dp["x"] < cp["x"] + 20,
              f"main=({msp}) cond=({cp}) derive=({dp})")
        concepts_q = [n for n in graph_q["nodes"] if n["node_kind"] == "concept"]
        branch_bottom = max([qp["y"], ap["y"]] + chain_y + [cp["y"]] + ([dp["y"]] if dp else []))
        check("知识概念网格位于所有分支 / 派生圈下方",
              all(qi["pos"][str(c["id"])]["y"] > branch_bottom + 20 for c in concepts_q),
              f"branchBottom={round(branch_bottom)} concepts={[round(qi['pos'][str(c['id'])]['y']) for c in concepts_q[:4]]}")
        check("条件小概念：主步骤旁默认可见，推导步骤旁默认隐藏",
              qi["hiddenSmallCount"] == 2 and qi["hiddenSmallAllHidden"] is True and qi["visibleSmallCount"] == 2,
              f"hidden={qi['hiddenSmallCount']} allHidden={qi['hiddenSmallAllHidden']} visible={qi['visibleSmallCount']}")
        boundary = [n for n in graph_q["nodes"] if n.get("mastery") == "known"]
        check("问题图边界节点（已掌握）带虚线样式与角标",
              sorted(qi["boundaryIds"]) == sorted(n["id"] for n in boundary)
              and sorted(qi["boundaryCls"]) == sorted(n["id"] for n in boundary)
              and qi["badgeCount"] == len(boundary),
              f"ids={qi['boundaryIds']} cls={qi['boundaryCls']} badges={qi['badgeCount']}")
        requires_edges = [e for e in graph_q["edges"] if e["type"] == "requires"]
        check("问题图前置关系无环（requires 源在上游、目标位于下方或同层）",
              all(qi["pos"][str(e["source"])]["y"] <= qi["pos"][str(e["target"])]["y"] + 0.5 for e in requires_edges),
              str([(e["source"], e["target"]) for e in requires_edges
                   if qi["pos"][str(e["source"])]["y"] > qi["pos"][str(e["target"])]["y"] + 0.5]))
        page.screenshot(path=f"{OUT}/E8_question_dag.png")

        # ---------------- 知识点图（islands 回归） ----------------
        open_map(knowledge_id)
        ki = canvas_info()
        graph_k = api("GET", f"/api/maps/{knowledge_id}/graph")
        check("知识点图仍走 islands 布局", ki["mode"] == "islands" and ki["degraded"] is False, f"{ki['mode']}/{ki['degraded']}")
        check("知识点图节点数与边数正确",
              ki["nodeCount"] == len(graph_k["nodes"]) and ki["edgeCount"] == len(graph_k["edges"]),
              f"nodes {ki['nodeCount']}/{len(graph_k['nodes'])} edges {ki['edgeCount']}/{len(graph_k['edges'])}")
        check("知识点图保留分组岛，跨组关系直接画真实连线（无旧传送门）", ki["clusterCount"] >= 3 and ki["portalCount"] == 0,
              f"clusters={ki['clusterCount']} portals={ki['portalCount']} cross={ki['crossEdgeCount']}")
        page.screenshot(path=f"{OUT}/E8_knowledge_islands.png")

        # 点一个课程主干节点确认详情面板无报错
        open_map(course_id)
        first_trunk = ci["trunkIds"][0]
        page.evaluate("(nid) => { const n = __ultimind.cy.$id('n' + nid); __ultimind.cy.emit('tap', ['node', n]); }", first_trunk)
        page.wait_for_timeout(500)

        if errors:
            print("CONSOLE ERRORS:", flush=True)
            for e in errors[:10]:
                print("  ", e, flush=True)
        check("三类图渲染全程无控制台错误", len(errors) == 0, str(errors[:2]))
        browser.close()

    failed = [n for n, ok in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} passed", flush=True)
    if failed:
        print("FAILED:", failed, flush=True)
        sys.exit(1)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc()
        try:
            failed = [n for n, ok in RESULTS if not ok]
            print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} passed (aborted)", flush=True)
        except Exception:
            pass
        sys.exit(2)
