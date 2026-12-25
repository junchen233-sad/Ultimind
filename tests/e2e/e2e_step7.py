"""阶段 7 e2e：AI 规划的主题分组与入口、概念详情的相邻概念阅读顺序、审阅页分组标签。

依赖前六段留下的库（8766 隔离测试服务，mock 模式）：
  - 打开脑图 3（step5 重新生成、step6 检查过；14 概念 / 12 条画布边 / 3 个主题分组 / 入口「认知负荷理论」）。
"""
import json
import os
import sys
import traceback
import urllib.error
import urllib.request
from playwright.sync_api import sync_playwright

BASE = os.environ.get("ULTIMIND_E2E_BASE", "http://127.0.0.1:8766")
OUT = os.environ.get("ULTIMIND_E2E_OUT", os.path.join(os.path.dirname(os.path.abspath(__file__)), "shots"))
HERE = os.path.dirname(os.path.abspath(__file__))
SAMPLE = os.path.join(HERE, "..", "..", "samples", "认知负荷理论.txt")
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


def confirm_import_type(page):
    """v0.6：导入弹窗改为两段式——先识别类型，确认卡片出现后再按设置开始生成。"""
    try:
        page.wait_for_selector("#import-classify:not(.hidden)", timeout=10000)
    except Exception:
        diag = page.evaluate("""() => { const e = document.querySelector('#import-error'); return {
          modalHidden: document.querySelector('#import-modal').classList.contains('hidden'),
          err: e ? e.textContent : '', toast: document.querySelector('#toast').textContent,
          btn: document.querySelector('#import-submit') ? document.querySelector('#import-submit').textContent : '',
          busy: __ultimind.importContext.busy, classified: __ultimind.importContext.classified,
          mapSel: document.querySelector('#import-map-select').value,
          existing: document.querySelector('#import-dest-existing').checked }; }""")
        raise AssertionError(f"识别类型卡片未出现：{diag}")
    page.wait_for_timeout(120)
    page.click("#import-submit")


def tap_node(page, nid, wait=320):
    page.evaluate("(id) => { const el = __ultimind.cy.$id('n' + id); if (el.length) el.emit('tap'); }", nid)
    page.wait_for_timeout(wait)


def main():
    with open(SAMPLE, "r", encoding="utf-8") as fh:
        sample_text = fh.read()

    graph = api("GET", "/api/maps/3/graph")
    entry = graph.get("entry") or {}
    groups = graph.get("groups") or []
    check("接口返回 AI 规划的入口概念", entry.get("name") == "认知负荷理论", str(entry))
    check("接口返回 3 个有名称的主题分组", [g["name"] for g in groups] == ["理论基础", "三类认知负荷", "教学设计与图式构建"],
          str([(g["name"], g["member_count"]) for g in groups]))
    check("所有概念都归入了分组", all(n.get("group_id") is not None for n in graph["nodes"]))

    with sync_playwright() as p:
        browser = p.chromium.launch()
        context = browser.new_context(viewport={"width": 1440, "height": 900}, device_scale_factor=1)
        page = context.new_page()
        errors = []
        page.on("console", lambda m: errors.append(f"console.{m.type}: {m.text}") if (m.type == "error" and "Failed to load resource" not in m.text) else None)
        page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))

        page.goto(BASE, wait_until="domcontentloaded")
        page.wait_for_selector("#tree-root [data-open-map]", timeout=8000)
        page.click('#tree-root [data-open-map="3"]')
        page.wait_for_function("() => __ultimind.currentMapId === 3 && __ultimind.cy && __ultimind.graph.nodes.length > 0", timeout=10000)
        page.wait_for_timeout(700)

        # ---------- A. 画布：入口徽标落在 AI 入口概念上；分组岛用 AI 分组名 ----------
        entry_id = entry.get("id")
        layout_info = page.evaluate("""() => ({
          entry: __ultimind.layout.entry,
          clusters: __ultimind.layout.clusters.map((c) => ({ name: c.name, label: c.label, n: c.nodeIds.length })),
          badge: __ultimind.cy.$id('badge:entry').length,
          entryCls: __ultimind.cy.$id('n' + __ultimind.layout.entry).hasClass('entry'),
          clusterLabels: __ultimind.cy.nodes('[kind="cluster"]').map((n) => n.data('label')),
        })""")
        check("布局入口 = AI 规划的入口概念", layout_info["entry"] == entry_id, f"{layout_info['entry']} vs {entry_id}")
        check("画布渲染入口徽标且入口节点带 entry 样式", layout_info["badge"] == 1 and layout_info["entryCls"] is True, str(layout_info["badge"]))
        labels = " | ".join(layout_info["clusterLabels"])
        check("分组岛标题使用 AI 分组名（理论基础 / 三类认知负荷 / 教学设计与图式构建）",
              all(name in labels for name in ["理论基础", "三类认知负荷", "教学设计与图式构建"]), labels[:160])
        normal_n = page.evaluate("() => __ultimind.graph.nodes.filter(n => (n.display || 'normal') !== 'small').length")
        check("三个分组岛都在画布上", len(layout_info["clusters"]) == 3 and sum(c["n"] for c in layout_info["clusters"]) == normal_n,
              str([(c["name"], c["n"]) for c in layout_info["clusters"]]) + f" normal={normal_n}")
        page.screenshot(path=f"{OUT}/E7_ai_groups_entry.png")

        # ---------- B. 概念详情：入口提示 + 相邻概念按学习顺序分组 ----------
        tap_node(page, entry_id)
        page.wait_for_selector("#detail-content .detail-title", timeout=5000)
        detail_txt = page.inner_text("#detail-content")
        check("点入口概念：kicker 标明入口枢纽并提示从这里开始", "入口枢纽 · 建议从这里开始" in detail_txt and page.is_visible("#detail-content .entry-hint"), detail_txt.replace("\n", " | ")[:120])
        check("入口提示说明阅读顺序", "先读它的解释" in page.inner_text("#detail-content .entry-hint") and "相邻概念" in page.inner_text("#detail-content .entry-hint"))

        # 外在认知负荷：3 条因果（2 出 1 入）+ 1 条对立，应分为「因果」在前、「对立 / 对比」在后
        out_node = next(n for n in graph["nodes"] if n["name"] == "外在认知负荷")
        tap_node(page, out_node["id"])
        page.wait_for_function("() => document.querySelector('#detail-content .detail-title') && document.querySelector('#detail-content .detail-title').textContent.trim() === '外在认知负荷'", timeout=5000)
        sections = page.evaluate("""() => [...document.querySelectorAll('#detail-content .rel-section')].map((sec) => ({
          key: sec.dataset.section,
          title: sec.querySelector('.rel-section-head span').textContent.trim(),
          items: [...sec.querySelectorAll('.rel-item-ordered')].map((li) => ({
            verb: li.querySelector('.rel-verb').textContent.trim(),
            other: li.querySelector('.rel-names').textContent.trim(),
            hasExp: !!li.querySelector('.rel-exp'),
          })),
        }))""")
        check("相邻概念按「因果 → 对立/对比」分节展示", [s["title"] for s in sections] == ["因果", "对立 / 对比"],
              str([(s["title"], len(s["items"])) for s in sections]))
        causal = sections[0]["items"] if sections else []
        check("因果节内先列本概念导致的结果（导致），再列引起它的原因（由它引起）",
              len(causal) == 3 and [x["verb"] for x in causal] == ["导致", "导致", "由它引起"], str(causal))
        check("每条相邻概念只显示对端概念名且不包含自己", all(x["other"] and x["other"] != "外在认知负荷" for x in causal)
              and {x["other"] for x in causal} == {"认知超载", "图式构建", "教学设计"}, str([x["other"] for x in causal]))
        check("相邻概念条目保留关系说明", all(x["hasExp"] for x in causal))
        check("详情标题强调按学习顺序排列", "按学习顺序排列" in page.inner_text("#detail-content"))
        page.screenshot(path=f"{OUT}/E7_ordered_relations.png")

        # 点一条相邻概念条目仍能打开关系详情
        page.locator("#detail-content .rel-item-ordered").first.click()
        page.wait_for_timeout(500)
        check("点相邻概念条目打开关系详情", "关系" in page.inner_text("#detail-content .detail-kicker"), page.inner_text("#detail-content .detail-kicker"))
        page.keyboard.press("Escape")
        page.wait_for_timeout(250)

        # ---------- C. 编辑模式：左侧分组面板列出 AI 分组 ----------
        page.keyboard.press("e")
        page.wait_for_function("() => __ultimind.editMode === true", timeout=4000)
        page.wait_for_timeout(500)
        group_names = page.locator("#group-list .group-name").all_inner_texts()
        check("编辑模式分组面板直接列出 AI 分组", [g.strip() for g in group_names] == ["理论基础", "三类认知负荷", "教学设计与图式构建"], str(group_names))
        page.keyboard.press("e")
        page.wait_for_function("() => __ultimind.editMode === false", timeout=4000)
        page.wait_for_timeout(300)

        # ---------- D. 审阅页：显示规划分组与入口、概念带分组标签 ----------
        page.click("#btn-import")
        page.wait_for_selector("#import-modal:not(.hidden)", timeout=5000)
        page.fill("#import-name", "学习顺序审阅")
        page.fill("#import-text", sample_text)
        page.select_option("#import-map-select", "3")
        page.click("#import-submit")
        confirm_import_type(page)
        page.wait_for_selector("#review-view:not(.hidden)", timeout=20000)
        page.wait_for_timeout(300)
        meta = page.inner_text("#review-meta")
        check("审阅页说明规划为 3 个主题分组及入口", "规划为 3 个主题分组（入口：认知负荷理论）" in meta, meta.replace("\n", " ")[:180])
        group_chips = page.locator("#review-concepts .review-group").all_inner_texts()
        check("审阅页每个概念标出所属分组", len(group_chips) == 14 and "理论基础" in group_chips and "三类认知负荷" in group_chips, f"count={len(group_chips)}")
        check("审阅页提示全局整合结果（划分为 3 个主题分组）", "全局整合" in page.inner_text("#review-warnings") and "3 个主题分组" in page.inner_text("#review-warnings"),
              page.inner_text("#review-warnings").replace("\n", " | ")[:120])
        page.screenshot(path=f"{OUT}/E7_review_groups.png")
        page.click("#review-discard")
        page.wait_for_selector("#dialog-modal:not(.hidden)", timeout=5000)
        page.click("#dialog-confirm")
        page.wait_for_selector("#review-view.hidden", state="attached", timeout=8000)
        page.wait_for_timeout(300)

        # 放弃后脑图与分组不变
        after = api("GET", "/api/maps/3/graph")
        check("放弃审阅后脑图入口与分组不变", (after.get("entry") or {}).get("name") == "认知负荷理论" and [g["name"] for g in after["groups"]] == ["理论基础", "三类认知负荷", "教学设计与图式构建"])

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
