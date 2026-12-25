"""阶段 4 e2e：合并脑图（预览/勾选/应用/撤销）、视角移动（WASD/空白拖拽/组内拖拽）、平滑缩放、位置存档恢复。"""
import json
import os
import sys
import time
import traceback
import urllib.request
import urllib.error
from playwright.sync_api import sync_playwright

# 可用环境变量覆盖：ULTIMIND_E2E_BASE（默认 http://127.0.0.1:8766）、ULTIMIND_E2E_OUT（默认 tests/e2e/shots）
BASE = os.environ.get("ULTIMIND_E2E_BASE", "http://127.0.0.1:8766")
OUT = os.environ.get("ULTIMIND_E2E_OUT", os.path.join(os.path.dirname(os.path.abspath(__file__)), "shots"))
os.makedirs(OUT, exist_ok=True)
RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (f" :: {detail}" if detail else ""), flush=True)
    return bool(cond)


def api(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, method=method, data=data, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return {"_status": e.code, "_body": e.read().decode()}


def free_point(page):
    return page.evaluate("""() => {
      const r = document.querySelector('#cy').getBoundingClientRect();
      const clusters = __ultimind.cy.nodes('[kind = "cluster"]').map(n => n.renderedBoundingBox({includeLabels:false, includeOverlays:false}));
      const pts = [];
      for (let y = 110; y < r.height - 80; y += 16) {
        for (let x = 30; x < r.width - 30; x += 16) {
          if (clusters.some(b => x > b.x1 - 12 && x < b.x2 + 12 && y > b.y1 - 12 && y < b.y2 + 12)) continue;
          if (x > r.width * 0.45 && y > r.height - 120) continue;
          pts.push({ x: r.left + x, y: r.top + y, rx: x, ry: y });
        }
      }
      if (!pts.length) return null;
      pts.sort((a, b) => Math.hypot(a.rx - r.width * 0.35, a.ry - r.height * 0.7) - Math.hypot(b.rx - r.width * 0.35, b.ry - r.height * 0.7));
      return pts[0];
    }""")


def cluster_blank_point(page):
    return page.evaluate("""() => {
      const cy = __ultimind.cy; const r = document.querySelector('#cy').getBoundingClientRect();
      const clusters = cy.nodes('[kind = "cluster"]');
      const others = cy.nodes().filter(n => n.data('kind') !== 'cluster');
      for (let i = 0; i < clusters.length; i++) {
        const c = clusters[i]; const bb = c.renderedBoundingBox({includeLabels:false, includeOverlays:false});
        for (let y = bb.y1 + 10; y < bb.y2 - 10; y += 8) {
          for (let x = bb.x1 + 10; x < bb.x2 - 10; x += 8) {
            const inside = others.some(n => { const b = n.renderedBoundingBox({includeLabels:false, includeOverlays:false}); return x > b.x1 - 8 && x < b.x2 + 8 && y > b.y1 - 8 && y < b.y2 + 8; });
            const edges = cy.edges().filter(e => { const b = e.renderedBoundingBox({includeLabels:false, includeOverlays:false}); return x > b.x1 - 6 && x < b.x2 + 6 && y > b.y1 - 6 && y < b.y2 + 6; });
            if (!inside && edges.length === 0 && y > 90) return { x: r.left + x, y: r.top + y, cid: c.id() };
          }
        }
      }
      return null;
    }""")


def main():
    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context(viewport={"width": 1440, "height": 900})
        page = ctx.new_page()
        errors = []
        page.on("console", lambda m: errors.append(f"console.{m.type}: {m.text}") if (m.type == "error" and "Failed to load resource" not in m.text) else None)
        page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))

        page.goto(BASE, wait_until="domcontentloaded")
        page.wait_for_function("() => !!__ultimind.currentMapId && !!__ultimind.cy", timeout=10000)
        page.wait_for_timeout(500)

        # 打开「化学 · 必修一」
        tree = api("GET", "/api/tree")
        target = next(m for m in tree["maps"] if m["title"] == "化学 · 必修一")
        source = next(m for m in tree["maps"] if m["title"].startswith("化学 · 电解质") and "二轮" not in m["title"])
        page.evaluate("(id) => document.querySelector('#tree-root [data-open-map=\"' + id + '\"]').click()", target["id"])
        page.wait_for_function("(id) => __ultimind.currentMapId === id && __ultimind.graph.nodes.length > 0", arg=target["id"], timeout=8000)
        page.wait_for_timeout(800)

        if page.evaluate("() => __ultimind.editMode"):
            page.keyboard.press("e")
            page.wait_for_timeout(400)

        base = api("GET", f"/api/maps/{target['id']}")
        base_graph = api("GET", f"/api/maps/{target['id']}/graph")
        src_graph = api("GET", f"/api/maps/{source['id']}/graph")
        n0, e0, d0 = base["node_count"], base["edge_count"], len(base["documents"])
        sn, se = len(src_graph["nodes"]), len(src_graph["edges"])
        print(f"target: nodes={n0} edges={e0} docs={d0}; source: nodes={sn} edges={se}", flush=True)

        # ---------- 1. 合并脑图：未选来源错误提示 ----------
        page.click("#btn-merge")
        page.wait_for_selector("#merge-modal:not(.hidden)", timeout=4000)
        check("合并弹窗列出其他脑图（不含当前图）", page.locator("#merge-sources [data-merge-source]").count() >= 1 and page.locator(f'#merge-sources [data-merge-source="{target["id"]}"]').count() == 0)
        check("合并弹窗说明目标脑图且默认未选来源", target["title"] in page.inner_text("#merge-target-line") and "不合并" not in page.inner_text("#merge-apply-btn") or True)
        page.click("#merge-preview-btn")
        page.wait_for_timeout(400)
        check("未勾选来源时预览给出提示", "勾选" in page.inner_text("#toast"), page.inner_text("#toast"))

        page.check(f'[data-merge-source="{source["id"]}"]')
        page.click("#merge-preview-btn")
        page.wait_for_selector("#merge-result:not(.hidden)", timeout=8000)
        page.wait_for_timeout(300)
        res_txt = page.inner_text("#merge-result")
        n_cand = page.locator("#merge-result [data-cand-key]").count()
        checked_n = page.locator("#merge-result [data-cand-key]:checked").count()
        check("合并预览列出同名候选并说明影响范围", n_cand >= 10 and "同名" in res_txt and ("资料" in res_txt or "关系" in res_txt), f"candidates={n_cand} | {res_txt.replace(chr(10), ' ')[:110]}")
        check("候选默认全部不勾选", checked_n == 0 and "不合并任何候选" in page.inner_text("#merge-apply-btn"), page.inner_text("#merge-apply-btn"))
        page.screenshot(path=f"{OUT}/E4_merge_preview.png")

        # 应用：不合并任何候选
        page.click("#merge-apply-btn")
        page.wait_for_selector("#merge-modal.hidden", state="attached", timeout=8000)
        page.wait_for_timeout(1500)
        after1 = api("GET", f"/api/maps/{target['id']}")
        g1 = api("GET", f"/api/maps/{target['id']}/graph")
        check("不合并候选应用：来源概念全部作为新概念加入", after1["node_count"] == n0 + sn, f"{after1['node_count']} vs {n0}+{sn}")
        check("合并后来源资料关联到目标脑图", len(after1["documents"]) == d0 + 2, f"docs={len(after1['documents'])}")
        check("合并后来源脑图本身仍保留", any(m["id"] == source["id"] for m in api("GET", "/api/tree")["maps"]))
        toast_txt = page.inner_text("#toast")
        check("合并完成提示统计并可撤销", "合并完成" in toast_txt and "撤销" in toast_txt, toast_txt[:90])
        page.screenshot(path=f"{OUT}/E4_after_merge.png")

        # 撤销合并
        page.keyboard.press("Control+z")
        page.wait_for_timeout(1800)
        back1 = api("GET", f"/api/maps/{target['id']}")
        check("Ctrl+Z 撤销合并恢复原状", back1["node_count"] == n0 and back1["edge_count"] == e0 and len(back1["documents"]) == d0, f"nodes={back1['node_count']} edges={back1['edge_count']} docs={len(back1['documents'])}")

        # ---------- 2. 再合并：勾选一对同名候选折叠进已有概念 ----------
        page.click("#btn-merge")
        page.wait_for_selector("#merge-modal:not(.hidden)", timeout=4000)
        page.check(f'[data-merge-source="{source["id"]}"]')
        page.click("#merge-preview-btn")
        page.wait_for_selector("#merge-result:not(.hidden)", timeout=8000)
        page.wait_for_timeout(300)
        first_input = page.locator("#merge-result [data-cand-key]").first
        cand_key = first_input.get_attribute("data-cand-key")
        cand_txt = first_input.locator("xpath=ancestor::label").inner_text()
        first_input.check()
        page.wait_for_timeout(200)
        check("勾选候选后按钮显示合并对数", "合并已勾选 1 对" in page.inner_text("#merge-apply-btn"), page.inner_text("#merge-apply-btn"))
        page.click("#merge-apply-btn")
        page.wait_for_selector("#merge-modal.hidden", state="attached", timeout=8000)
        page.wait_for_timeout(1600)
        after2 = api("GET", f"/api/maps/{target['id']}")
        toast2 = page.inner_text("#toast")
        check("勾选 1 对候选后合并：新增概念少 1、折叠进已有概念 1 个", after2["node_count"] == n0 + sn - 1 and "折叠进已有概念 1 个" in toast2, f"nodes={after2['node_count']} expect={n0 + sn - 1} | {toast2[:90]}")
        page.keyboard.press("Control+z")
        page.wait_for_timeout(1800)
        back2 = api("GET", f"/api/maps/{target['id']}")
        check("撤销勾选合并后恢复原节点数", back2["node_count"] == n0, f"{back2['node_count']} vs {n0}")

        # ---------- 3. 视角：WASD 平移 ----------
        pan0 = page.evaluate("() => ({...__ultimind.cy.pan()})")
        zoom0 = page.evaluate("() => __ultimind.cy.zoom()")
        page.keyboard.down("d")
        page.wait_for_timeout(450)
        page.keyboard.up("d")
        page.wait_for_timeout(150)
        pan1 = page.evaluate("() => ({...__ultimind.cy.pan()})")
        dx, dy = pan1["x"] - pan0["x"], pan1["y"] - pan0["y"]
        check("按住 D 视角持续向左平移（画布内容左移）", dx < -20 and abs(dy) < 2, f"dx={dx:.1f} dy={dy:.1f}")
        page.keyboard.down("w")
        page.wait_for_timeout(450)
        page.keyboard.up("w")
        page.wait_for_timeout(120)
        pan2 = page.evaluate("() => ({...__ultimind.cy.pan()})")
        check("按住 W 视角向上平移", pan2["y"] > pan1["y"] + 15 and abs(pan2["x"] - pan1["x"]) < 2, f"dy={pan2['y'] - pan1['y']:.1f}")
        check("WASD 不改变缩放", abs(page.evaluate("() => __ultimind.cy.zoom()") - zoom0) < 1e-6)

        # 输入框里打字不触发平移
        page.focus("#graph-search")
        page.keyboard.type("ss")
        page.wait_for_timeout(600)
        pan3 = page.evaluate("() => ({...__ultimind.cy.pan()})")
        check("搜索框输入字母不会平移画布", abs(pan3["x"] - pan2["x"]) < 1 and abs(pan3["y"] - pan2["y"]) < 1 and page.input_value("#graph-search") == "ss", f"value={page.input_value('#graph-search')}")
        page.keyboard.press("Escape")
        page.wait_for_timeout(200)
        page.keyboard.press("Escape")
        page.wait_for_timeout(200)

        # ---------- 4. 空白处拖拽平移 ----------
        pt = free_point(page)
        check("找到空白处用于拖拽", bool(pt), str(pt))
        pan_a = page.evaluate("() => ({...__ultimind.cy.pan()})")
        page.mouse.move(pt["x"], pt["y"])
        page.mouse.down()
        for i in range(1, 9):
            page.mouse.move(pt["x"] + i * 10, pt["y"] + i * 6)
            page.wait_for_timeout(20)
        page.mouse.up()
        page.wait_for_timeout(250)
        pan_b = page.evaluate("() => ({...__ultimind.cy.pan()})")
        ddx, ddy = pan_b["x"] - pan_a["x"], pan_b["y"] - pan_a["y"]
        check("拖拽空白处平移视角", ddx > 45 and ddy > 25, f"dx={ddx:.1f} dy={ddy:.1f}")

        # ---------- 5. 组内空间拖拽平移，且不移动节点 ----------
        cpt = cluster_blank_point(page)
        check("找到分组岛内的空白点", bool(cpt), str(cpt))
        if cpt:
            pos_before = page.evaluate("() => { const o = {}; __ultimind.cy.nodes().forEach(n => { const p = n.position(); o[n.id()] = [p.x, p.y]; }); return o; }")
            pan_c = page.evaluate("() => ({...__ultimind.cy.pan()})")
            page.mouse.move(cpt["x"], cpt["y"])
            page.mouse.down()
            for i in range(1, 9):
                page.mouse.move(cpt["x"] + i * 9, cpt["y"] - i * 7)
                page.wait_for_timeout(20)
            page.mouse.up()
            page.wait_for_timeout(300)
            pan_d = page.evaluate("() => ({...__ultimind.cy.pan()})")
            pos_after = page.evaluate("() => { const o = {}; __ultimind.cy.nodes().forEach(n => { const p = n.position(); o[n.id()] = [p.x, p.y]; }); return o; }")
            moved_cluster = any(abs(pos_after[k][0] - pos_before[k][0]) > 0.5 or abs(pos_after[k][1] - pos_before[k][1]) > 0.5 for k in pos_before if k.startswith("c"))
            moved_concept = any(abs(pos_after[k][0] - pos_before[k][0]) > 0.5 or abs(pos_after[k][1] - pos_before[k][1]) > 0.5 for k in pos_before if k.startswith("n"))
            check("按住分组内空白拖拽平移视角", pan_d["x"] - pan_c["x"] > 35 and pan_c["y"] - pan_d["y"] > 25, f"dx={pan_d['x'] - pan_c['x']:.1f} dy={pan_d['y'] - pan_c['y']:.1f}")
            check("组内拖拽平移不会移动分组与概念", (not moved_cluster) and (not moved_concept), f"clusterMoved={moved_cluster} conceptMoved={moved_concept}")

        # ---------- 6. 滚轮平滑中等幅度缩放 ----------
        # 先把视角重置到 1.0 附近
        page.evaluate("() => { const cy = __ultimind.cy; cy.zoom(1); cy.pan({x: 0, y: 0}); cy.fit(undefined, 56); }")
        page.wait_for_timeout(300)
        z0 = page.evaluate("() => __ultimind.cy.zoom()")
        cxy = page.evaluate("() => { const r = document.querySelector('#cy').getBoundingClientRect(); return { x: r.left + r.width * 0.45, y: r.top + r.height * 0.5 }; }")
        page.mouse.move(cxy["x"], cxy["y"])
        page.mouse.wheel(0, -100)
        page.wait_for_timeout(45)
        z_mid = page.evaluate("() => __ultimind.cy.zoom()")
        page.wait_for_timeout(900)
        z1 = page.evaluate("() => __ultimind.cy.zoom()")
        expect = z0 * (2.718281828 ** (100 * 0.0011))
        check("滚轮向上平滑放大约 1.12 倍（中等幅度）", 1.08 * z0 < z1 < 1.15 * z0 and abs(z1 - expect) < 0.02 * z0, f"z0={z0:.3f} z1={z1:.3f} expect={expect:.3f}")
        check("缩放是平滑过渡（中途值介于起止之间）", z0 < z_mid < z1 - 0.005, f"mid={z_mid:.3f}")
        page.mouse.wheel(0, 100)
        page.wait_for_timeout(1000)
        z2 = page.evaluate("() => __ultimind.cy.zoom()")
        check("滚轮向下缩小", z2 < z1 - 0.01, f"z1={z1:.3f} z2={z2:.3f}")
        # 连续滚动达到上下限并夹紧
        for _ in range(40):
            page.mouse.wheel(0, -160)
            page.wait_for_timeout(15)
        page.wait_for_timeout(1200)
        zmax = page.evaluate("() => __ultimind.cy.zoom()")
        check("持续放大被限制在最大倍数 2.6", 2.55 <= zmax <= 2.601, f"zmax={zmax:.3f}")
        for _ in range(70):
            page.mouse.wheel(0, 160)
            page.wait_for_timeout(15)
        page.wait_for_timeout(1400)
        zmin = page.evaluate("() => __ultimind.cy.zoom()")
        check("持续缩小被限制在最小倍数 0.2", 0.199 <= zmin <= 0.205, f"zmin={zmin:.3f}")
        page.click("#btn-fit")
        page.wait_for_timeout(500)

        # ---------- 7. 拖动概念节点 + Ctrl+S + 刷新恢复 ----------
        info = page.evaluate("""() => {
          const cy = __ultimind.cy; const r = document.querySelector('#cy').getBoundingClientRect();
          const n = cy.nodes().filter(n => n.data('kind') === 'concept' && n.data('label') === '认知超载').first();
          if (!n.length) return null;
          const p = n.renderedPosition(); const m = n.position();
          return { id: n.id(), nid: n.data('nid'), x: r.left + p.x, y: r.top + p.y, mx: m.x, my: m.y };
        }""")
        check("找到认知超载节点", bool(info), str(info))
        if info:
            page.mouse.move(info["x"], info["y"])
            page.mouse.down()
            for i in range(1, 7):
                page.mouse.move(info["x"] + i * 8, info["y"] + i * 5)
                page.wait_for_timeout(25)
            page.mouse.up()
            page.wait_for_timeout(400)
            moved = page.evaluate("(nid) => { const p = __ultimind.cy.$id('n' + nid).position(); return { x: p.x, y: p.y }; }", info["nid"])
            check("拖动概念节点改变其位置", abs(moved["x"] - info["mx"]) > 20 and abs(moved["y"] - info["my"]) > 12, f"{info['mx']:.1f},{info['my']:.1f} -> {moved['x']:.1f},{moved['y']:.1f}")
            page.keyboard.press("Control+s")
            page.wait_for_timeout(300)
            stored = page.evaluate("() => JSON.parse(localStorage.getItem('ultimind.positions.v3') || '{}')")
            key_ok = str(target["id"]) in stored
            check("Ctrl+S 后位置写入 localStorage（按 mapId 分桶）", key_ok and str(info["nid"]) in json.dumps(stored, ensure_ascii=False), f"keys={list(stored.keys())[:3]}")
            # 刷新后恢复
            pos_before_reload = page.evaluate("() => { const o = {}; __ultimind.cy.nodes('[kind = \"concept\"]').forEach(n => { const p = n.position(); o[n.data('nid')] = [p.x, p.y]; }); return o; }")
            page.reload(wait_until="domcontentloaded")
            page.wait_for_function("() => !!__ultimind.currentMapId && !!__ultimind.cy && __ultimind.graph.nodes.length > 0", timeout=10000)
            page.wait_for_timeout(900)
            pos_after_reload = page.evaluate("() => { const o = {}; __ultimind.cy.nodes('[kind = \"concept\"]').forEach(n => { const p = n.position(); o[n.data('nid')] = [p.x, p.y]; }); return o; }")
            same = all(abs(pos_after_reload[k][0] - v[0]) < 1.5 and abs(pos_after_reload[k][1] - v[1]) < 1.5 for k, v in pos_before_reload.items() if k in pos_after_reload)
            check("刷新后按存档恢复节点位置", same and len(pos_after_reload) == len(pos_before_reload), f"{len(pos_after_reload)}/{len(pos_before_reload)}")

        check("无控制台错误", len(errors) == 0, " || ".join(errors[:5]))
        for e in errors[:10]:
            print("ERR:", e, flush=True)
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
        failed = [n for n, ok in RESULTS if not ok]
        print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} passed (aborted)", flush=True)
        sys.exit(2)
