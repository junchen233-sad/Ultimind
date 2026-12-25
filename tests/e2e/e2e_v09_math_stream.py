"""v0.9 e2e：思维链 / 因果推导的公式渲染与流式稳定性。

覆盖：旧缓存里被 JSON 转义吃掉的 LaTeX 控制字符在读取时恢复；流式生成时 KaTeX 同步排版、
不出现红色 katex-error / 控制字符 / 已排版公式回退闪烁；「边界 / 记住」标签不再把 KaTeX 内部 span 染成灰块。
"""
import json
import os
import sqlite3
import time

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
    import urllib.request

    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(BASE + path, data=data, method=method, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        raw = resp.read().decode("utf-8")
        return json.loads(raw) if raw else {}


def seed():
    m = api("POST", "/api/maps", {"title": "v0.9 公式流式"})
    mid = m["id"]
    g = api("POST", f"/api/maps/{mid}/groups", {"name": "函数"})
    a = api("POST", f"/api/maps/{mid}/concepts", {
        "name": "函数性质",
        "definition": r"满足 $f(x)=x \frac{f(x)}{x}$ 与 $\alpha+\beta\neq\gamma$，值域在 $\mathbf{R}$ 上。",
        "group_id": g["id"],
    })
    b = api("POST", f"/api/maps/{mid}/concepts", {
        "name": "线性形式",
        "definition": r"可化为 $f(x)=-\frac{1}{2}x$，并处理 $2x^2-bx$。",
        "group_id": g["id"],
    })
    rel = api("POST", f"/api/maps/{mid}/relations", {
        "source_id": a["id"], "target_id": b["id"], "type": "causal",
        "explanation": r"由可加性推出 $f(x)=x \frac{f(x)}{x}$，并得到 $\alpha+\beta\neq\gamma$ 的线性形式。",
    })
    return {"mid": mid, "a": a, "b": b, "rel": rel}


def seed_legacy_chain(rel_id):
    """把旧版本被 JSON 转义破坏的缓存直接写入测试库（换页/退格控制字符的 LaTeX）。"""
    legacy = {
        "gist": "旧缓存回放 $f(x)$",
        "steps": [
            {
                "title": "旧缓存公式",
                "body": "$f(x) = x \u000crac{f(x)}{x}$，且 $f(x)=-\u000crac{1}{2}x$，在 $\u0008oldsymbol{R}$ 上，$\\tau+\\theta+\\nabla$，$2x^2-bx$",
            },
            {
                "title": "文本命令",
                "body": r"$f(\text{某表达式})$ 与 $\textbf{R}$，$\alpha+\beta\neq\gamma$",
            },
        ],
        "caveat": "边界条件 $2x^2-bx$ 需核对",
    }
    with sqlite3.connect(DB_PATH, timeout=10) as con:
        con.execute(
            "INSERT OR REPLACE INTO thought_chains(relation_id, content, model, created_at) VALUES (?, ?, ?, ?)",
            (rel_id, json.dumps(legacy, ensure_ascii=False), "legacy-test", "2026-12-24T00:00:00+08:00"),
        )
        con.commit()


def main():
    seeded = seed()
    mid, rel = seeded["mid"], seeded["rel"]
    seed_legacy_chain(rel["id"])

    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--disable-dev-shm-usage"])
        context = browser.new_context(viewport={"width": 1500, "height": 940}, device_scale_factor=1)
        page = context.new_page()
        errors = []
        page.on("console", lambda m: errors.append(f"console.{m.type}: {m.text}") if m.type == "error" else None)
        page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))

        page.goto(BASE, wait_until="domcontentloaded")
        page.wait_for_selector(f'#tree-root [data-open-map="{mid}"]', timeout=10000)
        # 等初始化自动打开完成；单图时它已经是我们这张图，不要在加载中重复点击造成并发重载
        page.wait_for_function("() => __ultimind.currentMapId && __ultimind.cy", timeout=10000)
        if page.evaluate("() => __ultimind.currentMapId") != mid:
            page.click(f'#tree-root [data-open-map="{mid}"]')
        page.wait_for_function(
            "(args) => __ultimind.currentMapId === args[0] && __ultimind.cy && __ultimind.cy.$id('n' + args[1]).length === 1 && __ultimind.cy.$id('r' + args[2]).length === 1",
            arg=[mid, seeded["a"]["id"], rel["id"]], timeout=10000,
        )
        time.sleep(0.6)
        page.evaluate("(rid) => { __ultimind.cy.$id('r' + rid).emit('tap'); }", rel["id"])

        # 1) 旧缓存思维链：有缓存时选中关系会自动加载（DEC-12），读取时修复被破坏的 LaTeX，灰块 CSS 不再影响 KaTeX
        page.wait_for_selector("#chain-section .chain-caveat", timeout=8000)
        time.sleep(0.6)
        cached = page.evaluate(r"""() => {
            const root = document.querySelector('#chain-section');
            const text = root.innerText;
            const spans = [...root.querySelectorAll('.chain-caveat .katex .mord, #chain-section .step-body .katex .mord')];
            return {
                katex: root.querySelectorAll('.katex').length,
                errs: root.querySelectorAll('.katex-error').length,
                ctrl: /[\x00-\x08\x0c\x0e-\x1f]/.test(root.textContent),
                rawDollar: (text.match(/\$/g) || []).length,
                rawLatex: /\\frac|rac\{|\\textbf|\\boldsymbol/.test(text),
                bg: spans.slice(0, 8).map((s) => getComputedStyle(s).backgroundColor),
                label: (() => { const t = root.querySelector('.chain-caveat > .terminal-tag'); return t ? {txt: t.textContent, bg: getComputedStyle(t).backgroundColor} : null; })(),
            };
        }""")
        check("旧缓存思维链的 LaTeX 已恢复并全部由 KaTeX 排版",
              cached["katex"] >= 8 and cached["errs"] == 0 and cached["rawLatex"] is False and cached["rawDollar"] == 0,
              json.dumps(cached, ensure_ascii=False)[:260])
        check("旧缓存思维链无控制字符", cached["ctrl"] is False, str(cached["ctrl"]))
        check("「边界」标签仍为小胶囊，KaTeX 内部 span 不再有灰底",
              cached["label"] and "边界" in cached["label"]["txt"] and cached["label"]["bg"] != "rgba(0, 0, 0, 0)"
              and all(bg == "rgba(0, 0, 0, 0)" for bg in cached["bg"]),
              json.dumps({"label": cached["label"], "bg": cached["bg"]}, ensure_ascii=False)[:260])

        # 2) 因果推导流式生成：同步排版、不出现红色错误、已排版公式不回退闪烁；最终全部 KaTeX
        page.click('#detail-content [data-action="show-causal"]')
        samples = []
        t0 = time.time()
        while time.time() - t0 < 12.0:
            st = page.evaluate(r"""() => {
                const r = document.querySelector('#causal-section');
                if (!r) return null;
                const txt = r.innerText;
                return {
                    streaming: !!r.querySelector('.streaming-note'),
                    done: !!r.querySelector('.cached-note'),
                    loading: !!r.querySelector('.generating'),
                    k: r.querySelectorAll('.katex').length,
                    e: r.querySelectorAll('.katex-error').length,
                    ctrl: /[\x00-\x08\x0c\x0e-\x1f]/.test(r.textContent),
                    dollars: (txt.match(/\$/g) || []).length,
                };
            }""")
            samples.append(st)
            if st and st["done"]:
                break
            time.sleep(0.02)
        seen_k = [s for s in samples if s and s["k"] > 0]
        bad_samples = [s for s in samples if s and (s["e"] > 0 or s["ctrl"])]
        fell_back = any(b["k"] == 0 for b in samples[samples.index(seen_k[0]):] if b and not b["loading"]) if seen_k else True
        check("因果推导流式全程无红色 KaTeX 错误/控制字符", len(bad_samples) == 0 and len(samples) >= 3, f"samples={len(samples)} bad={bad_samples[:2]}")
        check("因果推导流式中已排版公式保持 KaTeX（不回退成原始文本闪烁）", bool(seen_k) and not fell_back, f"k>0 samples={len(seen_k)}")
        time.sleep(0.3)
        final = page.evaluate(r"""() => {
            const r = document.querySelector('#causal-section');
            const txt = r.innerText;
            const span = r.querySelector('.causal-steps .katex .mord, .causal-steps .katex .mbin');
            return {
                katex: r.querySelectorAll('.katex').length,
                errs: r.querySelectorAll('.katex-error').length,
                ctrl: /[\x00-\x08\x0c\x0e-\x1f]/.test(r.textContent),
                rawDollar: (txt.match(/\$/g) || []).length,
                rawLatex: /\\frac|rac\{|\\textbf/.test(txt),
                hasSteps: r.querySelectorAll('.causal-steps li').length,
                done: !!r.querySelector('.cached-note'),
                tagBg: span ? getComputedStyle(r.querySelector('.causal-takeaway > .terminal-tag')).backgroundColor : null,
                mathBg: span ? getComputedStyle(span).backgroundColor : null,
            };
        }""")
        check("因果推导完成后公式全部由 KaTeX 排版（含定义/推导中的 \\frac 等）",
              final["done"] and final["katex"] >= 2 and final["errs"] == 0 and final["rawLatex"] is False and final["rawDollar"] == 0 and final["ctrl"] is False,
              json.dumps(final, ensure_ascii=False)[:260])
        check("因果推导「记住」标签样式正常、内部公式无灰底",
              final["tagBg"] not in (None, "rgba(0, 0, 0, 0)") and final["mathBg"] == "rgba(0, 0, 0, 0)",
              json.dumps({"tag": final["tagBg"], "math": final["mathBg"]}))

        page.screenshot(path=os.path.join(OUT, "e2e_v09_math_stream.png"))
        check("页面无 JS 报错", not errors, str(errors[:2]))
        browser.close()

    failed = [name for name, ok in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} passed")
    if failed:
        print("FAILED:", failed)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
