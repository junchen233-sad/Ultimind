"""阶段 3 e2e：编辑模式、撤销重做、剪贴板（引用/同名节点/剪切）、危险操作预览确认、搜索分组显示。"""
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
SUFFIX = str(int(time.time()))[-4:]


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


def fill_dialog(page, key, value):
    page.fill(f'#dialog-fields [data-dialog-field="{key}"]', value)


def tap_node(page, nid, wait=260):
    page.evaluate("(id) => { const el = __ultimind.cy.$id('n' + id); if (el.length) el.emit('tap'); }", nid)
    page.wait_for_timeout(wait)


def select_option_dialog(page, key, value):
    page.select_option(f'#dialog-fields [data-dialog-field="{key}"]', value)


def free_point(page):
    return page.evaluate("""() => {
      const r = document.querySelector('#cy').getBoundingClientRect();
      const clusters = __ultimind.cy.nodes('[kind="cluster"]').map(n => n.renderedBoundingBox({includeLabels:false, includeOverlays:false}));
      const pts = [];
      for (let y = 100; y < r.height - 100; y += 20) {
        for (let x = 40; x < r.width - 40; x += 20) {
          if (clusters.some(b => x > b.x1 - 12 && x < b.x2 + 12 && y > b.y1 - 12 && y < b.y2 + 12)) continue;
          if (x > r.width * 0.5 && y > r.height - 110) continue;  // 避开右下角工具栏
          pts.push({ x: r.left + x, y: r.top + y, rx: x, ry: y });
        }
      }
      if (!pts.length) return null;
      // 取靠近画布中部偏下的空点，便于粘贴后观察
      pts.sort((a, b) => Math.hypot(a.rx - r.width * 0.5, a.ry - r.height * 0.72) - Math.hypot(b.rx - r.width * 0.5, b.ry - r.height * 0.72));
      return pts[0];
    }""")


def click_blank(page, point):
    page.mouse.click(point["x"], point["y"])
    page.wait_for_timeout(200)


def dblclick_blank(page, point):
    page.mouse.click(point["x"], point["y"])
    page.wait_for_timeout(80)
    page.mouse.click(point["x"], point["y"], click_count=2)
    page.wait_for_timeout(300)


def graph_of(page):
    return api("GET", f"/api/maps/{page.evaluate('() => __ultimind.currentMapId')}/graph")


def concept_named(g, name):
    return [n for n in g["nodes"] if n["name"] == name]


def edge_between(g, a_id, b_id):
    return [e for e in g["edges"] if {e["source"], e["target"]} == {a_id, b_id}]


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
        page.wait_for_timeout(400)

        # 打开「化学 · 必修一」（14 概念 / 12 画布关系 / 3 个 AI 规划的主题分组）
        tree = api("GET", "/api/tree")
        target = next(m for m in tree["maps"] if m["title"] == "化学 · 必修一")
        page.evaluate("(id) => document.querySelector('#tree-root [data-open-map=\"' + id + '\"]').click()", target["id"])
        page.wait_for_function("(id) => __ultimind.currentMapId === id && __ultimind.graph.nodes.length > 0", arg=target["id"], timeout=8000)
        page.wait_for_timeout(700)
        map_id = target["id"]

        # ---------- 1. 打开时已有 AI 规划的主题分组；E 进入编辑模式后可直接编辑 ----------
        base_groups = page.evaluate("() => __ultimind.graph.groups")
        page.keyboard.press("e")
        page.wait_for_function("() => __ultimind.editMode === true", timeout=3000)
        page.wait_for_function("() => __ultimind.graph.groups.length > 0", timeout=6000)
        page.wait_for_timeout(700)
        groups = page.evaluate("() => __ultimind.graph.groups")
        check("按 E 进入编辑模式（工具条/分组面板/徽标可见）", page.is_visible("#edit-toolbar") and page.is_visible("#group-panel") and page.is_visible("#edit-badge") and page.evaluate("() => document.body.classList.contains('edit-mode')"))
        check("AI 规划的主题分组已落库（3 组都有成员且命名可读）", len(base_groups) == 3 and len(groups) == 3 and all(g["member_count"] > 0 for g in groups) and any(g["name"] == "理论基础" for g in groups), f"groups={[(g['name'], g['member_count']) for g in groups]}")
        g_nodes = page.evaluate("() => __ultimind.graph.nodes.filter(n => n.group_id !== null && !n.auto_created).length")
        check("分组的概念都带 group_id", g_nodes == 14, f"{g_nodes} 个")
        page.screenshot(path=f"{OUT}/E3_edit_mode.png")

        # ---------- 2. 搜索结果显示分组 ----------
        page.fill("#graph-search", "认知")
        page.wait_for_timeout(250)
        metas = page.locator("#search-results .search-item-meta").all_inner_texts()
        check("搜索下拉显示所属分组", len(metas) > 0 and any("分组" in m for m in metas), " | ".join(metas[:3]))
        page.fill("#graph-search", "")
        page.keyboard.press("Escape")
        page.wait_for_timeout(200)

        # ---------- 3. 双击空白处新建概念（带坐标钉住） ----------
        pt = free_point(page)
        check("找到画布空白点", bool(pt), str(pt))
        dblclick_blank(page, pt)
        page.wait_for_selector("#dialog-modal:not(.hidden)", timeout=3000)
        check("双击空白处弹出新建概念对话框", "新建概念" in page.inner_text("#dialog-title"), page.inner_text("#dialog-title"))
        c_name = f"编辑测试概念{SUFFIX}"
        fill_dialog(page, "name", c_name)
        fill_dialog(page, "definition", "用于验证编辑模式的新建、改名、分组与删除。")
        page.click("#dialog-confirm")
        page.wait_for_function("() => document.querySelector('#dialog-modal').classList.contains('hidden')", timeout=5000)
        page.wait_for_timeout(900)
        g = graph_of(page)
        created = concept_named(g, c_name)
        check("双击空白处新建概念成功", len(created) == 1, f"{len(created)}")
        cid = created[0]["id"] if created else None
        check("新建的概念带钉住坐标（pos_x/pos_y）", bool(created) and created[0]["pos_x"] is not None and created[0]["pos_y"] is not None, str(created[0]["pos_x"]) + "," + str(created[0]["pos_y"]) if created else "")

        # ---------- 4. 编辑概念：改名、改解释、加入分组 ----------
        tap_node(page, cid)
        page.wait_for_selector("#edit-concept-name", timeout=4000)
        first_group = page.evaluate("() => __ultimind.graph.groups[0]")
        new_name = f"编辑测试概念改名{SUFFIX}"
        page.fill("#edit-concept-name", new_name)
        page.fill("#edit-concept-def", "已通过编辑表单更新解释，并放入了一个分组。")
        page.select_option("#edit-concept-group", str(first_group["id"]))
        page.click('[data-action="save-concept"]')
        page.wait_for_timeout(1100)
        g = graph_of(page)
        edited = next((n for n in g["nodes"] if n["id"] == cid), None)
        check("编辑概念：改名/解释/加入分组生效", bool(edited) and edited["name"] == new_name and edited["group_id"] == first_group["id"] and "编辑表单" in (edited["definition"] or ""), str(edited and {k: edited[k] for k in ("name", "group_id", "definition")}))
        check("编辑后的概念带手动编辑标记", bool(edited) and edited["user_edited"] in (1, True), str(edited and edited["user_edited"]))

        # 未改动保存时提示“没有变化”
        page.fill("#edit-concept-name", new_name)
        page.click('[data-action="save-concept"]')
        page.wait_for_timeout(300)
        check("无改动保存提示没有变化", "没有变化" in page.inner_text("#toast"), page.inner_text("#toast"))

        # ---------- 5. 分组：重命名、新建空分组、删除预览与撤销/重做 ----------
        page.click(f'#group-list [data-group-rename="{first_group["id"]}"]')
        page.wait_for_selector("#dialog-modal:not(.hidden)", timeout=3000)
        fill_dialog(page, "name", "改名分组")
        page.click("#dialog-confirm")
        page.wait_for_timeout(900)
        check("重命名分组生效", any(x["name"] == "改名分组" for x in page.evaluate("() => __ultimind.graph.groups")))

        page.click("#group-new")
        page.wait_for_selector("#dialog-modal:not(.hidden)")
        fill_dialog(page, "name", "空分组")
        page.click("#dialog-confirm")
        page.wait_for_timeout(900)
        empty_group = next((x for x in page.evaluate("() => __ultimind.graph.groups") if x["name"] == "空分组"), None)
        check("新建空分组生效", bool(empty_group))

        # 删除有成员的分组：先预览
        page.click(f'#group-list [data-group-delete="{first_group["id"]}"]')
        page.wait_for_selector("#dialog-modal:not(.hidden)", timeout=3000)
        dlg_txt = page.inner_text("#dialog-modal")
        check("删除分组前预览影响（列成员、说明不删概念）", "不会被删除" in dlg_txt and "未分组" in dlg_txt and "组内概念" in dlg_txt, dlg_txt.replace("\n", " ")[:120])
        page.screenshot(path=f"{OUT}/E3_delete_group_preview.png")
        page.click("#dialog-confirm")
        page.wait_for_function("() => document.querySelector('#dialog-modal').classList.contains('hidden')", timeout=5000)
        page.wait_for_timeout(900)
        g = graph_of(page)
        check("删除分组后概念回到未分组", all(x["id"] != first_group["id"] for x in g["groups"]) and next(n for n in g["nodes"] if n["id"] == cid)["group_id"] is None)
        page.keyboard.press("Control+z")
        page.wait_for_timeout(1100)
        g = graph_of(page)
        check("Ctrl+Z 撤销删除分组（分组与成员恢复）", any(x["id"] == first_group["id"] for x in g["groups"]) and next(n for n in g["nodes"] if n["id"] == cid)["group_id"] == first_group["id"])
        page.keyboard.press("Control+y")
        page.wait_for_timeout(1100)
        g = graph_of(page)
        check("Ctrl+Y 重做删除分组", all(x["id"] != first_group["id"] for x in g["groups"]))
        page.keyboard.press("Control+z")
        page.wait_for_timeout(1100)
        check("再次撤销恢复分组", any(x["id"] == first_group["id"] for x in graph_of(page)["groups"]))
        page.wait_for_timeout(300)

        # ---------- 6. 新建关系 + 重复关系 409 + 修改关系类型 + 缓存失效 ----------
        all_nodes = graph_of(page)["nodes"]
        other = next(n for n in all_nodes if n["name"] == "容量限制")
        existing_edges = len(graph_of(page)["edges"])
        page.click("#edit-new-relation")
        page.wait_for_selector("#dialog-modal:not(.hidden)")
        select_option_dialog(page, "source_id", str(cid))
        select_option_dialog(page, "target_id", str(other["id"]))
        select_option_dialog(page, "type", "derives")
        fill_dialog(page, "explanation", "编辑模式里手动建立的关系。")
        page.click("#dialog-confirm")
        page.wait_for_function("() => document.querySelector('#dialog-modal').classList.contains('hidden')", timeout=5000)
        page.wait_for_timeout(1000)
        g = graph_of(page)
        new_edges = edge_between(g, cid, other["id"])
        check("新建关系成功并选中该关系", len(new_edges) == 1 and len(g["edges"]) == existing_edges + 1 and page.evaluate("() => __ultimind.selected && __ultimind.selected.kind") == "edge", f"edges={len(g['edges'])}")
        rid = new_edges[0]["id"] if new_edges else None

        # 重复新建同类型同端点 → 409 错误显示在对话框
        page.click("#edit-new-relation")
        page.wait_for_selector("#dialog-modal:not(.hidden)")
        select_option_dialog(page, "source_id", str(cid))
        select_option_dialog(page, "target_id", str(other["id"]))
        select_option_dialog(page, "type", "derives")
        page.click("#dialog-confirm")
        page.wait_for_timeout(700)
        err = page.inner_text("#dialog-error")
        check("重复关系被拒绝并在对话框提示", ("已经存在" in err or "已存在" in err or "重复" in err) and page.locator("#dialog-modal:not(.hidden)").count() == 1, err)
        page.keyboard.press("Escape")
        page.wait_for_timeout(300)
        check("Esc 关闭错误对话框", page.locator("#dialog-modal.hidden").count() == 1)

        # 选中刚建的关系（通过概念详情里的关系项点选）
        tap_node(page, cid)
        page.wait_for_selector("#detail-content .rel-item", timeout=4000)
        page.locator("#detail-content .rel-item", has_text="容量限制").first.click()
        page.wait_for_selector("#edit-rel-type", timeout=4000)
        page.wait_for_timeout(600)
        chain_before = page.inner_text("#chain-section")
        page.select_option("#edit-rel-type", "causal")
        page.fill("#edit-rel-expl", "改成因果关系，用于验证缓存失效。")
        page.click('[data-action="save-relation"]')
        page.wait_for_timeout(1300)
        rel = api("GET", f"/api/relations/{rid}")
        check("修改关系类型/说明生效", rel.get("type") == "causal" and "缓存失效" in (rel.get("explanation") or ""), str(rel.get("type")))
        check("关系修改后不自动重新生成思维链（需显式点击）", page.locator("#chain-section .cached-note").count() == 0 and "不会自动" in page.inner_text("#chain-section"))
        page.click('#detail-content [data-action="show-chain"]')
        page.wait_for_selector("#chain-section .cached-note", timeout=10000)
        chain_after = page.inner_text("#chain-section")
        check("关系修改后思维链缓存失效并重新生成", "新生成" in chain_after, chain_after.replace("\n", " ")[:80])

        # 撤销改类型 → 恢复 derives
        page.keyboard.press("Control+z")
        page.wait_for_timeout(1200)
        check("Ctrl+Z 撤销关系修改", api("GET", f"/api/relations/{rid}").get("type") == "derives")
        page.keyboard.press("Control+y")
        page.wait_for_timeout(1200)
        check("Ctrl+Y 重做关系修改", api("GET", f"/api/relations/{rid}").get("type") == "causal")
        page.keyboard.press("Control+z")
        page.wait_for_timeout(1200)

        # 删除关系（预览 + 确认 + 撤销）
        tap_node(page, cid)
        page.wait_for_selector("#detail-content .rel-item", timeout=4000)
        page.locator("#detail-content .rel-item", has_text="容量限制").first.click()
        page.wait_for_selector('[data-action="delete-relation"]', timeout=4000)
        page.click('[data-action="delete-relation"]')
        page.wait_for_selector("#dialog-modal:not(.hidden)", timeout=3000)
        dlg = page.inner_text("#dialog-modal")
        check("删除关系前有预览确认", "删除这条关系" in dlg and "容量限制" in dlg, dlg.replace("\n", " ")[:100])
        page.click("#dialog-confirm")
        page.wait_for_function("() => document.querySelector('#dialog-modal').classList.contains('hidden')", timeout=5000)
        page.wait_for_timeout(1100)
        check("关系已删除", not edge_between(graph_of(page), cid, other["id"]))
        page.keyboard.press("Control+z")
        page.wait_for_timeout(1200)
        restored_edges = edge_between(graph_of(page), cid, other["id"])
        check("Ctrl+Z 撤销删除关系", len(restored_edges) == 1)
        rid = restored_edges[0]["id"] if restored_edges else rid

        # ---------- 7. 旧传送门引用已删除（Ctrl+C 不再复制引用） ----------
        design = next(n for n in graph_of(page)["nodes"] if n["name"] == "教学设计" and n["degree"] > 0)
        tap_node(page, design["id"])
        page.wait_for_timeout(300)
        refs_before = len(graph_of(page)["refs"])
        check("旧传送门引用已删除（refs 为空）", refs_before == 0, f"refs={refs_before}")
        page.keyboard.press("Control+c")
        page.wait_for_timeout(300)
        check("Ctrl+C 不再复制引用（无「传送门引用」提示）", "传送门引用" not in page.inner_text("#toast"), page.inner_text("#toast")[:60])

        # ---------- 8. Ctrl+Shift+C 复制同名节点 + Ctrl+V ----------
        page.evaluate("(id) => { const el = __ultimind.cy.$id('n' + id); if (el.length) el.emit('tap'); }", design["id"])
        page.wait_for_timeout(200)
        page.keyboard.press("Control+Shift+C")
        page.wait_for_timeout(250)
        check("Ctrl+Shift+C 复制同名节点（提示）", "同名节点" in page.inner_text("#toast"), page.inner_text("#toast")[:70])
        pt3 = free_point(page)
        page.mouse.move(pt3["x"], pt3["y"])
        page.wait_for_timeout(100)
        page.keyboard.press("Control+v")
        page.wait_for_timeout(1200)
        g = graph_of(page)
        same_name = [n for n in g["nodes"] if n["name"] == "教学设计" and not n.get("auto_created")]
        check("粘贴出同名节点（与原概念无关系）", len(same_name) == 2 and any(n["degree"] == 0 for n in same_name), f"count={len(same_name)} degrees={[n['degree'] for n in same_name]}")
        dup = next((n for n in same_name if n["id"] != design["id"]), None)

        # 搜索同名概念，显示所属分组以区分
        page.fill("#graph-search", "教学设计")
        page.wait_for_timeout(300)
        items = page.locator("#search-results .search-item").count()
        metas = page.locator("#search-results .search-item-meta").all_inner_texts()
        check("搜索同名概念返回 2 条且都标出所属分组", items >= 2 and all("分组" in m for m in metas[:2]), " | ".join(metas[:2]))
        page.screenshot(path=f"{OUT}/E3_search_group.png")
        page.keyboard.press("Escape")
        page.wait_for_timeout(250)

        # ---------- 9. Ctrl+X 剪切同名节点：确认删除 → Ctrl+V 粘贴回来 ----------
        if dup:
            tap_node(page, dup["id"])
            page.wait_for_timeout(200)
            page.keyboard.press("Control+x")
            page.wait_for_selector("#dialog-modal:not(.hidden)", timeout=3000)
            check("Ctrl+X 剪切先弹删除确认", "删除概念" in page.inner_text("#dialog-title"), page.inner_text("#dialog-title"))
            page.click("#dialog-confirm")
            page.wait_for_function("() => document.querySelector('#dialog-modal').classList.contains('hidden')", timeout=5000)
            page.wait_for_timeout(1100)
            check("剪切后原同名节点被删除", all(n["id"] != dup["id"] for n in graph_of(page)["nodes"]))
            pt4 = free_point(page)
            page.mouse.move(pt4["x"], pt4["y"])
            page.keyboard.press("Control+v")
            page.wait_for_timeout(1200)
            g = graph_of(page)
            same_again = [n for n in g["nodes"] if n["name"] == "教学设计" and not n.get("auto_created")]
            check("剪切后 Ctrl+V 粘贴回同名节点（无关系）", len(same_again) == 2 and max(n["degree"] for n in same_again) > 0 and min(n["degree"] for n in same_again) == 0, f"degrees={[n['degree'] for n in same_again]}")
            dup2 = next(n for n in same_again if n["degree"] == 0)
        else:
            dup2 = None

        # ---------- 10. Ctrl+S 保存位置 ----------
        page.keyboard.press("Control+s")
        page.wait_for_timeout(300)
        check("Ctrl+S 保存布局位置并提示", "已保存" in page.inner_text("#toast"), page.inner_text("#toast")[:60])

        # ---------- 11. 删除概念：预览列出相连关系 → 确认 → 撤销恢复 ----------
        g = graph_of(page)
        before_deg = next(n for n in g["nodes"] if n["id"] == design["id"])["degree"]
        tap_node(page, design["id"])
        page.wait_for_selector('[data-action="delete-concept"]', timeout=4000)
        page.click('[data-action="delete-concept"]')
        page.wait_for_selector("#dialog-modal:not(.hidden)", timeout=3000)
        dlg = page.inner_text("#dialog-modal")
        check("删除概念预览列出相连关系", "将同时删除" in dlg and "条相连关系" in dlg, dlg.replace("\n", " ")[:150])
        page.screenshot(path=f"{OUT}/E3_delete_concept_preview.png")
        page.click("#dialog-confirm")
        page.wait_for_function("() => document.querySelector('#dialog-modal').classList.contains('hidden')", timeout=5000)
        page.wait_for_timeout(1200)
        g = graph_of(page)
        check("概念删除成功", all(n["id"] != design["id"] for n in g["nodes"]), f"nodes={len(g['nodes'])}")
        check("删除节点过程无控制台错误", len(errors) == 0, " || ".join(errors[:3]))
        page.keyboard.press("Control+z")
        page.wait_for_timeout(1400)
        g = graph_of(page)
        restored = next((n for n in g["nodes"] if n["id"] == design["id"]), None)
        check("Ctrl+Z 撤销删除概念（概念/关系恢复）", bool(restored) and restored["degree"] == before_deg, f"degree={restored['degree'] if restored else None}")

        # ---------- 12. Delete 键删除选中的同名节点 ----------
        if not page.evaluate("() => __ultimind.editMode"):
            page.keyboard.press("e")
            page.wait_for_timeout(500)
        if dup2:
            tap_node(page, dup2["id"])
            page.wait_for_timeout(200)
            page.keyboard.press("Delete")
            page.wait_for_selector("#dialog-modal:not(.hidden)", timeout=3000)
            check("Delete 键删除选中概念前弹确认", "删除概念" in page.inner_text("#dialog-title"))
            page.click("#dialog-confirm")
            page.wait_for_function("() => document.querySelector('#dialog-modal').classList.contains('hidden')", timeout=5000)
            page.wait_for_timeout(1100)
            check("Delete 键删除概念成功", all(n["id"] != dup2["id"] for n in graph_of(page)["nodes"]))

        # ---------- 13. 撤销/重做按钮状态 ----------
        undo_disabled = page.is_disabled("#btn-undo")
        redo_disabled = page.is_disabled("#btn-redo")
        check("撤销/重做按钮状态反映历史", (not undo_disabled) and redo_disabled, f"undo_disabled={undo_disabled} redo_disabled={redo_disabled}")
        page.click("#btn-undo")
        page.wait_for_timeout(1100)
        check("点击撤销按钮恢复上一步（同名节点回来）", any(n["id"] == dup2["id"] for n in graph_of(page)["nodes"]))
        page.click("#btn-redo")
        page.wait_for_timeout(1100)
        check("点击重做按钮再次删除", all(n["id"] != dup2["id"] for n in graph_of(page)["nodes"]))

        page.screenshot(path=f"{OUT}/E3_after_edit.png")

        # 退出编辑模式
        page.keyboard.press("Escape")
        page.wait_for_timeout(150)
        if page.evaluate("() => __ultimind.editMode"):
            page.keyboard.press("e")
            page.wait_for_timeout(300)
        check("退出编辑模式", page.evaluate("() => __ultimind.editMode") is False)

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
