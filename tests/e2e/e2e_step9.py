"""阶段 9 e2e（v0.6 Phase 4）：概念多处出现位置（同本体两位置、改名同步、别名独立、
删一处另一处仍在、删本体预览）、合并 / 拆分、概念 ID 改动、原文证据与证据定位原文。

局部重生成与历史版本（map_versions）的界面属后续阶段（Phase 5 / 6），本段不覆盖。
本段自建临时知识图（带原文证据），结束时清理脑图。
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

QUOTE_WM = "工作记忆只能在极短时间内同时处理少量新信息"
QUOTE_REL = "外在认知负荷则来自不合理的教学设计"
QUOTE_BAD = "自动化让图式成为整体被调用"


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (f" :: {detail}" if detail else ""), flush=True)
    return bool(cond)


def api(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, method=method, data=data, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return {"_status": e.code, "_body": e.read().decode()}


def wait_api(pred, timeout=6.0, interval=0.15):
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


def tap_edge(page, rid, wait=350):
    page.evaluate("(rid) => { const el = __ultimind.cy.$id('r' + rid); if (el.length) el.emit('tap'); }", rid)
    page.wait_for_timeout(wait)


def wait_detail_title(page, title, timeout=6000):
    page.wait_for_function(
        "(t) => { const el = document.querySelector('#detail-content .detail-title'); return el && el.textContent.trim() === t; }",
        arg=title, timeout=timeout)
    page.wait_for_timeout(120)


def entities_of(map_id):
    return api("GET", f"/api/maps/{map_id}/entities").get("entities", [])


def graph_api(map_id):
    return api("GET", f"/api/maps/{map_id}/graph")


def node_named(g, name):
    cands = [n for n in g["nodes"] if n["name"] == name]
    return next((n for n in cands if not n.get("auto_created")), cands[0] if cands else None)


def normal_nodes(g):
    return [n for n in g["nodes"] if not n.get("auto_created")]


def main():
    with open(SAMPLE, "r", encoding="utf-8") as fh:
        sample_text = fh.read()
    doc_title = f"认知负荷多位置资料{SUFFIX}"
    map_title = f"多出现位置与证据{SUFFIX}"

    # ============================================================ A. 建图并带原文证据入库（接口）
    cls = api("POST", "/api/classify", {"title": doc_title, "text": sample_text})
    payload = api("POST", "/api/imports/text", {
        "title": doc_title, "text": sample_text, "new_map_title": map_title,
        "graph_type": "knowledge", "type_source": "auto", "classification": cls,
    })
    imp_id = payload.get("import_id")
    map_id = payload.get("map_id")
    bundle = wait_api(lambda: (lambda b: b if b.get("status") in ("awaiting_review", "failed") else None)(api("GET", f"/api/imports/{imp_id}")), timeout=25)
    check("知识图抽取完成进入审阅", bool(bundle) and bundle.get("status") == "awaiting_review", str(bundle and bundle.get("status")))
    concepts, relations = [], []
    for c in bundle["concepts"]:
        item = {k: c.get(k) for k in ("name", "definition", "context", "group", "node_kind", "role", "mastery", "alias", "origin", "evidence")}
        if c["name"] == "工作记忆":
            item["origin"] = "source"
            item["evidence"] = [{"quote": QUOTE_WM}]
        elif c["name"] == "自动化":
            # 标注为原文依据，但引文不在原文中：后端应降级为 AI 补充且标记未命中
            item["origin"] = "source"
            item["evidence"] = [{"quote": QUOTE_BAD}]
        concepts.append(item)
    for r in bundle["relations"]:
        item = {k: r.get(k) for k in ("source", "target", "type", "explanation", "origin", "evidence")}
        if r["source"] == "教学设计" and r["target"] == "外在认知负荷":
            item["origin"] = "source"
            item["evidence"] = [{"quote": QUOTE_REL}]
        relations.append(item)
    res = api("POST", f"/api/imports/{imp_id}/confirm", {"concepts": concepts, "relations": relations})
    stats = res.get("stats") or {}
    check("确认入库时校验原文证据（2 条命中、1 条未命中降级）",
          stats.get("evidence_added") == 3 and stats.get("evidence_verified") == 2
          and stats.get("origin_source") == 1 and stats.get("origin_ai") == 13,
          json.dumps(stats, ensure_ascii=False)[:240])

    g0 = graph_api(map_id)
    wm = node_named(g0, "工作记忆")
    lt = node_named(g0, "长时记忆")
    auto = node_named(g0, "自动化")
    design = node_named(g0, "教学设计")
    # 跨组关系端点会被 small_concepts 改写为引用组内的小概念替身（auto_created=1），按名字取全部同名节点
    out_targets = {n["id"] for n in g0["nodes"] if n["name"] == "外在认知负荷"}
    rel = next((e for e in g0["edges"] if e["source"] == design["id"] and e["target"] in out_targets), None)
    g0_normal = normal_nodes(g0)
    check("知识图含 14 个概念且概念带本体 ID", len(g0_normal) == 14 and all(n.get("entity_id") for n in g0_normal), str(len(g0_normal)))
    wm_eid = wm["entity_id"]
    lt_eid = lt["entity_id"]
    wm_group = wm["group_id"]
    other_group = next((g["id"] for g in g0["groups"] if g["id"] != wm_group), None)
    check("找到与工作记忆不同分组的主题分组", other_group is not None, f"wm_group={wm_group} other={other_group}")

    # 新增第二个出现位置：引用已有本体（同一概念 ID），不同分组 + 不同叫法（别名）
    occ2 = api("POST", f"/api/maps/{map_id}/concepts", {
        "name": "工作记忆容量", "entity_id": wm_eid, "context": "在讲容量限制时的另一种叫法", "group_id": other_group,
    })
    occ2_id = occ2.get("id")
    check("引用已有本体新增出现位置（同概念 ID、异名记为别名）",
          isinstance(occ2_id, int) and (occ2.get("entity") or {}).get("id") == wm_eid
          and occ2.get("alias") == "工作记忆容量" and len(occ2.get("occurrences") or []) == 2,
          json.dumps({"id": occ2_id, "alias": occ2.get("alias"), "n": len(occ2.get("occurrences") or [])}, ensure_ascii=False))
    wrong_kind = api("POST", f"/api/maps/{map_id}/concepts", {"name": "跨界引用", "entity_id": wm_eid, "node_kind": "step"})
    check("不同节点种类不能引用同一本体（后端拒绝）", wrong_kind.get("_status") == 400 or "不一致" in str(wrong_kind.get("_body", "")), str(wrong_kind)[:100])

    created_map = map_id
    with sync_playwright() as p:
        browser = p.chromium.launch()
        context = browser.new_context(viewport={"width": 1440, "height": 900}, device_scale_factor=1)
        page = context.new_page()
        errors = []
        page.on("console", lambda m: errors.append(f"console.{m.type}: {m.text}") if (m.type == "error" and "Failed to load resource" not in m.text) else None)
        page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))

        page.goto(BASE, wait_until="domcontentloaded")
        page.wait_for_function("() => window.__ultimind && __ultimind.meta && __ultimind.tree && __ultimind.tree.maps", timeout=10000)
        page.wait_for_selector(f'#tree-root [data-open-map="{map_id}"]', timeout=8000)
        page.evaluate("(id) => document.querySelector('#tree-root [data-open-map=\"' + id + '\"]').click()", map_id)
        page.wait_for_function("(id) => __ultimind.currentMapId === id && __ultimind.cy && __ultimind.graph.nodes.filter(n => !n.auto_created).length === 15", arg=map_id, timeout=10000)
        page.wait_for_timeout(700)

        # ============================================================ B. 概念详情：本体与两处出现位置 + 原文证据
        tap_node(page, wm["id"])
        wait_detail_title(page, "工作记忆")
        detail = page.inner_text("#detail-content")
        check("概念详情展示「概念本体与出现位置」并标明共 2 处出现",
              "概念本体与出现位置" in detail and "本图共 2 处出现" in detail and "本体" in detail, detail.replace("\n", " | ")[:120])
        occ_items = page.locator("#detail-content .entity-occ li").all_inner_texts()
        check("出现位置列表列出同本体的两处位置（当前 + 另一处）",
              len(occ_items) == 2 and any("工作记忆" in x and "当前" in x for x in occ_items)
              and any("工作记忆容量" in x for x in occ_items), str(occ_items))
        check("非编辑模式不显示概念 ID，提供合并 / 拆分入口",
              "概念 ID" not in detail and page.locator("#edit-concept-entity").count() == 0
              and page.locator('#detail-content [data-action="merge-entity"]').count() == 1
              and page.locator('#detail-content [data-action="split-entity"]').count() == 1
              and "并入其他概念…" in page.inner_text('#detail-content [data-action="merge-entity"]')
              and "拆分出现位置…" in page.inner_text('#detail-content [data-action="split-entity"]'))
        ev_sec = page.inner_text("#detail-content .detail-evidence")
        check("概念详情「原文证据」显示已验证引文与来源资料",
              "原文证据" in detail and "1 条" in detail and QUOTE_WM in ev_sec and "原文命中" in ev_sec
              and doc_title in ev_sec and "查看原文" in ev_sec, ev_sec.replace("\n", " | ")[:160])
        check("概念详情标明来源标签为「原文」", page.locator("#detail-content .origin-tag.source").count() >= 1)
        page.screenshot(path=f"{OUT}/E9_concept_occurrences.png")

        # 点击「查看原文」定位并高亮原文
        page.click("#detail-content .detail-evidence .evidence-link")
        page.wait_for_selector("#dialog-modal:not(.hidden)", timeout=5000)
        page.wait_for_timeout(250)
        check("点击「查看原文」弹出原文定位对话框",
              "原文定位" in page.inner_text("#dialog-title") and doc_title in page.inner_text("#dialog-title")
              and "已在原文中高亮命中片段" in page.inner_text("#dialog-body"),
              page.inner_text("#dialog-title") + " | " + page.inner_text("#dialog-body").replace("\n", " ")[:80])
        mark = page.locator("#doc-source-view mark#evidence-mark")
        check("原文中高亮命中片段与引文一致", mark.count() == 1 and mark.inner_text().strip() == QUOTE_WM,
              str(mark.inner_text() if mark.count() else ""))
        check("原文定位对话框展示资料全文", "认知负荷理论：工作记忆的边界如何塑造学习" in page.inner_text("#doc-source-view"))
        page.screenshot(path=f"{OUT}/E9_evidence_source.png")
        page.click("#dialog-confirm")
        page.wait_for_selector("#dialog-modal.hidden", state="attached", timeout=5000)
        page.wait_for_timeout(150)

        # 点另一处出现位置：显示别名、当前标记落在这处
        tap_node(page, occ2_id)
        wait_detail_title(page, "工作记忆容量")
        occ_items2 = page.locator("#detail-content .entity-occ li").all_inner_texts()
        cur_item = page.locator("#detail-content .entity-occ li.current").inner_text()
        check("另一处出现位置标为当前并显示别名", len(occ_items2) == 2 and "工作记忆容量" in cur_item and "当前" in cur_item
              and "别名：工作记忆容量" in "\n".join(occ_items2), str(occ_items2))

        # ============================================================ C. 编辑模式：改名同步 / 别名独立 / 概念 ID 改动
        page.keyboard.press("e")
        page.wait_for_function("() => __ultimind.editMode === true", timeout=4000)
        page.wait_for_timeout(350)
        tap_node(page, wm["id"])
        wait_detail_title(page, "工作记忆")
        page.wait_for_selector("#edit-concept-name", timeout=4000)
        edit_txt = page.inner_text("#detail-content")
        check("编辑模式显示概念 ID、改名范围与别名输入",
              f"概念 ID {wm_eid}" in edit_txt and page.input_value("#edit-concept-entity") == str(wm_eid)
              and page.locator("#edit-concept-scope option").count() == 2
              and page.locator("#edit-concept-alias").count() == 1 and page.locator("#edit-concept-mastery").count() == 1)

        # 改本体名（scope=entity）：未设别名的位置同步改名，设了别名的位置保留原叫法
        page.fill("#edit-concept-name", "工作记忆系统")
        page.select_option("#edit-concept-scope", "entity")
        page.click('[data-action="save-concept"]')
        wait_detail_title(page, "工作记忆系统")
        check("按本体改名后提示同步概念本体", "已保存并同步概念本体" in page.inner_text("#toast"), page.inner_text("#toast")[:60])
        g = graph_api(map_id)
        check("本体改名同步未设别名的位置，设了别名的另一处保持独立",
              node_named(g, "工作记忆系统") is not None and node_named(g, "工作记忆容量") is not None
              and node_named(g, "工作记忆") is None, str([n["name"] for n in g["nodes"] if n.get("entity_id") == wm_eid]))
        c_wm = api("GET", f"/api/concepts/{wm['id']}")
        c_occ2 = api("GET", f"/api/concepts/{occ2_id}")
        check("本体名称更新且另一处的别名保留",
              (c_wm.get("entity") or {}).get("name") == "工作记忆系统" and c_occ2.get("name") == "工作记忆容量"
              and c_occ2.get("alias") == "工作记忆容量" and len(c_wm.get("occurrences") or []) == 2)

        # 仅当前语境改名（scope=occurrence）→ 设为别名，不改本体
        tap_node(page, occ2_id)
        wait_detail_title(page, "工作记忆容量")
        page.wait_for_selector("#edit-concept-name", timeout=4000)
        page.fill("#edit-concept-name", "工作记忆（短时）")
        page.select_option("#edit-concept-scope", "occurrence")
        page.click('[data-action="save-concept"]')
        wait_detail_title(page, "工作记忆（短时）")
        check("按当前语境改名提示仅保存当前出现位置", "已保存概念「工作记忆（短时）」" in page.inner_text("#toast"), page.inner_text("#toast")[:60])
        c_occ2 = api("GET", f"/api/concepts/{occ2_id}")
        c_wm = api("GET", f"/api/concepts/{wm['id']}")
        check("当前语境改名只改这一处（设为别名），本体与其他位置不变",
              c_occ2.get("name") == "工作记忆（短时）" and c_occ2.get("alias") == "工作记忆（短时）"
              and (c_occ2.get("entity") or {}).get("name") == "工作记忆系统" and c_wm.get("name") == "工作记忆系统",
              json.dumps({"o2": c_occ2.get("name"), "ent": (c_occ2.get("entity") or {}).get("name"), "o1": c_wm.get("name")}, ensure_ascii=False))

        # 别名独立：给第一处设别名，再清空别名跟随本体名
        tap_node(page, wm["id"])
        wait_detail_title(page, "工作记忆系统")
        page.wait_for_selector("#edit-concept-alias", timeout=4000)
        page.fill("#edit-concept-alias", "WM")
        page.click('[data-action="save-concept"]')
        ok_alias = wait_api(lambda: api("GET", f"/api/concepts/{wm['id']}") if api("GET", f"/api/concepts/{wm['id']}").get("alias") == "WM" else None)
        check("为当前语境设置别名后显示名与别名同步为该值",
              bool(ok_alias) and ok_alias.get("name") == "WM" and ok_alias.get("alias") == "WM"
              and (ok_alias.get("entity") or {}).get("name") == "工作记忆系统", json.dumps({"n": ok_alias.get("name"), "a": ok_alias.get("alias")} if ok_alias else {}, ensure_ascii=False))
        wait_detail_title(page, "WM")
        page.wait_for_selector("#edit-concept-alias", timeout=4000)
        page.fill("#edit-concept-alias", "")
        page.click('[data-action="save-concept"]')
        ok_clear = wait_api(lambda: api("GET", f"/api/concepts/{wm['id']}") if api("GET", f"/api/concepts/{wm['id']}").get("alias") is None and api("GET", f"/api/concepts/{wm['id']}").get("name") == "工作记忆系统" else None)
        check("清空别名后跟随本体名（两处别名互不影响）",
              bool(ok_clear) and api("GET", f"/api/concepts/{occ2_id}").get("alias") == "工作记忆（短时）")
        wait_detail_title(page, "工作记忆系统")
        page.wait_for_selector("#edit-concept-name", timeout=4000)

        # 概念 ID 改为已有 ID → 预览合并（取消，不改动图）
        page.fill("#edit-concept-entity", str(lt_eid))
        page.click('[data-action="save-concept"]')
        page.wait_for_selector("#dialog-modal:not(.hidden)", timeout=5000)
        page.wait_for_function("() => document.querySelector('#dialog-title').textContent.includes('长时记忆')", timeout=5000)
        dlg_title = page.inner_text("#dialog-title")
        dlg_body = page.inner_text("#dialog-body")
        check("概念 ID 改为已有 ID：先弹出并入预览（说明出现位置与同组折叠）",
              dlg_title == "把「工作记忆系统」并入「长时记忆」？" and "并入「长时记忆」" in dlg_body
              and "出现位置改为同一概念" in dlg_body and "同组重复位置折叠" in dlg_body,
              dlg_title + " | " + dlg_body.replace("\n", " ")[:140])
        page.screenshot(path=f"{OUT}/E9_entity_merge_preview.png")
        page.click("#dialog-cancel")
        page.wait_for_selector("#dialog-modal.hidden", state="attached", timeout=5000)
        page.wait_for_timeout(200)
        g = graph_api(map_id)
        check("取消并入预览后本体与出现位置不变",
              len(normal_nodes(g)) == 15 and node_named(g, "工作记忆系统") is not None and node_named(g, "工作记忆（短时）") is not None)

        # 概念 ID 改为新值 → 拆分预览并确认（把当前出现位置拆成独立概念）
        page.fill("#edit-concept-entity", "独立工作记忆")
        page.click('[data-action="save-concept"]')
        page.wait_for_selector("#dialog-modal:not(.hidden)", timeout=5000)
        page.wait_for_function("() => document.querySelector('#dialog-title').textContent.includes('拆分概念')", timeout=5000)
        sp_body = page.inner_text("#dialog-body")
        check("概念 ID 改为新值：预览把当前出现位置拆出为独立概念",
              "概念 ID 改为新值「独立工作记忆」" in sp_body
              and "把 1 个出现位置拆出为独立概念「独立工作记忆」" in sp_body
              and "原本体「工作记忆系统」保留其余 1 个位置" in sp_body, sp_body.replace("\n", " | ")[:200])
        page.screenshot(path=f"{OUT}/E9_entity_split_preview.png")
        page.click("#dialog-confirm")
        page.wait_for_selector("#dialog-modal.hidden", state="attached", timeout=8000)
        page.wait_for_timeout(600)
        check("确认拆分后提示已拆出独立概念", "已拆分出独立概念「独立工作记忆」" in page.inner_text("#toast"), page.inner_text("#toast")[:60])
        wait_api(lambda: True if any(e["name"] == "独立工作记忆" for e in entities_of(map_id)) else None)
        ents = entities_of(map_id)
        e_new = next((e for e in ents if e["name"] == "独立工作记忆"), None)
        e_wm = next((e for e in ents if e["name"] == "工作记忆系统"), None)
        check("拆出后形成新本体（各 1 处出现）",
              bool(e_new) and e_new["occurrence_count"] == 1 and bool(e_wm) and e_wm["occurrence_count"] == 1,
              str([(e["name"], e["occurrence_count"]) for e in ents if e["name"] in ("独立工作记忆", "工作记忆系统")]))
        g = graph_api(map_id)
        check("拆出的出现位置改挂新本体 ID", node_named(g, "工作记忆系统")["entity_id"] == e_new["id"]
              and node_named(g, "工作记忆（短时）")["entity_id"] == wm_eid)

        # ============================================================ D. 合并 / 拆分界面
        # 把「独立工作记忆」并入「工作记忆系统」
        tap_node(page, wm["id"])
        wait_detail_title(page, "工作记忆系统")
        page.wait_for_selector('#detail-content [data-action="merge-entity"]', timeout=4000)
        page.click('#detail-content [data-action="merge-entity"]')
        page.wait_for_selector("#dialog-modal:not(.hidden)", timeout=5000)
        check("并入其他概念对话框列出同种类目标", "并入其他概念" in page.inner_text("#dialog-title")
              and page.locator('#dialog-fields [data-dialog-field="target_id"] option').count() >= 1)
        page.select_option('#dialog-fields [data-dialog-field="target_id"]', str(wm_eid))
        page.click("#dialog-confirm")
        page.wait_for_function("() => document.querySelector('#dialog-title').textContent.includes('工作记忆系统') && document.querySelector('#dialog-title').textContent.includes('并入')", timeout=6000)
        mg_body = page.inner_text("#dialog-body")
        check("合并预览说明出现位置改为同一概念与别名处理",
              "把概念「独立工作记忆」并入「工作记忆系统」" in mg_body and "1 个出现位置改为同一概念" in mg_body
              and "别名" in mg_body, mg_body.replace("\n", " | ")[:180])
        page.screenshot(path=f"{OUT}/E9_entity_merge_dialog.png")
        page.click("#dialog-confirm")
        page.wait_for_selector("#dialog-modal.hidden", state="attached", timeout=8000)
        page.wait_for_timeout(600)
        check("确认合并后提示并入成功", "已把概念「独立工作记忆」并入「工作记忆系统」" in page.inner_text("#toast"), page.inner_text("#toast")[:70])
        wait_api(lambda: True if next((e for e in entities_of(map_id) if e["name"] == "工作记忆系统"), {}).get("occurrence_count") == 2 and all(e["name"] != "独立工作记忆" for e in entities_of(map_id)) else None)
        ents = entities_of(map_id)
        check("合并后源本体消失、目标本体有 2 处出现",
              all(e["name"] != "独立工作记忆" for e in ents)
              and next(e for e in ents if e["name"] == "工作记忆系统")["occurrence_count"] == 2,
              str([(e["name"], e["occurrence_count"]) for e in ents if e["name"] == "工作记忆系统"]))
        g = graph_api(map_id)
        n1, n2 = node_named(g, "工作记忆系统"), node_named(g, "工作记忆（短时）")
        check("合并后两处出现位置挂同一本体，异名位置保留别名",
              n1["entity_id"] == wm_eid and n2["entity_id"] == wm_eid and n2["alias"] == "工作记忆（短时）")

        # 拆分出现位置（勾选一处 → 预览 → 确认）
        tap_node(page, wm["id"])
        wait_detail_title(page, "工作记忆系统")
        page.wait_for_selector('#detail-content [data-action="split-entity"]', timeout=4000)
        page.click('#detail-content [data-action="split-entity"]')
        page.wait_for_selector("#dialog-modal:not(.hidden)", timeout=5000)
        check("拆分对话框列出全部出现位置供勾选",
              "拆分「工作记忆系统」的出现位置" in page.inner_text("#dialog-title")
              and page.locator("#dialog-modal input[data-split-occ]").count() == 2)
        page.check(f'input[data-split-occ="{occ2_id}"]')
        page.fill('#dialog-fields [data-dialog-field="new_name"]', "短时记忆容量")
        page.click("#dialog-confirm")
        page.wait_for_function("() => document.querySelector('#dialog-title').textContent.includes('拆分概念')", timeout=6000)
        sd_body = page.inner_text("#dialog-body")
        check("拆分预览说明拆出的位置、保留数量与新概念名",
              "把 1 个出现位置拆出为独立概念「短时记忆容量」" in sd_body and "原本体「工作记忆系统」保留其余 1 个位置" in sd_body
              and "工作记忆（短时）" in sd_body and "新概念为「短时记忆容量」" in sd_body, sd_body.replace("\n", " | ")[:200])
        page.screenshot(path=f"{OUT}/E9_entity_split_dialog.png")
        page.click("#dialog-confirm")
        page.wait_for_selector("#dialog-modal.hidden", state="attached", timeout=8000)
        page.wait_for_timeout(600)
        check("确认拆分后提示已拆出「短时记忆容量」", "已拆分出独立概念「短时记忆容量」" in page.inner_text("#toast"), page.inner_text("#toast")[:70])
        wait_api(lambda: True if any(e["name"] == "短时记忆容量" for e in entities_of(map_id)) else None)
        ents = entities_of(map_id)
        e_st = next((e for e in ents if e["name"] == "短时记忆容量"), None)
        check("拆分后新本体「短时记忆容量」1 处出现，原本体保留 1 处",
              bool(e_st) and e_st["occurrence_count"] == 1
              and next(e for e in ents if e["name"] == "工作记忆系统")["occurrence_count"] == 1)
        g = graph_api(map_id)
        n2 = node_named(g, "工作记忆（短时）")
        check("拆出的出现位置挂到新本体并保留别名", n2["entity_id"] == e_st["id"] and n2["alias"] == "工作记忆（短时）")

        # 用接口把「短时记忆容量」并回「工作记忆系统」，为删除测试准备 2 处出现位置
        api("POST", f"/api/maps/{map_id}/entity-merge", {"source_id": e_st["id"], "target_id": wm_eid, "collapse_same_group": True})
        check("并回后工作记忆系统恢复 2 处出现", next(e for e in entities_of(map_id) if e["name"] == "工作记忆系统")["occurrence_count"] == 2)

        # ============================================================ E. 删除：删一处另一处仍在 + 删本体预览
        page.click(f'#tree-root [data-open-map="{map_id}"]')
        page.wait_for_function("(id) => __ultimind.currentMapId === id && __ultimind.graph.nodes.filter(n => !n.auto_created).length === 15 && __ultimind.cy", arg=map_id, timeout=10000)
        page.wait_for_timeout(600)
        # 重新打开脑图会退出编辑模式；删除入口在编辑模式中
        page.keyboard.press("e")
        page.wait_for_function("() => __ultimind.editMode === true", timeout=4000)
        page.wait_for_timeout(350)
        tap_node(page, occ2_id)
        wait_detail_title(page, "工作记忆（短时）")
        page.wait_for_selector('#detail-content [data-action="delete-concept"]', timeout=4000)
        page.click('#detail-content [data-action="delete-concept"]')
        page.wait_for_selector("#dialog-modal:not(.hidden)", timeout=5000)
        del_dlg = page.inner_text("#dialog-modal")
        check("删除当前出现位置的预览说明本体与其他位置保留",
              "本体「工作记忆系统」与其他出现位置保留" in del_dlg and "撤销" in del_dlg, del_dlg.replace("\n", " ")[:180])
        page.screenshot(path=f"{OUT}/E9_delete_occurrence_preview.png")
        page.click("#dialog-confirm")
        page.wait_for_selector("#dialog-modal.hidden", state="attached", timeout=6000)
        page.wait_for_timeout(900)
        check("删除当前出现位置后提示已删除概念", "已删除概念「工作记忆（短时）」" in page.inner_text("#toast"), page.inner_text("#toast")[:70])
        wait_api(lambda: graph_api(map_id) if len(normal_nodes(graph_api(map_id))) == 14 else None)
        g = graph_api(map_id)
        e_wm = next(e for e in entities_of(map_id) if e["name"] == "工作记忆系统")
        check("删一处后另一处仍在、本体保留且只剩 1 处出现",
              len(normal_nodes(g)) == 14 and node_named(g, "工作记忆系统") is not None and node_named(g, "工作记忆（短时）") is None
              and e_wm["occurrence_count"] == 1, f"nodes={len(normal_nodes(g))} occ={e_wm['occurrence_count']}")
        pv = api("GET", f"/api/maps/{map_id}/entities/{wm_eid}/delete-preview")
        check("删除本体预览列出全部出现位置与影响范围",
              pv.get("occurrence_count") == 1 and (pv.get("entity") or {}).get("name") == "工作记忆系统"
              and "删除概念本体「工作记忆系统」将同时删除它的 1 个出现位置" in (pv.get("message") or "")
              and len(pv.get("occurrences") or []) == 1, (pv.get("message") or "")[:100])

        # 退出编辑模式，验证单出现位置概念详情（不再显示拆分按钮）
        page.keyboard.press("e")
        page.wait_for_function("() => __ultimind.editMode === false", timeout=4000)
        page.wait_for_timeout(300)
        tap_node(page, wm["id"])
        wait_detail_title(page, "工作记忆系统")
        detail = page.inner_text("#detail-content")
        check("仅剩一处出现位置时不再显示「拆分出现位置」",
              page.locator("#detail-content .entity-occ li").count() == 1 and "本图共 1 处出现" in detail
              and page.locator('#detail-content [data-action="split-entity"]').count() == 0)

        # ============================================================ F. 原文证据：未命中引文 / 关系证据
        # 工作记忆系统（已验证原文证据）
        check("编辑后概念仍保留原文证据与查看原文入口",
              QUOTE_WM in page.inner_text("#detail-content .detail-evidence")
              and page.locator("#detail-content .detail-evidence .evidence-link").count() == 1)

        # 自动化：引文不在原文 → 标为未在原文校验、来源降级为 AI 补充，定位时不高亮
        tap_node(page, auto["id"])
        wait_detail_title(page, "自动化")
        a_detail = page.inner_text("#detail-content")
        a_ev = page.inner_text("#detail-content .detail-evidence")
        check("未命中引文标为「未在原文校验」且来源降级为 AI 补充",
              QUOTE_BAD in a_ev and "未在原文校验" in a_ev and "查看原文" in a_ev
              and page.locator("#detail-content .detail-evidence .origin-tag.unverified").count() == 1
              and page.locator("#detail-content .origin-tag.ai").count() >= 1, a_ev.replace("\n", " | ")[:140])
        page.click("#detail-content .detail-evidence .evidence-link")
        page.wait_for_selector("#dialog-modal:not(.hidden)", timeout=5000)
        page.wait_for_timeout(200)
        check("未命中引文定位时提示未逐字命中并显示全文（无高亮）",
              "这段引文未在原文中逐字命中" in page.inner_text("#dialog-body")
              and page.locator("#evidence-mark").count() == 0
              and "认知负荷理论：工作记忆的边界如何塑造学习" in page.inner_text("#doc-source-view"))
        page.screenshot(path=f"{OUT}/E9_evidence_unverified.png")
        page.click("#dialog-confirm")
        page.wait_for_selector("#dialog-modal.hidden", state="attached", timeout=5000)
        page.wait_for_timeout(150)

        # 无证据的概念：提示为 AI 补充/推断，不显示查看原文
        tap_node(page, design["id"])
        wait_detail_title(page, "教学设计")
        d_detail = page.inner_text("#detail-content")
        check("无引文概念在原文证据节说明是 AI 补充/推断",
              "原文证据" in d_detail and "暂无已验证引文" in d_detail
              and "这是 AI 补充/推断的内容，没有直接对应的原文引文。" in d_detail
              and page.locator("#detail-content .detail-evidence .evidence-link").count() == 0)

        # 关系详情：来源标签与原文证据定位（跨组关系默认隐藏，从概念的相邻关系列表点开）
        tap_node(page, design["id"])
        wait_detail_title(page, "教学设计")
        page.wait_for_selector(f'#detail-content .rel-item[data-relation-id="{rel["id"]}"]', timeout=5000)
        page.click(f'#detail-content .rel-item[data-relation-id="{rel["id"]}"]')
        page.wait_for_function("() => { const k = document.querySelector('#detail-content .detail-kicker'); return k && k.textContent.includes('关系'); }", timeout=5000)
        page.wait_for_timeout(250)
        r_kicker = page.inner_text("#detail-content .detail-kicker")
        r_detail = page.inner_text("#detail-content")
        r_ev = page.inner_text("#detail-content .detail-evidence")
        check("关系详情标明来源为「原文」并展示原文证据",
              "关系" in r_kicker and "原文" in r_kicker and "原文证据" in r_detail and "1 条" in r_detail
              and QUOTE_REL in r_ev and "原文命中" in r_ev, f"{r_kicker} | {r_ev.replace(chr(10), ' | ')[:120]}")
        page.click("#detail-content .detail-evidence .evidence-link")
        page.wait_for_selector("#dialog-modal:not(.hidden)", timeout=5000)
        page.wait_for_timeout(250)
        rmark = page.locator("#doc-source-view mark#evidence-mark")
        check("关系证据同样可定位原文并高亮命中片段", rmark.count() == 1 and rmark.inner_text().strip() == QUOTE_REL,
              str(rmark.inner_text() if rmark.count() else ""))
        page.screenshot(path=f"{OUT}/E9_relation_evidence.png")
        page.click("#dialog-confirm")
        page.wait_for_selector("#dialog-modal.hidden", state="attached", timeout=5000)

        check("无控制台错误", len(errors) == 0, " || ".join(errors[:6]))
        if errors:
            for e in errors[:12]:
                print("ERR:", e, flush=True)
        browser.close()

    # 清理临时脑图
    api("DELETE", f"/api/maps/{created_map}?confirm=true")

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
