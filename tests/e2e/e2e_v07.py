"""v0.7 e2e：小概念渲染/悬停/详情、AI 助手面板（提问·改图·撤销·预览·思考档位·新对话）、导入弹窗思考档位。"""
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
    req = urllib.request.Request(BASE + path, data=data, method=method, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        raw = resp.read().decode("utf-8")
        return json.loads(raw) if raw else {}


def seed():
    m = api("POST", "/api/maps", {"title": "v0.7 小概念与 AI 编辑"})
    mid = m["id"]
    g1 = api("POST", f"/api/maps/{mid}/groups", {"name": "基础"})
    g2 = api("POST", f"/api/maps/{mid}/groups", {"name": "记忆"})
    a = api("POST", f"/api/maps/{mid}/concepts", {"name": "工作记忆", "definition": "有限容量、短暂保持", "group_id": g1["id"]})
    b = api("POST", f"/api/maps/{mid}/concepts", {"name": "认知负荷", "definition": "工作记忆承受的负荷，例如 $f(x)$ 的计算负荷", "group_id": g1["id"]})
    c = api("POST", f"/api/maps/{mid}/concepts", {"name": "组块化", "definition": "把零散信息合并为组块", "group_id": g2["id"]})
    d = api("POST", f"/api/maps/{mid}/concepts", {"name": "长时记忆", "definition": "长期存储", "group_id": g2["id"]})
    e = api("POST", f"/api/maps/{mid}/concepts", {"name": "提取练习", "definition": "主动回忆", "group_id": g2["id"]})
    api("POST", f"/api/maps/{mid}/relations", {"source_id": c["id"], "target_id": a["id"], "type": "part_of"})
    api("POST", f"/api/maps/{mid}/relations", {"source_id": d["id"], "target_id": a["id"], "type": "part_of"})
    api("POST", f"/api/maps/{mid}/relations", {"source_id": e["id"], "target_id": b["id"], "type": "causal"})
    return {"mid": mid, "a": a, "b": b, "c": c, "d": d, "e": e}


def wait_until(page, expr, timeout=12.0, interval=0.15):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            last = page.evaluate(expr)
            if last:
                return last
        except Exception as exc:  # noqa: BLE001
            last = str(exc)
        time.sleep(interval)
    return last


def main():
    with sync_playwright() as p:
        browser = p.chromium.launch()
        context = browser.new_context(viewport={"width": 1500, "height": 940}, device_scale_factor=1)
        page = context.new_page()
        errors = []
        page.on("console", lambda m: errors.append(f"console.{m.type}: {m.text}") if (m.type == "error" and "Failed to load resource" not in m.text) else None)
        page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))

        seeded = seed()
        mid = seeded["mid"]

        page.goto(BASE, wait_until="domcontentloaded")
        page.wait_for_selector("#tree-root [data-open-map]", timeout=8000)
        page.click(f'#tree-root [data-open-map="{mid}"]')
        page.wait_for_function("() => __ultimind.cy && __ultimind.cy.nodes('[kind=\"concept\"]').length >= 6", timeout=10000)
        time.sleep(0.4)

        # ---------- 小概念渲染 ----------
        info = page.evaluate("""() => {
            const g = __ultimind.graph;
            const smalls = g.nodes.filter(n => (n.display || 'normal') === 'small');
            const autos = g.nodes.filter(n => n.auto_created);
            const cySmalls = __ultimind.cy.nodes('node.small');
            return {
                nodes: g.nodes.length, smalls: smalls.length, autos: autos.length,
                cySmalls: cySmalls.length, smallName: smalls[0] ? smalls[0].name : '',
                smallId: smalls[0] ? smalls[0].id : null,
                hasLabel: cySmalls.length ? (cySmalls[0].data('label') || '') : '',
                labelOpacity: cySmalls.length ? cySmalls[0].style('text-opacity') : null,
                w: cySmalls.length ? cySmalls[0].width() : null,
            };
        }""")
        check("图里出现 1 个小概念节点", info["smalls"] == 1 and info["cySmalls"] == 1, json.dumps(info, ensure_ascii=False))
        check("另有 1 个自动出现节点（同名同 ID 的正常节点）", info["autos"] == 2 and info["nodes"] == 7, json.dumps(info, ensure_ascii=False))
        check("小概念默认不显示名称（小圆点 14px）", abs((info["w"] or 0) - 14) < 0.6 and str(info["labelOpacity"]) in ("0", "0.0"), json.dumps(info, ensure_ascii=False))

        # 悬停只略微放大并显示提示，不展开名称（不挡视野）
        hover = page.evaluate("""(sid) => {
            const cy = __ultimind.cy;
            const el = cy.$id('n' + sid);
            el.emit('mouseover');
            const tip = document.querySelector('#cy-tip');
            return { cls: el.classes().join(' '), opacity: el.style('text-opacity'), w: el.width(), h: el.height(), tip: tip && !tip.classList.contains('hidden') ? tip.innerText : '' };
        }""", info["smallId"])
        check("小概念悬停只略微放大、不展开名称（提示里有名称与主概念提示）",
              "hover" in hover["cls"] and float(hover["opacity"]) < 0.1 and 15 <= hover["w"] <= 21
              and "认知负荷" in hover["tip"] and "小概念" in hover["tip"], json.dumps(hover, ensure_ascii=False))
        page.evaluate("""(sid) => { __ultimind.cy.$id('n' + sid).emit('mouseout'); }""", info["smallId"])

        # 点击小概念：像旧「传送门」一样放大（zoom≥0.95）并瞬移到主概念（本体）
        page.evaluate("() => { __ultimind.cy.zoom(0.45); }")
        page.evaluate("""(sid) => { __ultimind.cy.$id('n' + sid).emit('tap'); }""", info["smallId"])
        main_id = seeded["b"]["id"]
        page.wait_for_function("(id) => __ultimind.selected && __ultimind.selected.kind === 'node' && __ultimind.selected.id === id", arg=main_id, timeout=6000)
        page.wait_for_function("() => __ultimind.cy.zoom() >= 0.94", timeout=4000)
        time.sleep(0.5)
        jump = page.evaluate("""(args) => {
            const [sid, mid] = args;
            const cy = __ultimind.cy;
            const small = cy.$id('n' + sid);
            const main = cy.$id('n' + mid);
            return { zoom: cy.zoom(), smallSel: small.hasClass('selected'), mainSel: main.hasClass('selected') };
        }""", [info["smallId"], main_id])
        check("点击小概念放大到主概念（zoom≥0.95）", jump["zoom"] >= 0.94, str(jump))
        check("点击小概念瞬移到主概念并选中（小概念不再选中）", jump["mainSel"] and not jump["smallSel"], str(jump))
        detail = page.inner_text("#detail-content")
        check("主概念详情显示本体与出现位置", "概念本体与出现位置" in detail and "工作记忆承受的负荷" in detail, detail[:160].replace("\n", " "))
        check("主概念详情不再标注为小概念", "小概念 · 与本体是同一概念" not in detail)
        katex = page.evaluate("""() => ({
            hasLib: typeof window.katex === 'object' && typeof window.renderMathInElement === 'function',
            count: document.querySelectorAll('#detail-content .katex').length,
            errs: document.querySelectorAll('#detail-content .katex-error').length,
            raw: (document.querySelector('#detail-content .detail-text') || {}).innerText || '',
        })""")
        check("详情里的 $f(x)$ 由 KaTeX 渲染（无原始 $ 定界符）", katex["hasLib"] and katex["count"] >= 1 and katex["errs"] == 0 and "$f(x)$" not in katex["raw"], str(katex)[:160])
        check("详情里不再有「复制引用」按钮", "复制引用" not in detail and page.locator("#detail-content [data-action='copy-ref']").count() == 0)

        # ---------- AI 助手面板 ----------
        page.click("#btn-ai")
        page.wait_for_selector("#ai-panel:not(.hidden)", timeout=5000)
        check("AI 助手面板打开", page.is_visible("#ai-panel"))
        check("面板顶部有「✦ AI 助手」标题", "AI 助手" in page.inner_text("#ai-panel .ai-title"))
        seg_btns = page.locator("#ai-reasoning .seg-btn")
        check("AI 面板思考档位有 4 档（关闭/低/中/高）", seg_btns.count() == 4 and "关闭" in page.inner_text("#ai-reasoning"))
        check("模式有 自动/提问/改图 三个按钮", page.locator("#ai-mode .seg-btn").count() == 3)
        check("预览模式默认关闭", not page.is_checked("#ai-preview"))

        # 选低档位
        page.click('#ai-reasoning [data-reasoning="low"]')
        low_active = page.evaluate("() => __ultimind.ai.reasoning")
        check("选择思考档位「低」生效并高亮", low_active == "low" and "active" in (page.get_attribute('#ai-reasoning [data-reasoning="low"]', "class") or ""), str(low_active))

        # 提问（只读）
        nodes_before = page.evaluate("() => __ultimind.graph.nodes.length")
        page.click('#ai-mode [data-ai-mode="ask"]')
        page.fill("#ai-input", "「工作记忆」是什么？")
        page.click("#ai-send")
        page.wait_for_selector(".ai-msg-assistant .ai-tag.ask", timeout=15000)
        page.wait_for_function("() => { const m = __ultimind.ai.messages; const last = m[m.length - 1]; return last && !last.streaming && (last.content || '').length > 0; }", timeout=15000)
        ask_text = page.inner_text(".ai-msg-assistant:last-child .ai-text")
        check("提问返回回答文本（流式完成）", len(ask_text) > 5, ask_text[:80].replace("\n", " "))
        check("提问不修改脑图", page.evaluate("() => __ultimind.graph.nodes.length") == nodes_before)
        check("提问消息带「提问」标签且无撤销按钮", page.locator(".ai-msg-assistant .ai-tag.ask").count() >= 1 and page.locator("[data-ai-undo]").count() == 0)

        # 改图：添加概念
        page.click('#ai-mode [data-ai-mode="edit"]')
        page.fill("#ai-input", "添加概念「容量限制」到「基础」分组")
        page.click("#ai-send")
        page.wait_for_selector(".ai-undo-row [data-ai-undo]", timeout=15000)
        page.wait_for_function("() => __ultimind.graph.nodes.length === 8", timeout=10000)
        time.sleep(0.5)
        check("AI 改图直接落图：新增概念后节点 8 个", page.evaluate("() => __ultimind.graph.nodes.length") == 8)
        check("画布同步出现新节点", page.evaluate("() => __ultimind.cy.nodes('node[kind=\"concept\"]').length") == 8)
        check("改图消息显示改动数", "已改动 1 处" in page.inner_text(".ai-undo-row"))
        check("改图消息列出动作摘要", page.locator(".ai-actions .ai-action").count() >= 1 and "容量限制" in page.inner_text(".ai-actions"))
        new_names = page.evaluate("() => __ultimind.graph.nodes.map(n => n.name)")
        check("新概念「容量限制」在图中", "容量限制" in new_names, str(new_names))

        # 撤销这次 AI 编辑
        page.click(".ai-undo-row [data-ai-undo]")
        page.wait_for_function("() => __ultimind.graph.nodes.length === 7", timeout=10000)
        time.sleep(0.4)
        check("撤销这次修改后节点恢复 7 个", page.evaluate("() => __ultimind.graph.nodes.length") == 7)
        check("撤销后消息显示「已撤销这次修改」", "已撤销这次修改" in page.inner_text("#ai-messages"))

        # 预览模式：只校验不写入
        page.check("#ai-preview")
        page.fill("#ai-input", "把「认知负荷」改名为「认知负荷A」")
        page.click("#ai-send")
        page.wait_for_function("() => { const m = __ultimind.ai.messages; const last = m[m.length - 1]; return last && !last.streaming && last.preview; }", timeout=15000)
        time.sleep(0.4)
        names_now = page.evaluate("() => __ultimind.graph.nodes.map(n => n.name)")
        check("预览模式不写入脑图", "认知负荷" in names_now and "认知负荷A" not in names_now, str(names_now))
        check("预览消息说明未写入", "未写入脑图" in page.inner_text("#ai-messages"))
        page.uncheck("#ai-preview")

        # 新对话
        page.click("#ai-new-chat")
        page.wait_for_function("() => __ultimind.ai.chatId && __ultimind.ai.messages.length === 0", timeout=8000)
        chat_opts = page.locator("#ai-chat-select option").count()
        check("新对话创建并出现在历史下拉里", chat_opts >= 3, str(chat_opts))
        check("新对话显示欢迎说明", page.locator(".ai-msg-welcome").count() == 1)

        # 切回上一个对话，消息还在
        opts = page.eval_on_selector_all("#ai-chat-select option", "els => els.map(e => ({ v: e.value, t: e.textContent || '' }))")
        target_chat = next((o for o in opts if o["v"] and "（0）" not in o["t"]), None)
        check("历史对话下拉里有带消息的对话", target_chat is not None, str(opts))
        page.select_option("#ai-chat-select", target_chat["v"])
        page.wait_for_function("() => __ultimind.ai.messages.length >= 2", timeout=8000)
        check("切换历史对话可恢复消息", page.locator(".ai-msg").count() >= 2)

        # Esc 关闭 AI 面板（先把焦点从下拉框移开，避免第一次 Esc 只是失焦）
        page.click(".ai-title")
        page.keyboard.press("Escape")
        page.wait_for_function("() => __ultimind.panelMode !== 'ai'", timeout=5000)
        check("Esc 关闭 AI 面板", not page.is_visible("#ai-panel"))

        # 重新打开面板：对话历史保留（同一个 chatId 的消息被加载）
        page.click("#btn-ai")
        page.wait_for_selector("#ai-panel:not(.hidden)", timeout=5000)
        page.wait_for_function("() => __ultimind.ai.messages.length >= 2", timeout=8000)
        check("重新打开面板自动恢复上次对话", page.locator(".ai-msg").count() >= 2)
        page.click("#ai-close")

        # ---------- 导入弹窗：思考档位选择器 ----------
        page.click("#btn-import")
        page.wait_for_selector("#import-modal:not(.hidden)", timeout=5000)
        page.fill("#import-text", "光合作用是植物利用光能把二氧化碳和水合成有机物并释放氧气的过程，包括光反应与暗反应两个阶段。")
        page.click("#import-submit")
        page.wait_for_selector("#import-classify:not(.hidden)", timeout=8000)
        page.wait_for_function("() => document.querySelectorAll('#import-reasoning .seg-btn').length === 4", timeout=8000)
        check("导入弹窗出现思考档位 4 档（默认关闭）", "active" in (page.get_attribute('#import-reasoning [data-reasoning="off"]', "class") or ""))
        check("导入弹窗不再有「题目/参考答案/生成解题思路」", page.locator("#import-problem-text").count() == 0 and page.locator("#import-generate-solution").count() == 0 and "解题思路" not in page.inner_text("#import-modal"))
        page.click('#import-reasoning [data-reasoning="medium"]')
        page.wait_for_function("() => __ultimind.importReasoning === 'medium'", timeout=5000)
        check("导入弹窗选择思考档位「中」生效", page.evaluate("() => __ultimind.importReasoning") == "medium")
        page.screenshot(path=os.path.join(OUT, "v07_import_modal.png"))
        page.click("#import-cancel")

        # 截一张 AI 面板 + 小概念的图
        page.click("#btn-ai")
        page.wait_for_selector("#ai-panel:not(.hidden)", timeout=5000)
        time.sleep(0.6)
        page.screenshot(path=os.path.join(OUT, "v07_ai_panel.png"))
        page.click("#ai-close")

        check("无控制台错误", len(errors) == 0, " | ".join(errors[:5]))

        browser.close()

    failed = [n for n, ok in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} passed", flush=True)
    if failed:
        print("FAILED:", "; ".join(failed), flush=True)
        sys.exit(1)


if __name__ == "__main__":
    try:
        main()
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        sys.exit(2)
