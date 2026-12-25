"""阶段 5 e2e：思维链 / 因果推导流式输出，以及整图重新生成（审阅 → 整图替换 → 撤销）。

依赖前四段留下的库（8766 隔离测试服务，mock 模式）：
  - 打开脑图 3「化学 · 电解质3410」（2 份来源资料）验证流式与重新生成。
"""
import json
import os
import sys
import traceback
from playwright.sync_api import sync_playwright

BASE = os.environ.get("ULTIMIND_E2E_BASE", "http://127.0.0.1:8766")
OUT = os.environ.get("ULTIMIND_E2E_OUT", os.path.join(os.path.dirname(os.path.abspath(__file__)), "shots"))
os.makedirs(OUT, exist_ok=True)
RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (f" :: {detail}" if detail else ""), flush=True)
    return bool(cond)


def main():
    with sync_playwright() as p:
        browser = p.chromium.launch()
        context = browser.new_context(viewport={"width": 1440, "height": 900}, device_scale_factor=1)
        page = context.new_page()
        errors = []
        page.on("console", lambda m: errors.append(f"console.{m.type}: {m.text}") if (m.type == "error" and "Failed to load resource" not in m.text) else None)
        page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))

        page.goto(BASE, wait_until="domcontentloaded")
        page.wait_for_selector("#tree-root [data-open-map]", timeout=8000)

        # ---------- 打开脑图 3（两份来源资料） ----------
        page.click('#tree-root [data-open-map="3"]')
        page.wait_for_function("() => __ultimind.currentMapId === 3 && __ultimind.cy && __ultimind.graph.nodes.length > 0", timeout=10000)
        page.wait_for_timeout(500)
        old_ids = page.evaluate("() => __ultimind.graph.nodes.map(n => n.id).sort((a, b) => a - b)")
        old_nodes, old_edges = len(old_ids), page.evaluate("() => __ultimind.graph.edges.length")
        check("打开脑图 3 并拿到旧图", old_nodes >= 10 and old_edges >= 10, f"nodes={old_nodes} edges={old_edges}")

        # ---------- 需求 A：点选关系不自动生成，显式点按钮才流式生成 ----------
        causal_rid = page.evaluate("() => { const e = __ultimind.graph.edges.find(x => x.type === 'causal'); return e ? e.id : null; }")
        check("脑图 3 存在因果边", causal_rid is not None, str(causal_rid))
        chain_reqs, causal_reqs = [], []
        page.on("request", lambda r: chain_reqs.append(r.url) if "/thought-chain" in r.url else None)
        page.on("request", lambda r: causal_reqs.append(r.url) if "/causal-analysis" in r.url else None)
        page.evaluate("(rid) => { const el = __ultimind.cy.$id('r' + rid); if (el.length) el.emit('tap'); }", causal_rid)
        page.wait_for_selector("#chain-section, #causal-section", timeout=5000)
        page.wait_for_timeout(1300)
        idle_ok = (
            page.locator("#chain-section .cached-note").count() == 0
            and page.locator("#causal-section .cached-note").count() == 0
            and page.locator("#chain-section .streaming-note, #chain-section .stream-caret").count() == 0
            and "不会自动" in page.inner_text("#chain-section")
            and len(chain_reqs) == 0 and len(causal_reqs) == 0
        )
        check("点选关系只显示关系详情，不自动请求思维链/因果推导", idle_ok, f"chain_reqs={len(chain_reqs)} causal_reqs={len(causal_reqs)}")

        # 显式点「生成思维链」→ 流式
        page.click('#detail-content [data-action="show-chain"]')
        saw_streaming = False
        try:
            page.wait_for_selector("#chain-section .stream-caret, #chain-section .streaming-note", timeout=4000)
            saw_streaming = True
        except Exception:
            saw_streaming = False
        check("点生成后思维链流式过程中出现生成中状态（光标/提示）", saw_streaming)
        partial_text = page.inner_text("#chain-section") if page.locator("#chain-section").count() else ""
        print("streaming partial:", partial_text.replace("\n", " | ")[:120], flush=True)
        page.screenshot(path=f"{OUT}/E5_streaming.png")

        # 完成后：结构化渲染 + 「新生成」标记
        page.wait_for_selector("#chain-section .cached-note", timeout=10000)
        chain_text = page.inner_text("#chain-section")
        check("思维链流式完成后渲染结构化内容", page.locator("#chain-section .chain-gist").count() == 1 and page.locator("#chain-section .chain-steps li").count() >= 3, chain_text.replace("\n", " | ")[:90])
        check("思维链完成后标记为新生成", "新生成" in chain_text and page.locator("#chain-section .stream-caret").count() == 0)
        check("点生成思维链才发出请求", len(chain_reqs) >= 1, str(len(chain_reqs)))

        # 显式点「生成因果推导」→ 流式 + 高亮
        page.click('#detail-content [data-action="show-causal"]')
        page.wait_for_selector("#causal-section .cached-note", timeout=10000)
        causal_text = page.inner_text("#causal-section")
        check("因果推导流式完成后渲染结论与步骤", page.locator("#causal-section .causal-conclusion").count() == 1 and page.locator("#causal-section .causal-steps li").count() >= 2, causal_text.replace("\n", " | ")[:90])
        check("因果推导完成后标记为新生成", "新生成" in causal_text)
        hl = page.evaluate("() => ({ ancestors: __ultimind.cy.nodes('.causal-ancestor').length, edges: __ultimind.cy.edges('.causal-edge').length })")
        check("因果高亮在流式开始后已应用", hl["ancestors"] >= 2 and hl["edges"] >= 1, str(hl))

        # 再次点选同一关系：已缓存的思维链与因果推导自动显示（不再要求先点「查看已缓存」）
        page.evaluate("(rid) => { const el = __ultimind.cy.$id('r' + rid); if (el.length) el.emit('tap'); }", causal_rid)
        page.wait_for_selector("#chain-section .cached-note", timeout=5000)
        page.wait_for_selector("#causal-section .cached-note", timeout=5000)
        page.wait_for_timeout(250)
        check("再次点选关系自动显示已缓存思维链", "已缓存" in page.inner_text("#chain-section"))
        check("再次点选因果关系自动显示已缓存因果推导", "已缓存" in page.inner_text("#causal-section"))
        check("有缓存时不再显示「查看已缓存／生成思维链」按钮", page.locator('#detail-content [data-action="show-chain"]').count() == 0
              and page.locator('#detail-content [data-action="show-causal"]').count() == 0)

        # 点「重新生成」：强制流式重来，完成后仍是新生成
        page.click('#detail-content [data-action="regen-chain"]')
        page.wait_for_function("() => { const el = document.querySelector('#chain-section .cached-note'); return el && el.textContent.includes('新生成'); }", timeout=10000)
        check("点重新生成后思维链重新流式生成", "新生成" in page.inner_text("#chain-section"))

        # 切到概念节点再切回：旧流已结束，不应报错
        other_nid = page.evaluate("() => __ultimind.graph.nodes[0].id")
        page.evaluate("(nid) => { const el = __ultimind.cy.$id('n' + nid); if (el.length) el.emit('tap'); }", other_nid)
        page.wait_for_selector("#detail-content .detail-title", timeout=5000)

        # ---------- 整图重新生成 ----------
        page.click("#btn-overview")
        page.wait_for_selector("#overview-view:not(.hidden)", timeout=5000)
        check("简介页有「重新生成」按钮", page.is_visible("#overview-regenerate"))
        page.click("#overview-regenerate")
        page.wait_for_selector("#dialog-modal:not(.hidden)", timeout=5000)
        dlg = page.inner_text("#dialog-body")
        check("重新生成确认弹窗说明来源份数与整图替换", "2" in dlg and "整图替换" in dlg and "Ctrl+Z" in dlg, dlg.replace("\n", " ")[:140])
        page.screenshot(path=f"{OUT}/E5_regen_dialog.png")
        page.click("#dialog-confirm")

        # mock 很快：进度弹窗可能一闪而过，直接等审阅页
        page.wait_for_selector("#review-view:not(.hidden)", timeout=20000)
        page.wait_for_timeout(250)
        check("重新生成完成后进入审阅页", page.evaluate("() => __ultimind.review && __ultimind.review.kind === 'regenerate'"))
        check("审阅页标识为重新生成", "审阅重新生成结果" in page.inner_text("#review-kicker") and "重新生成" in page.inner_text("#review-title"), page.inner_text("#review-kicker") + " / " + page.inner_text("#review-title"))
        meta = page.inner_text("#review-meta")
        check("审阅页显示来源为 2 份来源资料", "2 份来源资料" in meta, meta[:120])
        check("审阅页按钮改为替换文案", page.inner_text("#review-confirm").strip() == "确认替换当前脑图" and page.inner_text("#review-discard").strip() == "放弃本次重新生成")
        check("审阅页汇总提示将替换当前脑图", "替换当前脑图" in page.inner_text("#review-selection"), page.inner_text("#review-selection"))
        n_review_concepts = page.locator("#review-concepts .review-item").count()
        check("重新生成提案列出概念", n_review_concepts >= 10, f"concepts={n_review_concepts}")
        page.screenshot(path=f"{OUT}/E5_regen_review.png")

        # 取消勾选第一个概念 → 其关系被连带取消，汇总变化；勾回概念 → 关系自动恢复
        before_sum = page.inner_text("#review-selection")
        page.locator('#review-concepts input[type="checkbox"]').first.click()
        page.wait_for_timeout(150)
        after_sum = page.inner_text("#review-selection")
        check("审阅取消勾选会更新替换汇总", before_sum != after_sum, f"{before_sum} -> {after_sum}")
        page.locator('#review-concepts input[type="checkbox"]').first.click()
        page.wait_for_timeout(200)
        restored_sum = page.inner_text("#review-selection")
        check("勾回概念后汇总回到完整提案（关系自动恢复）", restored_sum == before_sum, f"{after_sum} -> {restored_sum}")
        rel_checked_after = page.locator('#review-relations input[type="checkbox"]:not([disabled])').evaluate_all(
            "els => els.length > 0 && els.every((e) => e.checked)")
        check("勾回概念自动恢复被连带取消的关系", rel_checked_after)

        # 手动取消的关系不会被自动恢复：手动取消一条与第一个概念无关的关系 → 取消再勾回第一个概念 → 它仍保持未勾选
        unrelated_idx = page.evaluate("""() => {
          const r = __ultimind.review; const c0 = r.concepts[0];
          const k = (s) => String(s || '').replace(/\\s+/g, '').toLowerCase();
          return r.relations.findIndex((x) => k(x.source) !== k(c0.name) && k(x.target) !== k(c0.name));
        }""")
        page.locator('#review-relations input[type="checkbox"]').nth(unrelated_idx).click()
        page.wait_for_timeout(150)
        page.locator('#review-concepts input[type="checkbox"]').first.click()
        page.wait_for_timeout(150)
        page.locator('#review-concepts input[type="checkbox"]').first.click()
        page.wait_for_timeout(200)
        check("手动取消的关系在勾回概念后仍保持未勾选", not page.locator('#review-relations input[type="checkbox"]').nth(unrelated_idx).is_checked())
        page.locator('#review-relations input[type="checkbox"]').nth(unrelated_idx).click()
        page.wait_for_timeout(200)
        check("全部恢复后汇总回到完整提案", page.inner_text("#review-selection") == before_sum, page.inner_text("#review-selection"))

        # 确认替换
        page.click("#review-confirm")
        page.wait_for_selector("#review-view.hidden", state="attached", timeout=15000)
        page.wait_for_function("() => __ultimind.graph.nodes.length > 0 && __ultimind.cy", timeout=10000)
        page.wait_for_timeout(600)
        new_ids = page.evaluate("() => __ultimind.graph.nodes.map(n => n.id).sort((a, b) => a - b)")
        new_nodes = page.evaluate("() => __ultimind.graph.nodes.filter(n => !n.auto_created).length")
        new_edges = page.evaluate("() => __ultimind.graph.edges.length")
        toast_txt = page.inner_text("#toast")
        check("确认后整图替换为新提案", new_nodes == n_review_concepts and new_edges >= 10 and not (set(new_ids) & set(old_ids)), f"old={old_nodes}/{old_edges} new={new_nodes}/{new_edges}")
        check("替换提示条包含撤销说明", "已用新结果替换" in toast_txt and "Ctrl+Z" in toast_txt, toast_txt[:120])
        page.screenshot(path=f"{OUT}/E5_after_regen.png")

        # 简介页导入记录里出现重新生成任务（已入库）
        page.click("#btn-overview")
        page.wait_for_selector("#overview-view:not(.hidden)", timeout=5000)
        page.wait_for_timeout(300)
        ov_imports = page.inner_text("#overview-imports")
        check("简介页导入记录包含「重新生成整张脑图」", "重新生成整张脑图" in ov_imports and "已入库" in ov_imports, ov_imports.replace("\n", " | ")[:140])
        page.screenshot(path=f"{OUT}/E5_overview.png")
        page.click("#overview-back")
        page.wait_for_timeout(200)

        # Ctrl+Z 撤销：恢复旧图（旧 id 回来）
        page.keyboard.press("Control+z")
        page.wait_for_function("(old) => { const ids = __ultimind.graph.nodes.map(n => n.id).sort((a, b) => a - b); return JSON.stringify(ids) === JSON.stringify(old); }", arg=old_ids, timeout=10000)
        restored_edges = page.evaluate("() => __ultimind.graph.edges.length")
        check("Ctrl+Z 撤销后旧图完整恢复", restored_edges == old_edges, f"nodes={len(old_ids)} edges={restored_edges}")
        toast_txt = page.inner_text("#toast")
        check("撤销提示条说明撤销的是重新生成", "重新生成" in toast_txt, toast_txt[:120])

        # Ctrl+Y 重做：回到新图
        page.keyboard.press("Control+y")
        page.wait_for_function("(nw) => { const ids = __ultimind.graph.nodes.map(n => n.id).sort((a, b) => a - b); return JSON.stringify(ids) === JSON.stringify(nw); }", arg=new_ids, timeout=10000)
        check("Ctrl+Y 重做回到新图", page.evaluate("() => __ultimind.graph.nodes.filter(n => !n.auto_created).length") == new_nodes)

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
