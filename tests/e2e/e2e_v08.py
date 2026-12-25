"""v0.8 e2e：审阅页整合建议勾选移除、AI 聚焦概念默认只读相邻并按需逐层扩展（过程 + 画布高亮）。"""
import json
import os
import sqlite3
import sys
import time
import traceback
import urllib.request
from datetime import datetime

from playwright.sync_api import sync_playwright

BASE = os.environ.get("ULTIMIND_E2E_BASE", "http://127.0.0.1:8766")
OUT = os.environ.get("ULTIMIND_E2E_OUT", os.path.join(os.path.dirname(os.path.abspath(__file__)), "shots"))
DB_PATH = os.environ.get("ULTIMIND_E2E_DB", "/tmp/um/ui_v3.db")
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


def seed_ai_map():
    m = api("POST", "/api/maps", {"title": "v0.8 AI 聚焦范围"})
    mid = m["id"]
    g = api("POST", f"/api/maps/{mid}/groups", {"name": "基础"})
    a = api("POST", f"/api/maps/{mid}/concepts", {"name": "焦点概念", "definition": "用户点击的焦点", "group_id": g["id"]})
    b = api("POST", f"/api/maps/{mid}/concepts", {"name": "相邻概念", "definition": "与焦点直接相连", "group_id": g["id"]})
    c = api("POST", f"/api/maps/{mid}/concepts", {"name": "二级概念", "definition": "二级解释", "group_id": g["id"]})
    d = api("POST", f"/api/maps/{mid}/concepts", {"name": "三级概念", "definition": "三级解释", "group_id": g["id"]})
    e = api("POST", f"/api/maps/{mid}/concepts", {"name": "无关概念", "definition": "与焦点无关", "group_id": g["id"]})
    api("POST", f"/api/maps/{mid}/relations", {"source_id": a["id"], "target_id": b["id"], "type": "causal"})
    api("POST", f"/api/maps/{mid}/relations", {"source_id": b["id"], "target_id": c["id"], "type": "causal"})
    api("POST", f"/api/maps/{mid}/relations", {"source_id": c["id"], "target_id": d["id"], "type": "related"})
    return {"mid": mid, "a": a, "b": b, "c": c, "d": d, "e": e}


def seed_review_pending():
    m = api("POST", "/api/maps", {"title": "v0.8 审阅建议"})
    mid = m["id"]
    api("POST", f"/api/maps/{mid}/concepts", {"name": "占位概念", "definition": "让空图的工具条可见"})
    now = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    concepts = [
        {"name": "保留概念", "definition": "应当保留的核心概念", "context": "", "group": "基础", "node_kind": "concept",
         "role": "", "mastery": "", "alias": "", "origin": "ai", "evidence": []},
        {"name": "建议移除甲", "definition": "整合建议移除的枝节", "context": "", "group": "基础", "node_kind": "concept",
         "role": "", "mastery": "", "alias": "", "origin": "ai", "evidence": []},
        {"name": "建议移除乙", "definition": "整合建议移除的另一个枝节", "context": "", "group": "基础", "node_kind": "concept",
         "role": "", "mastery": "", "alias": "", "origin": "ai", "evidence": []},
        {"name": "关联概念", "definition": "与保留概念有关联", "context": "", "group": "基础", "node_kind": "concept",
         "role": "", "mastery": "", "alias": "", "origin": "ai", "evidence": []},
    ]
    relations = [
        {"source": "建议移除甲", "target": "保留概念", "type": "part_of", "explanation": "甲属于保留概念", "origin": "ai", "evidence": []},
        {"source": "保留概念", "target": "关联概念", "type": "causal", "explanation": "保留概念导致关联概念", "origin": "ai", "evidence": []},
    ]
    note = "整合建议移除枝节（未自动删除，请审阅）：建议移除甲、建议移除乙"
    payload = {
        "concepts": concepts, "relations": relations, "groups": [{"name": "基础", "summary": ""}],
        "entry": "保留概念",
        "warnings": [note + "。", "其他结构提示（保留展示）。"],
        "review_notes": [note], "review_suggestions": [
            {"kind": "drop_branches", "title": "整合建议移除枝节", "note": note, "names": ["建议移除甲", "建议移除乙"]},
        ],
        "quality_issues": [], "repair": None, "incomplete": False,
    }
    conn = sqlite3.connect(DB_PATH, timeout=20)
    try:
        cur = conn.execute(
            "INSERT INTO documents(title, filename, raw_text, status, created_at) VALUES (?, ?, ?, 'confirmed', ?)",
            ("v0.8 审阅测试资料", "review_v08.txt", "这是一段用于审阅页建议勾选测试的原文资料。", now),
        )
        doc_id = int(cur.lastrowid)
        cur = conn.execute(
            """INSERT INTO imports(document_id, map_id, kind, status, stage, error, chunk_total, chunk_done,
                                   payload_json, meta_json, prompt, graph_type, type_source, type_evidence_json,
                                   learner_profile_json, limits_json, created_at, updated_at)
               VALUES (?, ?, 'import', 'awaiting_review', 'awaiting_review', NULL, 1, 1, ?, '{}', '', 'knowledge',
                       'user', '{}', '{}', '{}', ?, ?)""",
            (doc_id, mid, json.dumps(payload, ensure_ascii=False), now, now),
        )
        conn.commit()
        import_id = int(cur.lastrowid)
    finally:
        conn.close()
    return {"mid": mid, "import_id": import_id}


def wait_until(page, expr, timeout=12.0, interval=0.15, arg=None):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            last = page.evaluate(expr, arg) if arg is not None else page.evaluate(expr)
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

        ai = seed_ai_map()
        rv = seed_review_pending()

        page.goto(BASE, wait_until="domcontentloaded")
        page.wait_for_selector("#tree-root [data-open-map]", timeout=8000)

        # ---------- 一、审阅页整合建议勾选移除 ----------
        page.click(f'#tree-root [data-open-map="{rv["mid"]}"]')
        page.wait_for_function("() => !!__ultimind.currentMapId && !!__ultimind.cy", timeout=8000)
        page.click("#btn-overview")
        page.wait_for_function("() => __ultimind.overviewOpen", timeout=8000)
        page.wait_for_selector(f'[data-import-view="{rv["import_id"]}"]', timeout=8000)
        page.click(f'[data-import-view="{rv["import_id"]}"][data-import-mode="review"]')
        page.wait_for_selector("#review-view:not(.hidden) #review-suggestions:not(.hidden)", timeout=8000)
        time.sleep(0.3)

        sug_info = page.evaluate("""() => ({
            sugText: document.querySelector('#review-suggestions').innerText,
            warnText: document.querySelector('#review-warnings').innerText,
            boxes: document.querySelectorAll('#review-suggestions input[type=checkbox]').length,
            concepts: __ultimind.review.concepts.length,
            rels: __ultimind.review.relations.length,
            selection: document.querySelector('#review-selection').innerText,
            countText: document.querySelector('#review-concept-count').innerText,
        })""")
        check("审阅页显示整合建议卡片（2 个可勾选概念）",
              "整合建议移除枝节" in sug_info["sugText"] and "建议移除甲" in sug_info["sugText"]
              and "建议移除乙" in sug_info["sugText"] and sug_info["boxes"] == 2, json.dumps(sug_info, ensure_ascii=False)[:240])
        check("建议文本不再在警告条里重复，其他警告仍保留",
              "整合建议移除枝节" not in sug_info["warnText"] and "其他结构提示" in sug_info["warnText"], sug_info["warnText"])
        check("初始审阅汇总：4 个概念、2 条关系", "将入库 4 个概念、2 条关系" in sug_info["selection"] and "已选 4 / 4" in sug_info["countText"], sug_info["selection"])

        # 勾选第 1 条建议 → 取消保留该概念并联动关系
        page.click('#review-suggestions input[data-sug-index="0"]')
        page.wait_for_function("() => __ultimind.review.concepts.find(c => c.name === '建议移除甲')._on === false", timeout=4000)
        st1 = page.evaluate("""() => {
            const r = __ultimind.review;
            const c = (n) => r.concepts.find(x => x.name === n);
            const rel = (a, b) => r.relations.find(x => (x.source === a && x.target === b) || (x.source === b && x.target === a));
            return {
                keep: c('保留概念')._on, a: c('建议移除甲')._on, b: c('建议移除乙')._on,
                rA: rel('建议移除甲', '保留概念')._on, rKeep: rel('保留概念', '关联概念')._on,
                selection: document.querySelector('#review-selection').innerText,
                sug: document.querySelector('#review-suggestions').innerText,
            };
        }""")
        check("勾选建议移除概念：取消保留并连带取消其关系，保留概念不受影响",
              st1["a"] is False and st1["b"] is True and st1["keep"] is True and st1["rA"] is False and st1["rKeep"] is True,
              json.dumps(st1, ensure_ascii=False)[:240])
        check("勾选后汇总更新为 3 个概念、1 条关系且显示已移除 1/2",
              "将入库 3 个概念、1 条关系" in st1["selection"] and "已按建议移除 1 / 2 项" in st1["sug"], st1["selection"] + " | " + st1["sug"].replace("\n", " ")[:120])

        # 再次点击取消勾选 → 恢复保留并自动恢复关系
        page.click('#review-suggestions input[data-sug-index="0"]')
        page.wait_for_function("() => __ultimind.review.concepts.find(c => c.name === '建议移除甲')._on === true", timeout=4000)
        st2 = page.evaluate("""() => {
            const r = __ultimind.review;
            const rel = (a, b) => r.relations.find(x => (x.source === a && x.target === b) || (x.source === b && x.target === a));
            return { a: r.concepts.find(x => x.name === '建议移除甲')._on, rA: rel('建议移除甲', '保留概念')._on,
                     selection: document.querySelector('#review-selection').innerText };
        }""")
        check("取消勾选建议项：恢复保留并自动恢复被连带取消的关系",
              st2["a"] is True and st2["rA"] is True and "将入库 4 个概念、2 条关系" in st2["selection"], json.dumps(st2, ensure_ascii=False))

        # 全部移除 / 全部保留
        page.click('#review-suggestions [data-sug-all="0"]')
        page.wait_for_function("() => __ultimind.review.concepts.filter(c => !c._on).length === 2", timeout=4000)
        st3 = page.evaluate("""() => ({
            selection: document.querySelector('#review-selection').innerText,
            sug: document.querySelector('#review-suggestions').innerText,
            on: __ultimind.review.concepts.filter(c => c._on).map(c => c.name),
        })""")
        check("「全部移除」按建议移除两个概念，保留其余 2 个概念",
              sorted(st3["on"]) == ["保留概念", "关联概念"] and "将入库 2 个概念、1 条关系" in st3["selection"]
              and "已按建议移除 2 / 2 项" in st3["sug"], json.dumps(st3, ensure_ascii=False)[:240])
        page.click('#review-suggestions [data-sug-none="0"]')
        page.wait_for_function("() => __ultimind.review.concepts.every(c => c._on)", timeout=4000)
        st4 = page.evaluate("() => document.querySelector('#review-selection').innerText")
        check("「全部保留」恢复 4 个概念、2 条关系", "将入库 4 个概念、2 条关系" in st4, st4)
        page.screenshot(path=os.path.join(OUT, "v08_review_suggestions.png"))
        page.click("#review-back")
        page.wait_for_function("() => !__ultimind.review", timeout=5000)

        # ---------- 二、AI 助手：点击概念后默认只读焦点+相邻，按需扩展并高亮 ----------
        page.click(f'#tree-root [data-open-map="{ai["mid"]}"]')
        page.wait_for_function("(id) => __ultimind.currentMapId === id && !!__ultimind.cy", timeout=8000, arg=ai["mid"])
        page.wait_for_function("() => __ultimind.cy.nodes('node[kind=\"concept\"]').length >= 5", timeout=8000)
        page.evaluate("(id) => { __ultimind.cy.$id('n' + id).emit('tap'); }", ai["a"]["id"])
        page.wait_for_function("(id) => __ultimind.selected && __ultimind.selected.kind === 'node' && __ultimind.selected.id === id", timeout=5000, arg=ai["a"]["id"])

        page.click("#btn-ai")
        page.wait_for_selector("#ai-panel:not(.hidden)", timeout=5000)
        page.click('#ai-mode [data-ai-mode="ask"]')
        focus_info = page.evaluate("""() => {
            const bar = document.querySelector('#ai-focus');
            return {
                focus: __ultimind.ai.focus,
                visible: !!bar && !bar.classList.contains('hidden'),
                text: bar ? bar.innerText : '',
            };
        }""")
        check("打开 AI 助手时捕获并显示当前聚焦概念（只读它和相邻概念）",
              focus_info["focus"] and focus_info["focus"]["id"] == ai["a"]["id"]
              and focus_info["visible"] and "焦点概念" in focus_info["text"] and "只读它和相邻概念" in focus_info["text"],
              json.dumps(focus_info, ensure_ascii=False))
        # 打开面板后即使画布选中被清掉（比如点了空白处），已捕获的聚焦仍然生效
        page.evaluate("() => { __ultimind.selected = null; __ultimind.cy.elements().removeClass('selected'); }")
        check("打开面板后再清空画布选中，聚焦仍然保留", page.evaluate("() => __ultimind.ai.focus && __ultimind.ai.focus.id") == ai["a"]["id"])

        # 第一问：不触发扩展 → 作用域恰好为 焦点 + 相邻
        page.fill("#ai-input", "「焦点概念」是什么？")
        page.click("#ai-send")
        page.wait_for_function("() => { const m = __ultimind.ai.messages; const last = m[m.length - 1]; return last && !last.streaming && (last.content || '').length > 0; }", timeout=15000)
        time.sleep(0.3)
        first = page.evaluate("""() => {
            const cy = __ultimind.cy;
            const scope = cy.nodes('.ai-scope').map(el => Number(el.id().slice(1))).sort((x, y) => x - y);
            const last = __ultimind.ai.messages[__ultimind.ai.messages.length - 1];
            const bubble = document.querySelector('.ai-msg-assistant:last-child');
            return {
                scope,
                conceptIds: [...(last.concept_ids || [])].sort((x, y) => x - y),
                trace: last.explore_trace || [],
                traceDom: bubble ? bubble.querySelectorAll('.ai-trace').length : -1,
                chips: bubble ? (bubble.querySelector('.ai-concepts') || {}).innerText || '' : '',
                text: bubble ? bubble.innerText : '',
            };
        }""")
        b_id, c_id, d_id, e_id = ai["b"]["id"], ai["c"]["id"], ai["d"]["id"], ai["e"]["id"]
        check("AI 默认只读「焦点概念 + 直接相邻概念」并高亮这两个节点",
              first["scope"] == sorted([ai["a"]["id"], b_id]) and first["conceptIds"] == sorted([ai["a"]["id"], b_id]),
              json.dumps(first, ensure_ascii=False)[:260])
        check("未请求扩展时不显示扩展过程，查看范围不含二级/无关概念",
              len(first["trace"]) == 0 and first["traceDom"] == 0 and "二级概念" not in first["chips"]
              and "三级概念" not in first["chips"] and "无关概念" not in first["chips"], json.dumps(first, ensure_ascii=False)[:260])

        # 第二问：要求继续查看相关概念 → 查看「二级概念」时同时选中相邻的「三级概念」
        page.fill("#ai-input", "继续查看相关概念，看看还有什么相关的")
        page.click("#ai-send")
        page.wait_for_function("() => { const m = __ultimind.ai.messages; const last = m[m.length - 1]; return last && !last.streaming && (last.explore_trace || []).length >= 1 && (last.content || '').length > 0; }", timeout=15000)
        time.sleep(0.4)
        second = page.evaluate("""() => {
            const cy = __ultimind.cy;
            const scope = cy.nodes('.ai-scope').map(el => Number(el.id().slice(1))).sort((x, y) => x - y);
            const last = __ultimind.ai.messages[__ultimind.ai.messages.length - 1];
            const bubble = document.querySelector('.ai-msg-assistant:last-child');
            return {
                scope,
                conceptIds: [...(last.concept_ids || [])].sort((x, y) => x - y),
                trace: last.explore_trace || [],
                traceDom: bubble ? bubble.innerText : '',
                chips: bubble ? (bubble.querySelector('.ai-concepts') || {}).innerText || '' : '',
                status: __ultimind.ai.messages.length,
            };
        }""")
        expect_scope = sorted([ai["a"]["id"], b_id, c_id, d_id])
        check("AI 按需查看「二级概念」并同时选中其相邻的「三级概念」",
              second["scope"] == expect_scope and second["conceptIds"] == expect_scope and len(second["trace"]) == 1,
              json.dumps(second, ensure_ascii=False)[:320])
        check("扩展过程显示「…→二级概念…同时选中…三级概念」，查看范围含 4 个概念且不含无关概念",
              "二级概念" in second["trace"][0] and "三级概念" in second["trace"][0]
              and "查看范围扩展过程" in second["traceDom"]
              and "焦点概念" in second["chips"] and "相邻概念" in second["chips"]
              and "二级概念" in second["chips"] and "三级概念" in second["chips"] and "无关概念" not in second["chips"],
              json.dumps(second, ensure_ascii=False)[:360])
        check("只读提问不改图：图中节点仍为 5 个概念", page.evaluate("() => __ultimind.graph.nodes.length") == 5)
        page.screenshot(path=os.path.join(OUT, "v08_ai_scope.png"))

        # 关闭 AI 面板清除高亮；重新打开恢复历史对话并恢复高亮
        page.click("#ai-close")
        page.wait_for_function("() => __ultimind.panelMode !== 'ai'", timeout=5000)
        check("关闭 AI 面板后清除查看范围高亮", page.evaluate("() => __ultimind.cy.nodes('.ai-scope').length") == 0)
        page.click("#btn-ai")
        page.wait_for_selector("#ai-panel:not(.hidden)", timeout=5000)
        page.wait_for_function("() => __ultimind.ai.messages.length >= 4", timeout=8000)
        time.sleep(0.3)
        reopen = page.evaluate("""() => ({
            scope: __ultimind.cy.nodes('.ai-scope').map(el => Number(el.id().slice(1))).sort((x, y) => x - y),
            traces: document.querySelectorAll('#ai-messages .ai-trace').length,
            chips: document.querySelectorAll('#ai-messages .ai-concepts .concept-chip').length,
        })""")
        check("重新打开面板恢复历史与高亮（4 个概念 + 过程 + 查看范围 chips）",
              reopen["scope"] == expect_scope and reopen["traces"] >= 1 and reopen["chips"] >= 6,
              json.dumps(reopen, ensure_ascii=False))
        page.click("#ai-close")

        # 滚动：用户往上滑看历史时，流式输出继续写但不把滚动条拽回底部
        page.click("#btn-ai")
        page.wait_for_selector("#ai-panel:not(.hidden)", timeout=5000)
        page.evaluate("""() => {
            __ultimind.ai.welcome = false;
            __ultimind.ai.messages = Array.from({ length: 28 }, (_, i) => ({
                role: 'assistant', content: '历史消息 ' + i + '：' + '这是一段用于撑开滚动区域的历史内容。'.repeat(8),
                actions: [], concept_ids: [], explore_trace: [], mode: 'ask', streaming: false, error: ''
            }));
        }""")
        page.fill("#ai-input", "焦点概念、相邻概念、二级概念、三级概念分别是什么？")
        page.click("#ai-send")
        page.evaluate("() => { const el = document.querySelector('#ai-messages'); el.scrollTop = 0; }")
        page.wait_for_function("() => { const m = __ultimind.ai.messages; const last = m[m.length - 1]; return last && !last.streaming && (last.content || '').length > 0; }", timeout=15000)
        time.sleep(0.3)
        scroll_info = page.evaluate("""() => {
            const el = document.querySelector('#ai-messages');
            return { top: el.scrollTop, height: el.scrollHeight, client: el.clientHeight };
        }""")
        check("流式输出时用户上滑后不被拽回底部（内容仍可滚动且停在用户位置）",
              scroll_info["height"] > scroll_info["client"] + 500 and scroll_info["top"] <= 4,
              json.dumps(scroll_info, ensure_ascii=False))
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
