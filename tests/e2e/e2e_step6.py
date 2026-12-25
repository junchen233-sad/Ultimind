"""阶段 6 e2e：齿轮设置（双模型）、附加提示词、相关概念（不画线）、连线弧度（自动排线 + 拖拽手柄）。

依赖前五段留下的库（8766 隔离测试服务，mock 模式，且应使用隔离的 ULTIMIND_ENV_FILE）：
  - 打开脑图 3「化学 · 电解质…」（step5 重新生成后为 14 概念 / 12 条画布边 / 3 条 related）。
  - 设置弹窗保存会写 ULTIMIND_E2E_ENV（默认 /tmp/um/ui_v3.env），不会碰真实 .env。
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
ENV_FILE = os.environ.get("ULTIMIND_E2E_ENV", "/tmp/um/ui_v3.env")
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


def tap_node(page, nid, wait=280):
    page.evaluate("(id) => { const el = __ultimind.cy.$id('n' + id); if (el.length) el.emit('tap'); }", nid)
    page.wait_for_timeout(wait)


def tap_edge(page, rid, wait=320):
    page.evaluate("(rid) => { const el = __ultimind.cy.$id('r' + rid); if (el.length) el.emit('tap'); }", rid)
    page.wait_for_timeout(wait)


def edge_state(page, rid):
    return page.evaluate("""(rid) => {
      const e = __ultimind.graph.edges.find((x) => x.id === rid);
      const el = __ultimind.cy ? __ultimind.cy.$id('r' + rid) : null;
      const h = document.getElementById('curve-handle');
      return {
        curve: e ? e.curve : '__missing__',
        ctrl: el && el.length ? el.data('ctrlDist') : null,
        dist: el && el.length ? parseFloat(el.style('control-point-distances')) : null,
        style: el && el.length ? el.style('curve-style') : null,
        hidden: h.classList.contains('hidden'),
        manual: h.classList.contains('manual'),
      };
    }""", rid)


def confirm_import_type(page):
    """v0.6：导入弹窗改为两段式——先识别类型，确认卡片出现后再按设置开始生成。"""
    page.wait_for_selector("#import-classify:not(.hidden)", timeout=10000)
    page.wait_for_timeout(120)
    page.click("#import-submit")


def toast_text(page):
    return page.inner_text("#toast")


def drag_handle(page, dx, dy):
    page.wait_for_selector("#curve-handle:not(.hidden)", timeout=5000)
    box = page.locator("#curve-handle").bounding_box()
    cx, cy = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    page.mouse.move(cx, cy)
    page.mouse.down()
    page.mouse.move(cx + dx, cy + dy, steps=10)
    page.mouse.up()


def main():
    with open(SAMPLE, "r", encoding="utf-8") as fh:
        sample_text = fh.read()

    with sync_playwright() as p:
        browser = p.chromium.launch()
        context = browser.new_context(viewport={"width": 1440, "height": 900}, device_scale_factor=1)
        page = context.new_page()
        errors = []
        page.on("console", lambda m: errors.append(f"console.{m.type}: {m.text}") if (m.type == "error" and "Failed to load resource" not in m.text) else None)
        page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))

        page.goto(BASE, wait_until="domcontentloaded")
        page.wait_for_selector("#tree-root [data-open-map]", timeout=8000)

        # ---------- 0. 顶栏齿轮 ----------
        check("顶栏显示齿轮设置按钮", page.is_visible("#btn-settings") and "设置" in (page.get_attribute("#btn-settings", "title") or ""))

        # ---------- 打开脑图 3 ----------
        page.click('#tree-root [data-open-map="3"]')
        page.wait_for_function("() => __ultimind.currentMapId === 3 && __ultimind.cy && __ultimind.graph.nodes.length > 0", timeout=10000)
        page.wait_for_timeout(600)
        base_edges = page.evaluate("() => __ultimind.graph.edges.length")
        check("打开脑图 3（重新生成后的图）", base_edges >= 10, f"edges={base_edges}")

        # ---------- A. 图例与画布：related 不画线；自动弧线 ----------
        legend_types = page.evaluate("() => [...document.querySelectorAll('#legend-list .legend-item')].map((li) => li.dataset.type)")
        check("图例不含「相关」（related 不画线）", "related" not in legend_types and len(legend_types) >= 5, str(legend_types))
        edges_info = page.evaluate("() => __ultimind.graph.edges.map((e) => ({ id: e.id, type: e.type, hasCurve: 'curve' in e, curve: e.curve }))")
        check("画布边全部不是 related 且带 curve 字段", all(e["type"] != "related" and e["hasCurve"] for e in edges_info) and len(edges_info) == base_edges,
              f"types={sorted(set(e['type'] for e in edges_info))}")
        style_info = page.evaluate("""() => {
          const out = [];
          __ultimind.cy.edges().forEach((el) => {
            if (el.data('kind') !== 'edge' || el.hasClass('cross-edge')) return;
            out.push({ rid: el.data('rid'), style: el.style('curve-style'), ctrl: el.data('ctrlDist'), dist: parseFloat(el.style('control-point-distances')) });
          });
          return out;
        }""")
        # 跨组边（cross-edge）改走传送门 stub，不参与概念间弧线排布，这里只检查概念间的边
        # （AI 规划 3 个主题分组后，组内边约 6~8 条，其余为跨组传送门）
        check("概念间连线全部使用曲线（bezier）且自动弧度非零", len(style_info) >= 6 and all(
            s["style"] == "bezier" and isinstance(s["ctrl"], (int, float)) and abs(s["ctrl"]) >= 10 and abs(s["dist"] - s["ctrl"]) < 0.2
            for s in style_info), f"curved={len(style_info)}/{base_edges} sample={style_info[:3]}")
        distinct_abs = sorted(set(round(abs(s["ctrl"])) for s in style_info))
        check("不同类型的自动弧度按类型区分（非统一常数）", len(distinct_abs) >= 2, str(distinct_abs))

        # ---------- B. 概念详情：相关概念 ----------
        node_id = page.evaluate("() => { const n = __ultimind.graph.nodes.find((x) => x.name === '图式'); return n ? n.id : null; }")
        tap_node(page, node_id)
        page.wait_for_selector("#detail-content .detail-title", timeout=5000)
        detail = page.inner_text("#detail-content")
        related_names = page.locator("#detail-content .related-item .concept-chip").all_inner_texts()
        check("概念详情显示「相关概念（2）」且标注不画线", "相关概念（2）" in detail and "不画线" in detail, detail.replace("\n", " | ")[:160])
        check("相关概念列出图式构建与自动化", page.locator("#detail-content .related-item").count() == 2 and "图式构建" in related_names and "自动化" in related_names, str(related_names))
        rel_exps = page.locator("#detail-content .related-item .rel-exp").all_inner_texts()
        check("相关概念附带关联说明", len(rel_exps) == 2 and all(len(x.strip()) > 4 for x in rel_exps))
        concept_api = api("GET", f"/api/concepts/{node_id}")
        check("接口概念详情 related 有 2 条且 relations 不含 related", len(concept_api.get("related", [])) == 2 and all(r["type"] != "related" for r in concept_api.get("relations", [])),
              f"related={len(concept_api.get('related', []))} relations={len(concept_api.get('relations', []))}")
        page.locator("#detail-content .related-item .concept-chip", has_text="图式构建").first.click()
        page.wait_for_timeout(300)
        check("点相关概念可跳转到该概念", page.inner_text("#detail-content .detail-title").strip() == "图式构建")

        # ---------- C. 齿轮设置：双模型 ----------
        before = api("GET", "/api/settings")
        page.click("#btn-settings")
        page.wait_for_selector("#settings-modal:not(.hidden)", timeout=5000)
        page.wait_for_function("() => document.querySelector('#settings-model').value.length > 0", timeout=5000)
        check("设置弹窗打开且只有「模型设置」一栏", page.inner_text("#settings-title").strip() == "设置" and page.locator(".settings-tab.active").inner_text().strip() == "模型设置" and page.locator(".settings-tab").count() == 1)
        check("设置弹窗有生成模型与思维链模型两个输入框", page.is_visible("#settings-model") and page.is_visible("#settings-chain-model") and page.is_visible("#settings-base-url"))
        check("预填当前配置，API Key 不回显（密码框留空）", page.input_value("#settings-base-url") == before["base_url"] and page.input_value("#settings-model") == before["model"]
              and page.input_value("#settings-chain-model") == before["chain_model"] and page.input_value("#settings-api-key") == ""
              and page.get_attribute("#settings-api-key", "type") == "password", f"model={before['model']} chain={before['chain_model']}")
        hint_txt = page.inner_text("#settings-key-hint")
        note_txt = page.inner_text("#settings-mode-note")
        check("Key 只显示掩码提示，演示模式有说明", "已配置 API Key" in hint_txt and "留空保存不会修改" in hint_txt and "演示模式" in note_txt, f"{hint_txt} / {note_txt[:40]}")
        page.screenshot(path=f"{OUT}/E6_settings.png")

        page.fill("#settings-model", "")
        page.click("#settings-save")
        page.wait_for_selector("#settings-error:not(.hidden)", timeout=5000)
        check("生成模型为空时保存报错且弹窗不关闭", "生成脑图模型不能为空" in page.inner_text("#settings-error") and page.is_visible("#settings-modal"))

        new_main, new_chain = "mock/gen-model-a", "mock/chain-model-b"
        page.fill("#settings-model", new_main)
        page.fill("#settings-chain-model", new_chain)
        page.click("#settings-save")
        page.wait_for_selector("#settings-modal.hidden", state="attached", timeout=5000)
        page.wait_for_timeout(300)
        t = toast_text(page)
        check("保存设置后提示条显示两个模型", "设置已保存" in t and new_main in t and new_chain in t, t[:120])
        saved = api("GET", "/api/settings")
        check("两个模型分别保存且互不影响", saved["model"] == new_main and saved["chain_model"] == new_chain and saved["chain_model_custom"] is True,
              f"model={saved['model']} chain={saved['chain_model']}")
        check("留空 API Key 不会改掉已保存的 Key", saved["api_key_configured"] == before["api_key_configured"] and saved["api_key_hint"] == before["api_key_hint"])
        env_txt = ""
        try:
            with open(ENV_FILE, "r", encoding="utf-8") as fh:
                env_txt = fh.read()
        except OSError:
            env_txt = ""
        check("设置写入隔离的 .env（键原地替换）", f"ULTIMIND_MODEL={new_main}" in env_txt and f"ULTIMIND_CHAIN_MODEL={new_chain}" in env_txt and "ULTIMIND_MOCK=1" in env_txt,
              ENV_FILE)

        page.click("#btn-settings")
        page.wait_for_selector("#settings-modal:not(.hidden)", timeout=5000)
        page.wait_for_function("(m) => document.querySelector('#settings-model').value === m", arg=new_main, timeout=5000)
        check("重开设置回显新值且 Key 输入框仍为空", page.input_value("#settings-model") == new_main and page.input_value("#settings-chain-model") == new_chain and page.input_value("#settings-api-key") == "")
        page.fill("#settings-base-url", before["base_url"])
        page.fill("#settings-model", before["model"])
        page.fill("#settings-chain-model", before["chain_model"])
        page.click("#settings-save")
        page.wait_for_selector("#settings-modal.hidden", state="attached", timeout=5000)
        page.wait_for_timeout(300)
        restored = api("GET", "/api/settings")
        check("恢复原模型配置", restored["model"] == before["model"] and restored["chain_model"] == before["chain_model"] and restored["base_url"] == before["base_url"])

        # ---------- D. 导入提示词 ----------
        page.click("#btn-import")
        page.wait_for_selector("#import-modal:not(.hidden)", timeout=5000)
        check("导入弹窗有附加提示词输入框（上限 2000 字）", page.is_visible("#import-prompt") and page.get_attribute("#import-prompt", "maxlength") == "2000"
              and "附加到 AI 的抽取要求" in page.inner_text("#import-modal"))
        prompt_text = "只抽取核心概念，线不要重叠，概念名不超过 6 个字"
        page.fill("#import-name", "提示词测试")
        page.fill("#import-text", sample_text)
        page.fill("#import-prompt", prompt_text)
        page.select_option("#import-map-select", "3")
        page.click("#import-submit")
        try:
            confirm_import_type(page)
            page.wait_for_selector("#review-view:not(.hidden)", timeout=20000)
        except Exception:
            diag = page.evaluate("""() => { const e = document.querySelector('#import-error'); return {
              modalHidden: document.querySelector('#import-modal').classList.contains('hidden'),
              err: e ? e.textContent : '', toast: document.querySelector('#toast').textContent,
              busy: __ultimind.importContext.busy, mapSel: document.querySelector('#import-map-select').value,
              existing: document.querySelector('#import-dest-existing').checked }; }""")
            raise AssertionError(f"导入未进入审阅页：{diag}")
        page.wait_for_timeout(300)
        imp_id = page.evaluate("() => __ultimind.review ? __ultimind.review.importId : null")
        meta = page.inner_text("#review-meta")
        check("审阅页说明「相关」关系不画线", "「相关」关系不画线" in meta and "记入概念详情的相关概念" in meta, meta.replace("\n", " ")[:140])
        notes = page.locator("#review-relations .review-note").all_inner_texts()
        check("审阅页 related 行标注「不画线 · 记入概念详情」", len(notes) >= 3 and all("不画线 · 记入概念详情" in n for n in notes), f"count={len(notes)}")
        sel_txt = page.inner_text("#review-selection")
        check("审阅汇总注明其中相关关系不画线", "其中 3 条「相关」不画线" in sel_txt, sel_txt)
        bundle = api("GET", f"/api/imports/{imp_id}")
        check("附加提示词随导入入库并回传", bundle.get("prompt") == prompt_text and bundle.get("kind") == "import", f"prompt={bundle.get('prompt')}")
        page.screenshot(path=f"{OUT}/E6_import_review.png")
        page.click("#review-discard")
        page.wait_for_selector("#dialog-modal:not(.hidden)", timeout=5000)
        page.click("#dialog-confirm")
        page.wait_for_selector("#review-view.hidden", state="attached", timeout=8000)
        page.wait_for_timeout(400)
        gone = api("GET", f"/api/imports/{imp_id}")
        check("放弃导入后提案已删除", gone.get("_status") == 404, str(gone.get("_status")))

        # ---------- E. 重新生成提示词 ----------
        page.click("#btn-overview")
        page.wait_for_selector("#overview-view:not(.hidden)", timeout=5000)
        page.click("#overview-regenerate")
        page.wait_for_selector("#dialog-modal:not(.hidden)", timeout=5000)
        dlg = page.inner_text("#dialog-body")
        has_prompt_field = page.locator('#dialog-fields [data-dialog-field="prompt"]').count() == 1
        check("重新生成确认弹窗带附加提示词输入框", has_prompt_field and "整图替换" in dlg and "Ctrl+Z" in dlg, dlg.replace("\n", " ")[:120])
        regen_prompt = "重新生成测试：保留全部核心概念，线不要重叠"
        page.fill('#dialog-fields [data-dialog-field="prompt"]', regen_prompt)
        page.click("#dialog-confirm")
        page.wait_for_selector("#review-view:not(.hidden)", timeout=20000)
        page.wait_for_timeout(300)
        regen_id = page.evaluate("() => __ultimind.review ? __ultimind.review.importId : null")
        check("重新生成进入审阅页且类型为 regenerate", page.evaluate("() => __ultimind.review && __ultimind.review.kind === 'regenerate'"))
        rb = api("GET", f"/api/imports/{regen_id}")
        check("重新生成提示词随任务入库并回传", rb.get("prompt") == regen_prompt and rb.get("kind") == "regenerate", f"prompt={rb.get('prompt')}")
        page.click("#review-discard")
        page.wait_for_selector("#dialog-modal:not(.hidden)", timeout=5000)
        page.click("#dialog-confirm")
        page.wait_for_selector("#review-view.hidden", state="attached", timeout=8000)
        page.wait_for_function("() => __ultimind.cy && __ultimind.graph.edges.length > 0", timeout=8000)
        page.wait_for_timeout(500)
        check("放弃重新生成后脑图保持不变", page.evaluate("() => __ultimind.graph.edges.length") == base_edges)

        # ---------- F. 曲线手柄（编辑模式） ----------
        page.click("#btn-edit-toggle")
        page.wait_for_function("() => __ultimind.editMode === true", timeout=5000)
        page.wait_for_timeout(900)
        page.wait_for_function("() => __ultimind.cy && __ultimind.graph.edges.length > 0", timeout=8000)
        rid = page.evaluate("() => { const e = __ultimind.graph.edges.find((x) => x.type === 'causal'); return e ? e.id : null; }")
        check("找到一条因果边用于曲线测试", rid is not None, str(rid))
        tap_edge(page, rid)
        page.wait_for_selector("#curve-handle:not(.hidden)", timeout=5000)
        st = edge_state(page, rid)
        check("编辑模式选中连线后显示曲线手柄（自动排线）", not st["hidden"] and not st["manual"] and "自动排线" in page.inner_text("#detail-content #curve-value"),
              f"hidden={st['hidden']} manual={st['manual']}")
        page.screenshot(path=f"{OUT}/E6_curve_handle.png")

        drag_handle(page, 70, 46)
        page.wait_for_function("(rid) => { const e = __ultimind.graph.edges.find((x) => x.id === rid); return e && typeof e.curve === 'number'; }", arg=rid, timeout=6000)
        page.wait_for_timeout(350)
        st = edge_state(page, rid)
        rel_api = api("GET", f"/api/relations/{rid}")
        t = toast_text(page)
        check("拖动中点手柄把直线拽成曲线并保存", isinstance(st["curve"], (int, float)) and abs(st["curve"]) >= 4 and rel_api.get("curve") == st["curve"]
              and abs(st["ctrl"] - st["curve"]) < 0.15, f"curve={st['curve']} api={rel_api.get('curve')}")
        check("保存弧度提示条说明可撤销", "已保存连线弧度" in t and "Ctrl+Z" in t, t[:120])
        check("手柄变为手动状态，详情提示当前弧度", st["manual"] and "当前弧度" in page.inner_text("#detail-content #curve-value"))
        tap_edge(page, rid)
        check("手动弧度时详情出现「恢复自动弧度」按钮", page.locator('#detail-content [data-action="reset-curve"]').count() == 1)

        page.keyboard.press("Control+z")
        page.wait_for_function("(rid) => { const e = __ultimind.graph.edges.find((x) => x.id === rid); return e && e.curve === null; }", arg=rid, timeout=8000)
        page.wait_for_timeout(300)
        rel_api = api("GET", f"/api/relations/{rid}")
        check("Ctrl+Z 撤销弧度调整（恢复自动排线）", rel_api.get("curve") is None and "调整连线弧度" in toast_text(page), toast_text(page)[:100])

        page.keyboard.press("Control+y")
        page.wait_for_function("(rid) => { const e = __ultimind.graph.edges.find((x) => x.id === rid); return e && typeof e.curve === 'number'; }", arg=rid, timeout=8000)
        page.wait_for_timeout(300)
        check("Ctrl+Y 重做恢复手动弧度", isinstance(api("GET", f"/api/relations/{rid}").get("curve"), (int, float)))

        tap_edge(page, rid)
        page.wait_for_selector("#curve-handle:not(.hidden)", timeout=5000)
        st = edge_state(page, rid)
        page.evaluate("() => { const h = document.getElementById('curve-handle'); h.dispatchEvent(new MouseEvent('dblclick', { bubbles: true, cancelable: true })); }")
        page.wait_for_function("(rid) => { const e = __ultimind.graph.edges.find((x) => x.id === rid); return e && e.curve === null; }", arg=rid, timeout=6000)
        page.wait_for_timeout(300)
        st2 = edge_state(page, rid)
        check("双击手柄恢复自动排线", st["manual"] and not st2["manual"] and api("GET", f"/api/relations/{rid}").get("curve") is None and "已恢复自动排线弧度" in toast_text(page))

        drag_handle(page, -60, -40)
        page.wait_for_function("(rid) => { const e = __ultimind.graph.edges.find((x) => x.id === rid); return e && typeof e.curve === 'number'; }", arg=rid, timeout=6000)
        page.wait_for_timeout(350)
        tap_edge(page, rid)
        page.wait_for_selector('#detail-content [data-action="reset-curve"]', timeout=5000)
        page.click('#detail-content [data-action="reset-curve"]')
        page.wait_for_function("(rid) => { const e = __ultimind.graph.edges.find((x) => x.id === rid); return e && e.curve === null; }", arg=rid, timeout=6000)
        page.wait_for_timeout(300)
        check("详情「恢复自动弧度」按钮恢复自动排线", api("GET", f"/api/relations/{rid}").get("curve") is None and "自动排线" in page.inner_text("#detail-content #curve-value"))

        page.click("#btn-edit-toggle")
        page.wait_for_function("() => __ultimind.editMode === false", timeout=5000)
        page.wait_for_timeout(300)
        check("退出编辑模式后曲线手柄隐藏", page.evaluate("() => document.getElementById('curve-handle').classList.contains('hidden')"))

        # ---------- G. 平行边自动扇形散开 ----------
        g = api("GET", "/api/maps/3/graph")
        e0 = g["edges"][0]
        new_type = "derives" if e0["type"] != "derives" else "causal"
        created = api("POST", "/api/maps/3/relations", {
            "source_id": e0["source"], "target_id": e0["target"], "type": new_type, "explanation": "平行边自动扇形排线测试",
        })
        new_rid = created.get("id")
        check("临时创建一条同对概念的平行边", isinstance(new_rid, int), str(created)[:120])
        page.reload(wait_until="domcontentloaded")
        page.wait_for_selector("#tree-root [data-open-map]", timeout=8000)
        page.click('#tree-root [data-open-map="3"]')
        page.wait_for_function("(n) => __ultimind.currentMapId === 3 && __ultimind.cy && __ultimind.graph.edges.length === n", arg=base_edges + 1, timeout=10000)
        page.wait_for_timeout(600)
        pair = page.evaluate("""([a, b]) => {
          const res = [];
          __ultimind.cy.edges().forEach((el) => {
            if (el.data('kind') !== 'edge' || el.hasClass('cross-edge')) return;
            const rid = el.data('rid');
            if (rid === a || rid === b) res.push({ rid, ctrl: el.data('ctrlDist'), dist: parseFloat(el.style('control-point-distances')) });
          });
          return res;
        }""", [e0["id"], new_rid])
        ok_parallel = len(pair) == 2 and pair[0]["ctrl"] * pair[1]["ctrl"] < 0 and all(abs(abs(p["ctrl"]) - 20) < 0.5 and abs(p["dist"] - p["ctrl"]) < 0.2 for p in pair)
        check("同一对概念的两条边自动向两侧扇形散开", ok_parallel, str(pair))
        page.screenshot(path=f"{OUT}/E6_parallel.png")
        api("DELETE", f"/api/maps/3/relations/{new_rid}?confirm=true")
        page.reload(wait_until="domcontentloaded")
        page.wait_for_selector("#tree-root [data-open-map]", timeout=8000)
        page.click('#tree-root [data-open-map="3"]')
        page.wait_for_function("(n) => __ultimind.currentMapId === 3 && __ultimind.cy && __ultimind.graph.edges.length === n", arg=base_edges, timeout=10000)
        check("清理临时平行边后恢复原边数", page.evaluate("() => __ultimind.graph.edges.length") == base_edges)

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
