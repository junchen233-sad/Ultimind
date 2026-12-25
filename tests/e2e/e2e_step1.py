"""阶段 2 前半段 e2e：文件夹/多脑图树、示例导入、进度弹窗、审阅、入库、画布渲染。"""
import os
import sys
import traceback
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


def fill_field(page, key, value):
    page.fill(f'#dialog-fields [data-dialog-field="{key}"]', value)


def main():
    with sync_playwright() as p:
        browser = p.chromium.launch()
        context = browser.new_context(viewport={"width": 1440, "height": 900}, device_scale_factor=1)
        page = context.new_page()
        errors = []
        page.on("console", lambda m: errors.append(f"console.{m.type}: {m.text}") if (m.type == "error" and "Failed to load resource" not in m.text) else None)
        page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))

        page.goto(BASE, wait_until="domcontentloaded")
        page.wait_for_selector("#empty-state:not(.hidden)", timeout=8000)
        check("空库显示空态", "把一份资料" in page.inner_text("#empty-state"))

        # 新建文件夹 数学
        page.click("#btn-new-folder")
        page.wait_for_selector("#dialog-modal:not(.hidden)")
        fill_field(page, "name", "数学")
        page.click("#dialog-confirm")
        page.wait_for_selector("#tree-root [data-folder-id]", timeout=5000)
        check("新建文件夹出现在树里", "数学" in page.inner_text("#tree-root"))

        # 新建子文件夹 函数（行内操作按钮需悬停显示）
        page.hover("#tree-root .tree-folder-row")
        page.click("#tree-root [data-new-folder]")
        page.wait_for_selector("#dialog-modal:not(.hidden)")
        fill_field(page, "name", "函数")
        page.click("#dialog-confirm")
        page.wait_for_function("() => document.querySelectorAll('#tree-root [data-folder-id]').length === 2", timeout=5000)
        check("新建子文件夹嵌套", page.evaluate("() => __ultimind.tree.folders.some(f => f.name === '函数' && f.parent_id !== null)"))

        # 新建脑图（放进文件夹 数学）
        page.click("#btn-new-map")
        page.wait_for_selector("#dialog-modal:not(.hidden)")
        fill_field(page, "title", "化学 · 必修一")
        fid = page.evaluate("() => __ultimind.tree.folders.find(f => f.name === '数学').id")
        page.select_option('#dialog-fields [data-dialog-field="folder"]', str(fid))
        page.click("#dialog-confirm")
        page.wait_for_selector("#empty-state:not(.hidden)", timeout=5000)
        page.wait_for_function("() => document.querySelector('#empty-title') && document.querySelector('#empty-title').textContent.includes('化学')", timeout=5000)
        check("新建脑图并自动打开（空脑图态）", page.evaluate("() => !!__ultimind.currentMapId") and "化学 · 必修一" in page.inner_text("#empty-title"))
        check("新脑图挂到文件夹下", page.evaluate("() => __ultimind.tree.maps[0].folder_id !== null"))

        # 示例导入（抽取很快时进度弹窗会自动切到审阅页，所以直接等审阅页）
        page.click("#empty-sample")
        page.wait_for_selector("#review-view:not(.hidden)", timeout=15000)
        page.wait_for_timeout(200)
        check("示例导入后自动进入审阅页", page.evaluate("() => !!__ultimind.review"))
        n_concepts = page.locator("#review-concepts .review-item").count()
        check("审阅页列出概念", n_concepts >= 10, f"concepts={n_concepts}")
        toast_txt = page.inner_text("#toast")
        print("toast after review:", toast_txt, flush=True)

        # 取消勾选最后一个概念再看汇总变化
        before_sum = page.inner_text("#review-selection")
        last_cb = page.locator('#review-concepts input[type="checkbox"]').last
        last_cb.click()
        page.wait_for_timeout(150)
        after_sum = page.inner_text("#review-selection")
        check("审阅取消勾选会更新汇总", before_sum != after_sum, f"{before_sum} -> {after_sum}")
        page.locator('#review-concepts input[type="checkbox"]').last.click()
        page.wait_for_timeout(150)

        page.screenshot(path=f"{OUT}/E1_review.png")

        # 确认入库
        page.click("#review-confirm")
        page.wait_for_selector("#review-view.hidden", state="attached", timeout=10000)
        page.wait_for_function("() => __ultimind.graph.nodes.length > 0 && __ultimind.cy", timeout=10000)
        page.wait_for_timeout(600)
        counts = page.evaluate("() => ({nodes: __ultimind.graph.nodes.length, edges: __ultimind.graph.edges.length, groups: __ultimind.graph.groups.length, cyNodes: __ultimind.cy.nodes('[kind=\\\"concept\\\"]').length, cyClusters: __ultimind.cy.nodes('[kind=\\\"cluster\\\"]').length, portals: __ultimind.cy.nodes('[kind=\\\"portal\\\"]').length})")
        print("graph counts:", counts, flush=True)
        check("入库后画布渲染概念节点", counts["cyNodes"] == counts["nodes"] and counts["nodes"] >= 10, str(counts))
        check("入库后关系已渲染", counts["edges"] > 0)
        check("入库后生成分组", counts["groups"] > 0 or counts["cyClusters"] > 0)
        check("图例与画布工具显示", page.is_visible("#graph-bar") and page.is_visible("#canvas-tools"))
        page.screenshot(path=f"{OUT}/E1_graph.png")

        # 树里脑图节点数量更新
        tree_txt = page.inner_text("#tree-root")
        check("树里脑图显示概念数", "概念" in tree_txt, tree_txt.replace("\n", " | ")[:120])

        # 文档库按钮计数
        check("文档库计数=1", page.inner_text("#doclib-count").strip() == "1", page.inner_text("#doclib-count"))

        check("无控制台错误", len(errors) == 0, " || ".join(errors[:6]))
        if errors:
            for e in errors[:12]:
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
        try:
            failed = [n for n, ok in RESULTS if not ok]
            print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} passed (aborted)", flush=True)
        except Exception:
            pass
        sys.exit(2)
