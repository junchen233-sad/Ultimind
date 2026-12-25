"""v0.10 e2e：问题图新结构（题干组 / 题干条件条目 / 小概念跳转与返回 / 推导步骤隐藏小概念 / 派生条件 / 专属思维链入口 / Z 键）。

依赖 8766 隔离测试服务（mock 模式）。自建临时问题图，结束时清理。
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
os.makedirs(OUT, exist_ok=True)
RESULTS = []
SUFFIX = str(int(time.time()))[-4:]

QUESTION_TEXT = "题目：求 lim_{x->0} sin x / x 的值。\n解法：利用单位圆面积与夹逼定理。\n答案：1。\n" * 3


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (f" :: {detail}" if detail else ""), flush=True)
    return bool(cond)


def api(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, method=method, data=data, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=40) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return {"_status": e.code, "_body": e.read().decode()}


def wait_api(pred, timeout=25.0, interval=0.15):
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


def tap_node(page, nid, wait=300):
    page.evaluate("(id) => { const el = __ultimind.cy.$id('n' + id); if (el.length) el.emit('tap'); }", nid)
    page.wait_for_timeout(wait)


def tap_edge(page, rid, wait=300):
    page.evaluate("(rid) => { const el = __ultimind.cy.$id('r' + rid); if (el.length) el.emit('tap'); }", rid)
    page.wait_for_timeout(wait)


def wait_detail_title(page, title, timeout=7000):
    page.wait_for_function(
        "(t) => { const el = document.querySelector('#detail-content .detail-title'); return el && el.textContent.trim() === t && !document.querySelector('#detail-content').classList.contains('hidden'); }",
        arg=title, timeout=timeout)
    page.wait_for_timeout(120)


def wait_toast(page, text, timeout=5000):
    try:
        page.wait_for_function(
            "(t) => { const el = document.querySelector('#toast'); return el && !el.classList.contains('hidden') && el.textContent.includes(t); }",
            arg=text, timeout=timeout)
        return True
    except Exception:
        return False


def disp(page, cid):
    return page.evaluate("(id) => { const el = __ultimind.cy.$id(id); return el.length ? el.style('display') : null; }", cid)


def cam(page):
    return page.evaluate("() => ({ zoom: __ultimind.cy.zoom(), pan: __ultimind.cy.pan() })")


def main():
    # ============================================================ A. 建图（接口）
    r = api("POST", "/api/imports/text", {
        "title": f"sinx比x的极限{SUFFIX}", "text": QUESTION_TEXT, "new_map_title": f"新结构问题图{SUFFIX}",
        "graph_type": "question",
        "learner_profile": {"known": "知道极限与三角函数", "goal": "理解", "detail": "标准", "stage": "高中"},
    })
    imp_id = r.get("import_id")
    qmap = r.get("map_id")
    bundle = wait_api(lambda: (lambda b: b if b.get("status") in ("awaiting_review", "failed") else None)(api("GET", f"/api/imports/{imp_id}")))
    created = []
    try:
        check("新问题图抽取完成进入审阅（18 个概念，含题干组 / 条件）",
              bool(bundle) and bundle.get("status") == "awaiting_review" and len(bundle.get("concepts") or []) == 18,
              str(bundle and bundle.get("status")))
        res = api("POST", f"/api/imports/{imp_id}/confirm", {"concepts": bundle["concepts"], "relations": bundle["relations"]})
        check("新问题图确认入库成功", bool(res.get("map_id")), str(res)[:160])
        created.append(qmap)

        g = api("GET", f"/api/maps/{qmap}/graph")
        nodes, edges = g["nodes"], g["edges"]
        sg = next(n for n in nodes if n["node_kind"] == "stem_group")
        qn = next(n for n in nodes if n["node_kind"] == "question")
        ans = next(n for n in nodes if n["node_kind"] == "answer")
        hidden = sorted([n for n in nodes if n["node_kind"] == "condition" and n["display"] == "hidden"], key=lambda n: n["id"])
        derived = next(n for n in nodes if n["node_kind"] == "condition" and n["display"] == "normal")
        steps = [n for n in nodes if n["node_kind"] == "step"]
        step_by_name = {n["name"]: n for n in steps}
        smalls = [n for n in nodes if n["display"] == "small"]
        small_ids = {n["id"] for n in smalls}
        hidden_by_name = {n["name"]: n for n in hidden}
        c1, c2 = hidden_by_name["x→0"], hidden_by_name["x 用弧度制度量"]

        def es(t):
            return [e for e in edges if e["type"] == t]

        def smalls_of(step_id):
            return [e["target"] for e in es("step_uses") if e["source"] == step_id and e["target"] in small_ids]

        step1 = step_by_name["识别 0/0 未定式"]
        step2 = step_by_name["应用夹逼不等式"]
        step3 = step_by_name["取极限得 1"]
        dstep = step_by_name["单位圆推导夹逼不等式"]

        check("节点结构：22 节点（18 正常 + 4 条件小概念），含 1 题干组 / 2 隐藏条件 / 1 可见派生条件",
              len(nodes) == 22 and sum(1 for n in nodes if not n.get("auto_created")) == 18
              and len(smalls) == 4 and len(hidden) == 2 and derived["name"] == "几何夹逼不等式"
              and len(steps) == 4 and sum(1 for n in nodes if n["node_kind"] == "concept") == 8,
              f"nodes={len(nodes)} smalls={len(smalls)} steps={len(steps)}")
        cq = es("contains_question")
        hs = es("has_step")
        sn = es("step_next")
        check("边缘结构：题干组→包含小问→问题→关键步骤只连第一步；答案用下一步骤接在链尾；无 has_answer",
              len(cq) == 1 and cq[0]["source"] == sg["id"] and cq[0]["target"] == qn["id"]
              and len(hs) == 1 and hs[0]["source"] == qn["id"] and hs[0]["target"] == step1["id"]
              and len(es("has_answer")) == 0
              and len(sn) == 3
              and any(e["source"] == step1["id"] and e["target"] == step2["id"] and e["type"] == "step_next" for e in sn)
              and any(e["source"] == step2["id"] and e["target"] == step3["id"] for e in sn)
              and any(e["source"] == step3["id"] and e["target"] == ans["id"] for e in sn)
              and not any(e["source"] == qn["id"] and e["target"] == ans["id"] for e in edges),
              f"cq={len(cq)} hs={len(hs)} sn={len(sn)}")
        dr = es("derives")
        check("推导关系：2 条 derives 从两个隐藏题干条件指向可见派生条件",
              len(dr) == 2 and {(e["source"], e["target"]) for e in dr} == {(c1["id"], derived["id"]), (c2["id"], derived["id"])},
              str([(e["source"], e["target"]) for e in dr]))
        check("步骤用到：主步骤连可见条件小概念，应用夹逼不等式连派生条件，推导步骤连 2 个隐藏小概念与派生条件",
              len(smalls_of(step1["id"])) == 1 and smalls_of(step1["id"])[0] in small_ids
              and any(e["type"] == "step_uses" and e["source"] == step2["id"] and e["target"] == derived["id"] for e in edges)
              and len(smalls_of(step3["id"])) == 1
              and len(smalls_of(dstep["id"])) == 2
              and any(e["type"] == "step_uses" and e["source"] == dstep["id"] and e["target"] == derived["id"] for e in edges),
              f"step1={smalls_of(step1['id'])} step3={smalls_of(step3['id'])} dstep={smalls_of(dstep['id'])}")
        check("小概念自动键：主步骤旁 qs:、推导步骤旁 qh:",
              all(str(n["auto_key"]).startswith("qs:") for n in smalls if n["id"] in smalls_of(step1["id"]) + smalls_of(step3["id"]))
              and all(str(n["auto_key"]).startswith("qh:") for n in smalls if n["id"] in smalls_of(dstep["id"]))
              and any(n["id"] in smalls_of(step1["id"]) and n["name"] == "x→0" and n["entity_id"] == c1["entity_id"] for n in smalls),
              str([(n["id"], n["auto_key"]) for n in smalls]))
        check("题干条件及其小概念都标注所属题干组 stem_group_id",
              all(n.get("stem_group_id") == sg["id"] for n in hidden + smalls),
              str([(n["id"], n.get("stem_group_id")) for n in hidden + smalls]))
        sg_detail = api("GET", f"/api/concepts/{sg['id']}")
        check("题干组详情：完整题干 + 2 条条件条目（各带推导关系），不混入通用相关概念",
              len(sg_detail.get("conditions") or []) == 2
              and {c["id"] for c in sg_detail["conditions"]} == {c1["id"], c2["id"]}
              and all(any(x["type"] == "derives" for x in c["relations"]) for c in sg_detail["conditions"])
              and sg_detail.get("related") == [],
              json.dumps(sg_detail.get("conditions"), ensure_ascii=False)[:200])
        small_detail = api("GET", f"/api/concepts/{smalls[0]['id']}")
        check("小概念详情返回 stem_group_id（点击跳转题干组用）", small_detail.get("stem_group_id") == sg["id"],
              str(small_detail.get("stem_group_id")))

        with sync_playwright() as p:
            browser = p.chromium.launch()
            context = browser.new_context(viewport={"width": 1440, "height": 900}, device_scale_factor=1)
            page = context.new_page()
            errors = []
            page.on("console", lambda m: errors.append(f"console.{m.type}: {m.text}") if (m.type == "error" and "Failed to load resource" not in m.text) else None)
            page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))

            try:
                page.goto(BASE, wait_until="domcontentloaded")
                page.wait_for_function("() => window.__ultimind && __ultimind.meta && __ultimind.tree && __ultimind.tree.maps", timeout=10000)
                page.wait_for_selector(f'#tree-root [data-open-map="{qmap}"]', timeout=8000)
                page.evaluate("(id) => document.querySelector('#tree-root [data-open-map=\"' + id + '\"]').click()", qmap)
                page.wait_for_function(
                    "(id) => __ultimind.currentMapId === id && __ultimind.cy && __ultimind.layout && __ultimind.layout.mode === 'question-dag'",
                    arg=qmap, timeout=12000)
                page.wait_for_timeout(900)

                # ============================================================ B. 画布：题干组 / 直线步骤链 / 隐藏小概念 / 图例
                info = page.evaluate("""(o) => {
                  const cy = __ultimind.cy, L = __ultimind.layout;
                  const sg = cy.$id('n' + o.sg);
                  const qn = cy.$id('n' + o.qn);
                  const ans = cy.$id('n' + o.ans);
                  const st = o.steps.map(id => { const e = cy.$id('n' + id); return { id, x: e.position('x'), y: e.position('y') }; });
                  const sm = o.smalls.map(id => { const e = cy.$id('n' + id); return { id, len: e.length, display: e.style('display'), hidden: e.hasClass('hidden-small'), small: e.hasClass('small') }; });
                  const labels = {};
                  o.edgeIds.forEach(id => { const e = cy.$id('r' + id); labels[id] = e.length ? e.data('label') : null; });
                  return {
                    mode: L.mode,
                    sgShape: sg.length ? sg.style('shape') : null,
                    sgW: sg.length ? parseFloat(sg.style('width')) : null,
                    sgH: sg.length ? parseFloat(sg.style('height')) : null,
                    sgCls: sg.length ? sg.hasClass('q-stem_group') : false,
                    sgPos: sg.length ? { x: sg.position('x'), y: sg.position('y') } : null,
                    qPos: qn.length ? { x: qn.position('x'), y: qn.position('y') } : null,
                    ansPos: ans.length ? { x: ans.position('x'), y: ans.position('y') } : null,
                    stepPos: st,
                    hiddenCondInCy: o.hiddenConds.filter(id => cy.$id('n' + id).length > 0).length,
                    derivedCls: cy.$id('n' + o.derived).hasClass('q-condition'),
                    derivedPos: (() => { const e = cy.$id('n' + o.derived); return e.length ? { x: e.position('x'), y: e.position('y') } : null; })(),
                    smalls: sm,
                    labels,
                    legendText: (document.querySelector('#legend-list') || {}).innerText || '',
                  };
                }""", {
                    "sg": sg["id"], "qn": qn["id"], "ans": ans["id"], "derived": derived["id"],
                    "steps": [step1["id"], step2["id"], step3["id"]],
                    "smalls": [n["id"] for n in smalls],
                    "hiddenConds": [c1["id"], c2["id"]],
                    "edgeIds": [e["id"] for e in cq + sn + [x for x in edges if x["type"] == "step_uses"][:1]],
                })
                check("画布布局：问题分层布局；题干组为圆形（ellipse 118×118）、位于最左",
                      info["mode"] == "question-dag" and info["sgShape"] == "ellipse"
                      and info["sgW"] == 118 and info["sgH"] == 118 and info["sgCls"]
                      and info["sgPos"]["x"] < info["qPos"]["x"],
                      json.dumps({k: info[k] for k in ("sgShape", "sgW", "sgH", "sgCls", "sgPos", "qPos")}, ensure_ascii=False))
                sp = info["stepPos"]
                check("画布布局：主步骤沿直线横向展开，答案在最右端",
                      sp[0]["x"] < sp[1]["x"] < sp[2]["x"] < info["ansPos"]["x"]
                      and abs(sp[0]["y"] - sp[1]["y"]) < 0.5 and abs(sp[1]["y"] - sp[2]["y"]) < 0.5
                      and abs(sp[2]["y"] - info["ansPos"]["y"]) < 0.5
                      and info["derivedPos"] and info["derivedPos"]["y"] > sp[1]["y"] + 40,
                      json.dumps({"steps": sp, "ans": info["ansPos"], "derived": info["derivedPos"]}, ensure_ascii=False))
                check("隐藏题干条件不画在画布上；派生条件作为可见条件节点",
                      info["hiddenCondInCy"] == 0 and info["derivedCls"] is True,
                      f"hiddenInCy={info['hiddenCondInCy']} derivedCls={info['derivedCls']}")
                sm_by_id = {x["id"]: x for x in info["smalls"]}
                main_smalls = smalls_of(step1["id"]) + smalls_of(step3["id"])
                hid_smalls = smalls_of(dstep["id"])
                check("主步骤旁的条件小概念默认可见；推导步骤旁的小概念默认隐藏",
                      all(sm_by_id[i]["len"] == 1 and sm_by_id[i]["display"] != "none" and not sm_by_id[i]["hidden"] and sm_by_id[i]["small"] for i in main_smalls)
                      and all(sm_by_id[i]["len"] == 1 and sm_by_id[i]["display"] == "none" and sm_by_id[i]["hidden"] and sm_by_id[i]["small"] for i in hid_smalls),
                      json.dumps(info["smalls"], ensure_ascii=False))
                first_uses = next(e for e in edges if e["type"] == "step_uses")
                labels = {int(k): v for k, v in info["labels"].items()}
                check("画布关系标签：step_uses 在问题图显示「用到条件」、contains_question 显示「包含小问」、step_next 显示「下一步」",
                      labels.get(first_uses["id"]) == "用到条件"
                      and labels.get(cq[0]["id"]) == "包含小问"
                      and labels.get(sn[0]["id"]) == "下一步"
                      and "用到条件" in info["legendText"] and "用到知识" not in info["legendText"],
                      json.dumps({"uses": labels.get(first_uses["id"]), "cq": labels.get(cq[0]["id"]), "legend": info["legendText"][:120]}, ensure_ascii=False))

                # ============================================================ C. 题干组详情：完整题干 + 条件条目 + 推导入口
                tap_node(page, sg["id"])
                wait_detail_title(page, sg["name"])
                sd = page.evaluate("""() => {
                  const root = document.querySelector('#detail-content');
                  const sec = root.querySelector('[data-section="stem-conditions"]');
                  const full = root.querySelector('.detail-fulltext');
                  return {
                    title: (root.querySelector('.detail-title') || {}).textContent || '',
                    full: full ? full.textContent : '',
                    hasSec: !!sec,
                    entries: sec ? [...sec.querySelectorAll('.condition-entry')].map(el => ({
                      id: Number(el.dataset.conditionId),
                      text: (el.querySelector('.condition-text') || {}).textContent || '',
                      rels: [...el.querySelectorAll('.condition-rel')].map(b => b.textContent.trim()),
                      relIds: [...el.querySelectorAll('.condition-rel')].map(b => Number(b.dataset.relationId)),
                    })) : [],
                  };
                }""")
                check("题干组详情：展示完整题干，并列出「相关概念 · 题干条件」2 条文本条目",
                      sd["hasSec"] and "求极限 lim(x→0) sin x / x" in sd["full"]
                      and len(sd["entries"]) == 2
                      and {e["id"] for e in sd["entries"]} == {c1["id"], c2["id"]}
                      and any("x→0" in e["text"] for e in sd["entries"])
                      and any("弧度" in e["text"] for e in sd["entries"]),
                      json.dumps(sd, ensure_ascii=False)[:260])
                check("题干条件条目：每条给出「推出 几何夹逼不等式 · 推导」思维链入口",
                      all(any("推出" in r and "几何夹逼不等式" in r and "推导" in r for r in e["rels"]) for e in sd["entries"])
                      and all(len(e["relIds"]) == 1 for e in sd["entries"]),
                      json.dumps([(e["text"], e["rels"], e["relIds"]) for e in sd["entries"]], ensure_ascii=False))
                page.screenshot(path=f"{OUT}/V10_stem_group_detail.png")

                # 从条件条目点开「推导」关系 → 专属思维链入口
                derives_c1 = next(e for e in dr if e["source"] == c1["id"])
                page.click(f'#detail-content .condition-entry[data-condition-id="{c1["id"]}"] .condition-rel')
                page.wait_for_function("(rid) => __ultimind.selected && __ultimind.selected.kind === 'edge' && __ultimind.selected.id === rid", arg=derives_c1["id"], timeout=6000)
                page.wait_for_selector("#detail-content .rel-title", timeout=6000)
                page.wait_for_timeout(250)
                rel_info = page.evaluate("""() => {
                  const root = document.querySelector('#detail-content');
                  const chip = root.querySelector('.rel-title .type-chip');
                  return {
                    title: (root.querySelector('.rel-title') || {}).innerText || '',
                    chip: chip ? chip.textContent.trim() : '',
                    hasShow: !!root.querySelector('[data-action="show-chain"]'),
                    chainIdle: (document.querySelector('#chain-section') || {}).innerText || '',
                  };
                }""")
                check("条件条目点开推导关系：关系详情类型为「推导」、两端为条件，未缓存时等待按钮",
                      "推导" in rel_info["chip"] and c1["name"] in rel_info["title"] and "几何夹逼不等式" in rel_info["title"]
                      and rel_info["hasShow"] and "点击上方按钮后才会生成思维链" in rel_info["chainIdle"],
                      json.dumps(rel_info, ensure_ascii=False)[:220])
                page.click('#detail-content [data-action="show-chain"]')
                page.wait_for_selector("#chain-section .chain-caveat", timeout=10000)
                page.wait_for_timeout(300)
                chain_txt = page.evaluate("() => document.querySelector('#chain-section').innerText")
                cached_note = page.evaluate("() => (document.querySelector('#chain-section .cached-note') || {}).textContent || ''")
                check("推导关系可生成专属思维链（gist / 步骤 / 边界）",
                      "推导" in chain_txt and "边界" in chain_txt and "新生成" in cached_note,
                      f"{cached_note} | {chain_txt[:120]}")
                # 返回按钮回到题干组详情
                back_vis = page.is_visible("#detail-back")
                page.click("#detail-back")
                wait_detail_title(page, sg["name"])
                back_ok = page.evaluate("(id) => __ultimind.selected && __ultimind.selected.kind === 'node' && __ultimind.selected.id === id", sg["id"])
                check("从关系详情返回题干组：侧栏返回按钮可用并回到题干组条件条目", back_vis and bool(back_ok),
                      f"back={back_vis} selected={back_ok}")

                # ============================================================ D. 小概念点击跳转题干条件 + 返回原步骤 / 镜头
                tap_node(page, step1["id"])
                wait_detail_title(page, step1["name"])
                cam_before = cam(page)
                small_step1 = smalls_of(step1["id"])[0]
                tap_node(page, small_step1, wait=200)
                wait_detail_title(page, sg["name"])
                page.wait_for_function(
                    "(args) => { const el = document.querySelector('#detail-content .condition-entry[data-condition-id=\"' + args[1] + '\"]'); return !!el && el.classList.contains('highlight'); }",
                    arg=[sg["id"], c1["id"]], timeout=6000)
                page.wait_for_timeout(650)
                jump_info = page.evaluate("""(cid) => {
                  const panel = document.querySelector('#detail-panel');
                  const entry = document.querySelector('#detail-content .condition-entry[data-condition-id="' + cid + '"]');
                  const pr = panel.getBoundingClientRect(), er = entry.getBoundingClientRect();
                  const back = document.querySelector('#detail-back');
                  return {
                    title: (document.querySelector('#detail-content .detail-title') || {}).textContent || '',
                    highlighted: entry.classList.contains('highlight'),
                    inView: er.bottom > pr.top && er.top < pr.bottom,
                    scrollTop: panel.scrollTop,
                    backVisible: !!back && !back.classList.contains('hidden') && !back.disabled,
                  };
                }""", c1["id"])
                check("点击主步骤旁小概念：打开题干组详情、滚动并高亮对应条件条目，顶部显示返回按钮",
                      "求极限 sin x/x" in jump_info["title"] and jump_info["highlighted"] and jump_info["inView"] and jump_info["backVisible"],
                      json.dumps(jump_info, ensure_ascii=False))
                page.screenshot(path=f"{OUT}/V10_small_jump_condition.png")
                page.click("#detail-back")
                wait_detail_title(page, step1["name"])
                cam_after = cam(page)
                check("侧栏返回：回到跳转前选中的步骤，选中态与镜头位置保留",
                      page.evaluate("(id) => __ultimind.selected && __ultimind.selected.kind === 'node' && __ultimind.selected.id === id", step1["id"])
                      and abs(cam_before["zoom"] - cam_after["zoom"]) < 0.03
                      and abs(cam_before["pan"]["x"] - cam_after["pan"]["x"]) < 2 and abs(cam_before["pan"]["y"] - cam_after["pan"]["y"]) < 2,
                      json.dumps({"before": cam_before, "after": cam_after})[:200])
                # 同一条件被多个主步骤使用时，各自小概念跳到同一条目（DEC-41）
                tap_node(page, step3["id"])
                wait_detail_title(page, step3["name"])
                tap_node(page, smalls_of(step3["id"])[0], wait=200)
                wait_detail_title(page, sg["name"])
                page.wait_for_function(
                    "(args) => { const el = document.querySelector('#detail-content .condition-entry[data-condition-id=\"' + args[1] + '\"]'); return el && el.classList.contains('highlight') && (document.querySelector('#detail-content .detail-title') || {}).textContent.includes(args[0]); }",
                    arg=[sg["name"], c1["id"]], timeout=6000)
                second_jump = page.evaluate("(cid) => { const el = document.querySelector('#detail-content .condition-entry[data-condition-id=\"' + cid + '\"]'); return !!(el && el.classList.contains('highlight')); }", c1["id"])
                check("第二处主步骤小概念（同条件）跳到同一题干条件条目", second_jump)
                page.click("#detail-back")
                wait_detail_title(page, step3["name"])

                # ============================================================ E. 推导步骤：点击显示隐藏小概念与连线；取消选中隐藏
                hid_small_edge_ids = [e["id"] for e in edges if e["type"] == "step_uses" and e["source"] == dstep["id"] and e["target"] in set(hid_smalls)]
                before_disp = [disp(page, f"n{i}") for i in hid_smalls] + [disp(page, f"r{i}") for i in hid_small_edge_ids]
                tap_node(page, dstep["id"])
                wait_detail_title(page, dstep["name"])
                page.wait_for_timeout(300)
                reveal_info = page.evaluate("""(o) => {
                  const cy = __ultimind.cy;
                  const sm = o.smalls.map(id => { const e = cy.$id('n' + id); return { id, display: e.style('display'), reveal: e.hasClass('reveal') }; });
                  const ed = o.edges.map(id => { const e = cy.$id('r' + id); return { id, display: e.style('display'), reveal: e.hasClass('reveal') }; });
                  const root = document.querySelector('#detail-content');
                  const titles = [...root.querySelectorAll('.rel-section-head span')].map(s => s.textContent.trim());
                  const heads = [...root.querySelectorAll('.rel-section')].map(s => s.innerText);
                  return { sm, ed, titles, usesSection: heads.find(t => t.includes('x→0') && t.includes('弧度')) || '' };
                }""", {"smalls": hid_smalls, "edges": hid_small_edge_ids})
                check("点击推导步骤：默认隐藏的 2 个条件小概念及其连线显示（reveal）",
                      all(d == "none" for d in before_disp)
                      and all(x["display"] != "none" and x["reveal"] for x in reveal_info["sm"])
                      and all(x["display"] != "none" and x["reveal"] for x in reveal_info["ed"]),
                      json.dumps({"before": before_disp, "reveal": reveal_info}, ensure_ascii=False)[:260])
                check("推导步骤详情：相邻概念按「用到的条件」分组列出两个题干条件与派生条件",
                      "用到的条件" in reveal_info["titles"] and "x→0" in reveal_info["usesSection"]
                      and "弧度" in reveal_info["usesSection"] and "几何夹逼不等式" in reveal_info["usesSection"],
                      json.dumps({"titles": reveal_info["titles"], "sec": reveal_info["usesSection"][:120]}, ensure_ascii=False))
                page.screenshot(path=f"{OUT}/V10_derived_step_reveal.png")
                # 点画布空白取消选中 → 隐藏小概念重新隐藏
                page.evaluate("() => { __ultimind.cy.emit('tap'); }")
                page.wait_for_timeout(350)
                after_clear = page.evaluate("""(o) => ({
                  sel: __ultimind.selected || null,
                  sm: o.smalls.map(id => { const e = __ultimind.cy.$id('n' + id); return { id, display: e.style('display'), reveal: e.hasClass('reveal') }; }),
                  ed: o.edges.map(id => { const e = __ultimind.cy.$id('r' + id); return { id, display: e.style('display'), reveal: e.hasClass('reveal') }; }),
                })""", {"smalls": hid_smalls, "edges": hid_small_edge_ids})
                check("取消选中（点空白）后隐藏小概念与连线恢复隐藏",
                      after_clear["sel"] is None
                      and all(x["display"] == "none" and not x["reveal"] for x in after_clear["sm"])
                      and all(x["display"] == "none" and not x["reveal"] for x in after_clear["ed"]),
                      json.dumps(after_clear, ensure_ascii=False)[:240])

                # ============================================================ F. Z 键生成思维链 / 无选中提示 / 有缓存自动显示
                page.keyboard.press("z")
                z_toast = wait_toast(page, "先选中一条关系")
                check("未选中关系按 Z：提示先选中关系", z_toast)
                page.wait_for_timeout(2600)

                # 小概念与步骤连线（step_uses）点开条件与步骤思维链；关系详情显示「用到条件」
                uses_step1 = next(e for e in edges if e["type"] == "step_uses" and e["source"] == step1["id"] and e["target"] in small_ids)
                tap_edge(page, uses_step1["id"])
                page.wait_for_function("(rid) => __ultimind.selected && __ultimind.selected.kind === 'edge' && __ultimind.selected.id === rid", arg=uses_step1["id"], timeout=6000)
                page.wait_for_selector("#detail-content .rel-title", timeout=6000)
                page.wait_for_timeout(200)
                u_info = page.evaluate("""() => {
                  const root = document.querySelector('#detail-content');
                  return {
                    chip: (root.querySelector('.rel-title .type-chip') || {}).textContent || '',
                    title: (root.querySelector('.rel-title') || {}).innerText || '',
                    hasShow: !!root.querySelector('[data-action="show-chain"]'),
                  };
                }""")
                check("小概念与步骤连线：关系类型显示「用到条件」，未缓存时等按钮/Z 生成",
                      "用到条件" in u_info["chip"] and "识别 0/0 未定式" in u_info["title"] and "x→0" in u_info["title"] and u_info["hasShow"],
                      json.dumps(u_info, ensure_ascii=False)[:200])
                page.keyboard.press("z")
                page.wait_for_selector("#chain-section .chain-caveat", timeout=10000)
                page.wait_for_timeout(350)
                z_info = page.evaluate("""() => {
                  const root = document.querySelector('#chain-section');
                  return {
                    note: (root.querySelector('.cached-note') || {}).textContent || '',
                    text: root.innerText,
                    steps: root.querySelectorAll('.step-body').length,
                    hasCached: !!root.querySelector('.cached-note'),
                    gist: (root.querySelector('.chain-gist') || {}).textContent || '',
                  };
                }""")
                rel_api = wait_api(lambda: (lambda x: x if x.get("has_chain") else None)(api("GET", f"/api/relations/{uses_step1['id']}")), timeout=5)
                check("按 Z 等同生成思维链按钮：流式生成并显示新生成结果、写入缓存",
                      "新生成" in z_info["note"] and z_info["steps"] >= 3 and bool(rel_api),
                      json.dumps({"note": z_info["note"], "steps": z_info["steps"], "has_chain": bool(rel_api)}, ensure_ascii=False))
                page.screenshot(path=f"{OUT}/V10_z_chain.png")

                # 选中别的边再选回：有缓存自动显示，不再等按钮
                tap_edge(page, cq[0]["id"])
                page.wait_for_function("(rid) => __ultimind.selected && __ultimind.selected.kind === 'edge' && __ultimind.selected.id === rid", arg=cq[0]["id"], timeout=6000)
                page.wait_for_timeout(250)
                tap_edge(page, uses_step1["id"])
                page.wait_for_selector("#chain-section .chain-caveat", timeout=8000)
                page.wait_for_function("() => { const el = document.querySelector('#chain-section .cached-note'); return !!el && el.textContent.includes('已缓存'); }", timeout=6000)
                auto_info = page.evaluate("""() => ({
                  note: (document.querySelector('#chain-section .cached-note') || {}).textContent || '',
                  showBtn: !!document.querySelector('#detail-content [data-action="show-chain"]'),
                  regenBtn: !!document.querySelector('#detail-content [data-action="regen-chain"]'),
                })""")
                check("再次选中已缓存关系：思维链自动显示「已缓存」，按钮为重新生成",
                      "已缓存" in auto_info["note"] and not auto_info["showBtn"] and auto_info["regenBtn"],
                      json.dumps(auto_info, ensure_ascii=False))

                page.screenshot(path=f"{OUT}/V10_question_structure.png")
                check("页面无控制台 / JS 报错", len(errors) == 0, " || ".join(errors[:4]))
            except Exception:
                traceback.print_exc()
                RESULTS.append(("脚本异常中断", False))
            finally:
                browser.close()
    finally:
        for mid in created:
            api("DELETE", f"/api/maps/{mid}?confirm=true")

    failed = [n for n, ok in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} passed", flush=True)
    if failed:
        print("FAILED:", failed, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        traceback.print_exc()
        sys.exit(2)
