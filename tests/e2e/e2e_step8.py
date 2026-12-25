"""阶段 8 e2e（v0.6 Phase 4）：导入分类确认与改类型、混合资料提示、学习者参数、
问题图附带解题、审阅徽标/证据/警告、入库、文档库待确认类型、简介页改类型与降级提示、学习者参数编辑。

依赖 8766 隔离测试服务（mock 模式）。本段自建临时脑图，结束时清理（资料保留在文档库）。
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
COURSE_FILE = os.path.join(ROOT, "samples", "eval", "course", "一次函数.txt")
QUESTION_FILE = os.path.join(ROOT, "samples", "eval", "question", "求极限sinx比x.txt")
os.makedirs(OUT, exist_ok=True)
RESULTS = []
SUFFIX = str(int(time.time()))[-4:]

COURSE_LEGEND = ["precedes", "requires", "causal", "derives", "is_a", "part_of", "opposes", "institutional"]
QUESTION_LEGEND = ["requires", "has_answer", "has_step", "contains_question", "step_next", "step_uses", "causal", "derives", "is_a", "part_of", "opposes"]
KNOWLEDGE_LEGEND = ["causal", "derives", "is_a", "part_of", "opposes", "institutional"]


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


def find_map(title):
    return next((m for m in api("GET", "/api/tree").get("maps", []) if m["title"] == title), None)


def wait_review(page):
    page.wait_for_selector("#review-view:not(.hidden)", timeout=25000)
    page.wait_for_timeout(250)


def confirm_review(page):
    page.click("#review-confirm")
    page.wait_for_selector("#review-view.hidden", state="attached", timeout=25000)
    page.wait_for_timeout(1000)


def open_import_new(page, *, map_title, doc_title, text):
    page.click("#btn-import")
    page.wait_for_selector("#import-modal:not(.hidden)", timeout=5000)
    page.check("#import-dest-new")
    page.fill("#import-new-map-title", map_title)
    page.fill("#import-name", doc_title)
    page.fill("#import-text", text)
    page.click("#import-submit")
    page.wait_for_selector("#import-classify:not(.hidden)", timeout=10000)
    page.wait_for_timeout(180)


def legend_types(page):
    return page.evaluate("() => [...document.querySelectorAll('#legend-list .legend-item')].map((li) => li.dataset.type)")


def main():
    with open(COURSE_FILE, "r", encoding="utf-8") as fh:
        course_text = fh.read()
    with open(QUESTION_FILE, "r", encoding="utf-8") as fh:
        question_text = fh.read()
    mixed_text = course_text + (
        "\n\n课后作业题：求一次函数 y = 2x + 3 与 y 轴的交点坐标，并计算当 x = 4 时 y 的值。\n"
        "参考答案：交点 (0, 3)，y = 11。\n解答过程：令 x = 0 得 y = 3；代入 x = 4 得 y = 11。\n"
    )
    created_maps = []

    with sync_playwright() as p:
        browser = p.chromium.launch()
        context = browser.new_context(viewport={"width": 1440, "height": 900}, device_scale_factor=1)
        page = context.new_page()
        errors = []
        page.on("console", lambda m: errors.append(f"console.{m.type}: {m.text}") if (m.type == "error" and "Failed to load resource" not in m.text) else None)
        page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))

        page.goto(BASE, wait_until="domcontentloaded")
        page.wait_for_function("() => window.__ultimind && __ultimind.meta && __ultimind.tree && __ultimind.tree.maps", timeout=10000)
        page.wait_for_timeout(500)

        # ============================================================ A. 课程：分类确认 / 改类型 / known 必填 / 学习者参数
        course_map_title = f"一次函数课程{SUFFIX}"
        course_doc_title = f"一次函数讲义{SUFFIX}"
        open_import_new(page, map_title=course_map_title, doc_title=course_doc_title, text=course_text)

        cards = page.locator("#import-type-options .classify-option").all_inner_texts()
        check("识别后展示三张类型卡片（知识点 / 课程 / 问题）",
              len(cards) == 3 and all(any(k in c for c in cards) for k in ["知识点", "课程", "问题"]), str([c.split("\n")[0] for c in cards]))
        check("默认选中自动识别建议的类型（课程）",
              page.eval_on_selector('input[name="import-type"]:checked', "el => el.value") == "course")
        check("自动识别建议在课程卡片上标出", "（自动识别建议）" in page.inner_text("#import-type-options"))
        note = page.inner_text("#import-classify-note")
        check("分类说明写明自动识别结果与置信度", "自动识别为「课程」" in note and "置信度" in note, note)
        ev_txt = page.inner_text("#import-type-evidence")
        check("识别依据展示判断依据 / 置信度 / 原文依据", all(k in ev_txt for k in ["判断依据", "置信度", "规则识别", "原文依据"]), ev_txt.replace("\n", " | ")[:160])
        ev_items = page.locator("#import-type-evidence .evidence-item").count()
        check("识别依据列出原文引文", ev_items >= 1 and bool(page.inner_text("#import-type-evidence .evidence-quote").strip()), f"count={ev_items}")
        check("识别后展开学习者参数与高级上限，问题必填标记默认隐藏",
              page.is_visible("#import-learner") and page.is_hidden("#import-known-required"))
        check("识别后主按钮改为「按以上设置开始生成」", page.inner_text("#import-submit").strip() == "按以上设置开始生成", page.inner_text("#import-submit"))
        page.screenshot(path=f"{OUT}/E8_import_classify.png")

        # 改类型：课程 → 问题
        page.check('input[name="import-type"][value="question"]')
        page.wait_for_timeout(180)
        note2 = page.inner_text("#import-classify-note")
        check("改类型后说明改为「已改为」并保留自动识别建议",
              "已改为「问题」" in note2 and "自动识别建议：课程" in note2, note2)
        check("改选问题后显示「已有知识」必填标记",
              page.is_visible("#import-known-required")
              and page.eval_on_selector('input[name="import-type"]:checked', "el => el.value") == "question"
              and page.locator("#import-type-options .classify-option.on input").get_attribute("value") == "question")
        # 问题类型不填已有知识：阻止提交
        page.click("#import-submit")
        page.wait_for_timeout(250)
        err = page.inner_text("#import-error")
        check("问题类型未填「已有知识」时阻止提交并提示",
              page.is_visible("#import-error") and "问题类型需要填写「已有知识」" in err and page.is_visible("#import-modal")
              and page.is_hidden("#review-view"), err)
        # 改回课程
        page.check('input[name="import-type"][value="course"]')
        page.wait_for_timeout(180)
        check("改回课程后恢复自动识别说明并隐藏错误提示",
              "自动识别为「课程」" in page.inner_text("#import-classify-note") and page.is_hidden("#import-error"))

        # 学习者参数
        page.fill("#import-known", "只学过一元一次方程，没接触过坐标系")
        page.select_option("#import-goal", "掌握")
        page.select_option("#import-detail", "详细")
        page.select_option("#import-stage", "初中")
        page.fill("#import-methods", "只用初等数学")
        page.screenshot(path=f"{OUT}/E8_import_learner.png")
        page.click("#import-submit")
        wait_review(page)

        meta_txt = page.inner_text("#review-meta")
        check("审阅页说明图类型为课程（自动识别）", "图类型：课程（自动识别）" in meta_txt and f"目标脑图：{course_map_title}" in meta_txt, meta_txt.replace("\n", " ")[:160])
        info_txt = page.inner_text("#review-type-info")
        check("审阅页展示识别依据（判断依据 / 置信度 / 原文依据）",
              all(k in info_txt for k in ["识别依据", "判断依据", "置信度", "原文依据"]), info_txt.replace("\n", " | ")[:200])
        check("审阅页回显学习者参数",
              all(k in info_txt for k in ["学习者参数", "已有知识：只学过一元一次方程，没接触过坐标系", "目标：掌握", "详细程度：详细", "允许方法：只用初等数学", "学段：初中"]),
              info_txt.replace("\n", " | ")[:260])
        check("审阅页课程结构摘要为主干 6 · 侧枝 6（弱基础侧枝更多）",
              "结构摘要" in info_txt and "主干 6 个 · 侧枝 6 个" in info_txt, info_txt.replace("\n", " | ")[-160:])
        check("审阅列表标出 6 个主干、6 个侧枝与 AI 补充来源",
              page.locator("#review-concepts .review-item").count() == 12
              and page.locator("#review-concepts .kind-badge.trunk").count() == 6
              and page.locator("#review-concepts .kind-badge.branch").count() == 6
              and page.locator("#review-concepts .review-origin .origin-tag.ai").count() == 12)
        sel_txt = page.inner_text("#review-selection")
        check("审阅底部汇总带课程主干/侧枝计数", "将入库 12 个概念" in sel_txt and "（主干 6 · 侧枝 6）" in sel_txt, sel_txt)
        warn_txt = page.text_content("#review-warnings") or ""
        check("审阅页显示全局整合警告（3 个主题分组）",
              page.is_visible("#review-warnings") and "全局整合" in warn_txt and "3 个主题分组" in warn_txt, warn_txt.replace("\n", " | ")[:120])
        page.screenshot(path=f"{OUT}/E8_review_course.png")
        confirm_review(page)

        course_map = find_map(course_map_title)
        cg = api("GET", f"/api/maps/{course_map['id']}/graph") if course_map else {"nodes": [], "edges": []}
        normal_course = sum(1 for n in cg["nodes"] if not n.get("auto_created"))
        check("课程图入库成功", bool(course_map) and normal_course == 12 and course_map["node_count"] >= 12,
              f"nodes={course_map and course_map['node_count']} normal={normal_course}")
        created_maps.append(course_map["id"])
        cm_info = api("GET", f"/api/maps/{course_map['id']}")
        check("课程图保存类型来源、学习者参数与默认上限",
              cm_info.get("graph_type") == "course" and cm_info.get("type_source") == "auto"
              and (cm_info.get("learner_profile") or {}).get("known") == "只学过一元一次方程，没接触过坐标系"
              and (cm_info.get("learner_profile") or {}).get("goal") == "掌握"
              and (cm_info.get("learner_profile") or {}).get("detail") == "详细"
              and (cm_info.get("learner_profile") or {}).get("stage") == "初中"
              and (cm_info.get("learner_profile") or {}).get("methods") == "只用初等数学"
              and (cm_info.get("limits") or {}).get("max_nodes") == 30,
              json.dumps({"t": cm_info.get("type_source"), "lp": cm_info.get("learner_profile"), "lim": cm_info.get("limits")}, ensure_ascii=False))
        tev = cm_info.get("type_evidence") or {}
        check("课程图保留分类依据（置信度 / 引文 / 建议类型）",
              tev.get("suggested_type") == "course" and isinstance(tev.get("confidence"), (int, float)) and tev.get("confidence") > 0
              and len(tev.get("evidence") or []) >= 1 and tev.get("source") in ("mock", "rule", "llm", "hybrid"),
              json.dumps(tev, ensure_ascii=False)[:200])
        check("课程图包含 6 主干 / 6 侧枝与 5 条学习顺序主干边",
              sum(1 for n in cg["nodes"] if n.get("role") == "trunk" and not n.get("auto_created")) == 6
              and sum(1 for n in cg["nodes"] if n.get("role") == "branch" and not n.get("auto_created")) == 6
              and sum(1 for e in cg["edges"] if e.get("type") == "precedes") == 5)
        page.wait_for_function("(id) => __ultimind.currentMapId === id && __ultimind.layout && __ultimind.layout.mode === 'course-flow'", arg=course_map["id"], timeout=10000)
        check("入库后画布使用课程学习主干布局且无降级", page.evaluate("() => __ultimind.layout.degraded === false") and page.is_hidden("#degrade-banner"))
        check("课程图图例按类型过滤（含学习顺序 / 前置，不含答案 / 步骤类）", legend_types(page) == COURSE_LEGEND, str(legend_types(page)))
        page.screenshot(path=f"{OUT}/E8_course_graph.png")

        # ============================================================ B. 问题图：附带解题 + 审阅徽标
        q_map_title = f"求极限问题图{SUFFIX}"
        q_doc_title = f"求极限sinx比x{SUFFIX}"
        open_import_new(page, map_title=q_map_title, doc_title=q_doc_title, text=question_text)
        check("问题资料自动识别为问题并显示必填标记",
              page.eval_on_selector('input[name="import-type"]:checked', "el => el.value") == "question"
              and page.is_visible("#import-known-required"))
        page.fill("#import-known", "只学过函数与不等式，没接触过极限")
        check("导入弹窗不再有解题思路相关控件", page.locator("#import-problem-text").count() == 0 and page.locator("#import-generate-solution").count() == 0)
        page.screenshot(path=f"{OUT}/E8_import_question.png")
        page.click("#import-submit")
        wait_review(page)

        q_meta = page.inner_text("#review-meta")
        check("审阅页说明图类型为问题（自动识别）", "图类型：问题（自动识别）" in q_meta, q_meta.replace("\n", " ")[:120])
        q_info = page.inner_text("#review-type-info")
        check("审阅页问题结构摘要（题干组 1 · 题目 1 · 答案 1 · 步骤 4 · 条件 3 · 知识 12 · 已掌握边界 3）",
              "结构摘要" in q_info and "题干组 1 · 题目 1 · 答案 1 · 步骤 4 · 条件 3 · 知识 12 · 已掌握边界 3" in q_info, q_info.replace("\n", " | ")[-220:])
        check("审阅页不再显示解题思路行", "解题思路" not in q_info, q_info.replace("\n", " | ")[-200:])
        check("审阅列表按节点种类显示徽标（题干组 / 条件 / 题目 / 答案 / 步骤 / 已掌握边界）",
              page.locator("#review-concepts .kind-badge.stem_group").count() == 1
              and page.locator("#review-concepts .kind-badge.condition").count() == 3
              and page.locator("#review-concepts .kind-badge.question").count() == 1
              and page.locator("#review-concepts .kind-badge.answer").count() == 1
              and page.locator("#review-concepts .kind-badge.step").count() == 4
              and page.locator("#review-concepts .kind-badge.boundary").count() == 3,
              f"sg={page.locator('#review-concepts .kind-badge.stem_group').count()} cond={page.locator('#review-concepts .kind-badge.condition').count()} q={page.locator('#review-concepts .kind-badge.question').count()} a={page.locator('#review-concepts .kind-badge.answer').count()} s={page.locator('#review-concepts .kind-badge.step').count()} b={page.locator('#review-concepts .kind-badge.boundary').count()}")
        n_ai_tags = page.locator("#review-concepts .review-origin .origin-tag.ai, #review-concepts .review-origin .origin-tag.inferred").count()
        check("审阅列表标出 AI 补充来源", n_ai_tags == 22, f"tags={n_ai_tags}")
        q_sel = page.inner_text("#review-selection")
        check("审阅底部汇总带问题图计数",
              "将入库 22 个概念" in q_sel and "（题干组 1 · 题目 1 · 答案 1 · 步骤 4 · 条件 3 · 知识 12）" in q_sel, q_sel)
        check("问题图审阅无警告时不显示警告条", page.evaluate("() => (__ultimind.review.warnings || []).length") == 0 and page.is_hidden("#review-warnings"))
        page.screenshot(path=f"{OUT}/E8_review_question.png")
        confirm_review(page)

        q_map = find_map(q_map_title)
        check("问题图入库成功（22 个正常节点 + 4 个条件小概念 = 26）", bool(q_map) and q_map["node_count"] == 26, str(q_map and q_map["node_count"]))
        created_maps.append(q_map["id"])
        qm_info = api("GET", f"/api/maps/{q_map['id']}")
        sols = qm_info.get("solutions") or []
        check("问题图保存类型与学习者边界", qm_info.get("graph_type") == "question" and qm_info.get("type_source") == "auto"
              and (qm_info.get("learner_profile") or {}).get("known") == "只学过函数与不等式，没接触过极限")
        check("解题思路已整套移除（脑图不再关联解题记录）", len(sols) == 0, json.dumps(sols, ensure_ascii=False)[:200])
        qg = api("GET", f"/api/maps/{q_map['id']}/graph")
        check("问题图节点带种类与边界字段（含题干组 / 条件 / 条件小概念）",
              sum(1 for n in qg["nodes"] if n.get("node_kind") == "stem_group") == 1
              and sum(1 for n in qg["nodes"] if n.get("node_kind") == "condition" and (n.get("display") or "normal") == "normal") == 1
              and sum(1 for n in qg["nodes"] if n.get("node_kind") == "condition" and n.get("display") == "hidden") == 2
              and sum(1 for n in qg["nodes"] if n.get("display") == "small") == 4
              and sum(1 for n in qg["nodes"] if n.get("node_kind") == "question") == 1
              and sum(1 for n in qg["nodes"] if n.get("node_kind") == "answer") == 1
              and sum(1 for n in qg["nodes"] if n.get("node_kind") == "step") == 4
              and sum(1 for n in qg["nodes"] if n.get("mastery") == "known") == 3)
        page.wait_for_function("(id) => __ultimind.currentMapId === id && __ultimind.layout && __ultimind.layout.mode === 'question-dag'", arg=q_map["id"], timeout=10000)
        check("入库后画布使用问题分层布局且无降级", page.evaluate("() => __ultimind.layout.degraded === false") and page.is_hidden("#degrade-banner"))
        check("问题图图例按类型过滤（含答案 / 步骤类，不含学习顺序）", legend_types(page) == QUESTION_LEGEND, str(legend_types(page)))
        page.screenshot(path=f"{OUT}/E8_question_graph.png")

        # ============================================================ C. 混合资料提示 + 改选主导类型（用户选择）
        mix_map_title = f"混合资料图{SUFFIX}"
        mix_doc_title = f"混合资料{SUFFIX}"
        open_import_new(page, map_title=mix_map_title, doc_title=mix_doc_title, text=mixed_text)
        cls_state = page.evaluate("() => ({ cls: __ultimind.importContext.classification, type: __ultimind.importContext.graphType, src: __ultimind.importContext.typeSource })")
        check("混合资料被标为 mixed 且给出建议类型（课程）",
              bool((cls_state.get("cls") or {}).get("mixed")) and (cls_state.get("cls") or {}).get("graph_type") == "course" and cls_state.get("type") == "course",
              json.dumps({"mixed": (cls_state.get("cls") or {}).get("mixed"), "t": (cls_state.get("cls") or {}).get("graph_type")}, ensure_ascii=False))
        mix_ev = page.inner_text("#import-type-evidence")
        check("混合资料给出二选一提示（拆成多份 / 选主导类型）",
              "混合资料" in mix_ev and "建议拆成多份分别生成，或选择主导类型后生成" in mix_ev, mix_ev.replace("\n", " | ")[:200])
        page.screenshot(path=f"{OUT}/E8_import_mixed.png")
        page.check('input[name="import-type"][value="question"]')
        page.wait_for_timeout(180)
        mix_src = page.evaluate("() => ({ type: __ultimind.importContext.graphType, src: __ultimind.importContext.typeSource })")
        check("混合资料改选主导类型后来源记为用户选择", mix_src.get("type") == "question" and mix_src.get("src") == "user", str(mix_src))
        page.fill("#import-known", "刚开始学函数")
        page.click("#import-submit")
        wait_review(page)
        mix_meta = page.inner_text("#review-meta")
        check("审阅页说明图类型为问题（用户选择）", "图类型：问题（用户选择）" in mix_meta, mix_meta.replace("\n", " ")[:120])
        mix_info = page.inner_text("#review-type-info")
        check("审阅页保留混合提示与识别依据", "混合资料" in mix_info and "建议拆成多份分别生成" in mix_info and "识别依据" in mix_info, mix_info.replace("\n", " | ")[:220])
        check("混合资料按主导类型（问题）抽取 15 个节点（含题干组与 2 个题干条件）",
              page.locator("#review-concepts .review-item").count() == 15
              and page.locator("#review-concepts .kind-badge.stem_group").count() == 1
              and page.locator("#review-concepts .kind-badge.condition").count() == 2
              and page.locator("#review-concepts .kind-badge.question").count() == 1
              and page.locator("#review-concepts .kind-badge.concept").count() == 6,
              f"items={page.locator('#review-concepts .review-item').count()}")
        confirm_review(page)
        mix_map = find_map(mix_map_title)
        check("混合资料图入库成功（15 个正常节点 + 4 个条件小概念 = 19）", bool(mix_map) and mix_map["node_count"] == 19, str(mix_map and mix_map["node_count"]))
        created_maps.append(mix_map["id"])
        mm_info = api("GET", f"/api/maps/{mix_map['id']}")
        mtev = mm_info.get("type_evidence") or {}
        check("混合资料图记录类型来源为用户选择并保留混合标记",
              mm_info.get("graph_type") == "question" and mm_info.get("type_source") == "user" and bool(mtev.get("mixed")),
              json.dumps({"src": mm_info.get("type_source"), "mixed": mtev.get("mixed")}, ensure_ascii=False))
        check("混合资料问题图同样没有解题记录", len(mm_info.get("solutions") or []) == 0)
        page.wait_for_function("(id) => __ultimind.currentMapId === id && __ultimind.layout && __ultimind.layout.mode === 'question-dag'", arg=mix_map["id"], timeout=10000)

        # ============================================================ D. 文档库再导入 → 待确认类型 → 进度弹窗确认
        d_map_title = f"文档库再导入{SUFFIX}"
        page.click("#btn-doclib")
        page.wait_for_selector("#doclib-modal:not(.hidden)", timeout=5000)
        page.wait_for_selector("#doclib-list .doclib-item", timeout=8000)
        doc_item = page.locator("#doclib-list .doclib-item", has_text=course_doc_title).first
        check("文档库列出刚导入的课程资料", doc_item.count() > 0)
        doc_item.click()
        page.wait_for_function(
            "(t) => { const el = document.querySelector('#doclib-detail .doclib-detail-title'); return el && el.textContent.includes(t); }",
            arg=course_doc_title, timeout=6000)
        page.wait_for_timeout(200)
        page.select_option("#doc-import-map", "")
        page.fill("#doc-import-title", d_map_title)
        page.click("#doc-import-submit")
        page.wait_for_selector("#progress-confirm-type:not(.hidden)", timeout=12000)
        page.wait_for_timeout(250)
        pb = page.evaluate("() => __ultimind.progress.bundle")
        check("文档库再导入未指定类型：停在 awaiting_type 等待确认（不启动抽取）",
              pb.get("status") == "awaiting_type" and pb.get("type_source") == "default", f"{pb.get('status')} / {pb.get('type_source')}")
        check("进度弹窗显示待确认类型界面（标题 / 阶段 / 图类型说明）",
              page.inner_text("#progress-title").strip() == "请确认资料类型"
              and "等待你确认" in page.inner_text("#progress-stage")
              and "图类型：课程" in page.inner_text("#progress-doc-meta"),
              f"{page.inner_text('#progress-title')} | {page.inner_text('#progress-stage')} | {page.inner_text('#progress-doc-meta')}")
        pause_txt = page.inner_text("#progress-pause")
        check("待确认区展示自动识别、三张卡片、学习者参数与上限",
              "未确认不会启动抽取" in pause_txt and "自动识别" in pause_txt
              and page.locator("#ptype-options .classify-option").count() == 3
              and page.eval_on_selector('input[name="ptype-type"]:checked', "el => el.value") == "course"
              and "（自动识别建议）" in page.inner_text("#ptype-options")
              and page.locator("#ptype-known").count() == 1 and page.locator("#ptype-max-nodes").count() == 1
              and page.is_hidden("#ptype-problem"))
        check("待确认区按钮：确认图类型 / 放弃本次导入可用，追加额度类隐藏",
              page.is_visible("#progress-confirm-type") and page.is_visible("#progress-discard")
              and page.is_hidden("#progress-add-cost") and page.is_hidden("#progress-add-nodes") and page.is_hidden("#progress-stop"))
        page.screenshot(path=f"{OUT}/E8_progress_awaiting_type.png")
        # 改选问题但不填已有知识 → 报错且仍停在待确认
        page.check('input[name="ptype-type"][value="question"]')
        page.wait_for_timeout(150)
        check("待确认区改选问题后显示必填标记（不再有旧题目区块）",
              page.locator("#ptype-problem").count() == 0 and page.is_visible("#progress-pause .learner-known-required"))
        page.click("#progress-confirm-type")
        page.wait_for_function("() => { const t = document.querySelector('#toast'); return t && !t.classList.contains('hidden') && t.textContent.includes('已有知识'); }", timeout=4000)
        check("待确认区问题类型未填已有知识时阻止确认",
              page.evaluate("() => __ultimind.progress.bundle.status") == "awaiting_type" and page.is_visible("#progress-modal")
              and page.evaluate("() => __ultimind.progress.confirm.graphType") == "question")
        # 改回课程并填写强基础（侧枝更少）
        page.check('input[name="ptype-type"][value="course"]')
        page.wait_for_timeout(150)
        check("待确认区改回课程后隐藏题目区块", page.is_hidden("#ptype-problem"))
        page.fill("#ptype-known", "熟练，已学完")
        page.click("#progress-confirm-type")
        wait_review(page)
        d_rev = page.evaluate("() => ({ t: __ultimind.review.graphType, src: __ultimind.review.typeSource, known: __ultimind.review.learnerProfile.known })")
        check("确认类型后开始生成并进入审阅（课程 / 自动识别 / 学习者参数生效）",
              d_rev.get("t") == "course" and d_rev.get("src") == "auto" and d_rev.get("known") == "熟练，已学完", str(d_rev))
        d_info = page.inner_text("#review-type-info")
        check("强基础课程侧枝更少（主干 6 · 侧枝 2）且回显学习者参数",
              "主干 6 个 · 侧枝 2 个" in d_info and "已有知识：熟练，已学完" in d_info, d_info.replace("\n", " | ")[-160:])
        check("文档库再导入审阅列表为 8 个概念（6 主干 + 2 侧枝）",
              page.locator("#review-concepts .review-item").count() == 8
              and page.locator("#review-concepts .kind-badge.trunk").count() == 6
              and page.locator("#review-concepts .kind-badge.branch").count() == 2)
        page.screenshot(path=f"{OUT}/E8_review_doclib_course.png")
        confirm_review(page)
        d_map = find_map(d_map_title)
        dg = api("GET", f"/api/maps/{d_map['id']}/graph") if d_map else {"nodes": []}
        normal_d = sum(1 for n in dg["nodes"] if not n.get("auto_created"))
        check("文档库再导入入库成功", bool(d_map) and normal_d == 8 and d_map["node_count"] >= 8,
              f"nodes={d_map and d_map['node_count']} normal={normal_d}")
        created_maps.append(d_map["id"])
        dm_info = api("GET", f"/api/maps/{d_map['id']}")
        check("再导入脑图保存课程类型与强基础学习者参数",
              dm_info.get("graph_type") == "course" and dm_info.get("type_source") == "auto"
              and (dm_info.get("learner_profile") or {}).get("known") == "熟练，已学完")

        # ============================================================ E. 简介页：改类型确认、清钉住、降级提示、学习者参数编辑
        # 给课程图加一个钉住坐标的概念（模拟用户手动摆放）
        pin = api("POST", f"/api/maps/{course_map['id']}/concepts",
                  {"name": "钉住测试概念", "definition": "用于验证改类型后清除钉住坐标", "x": 123, "y": 77})
        check("通过接口在课程图中新建带坐标的概念", isinstance(pin.get("id"), int), str(pin.get("id")))
        page.click(f'#tree-root [data-open-map="{course_map["id"]}"]')
        page.wait_for_function("(id) => __ultimind.currentMapId === id && __ultimind.graph.nodes.filter(x => !x.auto_created).length === 13 && __ultimind.cy", arg=course_map["id"], timeout=10000)
        page.wait_for_timeout(500)
        pg = api("GET", f"/api/maps/{course_map['id']}/graph")
        pin_node = next((n for n in pg["nodes"] if n["name"] == "钉住测试概念"), None)
        check("新建概念带有钉住坐标", bool(pin_node) and pin_node.get("pinned") is True and pin_node.get("pos_x") == 123, str(pin_node and (pin_node.get("pinned"), pin_node.get("pos_x"))))

        page.click("#btn-overview")
        page.wait_for_selector("#overview-view:not(.hidden)", timeout=5000)
        page.wait_for_timeout(300)
        check("简介页标题标明脑图类型（课程）", "脑图简介 · 课程" in page.inner_text("#overview-kicker"), page.inner_text("#overview-kicker"))
        ov_txt = page.inner_text("#overview-type-body")
        check("简介页展示图类型、布局模式、识别依据、学习者参数与生成上限",
              all(k in ov_txt for k in ["图类型", "课程", "自动识别", "布局模式", "学习主干（课程）", "识别依据", "学习者参数",
                                         "已有知识：只学过一元一次方程，没接触过坐标系", "生成上限", "最多 30 个节点 · 费用上限 ¥0.5"]),
              ov_txt.replace("\n", " | ")[:300])
        page.screenshot(path=f"{OUT}/E8_overview_course.png")

        # 改类型：课程 → 知识点（确认弹窗）
        page.click("#overview-change-type")
        page.wait_for_selector("#dialog-modal:not(.hidden)", timeout=5000)
        dlg_txt = page.inner_text("#dialog-body")
        check("改类型确认弹窗说明影响（当前类型 / 清除钉住 / 不自动重生成）",
              "当前类型：课程" in dlg_txt and "清除已钉住的节点坐标" in dlg_txt and "不会自动重新生成" in dlg_txt,
              dlg_txt.replace("\n", " ")[:200])
        page.select_option('#dialog-fields [data-dialog-field="graph_type"]', "knowledge")
        page.click("#dialog-confirm")
        page.wait_for_selector("#dialog-modal.hidden", state="attached", timeout=10000)
        page.wait_for_function("() => __ultimind.graph.graph_type === 'knowledge' && __ultimind.layout && __ultimind.layout.mode === 'islands' && __ultimind.layout.degraded === false", timeout=10000)
        page.wait_for_timeout(400)
        check("改类型为知识点后切到主题岛布局且无降级", page.evaluate("() => __ultimind.layout.mode === 'islands' && __ultimind.layout.degraded === false"))
        after = api("GET", f"/api/maps/{course_map['id']}/graph")
        pin_after = next((n for n in after["nodes"] if n["name"] == "钉住测试概念"), None)
        check("改类型后钉住坐标被清除", bool(pin_after) and pin_after.get("pinned") is False and pin_after.get("pos_x") is None, str(pin_after and (pin_after.get("pinned"), pin_after.get("pos_x"))))
        cm2 = api("GET", f"/api/maps/{course_map['id']}")
        check("改类型后类型来源记为用户选择并记入撤销历史",
              cm2.get("graph_type") == "knowledge" and cm2.get("type_source") == "user"
              and "切换脑图类型" in ((cm2.get("history") or {}).get("undo_label") or ""),
              json.dumps({"src": cm2.get("type_source"), "undo": (cm2.get("history") or {}).get("undo_label")}, ensure_ascii=False))
        page.wait_for_function("() => document.querySelector('#overview-type-body').textContent.includes('用户选择')", timeout=6000)
        ov2 = page.inner_text("#overview-type-body")
        check("简介页更新为新类型与布局（知识点 / 用户选择 / 主题岛）",
              "知识点" in ov2 and "用户选择" in ov2 and "主题岛（知识点）" in ov2 and "降级提示" not in ov2, ov2.replace("\n", " | ")[:200])
        check("知识点图图例按类型过滤", legend_types(page) == KNOWLEDGE_LEGEND, str(legend_types(page)))
        page.screenshot(path=f"{OUT}/E8_overview_changed.png")

        # 改类型：知识点 → 问题（内容结构不符 → 降级提示）
        page.click("#overview-change-type")
        page.wait_for_selector("#dialog-modal:not(.hidden)", timeout=5000)
        page.select_option('#dialog-fields [data-dialog-field="graph_type"]', "question")
        page.click("#dialog-confirm")
        page.wait_for_selector("#dialog-modal.hidden", state="attached", timeout=10000)
        page.wait_for_function("() => __ultimind.graph.graph_type === 'question' && __ultimind.layout && __ultimind.layout.degraded === true", timeout=10000)
        page.wait_for_timeout(400)
        check("内容不符合问题结构时降级为主题岛布局", page.evaluate("() => __ultimind.layout.mode === 'islands' && __ultimind.layout.degraded === true"))
        page.wait_for_function("() => document.querySelector('#overview-type-body').textContent.includes('降级提示')", timeout=6000)
        ov3 = page.inner_text("#overview-type-body")
        check("简介页显示降级标签与降级提示（含重新生成指引）",
              "结构不符，暂用主题岛" in ov3 and "降级提示" in ov3 and "这张问题图里还没有「问题 / 步骤 / 前置知识」结构" in ov3 and "重新生成" in ov3,
              ov3.replace("\n", " | ")[:260])
        check("简介页覆盖画布时不显示降级横幅", page.is_hidden("#degrade-banner"))
        page.screenshot(path=f"{OUT}/E8_overview_degraded.png")
        page.click("#overview-back")
        page.wait_for_selector("#overview-view.hidden", state="attached", timeout=5000)
        page.wait_for_selector("#degrade-banner:not(.hidden)", timeout=5000)
        banner_txt = page.inner_text("#degrade-banner")
        check("返回画布后显示降级横幅（含「重新生成」指引）",
              "这张问题图里还没有「问题 / 步骤 / 前置知识」结构" in banner_txt and "请打开「简介 → 重新生成」按问题结构重建" in banner_txt,
              banner_txt.replace("\n", " ")[:120])
        page.screenshot(path=f"{OUT}/E8_degrade_banner.png")

        # 学习者参数编辑（问题类型必填校验 + 保存上限）
        page.click("#btn-overview")
        page.wait_for_selector("#overview-view:not(.hidden)", timeout=5000)
        page.wait_for_timeout(250)
        page.click("#overview-edit-learner")
        page.wait_for_selector("#dialog-modal:not(.hidden)", timeout=5000)
        check("学习者参数弹窗带出现有参数与上限字段",
              page.input_value("#ovl-known") == "只学过一元一次方程，没接触过坐标系"
              and page.locator("#ovl-goal").count() == 1 and page.locator("#ovl-max-nodes").count() == 1
              and page.input_value("#ovl-max-nodes") == "30" and page.input_value("#ovl-max-cost") == "0.5"
              and "问题类型必须填写「已有知识」" in page.inner_text("#dialog-body"))
        page.fill("#ovl-known", "")
        page.click("#dialog-confirm")
        page.wait_for_selector("#dialog-error:not(.hidden)", timeout=4000)
        check("问题类型清空已有知识时拒绝保存",
              "问题类型需要填写「已有知识」" in page.inner_text("#dialog-error") and page.is_visible("#dialog-modal"))
        page.fill("#ovl-known", "已掌握基础")
        page.select_option("#ovl-goal", "迁移")
        page.select_option("#ovl-detail", "精简")
        page.select_option("#ovl-stage", "高中")
        page.fill("#ovl-methods", "只用代数")
        page.fill("#ovl-max-nodes", "18")
        page.fill("#ovl-max-cost", "0.8")
        page.click("#dialog-confirm")
        page.wait_for_selector("#dialog-modal.hidden", state="attached", timeout=8000)
        page.wait_for_function("() => document.querySelector('#overview-type-body').textContent.includes('已有知识：已掌握基础')", timeout=6000)
        ov4 = page.inner_text("#overview-type-body")
        check("保存学习者参数后简介页更新（含上限）",
              all(k in ov4 for k in ["已有知识：已掌握基础", "目标：迁移", "详细程度：精简", "允许方法：只用代数", "学段：高中", "最多 18 个节点 · 费用上限 ¥0.8"]),
              ov4.replace("\n", " | ")[:260])
        cm3 = api("GET", f"/api/maps/{course_map['id']}")
        lp3 = cm3.get("learner_profile") or {}
        check("学习者参数与上限按图保存且不触发重新生成",
              lp3.get("known") == "已掌握基础" and lp3.get("goal") == "迁移" and lp3.get("detail") == "精简"
              and lp3.get("stage") == "高中" and lp3.get("methods") == "只用代数"
              and (cm3.get("limits") or {}).get("max_nodes") == 18 and (cm3.get("limits") or {}).get("max_cost") == 0.8,
              json.dumps({"lp": lp3, "lim": cm3.get("limits")}, ensure_ascii=False))
        page.screenshot(path=f"{OUT}/E8_overview_learner.png")

        # 改回知识点：降级横幅消失
        page.click("#overview-change-type")
        page.wait_for_selector("#dialog-modal:not(.hidden)", timeout=5000)
        page.select_option('#dialog-fields [data-dialog-field="graph_type"]', "knowledge")
        page.click("#dialog-confirm")
        page.wait_for_selector("#dialog-modal.hidden", state="attached", timeout=10000)
        page.wait_for_function("() => __ultimind.graph.graph_type === 'knowledge' && __ultimind.layout && __ultimind.layout.mode === 'islands' && __ultimind.layout.degraded === false", timeout=10000)
        page.click("#overview-back")
        page.wait_for_selector("#overview-view.hidden", state="attached", timeout=5000)
        page.wait_for_timeout(300)
        check("改回知识点后降级横幅消失", page.is_hidden("#degrade-banner") and page.evaluate("() => __ultimind.layout.degraded === false"))

        check("无控制台错误", len(errors) == 0, " || ".join(errors[:6]))
        if errors:
            for e in errors[:12]:
                print("ERR:", e, flush=True)
        browser.close()

    # 清理临时脑图
    for mid in created_maps:
        api("DELETE", f"/api/maps/{mid}?confirm=true")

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
