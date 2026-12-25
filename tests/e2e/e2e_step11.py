"""阶段 11 e2e（v0.6 Phase 6）：大图导航（折叠 / 聚焦路径 / 返回栈 / 隐藏已掌握）与历史版本。

覆盖：
- 折叠：知识点图按分组折叠（+N 角标、分组容器隐藏、成员隐藏、其他节点坐标不变）、点角标展开；
  问题图按前置子树折叠（步骤 → 用到的知识及 requires 子树）、工具条与概念详情入口、折叠状态按图持久化；
- 聚焦路径：问题图 question → has_step → step_uses → requires 路径高亮、其余变暗、面包屑、Esc / 退出聚焦；
- 返回栈：工具条「返回」与 Alt+← 依次恢复聚焦与上一次选中；
- 隐藏已掌握：隐藏 mastery=known 的节点与相连边，位置不变，横幅显示已隐藏数量，再次点击恢复；
- 历史版本：工具条「版本」弹窗、手动保存（可命名）、恢复前确认、恢复时先自动备份「恢复前自动备份」、
  恢复后 Ctrl+Z 撤回恢复 / Ctrl+Y 重做、简介页「历史版本」列表、保存与删除。

自建临时问题图与知识图，结束时清理。
"""
import json
import os
import sys
import time
import traceback
import urllib.error
import urllib.request
from playwright.sync_api import sync_playwright

BASE = os.environ.get("ULTIMIND_E2E_BASE", "http://127.0.0.1:8766")
OUT = os.environ.get("ULTIMIND_E2E_OUT", os.path.join(os.path.dirname(os.path.abspath(__file__)), "shots"))
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
SAMPLE = os.path.join(ROOT, "samples", "认知负荷理论.txt")
os.makedirs(OUT, exist_ok=True)
RESULTS = []
SUFFIX = str(int(time.time()))[-4:]

QUESTION_TEXT = "题目：求 lim_{x->0} sin x / x 的值。\n解法：利用单位圆面积与夹逼定理，或使用洛必达法则。\n答案：1。\n" * 3


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (f" :: {detail}" if detail else ""), flush=True)
    return bool(cond)


def api(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, method=method, data=data, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=40) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return {"_status": e.code, "_body": e.read().decode()}


def wait_api(pred, timeout=8.0, interval=0.15):
    t0 = time.time()
    last = None
    while time.time() - t0 < timeout:
        try:
            last = pred()
            if last:
                return last
        except Exception:
            pass
        time.sleep(interval)
    return last


def tap_node(page, nid, wait=350):
    page.evaluate("(id) => { const el = __ultimind.cy.$id('n' + id); if (el.length) el.emit('tap'); }", nid)
    page.wait_for_timeout(wait)


def wait_detail_title(page, title, timeout=6000):
    page.wait_for_function(
        "(t) => { const el = document.querySelector('#detail-content .detail-title'); return el && el.textContent.trim() === t && !document.querySelector('#detail-content').classList.contains('hidden'); }",
        arg=title, timeout=timeout)
    page.wait_for_timeout(120)


def graph_api(map_id):
    return api("GET", f"/api/maps/{map_id}/graph")


def node_named(g, name):
    return next((n for n in g["nodes"] if n["name"] == name), None)


def versions_of(map_id):
    return api("GET", f"/api/maps/{map_id}/versions").get("versions", [])


def wait_toast(page, text, timeout=5000):
    try:
        page.wait_for_function(
            "(t) => { const el = document.querySelector('#toast'); return el && !el.classList.contains('hidden') && el.textContent.includes(t); }",
            arg=text, timeout=timeout)
        return True
    except Exception:
        return False


def open_map(page, map_id, nodes):
    page.evaluate("(id) => document.querySelector('#tree-root [data-open-map=\"' + id + '\"]').click()", map_id)
    page.wait_for_function(
        "([id, n]) => __ultimind.currentMapId === id && __ultimind.cy && __ultimind.graph.nodes.filter(x => !x.auto_created).length === n",
        arg=[map_id, nodes], timeout=12000)
    page.wait_for_timeout(750)


def disp(page, cid):
    """返回 cytoscape 元素的计算 display（'none' 表示隐藏）。"""
    return page.evaluate("(id) => { const el = __ultimind.cy.$id(id); return el.length ? el.style('display') : null; }", cid)


def pos_of(page, nid):
    return page.evaluate("(id) => { const el = __ultimind.cy.$id('n' + id); return el.length ? { x: el.position('x'), y: el.position('y') } : null; }", nid)


def banner_text(page):
    return page.evaluate("() => { const el = document.querySelector('#nav-banner'); return el && !el.classList.contains('hidden') ? el.innerText.replace(/\\s+/g, ' ').trim() : ''; }")


def main():
    with open(SAMPLE, "r", encoding="utf-8") as fh:
        sample_text = fh.read()
    q_title = f"导航问题图{SUFFIX}"
    k_title = f"导航知识图{SUFFIX}"
    created_maps = []

    # ============================================================ A. 建图（接口）
    r = api("POST", "/api/imports/text", {
        "title": f"sinx比x的极限{SUFFIX}", "text": QUESTION_TEXT, "new_map_title": q_title,
        "graph_type": "question",
        "learner_profile": {"known": "知道极限与三角函数", "goal": "理解", "detail": "标准", "stage": "高中"},
    })
    imp_id = r.get("import_id")
    qmap = r.get("map_id")
    bundle = wait_api(lambda: (lambda b: b if b.get("status") in ("awaiting_review", "failed") else None)(api("GET", f"/api/imports/{imp_id}")), timeout=25)
    check("问题图抽取完成进入审阅（18 个概念，含题干组 / 条件）", bool(bundle) and bundle.get("status") == "awaiting_review" and len(bundle.get("concepts") or []) == 18,
          str(bundle and bundle.get("status")))
    res = api("POST", f"/api/imports/{imp_id}/confirm", {"concepts": bundle["concepts"], "relations": bundle["relations"]})
    check("问题图确认入库成功", bool(res.get("map_id")), str(res)[:160])
    created_maps.append(qmap)
    gq0 = graph_api(qmap)
    q_id = {n["name"]: n["id"] for n in gq0["nodes"]}
    known_ids = [n["id"] for n in gq0["nodes"] if n.get("mastery") == "known"]
    q_norm_n = len([n for n in gq0["nodes"] if not n.get("auto_created")])
    check("问题图初始为 18 个正常节点（含 2 个隐藏条件）+ 4 个条件小概念 / 23 条画布关系，2 个已掌握边界节点",
          len(gq0["nodes"]) == 22 and q_norm_n == 18 and len(gq0["edges"]) == 23 and len(known_ids) == 2
          and q_id.get("夹逼定理") and q_id.get("三角函数") and q_id.get("不等式") and q_id.get("求极限 sin x/x")
          and q_id.get("求极限 sin x/x·问"),
          f"nodes={len(gq0['nodes'])} norm={q_norm_n} edges={len(gq0['edges'])} known={known_ids}")

    r = api("POST", "/api/imports/text", {
        "title": f"认知负荷理论笔记{SUFFIX}", "text": sample_text, "new_map_title": k_title,
        "graph_type": "knowledge",
        "learner_profile": {"known": "教育技术专业本科生", "goal": "理解", "detail": "标准"},
    })
    kimp = r.get("import_id")
    kmap = r.get("map_id")
    kbundle = wait_api(lambda: (lambda b: b if b.get("status") in ("awaiting_review", "failed") else None)(api("GET", f"/api/imports/{kimp}")), timeout=25)
    check("知识图抽取完成进入审阅（14 个概念）", bool(kbundle) and kbundle.get("status") == "awaiting_review" and len(kbundle.get("concepts") or []) == 14,
          str(kbundle and kbundle.get("status")))
    kres = api("POST", f"/api/imports/{kimp}/confirm", {"concepts": kbundle["concepts"], "relations": kbundle["relations"]})
    check("知识图确认入库成功（3 个分组）", bool(kres.get("map_id")), str(kres)[:160])
    created_maps.append(kmap)
    gk0 = graph_api(kmap)
    gk0_normal = [n for n in gk0["nodes"] if not n.get("auto_created")]
    check("知识图初始为 14 个概念 / 3 个分组",
          len(gk0_normal) == 14 and len(gk0.get("groups") or []) == 3,
          f"nodes={len(gk0_normal)} groups={len(gk0.get('groups') or [])}")

    with sync_playwright() as p:
        browser = p.chromium.launch()
        context = browser.new_context(viewport={"width": 1440, "height": 900}, device_scale_factor=1)
        page = context.new_page()
        errors = []
        page.on("console", lambda m: errors.append(f"console.{m.type}: {m.text}") if (m.type == "error" and "Failed to load resource" not in m.text) else None)
        page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))

        try:
            page.goto(BASE, wait_until="domcontentloaded")
            page.wait_for_function("() => window.__ultimind && __ultimind.meta && __ultimind.tree && __ultimind.tree.maps", timeout=10000)
            page.wait_for_selector(f'#tree-root [data-open-map="{qmap}"]', timeout=8000)

            # ============================================================ B. 知识点图：按分组折叠
            open_map(page, kmap, 14)
            clusters = page.evaluate("() => (__ultimind.layout.clusters || []).map(c => ({ id: c.id, name: c.name, n: (c.nodeIds || []).length, nodeIds: (c.nodeIds || []).slice() }))")
            check("知识点图有 3 个分组岛且每个岛都有成员", len(clusters) == 3 and all(c["n"] > 0 for c in clusters),
                  " | ".join(f"{c['id']}:{c['name']}:{c['n']}" for c in clusters))
            fold_count = page.evaluate("() => __ultimind.cy.nodes('[kind = \"fold\"]').length")
            fold_hidden = page.evaluate("() => __ultimind.cy.nodes('[kind = \"fold\"]').every(el => el.style('display') === 'none')")
            check("每个分组岛都有折叠角标且初始隐藏", fold_count == 3 and fold_hidden, f"count={fold_count} hidden={fold_hidden}")

            target = clusters[1]
            other = clusters[0]
            other_nid = other["nodeIds"][0]
            hidden_nid = target["nodeIds"][0]
            # v0.7：折叠分组时挂在成员旁的小概念（display=small）也会一并隐藏，隐藏数 = 分组节点 + 小概念
            expected_hidden = page.evaluate("""(cid) => {
              const L = __ultimind.layout || {};
              const c = (L.clusters || []).find(x => x.id === cid) || { nodeIds: [] };
              const out = new Set(c.nodeIds || []);
              const nodes = L.nodes || {};
              Object.keys(nodes).forEach((k) => { const info = nodes[k]; if (info && info.clusterId === cid && info.anchorId !== undefined) out.add(Number(k)); });
              let changed = true;
              while (changed) {
                changed = false;
                Object.keys(nodes).forEach((k) => { const id = Number(k); const info = nodes[k]; if (!info || out.has(id)) return; if (info.anchorId !== undefined && out.has(info.anchorId)) { out.add(id); changed = true; } });
              }
              return out.size;
            }""", target["id"])
            pos_other_before = pos_of(page, other_nid)
            pos_hidden_before = pos_of(page, hidden_nid)

            tap_node(page, hidden_nid)
            wait_detail_title(page, next(n["name"] for n in gk0["nodes"] if n["id"] == hidden_nid))
            fold_btn_ok = page.evaluate("() => { const b = document.querySelector('#btn-fold'); return b && !b.disabled && b.textContent.includes('折叠'); }")
            check("选中知识点分组内概念后工具条「折叠」可用", bool(fold_btn_ok))
            page.click("#btn-fold")
            page.wait_for_timeout(450)
            members_hidden = page.evaluate("(ids) => ids.every(id => __ultimind.cy.$id('n' + id).style('display') === 'none')", target["nodeIds"])
            badge_visible = disp(page, f"fold:g:{target['id']}") != "none"
            cluster_hidden = disp(page, target["id"]) == "none"
            banner = banner_text(page)
            check("折叠分组：成员隐藏、分组容器隐藏、角标显示",
                  members_hidden and badge_visible and cluster_hidden and wait_toast(page, f"已折叠：隐藏 {expected_hidden} 个下级概念"),
                  f"members={members_hidden} badge={badge_visible} cluster={cluster_hidden} banner={banner}")
            check("折叠后横幅显示折叠状态与数量", "已折叠 1 处" in banner and f"隐藏 {expected_hidden} 个概念" in banner, banner)
            check("折叠不重排：其他分组节点与折叠成员坐标不变",
                  pos_of(page, other_nid) == pos_other_before and pos_of(page, hidden_nid) == pos_hidden_before,
                  f"other {pos_other_before}->{pos_of(page, other_nid)} hidden {pos_hidden_before}->{pos_of(page, hidden_nid)}")
            saved = page.evaluate("(id) => { try { const all = JSON.parse(localStorage.getItem('ultimind.view.v1') || '{}'); return all[String(id)] || null; } catch { return null; } }", kmap)
            check("折叠状态按图写入 localStorage", bool(saved) and any(str(k).startswith("g:") for k in (saved.get("collapsed") or [])), str(saved))
            page.screenshot(path=f"{OUT}/E11_fold_group.png")

            page.evaluate("(id) => { const el = __ultimind.cy.$id(id); if (el.length) el.emit('tap'); }", f"fold:g:{target['id']}")
            page.wait_for_timeout(450)
            members_visible = page.evaluate("(ids) => ids.every(id => __ultimind.cy.$id('n' + id).style('display') !== 'none')", target["nodeIds"])
            badge_disp = disp(page, f"fold:g:{target['id']}")
            check("点击「+N」角标展开分组：成员恢复、角标隐藏、横幅消失",
                  members_visible and badge_disp == "none" and banner_text(page) == ""
                  and wait_toast(page, f"已展开：显示 {expected_hidden} 个概念"),
                  f"visible={members_visible} badge={badge_disp}")

            # 折叠 → 切换脑图再切回：折叠保持
            tap_node(page, hidden_nid)
            page.click("#btn-fold")
            page.wait_for_timeout(400)
            open_map(page, qmap, q_norm_n)
            open_map(page, kmap, 14)
            still_hidden = page.evaluate("(ids) => ids.every(id => __ultimind.cy.$id('n' + id).style('display') === 'none')", target["nodeIds"])
            check("切换脑图后折叠状态仍保留（按图持久化）", bool(still_hidden))
            page.evaluate("(id) => { const el = __ultimind.cy.$id(id); if (el.length) el.emit('tap'); }", f"fold:g:{target['id']}")
            page.wait_for_timeout(400)

            # ============================================================ C. 问题图：折叠前置子树
            open_map(page, qmap, q_norm_n)
            q_fold_count = page.evaluate("() => __ultimind.cy.nodes('[kind = \"fold\"]').length")
            check("问题图为可折叠的步骤 / 前置概念生成角标（8 个，初始隐藏）",
                  q_fold_count == 8 and page.evaluate("() => __ultimind.cy.nodes('[kind = \"fold\"]').every(el => el.style('display') === 'none')"),
                  f"count={q_fold_count}")
            step5 = q_id["应用夹逼不等式"]
            step5_uses = q_id["夹逼定理"]
            unequal = q_id["不等式"]
            p1_before = pos_of(page, 1)
            p_uneq_before = pos_of(page, unequal)
            tap_node(page, step5)
            wait_detail_title(page, "应用夹逼不等式")
            page.click("#btn-fold")
            page.wait_for_timeout(450)
            sub_hidden = disp(page, f"n{step5_uses}") == "none" and disp(page, f"n{unequal}") == "none"
            badge_label = page.evaluate("(id) => { const el = __ultimind.cy.$id(id); return el.length ? el.data('label') : null; }", f"fold:n{step5}")
            check("折叠步骤节点：隐藏用到的知识及其 requires 子树，角标显示 +2",
                  sub_hidden and disp(page, f"fold:n{step5}") != "none" and badge_label == "+2"
                  and wait_toast(page, "已折叠：隐藏 2 个下级概念"),
                  f"hidden={sub_hidden} badge={badge_label} disp={disp(page, f'fold:n{step5}')}")
            check("问题图折叠横幅与坐标不变", "已折叠 1 处" in banner_text(page) and "隐藏 2 个概念" in banner_text(page)
                  and pos_of(page, 1) == p1_before and pos_of(page, unequal) == p_uneq_before, banner_text(page))
            page.screenshot(path=f"{OUT}/E11_fold_question.png")
            page.evaluate("(id) => { const el = __ultimind.cy.$id(id); if (el.length) el.emit('tap'); }", f"fold:n{step5}")
            page.wait_for_timeout(450)
            check("点击角标展开步骤子树", disp(page, f"n{step5_uses}") != "none" and disp(page, f"n{unequal}") != "none"
                  and disp(page, f"fold:n{step5}") == "none" and wait_toast(page, "已展开：显示 2 个概念"))

            # 概念详情的折叠 / 展开入口（夹逼定理 → 不等式）
            tri = q_id["三角函数"]
            pinch = q_id["夹逼定理"]
            tap_node(page, pinch)
            wait_detail_title(page, "夹逼定理")
            nav_section = page.locator("#detail-content .nav-section")
            check("概念详情有大图导航区（聚焦路径 / 折叠）",
                  nav_section.count() == 1 and "大图导航" in nav_section.inner_text()
                  and page.locator('#detail-content [data-action="focus-path"]').count() == 1
                  and page.locator('#detail-content [data-action="fold-toggle"]').count() == 1,
                  nav_section.inner_text().replace("\n", " | ")[:100])
            page.click('#detail-content [data-action="fold-toggle"]')
            page.wait_for_timeout(450)
            check("概念详情「折叠（隐藏 1 个）」隐藏前置概念 不等式",
                  disp(page, f"n{unequal}") == "none" and disp(page, f"fold:n{pinch}") != "none" and "已折叠 1 处" in banner_text(page),
                  banner_text(page))
            page.evaluate("(id) => { const el = __ultimind.cy.$id(id); if (el.length) el.emit('tap'); }", f"fold:n{pinch}")
            page.wait_for_timeout(450)
            check("展开后 不等式 恢复显示", disp(page, f"n{unequal}") != "none" and banner_text(page) == "")

            # ============================================================ D. 聚焦路径
            tap_node(page, tri)
            wait_detail_title(page, "三角函数")
            tap_node(page, pinch)
            wait_detail_title(page, "夹逼定理")
            focus_btn_ok = page.evaluate("() => { const b = document.querySelector('#btn-focus'); return b && !b.disabled; }")
            page.click("#btn-focus")
            page.wait_for_function("() => __ultimind.view.focus && __ultimind.view.focus.targetId === %d" % pinch, timeout=5000)
            page.wait_for_timeout(500)
            focus = page.evaluate("() => { const f = __ultimind.view.focus; return f ? { nodeIds: f.nodeIds.slice(), edgeIds: f.edgeIds.slice(), crumbs: f.crumbs.slice() } : null; }")
            q_node = next(n for n in gq0["nodes"] if n.get("node_kind") == "question")
            sg_node = next(n for n in gq0["nodes"] if n.get("node_kind") == "stem_group")
            qn = q_node["id"]
            qname = q_node["name"]
            sgn = sg_node["id"]
            sgname = sg_node["name"]
            first_step = q_id["识别 0/0 未定式"]
            exp_nodes = [sgn, qn, first_step, step5, pinch]
            exp_pairs = [(sgn, qn), (qn, first_step), (first_step, step5), (step5, pinch)]
            exp_edges = [e["id"] for e in gq0["edges"] if (e["source"], e["target"]) in exp_pairs]
            exp_crumbs = [sgname, qname, "识别 0/0 未定式", "应用夹逼不等式", "夹逼定理"]
            check("聚焦路径（问题图新结构）：题干组 → 小问 → 步骤链 → 用到条件 → 夹逼定理",
                  bool(focus_btn_ok) and focus is not None and focus["nodeIds"] == exp_nodes and sorted(focus["edgeIds"]) == sorted(exp_edges),
                  f"focus={focus}")
            check("聚焦路径面包屑与横幅",
                  focus is not None and focus["crumbs"] == exp_crumbs
                  and "聚焦路径" in banner_text(page) and " › ".join(exp_crumbs) in banner_text(page)
                  and page.evaluate("() => !document.querySelector('#btn-exit-focus').classList.contains('hidden')"),
                  banner_text(page))
            cls = page.evaluate("""() => ({
              pathNode: __ultimind.cy.$id('n%d').hasClass('focus-path'),
              pathEdge: __ultimind.cy.$id('r%d').hasClass('focus-edge'),
              otherDim: __ultimind.cy.$id('n%d').hasClass('dimmed'),
              otherPath: __ultimind.cy.$id('n%d').hasClass('focus-path'),
              active: document.querySelector('#btn-focus').classList.contains('active'),
            })""" % (pinch, exp_edges[1], tri, tri))
            check("聚焦时路径节点 / 边高亮、其余变暗、按钮激活",
                  cls["pathNode"] and cls["pathEdge"] and cls["otherDim"] and not cls["otherPath"] and cls["active"], str(cls))
            page.screenshot(path=f"{OUT}/E11_focus.png")

            page.keyboard.press("Escape")
            page.wait_for_timeout(450)
            check("Esc 退出聚焦（保留选中与详情）",
                  page.evaluate("() => __ultimind.view.focus === null")
                  and banner_text(page) == ""
                  and page.evaluate("() => __ultimind.selected && __ultimind.selected.id === %d" % pinch)
                  and "夹逼定理" in page.inner_text("#detail-content .detail-title"),
                  f"banner={banner_text(page)}")

            # 返回栈：聚焦 → 返回（退出聚焦）→ Alt+←（回到上一次选中 三角函数）
            page.click("#btn-focus")
            page.wait_for_function("() => __ultimind.view.focus && __ultimind.view.focus.targetId === %d" % pinch, timeout=5000)
            page.wait_for_timeout(400)
            back_enabled = page.evaluate("() => { const b = document.querySelector('#btn-nav-back'); return b && !b.disabled && b.title.includes('Alt+←'); }")
            check("聚焦后「返回」按钮可用且提示 Alt+←", bool(back_enabled))
            page.click("#btn-nav-back")
            page.wait_for_timeout(600)
            check("点「返回」回到聚焦前视图（退出聚焦，选中仍为夹逼定理）",
                  page.evaluate("() => __ultimind.view.focus === null")
                  and page.evaluate("() => __ultimind.selected && __ultimind.selected.id === %d" % pinch)
                  and banner_text(page) == "",
                  f"focus={page.evaluate('() => __ultimind.view.focus')}")
            page.keyboard.press("Alt+ArrowLeft")
            page.wait_for_timeout(700)
            check("Alt+← 返回上一次选中：三角函数",
                  page.evaluate("() => __ultimind.selected && __ultimind.selected.kind === 'node' && __ultimind.selected.id === %d" % tri)
                  and page.inner_text("#detail-content .detail-title").strip() == "三角函数",
                  str(page.evaluate("() => __ultimind.selected")))

            # 聚焦目标为前置链末端的已掌握概念：路径沿 requires 继续延伸
            tap_node(page, unequal)
            wait_detail_title(page, "不等式")
            page.click("#btn-focus")
            page.wait_for_function("() => __ultimind.view.focus && __ultimind.view.focus.targetId === %d" % unequal, timeout=5000)
            page.wait_for_timeout(400)
            focus2 = page.evaluate("() => { const f = __ultimind.view.focus; return f ? { nodeIds: f.nodeIds.slice(), crumbs: f.crumbs.slice() } : null; }")
            check("聚焦路径沿 requires 延伸到目标：… → 夹逼定理 → 不等式",
                  focus2 is not None and focus2["nodeIds"] == [sgn, qn, first_step, step5, pinch, unequal]
                  and focus2["crumbs"] == exp_crumbs + ["不等式"],
                  f"focus={focus2}")
            page.click("#btn-exit-focus")
            page.wait_for_timeout(400)
            check("横幅「退出聚焦」按钮退出聚焦（保留选中）",
                  page.evaluate("() => __ultimind.view.focus === null") and banner_text(page) == ""
                  and page.evaluate("() => __ultimind.selected && __ultimind.selected.id === %d" % unequal))

            # ============================================================ E. 隐藏已掌握
            p10 = pos_of(page, tri)
            p11 = pos_of(page, pinch)
            page.click("#btn-hide-known")
            page.wait_for_timeout(450)
            known_hidden = page.evaluate("(ids) => ids.every(id => __ultimind.cy.$id('n' + id).style('display') === 'none')", known_ids)
            known_edge_hidden = disp(page, f"r{[e['id'] for e in gq0['edges'] if e['source'] == pinch and e['target'] == unequal][0]}") == "none"
            hide_banner = banner_text(page)
            hide_btn = page.evaluate("() => { const b = document.querySelector('#btn-hide-known'); return { active: b.classList.contains('active'), text: b.textContent, pressed: b.getAttribute('aria-pressed') }; }")
            check("隐藏已掌握：2 个边界节点与其相连边隐藏、按钮激活并显示数量",
                  known_hidden and known_edge_hidden and "已隐藏 2 个已掌握节点" in hide_banner and "位置不变" in hide_banner
                  and hide_btn["active"] and hide_btn["pressed"] == "true" and "显示已掌握（2）" in hide_btn["text"],
                  f"hidden={known_hidden} edge={known_edge_hidden} banner={hide_banner} btn={hide_btn}")
            check("隐藏已掌握不重排：可见节点坐标不变、隐藏节点坐标保留",
                  pos_of(page, tri) == p10 and pos_of(page, pinch) == p11
                  and pos_of(page, unequal) is not None,
                  f"tri {p10}->{pos_of(page, tri)} pinch {p11}->{pos_of(page, pinch)}")
            page.screenshot(path=f"{OUT}/E11_hide_known.png")
            page.click("#btn-hide-known")
            page.wait_for_timeout(450)
            check("再次点击恢复显示已掌握节点",
                  page.evaluate("(ids) => ids.every(id => __ultimind.cy.$id('n' + id).style('display') !== 'none')", known_ids)
                  and banner_text(page) == "" and wait_toast(page, "已显示全部已掌握概念"),
                  banner_text(page))

            # ============================================================ F. 历史版本：手动保存 / 恢复 / 备份 / 撤销
            check("新问题图初始没有历史版本", versions_of(qmap) == [])
            page.click("#btn-versions")
            page.wait_for_selector("#dialog-modal:not(.hidden)", timeout=5000)
            page.wait_for_timeout(200)
            check("工具条「版本」打开历史版本弹窗（空列表提示 + 保存入口）",
                  page.inner_text("#dialog-title").strip() == "历史版本"
                  and page.locator("#ver-list .ov-empty").count() == 1
                  and page.locator("#ver-save-btn").count() == 1
                  and "恢复前自动备份" in page.inner_text("#dialog-body"),
                  page.inner_text("#dialog-body").replace("\n", " ")[:120])
            page.fill("#ver-new-label", "基线版本")
            page.click("#ver-save-btn")
            page.wait_for_selector("#ver-list .ver-item", timeout=6000)
            page.wait_for_timeout(250)
            row = page.locator("#ver-list .ver-item").first
            check("手动保存版本：列表出现「基线版本」并显示统计",
                  row.locator(".ov-item-title").inner_text().strip() == "基线版本"
                  and "手动保存" in row.inner_text() and "22 个概念" in row.inner_text() and "25 条关系" in row.inner_text()
                  and wait_toast(page, "已保存当前版本"),
                  row.inner_text().replace("\n", " | ")[:140])
            v_api = versions_of(qmap)
            check("接口版本记录：手动保存（auto=false，22 个节点含小概念 / 25 条关系）",
                  len(v_api) == 1 and v_api[0]["label"] == "基线版本" and v_api[0]["reason"] == "manual"
                  and v_api[0]["auto"] is False and v_api[0]["node_count"] == 22 and v_api[0]["edge_count"] == 25,
                  str(v_api[:1])[:200])
            page.click("#dialog-confirm")
            page.wait_for_selector("#dialog-modal.hidden", state="attached", timeout=5000)

            # 改图：新增一个概念 → 重新打开该图（23 节点）
            add = api("POST", f"/api/maps/{qmap}/concepts", {"name": "版本测试新概念", "definition": "用于验证恢复"})
            check("新增概念成功（图变为 23 个节点）", bool(add.get("id")) and len(graph_api(qmap)["nodes"]) == 23, str(add)[:120])
            open_map(page, kmap, 14)
            open_map(page, qmap, q_norm_n + 1)

            # 从版本弹窗恢复「基线版本」
            page.click("#btn-versions")
            page.wait_for_selector("#ver-list .ver-item", timeout=6000)
            page.wait_for_timeout(200)
            page.click('#ver-list [data-ver-restore]')
            page.wait_for_selector("#dialog-modal:not(.hidden)", timeout=5000)
            page.wait_for_timeout(200)
            dlg_title = page.inner_text("#dialog-title").strip()
            dlg_body = page.inner_text("#dialog-body")
            check("恢复前确认弹窗说明恢复前自动备份与 Ctrl+Z 可撤回",
                  dlg_title == "恢复到此版本" and "恢复前自动备份" in dlg_body and "Ctrl+Z 可撤回恢复" in dlg_body
                  and "基线版本" in dlg_body, f"{dlg_title} | {dlg_body[:120]}")
            page.click("#dialog-confirm")
            page.wait_for_function("() => __ultimind.graph.nodes.length === 22", timeout=10000)
            page.wait_for_timeout(600)
            check("恢复到「基线版本」：图回到 22 个节点、提示已恢复",
                  len(graph_api(qmap)["nodes"]) == 22 and any(n["name"] != "版本测试新概念" for n in graph_api(qmap)["nodes"])
                  and wait_toast(page, "已恢复到版本「基线版本」"),
                  f"nodes={len(graph_api(qmap)['nodes'])}")
            v_api = versions_of(qmap)
            backup = next((v for v in v_api if v["reason"] == "before_restore"), None)
            check("恢复前自动保存「恢复前自动备份」检查点（23 个节点、自动）",
                  backup is not None and backup["label"] == "恢复前自动备份" and backup["auto"] is True and backup["node_count"] == 23,
                  str(backup)[:200])
            undo_title = page.evaluate("() => document.querySelector('#btn-undo').title")
            hist = api("GET", f"/api/maps/{qmap}").get("history") or {}
            check("恢复记入撤销历史（可 Ctrl+Z 撤回恢复）",
                  hist.get("can_undo") is True and "恢复到版本" in (hist.get("undo_label") or "") and "恢复到版本" in undo_title,
                  f"undo={hist.get('undo_label')} title={undo_title}")

            # Ctrl+Z 撤回恢复 → 回到 15 概念
            page.keyboard.press("Control+z")
            page.wait_for_function("() => __ultimind.graph.nodes.length === 23", timeout=10000)
            page.wait_for_timeout(400)
            check("Ctrl+Z 撤回恢复：回到恢复前的 23 个节点",
                  any(n["name"] == "版本测试新概念" for n in graph_api(qmap)["nodes"]) and wait_toast(page, "已撤销：恢复到版本"),
                  f"nodes={len(graph_api(qmap)['nodes'])}")
            page.keyboard.press("Control+y")
            page.wait_for_function("() => __ultimind.graph.nodes.length === 22", timeout=10000)
            page.wait_for_timeout(400)
            check("Ctrl+Y 重做恢复：再次回到 22 个节点",
                  len(graph_api(qmap)["nodes"]) == 22 and wait_toast(page, "已重做"), f"nodes={len(graph_api(qmap)['nodes'])}")

            # ============================================================ G. 简介页「历史版本」
            page.click("#btn-overview")
            page.wait_for_selector("#overview-view:not(.hidden)", timeout=5000)
            page.wait_for_timeout(500)
            ov_items = page.locator("#overview-versions .ver-item")
            ov_text = page.inner_text("#overview-versions")
            check("简介页历史版本列出全部检查点（自动备份 + 手动版本）",
                  ov_items.count() == 2 and "恢复前自动备份" in ov_text and "基线版本" in ov_text
                  and "恢复版本前自动备份" in ov_text and "手动保存" in ov_text,
                  ov_text.replace("\n", " | ")[:160])
            page.screenshot(path=f"{OUT}/E11_overview_versions.png")

            page.click("#overview-save-version")
            page.wait_for_selector("#dialog-modal:not(.hidden)", timeout=5000)
            page.wait_for_timeout(200)
            check("简介页「保存当前版本」弹窗带名称输入",
                  page.inner_text("#dialog-title").strip() == "保存当前版本"
                  and page.locator('#dialog-fields [data-dialog-field="label"]').count() == 1)
            page.fill('#dialog-fields [data-dialog-field="label"]', "简介页保存的版本")
            page.click("#dialog-confirm")
            page.wait_for_selector("#dialog-modal.hidden", state="attached", timeout=6000)
            page.wait_for_timeout(600)
            check("简介页保存版本后列表立即出现且接口最新一条为手动保存",
                  page.locator("#overview-versions .ver-item").count() == 3
                  and "简介页保存的版本" in page.inner_text("#overview-versions")
                  and versions_of(qmap)[0]["label"] == "简介页保存的版本" and versions_of(qmap)[0]["auto"] is False,
                  page.inner_text("#overview-versions").replace("\n", " | ")[:160])

            # 简介页删除刚保存的版本
            row = page.locator("#overview-versions .ver-item", has_text="简介页保存的版本").first
            row.hover()
            row.locator("[data-ver-delete]").click()
            page.wait_for_selector("#dialog-modal:not(.hidden)", timeout=5000)
            page.wait_for_timeout(200)
            check("删除历史版本前弹确认框", page.inner_text("#dialog-title").strip() == "删除历史版本"
                  and "简介页保存的版本" in page.inner_text("#dialog-body"), page.inner_text("#dialog-body")[:120])
            page.click("#dialog-confirm")
            page.wait_for_selector("#dialog-modal.hidden", state="attached", timeout=6000)
            page.wait_for_timeout(500)
            check("删除后简介页列表与接口都只剩 2 个版本",
                  page.locator("#overview-versions .ver-item").count() == 2
                  and "简介页保存的版本" not in page.inner_text("#overview-versions")
                  and len(versions_of(qmap)) == 2 and wait_toast(page, "已删除历史版本"),
                  f"count={page.locator('#overview-versions .ver-item').count()} api={len(versions_of(qmap))}")

            # ============================================================ H. 收尾
            check("无控制台错误", len(errors) == 0, " || ".join(errors[:6]))
            if errors:
                for e in errors[:12]:
                    print("ERR:", e, flush=True)
        finally:
            browser.close()

    for mid in created_maps:
        api("DELETE", f"/api/maps/{mid}?confirm=true")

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
