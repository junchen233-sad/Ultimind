"""阶段 2 后半段 e2e：导入弹窗目标选择、文档库多图关联、再导入、简介页、移除贡献、删除/恢复脑图。"""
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
# 本脚本会直接改写测试库中的文档原文来模拟「修正原文后继续处理」，必须与服务端的 ULTIMIND_DB 是同一个库
DB_PATH = os.environ.get("ULTIMIND_E2E_DB", "/tmp/um/ui_v3.db")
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


def wait_review(page):
    page.wait_for_selector("#review-view:not(.hidden)", timeout=20000)
    page.wait_for_timeout(200)


def confirm_review(page):
    page.click("#review-confirm")
    page.wait_for_selector("#review-view.hidden", state="attached", timeout=20000)
    page.wait_for_timeout(900)


def confirm_import_type(page):
    """v0.6：导入弹窗改为两段式——先识别类型，确认卡片出现后再按设置开始生成。"""
    page.wait_for_selector("#import-classify:not(.hidden)", timeout=10000)
    page.wait_for_timeout(120)
    page.click("#import-submit")


TEXT = ("认知负荷理论认为工作记忆容量有限，教学设计应尽量降低外在认知负荷，把认知资源留给图式构建，"
        "避免认知超载；内在认知负荷由元素交互性决定，相关认知负荷则指向图式构建本身。")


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

        # ---------- 0. 抽取失败 → 进度弹窗 → 修正原文后断点继续 → 审阅 → 入库 ----------
        page.click("#btn-import")
        page.wait_for_selector("#import-modal:not(.hidden)")
        page.check("#import-dest-new")
        resume_title = f"断点续传{SUFFIX}"
        page.fill("#import-new-map-title", resume_title)
        page.fill("#import-name", f"断点续传资料{SUFFIX}")
        page.fill("#import-text", "这是一段普通的学习笔记，用来验证抽取失败与断点续传的界面行为是否可靠。")
        page.click("#import-submit")
        confirm_import_type(page)
        page.wait_for_selector("#progress-resume:not(.hidden)", timeout=15000)
        page.wait_for_timeout(200)
        fail_bundle = page.evaluate("() => __ultimind.progress.bundle")
        err_txt = page.inner_text("#progress-error")
        check("抽取失败时进度弹窗停留在失败态并给出原因", fail_bundle.get("status") == "failed" and "演示模式" in err_txt and ("第 1 段" in err_txt or "片段" in err_txt), f"{fail_bundle.get('status')} | {err_txt[:80]}")
        check("失败后提供继续处理 / 重新抽取 / 放弃", page.is_visible("#progress-resume") and page.is_visible("#progress-retry") and page.is_visible("#progress-discard"))
        page.screenshot(path=f"{OUT}/E2_failed.png")
        # 后台把原文修正为演示模式支持的文本后，点“继续处理”从断点续传
        import sqlite3
        with sqlite3.connect(DB_PATH, timeout=5) as conn:
            conn.execute("UPDATE documents SET raw_text = ? WHERE title = ?", (TEXT, f"断点续传资料{SUFFIX}"))
            conn.commit()
        page.click("#progress-resume")
        wait_review(page)
        check("继续处理后可回到审阅页", page.evaluate("() => __ultimind.review && __ultimind.review.title") == f"断点续传资料{SUFFIX}", str(page.evaluate("() => __ultimind.review && __ultimind.review.title")))
        confirm_review(page)
        resumed_map = next((m for m in api("GET", "/api/tree")["maps"] if m["title"] == resume_title), None)
        check("断点续传的导入确认后入库到原目标脑图", bool(resumed_map) and resumed_map["node_count"] >= 10, str(resumed_map and resumed_map["node_count"]))
        # 清掉这张测试图，避免干扰后续文档库断言
        if resumed_map:
            api("DELETE", f"/api/maps/{resumed_map['id']}?confirm=true")
        page.reload(wait_until="domcontentloaded")
        page.wait_for_function("() => !!__ultimind.currentMapId && !!__ultimind.cy", timeout=10000)
        page.wait_for_timeout(400)

        # ---------- 1. 新建文件夹「物理」+ 重命名 + 折叠 ----------
        page.click("#btn-new-folder")
        page.wait_for_selector("#dialog-modal:not(.hidden)")
        fill_dialog(page, "name", f"物理{SUFFIX}")
        page.click("#dialog-confirm")
        page.wait_for_function("() => __ultimind.tree.folders.some(f => f.name.startsWith('物理'))", timeout=5000)
        fid = page.evaluate("() => __ultimind.tree.folders.find(f => f.name.startsWith('物理')).id")
        check("新建文件夹（物理）", True)

        page.hover(f'.tree-folder[data-folder-id="{fid}"] > .tree-folder-row')
        page.click(f'[data-rename-folder="{fid}"]')
        page.wait_for_selector("#dialog-modal:not(.hidden)")
        fill_dialog(page, "name", f"物理{SUFFIX}·力学")
        page.click("#dialog-confirm")
        page.wait_for_function(f"() => __ultimind.tree.folders.find(f => f.id === {fid}).name.includes('力学')", timeout=5000)
        check("重命名文件夹", f"物理{SUFFIX}·力学" in page.inner_text("#tree-root"))

        # 折叠
        page.click(f'[data-toggle-folder="{fid}"]')
        page.wait_for_timeout(150)
        check("折叠文件夹", page.evaluate(f"() => __ultimind.collapse.has({fid})"))
        page.click(f'[data-toggle-folder="{fid}"]')

        # ---------- 2. 导入弹窗：新建脑图 + 指定文件夹 ----------
        # 先建一张空脑图，从空态点“导入资料到这张图”？直接切到已有图导入到新图更贴近主流程
        page.click("#btn-import")
        page.wait_for_selector("#import-modal:not(.hidden)")
        check("导入弹窗默认选中现有脑图", page.is_checked("#import-dest-existing") and page.is_disabled("#import-new-map-title"))
        page.check("#import-dest-new")
        check("切到新建脑图后标题可填、现有下拉禁用", (not page.is_disabled("#import-new-map-title")) and page.is_disabled("#import-map-select"))
        new_title = f"化学 · 电解质{SUFFIX}"
        page.fill("#import-new-map-title", new_title)
        page.select_option("#import-folder-select", str(fid))
        page.fill("#import-name", f"电解质笔记{SUFFIX}")
        page.fill("#import-text", TEXT)
        page.click("#import-submit")
        confirm_import_type(page)
        wait_review(page)
        check("导入到新建脑图：审阅页出现", page.evaluate("() => __ultimind.review && __ultimind.review.mapTitle") == new_title, str(page.evaluate("() => __ultimind.review && __ultimind.review.mapTitle")))
        page.screenshot(path=f"{OUT}/E2_review_newmap.png")
        confirm_review(page)
        info = api("GET", "/api/tree")
        new_map = next((m for m in info["maps"] if m["title"] == new_title), None)
        check("新建脑图已落到指定文件夹", bool(new_map) and new_map["folder_id"] == fid, str(new_map))
        check("入库后切到新脑图", page.evaluate("() => __ultimind.currentMapId") == (new_map or {}).get("id"))
        n_nodes = page.evaluate("() => __ultimind.graph.nodes.length")
        check("新脑图有概念", n_nodes >= 10, f"nodes={n_nodes}")

        # ---------- 3. 同一张图再导入一份资料（现有脑图目标，概念复用） ----------
        page.click("#btn-import")
        page.wait_for_selector("#import-modal:not(.hidden)")
        check("已有脑图时默认导入当前脑图", page.is_checked("#import-dest-existing") and page.input_value("#import-map-select") == str(new_map["id"]))
        page.fill("#import-name", f"电解质练习{SUFFIX}")
        page.fill("#import-text", TEXT + " 补充：电解质溶液的导电能力与离子浓度和电荷数有关。")
        page.click("#import-submit")
        confirm_import_type(page)
        wait_review(page)
        confirm_review(page)
        page.wait_for_timeout(500)
        url = f"/api/maps/{new_map['id']}"
        g2 = api("GET", f"/api/maps/{new_map['id']}/graph")
        check("同图再导入概念被复用（节点数不翻倍）", len(g2["nodes"]) == n_nodes, f"{len(g2['nodes'])} vs {n_nodes}")
        mi = api("GET", url)
        check("脑图简介列出 2 份资料贡献", len(mi["documents"]) == 2, str([d["title"] for d in mi["documents"]]))
        page.screenshot(path=f"{OUT}/E2_graph_after_reimport.png")

        # ---------- 4. 文档库 ----------
        page.click("#btn-doclib")
        page.wait_for_selector("#doclib-modal:not(.hidden)")
        page.wait_for_timeout(400)
        items = page.locator("#doclib-list .doclib-item").count()
        check("文档库列出全部资料", items >= 3, f"items={items}")
        # tab 过滤
        page.click('[data-doc-filter="in"]')
        page.wait_for_timeout(150)
        in_items = page.locator("#doclib-list .doclib-item").count()
        check("已入库 tab 有内容", in_items >= 1, f"in={in_items}")
        page.click('[data-doc-filter="pending"]')
        page.wait_for_timeout(150)
        pending_items = page.locator("#doclib-list .doclib-item").count()
        check("tab 过滤生效（待审阅/未入库 ≤ 全部）", pending_items <= items and page.locator('[data-doc-filter="pending"].active').count() == 1, f"pending={pending_items}, all={items}")
        page.click('[data-doc-filter="all"]')
        # 选中文档
        doc_item = page.locator("#doclib-list .doclib-item", has_text=f"电解质笔记{SUFFIX}").first
        doc_item.click()
        page.wait_for_selector("#doclib-detail .doclib-detail-title", timeout=5000)
        detail_txt = page.inner_text("#doclib-detail")
        check("文档详情显示入库脑图", new_title in detail_txt, detail_txt.replace("\n", " ")[:160])
        page.screenshot(path=f"{OUT}/E2_doclib_detail.png")

        # 从文档详情跳到脑图
        page.click('#doclib-detail [data-goto-map]')
        page.wait_for_function("() => document.querySelector('#doclib-modal').classList.contains('hidden')", timeout=5000)
        page.wait_for_timeout(500)
        check("文档详情可直接跳到对应脑图", page.evaluate("() => __ultimind.currentMapId") == new_map["id"])

        # 从文档详情再导入到另一张新脑图
        page.click("#btn-doclib")
        page.wait_for_selector("#doclib-modal:not(.hidden)")
        page.wait_for_timeout(300)
        page.locator("#doclib-list .doclib-item", has_text=f"电解质笔记{SUFFIX}").first.click()
        page.wait_for_selector("#doclib-detail .doclib-detail-title", timeout=5000)
        page.wait_for_timeout(200)
        page.wait_for_selector("#doc-import-title", timeout=3000)
        second_title = f"化学 · 电解质（二轮）{SUFFIX}"
        page.fill("#doc-import-title", second_title)
        page.select_option("#doc-import-map", "")
        page.click("#doc-import-submit")
        page.wait_for_selector("#progress-confirm-type:not(.hidden)", timeout=10000)
        page.wait_for_timeout(150)
        page.click("#progress-confirm-type")
        wait_review(page)
        check("同一文档再导入另一张脑图（审阅目标正确）", page.evaluate("() => __ultimind.review && __ultimind.review.mapTitle") == second_title)
        confirm_review(page)
        doc_obj = next(d for d in api("GET", "/api/documents")["documents"] if d["title"] == f"电解质笔记{SUFFIX}")
        doc_detail = api("GET", f"/api/documents/{doc_obj['id']}")
        linked_titles = sorted(m["title"] for m in doc_detail["maps"])
        check("文档关联到两张脑图", linked_titles == sorted([new_title, second_title]), str(linked_titles))

        # ---------- 5. 简介页：编辑标题/简介、移除贡献预览、撤销 ----------
        api("PATCH", f"/api/maps/{new_map['id']}", {"title": new_title})
        tree = api("GET", "/api/tree")
        target = next(m for m in tree["maps"] if m["title"] == new_title)
        page.evaluate("(id) => { const el = document.querySelector('#tree-root [data-open-map=\"' + id + '\"]'); el && el.click(); }", target["id"])
        page.wait_for_function("(id) => __ultimind.currentMapId === id", arg=target["id"], timeout=5000)
        page.wait_for_timeout(600)
        page.click("#btn-overview")
        page.wait_for_selector("#overview-view:not(.hidden)", timeout=5000)
        page.wait_for_timeout(300)
        ov_txt = page.inner_text("#overview-view")
        check("简介页展示资料贡献与导入记录", ("电解质笔记" in ov_txt) and ("电解质练习" in ov_txt) and ("导入记录" in ov_txt), ov_txt.replace("\n", " ")[:120])
        check("简介页统计概念/关系/分组", page.inner_text("#overview-stats").replace("\n", " ").strip() != "")
        page.screenshot(path=f"{OUT}/E2_overview.png")

        page.click("#overview-edit")
        page.wait_for_selector("#dialog-modal:not(.hidden)")
        fill_dialog(page, "title", new_title)
        page.fill('#dialog-fields [data-dialog-field="description"]', "这一页整理了电解质与离子反应的核心概念。")
        page.click("#dialog-confirm")
        page.wait_for_function("() => document.querySelector('#dialog-modal').classList.contains('hidden')", timeout=5000)
        try:
            page.wait_for_function("() => document.querySelector('#overview-desc').textContent.includes('电解质与离子反应')", timeout=6000)
        except Exception:
            pass
        check("简介页可编辑名称与简介", "电解质与离子反应" in page.inner_text("#overview-desc"), page.inner_text("#overview-desc"))

        # 移除贡献预览（选第二份资料）
        docs_in_ov = page.locator("#overview-docs .ov-item")
        n_ov_docs = docs_in_ov.count()
        # 找到「电解质练习」那条移除按钮
        item = page.locator("#overview-docs .ov-item", has_text=f"电解质练习{SUFFIX}").first
        item.locator("[data-remove-doc]").click()
        page.wait_for_selector("#dialog-modal:not(.hidden)", timeout=5000)
        dlg_txt = page.inner_text("#dialog-modal")
        check("移除贡献前显示预览（将删除/将保留与说明）", ("将删除" in dlg_txt or "将保留" in dlg_txt) and ("保留" in dlg_txt or "原因" in dlg_txt or "资料" in dlg_txt), dlg_txt.replace("\n", " ")[:200])
        page.screenshot(path=f"{OUT}/E2_remove_preview.png")
        page.click("#dialog-confirm")
        page.wait_for_function("() => document.querySelector('#dialog-modal').classList.contains('hidden')", timeout=5000)
        page.wait_for_timeout(900)
        check("移除贡献后简介剩余 1 份资料", page.locator("#overview-docs .ov-item").count() == n_ov_docs - 1, f"{page.locator('#overview-docs .ov-item').count()}")
        # 撤销（Ctrl+Z）恢复
        page.keyboard.press("Control+z")
        page.wait_for_timeout(1200)
        check("移除贡献可 Ctrl+Z 撤销恢复", page.locator("#overview-docs .ov-item").count() == n_ov_docs, f"{page.locator('#overview-docs .ov-item').count()}")
        page.keyboard.press("Control+y")
        page.wait_for_timeout(1000)
        page.keyboard.press("Control+z")
        page.wait_for_timeout(1000)
        page.click("#overview-back")
        page.wait_for_selector("#overview-view.hidden", state="attached", timeout=3000)

        # ---------- 6. 删除脑图（有内容）：确认、切图、提示条撤销恢复 ----------
        page.click("#btn-overview")
        page.wait_for_selector("#overview-view:not(.hidden)", timeout=5000)
        page.click("#overview-delete")
        page.wait_for_selector("#dialog-modal:not(.hidden)", timeout=5000)
        dlg = page.inner_text("#dialog-modal")
        check("删除有内容的脑图需确认并说明影响", ("概念" in dlg) and ("资料" in dlg), dlg.replace("\n", " ")[:160])
        page.click("#dialog-confirm")
        page.wait_for_function("() => document.querySelector('#dialog-modal').classList.contains('hidden')", timeout=5000)
        page.wait_for_timeout(1200)
        tree_after = api("GET", "/api/tree")
        check("脑图已从树中移除", all(m["title"] != new_title for m in tree_after["maps"]))
        toast_html = page.inner_text("#toast")
        has_action = page.locator("#toast .toast-action").count() > 0
        check("删除后提示条提供撤销恢复", has_action and "撤销恢复" in toast_html, toast_html)
        if has_action:
            page.click("#toast .toast-action")
            restored = None
            for _ in range(25):
                page.wait_for_timeout(300)
                tree_restored = api("GET", "/api/tree")
                restored = next((m for m in tree_restored["maps"] if m["title"] == new_title), None)
                if restored:
                    break
            check("撤销恢复脑图", bool(restored))
            if restored:
                try:
                    page.wait_for_function("(id) => __ultimind.currentMapId === id", arg=restored["id"], timeout=5000)
                except Exception:
                    pass
                check("恢复后自动打开该脑图", page.evaluate("() => __ultimind.currentMapId") == restored["id"])

        # ---------- 7. 删除空脑图 ----------
        empty_title = f"临时空图{SUFFIX}"
        created = api("POST", "/api/maps", {"title": empty_title})
        page.reload(wait_until="domcontentloaded")
        page.wait_for_function("() => !!__ultimind.cy", timeout=10000)
        page.wait_for_timeout(400)
        page.hover(f'.tree-map[data-map-id="{created["id"]}"] > .tree-map-row')
        page.click(f'[data-map-delete="{created["id"]}"]')
        page.wait_for_selector("#dialog-modal:not(.hidden)", timeout=5000)
        check("删除空脑图也先确认", "删除脑图" in page.inner_text("#dialog-modal"))
        page.click("#dialog-confirm")
        page.wait_for_timeout(1000)
        check("空脑图删除成功", all(m["id"] != created["id"] for m in api("GET", "/api/tree")["maps"]))

        # 清理步骤里新建的第二张图，避免后续脚本干扰（软删）
        second = next((m for m in api("GET", "/api/tree")["maps"] if m["title"] == second_title), None)
        if second:
            api("DELETE", f"/api/maps/{second['id']}?confirm=true")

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
