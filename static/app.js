/* Ultimind 前端：原生 JS + Cytoscape.js，无构建步骤。
 * 结构：状态与小工具 → 多脑图文件夹树 → 网状脑图渲染（分组岛/入口枢纽/小概念出现节点）
 *       → 概念/关系详情与编辑表单 → 简介页 → 审阅页 → 导入/进度/合并/文档库/通用对话框
 *       → 编辑模式（撤销重做、剪贴板、危险操作预览确认）→ 视角交互（WASD/拖拽/平滑缩放）→ 初始化。
 * 布局算法在 static/layout.js（UltimindLayout.compute），支持持久分组与钉住坐标的节点。
 * 接口约定见 app/main.py 顶部注释；关系类型元数据来自 /api/meta。
 */
(() => {
  'use strict';

  const $ = (sel) => document.querySelector(sel);
  const POS_KEY = 'ultimind.positions.v3';
  const CUR_MAP_KEY = 'ultimind.currentMapId';
  const VIEW_KEY = 'ultimind.view.v1';   // 大图导航视图态（按图存：折叠项 / 隐藏已掌握）
  const NODE_H = 34;
  const REF_H = 26;
  const BADGE_W = 42;
  const BADGE_H = 20;
  const ZOOM_MIN = 0.2;
  const ZOOM_MAX = 2.6;
  const MODAL_IDS = ['#import-modal', '#progress-modal', '#merge-modal', '#doclib-modal', '#settings-modal', '#dialog-modal'];
  const REASONING_LEVELS = ['off', 'low', 'medium', 'high'];
  const REASONING_FALLBACK = { off: '关闭', low: '低', medium: '中', high: '高' };
  const VERDICT_LABELS = { consistent: '一致', inconsistent: '不一致', uncertain: '待确认' };

  const state = {
    status: null,
    meta: null,
    tree: { folders: [], maps: [] },
    currentMapId: null,
    mapInfo: null,
    graph: { map_id: null, nodes: [], edges: [], groups: [], refs: [] },
    cy: null,
    selected: null,              // { kind: 'node' | 'edge', id: number }
    relDetail: null,             // 当前选中关系的 /api/relations/{id} 数据
    conceptDetail: null,         // 当前选中概念的 /api/concepts/{id} 数据
    panelMode: 'empty',          // 右侧面板模式：'empty' | 'detail' | 'ai' | 'preview'
    preview: { regen: null, applying: false, error: '', applied: null },
    ai: freshAiState(),          // AI 助手面板状态（提问 + 改图）
    caps: { model: '', data: null },  // 当前生成模型的思考档位能力缓存
    importReasoning: 'off',      // 导入弹窗选中的思考档位
    regenReasoning: 'off',       // 重新生成对话框选中的思考档位
    docs: [],
    hiddenTypes: new Set(),
    view: freshViewState(),      // 大图导航（纯视图态，不写库）：折叠 / 隐藏已掌握 / 聚焦路径 / 返回栈
    chainCache: new Map(),       // relationId → /thought-chain 响应
    causalCache: new Map(),      // relationId → /causal-analysis 响应
    streams: { chain: null, causal: null },  // 进行中的 SSE 请求（AbortController）
    layoutConfig: {},
    layout: null,
    layoutSig: '',
    clusterOf: new Map(),
    search: { results: [], active: -1 },
    editMode: false,
    clipboard: null,             // { kind: 'node', name, definition?, context? }
    overviewOpen: false,
    review: null,
    progress: { id: null, bundle: null, timer: null },
    merge: null,                 // { preview, selected:Set, applying:boolean }
    dialog: null,
    doclib: { open: false, filter: 'all', selectedId: null, detail: null },
    importContext: { fromOverview: false, busy: false },
    collapse: new Set(),
    mouse: { clientX: 0, clientY: 0, inside: false },
    panKeys: new Set(),
  };
  let renderedMapId = null;
  // 调试用：浏览器控制台可通过 __ultimind 查看当前状态与 Cytoscape 实例
  window.__ultimind = state;

  function freshAiState() {
    return {
      open: false,
      mapId: null,
      chats: [],
      chatId: null,
      mode: 'auto',              // 'auto' | 'ask' | 'edit'
      reasoning: 'off',
      preview: false,
      caps: null,
      capsLoading: false,
      messages: [],              // 本地消息流（含流式占位）
      sending: false,
      abort: null,
      requestSeq: 0,
      welcome: true,
      scopeIds: [],              // v0.8：AI 当前查看范围（画布高亮）
      focus: null,               // v0.8：本次 AI 面板聚焦的选中概念 {id, name}（打开面板时从画布选中捕获）
    };
  }

  function freshViewState() {
    return { mapId: null, collapsed: new Set(), hiddenKnown: false, focus: null, stack: [] };
  }

  function loadViewPrefs(mapId) {
    try {
      const all = JSON.parse(localStorage.getItem(VIEW_KEY) || '{}') || {};
      const raw = all[String(mapId)] || {};
      return { collapsed: Array.isArray(raw.collapsed) ? raw.collapsed.map(String) : [], hiddenKnown: !!raw.hiddenKnown };
    } catch { return { collapsed: [], hiddenKnown: false }; }
  }

  function saveViewPrefs() {
    const v = state.view;
    if (!v || !state.currentMapId) return;
    try {
      let all = {};
      try { all = JSON.parse(localStorage.getItem(VIEW_KEY) || '{}') || {}; } catch { all = {}; }
      all[String(state.currentMapId)] = { collapsed: [...v.collapsed], hiddenKnown: !!v.hiddenKnown };
      localStorage.setItem(VIEW_KEY, JSON.stringify(all));
    } catch { /* 忽略存储失败 */ }
  }

  /* ================================================================ 基础小工具 */

  function esc(value) {
    return String(value ?? '').replace(/[&<>"']/g, (ch) => (
      { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[ch]
    ));
  }

  /* ================================================================ 数学公式（KaTeX） */

  // Cytoscape 画布标签只能画纯文本：把常见 LaTeX 公式降级成可读的 Unicode 文本（详情/证据等 HTML 区域用 KaTeX 排版）
  const TEX_SYMBOLS = {
    le: '≤', leq: '≤', ge: '≥', geq: '≥', ne: '≠', neq: '≠', approx: '≈', equiv: '≡',
    to: '→', rightarrow: '→', leftarrow: '←', Rightarrow: '⇒', Leftarrow: '⇐', leftrightarrow: '↔',
    in: '∈', notin: '∉', subset: '⊂', subseteq: '⊆', cup: '∪', cap: '∩', emptyset: '∅',
    times: '×', div: '÷', cdot: '·', pm: '±', mp: '∓',
    infty: '∞', partial: '∂', nabla: '∇', sum: '∑', prod: '∏', int: '∫', sqrt: '√',
    alpha: 'α', beta: 'β', gamma: 'γ', delta: 'δ', epsilon: 'ε', varepsilon: 'ε', theta: 'θ',
    lambda: 'λ', mu: 'μ', pi: 'π', rho: 'ρ', sigma: 'σ', tau: 'τ', phi: 'φ', varphi: 'φ', omega: 'ω',
    Delta: 'Δ', Sigma: 'Σ', Omega: 'Ω', Pi: 'Π',
    sin: 'sin', cos: 'cos', tan: 'tan', cot: 'cot', sec: 'sec', csc: 'csc',
    arcsin: 'arcsin', arccos: 'arccos', arctan: 'arctan', log: 'log', ln: 'ln', lg: 'lg', exp: 'exp',
    lim: 'lim', max: 'max', min: 'min',
    uparrow: '↑', downarrow: '↓', perp: '⊥', angle: '∠', triangle: '△', circ: '°', degree: '°',
    ldots: '…', cdots: '⋯', dots: '…', quad: ' ', qquad: '  ',
  };
  const TEX_SUP = { '0': '⁰', '1': '¹', '2': '²', '3': '³', '4': '⁴', '5': '⁵', '6': '⁶', '7': '⁷', '8': '⁸', '9': '⁹', '+': '⁺', '-': '⁻', '=': '⁼', '(': '⁽', ')': '⁾', n: 'ⁿ', i: 'ⁱ' };
  const TEX_SUB = { '0': '₀', '1': '₁', '2': '₂', '3': '₃', '4': '₄', '5': '₅', '6': '₆', '7': '₇', '8': '₈', '9': '₉', '+': '₊', '-': '₋', '=': '₌', '(': '₍', ')': '₎' };

  function _texToPlain(tex) {
    let s = String(tex ?? '');
    for (let i = 0; i < 4; i++) {
      const prev = s;
      s = s.replace(/\\[dt]?frac\s*\{([^{}]*)\}\s*\{([^{}]*)\}/g, '($1)/($2)');
      s = s.replace(/\\sqrt\s*\[([^\]]*)\]\s*\{([^{}]*)\}/g, '$1√($2)');
      s = s.replace(/\\sqrt\s*\{([^{}]*)\}/g, '√($1)');
      s = s.replace(/\\sqrt\s*([a-zA-Z0-9])/g, '√$1');
      if (s === prev) break;
    }
    s = s.replace(/\\(?:text|mathrm|mathbf|mathbb|mathcal|operatorname)\s*\{([^{}]*)\}/g, '$1');
    s = s.replace(/\\(left|right)\b/g, '');
    s = s.replace(/\\(?:,|;|!|:|quad|qquad)/g, ' ');
    s = s.replace(/\\[a-zA-Z]+/g, (m) => TEX_SYMBOLS[m.slice(1)] ?? m.slice(1));
    s = s.replace(/\^\{([^{}]*)\}|\^([a-zA-Z0-9+\-=()])/g, (m, a, b) => [...(a !== undefined ? a : b)].map((ch) => TEX_SUP[ch] || ch).join(''));
    s = s.replace(/_\{([^{}]*)\}|_([a-zA-Z0-9+\-=()])/g, (m, a, b) => [...(a !== undefined ? a : b)].map((ch) => TEX_SUB[ch] || ch).join(''));
    s = s.replace(/[{}]/g, '');
    return s.replace(/\s+/g, ' ').trim();
  }

  function mathPlain(value) {
    let s = String(value ?? '');
    s = s.replace(/\$\$([\s\S]+?)\$\$/g, (_, t) => _texToPlain(t));
    s = s.replace(/\\\[([\s\S]+?)\\\]/g, (_, t) => _texToPlain(t));
    s = s.replace(/\\\(([\s\S]+?)\\\)/g, (_, t) => _texToPlain(t));
    s = s.replace(/\$([^$\n]+?)\$/g, (_, t) => _texToPlain(t));
    return s;
  }

  function renderMath(root) {
    if (!root || !window.renderMathInElement) return;
    try {
      window.renderMathInElement(root, {
        delimiters: [
          { left: '$$', right: '$$', display: true },
          { left: '\\[', right: '\\]', display: true },
          { left: '\\(', right: '\\)', display: false },
          { left: '$', right: '$', display: false },
        ],
        ignoredTags: ['script', 'noscript', 'style', 'textarea', 'pre', 'code', 'option', 'input'],
        ignoredClasses: ['katex', 'no-math'],
        throwOnError: false,
        strict: 'ignore',
        errorColor: '#b42318',
      });
    } catch (err) { /* 公式渲染失败不影响正文 */ }
  }

  const _mathScheduled = new Set();
  function scheduleMath(root) {
    if (!root || !window.renderMathInElement || _mathScheduled.has(root)) return;
    _mathScheduled.add(root);
    const run = () => { _mathScheduled.delete(root); if (root.isConnected) renderMath(root); };
    if (typeof requestAnimationFrame === 'function') requestAnimationFrame(run);
    else setTimeout(run, 0);
  }

  const MATH_ROOTS = ['#detail-content', '#ai-messages', '#preview-panel', '#review-view', '#overview-view', '#search-results', '#cy-tip', '#dialog-body', '#dialog-fields', '#doclib-detail', '#merge-result', '#progress-pause', '#progress-note', '#toast'];

  function initMathRendering() {
    if (!window.renderMathInElement || typeof MutationObserver === 'undefined') return;
    const selector = MATH_ROOTS.join(',');
    const obs = new MutationObserver((muts) => {
      for (const m of muts) {
        const el = m.target.nodeType === 1 ? m.target : m.target.parentElement;
        if (!el || !el.closest) continue;
        if (el.closest('.katex')) continue;
        const root = el.closest(selector);
        if (root) scheduleMath(root);
      }
    });
    MATH_ROOTS.forEach((sel) => {
      const el = $(sel);
      if (!el) return;
      obs.observe(el, { childList: true, subtree: true, characterData: true });
      renderMath(el);
    });
  }

  const normKey = (s) => String(s ?? '').replace(/\s+/g, '').toLowerCase();

  async function api(path, options = {}) {
    const opts = { ...options, headers: { ...(options.headers || {}) } };
    if (opts.body !== undefined && !(opts.body instanceof FormData)) {
      opts.headers['Content-Type'] = 'application/json';
      opts.body = JSON.stringify(opts.body);
    }
    let resp;
    try {
      resp = await fetch(path, opts);
    } catch (err) {
      throw new Error('无法连接本地服务，请确认 Ultimind 仍在运行');
    }
    const text = await resp.text();
    let data = null;
    try { data = text ? JSON.parse(text) : null; } catch { data = null; }
    if (!resp.ok) {
      let detail = data && data.detail ? data.detail : `请求失败（HTTP ${resp.status}）`;
      if (typeof detail !== 'string') detail = JSON.stringify(detail);
      const err = new Error(detail);
      err.status = resp.status;
      throw err;
    }
    return data;
  }

  // 流式接口：POST 后用 SSE（data: JSON）逐事件回调；signal 可中途取消
  async function apiStream(path, body, { signal, onEvent } = {}) {
    let resp;
    try {
      resp = await fetch(path, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body || {}),
        signal,
      });
    } catch (err) {
      if (err && err.name === 'AbortError') throw err;
      throw new Error('无法连接本地服务，请确认 Ultimind 仍在运行');
    }
    if (!resp.ok) {
      let detail = `请求失败（HTTP ${resp.status}）`;
      try {
        const data = await resp.json();
        if (data && data.detail) detail = typeof data.detail === 'string' ? data.detail : JSON.stringify(data.detail);
      } catch { /* 忽略 */ }
      throw new Error(detail);
    }
    const reader = resp.body.getReader();
    const decoder = new TextDecoder('utf-8');
    let buffer = '';
    const handleBlock = (block) => {
      const dataLines = block.split('\n').filter((l) => l.startsWith('data:')).map((l) => l.slice(5).trim());
      if (!dataLines.length) return;
      const payload = dataLines.join('\n');
      if (!payload || payload === '[DONE]') return;
      let evt;
      try { evt = JSON.parse(payload); } catch { return; }
      if (onEvent) onEvent(evt);
    };
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer = (buffer + decoder.decode(value, { stream: true })).replace(/\r\n/g, '\n');
      let idx;
      while ((idx = buffer.indexOf('\n\n')) >= 0) {
        const block = buffer.slice(0, idx);
        buffer = buffer.slice(idx + 2);
        handleBlock(block);
      }
    }
    buffer = (buffer + decoder.decode()).replace(/\r\n/g, '\n');
    if (buffer.trim()) handleBlock(buffer);
  }

  let toastTimer = null;
  function hideToast() {
    const el = $('#toast');
    if (el) el.classList.add('hidden');
  }
  // action: { label, onClick }；危险/确认类操作结果提示条可带「撤销 / 恢复」按钮
  function toast(message, kind = '', action = null, duration = null) {
    const el = $('#toast');
    if (!el) return;
    el.className = `toast ${kind}`;
    el.innerHTML = `<span>${esc(message)}</span>` + (action ? `<button class="toast-action" type="button">${esc(action.label)}</button>` : '');
    renderMath(el);
    el.onclick = action ? (evt) => {
      if (evt.target.closest('.toast-action')) { hideToast(); action.onClick(); }
    } : null;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(hideToast, duration || (action ? 8000 : kind === 'error' ? 5400 : 3400));
  }

  function setBusy(on, text = '正在处理…') {
    const el = $('#busy');
    if (!el) return;
    if (on) { $('#busy-text').textContent = text; el.classList.remove('hidden'); }
    else el.classList.add('hidden');
  }

  function formatTime(iso) {
    if (!iso) return '';
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return '';
    const p = (n) => String(n).padStart(2, '0');
    return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
  }

  function relMeta(type) {
    const types = (state.meta && state.meta.relation_types) || {};
    const raw = types[type] || { label: type, color: '#8a93a3', desc: '', directed: true };
    const gt = currentGraphType();
    const label = (raw.label_by_graph && raw.label_by_graph[gt]) || raw.label || type;
    return { ...raw, label };
  }

  /* ---------------- v0.6 类型 / 学习者参数 / 证据 / 原文定位 通用渲染 ---------------- */

  const GRAPH_TYPE_DESC = {
    knowledge: '知识点：概念网络，按主题分组岛展示，治理同义重复与星型结构',
    course: '课程：纵向学习主干 + 左右侧枝，按章节分带，适合讲义与教材',
    question: '问题：题目—步骤—前置知识分层，共享前置只保留一个节点，标出已掌握边界',
  };
  const NODE_KIND_FALLBACK = { question: '题目', answer: '答案', step: '步骤', concept: '知识', condition: '条件', stem_group: '题干组' };

  function graphTypeLabel(key) {
    const list = (state.meta && state.meta.graph_types) || [];
    const hit = list.find((g) => g.key === key);
    if (hit) return hit.label;
    return { knowledge: '知识点', course: '课程', question: '问题' }[key] || key || '知识点';
  }

  function nodeKindLabel(kind) {
    const list = (state.meta && state.meta.node_kinds) || [];
    const hit = list.find((k) => k.key === kind);
    return hit ? hit.label : (NODE_KIND_FALLBACK[kind] || kind || '概念');
  }

  function originLabel(origin) {
    const labels = (state.meta && state.meta.origin_labels) || {};
    return labels[origin] || ({ source: '原文', ai: 'AI', user: '用户' }[origin] || origin || 'AI');
  }

  function originTag(origin) {
    const o = origin || 'ai';
    return `<span class="origin-tag ${esc(o)}">${esc(originLabel(o))}</span>`;
  }

  function typeSourceLabel(source, classification) {
    if (source === 'user') return '用户选择';
    if (source === 'auto') return '自动识别';
    if (source === 'default') return '默认（未确认）';
    if (classification && classification.source) {
      const s = classification.source;
      if (s === 'llm') return '模型识别';
      if (s === 'hybrid') return '规则 + 模型识别';
      if (s === 'mock' || s === 'rule') return '规则识别';
      if (s === 'explicit') return '用户确认';
    }
    return '自动识别';
  }

  function degradeText(graphType) {
    if (graphType === 'question') return '这张问题图里还没有「问题 / 步骤 / 前置知识」结构（可能是改类型后尚未重新生成），暂用主题岛布局显示。请打开「简介 → 重新生成」按问题结构重建。';
    if (graphType === 'course') return '这张课程图里还没有「先学 → 后学」的学习顺序主干（可能是改类型后尚未重新生成），暂用主题岛布局显示。请打开「简介 → 重新生成」按课程结构重建。';
    return '当前内容不符合所选类型的结构，已暂用主题岛布局显示；请重新生成以按新类型结构重建。';
  }

  function evidenceItemsHtml(list, { compact = false } = {}) {
    const items = Array.isArray(list) ? list : [];
    if (!items.length) return '';
    return items.map((e) => {
      const verified = e.verified === true || e.verified === 1;
      const docId = e.document_id;
      const quote = String(e.quote || '');
      return `
        <div class="evidence-item">
          <div class="evidence-quote">${esc(quote)}</div>
          <div class="ov-type-row" style="gap:6px">
            <span class="origin-tag ${verified ? 'source' : 'unverified'}">${verified ? '原文命中' : '未在原文校验'}</span>
            ${e.document_title ? `<span class="muted" style="font-size:11px">${esc(e.document_title)}</span>` : ''}
            ${docId && quote ? `<button class="evidence-link" type="button" data-evidence-doc="${Number(docId)}" data-evidence-quote="${esc(quote)}">查看原文</button>` : ''}
          </div>
        </div>`;
    }).join('');
  }

  function classificationHtml(cls) {
    if (!cls || typeof cls !== 'object') return '';
    const bits = [];
    const conf = typeof cls.confidence === 'number' ? `${Math.round(cls.confidence * 100)}%` : '';
    if (cls.reason) bits.push(`<div class="ov-type-row"><span class="ov-k">判断依据</span><span class="ov-v">${esc(cls.reason)}</span></div>`);
    if (conf) bits.push(`<div class="ov-type-row"><span class="ov-k">置信度</span><span class="ov-v">${esc(conf)}${cls.source ? ` · ${esc(typeSourceLabel(cls.source, cls))}` : ''}</span></div>`);
    if (cls.mixed) bits.push('<div class="ov-type-row"><span class="ov-k">混合资料</span><span class="ov-v">这份资料同时包含多种类型特征；建议拆成多份分别生成，或选择主导类型后生成（可随时修改）。</span></div>');
    const ev = evidenceItemsHtml(cls.evidence || []);
    if (ev) bits.push(`<div class="ov-type-row"><span class="ov-k">原文依据</span><span class="ov-v"><div class="evidence-list">${ev}</div></span></div>`);
    return bits.join('');
  }

  // 在原文中定位引文：优先逐字匹配，失败时容忍空白 / 换行差异（后端校验已去空白标点）
  function locateQuoteRange(text, quote) {
    const q = String(quote || '');
    if (!q) return null;
    const idx = text.indexOf(q);
    if (idx >= 0) return [idx, idx + q.length];
    const parts = q.split(/\s+/).filter(Boolean).map((s) => s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'));
    if (!parts.length) return null;
    try {
      const m = new RegExp(parts.join('\\s*')).exec(text);
      if (m) return [m.index, m.index + m[0].length];
    } catch { /* 忽略正则异常 */ }
    return null;
  }

  async function openEvidenceSource(docId, quote) {
    try {
      const doc = await api(`/api/documents/${docId}/text`);
      const text = String(doc.text || doc.raw_text || '');
      const q = String(quote || '');
      let html = esc(text);
      const range = q ? locateQuoteRange(text, q) : null;
      if (range) {
        html = `${esc(text.slice(0, range[0]))}<mark id="evidence-mark">${esc(text.slice(range[0], range[1]))}</mark>${esc(text.slice(range[1]))}`;
      }
      openDialog({
        title: `原文定位 · ${doc.title || '资料'}`,
        hideCancel: true,
        confirmText: '关闭',
        html: `<p class="field-hint">${range ? '已在原文中高亮命中片段（黄色标记）。' : '这段引文未在原文中逐字命中，下面显示资料全文供核对。'}</p>
          <div class="doc-source-view" id="doc-source-view">${html}</div>`,
        onConfirm: (_v, h) => h.close(),
      });
      setTimeout(() => {
        const mark = document.getElementById('evidence-mark');
        if (mark && mark.scrollIntoView) mark.scrollIntoView({ block: 'center' });
      }, 60);
    } catch (err) { toast(err.message, 'error'); }
  }

  function learnerDefaults() {
    const meta = state.meta || {};
    return {
      defaults: meta.learner_defaults || { goal: '理解', detail: '标准', stage: '' },
      goals: meta.learner_goals || ['了解', '理解', '掌握', '迁移'],
      details: meta.learner_details || ['精简', '标准', '详细'],
      stages: meta.learner_stages || ['', '小学', '初中', '高中', '大学', '其他', '不指定'],
    };
  }

  function learnerFieldsHtml(prefix, profile = {}) {
    const ld = learnerDefaults();
    const p = profile || {};
    const goal = p.goal || ld.defaults.goal || '理解';
    const detail = p.detail || ld.defaults.detail || '标准';
    const stage = p.stage || '';
    const opts = (arr, cur, labels) => arr.map((v) => {
      const label = labels ? (labels[v] !== undefined ? labels[v] : v) : (v === '' ? '不指定' : v);
      return `<option value="${esc(v)}" ${String(cur || '') === String(v) ? 'selected' : ''}>${esc(label)}</option>`;
    }).join('');
    const stageLabels = { '': '不指定' };
    return `
      <div class="learner-grid">
        <label class="field learner-wide"><span class="field-label">已有知识 <em class="learner-known-required hidden">（问题类型必填）</em></span>
          <textarea id="${prefix}-known" class="textarea" rows="2" maxlength="600" placeholder="例如：只学过一元一次方程，没接触过坐标系">${esc(p.known || '')}</textarea></label>
        <label class="field"><span class="field-label">目标理解程度</span><select id="${prefix}-goal" class="input select">${opts(ld.goals, goal)}</select></label>
        <label class="field"><span class="field-label">期望详细程度</span><select id="${prefix}-detail" class="input select">${opts(ld.details, detail)}</select></label>
        <label class="field"><span class="field-label">学段</span><select id="${prefix}-stage" class="input select">${opts(ld.stages, stage, stageLabels)}</select></label>
        <label class="field learner-wide"><span class="field-label">允许使用的方法（可选）</span>
          <input id="${prefix}-methods" class="input" type="text" maxlength="400" value="${esc(p.methods || '')}" placeholder="例如：只用初等代数，不使用微积分"></label>
      </div>`;
  }

  function readLearnerForm(prefix) {
    const val = (id) => { const el = document.getElementById(`${prefix}-${id}`); return el ? el.value : ''; };
    return {
      known: val('known').trim(),
      goal: val('goal') || '理解',
      detail: val('detail') || '标准',
      methods: val('methods').trim(),
      stage: val('stage') || '',
    };
  }

  function limitsFieldsHtml(prefix, limits = {}) {
    const meta = state.meta || {};
    const defaults = meta.default_max_nodes || {};
    return `
      <div class="learner-grid">
        <label class="field"><span class="field-label">最多节点数</span>
          <input id="${prefix}-max-nodes" class="input" type="number" min="1" max="500" step="1" value="${esc(limits.max_nodes ?? '')}" placeholder="默认：${esc(String(defaults.knowledge || 20))}"></label>
        <label class="field"><span class="field-label">费用上限（元）</span>
          <input id="${prefix}-max-cost" class="input" type="number" min="0.01" max="1000" step="0.1" value="${esc(limits.max_cost ?? '')}" placeholder="默认：${esc(String(meta.default_max_cost ?? 0.5))}"></label>
      </div>`;
  }

  function readLimitsForm(prefix, graphType) {
    const nodesEl = document.getElementById(`${prefix}-max-nodes`);
    const costEl = document.getElementById(`${prefix}-max-cost`);
    const out = {};
    const n = nodesEl ? Number(nodesEl.value) : NaN;
    const c = costEl ? Number(costEl.value) : NaN;
    if (nodesEl && nodesEl.value !== '' && Number.isFinite(n)) out.max_nodes = Math.round(n);
    if (costEl && costEl.value !== '' && Number.isFinite(c)) out.max_cost = c;
    return Object.keys(out).length ? out : null;
  }

  function learnerSummary(profile) {
    const p = profile || {};
    const bits = [];
    if (p.known) bits.push(`已有知识：${p.known}`);
    if (p.goal) bits.push(`目标：${p.goal}`);
    if (p.detail) bits.push(`详细程度：${p.detail}`);
    if (p.methods) bits.push(`允许方法：${p.methods}`);
    if (p.stage) bits.push(`学段：${p.stage}`);
    return bits.length ? bits.join(' · ') : '未设置（按默认）';
  }

  function bindEvidenceLinks(root) {
    (root || document).querySelectorAll('[data-evidence-doc]').forEach((btn) => {
      if (btn._boundEvidence) return;
      btn._boundEvidence = true;
      btn.addEventListener('click', (evt) => {
        evt.preventDefault();
        evt.stopPropagation();
        openEvidenceSource(Number(btn.dataset.evidenceDoc), btn.dataset.evidenceQuote || '');
      });
    });
  }

  function nodeById(id) { return state.graph.nodes.find((n) => n.id === id) || null; }
  function edgeById(id) { return state.graph.edges.find((e) => e.id === id) || null; }
  function isSelectedEdge(id) { return !!(state.selected && state.selected.kind === 'edge' && state.selected.id === id); }
  function isSelectedNode(id) { return !!(state.selected && state.selected.kind === 'node' && state.selected.id === id); }
  function currentEdge() { return state.selected && state.selected.kind === 'edge' ? edgeById(state.selected.id) : null; }
  function selectedConcept() { return state.selected && state.selected.kind === 'node' ? nodeById(state.selected.id) : null; }
  function modalOpen() { return MODAL_IDS.some((sel) => !$(sel).classList.contains('hidden')); }
  function overlayOpen() { return !!state.review || state.overviewOpen || modalOpen(); }

  function normalizeGraph(g) {
    return {
      map_id: g && g.map_id !== undefined ? g.map_id : null,
      nodes: (g && g.nodes) || [],
      edges: (g && g.edges) || [],
      groups: (g && g.groups) || [],
      refs: (g && g.refs) || [],
      entry: (g && g.entry) || null,
      graph_type: (g && g.graph_type) || 'knowledge',
      seq: (g && g.seq) || 0,
    };
  }

  /* ================================================================ 布局配置与位置存档 */

  function layoutCfg() { return window.UltimindLayout.mergeConfig(state.layoutConfig); }
  function nodeWidth(name) { return window.UltimindLayout.nodeWidth(name); }

  async function loadLayoutConfig() {
    // 可选文件：存在则合并进默认布局参数
    try {
      const resp = await fetch('/static/layout.config.json', { cache: 'no-store' });
      if (!resp.ok) { state.layoutConfig = {}; return; }
      const data = await resp.json();
      state.layoutConfig = data && typeof data === 'object' && !Array.isArray(data) ? data : {};
    } catch {
      state.layoutConfig = {};
    }
  }

  function graphSignature() {
    const cfg = JSON.stringify(window.UltimindLayout.mergeConfig(state.layoutConfig));
    const nodes = state.graph.nodes.map((n) => (
      `${n.id}:${n.name}:${n.group_id ?? ''}:${n.pos_x ?? ''}:${n.pos_y ?? ''}:${n.degree ?? ''}`
      + `:${n.entity_id ?? ''}:${n.node_kind ?? ''}:${n.mastery ?? ''}:${n.role ?? ''}`
      + `:${n.display || ''}:${n.auto_created ? 1 : 0}`
    )).join(',');
    const edges = state.graph.edges.map((e) => `${e.id}:${e.source}:${e.target}:${e.type}`).join(',');
    const groups = (state.graph.groups || []).map((g) => `${g.id}:${g.name}:${g.hub_id ?? ''}`).join(',');
    const entryId = state.graph.entry ? state.graph.entry.id : '';
    return `${state.graph.map_id || 0}|${state.graph.graph_type || 'knowledge'}|${nodes}|${edges}|${groups}|${entryId}|${cfg}`;
  }

  function computeLayout() {
    // AI 规划的入口概念优先（graph.entry）；layout.config.json 里显式写了 entry 时仍以配置为准
    const cfg = Object.assign({}, state.layoutConfig || {});
    if ((cfg.entry === null || cfg.entry === undefined || cfg.entry === '')
      && state.graph.entry && state.graph.entry.id !== undefined) {
      cfg.entry = state.graph.entry.id;
    }
    const L = window.UltimindLayout.compute(state.graph, cfg);
    (L.warnings || []).forEach((w) => console.warn('[Ultimind 布局]', w));
    state.layout = L;
    state.clusterOf = new Map();
    (L.clusters || []).forEach((c) => c.nodeIds.forEach((nid) => state.clusterOf.set(nid, c)));
    return L;
  }

  function clusterOfNode(nid) { return state.clusterOf ? state.clusterOf.get(nid) || null : null; }

  function loadPositions(mapId) {
    try {
      const all = JSON.parse(localStorage.getItem(POS_KEY) || '{}');
      const raw = all && all[mapId];
      return raw && raw.nodes ? raw : null;
    } catch { return null; }
  }

  function savePositions() {
    const cy = state.cy;
    const mapId = state.currentMapId;
    if (!cy || !state.layoutSig || !mapId) return;
    const pos = {};
    cy.nodes().forEach((n) => {
      const nid = n.data('nid');
      if (nid === undefined) return;
      const p = n.position();
      pos[nid] = { x: Math.round(p.x), y: Math.round(p.y) };
    });
    try {
      let all = {};
      try { all = JSON.parse(localStorage.getItem(POS_KEY) || '{}') || {}; } catch { all = {}; }
      all[mapId] = { sig: state.layoutSig, nodes: pos };
      localStorage.setItem(POS_KEY, JSON.stringify(all));
    } catch { /* 忽略存储失败 */ }
  }

  // 依据当前真实节点坐标计算入口徽标位置：优先放在节点正上方
  function badgePosition(nodesPos) {
    const L = state.layout;
    if (!L || L.entry === null || L.entry === undefined) return null;
    const entryNode = nodeById(L.entry);
    const p = nodesPos[L.entry];
    if (!entryNode || !p) return null;
    const halfW = nodeWidth(entryNode.name) / 2 + 10;
    const halfH = NODE_H / 2 + 10;
    const candidates = [
      { x: p.x, y: p.y - NODE_H / 2 - BADGE_H / 2 - 8 },
      { x: p.x, y: p.y + NODE_H / 2 + BADGE_H / 2 + 8 },
      { x: p.x + halfW + BADGE_W / 2 - 2, y: p.y },
      { x: p.x - halfW - BADGE_W / 2 + 2, y: p.y },
    ];
    return candidates[0];
  }

  // 根据真实节点当前位置重算入口徽标、边界角标与折叠角标（初始渲染 / 拖动节点后调用）
  function refreshSatellites() {
    const cy = state.cy;
    const L = state.layout;
    if (!cy || !L) return;
    const nodesPos = {};
    const widthOf = (nid) => {
      const el = cy.$id(`n${nid}`);
      return el.length ? el.data('w') : nodeWidth((nodeById(nid) || {}).name);
    };
    cy.nodes('[kind = "concept"]').forEach((n) => {
      const p = n.position();
      nodesPos[n.data('nid')] = { x: p.x, y: p.y };
    });
    const badge = badgePosition(nodesPos);
    cy.batch(() => {
      const badgeEl = cy.$id('badge:entry');
      if (badgeEl.length && badge) badgeEl.position(badge);
      (L.boundaryIds || []).forEach((nid) => {
        const el = cy.$id(`badge:b${nid}`);
        const host = cy.$id(`n${nid}`);
        if (el.length && host.length) {
          el.position(boundaryBadgePos(nid, host.position(), host.data('w') || nodeWidth((nodeById(nid) || {}).name)));
        }
      });
      Object.keys(L.foldMap || {}).forEach((nidStr) => {
        const nid = Number(nidStr);
        const el = cy.$id(`fold:n${nid}`);
        const host = cy.$id(`n${nid}`);
        if (el.length && host.length) {
          el.position({ x: host.position().x + (host.data('w') || nodeWidth((nodeById(nid) || {}).name)) / 2 + 20, y: host.position().y });
        }
      });
    });
  }

  /* ================================================================ 顶栏与侧栏：文件夹树 */

  function renderStatus() {
    const status = state.status;
    if (!status) return;
    const modeBadge = $('#mode-badge');
    const modelBadge = $('#model-badge');
    const banner = $('#config-banner');
    if (status.mode === 'mock') {
      modeBadge.textContent = '演示模式';
      modeBadge.className = 'badge warn';
      modeBadge.title = '当前使用内置示例数据，不调用真实模型';
      modelBadge.classList.add('hidden');
      banner.classList.add('hidden');
    } else {
      modeBadge.textContent = '本地 · 已连接模型';
      modeBadge.className = 'badge live';
      const mainModel = status.model || '';
      const chainModel = status.chain_model || mainModel;
      modelBadge.textContent = chainModel && chainModel !== mainModel
        ? `生成 ${mainModel} · 思维链 ${chainModel}`
        : mainModel;
      modelBadge.title = `生成脑图模型：${mainModel}\n思维链 / 因果推导模型：${chainModel}`;
      modelBadge.classList.remove('hidden');
      if (!status.key_configured) {
        banner.textContent = '尚未配置 API Key：请点右上角齿轮在设置里填写，或编辑 ultimind/.env 的 ULTIMIND_API_KEY 并把 ULTIMIND_MOCK 改为 0，然后重启服务。';
        banner.classList.remove('hidden');
      } else banner.classList.add('hidden');
    }
  }

  function currentGraphType() {
    return (state.graph && state.graph.graph_type) || 'knowledge';
  }

  function renderLegend() {
    const list = $('#legend-list');
    if (!list) return;
    const types = (state.meta && state.meta.relation_types) || {};
    const gt = currentGraphType();
    // on_graph === false 的类型（如 related）不画线，不在图例里占位；其余按当前图类型过滤
    list.innerHTML = Object.entries(types).filter(([, meta]) => (
      meta.on_graph !== false && (!Array.isArray(meta.graphs) || meta.graphs.includes(gt))
    )).map(([type, meta]) => `
      <li class="legend-item" data-type="${esc(type)}" title="${esc(meta.desc || '')}">
        <span class="legend-swatch" style="border-color:${esc(meta.color)};background:${esc(meta.color)}"></span>
        <span class="legend-label">${esc((meta.label_by_graph && meta.label_by_graph[gt]) || meta.label)}</span>
        <span class="legend-desc">${esc(meta.desc || '')}</span>
      </li>`).join('');
    list.querySelectorAll('.legend-item').forEach((li) => {
      if (state.hiddenTypes.has(li.dataset.type)) li.classList.add('off');
      li.addEventListener('click', () => {
        const type = li.dataset.type;
        if (state.hiddenTypes.has(type)) state.hiddenTypes.delete(type);
        else state.hiddenTypes.add(type);
        li.classList.toggle('off');
        applyTypeVisibility();
      });
    });
  }

  // 统一可见性：图例隐藏的关系类型 + 大图导航（折叠 / 隐藏已掌握）。只改 display，不改布局坐标。
  function applyTypeVisibility() {
    const cy = state.cy;
    if (!cy) return;
    const hidden = hiddenViewNodes();
    const folded = new Set(foldedRoots());
    const L = state.layout || {};
    const hid = (nid) => hidden.has(nid);
    cy.batch(() => {
      // 概念节点
      cy.nodes('[kind = "concept"]').forEach((el) => {
        if (hid(el.data('nid'))) el.style('display', 'none');
        else el.removeStyle('display');
      });
      // 入口徽标 / 已掌握角标
      const entryBadge = cy.$id('badge:entry');
      if (entryBadge.length) {
        const entryHidden = L.entry !== null && L.entry !== undefined && hid(L.entry);
        if (entryHidden) entryBadge.style('display', 'none'); else entryBadge.removeStyle('display');
      }
      cy.nodes('.boundary-badge').forEach((el) => {
        if (hid(el.data('host'))) el.style('display', 'none'); else el.removeStyle('display');
      });
      // 普通关系边：类型被图例隐藏 或 任一端点被隐藏
      cy.edges('[kind = "edge"]').forEach((el) => {
        const s = Number(String(el.data('source') || '').replace(/^n/, ''));
        const t = Number(String(el.data('target') || '').replace(/^n/, ''));
        if (state.hiddenTypes.has(el.data('type')) || hid(s) || hid(t)) el.style('display', 'none');
        else el.removeStyle('display');
      });
      // 分组岛容器（知识点图折叠整组时隐藏容器）
      cy.nodes('[kind = "cluster"]').forEach((el) => {
        if (folded.has(`g:${el.id()}`)) el.style('display', 'none'); else el.removeStyle('display');
      });
      // 折叠角标：仅当前折叠的根显示
      cy.nodes('[kind = "fold"]').forEach((el) => {
        if (folded.has(el.data('foldKey'))) el.removeStyle('display'); else el.style('display', 'none');
      });
    });
  }

  /* ================================================================ 大图导航（纯视图：折叠 / 聚焦路径 / 隐藏已掌握 / 返回栈） */

  function resetViewForMap() {
    const prefs = state.currentMapId ? loadViewPrefs(state.currentMapId) : { collapsed: [], hiddenKnown: false };
    state.view = freshViewState();
    state.view.mapId = state.currentMapId;
    state.view.hiddenKnown = !!prefs.hiddenKnown;
    state.view.collapsed = new Set(prefs.collapsed);
  }

  function layoutFoldMap() {
    const L = state.layout;
    return (L && L.foldMap) || {};
  }

  // 折叠时把挂在被隐藏节点旁的小概念一并隐藏（小概念不参与聚类 / foldMap，靠 anchorId 归属）
  function expandFoldWithSmall(ids) {
    const L = state.layout || {};
    const out = new Set(ids || []);
    const smallIds = (state.graph && state.graph.nodes || [])
      .filter((n) => (n.display || 'normal') === 'small')
      .map((n) => n.id);
    let changed = true;
    while (changed) {
      changed = false;
      for (const sid of smallIds) {
        if (out.has(sid)) continue;
        const info = L.nodes && L.nodes[sid];
        const anchor = info && info.anchorId;
        if (anchor !== undefined && anchor !== null && out.has(anchor)) {
          out.add(sid);
          changed = true;
        }
      }
    }
    return [...out];
  }

  // 折叠项 key：'n:<概念id>'（课程侧枝 / 问题图 requires 子树）或 'g:<分组岛id>'（知识点分组）
  function foldDescendants(key) {
    const L = state.layout;
    if (!L) return [];
    const s = String(key || '');
    if (s.startsWith('g:')) {
      const cid = s.slice(2);
      const c = (L.clusters || []).find((x) => x.id === cid);
      if (!c) return [];
      const ids = new Set(c.nodeIds || []);
      // 同一分组岛里的小概念（不在 cluster.nodeIds 里）也要一起折叠
      Object.keys(L.nodes || {}).forEach((k) => {
        const info = L.nodes[k];
        if (info && info.clusterId === cid && info.anchorId !== undefined) ids.add(Number(k));
      });
      return expandFoldWithSmall([...ids]);
    }
    if (s.startsWith('n:')) {
      const nid = Number(s.slice(2));
      return expandFoldWithSmall((layoutFoldMap()[nid] || []).slice());
    }
    return [];
  }

  // 丢弃已失效的折叠项（节点被删、分组变化、图类型改变等）
  function pruneCollapsed() {
    const v = state.view;
    if (!v || !state.layout || !state.cy) return;
    const fm = layoutFoldMap();
    const clusterIds = new Set((state.layout.clusters || []).map((c) => c.id));
    const valid = new Set();
    for (const key of v.collapsed) {
      const s = String(key);
      if (s.startsWith('g:')) { if (clusterIds.has(s.slice(2))) valid.add(s); }
      else if (s.startsWith('n:')) { const nid = Number(s.slice(2)); if (nodeById(nid) && (fm[nid] || []).length) valid.add(s); }
    }
    v.collapsed = valid;
  }

  function foldedRoots() {
    return [...state.view.collapsed].filter((k) => foldDescendants(k).length > 0);
  }

  function hiddenViewNodes() {
    const hidden = new Set();
    const L = state.layout;
    if (!L) return hidden;
    if (state.view.hiddenKnown) {
      (L.boundaryIds || []).forEach((nid) => hidden.add(nid));
      state.graph.nodes.forEach((n) => { if (n.mastery === 'known') hidden.add(n.id); });
    }
    for (const key of state.view.collapsed) foldDescendants(key).forEach((nid) => hidden.add(nid));
    return hidden;
  }

  function selectedFoldKey() {
    const L = state.layout;
    const sel = state.selected;
    if (!L || !sel || sel.kind !== 'node') return null;
    const nid = sel.id;
    if (L.mode === 'course-flow' || L.mode === 'question-dag') {
      if ((layoutFoldMap()[nid] || []).length) return `n:${nid}`;
      return null;
    }
    const c = clusterOfNode(nid);
    return c ? `g:${c.id}` : null;
  }

  function viewSnapshot() {
    const cy = state.cy;
    let zoom = null;
    let pan = null;
    if (cy) { try { zoom = cy.zoom(); pan = { ...cy.pan() }; } catch { /* 忽略 */ } }
    const f = state.view.focus;
    return {
      collapsed: [...state.view.collapsed],
      focus: f ? { targetId: f.targetId, nodeIds: [...f.nodeIds], edgeIds: [...f.edgeIds], crumbs: [...f.crumbs] } : null,
      selected: state.selected ? { ...state.selected } : null,
      zoom,
      pan,
    };
  }

  function pushViewStack() {
    const v = state.view;
    if (!v) return;
    const snap = viewSnapshot();
    const top = v.stack[v.stack.length - 1];
    // 去重只看视图状态（折叠 / 聚焦 / 选中），忽略镜头位置：
    // 否则聚焦后自动 fit 改变缩放平移，再次聚焦会压入「看似相同」的快照，导致返回要按两次
    const sig = (s) => JSON.stringify([s.collapsed, s.focus, s.selected]);
    if (top && sig(top) === sig(snap)) return;
    v.stack.push(snap);
    if (v.stack.length > 20) v.stack.splice(0, v.stack.length - 20);
  }

  // 视图栈返回：恢复上一次的折叠 / 聚焦 / 选中 / 镜头位置
  async function viewBack() {
    const v = state.view;
    if (!v.stack.length) return;
    const snap = v.stack.pop();
    v.collapsed = new Set(snap.collapsed || []);
    v.focus = snap.focus || null;
    saveViewPrefs();
    applyTypeVisibility();
    applyFocusHighlight();
    if (snap.selected && snap.selected.kind === 'node' && nodeById(snap.selected.id)) {
      await selectNode(snap.selected.id, { fromBack: true });
    } else if (snap.selected && snap.selected.kind === 'edge' && edgeById(snap.selected.id)) {
      await selectEdge(snap.selected.id, { fromBack: true });
    } else {
      clearSelection({ silent: true });
    }
    const cy = state.cy;
    if (cy && snap.zoom && snap.pan) {
      try { cy.zoom(snap.zoom); cy.pan(snap.pan); } catch { /* 忽略 */ }
    }
    updateNavUi();
  }

  function foldKey(key) {
    const v = state.view;
    const desc = foldDescendants(key);
    if (!desc.length || v.collapsed.has(key)) return;
    pushViewStack();
    v.collapsed.add(key);
    saveViewPrefs();
    applyTypeVisibility();
    const sel = state.selected;
    if (sel && sel.kind === 'node' && desc.includes(sel.id)) clearSelection({ silent: true });
    if (v.focus && v.focus.nodeIds.some((id) => desc.includes(id) && id !== v.focus.targetId)) {
      v.focus = null;
      applyFocusHighlight();
    }
    updateNavUi();
    toast(`已折叠：隐藏 ${desc.length} 个下级概念（点「+${desc.length}」角标展开）`);
  }

  function expandFold(key) {
    const v = state.view;
    if (!v.collapsed.has(key)) return;
    const desc = foldDescendants(key);
    pushViewStack();
    v.collapsed.delete(key);
    saveViewPrefs();
    applyTypeVisibility();
    updateNavUi();
    toast(`已展开：显示 ${desc.length} 个概念`);
  }

  function toggleFold() {
    const key = selectedFoldKey();
    if (!key) {
      toast('当前选中的概念没有可折叠的下级分支或分组', 'error');
      return;
    }
    if (state.view.collapsed.has(key)) expandFold(key);
    else foldKey(key);
  }

  function toggleHideKnown() {
    const v = state.view;
    pushViewStack();
    v.hiddenKnown = !v.hiddenKnown;
    saveViewPrefs();
    applyTypeVisibility();
    const knownCount = (state.layout && (state.layout.boundaryIds || []).length) || state.graph.nodes.filter((n) => n.mastery === 'known').length;
    if (v.hiddenKnown) {
      const known = new Set(state.graph.nodes.filter((n) => n.mastery === 'known').map((n) => n.id));
      (state.layout && state.layout.boundaryIds || []).forEach((id) => known.add(id));
      const sel = state.selected;
      if (sel && sel.kind === 'node' && known.has(sel.id)) clearSelection({ silent: true });
      toast(`已隐藏 ${known.size} 个已掌握节点（布局位置不变）`);
    } else {
      toast('已显示全部已掌握概念');
    }
    updateNavUi();
  }

  // 最短路径（BFS）：startIds 任一 → targetId；adj: Map<from, [{to, edge}]>
  function shortestPath(startIds, targetId, adj) {
    const queue = [];
    const prev = new Map();
    for (const s of startIds) {
      if (prev.has(s)) continue;
      prev.set(s, null);
      queue.push(s);
    }
    while (queue.length) {
      const u = queue.shift();
      if (u === targetId) {
        const nodes = [];
        const edges = [];
        let cur = targetId;
        while (cur !== null && cur !== undefined) {
          nodes.push(cur);
          const pe = prev.get(cur);
          if (pe && pe.from !== null && pe.from !== undefined) edges.push(pe.edge);
          cur = pe ? pe.from : null;
        }
        return { nodes: nodes.reverse(), edges: edges.reverse() };
      }
      for (const link of adj.get(u) || []) {
        if (prev.has(link.to)) continue;
        prev.set(link.to, { from: u, edge: link.edge });
        queue.push(link.to);
      }
    }
    return null;
  }

  // 按图类型取「入口 → 目标概念」的路径：
  //   问题图：question →(has_answer / has_step / step_uses / requires)→ 目标
  //   课程图：主干源点 →(precedes)→ … →(挂接边)→ 侧枝目标
  //   知识点：入口 →(任意画布边)→ 目标
  function computeFocusPath(nid) {
    const L = state.layout;
    if (!L || !nodeById(nid)) return null;
    const mode = L.mode || 'islands';
    const adj = new Map();
    const addDir = (from, to, e) => {
      if (!adj.has(from)) adj.set(from, []);
      adj.get(from).push({ to, edge: e.id });
    };
    const addUndir = (a, b, e) => { addDir(a, b, e); addDir(b, a, e); };
    let starts = [];
    if (mode === 'question-dag') {
      // 新问题图：stem_group →(contains_question)→ question →(has_step)→ 首步 →(step_next)→ … → 答案；
      // 步骤/答案 →(step_uses)→ 条件/知识；知识 →(requires)→ 前置知识；
      // 条件 →(derives)→ 条件；推导步骤与派生条件同属一个分支回路（步骤 ↔ 条件 双向可达）。
      const isNewStructure = state.graph.nodes.some((n) => n.node_kind === 'stem_group' && (n.display || 'normal') === 'normal');
      if (isNewStructure) {
        const disp = new Map(state.graph.nodes.map((n) => [n.id, n.display || 'normal']));
        const allowed = new Set(['contains_question', 'has_step', 'step_next', 'step_uses', 'derives', 'requires']);
        state.graph.edges.forEach((e) => {
          if (!allowed.has(e.type)) return;
          if (disp.get(e.source) !== 'normal' || disp.get(e.target) !== 'normal') return;
          if (e.type === 'step_uses') addUndir(e.source, e.target, e);
          else addDir(e.source, e.target, e);
        });
        starts = state.graph.nodes
          .filter((n) => n.node_kind === 'stem_group' && (n.display || 'normal') === 'normal')
          .map((n) => n.id);
        if (!starts.length) starts = state.graph.nodes.filter((n) => n.node_kind === 'question').map((n) => n.id);
        if (!starts.length && L.entry !== null && L.entry !== undefined) starts = [L.entry];
      } else {
        const allowed = new Set(['has_answer', 'has_step', 'step_uses', 'requires']);
        state.graph.edges.forEach((e) => { if (allowed.has(e.type)) addDir(e.source, e.target, e); });
        starts = state.graph.nodes.filter((n) => n.node_kind === 'question').map((n) => n.id);
        if (!starts.length && L.entry !== null && L.entry !== undefined) starts = [L.entry];
      }
    } else if (mode === 'course-flow') {
      const trunk = new Set(L.trunkIds || []);
      state.graph.edges.forEach((e) => {
        if (e.type === 'precedes') addDir(e.source, e.target, e);
        else if (!trunk.has(e.source) || !trunk.has(e.target)) addUndir(e.source, e.target, e);
      });
      const hasPred = new Set();
      state.graph.edges.forEach((e) => { if (e.type === 'precedes' && trunk.has(e.target)) hasPred.add(e.target); });
      starts = (L.trunkIds || []).filter((id) => !hasPred.has(id));
      if (!starts.length && (L.trunkIds || []).length) starts = [L.trunkIds[0]];
    } else {
      state.graph.edges.forEach((e) => addUndir(e.source, e.target, e));
      starts = (L.entry !== null && L.entry !== undefined) ? [L.entry] : [];
      if (!starts.length) {
        // 旧图（v0.6 之前生成）可能没有入口概念：退回「目标所在分组的枢纽」，再退回组内其他概念 / 全图度数最高的概念
        const cl = (L.clusters || []).find((c) => (c.nodeIds || []).includes(nid));
        const hubId = cl && cl.hub !== undefined && cl.hub !== null ? cl.hub : null;
        if (hubId !== null && hubId !== nid && nodeById(hubId)) starts = [hubId];
        if (!starts.length && cl) {
          const members = (cl.nodeIds || []).filter((id) => id !== nid && nodeById(id));
          if (members.length) starts = members;
        }
        if (!starts.length) {
          const deg = new Map();
          state.graph.edges.forEach((e) => {
            deg.set(e.source, (deg.get(e.source) || 0) + 1);
            deg.set(e.target, (deg.get(e.target) || 0) + 1);
          });
          let best = null;
          let bestD = 0;
          state.graph.nodes.forEach((n) => {
            if (n.id === nid) return;
            const d = deg.get(n.id) || 0;
            if (d > bestD) { bestD = d; best = n.id; }
          });
          if (best !== null) starts = [best];
        }
      }
    }
    if (!starts.length) return null;
    const path = shortestPath(starts, nid, adj);
    if (!path || !path.nodes.length) return null;
    return {
      targetId: nid,
      nodeIds: path.nodes,
      edgeIds: path.edges,
      crumbs: path.nodes.map((id) => (nodeById(id) || {}).name || `#${id}`),
    };
  }

  function applyFocusHighlight() {
    const cy = state.cy;
    if (!cy) return;
    const f = state.view.focus;
    cy.batch(() => {
      cy.elements().removeClass('dimmed focus-path focus-edge');
      if (!f) return;
      cy.elements().forEach((el) => {
        const skip = el.isNode() && ['cluster', 'badge', 'fold'].includes(el.data('kind'));
        if (!skip) el.addClass('dimmed');
      });
      (f.nodeIds || []).forEach((nid) => {
        const el = cy.$id(`n${nid}`);
        if (el.length) el.removeClass('dimmed').addClass('focus-path');
      });
      (f.edgeIds || []).forEach((eid) => {
        const el = cy.$id(`r${eid}`);
        if (el.length) {
          el.removeClass('dimmed').addClass('focus-edge');
          if (el.hasClass('cross-edge')) el.addClass('revealed');
        }
      });
    });
  }

  function focusOnSelected() {
    const sel = state.selected;
    if (!sel || sel.kind !== 'node') { toast('请先选中一个概念，再点「聚焦路径」', 'error'); return; }
    const path = computeFocusPath(sel.id);
    if (!path || path.nodeIds.length < 2) {
      toast('没有找到从入口到该概念的路径（可能不连通或它本身就是入口）', 'error');
      return;
    }
    pushViewStack();
    // 聚焦前自动展开挡住路径的折叠项
    const onPath = new Set(path.nodeIds);
    for (const key of [...state.view.collapsed]) {
      if (foldDescendants(key).some((id) => onPath.has(id) && id !== sel.id)) state.view.collapsed.delete(key);
    }
    state.view.focus = path;
    saveViewPrefs();
    applyTypeVisibility();
    applyFocusHighlight();
    const cy = state.cy;
    if (cy) {
      let eles = cy.collection();
      path.nodeIds.forEach((id) => { const el = cy.$id(`n${id}`); if (el.length) eles = eles.merge(el); });
      if (eles.length) cy.animate({ fit: { eles, padding: 80 }, duration: 260 });
    }
    updateNavUi();
    toast(`已聚焦路径：${path.crumbs.length} 个概念（Esc 或「退出聚焦」恢复）`);
  }

  function exitFocus() {
    const v = state.view;
    if (!v.focus) return;
    v.focus = null;
    applyFocusHighlight();
    updateNavUi();
    toast('已退出聚焦');
  }

  function updateNavUi() {
    const v = state.view;
    const hasMap = !!state.currentMapId && state.graph.nodes.length > 0;
    const overlay = !!state.review || state.overviewOpen;
    const backBtn = $('#btn-nav-back');
    if (backBtn) {
      backBtn.disabled = !v.stack.length;
      backBtn.title = v.stack.length ? `返回上一视图（Alt+←，还可返回 ${v.stack.length} 步）` : '返回上一视图（Alt+←）';
    }
    const detailBack = $('#detail-back');
    if (detailBack) {
      // 只有详情面板真正在展示概念/关系时才显示侧栏返回按钮；AI 面板 / 变更预览时隐藏，避免误触
      const showBack = v.stack.length > 0 && state.panelMode === 'detail' && !overlay;
      detailBack.classList.toggle('hidden', !showBack);
      detailBack.disabled = !showBack;
    }
    const foldKeySel = selectedFoldKey();
    const foldBtn = $('#btn-fold');
    if (foldBtn) {
      const folded = !!foldKeySel && v.collapsed.has(foldKeySel);
      foldBtn.disabled = !(hasMap && foldKeySel && !overlay);
      foldBtn.textContent = folded ? '⊞ 展开' : '⊟ 折叠';
      foldBtn.title = foldKeySel
        ? (folded ? '展开选中概念折叠的分支 / 分组' : '折叠选中概念的下级分支（知识点图折叠所在分组）')
        : '先选中一个可折叠的概念（课程侧枝 / 问题图前置子树 / 知识点分组）';
    }
    const focusBtn = $('#btn-focus');
    if (focusBtn) {
      focusBtn.disabled = !(hasMap && state.selected && state.selected.kind === 'node' && !overlay);
      focusBtn.classList.toggle('active', !!v.focus);
    }
    const hideBtn = $('#btn-hide-known');
    if (hideBtn) {
      const knownCount = state.graph.nodes.filter((n) => n.mastery === 'known').length
        || ((state.layout && (state.layout.boundaryIds || []).length) || 0);
      hideBtn.classList.toggle('active', !!v.hiddenKnown);
      hideBtn.setAttribute('aria-pressed', v.hiddenKnown ? 'true' : 'false');
      hideBtn.textContent = v.hiddenKnown ? `显示已掌握（${knownCount}）` : '隐藏已掌握';
      hideBtn.title = '隐藏已掌握的内容（只隐藏，不改变布局位置）';
    }
    const banner = $('#nav-banner');
    const text = $('#nav-banner-text');
    const exitBtn = $('#btn-exit-focus');
    if (banner && text) {
      const bits = [];
      if (v.focus) {
        const crumbs = v.focus.crumbs || [];
        const shown = crumbs.length > 6 ? [crumbs[0], '…', ...crumbs.slice(-4)] : crumbs;
        bits.push(`<b>聚焦路径</b>：${shown.map(esc).join(' › ')}`);
      }
      const roots = foldedRoots();
      if (roots.length) {
        let cnt = 0;
        roots.forEach((k) => { cnt += foldDescendants(k).length; });
        bits.push(`已折叠 ${roots.length} 处（隐藏 ${cnt} 个概念）`);
      }
      if (v.hiddenKnown) {
        const knownCount = state.graph.nodes.filter((n) => n.mastery === 'known').length
          || ((state.layout && (state.layout.boundaryIds || []).length) || 0);
        bits.push(`已隐藏 ${knownCount} 个已掌握节点（位置不变）`);
      }
      const show = hasMap && bits.length > 0 && !overlay;
      banner.classList.toggle('hidden', !show);
      text.innerHTML = bits.join(' <span class="nav-sep">·</span> ');
      if (exitBtn) exitBtn.classList.toggle('hidden', !v.focus);
    }
  }

  async function loadTree() {
    const data = await api('/api/tree');
    state.tree = { folders: data.folders || [], maps: data.maps || [] };
    renderTree();
  }

  function folderOptionsHtml(selectedId, { includeNone = true, noneLabel = '（不在文件夹）' } = {}) {
    const out = [];
    if (includeNone) out.push({ value: '', label: noneLabel });
    const byParent = new Map();
    state.tree.folders.forEach((f) => {
      const p = f.parent_id ?? null;
      if (!byParent.has(p)) byParent.set(p, []);
      byParent.get(p).push(f);
    });
    const seen = new Set();
    const walk = (pid, depth) => {
      (byParent.get(pid) || []).forEach((f) => {
        if (seen.has(f.id)) return;
        seen.add(f.id);
        out.push({ value: String(f.id), label: `${'　'.repeat(depth)}${f.name}` });
        walk(f.id, depth + 1);
      });
    };
    walk(null, 0);
    state.tree.folders.forEach((f) => { if (!seen.has(f.id)) out.push({ value: String(f.id), label: f.name }); });
    return out.map((o) => `<option value="${esc(o.value)}" ${String(selectedId ?? '') === o.value ? 'selected' : ''}>${esc(o.label)}</option>`).join('');
  }

  function renderTree() {
    const root = $('#tree-root');
    if (!root) return;
    const folders = state.tree.folders || [];
    const maps = state.tree.maps || [];
    $('#tree-empty').classList.toggle('hidden', folders.length + maps.length > 0);
    const childFolders = new Map();
    const childMaps = new Map();
    folders.forEach((f) => {
      const p = f.parent_id ?? null;
      if (!childFolders.has(p)) childFolders.set(p, []);
      childFolders.get(p).push(f);
    });
    maps.forEach((m) => {
      const p = m.folder_id ?? null;
      if (!childMaps.has(p)) childMaps.set(p, []);
      childMaps.get(p).push(m);
    });
    // 父文件夹缺失 / 成环的文件夹兜底挂到根级，保证不丢
    const reachable = new Set();
    const mark = (pid) => {
      (childFolders.get(pid) || []).forEach((f) => { if (!reachable.has(f.id)) { reachable.add(f.id); mark(f.id); } });
    };
    mark(null);
    folders.forEach((f) => {
      if (!reachable.has(f.id)) {
        if (!childFolders.has(null)) childFolders.set(null, []);
        childFolders.get(null).push(f);
        reachable.add(f.id);
        mark(f.id);
      }
    });

    const renderMapRow = (m) => {
      const active = m.id === state.currentMapId;
      const imps = m.active_imports || [];
      const busy = imps.some((i) => i.status === 'queued' || i.status === 'running');
      const failed = imps.some((i) => i.status === 'failed');
      const review = imps.some((i) => i.status === 'awaiting_review');
      const dot = busy ? '<span class="tree-busy" title="有导入正在处理"></span>'
        : failed ? '<span class="tree-error" title="有导入失败，可在简介页或文档库继续"></span>'
          : review ? '<span class="tree-review" title="有待审阅的导入"></span>' : '';
      return `<li class="tree-map ${active ? 'active' : ''}" data-map-id="${m.id}">
        <div class="tree-row tree-map-row">
          <button class="tree-caret leaf" type="button" tabindex="-1" aria-hidden="true">·</button>
          <span class="tree-icon" aria-hidden="true">${(m.doc_count || 0) > 0 ? '◆' : '◇'}</span>
          <span class="tree-name" data-open-map="${m.id}" title="${esc(m.title)} · ${m.node_count} 概念 / ${m.edge_count} 关系">${dot}${esc(m.title)}</span>
          <span class="tree-count">${m.node_count} 概念</span>
          <span class="tree-actions">
            <button class="tree-act" type="button" data-map-overview="${m.id}" title="简介页">ⓘ</button>
            <button class="tree-act" type="button" data-map-rename="${m.id}" title="重命名 / 移动到文件夹">✎</button>
            <button class="tree-act danger" type="button" data-map-delete="${m.id}" title="删除脑图">🗑</button>
          </span>
        </div>
      </li>`;
    };
    const rendered = new Set();
    const renderFolder = (f) => {
      if (rendered.has(f.id)) return '';
      rendered.add(f.id);
      const collapsed = state.collapse.has(f.id);
      const kidsF = (childFolders.get(f.id) || []).filter((k) => !rendered.has(k.id));
      const kidsM = childMaps.get(f.id) || [];
      const inner = [...kidsF.map(renderFolder), ...kidsM.map(renderMapRow)].join('');
      return `<li class="tree-folder" data-folder-id="${f.id}">
        <div class="tree-row tree-folder-row">
          <button class="tree-caret" type="button" data-toggle-folder="${f.id}" title="${collapsed ? '展开' : '收起'}">${collapsed ? '▸' : '▾'}</button>
          <span class="tree-icon" aria-hidden="true">▸</span>
          <span class="tree-name" data-toggle-folder="${f.id}" title="${esc(f.name)}">${esc(f.name)}</span>
          <span class="tree-count">${kidsF.length + kidsM.length}</span>
          <span class="tree-actions">
            <button class="tree-act" type="button" data-new-folder="${f.id}" title="新建子文件夹">＋</button>
            <button class="tree-act" type="button" data-rename-folder="${f.id}" title="重命名">✎</button>
            <button class="tree-act danger" type="button" data-delete-folder="${f.id}" title="删除文件夹">🗑</button>
          </span>
        </div>
        ${collapsed || !inner ? '' : `<ul class="tree-children">${inner}</ul>`}
      </li>`;
    };
    const roots = [...(childFolders.get(null) || []).map(renderFolder), ...(childMaps.get(null) || []).map(renderMapRow)].join('');
    root.innerHTML = roots;
  }

  /* ================================================================ 通用对话框（确认 / 输入 / 危险提示） */

  function openDialog(cfg) {
    state.dialog = cfg || {};
    const d = state.dialog;
    $('#dialog-title').textContent = d.title || '请确认';
    $('#dialog-body').innerHTML = d.html || '';
    $('#dialog-confirm').textContent = d.confirmText || '确认';
    $('#dialog-confirm').className = `btn ${d.danger ? 'danger' : 'primary'}`;
    $('#dialog-confirm').disabled = false;
    $('#dialog-cancel').classList.toggle('hidden', d.hideCancel === true);
    $('#dialog-cancel').textContent = d.cancelText || '取消';
    $('#dialog-error').classList.add('hidden');
    $('#dialog-error').textContent = '';
    const fieldsEl = $('#dialog-fields');
    fieldsEl.innerHTML = (d.fields || []).map((f) => {
      const label = `<span class="field-label">${esc(f.label || '')}</span>`;
      if (f.type === 'textarea') {
        return `<label class="field">${label}<textarea class="textarea" data-dialog-field="${esc(f.key)}" placeholder="${esc(f.placeholder || '')}">${esc(f.value ?? '')}</textarea></label>`;
      }
      if (f.type === 'select') {
        const opts = (f.options || []).map((o) => `<option value="${esc(o.value)}" ${String(o.value) === String(f.value ?? '') ? 'selected' : ''}>${esc(o.label)}</option>`).join('');
        return `<label class="field">${label}<select class="input select" data-dialog-field="${esc(f.key)}">${opts}</select></label>`;
      }
      return `<label class="field">${label}<input class="input" type="text" data-dialog-field="${esc(f.key)}" value="${esc(f.value ?? '')}" placeholder="${esc(f.placeholder || '')}" maxlength="${f.maxlength || 120}"></label>`;
    }).join('');
    $('#dialog-modal').classList.remove('hidden');
    setTimeout(() => {
      const first = fieldsEl.querySelector('[data-dialog-field]');
      if (first) { first.focus({ preventScroll: true }); if (first.select) first.select(); }
      else $('#dialog-confirm').focus({ preventScroll: true });
    }, 30);
  }

  function closeDialog() {
    $('#dialog-modal').classList.add('hidden');
    state.dialog = null;
  }

  function dialogValues() {
    const values = {};
    $('#dialog-fields').querySelectorAll('[data-dialog-field]').forEach((el) => { values[el.dataset.dialogField] = el.value; });
    return values;
  }

  let dialogBusy = false;
  async function confirmDialog() {
    const d = state.dialog;
    if (!d || dialogBusy) return;
    const errEl = $('#dialog-error');
    errEl.classList.add('hidden');
    dialogBusy = true;
    const btn = $('#dialog-confirm');
    const oldText = btn.textContent;
    btn.disabled = true;
    btn.textContent = '处理中…';
    try {
      await d.onConfirm(dialogValues(), {
        close: closeDialog,
        error: (msg) => { errEl.textContent = msg; errEl.classList.remove('hidden'); },
      });
    } catch (err) {
      errEl.textContent = err.message || String(err);
      errEl.classList.remove('hidden');
    } finally {
      dialogBusy = false;
      if (state.dialog === d) {
        btn.disabled = false;
        btn.textContent = oldText;
      }
    }
  }

  /* ================================================================ 脑图与文件夹操作 */

  async function promptNewFolder(parentId = null) {
    openDialog({
      title: parentId ? '新建子文件夹' : '新建文件夹',
      fields: [{ key: 'name', label: '文件夹名称', placeholder: '例如：化学', maxlength: 60 }],
      confirmText: '创建',
      onConfirm: async (v, h) => {
        const name = (v.name || '').trim();
        if (!name) { h.error('请填写文件夹名称'); return; }
        await api('/api/folders', { method: 'POST', body: { name, parent_id: parentId } });
        h.close();
        if (parentId) state.collapse.delete(parentId);
        await loadTree();
        toast(`已新建文件夹「${name}」`);
      },
    });
  }

  async function promptRenameFolder(folderId) {
    const f = state.tree.folders.find((x) => x.id === folderId);
    if (!f) return;
    openDialog({
      title: '重命名文件夹',
      fields: [{ key: 'name', label: '文件夹名称', value: f.name, maxlength: 60 }],
      confirmText: '保存',
      onConfirm: async (v, h) => {
        const name = (v.name || '').trim();
        if (!name) { h.error('请填写文件夹名称'); return; }
        await api(`/api/folders/${folderId}`, { method: 'PATCH', body: { name } });
        h.close();
        await loadTree();
        toast(`已重命名为「${name}」`);
      },
    });
  }

  async function requestDeleteFolder(folderId) {
    const f = state.tree.folders.find((x) => x.id === folderId);
    if (!f) return;
    const subCount = state.tree.folders.filter((x) => x.parent_id === folderId).length;
    const mapCount = state.tree.maps.filter((m) => m.folder_id === folderId).length;
    openDialog({
      title: `删除文件夹「${f.name}」？`,
      html: `<p>${subCount || mapCount
        ? `里面的 ${mapCount} 张脑图、${subCount} 个子文件夹会移到上一级文件夹，内容不会丢失。`
        : '这个文件夹是空的。'}</p>`,
      danger: true,
      confirmText: '删除文件夹',
      onConfirm: async (_v, h) => {
        await api(`/api/folders/${folderId}?confirm=true`, { method: 'DELETE' });
        h.close();
        await loadTree();
        toast(`已删除文件夹「${f.name}」，其中的脑图已移到上一级`);
      },
    });
  }

  async function createNewMap() {
    openDialog({
      title: '新建脑图',
      fields: [
        { key: 'title', label: '脑图标题', placeholder: '例如：化学 · 必修一', maxlength: 80 },
        { key: 'folder', label: '放在哪个文件夹（可选）', type: 'select', options: [] },
      ],
      confirmText: '创建',
      onConfirm: async (v, h) => {
        const title = (v.title || '').trim();
        if (!title) { h.error('请填写脑图标题'); return; }
        const folderId = v.folder ? Number(v.folder) : null;
        const created = await api('/api/maps', { method: 'POST', body: { title, folder_id: folderId } });
        h.close();
        await loadTree();
        await openMap(created.id);
        toast(`已新建脑图「${title}」；可以导入资料开始整理`);
      },
    });
    // 动态填充文件夹选项（openDialog 渲染时 state.tree 已加载）
    const sel = document.querySelector('[data-dialog-field="folder"]');
    if (sel) sel.innerHTML = folderOptionsHtml('', { includeNone: true, noneLabel: '（不在文件夹）' });
  }

  function openMapEditDialog(m) {
    openDialog({
      title: '编辑脑图信息',
      fields: [
        { key: 'title', label: '标题', value: m.title, maxlength: 80 },
        { key: 'description', label: '简介（可选）', type: 'textarea', value: m.description || '' },
        { key: 'folder', label: '所在文件夹', type: 'select', options: [] },
      ],
      confirmText: '保存',
      onConfirm: async (v, h) => {
        const title = (v.title || '').trim();
        if (!title) { h.error('请填写脑图标题'); return; }
        await api(`/api/maps/${m.id}`, {
          method: 'PATCH',
          body: { title, description: v.description || '', folder_id: v.folder ? Number(v.folder) : null },
        });
        h.close();
        await loadTree();
        if (state.currentMapId === m.id) {
          state.mapInfo = await api(`/api/maps/${m.id}`);
          if (state.overviewOpen) renderOverview();
        }
        toast('已保存脑图信息');
      },
    });
    const sel = document.querySelector('[data-dialog-field="folder"]');
    if (sel) sel.innerHTML = folderOptionsHtml(m.folder_id ?? '', { includeNone: true, noneLabel: '（不在文件夹）' });
  }

  async function requestDeleteMap(mapId) {
    const m = state.tree.maps.find((x) => x.id === mapId);
    let message = '';
    try {
      await api(`/api/maps/${mapId}`, { method: 'DELETE' });
      message = `删除脑图「${m ? m.title : mapId}」后可在提示条里撤销恢复。`;
    } catch (err) {
      if (err.status !== 409) { toast(err.message, 'error'); return; }
      message = err.message;
    }
    openDialog({
      title: `删除脑图「${m ? m.title : ''}」？`,
      html: `<p>${esc(message)}</p><p class="dl-reason">删除后脑图会从列表隐藏，可在提示条里点“撤销恢复”还原。</p>`,
      danger: true,
      confirmText: '确认删除',
      onConfirm: async (_v, h) => {
        await api(`/api/maps/${mapId}?confirm=true`, { method: 'DELETE' });
        h.close();
        const wasCurrent = state.currentMapId === mapId;
        if (wasCurrent) {
          state.overviewOpen = false;
          state.review = null;
          state.editMode = false;
          state.currentMapId = null;
          state.mapInfo = null;
          state.graph = normalizeGraph(null);
          destroyCy();
          resetRightPanel();
          clearSelection({ silent: true });
        }
        await Promise.all([loadTree(), loadDocs()]);
        if (wasCurrent) {
          const next = (state.tree.maps || [])[0];
          if (next) await openMap(next.id);
          else { updateGraphChrome(); renderEmptyState(); try { localStorage.removeItem(CUR_MAP_KEY); } catch { /* 忽略 */ } }
        }
        clearTimeout(toastTimer);
        toast(`已删除脑图「${m ? m.title : ''}」`, '', {
          label: '撤销恢复',
          onClick: async () => {
            try {
              await api(`/api/maps/${mapId}/restore`, { method: 'POST' });
              await loadTree();
              await openMap(mapId);
              toast(`已恢复脑图「${m ? m.title : ''}」`);
            } catch (err) { toast(err.message, 'error'); }
          },
        }, 9000);
      },
    });
  }

  function destroyCy() {
    if (state.cy) {
      try { state.cy.destroy(); } catch { /* 忽略 */ }
      state.cy = null;
    }
    resetZoomState();
    hideTip();
  }

  function clearCurrentMap() {
    state.currentMapId = null;
    state.mapInfo = null;
    state.overviewOpen = false;
    state.review = null;
    state.editMode = false;
    state.graph = normalizeGraph(null);
    resetViewForMap();
    destroyCy();
    resetRightPanel();
    clearSelection({ silent: true });
    try { localStorage.removeItem(CUR_MAP_KEY); } catch { /* 忽略 */ }
    updateGraphChrome();
    renderEmptyState();
    renderTree();
  }

  async function openMap(mapId, { layout = false } = {}) {
    if (!mapId) return;
    abortAllStreams();
    resetRightPanel();
    state.currentMapId = mapId;
    try { localStorage.setItem(CUR_MAP_KEY, String(mapId)); } catch { /* 忽略 */ }
    state.overviewOpen = false;
    state.review = null;
    state.editMode = false;
    state.relDetail = null;
    state.chainCache.clear();
    state.causalCache.clear();
    resetViewForMap();
    try {
      const [graph, info] = await Promise.all([api(`/api/maps/${mapId}/graph`), api(`/api/maps/${mapId}`)]);
      if (state.currentMapId !== mapId) return;
      state.graph = normalizeGraph(graph);
      state.mapInfo = info;
      clearSelection({ silent: true });
      renderTree();
      if (state.graph.nodes.length) renderGraph({ layout });
      else { destroyCy(); state.layout = null; state.layoutSig = ''; state.clusterOf = new Map(); renderedMapId = null; }
      updateGraphChrome();
      renderGroupPanel();
      renderEditPanels();
    } catch (err) {
      toast(err.message, 'error');
    }
  }

  // 每次写操作后的统一刷新：树、文档库、当前脑图（图 + 简介数据）
  async function refreshAfterChange({ message = '', layout = false, keepSelection = false, toastKind = '' } = {}) {
    if (message) toast(message, toastKind);
    try { await Promise.all([loadTree(), loadDocs()]); } catch { /* 列表刷新失败不阻塞图刷新 */ }
    const mapId = state.currentMapId;
    if (!mapId) { updateGraphChrome(); return; }
    const prevSel = keepSelection ? (state.selected ? { ...state.selected } : null) : null;
    try {
      const [graph, info] = await Promise.all([api(`/api/maps/${mapId}/graph`), api(`/api/maps/${mapId}`)]);
      if (state.currentMapId !== mapId) return;
      state.graph = normalizeGraph(graph);
      state.mapInfo = info;
      if (!keepSelection) clearSelection({ silent: true });
      if (state.graph.nodes.length) renderGraph({ layout });
      else {
        destroyCy(); state.layout = null; state.layoutSig = ''; state.clusterOf = new Map(); renderedMapId = null;
        clearSelection({ silent: true });
      }
      if (state.overviewOpen) renderOverview();
      updateGraphChrome();
      renderGroupPanel();
      renderEditPanels();
      if (prevSel) {
        if (prevSel.kind === 'node' && nodeById(prevSel.id)) await selectNode(prevSel.id);
        else if (prevSel.kind === 'edge' && edgeById(prevSel.id)) await selectEdge(prevSel.id);
        else clearSelection({ silent: true });
      }
    } catch (err) {
      toast(err.message, 'error');
    }
  }

  async function doUndo() {
    if (!state.currentMapId || state.review || modalOpen()) return;
    try {
      const res = await api(`/api/maps/${state.currentMapId}/undo`, { method: 'POST' });
      await refreshAfterChange({ layout: true });
      toast(`已撤销：${res.undone || '上一步操作'}${res.can_redo ? '（Ctrl+Y 可重做）' : ''}`);
    } catch (err) { toast(err.message, 'error'); }
  }

  async function doRedo() {
    if (!state.currentMapId || state.review || modalOpen()) return;
    try {
      const res = await api(`/api/maps/${state.currentMapId}/redo`, { method: 'POST' });
      await refreshAfterChange({ layout: true });
      toast(`已重做：${res.redone || '下一步操作'}`);
    } catch (err) { toast(err.message, 'error'); }
  }

  /* ================================================================ 空态 / 顶栏状态 */

  function renderEmptyState() {
    const hasMap = !!state.currentMapId && !!state.mapInfo;
    const kicker = $('#empty-kicker');
    const title = $('#empty-title');
    const text = $('#empty-text');
    if (!kicker || !title || !text) return;
    if (hasMap) {
      kicker.textContent = '空脑图';
      title.textContent = state.mapInfo.title || '未命名脑图';
      text.textContent = '这张脑图还没有内容。导入一份资料，AI 会抽取概念与关系填入这里；也可以在简介页把其他脑图合并进来。';
      $('#empty-import').textContent = '导入资料到这张图';
      $('#empty-newmap').textContent = '打开简介页';
    } else {
      kicker.textContent = '开始';
      title.textContent = '把一份资料，读成一张网';
      text.textContent = '导入文档后，Ultimind 会抽取其中的概念与关系，整理成一张可编辑的脑图。你可以按学科建文件夹、一张课一张图，也可以把多份资料合并到同一张图里。';
      $('#empty-import').textContent = '导入第一份资料';
      $('#empty-newmap').textContent = '新建脑图';
    }
  }

  function updateHistoryUi(hist) {
    const h = hist || { can_undo: false, can_redo: false, undo_label: '', redo_label: '' };
    const undoBtn = $('#btn-undo');
    const redoBtn = $('#btn-redo');
    if (undoBtn) {
      undoBtn.disabled = !h.can_undo;
      undoBtn.title = h.can_undo ? `撤销：${h.undo_label || '上一步操作'}（Ctrl+Z）` : '没有可以撤销的操作（Ctrl+Z）';
    }
    if (redoBtn) {
      redoBtn.disabled = !h.can_redo;
      redoBtn.title = h.can_redo ? `重做：${h.redo_label || '下一步操作'}（Ctrl+Y）` : '没有可以重做的操作（Ctrl+Y）';
    }
    const ou = $('#overview-undo');
    const or = $('#overview-redo');
    if (ou) {
      ou.disabled = !h.can_undo;
      ou.textContent = h.can_undo ? `↶ 撤销：${h.undo_label || '上一步'}` : '↶ 撤销';
    }
    if (or) {
      or.disabled = !h.can_redo;
      or.textContent = h.can_redo ? `↷ 重做：${h.redo_label || '下一步'}` : '↷ 重做';
    }
  }

  function updateGraphChrome() {
    const hasMap = !!state.currentMapId;
    const hasNodes = state.graph.nodes.length > 0;
    const overlay = !!state.review || state.overviewOpen;
    const showEmpty = !overlay && (!hasMap || !hasNodes);
    $('#empty-state').classList.toggle('hidden', !showEmpty);
    if (showEmpty) renderEmptyState();
    $('#graph-bar').classList.toggle('hidden', !hasMap || overlay);
    $('#canvas-tools').classList.toggle('hidden', !(hasMap && hasNodes && !overlay));
    $('#edit-toolbar').classList.toggle('hidden', !(hasMap && hasNodes && !overlay && state.editMode));
    $('#group-panel').classList.toggle('hidden', !(hasMap && state.editMode && !overlay));
    $('#edit-badge').classList.toggle('hidden', !state.editMode);
    $('#review-view').classList.toggle('hidden', !state.review);
    $('#overview-view').classList.toggle('hidden', !state.overviewOpen);
    const db = $('#degrade-banner');
    if (db) {
      const degraded = !!(hasMap && hasNodes && !overlay && state.layout && state.layout.degraded);
      db.classList.toggle('hidden', !degraded);
      if (degraded) db.textContent = degradeText(state.graph.graph_type);
    }
    const btn = $('#btn-edit-toggle');
    if (btn) {
      btn.classList.toggle('active', state.editMode);
      btn.textContent = state.editMode ? '✓ 编辑中' : '✎ 编辑';
      btn.disabled = !hasMap || overlay;
    }
    const L = state.layout;
    const groupCount = state.graph.groups.length || (L && L.clusters ? L.clusters.length : 0);
    const stats = $('#graph-stats');
    if (stats) stats.textContent = hasMap ? `${state.graph.nodes.length} 个概念 · ${state.graph.edges.length} 条关系 · ${groupCount} 个分组` : '';
    updateHistoryUi(state.mapInfo && state.mapInfo.history);
    renderLegend();
    updateNavUi();
    document.body.classList.toggle('edit-mode', state.editMode);
    updateCurveHandle();
  }

  /* ================================================================ 脑图渲染（Cytoscape） */

  function buildCyStyle() {
    const types = (state.meta && state.meta.relation_types) || {};
    const cfg = layoutCfg();
    const font = '-apple-system, "Segoe UI", "PingFang SC", "Microsoft YaHei", "Noto Sans SC", sans-serif';
    const styles = [
      {
        selector: 'node[kind = "cluster"]',
        style: {
          'shape': 'round-rectangle',
          'background-color': 'data(fill)',
          'background-opacity': 0.92,
          'border-color': 'data(line)',
          'border-width': 1,
          'border-opacity': 0.22,
          'label': 'data(label)',
          'font-family': font,
          'font-size': 15,
          'font-weight': 700,
          'color': 'data(line)',
          'text-valign': 'top',
          'text-halign': 'left',
          'text-margin-x': 4,
          'text-margin-y': -3,
          'padding': `${cfg.clusterPadding}px`,
          'z-compound-depth': 'bottom',
          'z-index': 0,
          'overlay-opacity': 0,
        },
      },
      {
        selector: 'node[kind = "concept"]',
        style: {
          'shape': 'round-rectangle',
          'width': 'data(w)',
          'height': NODE_H,
          'background-color': '#fffdf9',
          'border-width': 1.3,
          'border-color': 'data(line)',
          'border-opacity': 0.55,
          'label': 'data(label)',
          'font-family': font,
          'font-size': 12.5,
          'font-weight': 500,
          'color': '#262b34',
          'text-valign': 'center',
          'text-halign': 'center',
          'text-wrap': 'wrap',
          'text-max-width': 'data(tw)',
          'line-height': 1.15,
          'overlay-opacity': 0,
          'z-index': 5,
        },
      },
      {
        selector: 'node[kind = "concept"].hub',
        style: {
          'background-color': 'data(fill)',
          'border-width': 1.8,
          'border-opacity': 0.9,
          'font-weight': 600,
          'font-size': 13,
        },
      },
      {
        selector: 'node[kind = "concept"].entry',
        style: {
          'background-color': '#2f4e8f',
          'border-color': '#1f3768',
          'border-width': 2,
          'border-opacity': 1,
          'color': '#ffffff',
          'font-weight': 700,
          'font-size': 13.5,
          'z-index': 8,
        },
      },
      {
        selector: 'node[kind = "concept"].isolated',
        style: { 'border-style': 'dashed', 'border-color': '#a39d90', 'border-opacity': 0.9, color: '#5a606c' },
      },
      {
        selector: 'node[kind = "concept"].trunk',
        style: { 'border-width': 2.2, 'border-opacity': 0.95, 'font-weight': 600, 'font-size': 13, 'z-index': 6 },
      },
      {
        selector: 'node[kind = "concept"].branch',
        style: { 'border-width': 1.4, 'border-opacity': 0.8 },
      },
      {
        selector: 'node[kind = "concept"].boundary',
        style: { 'border-style': 'dashed', 'border-width': 2.2, 'border-opacity': 1 },
      },
      {
        selector: 'node[kind = "concept"].q-question',
        style: {
          'background-color': '#2f4e8f', 'border-color': '#1f3768', 'border-width': 2, 'border-opacity': 1,
          'color': '#ffffff', 'font-weight': 700, 'font-size': 13.5, 'z-index': 8,
        },
      },
      {
        selector: 'node[kind = "concept"].q-answer',
        style: {
          'background-color': '#e9f4ef', 'border-color': '#3e8a72', 'border-width': 1.8, 'border-opacity': 1,
          'font-weight': 700, 'color': '#1f4d3c',
        },
      },
      {
        selector: 'node[kind = "concept"].q-step',
        style: { 'border-width': 1.6, 'border-opacity': 0.95, 'font-weight': 500 },
      },
      {
        selector: 'node[kind = "concept"].q-stem_group',
        style: {
          'shape': 'ellipse', 'width': 118, 'height': 118,
          'background-color': '#e8eefb', 'border-color': '#3a5b9a', 'border-width': 2.4, 'border-opacity': 1,
          'color': '#1f3768', 'font-weight': 700, 'font-size': 13.5, 'text-wrap': 'wrap',
          'text-max-width': '84', 'z-index': 8,
        },
      },
      {
        selector: 'node[kind = "concept"].q-condition',
        style: {
          'background-color': '#f3effa', 'border-color': '#7a5cc7', 'border-width': 1.7, 'border-opacity': 1,
          'color': '#3f2d6b', 'font-weight': 700, 'z-index': 6,
        },
      },
      {
        selector: 'node[kind = "concept"].q-condition.small',
        style: { 'border-color': '#7a5cc7', 'background-color': '#f3effa' },
      },
      { selector: 'node.hidden-small', style: { display: 'none' } },
      { selector: 'node.hidden-small.reveal', style: { display: 'element' } },
      { selector: 'edge.hidden-edge', style: { display: 'none' } },
      { selector: 'edge.hidden-edge.reveal', style: { display: 'element' } },
      {
        selector: 'node[kind = "badge"].boundary-badge',
        style: { 'background-color': '#b07a2a', 'font-size': 9.5, 'z-index': 9 },
      },
      {
        selector: 'node[kind = "badge"]',
        style: {
          'shape': 'round-rectangle',
          'width': BADGE_W,
          'height': BADGE_H,
          'background-color': '#2f4e8f',
          'color': '#ffffff',
          'label': 'data(label)',
          'font-family': font,
          'font-size': 10.5,
          'font-weight': 700,
          'text-valign': 'center',
          'text-halign': 'center',
          'border-width': 1.5,
          'border-color': '#fffdf8',
          'overlay-opacity': 0,
          'z-index': 9,
          'events': 'no',
        },
      },
      {
        selector: 'edge',
        style: {
          'curve-style': 'bezier',
          'width': 1.6,
          'line-opacity': 0.7,
          'target-arrow-shape': 'triangle',
          'arrow-scale': 0.72,
          'label': 'data(label)',
          'font-family': font,
          'font-size': 10,
          'font-weight': 500,
          'color': '#4f5563',
          'text-rotation': 'autorotate',
          'text-background-color': '#fbfaf4',
          'text-background-opacity': 0.96,
          'text-background-padding': '2px',
          'text-background-shape': 'roundrectangle',
          'text-opacity': 0,
          'overlay-opacity': 0,
          'z-index': 2,
        },
      },
    ];
    Object.entries(types).forEach(([type, meta]) => {
      styles.push({
        selector: `edge[type = "${type}"]`,
        style: {
          'line-color': meta.color,
          'target-arrow-color': meta.color,
          'target-arrow-shape': meta.directed ? 'triangle' : 'none',
        },
      });
    });
    styles.push(
      { selector: 'edge[type = "precedes"]', style: { width: 2.2, 'line-opacity': 0.88 } },
      { selector: 'edge[type = "step_next"]', style: { width: 2, 'line-opacity': 0.88 } },
      { selector: 'edge[type = "has_step"]', style: { width: 1.4, 'line-opacity': 0.55 } },
      { selector: 'edge[type = "step_uses"]', style: { 'line-style': 'dashed', 'line-dash-pattern': [6, 4], 'line-opacity': 0.75 } },
      { selector: 'edge[type = "requires"]', style: { width: 1.8, 'line-opacity': 0.8 } },
      { selector: 'edge[type = "has_answer"]', style: { width: 1.8, 'line-opacity': 0.8 } },
    );
    styles.push(
      { selector: 'edge.cross-edge', style: { display: 'none' } },
      { selector: 'edge.hover', style: { 'text-opacity': 1, 'line-opacity': 1, width: 2.4, 'z-index': 12 } },
      { selector: 'edge.show-label', style: { 'text-opacity': 1, 'line-opacity': 0.95, width: 2.2, 'z-index': 8 } },
      { selector: 'edge.revealed', style: { display: 'element', width: 2.6, 'line-opacity': 1, 'text-opacity': 1, 'z-index': 21 } },
      {
        selector: 'edge.selected',
        style: {
          width: 3.2, 'line-opacity': 1, 'text-opacity': 1, 'z-index': 22,
          'underlay-color': '#2f4e8f', 'underlay-opacity': 0.14, 'underlay-padding': 5,
        },
      },
      {
        selector: 'edge.causal-edge',
        style: {
          display: 'element', width: 3.2, 'line-opacity': 1, 'text-opacity': 1, 'z-index': 20,
          'line-color': '#c94f4f', 'target-arrow-color': '#c94f4f',
          'underlay-color': '#c94f4f', 'underlay-opacity': 0.12, 'underlay-padding': 6,
        },
      },
      { selector: 'edge.dimmed', style: { opacity: 0.08, 'text-opacity': 0 } },
      {
        selector: 'node[kind = "concept"].selected',
        style: {
          'border-color': '#2f4e8f', 'border-width': 2.6, 'border-opacity': 1, 'z-index': 13,
          'underlay-color': '#2f4e8f', 'underlay-opacity': 0.16, 'underlay-padding': 5,
        },
      },
      {
        selector: 'node[kind = "concept"].entry.selected',
        style: { 'border-color': '#1f3768' },
      },
      {
        selector: 'node[kind = "concept"].causal-ancestor',
        style: {
          'border-color': '#c94f4f', 'border-width': 2.6, 'border-opacity': 1, 'background-color': '#fff1ec',
          'z-index': 12, 'underlay-color': '#c94f4f', 'underlay-opacity': 0.12, 'underlay-padding': 5,
        },
      },
      {
        selector: 'node[kind = "concept"].entry.causal-ancestor',
        style: { 'background-color': '#2f4e8f', 'border-color': '#c94f4f', color: '#ffffff' },
      },
      {
        selector: 'node[kind = "concept"].flash',
        style: { 'underlay-color': '#2f4e8f', 'underlay-opacity': 0.32, 'underlay-padding': 10 },
      },
      {
        selector: 'node[kind = "concept"].search-hit',
        style: {
          'border-color': '#c9861a', 'border-width': 2.5, 'border-opacity': 1, 'z-index': 14,
          'underlay-color': '#f0b545', 'underlay-opacity': 0.36, 'underlay-padding': 5,
        },
      },
      {
        selector: 'node[kind = "fold"]',
        style: {
          'shape': 'round-rectangle',
          'width': 'data(w)',
          'height': 20,
          'background-color': '#2f4e8f',
          'background-opacity': 0.95,
          'border-width': 1.5,
          'border-color': '#fffdf8',
          'label': 'data(label)',
          'font-family': font,
          'font-size': 10.5,
          'font-weight': 700,
          'color': '#ffffff',
          'text-valign': 'center',
          'text-halign': 'center',
          'overlay-opacity': 0,
          'z-index': 12,
        },
      },
      {
        selector: 'node[kind = "concept"].focus-path',
        style: {
          'border-color': '#2f4e8f', 'border-width': 2.4, 'border-opacity': 1, 'z-index': 12,
          'underlay-color': '#2f4e8f', 'underlay-opacity': 0.14, 'underlay-padding': 5,
        },
      },
      {
        selector: 'edge.focus-edge',
        style: {
          display: 'element', width: 2.8, 'line-opacity': 1, 'text-opacity': 1, 'z-index': 20,
          'underlay-color': '#2f4e8f', 'underlay-opacity': 0.1, 'underlay-padding': 5,
        },
      },
      {
        // 小概念：概念替身出现节点（像旧「传送门」小点：默认小圆点，不显示名称；悬停/选中只略微放大，不展开文字标签）
        selector: 'node[kind = "concept"].small',
        style: {
          'width': 14, 'height': 14, 'shape': 'ellipse',
          'background-color': '#eef3fc', 'border-width': 2, 'border-opacity': 0.95,
          'label': '', 'text-opacity': 0, 'z-index': 4,
        },
      },
      {
        selector: 'node[kind = "concept"].small.hover',
        style: {
          'width': 18, 'height': 18, 'border-width': 2.4, 'z-index': 26,
        },
      },
      {
        selector: 'node[kind = "concept"].small.selected',
        style: {
          'width': 18, 'height': 18, 'border-width': 2.6, 'border-color': '#22262e', 'z-index': 24,
        },
      },
      {
        // v0.8：AI 助手当前查看范围（选中概念 + 相邻 / 逐层查看加入的概念）
        selector: 'node[kind = "concept"].ai-scope',
        style: {
          'border-color': '#6b4bb5', 'border-width': 2.6, 'border-opacity': 1, 'z-index': 18,
          'underlay-color': '#6b4bb5', 'underlay-opacity': 0.16, 'underlay-padding': 6,
        },
      },
      {
        selector: 'node[kind = "concept"].small.ai-scope',
        style: {
          'border-color': '#6b4bb5', 'border-width': 2.4, 'border-opacity': 1,
          'underlay-color': '#6b4bb5', 'underlay-opacity': 0.22, 'underlay-padding': 4, 'z-index': 22,
        },
      },
      { selector: 'node.search-dim', style: { opacity: 0.16, 'text-opacity': 0.22 } },
      { selector: 'node.dimmed', style: { opacity: 0.16, 'text-opacity': 0.22 } },
      { selector: 'edge.search-dim', style: { opacity: 0.1, 'text-opacity': 0 } },
    );
    return styles;
  }

  function buildElements(L, positions) {
    const elements = [];
    const clusterById = new Map((L.clusters || []).map((c) => [c.id, c]));
    const crossSet = new Set(L.crossEdgeIds || []);
    (L.clusters || []).forEach((c) => {
      elements.push({
        group: 'nodes',
        data: { id: c.id, kind: 'cluster', label: mathPlain(c.label), fill: c.color.fill, line: c.color.line },
        grabbable: false,
        selectable: false,
      });
      if (!positions[c.id]) positions[c.id] = { x: c.rect.cx, y: c.rect.cy };
    });
    const hiddenIds = new Set((state.graph.nodes || [])
      .filter((n) => (n.display || 'normal') === 'hidden').map((n) => n.id));
    const hiddenSmallIds = new Set((state.graph.nodes || [])
      .filter((n) => (n.display || 'normal') === 'small' && String(n.auto_key || '').startsWith('qh:'))
      .map((n) => n.id));
    state.graph.nodes.forEach((n) => {
      if (hiddenIds.has(n.id)) return;
      const info = L.nodes[n.id];
      const cluster = info ? clusterById.get(info.clusterId) : null;
      const label = mathPlain(n.name);
      const w = nodeWidth(label);
      const role = info ? info.role : 'member';
      const nk = n.node_kind || (info && info.nodeKind) || 'concept';
      const clsList = [];
      const isSmall = (n.display || 'normal') === 'small';
      if (isSmall) clsList.push('small');
      if (hiddenSmallIds.has(n.id)) clsList.push('hidden-small');
      if (role === 'entry') clsList.push('entry');
      else if (role === 'hub') clsList.push('hub');
      else if (role === 'isolated') clsList.push('isolated');
      if (role === 'trunk' || (info && info.trunk)) clsList.push('trunk');
      if (role === 'branch') clsList.push('branch');
      if (L.mode === 'question-dag') clsList.push(`q-${nk}`);
      if (info && info.boundary) clsList.push('boundary');
      elements.push({
        group: 'nodes',
        data: {
          id: `n${n.id}`, kind: 'concept', nid: n.id, label, rawName: n.name, w, tw: w - 18,
          parent: info ? info.clusterId : undefined,
          fill: cluster ? cluster.color.fill : '#f3f1ea',
          line: cluster ? cluster.color.line : '#a39d90',
          role, nodeKind: nk, boundary: info && info.boundary ? 1 : 0,
          display: n.display || 'normal', small: isSmall ? 1 : 0, auto: n.auto_created ? 1 : 0,
        },
        classes: clsList.join(' '),
      });
    });
    state.graph.edges.forEach((e) => {
      if (hiddenIds.has(e.source) || hiddenIds.has(e.target)) return;
      const isCross = crossSet.has(e.id);
      const isHiddenEdge = hiddenSmallIds.has(e.source) || hiddenSmallIds.has(e.target);
      elements.push({
        group: 'edges',
        data: {
          id: `r${e.id}`, kind: 'edge', rid: e.id, source: `n${e.source}`, target: `n${e.target}`,
          type: e.type, label: relMeta(e.type).label, cross: isCross,
          curve: (e.curve === null || e.curve === undefined) ? null : Number(e.curve),
        },
        classes: [isCross ? 'cross-edge' : '', isHiddenEdge ? 'hidden-edge' : ''].filter(Boolean).join(' '),
      });
    });
    // 折叠角标（+N）：课程侧枝 / 问题图前置子树 / 知识点分组；默认隐藏，折叠后显示
    Object.keys(L.foldMap || {}).forEach((nidStr) => {
      const nid = Number(nidStr);
      const desc = (L.foldMap || {})[nidStr] || [];
      if (!desc.length || !nodeById(nid)) return;
      elements.push({
        group: 'nodes',
        data: { id: `fold:n${nid}`, kind: 'fold', foldKey: `n:${nid}`, label: `+${desc.length}`, w: 34 },
        grabbable: false,
        selectable: false,
      });
    });
    (L.clusters || []).forEach((c) => {
      const n = (c.nodeIds || []).length;
      if (!n) return;
      elements.push({
        group: 'nodes',
        data: { id: `fold:g:${c.id}`, kind: 'fold', foldKey: `g:${c.id}`, label: `+${n}`, w: 34 },
        grabbable: false,
        selectable: false,
      });
    });
    if (L.entry !== null && L.entry !== undefined) {
      elements.push({
        group: 'nodes',
        data: { id: 'badge:entry', kind: 'badge', label: '入口' },
        grabbable: false,
        selectable: false,
      });
    }
    // 已掌握边界节点的「已掌握」角标（虚线环由 .boundary 样式负责）
    (L.boundaryIds || []).forEach((nid) => {
      if (!nodeById(nid)) return;
      elements.push({
        group: 'nodes',
        data: { id: `badge:b${nid}`, kind: 'badge', host: nid, label: '已掌握' },
        classes: 'boundary-badge',
        grabbable: false,
        selectable: false,
      });
    });
    return elements;
  }

  function boundaryBadgePos(nid, nodePos, width) {
    return { x: nodePos.x + width / 2 - 12, y: nodePos.y - NODE_H / 2 - 8 };
  }

  /* ---------- 连线弧度：自动排线（默认弧线 + 并行边扇形散开 + 避让节点）与手动拖拽 ---------- */

  const CURVE_BY_TYPE = {
    causal: 16, derives: 20, is_a: 14, part_of: 14, opposes: 26, institutional: 18,
    precedes: 14, requires: 16, has_step: 14, step_next: 10, step_uses: 14, has_answer: 0,
  };
  const CURVE_PARALLEL_STEP = 40;

  function conceptEdgeEls(cy) {
    return cy.edges().filter((e) => e.data('kind') === 'edge' && !e.hasClass('cross-edge'));
  }

  function curvePenalty(A, B, n, d, nodes, aId, bId) {
    const mid = { x: (A.x + B.x) / 2, y: (A.y + B.y) / 2 };
    const cx = mid.x + n.x * d;
    const cy = mid.y + n.y * d;
    let score = 0;
    for (const t of [0.2, 0.35, 0.5, 0.65, 0.8]) {
      const w0 = (1 - t) * (1 - t), w1 = 2 * (1 - t) * t, w2 = t * t;
      const px = w0 * A.x + w1 * cx + w2 * B.x;
      const py = w0 * A.y + w1 * cy + w2 * B.y;
      for (const nd of nodes) {
        if (nd.nid === aId || nd.nid === bId) continue;
        const dx = Math.abs(px - nd.x) - nd.hw;
        const dy = Math.abs(py - nd.y) - nd.hh;
        if (dx < 0 && dy < 0) score += 14;
        else if (dx < 12 && dy < 8) score += 2;
      }
    }
    return score;
  }

  // 用 Cytoscape 实际控制点校准这条边“正弧度”的法向方向，避免依赖内部符号约定
  function edgePositiveNormal(el, A, B) {
    const mid = { x: (A.x + B.x) / 2, y: (A.y + B.y) / 2 };
    el.style({ 'curve-style': 'bezier', 'control-point-weights': 0.5, 'control-point-distances': 1 });
    let cp = null;
    try { cp = (el.controlPoints() || [])[0] || null; } catch { cp = null; }
    if (cp) {
      const vx = cp.x - mid.x, vy = cp.y - mid.y;
      const len = Math.hypot(vx, vy);
      if (len > 1e-6) return { x: vx / len, y: vy / len };
    }
    const dx = B.x - A.x, dy = B.y - A.y;
    const len = Math.hypot(dx, dy) || 1;
    return { x: -dy / len, y: dx / len };
  }

  function applyEdgeCurves() {
    const cy = state.cy;
    if (!cy) return;
    const nodes = [];
    cy.nodes('node[kind = "concept"]').forEach((n) => {
      const p = n.position();
      nodes.push({ nid: n.data('nid'), x: p.x, y: p.y, hw: (n.data('w') || 60) / 2 + 10, hh: NODE_H / 2 + 8 });
    });
    const nodePos = new Map(nodes.map((n) => [n.nid, n]));
    const info = new Map();
    conceptEdgeEls(cy).forEach((el) => {
      const sNid = el.source().data('nid');
      const tNid = el.target().data('nid');
      const A = nodePos.get(sNid), B = nodePos.get(tNid);
      if (!A || !B) return;
      const n = edgePositiveNormal(el, A, B);
      info.set(el.data('rid'), { el, A, B, n, type: el.data('type'), sNid, tNid });
    });
    // 同一对概念之间的多条边归为一组：扇形散开，避免重叠
    const groups = new Map();
    info.forEach((it, rid) => {
      const a = Math.min(it.sNid, it.tNid), b = Math.max(it.sNid, it.tNid);
      const key = `${a}|${b}`;
      if (!groups.has(key)) groups.set(key, { a, b, list: [] });
      groups.get(key).list.push({ rid, ...it });
    });
    const finalDist = new Map();
    groups.forEach((g) => {
      g.list.sort((x, y) => x.rid - y.rid);
      const k = g.list.length;
      const A = nodePos.get(g.a), B = nodePos.get(g.b);
      const canonNormal = (it) => (it.sNid !== g.a ? { x: -it.n.x, y: -it.n.y } : it.n);
      if (k === 1) {
        const it = g.list[0];
        const n = canonNormal(it);
        const base = CURVE_BY_TYPE[it.type] || 18;
        let best = null;
        for (const [sign, mag] of [[1, base], [-1, base], [1, base * 1.7], [-1, base * 1.7], [1, base * 2.4], [-1, base * 2.4]]) {
          const dCanon = sign * mag;
          const score = curvePenalty(A, B, n, dCanon, nodes, g.a, g.b) + mag * 0.03;
          if (!best || score < best.score) best = { score, d: dCanon };
        }
        const reverse = it.sNid !== g.a;
        finalDist.set(it.rid, reverse ? -best.d : best.d);
      } else {
        const calc = (sign) => {
          let total = 0;
          const res = [];
          g.list.forEach((it, idx) => {
            const dCanon = sign * (idx - (k - 1) / 2) * CURVE_PARALLEL_STEP;
            total += curvePenalty(A, B, canonNormal(it), dCanon, nodes, g.a, g.b);
            const reverse = it.sNid !== g.a;
            res.push({ rid: it.rid, d: reverse ? -dCanon : dCanon });
          });
          return { total, res };
        };
        const c1 = calc(1), c2 = calc(-1);
        (c1.total <= c2.total ? c1 : c2).res.forEach((r) => finalDist.set(r.rid, r.d));
      }
    });
    cy.batch(() => {
      info.forEach((it, rid) => {
        const edge = edgeById(rid);
        const manual = edge && typeof edge.curve === 'number' ? edge.curve : null;
        const d = manual !== null ? manual : (finalDist.get(rid) ?? 0);
        it.el.data('ctrlDist', d);
        it.el.style({
          'curve-style': 'bezier',
          'control-point-weights': 0.5,
          'control-point-distances': Math.round(d * 10) / 10,
        });
      });
    });
    updateCurveHandle();
  }

  // 边的几何信息：中点、正法向（与 Cytoscape 正弧度一致）、曲线中点（手柄位置）
  function edgeCurveGeometry(el) {
    const A = el.source().position(), B = el.target().position();
    const mid = { x: (A.x + B.x) / 2, y: (A.y + B.y) / 2 };
    const d0 = Number(el.data('ctrlDist') || 0);
    let cp = null;
    try { cp = (el.controlPoints() || [])[0] || null; } catch { cp = null; }
    let n = null;
    if (cp && Math.abs(d0) > 0.01) {
      const vx = (cp.x - mid.x) * Math.sign(d0), vy = (cp.y - mid.y) * Math.sign(d0);
      const len = Math.hypot(vx, vy) || 1;
      n = { x: vx / len, y: vy / len };
    } else {
      n = edgePositiveNormal(el, A, B);
      // 校准后恢复当前样式
      el.style({ 'curve-style': 'bezier', 'control-point-weights': 0.5, 'control-point-distances': Math.round(d0 * 10) / 10 });
      try { cp = (el.controlPoints() || [])[0] || null; } catch { cp = null; }
    }
    const curveMid = cp ? { x: (mid.x + cp.x) / 2, y: (mid.y + cp.y) / 2 } : mid;
    return { A, B, mid, n, curveMid };
  }

  function currentCurveEdgeEl() {
    if (!state.editMode || !state.cy || overlayOpen()) return null;
    const edge = currentEdge();
    if (!edge) return null;
    const el = state.cy.$id(`r${edge.id}`);
    if (!el.length || el.hasClass('cross-edge')) return null;
    return el;
  }

  function updateCurveHandle() {
    const handle = document.getElementById('curve-handle');
    if (!handle) return;
    const el = currentCurveEdgeEl();
    if (!el || !state.cy) { handle.classList.add('hidden'); return; }
    const cy = state.cy;
    const rect = $('#cy').getBoundingClientRect();
    const pan = cy.pan();
    const zoom = cy.zoom();
    let p;
    try { p = edgeCurveGeometry(el).curveMid; } catch { handle.classList.add('hidden'); return; }
    handle.style.left = `${rect.left + pan.x + p.x * zoom}px`;
    handle.style.top = `${rect.top + pan.y + p.y * zoom}px`;
    handle.classList.remove('hidden');
    const edge = edgeById(el.data('rid'));
    handle.classList.toggle('manual', !!(edge && typeof edge.curve === 'number'));
  }

  async function refreshHistoryOnly() {
    if (!state.currentMapId) return;
    try {
      state.mapInfo = await api(`/api/maps/${state.currentMapId}`);
      updateHistoryUi(state.mapInfo.history);
    } catch { /* 忽略 */ }
  }

  async function patchRelationCurve(rid, curve) {
    const updated = await api(`/api/maps/${state.currentMapId}/relations/${rid}`, {
      method: 'PATCH', body: { curve },
    });
    const edge = edgeById(rid);
    if (edge) edge.curve = updated.curve;
    if (state.relDetail && state.relDetail.id === rid) state.relDetail.curve = updated.curve;
    const valEl = document.getElementById('curve-value');
    if (valEl) valEl.textContent = updated.curve === null ? '当前：自动排线' : `当前弧度：${updated.curve} px`;
    applyEdgeCurves();
    updateCurveHandle();
    refreshHistoryOnly();
    return updated;
  }

  let curveHandleBound = false;
  function bindCurveHandle() {
    if (curveHandleBound) return;
    const handle = document.getElementById('curve-handle');
    if (!handle) return;
    curveHandleBound = true;
    let drag = null;
    handle.addEventListener('pointerdown', (evt) => {
      if (evt.button !== 0) return;
      const el = currentCurveEdgeEl();
      if (!el) return;
      evt.preventDefault();
      evt.stopPropagation();
      try { handle.setPointerCapture(evt.pointerId); } catch { /* 忽略 */ }
      const geo = edgeCurveGeometry(el);
      drag = { el, rid: el.data('rid'), geo, current: null };
      document.body.classList.add('dragging-curve');
    });
    handle.addEventListener('pointermove', (evt) => {
      if (!drag) return;
      evt.preventDefault();
      const p = modelFromClient(evt.clientX, evt.clientY);
      // 手柄位于曲线中点：控制点 C = mid + n * d，曲线中点 = mid + n * d / 2
      const d = 2 * ((p.x - drag.geo.mid.x) * drag.geo.n.x + (p.y - drag.geo.mid.y) * drag.geo.n.y);
      const rounded = Math.round(d * 10) / 10;
      drag.current = rounded;
      drag.el.data('ctrlDist', rounded);
      drag.el.style({ 'curve-style': 'bezier', 'control-point-weights': 0.5, 'control-point-distances': rounded });
      updateCurveHandle();
      const valEl = document.getElementById('curve-value');
      if (valEl) valEl.textContent = `拖动中：${rounded} px（松开保存，双击手柄恢复自动）`;
    });
    const finish = async (evt) => {
      if (!drag) return;
      const { rid, current } = drag;
      drag = null;
      document.body.classList.remove('dragging-curve');
      try { handle.releasePointerCapture(evt.pointerId); } catch { /* 忽略 */ }
      if (current === null) return;
      const curve = Math.abs(current) < 4 ? null : Math.round(current * 10) / 10;
      try {
        const updated = await patchRelationCurve(rid, curve);
        toast(updated.curve === null ? '已恢复自动排线弧度（Ctrl+Z 可撤销）' : `已保存连线弧度 ${updated.curve} px（Ctrl+Z 可撤销）`);
      } catch (err) {
        toast(err.message, 'error');
        applyEdgeCurves();
      }
    };
    handle.addEventListener('pointerup', finish);
    handle.addEventListener('pointercancel', () => {
      if (!drag) return;
      drag = null;
      document.body.classList.remove('dragging-curve');
      applyEdgeCurves();
    });
    handle.addEventListener('dblclick', async (evt) => {
      evt.preventDefault();
      evt.stopPropagation();
      const el = currentCurveEdgeEl();
      if (!el) return;
      const rid = el.data('rid');
      const edge = edgeById(rid);
      if (!edge || edge.curve === null || edge.curve === undefined) { toast('这条连线当前已是自动排线弧度'); return; }
      try {
        await patchRelationCurve(rid, null);
        toast('已恢复自动排线弧度（Ctrl+Z 可撤销）');
      } catch (err) { toast(err.message, 'error'); }
    });
  }

  function renderGraph({ layout = false } = {}) {
    const prevCy = state.cy;
    const prevMap = renderedMapId;
    let prevView = null;
    if (prevCy && prevMap === state.graph.map_id && layout !== true) {
      try { prevView = { zoom: prevCy.zoom(), pan: { ...prevCy.pan() } }; } catch { prevView = null; }
    }
    destroyCy();
    const nodes = state.graph.nodes;
    if (!nodes.length) {
      state.layout = null; state.layoutSig = ''; state.clusterOf = new Map(); renderedMapId = null;
      updateGraphChrome();
      return;
    }
    const sig = graphSignature();
    state.layoutSig = sig;
    const saved = loadPositions(state.currentMapId);
    const useSaved = layout !== true && !!saved && saved.sig === sig && nodes.every((n) => saved.nodes && saved.nodes[n.id]);
    const L = computeLayout();
    const positions = {};
    nodes.forEach((n) => {
      const p = useSaved ? saved.nodes[n.id] : (L.nodes[n.id] || { x: 0, y: 0 });
      positions[`n${n.id}`] = { x: p.x, y: p.y };
    });
    const nodePosById = {};
    nodes.forEach((n) => { nodePosById[n.id] = positions[`n${n.id}`]; });
    const badge = badgePosition(nodePosById);
    if (badge) positions['badge:entry'] = { x: badge.x, y: badge.y };
    (L.boundaryIds || []).forEach((nid) => {
      const p = nodePosById[nid];
      if (!p) return;
      positions[`badge:b${nid}`] = boundaryBadgePos(nid, p, nodeWidth((nodeById(nid) || {}).name));
    });
    Object.keys(L.foldMap || {}).forEach((nidStr) => {
      const nid = Number(nidStr);
      const p = nodePosById[nid];
      if (!p) return;
      positions[`fold:n${nid}`] = { x: p.x + nodeWidth((nodeById(nid) || {}).name) / 2 + 20, y: p.y };
    });
    (L.clusters || []).forEach((c) => {
      if (!c.rect) return;
      positions[`fold:g:${c.id}`] = { x: c.rect.cx, y: c.rect.cy };
    });

    const cy = cytoscape({
      container: $('#cy'),
      elements: buildElements(L, positions),
      style: buildCyStyle(),
      layout: { name: 'preset', positions, fit: false, padding: 40 },
      minZoom: ZOOM_MIN,
      maxZoom: ZOOM_MAX,
      boxSelectionEnabled: false,
      selectionType: 'single',
      userZoomingEnabled: false,
      userPanningEnabled: true,
    });
    state.cy = cy;
    renderedMapId = state.graph.map_id;
    resetZoomState();
    if (prevView) {
      cy.zoom(prevView.zoom);
      cy.pan(prevView.pan);
    } else {
      cy.fit(undefined, 56);
    }
    bindCyEvents(cy);
    pruneCollapsed();
    if (state.view.focus) {
      const f = state.view.focus;
      const ok = nodeById(f.targetId) && f.nodeIds.every((id) => nodeById(id)) && f.edgeIds.every((id) => edgeById(id));
      if (!ok) state.view.focus = null;
    }
    applyTypeVisibility();
    applyFocusHighlight();
    applyAiScopeHighlight();
    applyEdgeCurves();
    // 若之前选中了节点 / 关系且仍存在，恢复选中样式（详情面板在 refreshAfterChange 里重载）
    if (state.selected) {
      const sel = state.selected;
      if (sel.kind === 'node') {
        const el = cy.$id(`n${sel.id}`);
        if (el.length) {
          el.addClass('selected');
          el.connectedEdges().filter((e) => !e.hasClass('cross-edge')).addClass('show-label');
          revealHiddenForStep(sel.id);
        }
      } else if (sel.kind === 'edge') {
        const el = cy.$id(`r${sel.id}`);
        if (el.length) {
          el.addClass('selected');
          if (el.hasClass('cross-edge')) el.addClass('revealed');
        }
      }
    }
    updateGraphChrome();
    updateNavUi();
    renderGroupPanel();
    savePositions();
    if ($('#graph-search').value.trim()) updateSearch();
  }

  function resetCyClasses() {
    const cy = state.cy;
    if (!cy) return;
    cy.batch(() => {
      cy.elements().removeClass('selected dimmed causal-ancestor causal-edge show-label active flash revealed focus-path focus-edge reveal');
    });
    applyFocusHighlight();
    applyAiScopeHighlight();
  }

  // 新问题图：选中推导步骤时，显示它旁边默认隐藏的题干条件小概念及连线；取消选中/点空白即隐藏
  function revealHiddenForStep(nid) {
    const cy = state.cy;
    if (!cy) return;
    const L = state.layout || {};
    const hidden = cy.nodes('node.hidden-small').filter((el) => {
      const info = L.nodes && L.nodes[el.data('nid')];
      return info && info.anchorId !== undefined && Number(info.anchorId) === Number(nid);
    });
    if (!hidden.length) return;
    hidden.addClass('reveal');
    hidden.connectedEdges().addClass('reveal');
  }

  // v0.8：AI 助手正在查看的概念在画布上高亮（与普通选中蓝色区分：紫色描边 + 柔光）
  function applyAiScopeHighlight(ids) {
    const cy = state.cy;
    if (!cy) return;
    if (ids !== undefined) state.ai.scopeIds = Array.isArray(ids) ? ids.map(Number).filter((x) => !Number.isNaN(x)) : [];
    const scope = (state.ai && state.ai.scopeIds) || [];
    cy.batch(() => {
      cy.nodes('.ai-scope').removeClass('ai-scope');
      scope.forEach((nid) => {
        const el = cy.$id(`n${nid}`);
        if (el.length) el.addClass('ai-scope');
      });
    });
  }

  function applyCausalHighlight(nodeIds, edgeIds) {
    const cy = state.cy;
    if (!cy) return;
    cy.batch(() => {
      cy.elements().forEach((el) => {
        const skip = el.isNode() && (el.data('kind') === 'cluster' || el.data('kind') === 'badge');
        if (!skip) el.addClass('dimmed');
      });
      (nodeIds || []).forEach((nid) => {
        const el = cy.$id(`n${nid}`);
        if (el.length) el.removeClass('dimmed').addClass('causal-ancestor');
      });
      (edgeIds || []).forEach((eid) => {
        const el = cy.$id(`r${eid}`);
        if (!el.length) return;
        el.removeClass('dimmed').addClass('causal-edge');
      });
      if (state.selected && state.selected.kind === 'edge') {
        const sel = cy.$id(`r${state.selected.id}`);
        if (sel.length) sel.addClass('selected');
      }
    });
  }

  /* ================================================================ 画布事件、视角交互 */

  function modelFromClient(clientX, clientY) {
    const cy = state.cy;
    const el = $('#cy');
    if (!cy || !el) return { x: 0, y: 0 };
    const rect = el.getBoundingClientRect();
    const pan = cy.pan();
    const z = cy.zoom();
    return {
      x: Math.round((((clientX - rect.left) - pan.x) / z) * 10) / 10,
      y: Math.round((((clientY - rect.top) - pan.y) / z) * 10) / 10,
    };
  }

  function cursorModelPos() {
    if (state.mouse.inside) return modelFromClient(state.mouse.clientX, state.mouse.clientY);
    const cy = state.cy;
    if (!cy) return { x: 0, y: 0 };
    const rect = $('#cy').getBoundingClientRect();
    return modelFromClient(rect.left + rect.width / 2, rect.top + rect.height / 2);
  }

  let zoomTarget = null;
  let zoomAnchor = null;
  let zoomRaf = null;
  function resetZoomState() {
    zoomTarget = null;
    zoomAnchor = null;
    if (zoomRaf) { cancelAnimationFrame(zoomRaf); zoomRaf = null; }
  }
  function zoomTargetBy(factor, anchor) {
    const cy = state.cy;
    if (!cy) return;
    if (zoomTarget === null) zoomTarget = cy.zoom();
    zoomTarget = Math.max(ZOOM_MIN, Math.min(ZOOM_MAX, zoomTarget * factor));
    if (anchor) zoomAnchor = anchor;
    if (!zoomRaf) zoomRaf = requestAnimationFrame(stepZoom);
  }
  function stepZoom() {
    const cy = state.cy;
    if (!cy) { zoomRaf = null; zoomTarget = null; return; }
    if (zoomTarget === null) { zoomRaf = null; return; }
    const cur = cy.zoom();
    const diff = zoomTarget - cur;
    const center = { x: cy.width() / 2, y: cy.height() / 2 };
    const anchor = zoomAnchor || center;
    if (Math.abs(diff) < 0.0015) {
      cy.zoom({ level: zoomTarget, renderedPosition: anchor });
      zoomTarget = null;
      zoomRaf = null;
      return;
    }
    const next = cur + diff * 0.24;
    cy.zoom({ level: next, renderedPosition: anchor });
    zoomRaf = requestAnimationFrame(stepZoom);
  }

  let panRaf = null;
  function startPanLoop() {
    if (panRaf) return;
    const tick = () => {
      panRaf = null;
      const cy = state.cy;
      if (!cy || !state.panKeys.size || overlayOpen()) return;
      let dx = 0;
      let dy = 0;
      const step = 7;
      if (state.panKeys.has('a')) dx += step;
      if (state.panKeys.has('d')) dx -= step;
      if (state.panKeys.has('w')) dy += step;
      if (state.panKeys.has('s')) dy -= step;
      cy.panBy({ x: dx, y: dy });
      panRaf = requestAnimationFrame(tick);
    };
    panRaf = requestAnimationFrame(tick);
  }

  // 小概念点击：像旧「传送门」一样居中放大并闪烁，然后打开同一概念本体的主出现位置
  function mainConceptOf(small) {
    if (!small) return null;
    const eid = small.entity_id;
    const cands = (state.graph.nodes || []).filter((n) => n.id !== small.id && !n.auto_created
      && (n.display || 'normal') !== 'small' && ((eid && n.entity_id === eid) || n.name === small.name));
    if (!cands.length) return null;
    return cands.slice().sort((a, b) => ((b.degree || 0) - (a.degree || 0)) || (a.id - b.id))[0];
  }

  async function jumpToStemCondition(small) {
    const sgId = Number(small && small.stem_group_id);
    if (!sgId || !nodeById(sgId)) { selectNode(small.id); return; }
    const baseCond = (state.graph.nodes || []).find((n) => n.entity_id === small.entity_id
      && !n.auto_created && (n.display || 'normal') === 'hidden');
    const condId = baseCond ? baseCond.id : null;
    hideTip();
    await selectNode(sgId);
    const panel = $('#detail-content');
    if (!panel || condId === null) return;
    const entry = panel.querySelector(`.condition-entry[data-condition-id="${condId}"]`);
    if (entry) {
      entry.classList.add('highlight');
      try { entry.scrollIntoView({ block: 'center', behavior: 'smooth' }); } catch { /* 忽略 */ }
    }
  }

  function jumpToMainConcept(small) {
    if (small && (small.node_kind === 'condition' || small.stem_group_id)) {
      jumpToStemCondition(small);
      return;
    }
    const main = mainConceptOf(small);
    if (!main) { selectNode(small.id); return; }
    hideTip();
    selectNode(main.id);
    const cy = state.cy;
    if (!cy) return;
    const el = cy.$id(`n${main.id}`);
    if (!el.length) return;
    try { cy.animate({ center: { eles: el }, zoom: Math.max(cy.zoom(), 0.95), duration: 460, easing: 'ease-in-out' }); } catch { /* 忽略动画失败 */ }
    el.addClass('flash');
    setTimeout(() => {
      const cur = state.cy && state.cy.$id(`n${main.id}`);
      if (cur && cur.length) cur.removeClass('flash');
    }, 1200);
  }

  function bindCyEvents(cy) {
    cy.on('tap', 'node', (evt) => {
      const t = evt.target;
      const kind = t.data('kind');
      if (kind === 'concept') {
        const n = nodeById(t.data('nid'));
        if (n && (n.display || 'normal') === 'small') jumpToMainConcept(n);
        else selectNode(t.data('nid'));
      }
      else if (kind === 'fold') expandFold(t.data('foldKey'));
      else if (kind === 'cluster') clearSelection();
    });
    cy.on('dbltap', 'node[kind = "concept"]', (evt) => {
      evt.stopPropagation && evt.stopPropagation();
      const nid = evt.target.data('nid');
      const n = nodeById(nid);
      if (!n) return;
      if ((n.display || 'normal') === 'small') jumpToMainConcept(n);
      else selectNode(nid);
    });
    cy.on('dbltap', (evt) => {
      if (evt.target !== cy) return;
      if (!state.editMode || overlayOpen()) return;
      const oe = evt.originalEvent || {};
      const p = (oe.clientX !== undefined) ? modelFromClient(oe.clientX, oe.clientY) : (evt.position || { x: 0, y: 0 });
      openCreateConceptDialog({ x: p.x, y: p.y });
    });
    cy.on('tap', 'edge', (evt) => {
      const t = evt.target;
      if (t.hasClass('cross-edge') && !t.hasClass('revealed') && !t.hasClass('causal-edge')) return;
      if (t.data('rid') !== undefined && t.data('rid') !== null) selectEdge(t.data('rid'));
    });
    cy.on('tap', (evt) => { if (evt.target === cy) clearSelection(); });

    cy.on('drag', 'node[kind = "concept"]', () => { refreshSatellites(); applyEdgeCurves(); });
    cy.on('dragfree', 'node[kind = "concept"]', () => { refreshSatellites(); applyEdgeCurves(); savePositions(); });
    cy.on('pan zoom', () => { updateCurveHandle(); });

    cy.on('mouseover', 'edge', (evt) => {
      const t = evt.target;
      if (t.hasClass('cross-edge') && !t.hasClass('revealed') && !t.hasClass('causal-edge')) return;
      t.addClass('hover');
      $('#cy').style.cursor = 'pointer';
    });
    cy.on('mouseout', 'edge', (evt) => {
      evt.target.removeClass('hover');
      $('#cy').style.cursor = '';
    });
    cy.on('mouseover', 'node[kind = "concept"]', (evt) => {
      const t = evt.target;
      t.connectedEdges().filter((e) => !e.hasClass('cross-edge')).addClass('hover');
      $('#cy').style.cursor = 'pointer';
    });
    cy.on('mouseout', 'node[kind = "concept"]', (evt) => {
      evt.target.connectedEdges().filter((e) => !e.hasClass('cross-edge')).removeClass('hover');
      $('#cy').style.cursor = '';
    });
    // 小概念：悬停显示名称与说明（展开样式由 .small.hover 控制）
    cy.on('mouseover', 'node.small', (evt) => {
      const t = evt.target;
      t.addClass('hover');
      const n = nodeById(t.data('nid'));
      if (n) {
        const isCond = n.node_kind === 'condition' || n.stem_group_id;
        const main = isCond ? null : mainConceptOf(n);
        const rp = t.renderedPosition();
        if (isCond) {
          showTip(`<div class="tip-rel"><b>${esc(n.name)}</b><span class="muted">题干条件 · 点击跳到题干组里的条件条目</span></div><div class="tip-hint">可拖动调整位置；点击打开题干组并高亮该条件</div>`, { x: rp.x, y: rp.y });
        } else {
          showTip(`<div class="tip-rel"><b>${esc(n.name)}</b><span class="muted">小概念 · 与本体是同一概念</span></div><div class="tip-hint">点击放大并瞬移到主概念${main ? `「${esc(main.name)}」` : ''}；可直接拖动调整位置</div>`, { x: rp.x, y: rp.y });
        }
      }
    });
    cy.on('mouseout', 'node.small', (evt) => {
      evt.target.removeClass('hover');
      hideTip();
    });
    // 组内空间（分组岛空白区域）也能按住拖动平移视角
    cy.on('tapstart', 'node[kind = "cluster"]', (evt) => {
      const oe = evt.originalEvent;
      if (!oe || (oe.button !== undefined && oe.button !== 0)) return;
      clusterPan = { x: oe.clientX, y: oe.clientY };
    });
  }

  let clusterPan = null;
  function bindCyContainerEvents() {
    const cyEl = $('#cy');
    cyEl.addEventListener('mousemove', (evt) => {
      state.mouse = { clientX: evt.clientX, clientY: evt.clientY, inside: true };
    });
    cyEl.addEventListener('mouseleave', () => { state.mouse.inside = false; });
    // 平滑中等幅度滚轮缩放（禁用 Cytoscape 自带的突变式缩放）
    cyEl.addEventListener('wheel', (evt) => {
      if (!state.cy || !$('#graph-bar') || $('#graph-bar').classList.contains('hidden')) return;
      evt.preventDefault();
      const rect = cyEl.getBoundingClientRect();
      const dy = evt.deltaMode === 1 ? evt.deltaY * 16 : evt.deltaY;
      const factor = Math.exp(-dy * 0.0011);
      zoomTargetBy(factor, { x: evt.clientX - rect.left, y: evt.clientY - rect.top });
    }, { passive: false });
    document.addEventListener('mousemove', (evt) => {
      if (!clusterPan || !state.cy) return;
      const dx = evt.clientX - clusterPan.x;
      const dy = evt.clientY - clusterPan.y;
      if (!dx && !dy) return;
      clusterPan.x = evt.clientX;
      clusterPan.y = evt.clientY;
      state.cy.panBy({ x: dx, y: dy });
    });
    document.addEventListener('mouseup', () => { clusterPan = null; });
  }

  /* ================================================================ 搜索 */

  function searchNodes(query) {
    const q = String(query || '').trim().toLowerCase();
    if (!q) return [];
    const tokens = q.split(/\s+/).filter(Boolean);
    const results = [];
    for (const n of state.graph.nodes) {
      if (n.auto_created) continue;  // 自动生成的小概念替身不进入搜索结果（与本体同一概念）
      const name = String(n.name || '').toLowerCase();
      const def = `${n.definition || ''} ${n.context || ''}`.toLowerCase();
      let score = 0;
      let matchedField = 'name';
      if (name === q) score = 100;
      else if (name.startsWith(q)) score = 85;
      else if (name.includes(q)) score = 70;
      else if (tokens.length > 1 && tokens.every((t) => name.includes(t))) score = 60;
      else if (tokens.every((t) => def.includes(t))) { score = 35; matchedField = 'def'; }
      else {
        const longTokens = tokens.filter((t) => t.length > 1);
        if (longTokens.length && longTokens.some((t) => name.includes(t))) score = 25;
      }
      if (!score) continue;
      let snippet = '';
      if (matchedField === 'def') {
        const text = `${n.definition || ''} ${n.context || ''}`.replace(/\s+/g, ' ').trim();
        const idx = Math.max(0, text.toLowerCase().indexOf(tokens[0]));
        snippet = `${idx > 16 ? '…' : ''}${text.slice(Math.max(0, idx - 16), idx + 46)}${text.length > idx + 46 ? '…' : ''}`;
      }
      results.push({ node: n, score, snippet, matchedField });
    }
    results.sort((a, b) => (b.score - a.score)
      || ((b.node.degree || 0) - (a.node.degree || 0))
      || (a.node.name.length - b.node.name.length)
      || (a.node.id - b.node.id));
    return results;
  }

  function highlightMatch(text, query) {
    const raw = String(text ?? '');
    const q = String(query || '').trim().toLowerCase();
    if (!q) return esc(raw);
    const lower = raw.toLowerCase();
    let idx = lower.indexOf(q);
    let len = q.length;
    if (idx < 0) {
      for (const t of q.split(/\s+/)) {
        if (!t) continue;
        const i = lower.indexOf(t);
        if (i >= 0) { idx = i; len = t.length; break; }
      }
    }
    if (idx < 0) return esc(raw);
    return `${esc(raw.slice(0, idx))}<mark>${esc(raw.slice(idx, idx + len))}</mark>${esc(raw.slice(idx + len))}`;
  }

  function renderSearchResults() {
    const list = $('#search-results');
    const query = $('#graph-search').value;
    const results = state.search.results;
    const limit = 9;
    if (!results.length) {
      list.innerHTML = `<li class="search-empty">没有匹配「${esc(query.trim())}」的概念</li>`;
      renderMath(list);
      list.classList.remove('hidden');
      return;
    }
    const active = state.search.active;
    const items = results.slice(0, limit).map((r, i) => {
      const cluster = clusterOfNode(r.node.id);
      const metaParts = [];
      if (cluster) metaParts.push(`分组「${cluster.name}」`);
      if (r.node.degree) metaParts.push(`${r.node.degree} 条关系`);
      if (r.snippet) metaParts.push(r.snippet);
      return `<li class="search-item ${i === active ? 'active' : ''}" data-search-id="${r.node.id}" role="option" aria-selected="${i === active}">
        <div class="search-item-name">${highlightMatch(r.node.name, query)}</div>
        <div class="search-item-meta">${esc(metaParts.join(' · '))}</div>
      </li>`;
    }).join('');
    const more = results.length > limit ? `<li class="search-more">共 ${results.length} 个匹配，继续输入可缩小范围</li>` : '';
    list.innerHTML = items + more;
    renderMath(list);
    list.classList.remove('hidden');
  }

  function applySearchHighlight() {
    const cy = state.cy;
    if (!cy) return;
    const query = $('#graph-search').value.trim();
    const hitIds = new Set(state.search.results.map((r) => r.node.id));
    cy.batch(() => {
      cy.elements().removeClass('search-hit search-dim');
      if (!query || !hitIds.size) return;
      const hitClusters = new Set();
      hitIds.forEach((nid) => { const c = clusterOfNode(nid); if (c) hitClusters.add(c.id); });
      cy.edges().addClass('search-dim');
      cy.nodes('[kind = "concept"]').forEach((n) => {
        if (hitIds.has(n.data('nid'))) n.addClass('search-hit');
        else n.addClass('search-dim');
      });
      cy.nodes('[kind = "portal"], [kind = "badge"], [kind = "ref"], [kind = "fold"]').addClass('search-dim');
      cy.nodes('[kind = "cluster"]').forEach((c) => {
        if (!hitClusters.has(c.id())) c.addClass('search-dim');
      });
    });
  }

  function clearSearchDim() {
    const cy = state.cy;
    if (cy) cy.batch(() => { cy.elements().removeClass('search-hit search-dim'); });
  }

  function updateSearch() {
    const input = $('#graph-search');
    const q = input.value;
    $('#search-clear').classList.toggle('hidden', !q);
    state.search.results = searchNodes(q);
    state.search.active = state.search.results.length ? 0 : -1;
    if (q.trim()) renderSearchResults();
    else $('#search-results').classList.add('hidden');
    applySearchHighlight();
  }

  function closeSearchResults() { $('#search-results').classList.add('hidden'); }

  function focusSearch() {
    const input = $('#graph-search');
    if (!input || $('#graph-bar').classList.contains('hidden')) return;
    input.focus();
    input.select();
  }

  function clearSearch({ keepFocus = false } = {}) {
    const input = $('#graph-search');
    if (!input) return;
    input.value = '';
    state.search.results = [];
    state.search.active = -1;
    $('#search-clear').classList.add('hidden');
    closeSearchResults();
    applySearchHighlight();
    if (!keepFocus) input.blur();
  }

  function chooseSearchResult(nid) {
    const node = nodeById(nid);
    if (!node) return;
    const input = $('#graph-search');
    input.value = node.name;
    state.search.results = [];
    state.search.active = -1;
    $('#search-clear').classList.remove('hidden');
    closeSearchResults();
    applySearchHighlight();
    input.blur();
    selectNode(nid, { focus: true });
  }

  /* ================================================================ 画布提示 */

  function showTip(html, point) {
    const tip = $('#cy-tip');
    const stage = $('.stage').getBoundingClientRect();
    tip.innerHTML = html;
    tip.classList.remove('hidden');
    renderMath(tip);
    const w = tip.offsetWidth;
    const h = tip.offsetHeight;
    const left = Math.max(w / 2 + 8, Math.min(stage.width - w / 2 - 8, point.x));
    let top = point.y - 14;
    if (top - h < 8) top = point.y + h + 30;
    tip.style.left = `${left}px`;
    tip.style.top = `${top}px`;
  }

  function hideTip() {
    const tip = $('#cy-tip');
    if (tip) tip.classList.add('hidden');
  }

  /* ================================================================ 详情面板：概念 / 关系 */

  function hidePanelContainersExcept(keepSel) {
    ['#detail-content', '#ai-panel', '#preview-panel'].forEach((sel) => {
      const el = $(sel);
      if (el && sel !== keepSel) el.classList.add('hidden');
    });
  }

  // 从 AI 面板 / 变更预览返回：有选中项时恢复概念/关系详情，否则回到空态
  function restoreDetailPanel() {
    hidePanelContainersExcept('#detail-content');
    const panel = $('#detail-panel');
    const content = $('#detail-content');
    const hasDetail = !!(state.selected && content && content.innerHTML.trim() !== '');
    if (hasDetail) {
      state.panelMode = 'detail';
      content.classList.remove('hidden');
      $('#detail-empty').classList.add('hidden');
      panel.classList.add('open');
    } else {
      state.panelMode = 'empty';
      if (content) content.classList.add('hidden');
      $('#detail-empty').classList.remove('hidden');
      panel.classList.remove('open');
    }
    updateNavUi();
  }

  function resetRightPanel() {
    abortAiStream();
    state.ai = freshAiState();
    state.preview = { regen: null, applying: false, error: '', applied: null };
    state.panelMode = 'empty';
    hidePanelContainersExcept('');
    $('#detail-empty').classList.remove('hidden');
    $('#detail-panel').classList.remove('open');
  }

  function openDetail(html) {
    const panel = $('#detail-panel');
    hidePanelContainersExcept('#detail-content');
    state.panelMode = 'detail';
    $('#detail-empty').classList.add('hidden');
    const content = $('#detail-content');
    $('#detail-content').innerHTML = html;
    content.classList.remove('hidden');
    bindEvidenceLinks(content);
    renderMath(content);
    panel.scrollTop = 0;
    panel.classList.add('open');
    updateNavUi();
  }

  function clearSelection({ silent = false, keepPanel = false } = {}) {
    abortAllStreams();
    state.selected = null;
    state.relDetail = null;
    resetCyClasses();
    updateNavUi();
    const panel = $('#detail-panel');
    if (!panel) return;
    // AI 面板 / 变更预览独立于选中态：点击画布空白只清除选中高亮，不关闭面板
    const keepMode = keepPanel || state.panelMode === 'ai' || state.panelMode === 'preview';
    if (keepMode) {
      if (!silent) updateCurveHandle();
      return;
    }
    state.panelMode = 'empty';
    panel.classList.remove('open');
    hidePanelContainersExcept('');
    const content = $('#detail-content');
    if (content) {
      content.classList.add('hidden');
      content.innerHTML = '';
    }
    const empty = $('#detail-empty');
    if (empty) empty.classList.remove('hidden');
    if (!silent) panel.scrollTop = 0;
    updateCurveHandle();
  }

  function groupOptionsHtml(selectedId) {
    return '<option value="">未分组（跟随自动分组）</option>' + (state.graph.groups || []).map((g) => (
      `<option value="${g.id}" ${Number(selectedId) === Number(g.id) ? 'selected' : ''}>${esc(g.name)}（${g.member_count} 个概念）</option>`
    )).join('');
  }

  function relationTypesForGraph(graphType) {
    const types = (state.meta && state.meta.relation_types) || {};
    const gt = graphType || currentGraphType();
    const out = {};
    Object.entries(types).forEach(([type, meta]) => {
      if (Array.isArray(meta.graphs) && !meta.graphs.includes(gt)) return;
      out[type] = meta;
    });
    return Object.keys(out).length ? out : types;
  }

  function relationTypeOptionsHtml(selected) {
    const types = relationTypesForGraph();
    return Object.entries(types).map(([type, meta]) => (
      `<option value="${esc(type)}" ${type === selected ? 'selected' : ''}>${esc(meta.label)}（${esc(meta.desc || type)}）</option>`
    )).join('');
  }

  async function selectNode(nid, { focus = false, fromBack = false } = {}) {
    const exists = nodeById(nid);
    if (!exists) return;
    if (!fromBack && !(state.selected && state.selected.kind === 'node' && state.selected.id === nid)) pushViewStack();
    abortAllStreams();
    state.selected = { kind: 'node', id: nid };
    state.relDetail = null;
    resetCyClasses();
    updateCurveHandle();
    clearSearchDim();
    updateNavUi();
    const cy = state.cy;
    if (cy) {
      const el = cy.$id(`n${nid}`);
      if (el.length) {
        el.addClass('selected');
        el.connectedEdges().filter((e) => !e.hasClass('cross-edge')).addClass('show-label');
        revealHiddenForStep(nid);
        if (focus) cy.animate({ center: { eles: el }, zoom: Math.max(cy.zoom(), 1.0), duration: 260 });
      }
    }
    openDetail('<div class="generating"><span class="mini-spinner"></span>正在读取概念…</div>');
    try {
      const concept = await api(`/api/concepts/${nid}`);
      if (!isSelectedNode(nid)) return;
      state.conceptDetail = concept;
      openDetail(renderConceptDetail(concept));
    } catch (err) {
      if (isSelectedNode(nid)) openDetail(`<div class="section-error">${esc(err.message)}</div>`);
    }
  }

  // 相邻概念的阅读顺序：按图类型与节点种类给分节排序；related 单独展示
  const REL_SECTION_DEFS = [
    { key: 'precedesOut', title: '后学', hint: '学完它之后接着学' },
    { key: 'precedesIn', title: '先学', hint: '学习它之前应先掌握' },
    { key: 'prereqOut', title: '前置知识', hint: '理解它需要先掌握' },
    { key: 'prereqIn', title: '被需要', hint: '哪些内容需要它作为前置' },
    { key: 'usesKnowledge', title: '用到的知识', hint: '这一步用到哪些知识' },
    { key: 'stepOut', title: '下一步', hint: '解题步骤顺序' },
    { key: 'stepIn', title: '上一步', hint: '解题步骤顺序' },
    { key: 'usedByStep', title: '用到它的步骤', hint: '哪些解题步骤用到它' },
    { key: 'qSteps', title: '关键步骤', hint: '这道题的关键步骤' },
    { key: 'qOfStep', title: '所属题目', hint: '这一步属于哪道题' },
    { key: 'qAnswer', title: '参考答案', hint: '这道题的答案' },
    { key: 'aOfQ', title: '对应题目', hint: '这是哪道题的答案' },
    { key: 'stemQuestions', title: '包含小问', hint: '这道大题下的小问' },
    { key: 'stemOfQ', title: '所属题干组', hint: '属于哪道大题' },
    { key: 'broader', title: '上位 / 整体', hint: '它属于什么、是谁的一部分' },
    { key: 'narrower', title: '下位 / 组成', hint: '谁属于它、它包含什么' },
    { key: 'derives', title: '推导', hint: '前提与结论' },
    { key: 'causal', title: '因果', hint: '原因与结果' },
    { key: 'opposes', title: '对立 / 对比', hint: '相互对照或竞争' },
    { key: 'institutional', title: '制度 / 规范', hint: '规则与约束' },
    { key: 'other', title: '其他', hint: '' },
  ];
  const REL_SECTION_ORDER = {
    question: ['stemOfQ', 'qSteps', 'qAnswer', 'prereqOut', 'prereqIn', 'usedByStep', 'usesKnowledge', 'stepOut', 'stepIn', 'qOfStep', 'aOfQ', 'broader', 'narrower', 'derives', 'causal', 'opposes', 'institutional', 'other'],
    answer: ['aOfQ', 'prereqOut', 'prereqIn', 'broader', 'narrower', 'derives', 'causal', 'opposes', 'institutional', 'other'],
    step: ['usesKnowledge', 'stepOut', 'stepIn', 'prereqOut', 'qOfStep', 'broader', 'narrower', 'derives', 'causal', 'opposes', 'institutional', 'other'],
    concept: ['precedesOut', 'precedesIn', 'prereqOut', 'prereqIn', 'usedByStep', 'usesKnowledge', 'stepOut', 'stepIn', 'qSteps', 'qOfStep', 'qAnswer', 'aOfQ', 'broader', 'narrower', 'derives', 'causal', 'opposes', 'institutional', 'other'],
    condition: ['usesKnowledge', 'usedByStep', 'derives', 'prereqOut', 'prereqIn', 'causal', 'opposes', 'other'],
    stem_group: ['stemQuestions', 'other'],
  };

  function relSectionKey(type, direction) {
    if (type === 'precedes') return direction === 'out' ? 'precedesOut' : 'precedesIn';
    if (type === 'requires') return direction === 'out' ? 'prereqOut' : 'prereqIn';
    if (type === 'step_uses') return direction === 'out' ? 'usesKnowledge' : 'usedByStep';
    if (type === 'step_next') return direction === 'out' ? 'stepOut' : 'stepIn';
    if (type === 'has_step') return direction === 'out' ? 'qSteps' : 'qOfStep';
    if (type === 'contains_question') return direction === 'out' ? 'stemQuestions' : 'stemOfQ';
    if (type === 'has_answer') return direction === 'out' ? 'qAnswer' : 'aOfQ';
    if (type === 'is_a' || type === 'part_of') return direction === 'out' ? 'broader' : 'narrower';
    if (type === 'derives') return 'derives';
    if (type === 'causal') return 'causal';
    if (type === 'opposes') return 'opposes';
    if (type === 'institutional') return 'institutional';
    return 'other';
  }

  function relVerb(type, direction) {
    if (type === 'precedes') return direction === 'out' ? '接着学' : '先学';
    if (type === 'requires') return direction === 'out' ? '需要先掌握' : '被需要';
    if (type === 'step_uses') {
      const condWord = currentGraphType() === 'question' ? '条件' : '知识';
      return direction === 'out' ? `用到${condWord}` : `被步骤用到`;
    }
    if (type === 'step_next') return direction === 'out' ? '下一步' : '上一步';
    if (type === 'has_step') return direction === 'out' ? '关键步骤' : '所属题目';
    if (type === 'contains_question') return direction === 'out' ? '包含小问' : '所属题干组';
    if (type === 'has_answer') return direction === 'out' ? '参考答案' : '对应题目';
    if (type === 'is_a') return direction === 'out' ? '属于' : '下位概念';
    if (type === 'part_of') return direction === 'out' ? '是…的一部分' : '包含';
    if (type === 'derives') return direction === 'out' ? '推出' : '由它推出';
    if (type === 'causal') return direction === 'out' ? '导致' : '由它引起';
    if (type === 'opposes') return '对立 / 对比';
    if (type === 'institutional') return direction === 'out' ? '规范 / 约束' : '受其规范';
    return direction === 'out' ? '关联到' : '被关联';
  }

  function renderConceptDetail(concept) {
    const rels = concept.relations || [];
    const sectionMap = new Map();
    rels.forEach((r) => {
      const dir = r.direction || (r.source === concept.id ? 'out' : 'in');
      const otherId = dir === 'out' ? r.target : r.source;
      const otherName = dir === 'out' ? r.target_name : r.source_name;
      const key = relSectionKey(r.type, dir);
      if (!sectionMap.has(key)) {
        const def = REL_SECTION_DEFS.find((d) => d.key === key) || REL_SECTION_DEFS[REL_SECTION_DEFS.length - 1];
        sectionMap.set(key, { key, title: def.title, hint: def.hint, items: [] });
      }
      sectionMap.get(key).items.push({ ...r, _dir: dir, _otherId: otherId, _otherName: otherName, _verb: relVerb(r.type, dir) });
    });
    const kind = concept.node_kind || 'concept';
    const order = REL_SECTION_ORDER[kind] || REL_SECTION_ORDER.concept;
    const gt = currentGraphType();
    const relSections = order.filter((k) => sectionMap.has(k)).map((k) => {
      const sec = sectionMap.get(k);
      if (gt === 'question' && sec.key === 'usesKnowledge') return { ...sec, title: '用到的条件' };
      if (gt === 'question' && sec.key === 'usedByStep') return { ...sec, title: '用到它的步骤' };
      return sec;
    });
    const relHtml = relSections.map((sec) => `
      <div class="rel-section" data-section="${esc(sec.key)}">
        <div class="rel-section-head"><span>${esc(sec.title)}</span>${sec.hint ? `<em>${esc(sec.hint)}</em>` : ''}</div>
        <ul class="rel-list">${sec.items.map((r) => {
          const meta = relMeta(r.type);
          return `
          <li class="rel-item rel-item-ordered" data-relation-id="${r.id}" title="点击查看这条关系">
            <span class="rel-verb">${esc(r._verb)}</span>
            <span class="rel-names">${esc(r._otherName)}</span>
            <span class="type-chip" style="--chip:${esc(meta.color)}">${esc(meta.label)}</span>
            ${r.explanation ? `<div class="rel-exp">${esc(r.explanation)}</div>` : ''}
          </li>`;
        }).join('')}</ul>
      </div>`).join('');
    const docs = (concept.documents || []).map((d) => `<span class="doc-tag">${esc(d.title)}</span>`).join('');
    const related = concept.related || [];
    const conditions = concept.conditions || [];
    const relatedHtml = related.map((r) => {
      const meta = relMeta(r.type);
      return `
        <li class="related-item" data-related-id="${r.id}">
          <div class="related-head">
            <span class="type-chip" style="--chip:${esc(meta.color)}">${esc(meta.label)}</span>
            <button class="concept-chip" data-node-id="${r.concept_id}" type="button" title="点击查看这个概念">${esc(r.concept_name)}</button>
          </div>
          ${r.explanation ? `<div class="rel-exp">${esc(r.explanation)}</div>` : ''}
        </li>`;
    }).join('');
    const conditionHtml = conditions.map((cond) => {
      const rels = (cond.relations || []).filter((x) => x.type === 'derives');
      const relBtns = rels.map((x) => {
        const word = x.direction === 'out' ? '推出' : '由它推出';
        return `<button class="link-btn condition-rel" type="button" data-relation-id="${x.id}" title="${esc(x.explanation || '点击查看这条推导的思维链')}">${word} ${esc(x.other_name)} · 推导</button>`;
      }).join('');
      return `
        <li class="related-item condition-entry" data-condition-id="${cond.id}" data-condition-entity="${cond.entity_id ?? ''}">
          <div class="condition-text">${esc(cond.text)}</div>
          ${relBtns ? `<div class="condition-rels">${relBtns}</div>` : ''}
        </li>`;
    }).join('');
    const conditionsSection = `
      <section class="panel-section" data-section="stem-conditions">
        <div class="section-head"><span class="section-label">相关概念 · 题干条件（${conditions.length}）<em>不画线，步骤旁小概念指回这里</em></span></div>
        ${conditions.length
          ? `<ul class="related-list condition-list">${conditionHtml}</ul>`
          : '<p class="detail-text" style="margin-top:6px;color:var(--ink-3)">（本题干组暂无独立列出的条件）</p>'}
      </section>`;
    const cluster = clusterOfNode(concept.id);
    const isEntry = state.layout && state.layout.entry === concept.id;
    const origin = concept.origin || 'ai';
    const entity = concept.entity || null;
    const occs = concept.occurrences || [];
    const kickerBits = [esc(nodeKindLabel(kind))];
    if (concept.role === 'trunk') kickerBits.push('主干');
    else if (concept.role === 'branch') kickerBits.push('侧枝');
    if (concept.mastery === 'known') kickerBits.push('已掌握边界');
    if (concept.display === 'small') kickerBits.push('小概念 · 与本体是同一概念');
    if (isEntry) kickerBits.push('入口枢纽 · 建议从这里开始');
    if (cluster) kickerBits.push(`分组「${esc(cluster.name)}」`);
    if (concept.user_edited) kickerBits.push('已手动编辑');
    const entryHint = isEntry
      ? '<div class="entry-hint">这是整张脑图建议的入口：先读它的解释，再按下面「相邻概念」的分组顺序一块块展开；点任意一条关系可以看思维链或因果推导。</div>'
      : '';
    const occHtml = occs.length ? `
        <ul class="entity-occ">${occs.map((o) => `
          <li class="${o.is_current ? 'current' : ''}">
            <button class="concept-chip" data-node-id="${o.id}" type="button" title="点击查看这个出现位置">${esc(o.name)}</button>
            ${o.alias ? `<span class="muted">别名：${esc(o.alias)}</span>` : ''}
            ${o.group_name ? `<span class="muted">分组：${esc(o.group_name)}</span>` : ''}
            ${o.role === 'trunk' ? '<span class="kind-badge trunk">主干</span>' : o.role === 'branch' ? '<span class="kind-badge branch">侧枝</span>' : ''}
            ${o.mastery === 'known' ? '<span class="kind-badge boundary">已掌握</span>' : ''}
            ${o.is_current ? '<span class="muted">当前</span>' : ''}
          </li>`).join('')}</ul>` : '';
    const entitySection = `
      <section class="panel-section">
        <div class="section-head"><span class="section-label">概念本体与出现位置<em>${entity ? `本图共 ${occs.length} 处出现` : '独立概念'}</em></span></div>
        <div class="ov-type-row" style="margin-top:6px">
          <span class="ov-k">本体</span>
          <span class="ov-v">${entity ? esc(entity.name) : esc(concept.name)}${entity && state.editMode ? `<span class="muted"> · 概念 ID ${entity.id}</span>` : ''} ${originTag(origin)}</span>
        </div>
        ${occHtml}
        ${entity ? `<div class="edit-actions" style="margin-top:8px">
          <button class="btn ghost small" type="button" data-action="merge-entity">并入其他概念…</button>
          ${occs.length > 1 ? '<button class="btn ghost small" type="button" data-action="split-entity">拆分出现位置…</button>' : ''}
        </div>` : ''}
      </section>`;
    const evList = concept.evidence || [];
    const evHtml = evidenceItemsHtml(evList);
    const evidenceSection = `
      <section class="panel-section">
        <div class="section-head"><span class="section-label">原文证据<em>${evList.length ? `${evList.length} 条` : '暂无已验证引文'}</em></span><span class="section-actions">${originTag(origin)}</span></div>
        ${evHtml ? `<div class="detail-evidence">${evHtml}</div>` : `<p class="detail-text" style="margin-top:6px;color:var(--ink-3)">${origin === 'user' ? '这是用户手动创建或修改的内容，没有原文引文。' : origin === 'source' ? '暂无引文记录。' : '这是 AI 补充/推断的内容，没有直接对应的原文引文。'}</p>`}
      </section>`;
    const mastery = concept.mastery || '';
    const editForm = state.editMode ? `
      <section class="edit-box">
        <span class="section-label">编辑概念</span>
        <label class="edit-field"><span>名称</span><input id="edit-concept-name" class="input" type="text" maxlength="60" value="${esc(concept.name)}"></label>
        <label class="edit-field"><span>改名范围</span><select id="edit-concept-scope" class="input select">
          <option value="occurrence">仅当前语境（设为别名，不改本体）</option>
          <option value="entity">概念本体（同步所有未设别名的位置）</option>
        </select></label>
        <label class="edit-field"><span>别名（当前语境，留空跟随本体名）</span><input id="edit-concept-alias" class="input" type="text" maxlength="60" value="${esc(concept.alias || '')}"></label>
        <label class="edit-field"><span>解释</span><textarea id="edit-concept-def" class="textarea" rows="3">${esc(concept.definition || '')}</textarea></label>
        <label class="edit-field"><span>语境</span><textarea id="edit-concept-ctx" class="textarea" rows="2">${esc(concept.context || '')}</textarea></label>
        <label class="edit-field"><span>所属分组</span><select id="edit-concept-group" class="input select">${groupOptionsHtml(concept.group_id)}</select></label>
        <label class="edit-field"><span>掌握状态</span><select id="edit-concept-mastery" class="input select">
          <option value="" ${mastery === 'known' ? '' : 'selected'}>未标记</option>
          <option value="known" ${mastery === 'known' ? 'selected' : ''}>已掌握（作为边界，不再向外展开）</option>
        </select></label>
        <label class="edit-field"><span>概念 ID（改到已有 ID = 并入该本体；填新 ID = 拆出独立概念，均先预览确认）</span><input id="edit-concept-entity" class="input" type="text" value="${entity ? entity.id : ''}" placeholder="例如：12"></label>
        <div class="edit-actions">
          <button class="btn primary small" data-action="save-concept" type="button">保存修改</button>
          <button class="btn ghost danger small" data-action="delete-concept" type="button">删除当前出现位置</button>
        </div>
        <div class="edit-actions">
          <button class="btn ghost small" data-action="duplicate-node" type="button" title="Ctrl+Shift+C">复制同名节点</button>
        </div>
      </section>` : '';
    const canPrereq = gt === 'question' || gt === 'course';
    const foldKeySel = selectedFoldKey();
    const foldCount = foldKeySel ? foldDescendants(foldKeySel).length : 0;
    const foldedSel = !!(foldKeySel && state.view.collapsed.has(foldKeySel));
    const navSection = `
      <section class="panel-section nav-section">
        <div class="section-head"><span class="section-label">大图导航<em>只影响视图，不改内容</em></span></div>
        <div class="edit-actions">
          <button class="btn ghost small" type="button" data-action="focus-path" title="高亮从入口到本概念的路径，其余变暗">◎ 聚焦路径</button>
          ${foldCount ? `<button class="btn ghost small" type="button" data-action="fold-toggle" title="${foldedSel ? '展开被折叠的下级概念' : '折叠下级概念，只保留本概念'}">${foldedSel ? '⊞ 展开' : `⊟ 折叠（隐藏 ${foldCount} 个）`}</button>` : ''}
          ${state.view.focus ? '<button class="btn ghost small" type="button" data-action="exit-focus">退出聚焦</button>' : ''}
        </div>
        <p class="field-hint">折叠与「隐藏已掌握」只改变画布显示，不改变布局位置、不写入脑图。</p>
      </section>`;
    const regenSection = `
      <section class="panel-section regen-section">
        <div class="section-head"><span class="section-label">局部重生成<em>先预览再应用</em></span></div>
        <div class="edit-actions">
          <button class="btn ghost small" type="button" data-action="regen-explain" title="让模型重新解释这个概念（先给出变更预览，确认后才写入）">重新生成解释…</button>
          ${canPrereq ? '<button class="btn ghost small" type="button" data-action="regen-prereqs" title="补充图中尚未出现的直接前置知识（先预览再应用）">补充前置知识…</button>' : ''}
        </div>
        <p class="field-hint">生成的是变更提案：在右侧「变更预览」里确认后才会改图，应用时自动保存版本快照（Ctrl+Z 可撤销）。</p>
      </section>`;
    return `
      <div class="detail-kicker">${kickerBits.join(' · ')}</div>
      <h2 class="detail-title">${esc(concept.name)}</h2>
      ${entryHint}
      <section class="panel-section" style="border-top:none;margin-top:12px;padding-top:0">
        <div class="section-label">解释</div>
        <p class="detail-text" style="margin-top:6px">${esc(concept.definition || '（暂无解释）')}</p>
      </section>
      ${concept.full_text ? `<section class="panel-section">
        <div class="section-label">${kind === 'stem_group' ? '完整题干' : '完整文本'}</div>
        <p class="detail-text detail-fulltext" style="margin-top:6px">${esc(concept.full_text)}</p>
      </section>` : ''}
      <section class="panel-section">
        <div class="section-label">在文本中的语境</div>
        <p class="detail-text" style="margin-top:6px">${esc(concept.context || '（暂无语境说明）')}</p>
      </section>
      <section class="panel-section">
        <div class="section-label">来自资料</div>
        <div class="doc-tags" style="margin-top:7px">${docs || '<span class="muted">—（手动创建或暂无来源记录）</span>'}</div>
      </section>
      ${entitySection}
      ${evidenceSection}
      <section class="panel-section">
        <div class="section-head"><span class="section-label">相邻概念（${rels.length}）<em>按学习顺序排列</em></span></div>
        ${relHtml || '<p class="detail-text" style="margin-top:6px;color:var(--ink-3)">还没有相邻的概念</p>'}
      </section>
      ${kind === 'stem_group' ? conditionsSection : `<section class="panel-section">
        <div class="section-head"><span class="section-label">相关概念（${related.length}）<em>不画线</em></span></div>
        ${related.length
          ? `<ul class="related-list">${relatedHtml}</ul>`
          : '<p class="detail-text" style="margin-top:6px;color:var(--ink-3)">（没有记录到相关概念）</p>'}
      </section>`}
      ${navSection}
      ${regenSection}
      ${editForm}`;
  }

  function renderRelationDetail(rel) {
    const edge = edgeById(rel.id) || {};
    const source = nodeById(rel.source !== undefined ? rel.source : edge.source);
    const target = nodeById(rel.target !== undefined ? rel.target : edge.target);
    const meta = relMeta(rel.type);
    const isCausal = rel.type === 'causal';
    const docs = (rel.documents || []).map((d) => `<span class="doc-tag">${esc(d.title)}</span>`).join('');
    const origin = rel.origin || 'ai';
    const evList = rel.evidence || [];
    const evHtml = evidenceItemsHtml(evList);
    const evidenceSection = `
      <section class="panel-section">
        <div class="section-head"><span class="section-label">原文证据<em>${evList.length ? `${evList.length} 条` : '暂无已验证引文'}</em></span><span class="section-actions">${originTag(origin)}</span></div>
        ${evHtml ? `<div class="detail-evidence">${evHtml}</div>` : `<p class="detail-text" style="margin-top:6px;color:var(--ink-3)">${origin === 'user' ? '这是用户手动创建或修改的关系，没有原文引文。' : '这是 AI 补充/推断的关系，没有直接对应的原文引文。'}</p>`}
      </section>`;
    const causalPanel = isCausal ? `
      <section class="panel-section causal-panel">
        <div class="section-head">
          <span class="section-label">因果推导<em>高亮上游因果链</em></span>
          <span class="section-actions">${rel.has_causal_analysis
            ? `<button class="link-btn" data-action="regen-causal" type="button">重新生成</button>`
            : `<button class="link-btn" data-action="show-causal" type="button">生成因果推导</button>`}</span>
        </div>
        <div id="causal-section" class="section-body"><p class="muted section-idle">${rel.has_causal_analysis ? '正在读取已缓存的因果推导…' : '点击上方按钮后才会生成因果推导，不会自动请求模型。'}</p></div>
      </section>` : '';
    const editForm = state.editMode ? `
      <section class="edit-box">
        <span class="section-label">编辑关系</span>
        <label class="edit-field"><span>关系类型</span><select id="edit-rel-type" class="input select">${relationTypeOptionsHtml(rel.type)}</select></label>
        <label class="edit-field"><span>为什么有这条关系</span><textarea id="edit-rel-expl" class="textarea" rows="3">${esc(rel.explanation || '')}</textarea></label>
        <div class="edit-actions">
          <button class="btn primary small" data-action="save-relation" type="button">保存修改</button>
          <button class="btn ghost danger small" data-action="delete-relation" type="button">删除关系</button>
        </div>
        <div class="curve-hint" id="curve-value">当前：${typeof rel.curve === 'number' ? `弧度 ${rel.curve} px` : '自动排线'}。选中连线后，在画布上拖动中点手柄可把直线拽成曲线；双击手柄恢复自动。</div>
        ${typeof rel.curve === 'number' ? '<div class="edit-actions"><button class="btn ghost small" data-action="reset-curve" type="button">恢复自动弧度</button></div>' : ''}
      </section>` : '';
    return `
      <div class="detail-kicker">关系${rel.user_edited ? ' · 已手动编辑' : ''} · ${esc(originLabel(origin))}</div>
      <div class="rel-title">
        <button class="concept-chip" data-node-id="${source ? source.id : ''}" type="button">${esc(rel.source_name || (source ? source.name : '?'))}</button>
        <span class="type-chip" style="--chip:${esc(meta.color)}">${esc(meta.label)}</span>
        <button class="concept-chip" data-node-id="${target ? target.id : ''}" type="button">${esc(rel.target_name || (target ? target.name : '?'))}</button>
      </div>
      <p class="rel-dir-hint">${esc(meta.desc || '')}</p>
      <section class="panel-section" style="margin-top:14px">
        <div class="section-label">为什么有这条关系</div>
        <p class="detail-text" style="margin-top:6px">${esc(rel.explanation || '（抽取时没有记录说明）')}</p>
      </section>
      <section class="panel-section">
        <div class="section-label">来自资料</div>
        <div class="doc-tags" style="margin-top:7px">${docs || '<span class="muted">—（手动创建或暂无来源记录）</span>'}</div>
      </section>
      ${evidenceSection}
      ${causalPanel}
      <section class="panel-section"${isCausal ? '' : ' style="margin-top:14px"'}>
        <div class="section-head">
          <span class="section-label">思维链</span>
          <span class="section-actions">${rel.has_chain
            ? `<button class="link-btn" data-action="regen-chain" type="button">重新生成</button>`
            : `<button class="link-btn" data-action="show-chain" type="button">生成思维链</button>`}</span>
        </div>
        <div id="chain-section" class="section-body"><p class="muted section-idle">${rel.has_chain ? '正在读取已缓存的思维链…' : '点击上方按钮后才会生成思维链，不会自动请求模型。'}</p></div>
      </section>
      ${editForm}`;
  }

  function setSection(id, html) {
    const el = document.getElementById(id);
    if (!el) return;
    el.innerHTML = html;
    // 同步渲染公式：流式/缓存回填时在同一帧内完成 KaTeX，避免先闪一下原始 $...$ 再排版
    renderMath(el);
  }

  const loadingHtml = (text) => `<div class="generating"><span class="mini-spinner"></span>${esc(text)}</div>`;
  const errorHtml = (msg) => `<div class="section-error">${esc(msg)}</div>`;

  /* ---------- 流式讲解：从还不完整的 JSON 文本里宽容地取出已生成的部分 ---------- */

  // 与后端 app/llm.py 的 _LATEX_ESCAPE_COMMANDS 保持一致：以 b/f/n/r/t 开头的 LaTeX 命令
  // 在 JSON 里若只写了一个反斜杠，不能被当成 \b \f \n \r \t 控制字符吞掉。
  const LATEX_ESC_WORDS = new Set([
    'bar', 'backslash', 'because', 'begin', 'beta', 'between', 'bf', 'big', 'bigcap', 'bigcup',
    'biggl', 'bigg', 'biggr', 'bigl', 'bigodot', 'bigoplus', 'bigotimes', 'bigr', 'bigsqcup',
    'biguplus', 'bigvee', 'bigwedge', 'binom', 'bm', 'boldsymbol', 'bot', 'boxed', 'brace',
    'brack', 'breve', 'bullet',
    'fbox', 'fcolorbox', 'flat', 'footnotesize', 'forall', 'frac', 'frown',
    'nabla', 'natural', 'nearrow', 'neg', 'ne', 'neq', 'newline', 'nexists', 'ngeq', 'ngtr',
    'ni', 'nleftarrow', 'nleftrightarrow', 'nleq', 'nless', 'nmid', 'nmodels', 'nnot', 'not',
    'notin', 'nparallel', 'nrightarrow', 'nRightarrow', 'nsim', 'nsubseteq', 'nsupseteq', 'nu',
    'nvdash', 'nwarrow',
    'raise', 'rangle', 'rbrace', 'rbrack', 'rceil', 'ref', 'renewcommand', 'require', 'restriction',
    'rho', 'right', 'rightarrow', 'rightleftharpoons', 'rightrightarrows', 'risingdotseq', 'rlap',
    'rm', 'root', 'round', 'rule', 'rvert', 'rVert',
    'tag', 'tan', 'tanh', 'tau', 'text', 'textbf', 'textcircled', 'textcolor', 'textit', 'theta', 'times',
    'textnormal', 'textrm', 'textsf', 'textstyle', 'texttt', 'tfrac', 'therefore', 'thickspace',
    'thinspace', 'tilde', 'tiny', 'to', 'today', 'top', 'triangle', 'triangledown', 'triangleleft',
    'triangleq', 'triangleright', 'tt', 'ttfamily',
  ]);
  // 流式截断可能停在命令中间（如 \fra）：已出现的前缀也按 LaTeX 字面反斜杠处理
  const LATEX_ESC_PREFIXES = new Set();
  LATEX_ESC_WORDS.forEach((w) => {
    for (let k = 2; k < w.length; k += 1) LATEX_ESC_PREFIXES.add(w.slice(0, k));
  });

  function partialJsonString(text, key) {
    const re = new RegExp('"' + key + '"\\s*:\\s*"');
    const m = re.exec(text);
    if (!m) return { value: '', complete: false, started: false };
    let i = m.index + m[0].length;
    let out = '';
    const escapes = { n: '\n', t: '\t', r: '\r', b: '\b', f: '\f', '"': '"', '\\': '\\', '/': '/' };
    while (i < text.length) {
      const ch = text[i];
      if (ch === '"') return { value: out, complete: true, started: true };
      if (ch === '\\') {
        const nxt = text[i + 1];
        if (nxt === undefined) break;                      // 转义序列还没传完
        if (nxt === 'u') {
          const hex = text.slice(i + 2, i + 6);
          if (hex.length < 4 || !/^[0-9a-fA-F]{4}$/.test(hex)) { out += '\\'; i += 1; continue; }
          out += String.fromCharCode(parseInt(hex, 16));
          i += 6;
          continue;
        }
        if (nxt === '\\' || nxt === '"' || nxt === '/') {
          out += escapes[nxt];
          i += 2;
          continue;
        }
        if (nxt === 'b' || nxt === 'f' || nxt === 'n' || nxt === 'r' || nxt === 't') {
          let j = i + 1;
          while (j < text.length && /[A-Za-z]/.test(text[j])) j += 1;
          const word = text.slice(i + 1, j);
          if (LATEX_ESC_WORDS.has(word) || (word.length >= 2 && LATEX_ESC_PREFIXES.has(word))) {
            out += '\\';
            i += 1;
            continue;
          }
          out += escapes[nxt];
          i += 2;
          continue;
        }
        // 非法的 JSON 转义（如 \alpha）：保留反斜杠字面量
        out += '\\';
        i += 1;
        continue;
      }
      out += ch;
      i += 1;
    }
    return { value: out, complete: false, started: true };
  }

  function partialJsonSteps(text) {
    const m = /"steps"\s*:\s*\[/.exec(text);
    if (!m) return [];
    let i = m.index + m[0].length;
    const steps = [];
    while (i < text.length) {
      while (i < text.length && /[\s,]/.test(text[i])) i += 1;
      if (i >= text.length || text[i] !== '{') break;
      let depth = 0;
      let inStr = false;
      let esc = false;
      let j = i;
      let closed = false;
      for (; j < text.length; j += 1) {
        const ch = text[j];
        if (inStr) {
          if (esc) esc = false;
          else if (ch === '\\') esc = true;
          else if (ch === '"') inStr = false;
        } else if (ch === '"') inStr = true;
        else if (ch === '{') depth += 1;
        else if (ch === '}') { depth -= 1; if (depth === 0) { closed = true; j += 1; break; } }
      }
      const objText = text.slice(i, closed ? j : text.length);
      const title = partialJsonString(objText, 'title');
      const body = partialJsonString(objText, 'body');
      steps.push({ title: title.value, body: body.value, closed, bodyComplete: body.complete });
      if (!closed) break;
      i = j;
    }
    return steps;
  }

  function parsePartialDoc(raw, kind) {
    const steps = partialJsonSteps(raw);
    if (kind === 'causal') {
      return {
        conclusion: partialJsonString(raw, 'conclusion').value,
        steps,
        takeaway: partialJsonString(raw, 'takeaway').value,
      };
    }
    return {
      gist: partialJsonString(raw, 'gist').value,
      steps,
      caveat: partialJsonString(raw, 'caveat').value,
    };
  }

  function renderStreamingBlock(partial, { kind = 'chain', streaming = true, model = '' } = {}) {
    const isCausal = kind === 'causal';
    const caret = '<span class="stream-caret"></span>';
    const steps = partial.steps || [];
    const stepsHtml = steps.map((s, idx) => {
      const isLast = idx === steps.length - 1;
      const tail = streaming && isLast && !s.bodyComplete ? caret : '';
      return `<li>
        <div class="step-title">${esc(s.title || '…')}${streaming && isLast && !s.title ? caret : ''}</div>
        <div class="step-body">${esc(s.body)}${tail}</div>
      </li>`;
    }).join('');
    const stepsBlock = stepsHtml ? `<ol class="chain-steps${isCausal ? ' causal-steps' : ''}">${stepsHtml}</ol>` : '';
    const note = streaming
      ? `<div class="streaming-note"><span class="mini-spinner"></span>正在生成${model ? ' · ' + esc(model) : ''}…</div>`
      : '';
    if (isCausal) {
      const head = partial.conclusion
        ? `<p class="causal-conclusion">${esc(partial.conclusion)}${streaming && !steps.length ? caret : ''}</p>` : '';
      const tail = partial.takeaway
        ? `<div class="causal-takeaway"><span class="terminal-tag">记住</span>${esc(partial.takeaway)}${streaming ? caret : ''}</div>` : '';
      return `${head}${stepsBlock}${tail}${note}`;
    }
    const head = partial.gist
      ? `<p class="chain-gist">${esc(partial.gist)}${streaming && !steps.length ? caret : ''}</p>` : '';
    const tail = partial.caveat
      ? `<div class="chain-caveat"><span class="terminal-tag">边界</span>${esc(partial.caveat)}${streaming ? caret : ''}</div>` : '';
    return `${head}${stepsBlock}${tail}${note}`;
  }

  function abortStream(kind) {
    const ctrl = state.streams[kind];
    if (ctrl) {
      try { ctrl.abort(); } catch { /* 忽略 */ }
      state.streams[kind] = null;
    }
  }

  function abortAllStreams() {
    abortStream('chain');
    abortStream('causal');
  }

  function renderChainBlock(data) {
    const chain = data.chain;
    if (!chain) return `<div class="raw-text">${esc(data.raw || '（没有返回内容）')}</div>`;
    return `
      ${chain.gist ? `<p class="chain-gist">${esc(chain.gist)}</p>` : ''}
      <ol class="chain-steps">
        ${chain.steps.map((s) => `
          <li>
            <div class="step-title">${esc(s.title)}</div>
            <div class="step-body">${esc(s.body)}</div>
          </li>`).join('')}
      </ol>
      ${chain.caveat ? `<div class="chain-caveat"><span class="terminal-tag">边界</span>${esc(chain.caveat)}</div>` : ''}
      <div class="cached-note">${data.cached ? '已缓存' : '新生成'}${data.model ? ' · ' + esc(data.model) : ''}</div>`;
  }

  function renderCausalBlock(data) {
    const analysis = data.analysis;
    if (!analysis) return `<div class="raw-text">${esc(data.raw || '（没有返回内容）')}</div>`;
    return `
      ${analysis.conclusion ? `<p class="causal-conclusion">${esc(analysis.conclusion)}</p>` : ''}
      <ol class="chain-steps causal-steps">
        ${analysis.steps.map((s) => `
          <li>
            <div class="step-title">${esc(s.title)}</div>
            <div class="step-body">${esc(s.body)}</div>
          </li>`).join('')}
      </ol>
      ${analysis.takeaway ? `<div class="causal-takeaway"><span class="terminal-tag">记住</span>${esc(analysis.takeaway)}</div>` : ''}
      <div class="cached-note">${data.cached ? '已缓存' : '新生成'}${data.model ? ' · ' + esc(data.model) : ''}</div>`;
  }

  async function selectEdge(rid, { focus = false, fromBack = false } = {}) {
    const edge = edgeById(rid);
    if (!edge) return;
    if (!fromBack && !(state.selected && state.selected.kind === 'edge' && state.selected.id === rid)) pushViewStack();
    abortAllStreams();
    state.selected = { kind: 'edge', id: rid };
    resetCyClasses();
    clearSearchDim();
    updateNavUi();
    const cy = state.cy;
    if (cy) {
      const el = cy.$id(`r${rid}`);
      if (el.length) {
        el.addClass('selected');
        if (el.hasClass('cross-edge')) el.addClass('revealed');
        if (focus) cy.animate({ center: { eles: el }, zoom: Math.max(cy.zoom(), 1.0), duration: 260 });
      }
    }
    updateCurveHandle();
    openDetail('<div class="generating"><span class="mini-spinner"></span>正在读取关系…</div>');
    let rel;
    try {
      rel = await api(`/api/relations/${rid}`);
    } catch (err) {
      if (isSelectedEdge(rid)) openDetail(`<div class="section-error">${esc(err.message)}</div>`);
      return;
    }
    if (!isSelectedEdge(rid)) return;
    state.relDetail = rel;
    const local = edgeById(rid) || edge;
    rel.source = local.source;
    rel.target = local.target;
    openDetail(renderRelationDetail(rel));
    // 有缓存就直接显示（不发模型请求）；没有缓存仍等用户点按钮或按 Z 显式生成。
    if (rel.has_chain) loadThoughtChain(local, false);
    if (rel.type === 'causal' && rel.has_causal_analysis) loadCausalAnalysis(local, false);
  }

  // 在详情面板的某个区块里跑一次流式讲解：loading → 逐字渲染 → 完成渲染 / 错误（保留已生成的部分）
  async function runSectionStream({ kind, path, force, sectionId, edgeId, loadingText }) {
    abortStream(kind);
    const ctrl = new AbortController();
    state.streams[kind] = ctrl;
    const current = () => state.streams[kind] === ctrl;
    const visible = () => isSelectedEdge(edgeId) && edgeById(edgeId);
    setSection(sectionId, loadingHtml(loadingText));
    let raw = '';
    let model = '';
    let scheduled = false;
    const paint = () => {
      scheduled = false;
      if (!current() || !visible()) return;
      setSection(sectionId, renderStreamingBlock(parsePartialDoc(raw, kind), { kind, streaming: true, model }));
    };
    const finishWithError = (message) => {
      if (current()) state.streams[kind] = null;
      if (!visible()) return;
      const err = `<div class="section-error">${esc(message || '生成失败')}</div>`;
      setSection(sectionId, raw.trim()
        ? `${renderStreamingBlock(parsePartialDoc(raw, kind), { kind, streaming: false, model })}${err}`
        : err);
    };
    try {
      await apiStream(path, { force }, {
        signal: ctrl.signal,
        onEvent: (evt) => {
          if (!current()) return;
          if (evt.type === 'start') {
            model = evt.model || '';
            if (kind === 'causal' && Array.isArray(evt.node_ids)) applyCausalHighlight(evt.node_ids, evt.edge_ids || []);
            return;
          }
          if (evt.type === 'delta') {
            raw += evt.text || '';
            if (!scheduled) { scheduled = true; requestAnimationFrame(paint); }
            return;
          }
          if (evt.type === 'done') {
            state.streams[kind] = null;
            const data = evt.data || {};
            if (kind === 'chain') state.chainCache.set(edgeId, data);
            else state.causalCache.set(edgeId, data);
            if (!visible()) return;
            if (kind === 'chain') {
              setSection(sectionId, renderChainBlock(data));
              return;
            }
            if (Array.isArray(data.node_ids)) applyCausalHighlight(data.node_ids, data.edge_ids || []);
            setSection(sectionId, renderCausalBlock(data));
            return;
          }
          if (evt.type === 'error') finishWithError(evt.message);
        },
      });
    } catch (err) {
      if (err && err.name === 'AbortError') return;
      if (!current()) return;
      finishWithError(err && err.message);
    }
  }

  function loadThoughtChain(edge, force = false) {
    const rid = edge.id;
    const cached = force ? null : state.chainCache.get(rid);
    if (cached) {
      abortStream('chain');
      if (isSelectedEdge(rid) && edgeById(rid)) setSection('chain-section', renderChainBlock({ ...cached, cached: true }));
      return;
    }
    return runSectionStream({
      kind: 'chain', path: `/api/relations/${rid}/thought-chain/stream`, force,
      sectionId: 'chain-section', edgeId: rid, loadingText: '正在展开思维链…',
    });
  }

  function loadCausalAnalysis(edge, force = false) {
    const rid = edge.id;
    const cached = force ? null : state.causalCache.get(rid);
    if (cached) {
      abortStream('causal');
      if (isSelectedEdge(rid) && edgeById(rid)) {
        applyCausalHighlight(cached.node_ids || [], cached.edge_ids || []);
        setSection('causal-section', renderCausalBlock({ ...cached, cached: true }));
      }
      return;
    }
    return runSectionStream({
      kind: 'causal', path: `/api/relations/${rid}/causal-analysis/stream`, force,
      sectionId: 'causal-section', edgeId: rid, loadingText: '正在高亮因果路径并逐步推导…',
    });
  }

  /* ================================================================ 编辑操作：概念 / 关系 / 分组 */

  async function saveConceptEdit(cid) {
    const cur = (state.conceptDetail && state.conceptDetail.id === cid) ? state.conceptDetail : null;
    const nameEl = $('#edit-concept-name');
    const name = nameEl ? nameEl.value.trim() : '';
    if (!name) { toast('概念名称不能为空', 'error'); return; }
    const definition = $('#edit-concept-def').value;
    const context = $('#edit-concept-ctx').value;
    const groupRaw = $('#edit-concept-group').value;
    const scopeEl = $('#edit-concept-scope');
    const scope = scopeEl ? scopeEl.value : 'occurrence';
    const aliasEl = $('#edit-concept-alias');
    const masteryEl = $('#edit-concept-mastery');
    const entityEl = $('#edit-concept-entity');
    // 概念 ID 变更：并入已有本体 / 拆出独立概念（都先预览确认）
    const rawEntity = entityEl ? entityEl.value.trim() : '';
    const curEntityId = cur && cur.entity ? cur.entity.id : (cur ? cur.entity_id : null);
    if (cur && rawEntity !== '' && curEntityId !== null && rawEntity !== String(curEntityId)) {
      await handleConceptIdChange(cur, rawEntity);
      return;
    }
    const aliasVal = aliasEl ? aliasEl.value.trim() : '';
    const curAlias = cur && cur.alias ? cur.alias : '';
    const masteryVal = masteryEl ? masteryEl.value : '';
    const body = { definition, context, group_id: groupRaw === '' ? null : Number(groupRaw), scope };
    const nameChanged = cur ? cur.name !== name : true;
    const aliasChanged = aliasEl ? curAlias !== aliasVal : false;
    if (nameChanged) body.name = name;
    if (aliasChanged) body.alias = aliasVal;
    if (masteryEl) body.mastery = masteryVal;
    if (cur && !nameChanged && !aliasChanged && cur.definition === definition && cur.context === context
      && (cur.group_id === null || cur.group_id === undefined ? '' : Number(cur.group_id)) === (groupRaw === '' ? '' : Number(groupRaw))
      && (cur.mastery || '') === masteryVal) {
      toast('内容没有变化');
      return;
    }
    try {
      await api(`/api/maps/${state.currentMapId}/concepts/${cid}`, { method: 'PATCH', body });
      const msg = scope === 'entity'
        ? `已保存并同步概念本体「${name}」的修改（Ctrl+Z 可撤销）`
        : `已保存概念「${name}」的修改（Ctrl+Z 可撤销）`;
      await refreshAfterChange({ message: msg, keepSelection: true });
    } catch (err) { toast(err.message, 'error'); }
  }

  async function handleConceptIdChange(concept, rawValue) {
    const mapId = state.currentMapId;
    const curEntity = concept.entity || null;
    if (!mapId || !curEntity) return;
    let entities = [];
    try {
      const res = await api(`/api/maps/${mapId}/entities`);
      entities = res.entities || [];
    } catch (err) { toast(err.message, 'error'); return; }
    const target = entities.find((e) => String(e.id) === rawValue);
    if (target) {
      if (target.id === curEntity.id) return;
      await openEntityMergePreview(concept, target);
      return;
    }
    // 新 ID：把当前出现位置拆出为独立概念（数字视为新 ID，非数字视为新概念名）
    const newName = /^\d+$/.test(rawValue) ? concept.name : rawValue;
    await openEntitySplitPreview(concept, [concept.id], newName, `概念 ID 改为新值「${rawValue}」：将把当前出现位置拆出为独立概念（新概念自动分配新 ID）。`);
  }

  async function openMergeEntityDialog() {
    const concept = state.conceptDetail;
    const mapId = state.currentMapId;
    if (!concept || !concept.entity || !mapId) { toast('当前概念没有本体信息，无法合并', 'error'); return; }
    let entities = [];
    try {
      const res = await api(`/api/maps/${mapId}/entities`);
      entities = res.entities || [];
    } catch (err) { toast(err.message, 'error'); return; }
    const kind = concept.entity.kind || 'concept';
    const candidates = entities.filter((e) => e.id !== concept.entity.id && (e.kind || 'concept') === kind);
    if (!candidates.length) { toast('这张图里没有同种类的其他概念可以并入', 'error'); return; }
    const options = candidates.map((e) => ({ value: String(e.id), label: `${e.name}（ID ${e.id} · ${e.occurrence_count} 处出现）` }));
    openDialog({
      title: `把「${concept.entity.name}」并入其他概念？`,
      html: `<p>把概念「<b>${esc(concept.entity.name)}</b>」的所有出现位置并入另一个已有概念（同一种类）；异名位置保留原显示名作为别名。下一步先预览影响范围，再确认应用。</p>`,
      fields: [{ key: 'target_id', label: '目标概念（并入到）', type: 'select', options, value: options[0].value }],
      confirmText: '预览合并',
      onConfirm: async (v, h) => {
        const target = candidates.find((e) => String(e.id) === String(v.target_id));
        if (!target) { h.error('请选择目标概念'); return; }
        h.close();
        await openEntityMergePreview(concept, target);
      },
    });
  }

  async function openEntityMergePreview(concept, target) {
    const mapId = state.currentMapId;
    if (!mapId || !concept.entity) return;
    let pv;
    try {
      pv = await api(`/api/maps/${mapId}/entity-merge-preview`, {
        method: 'POST', body: { source_id: concept.entity.id, target_id: target.id, collapse_same_group: true },
      });
    } catch (err) { toast(err.message, 'error'); return; }
    const moves = pv.occurrences || [];
    const collapsed = pv.collapsed_occurrences || [];
    openDialog({
      title: `把「${pv.source.name}」并入「${pv.target.name}」？`,
      confirmText: '确认合并',
      html: `
        <p>${esc(pv.message)}</p>
        ${moves.length ? `<div class="dl-kicker">改为同一概念的出现位置（${moves.length}）</div><ul>${moves.map((o) => `<li class="dl-keep">${esc(o.name)}${o.group_name ? ` <span class="dl-reason">（${esc(o.group_name)}）</span>` : ''}${o.alias_after ? ` <span class="dl-reason">→ 别名 ${esc(o.alias_after)}</span>` : ''}</li>`).join('')}</ul>` : ''}
        ${collapsed.length ? `<div class="dl-kicker">同组重复位置将折叠（${collapsed.length}）</div><ul>${collapsed.map((o) => `<li class="dl-del">${esc(o.name)} <span class="dl-reason">— ${esc(o.group_name || '同组')}</span></li>`).join('')}</ul>` : ''}
        <p class="dl-reason">应用前会自动保存版本快照，并记入撤销历史（Ctrl+Z 可撤销）。</p>`,
      onConfirm: async (_v, h) => {
        try {
          await api(`/api/maps/${mapId}/entity-merge`, {
            method: 'POST', body: { source_id: concept.entity.id, target_id: target.id, collapse_same_group: true },
          });
        } catch (err) { h.error(err.message); return; }
        h.close();
        await refreshAfterChange({ message: `已把概念「${pv.source.name}」并入「${pv.target.name}」（Ctrl+Z 可撤销）` });
      },
    });
  }

  async function openSplitEntityDialog(concept) {
    const mapId = state.currentMapId;
    const occs = (concept && concept.occurrences) || [];
    if (!mapId || !concept || !concept.entity || occs.length < 2) {
      toast('这个本体只有一个出现位置，无需拆分', 'error');
      return;
    }
    openDialog({
      title: `拆分「${concept.entity.name}」的出现位置`,
      html: `
        <p>勾选要拆出为独立概念的出现位置（至少保留一个留在原本体里）；应用前先预览，并自动保存版本快照。</p>
        <div class="dl-kicker">选择要拆出的出现位置</div>
        <ul style="list-style:none;padding:0;margin:6px 0 0;display:flex;flex-direction:column;gap:5px">
          ${occs.map((o) => `<li><label class="check-line"><input type="checkbox" data-split-occ="${o.id}"> ${esc(o.name)}${o.group_name ? `（${esc(o.group_name)}）` : ''}${o.is_current ? ' <span class="muted">当前</span>' : ''}</label></li>`).join('')}
        </ul>`,
      fields: [{ key: 'new_name', label: '新概念的名称（留空则沿用所选位置的名称）', value: '', maxlength: 60 }],
      confirmText: '预览拆分',
      onConfirm: async (v, h) => {
        const ids = [...document.querySelectorAll('[data-split-occ]')].filter((el) => el.checked).map((el) => Number(el.dataset.splitOcc));
        if (!ids.length) { h.error('请至少勾选一个要拆出的出现位置'); return; }
        if (ids.length >= occs.length) { h.error('至少要保留一个出现位置在原本体里'); return; }
        const name = (v.new_name || '').trim();
        h.close();
        await openEntitySplitPreview(concept, ids, name || undefined);
      },
    });
  }

  async function openEntitySplitPreview(concept, occurrenceIds, name, note = '') {
    const mapId = state.currentMapId;
    if (!mapId || !concept.entity) return;
    let pv;
    try {
      pv = await api(`/api/maps/${mapId}/entity-split-preview`, {
        method: 'POST', body: { entity_id: concept.entity.id, occurrence_ids: occurrenceIds, name: name || null },
      });
    } catch (err) { toast(err.message, 'error'); return; }
    openDialog({
      title: '拆分概念：变更预览',
      confirmText: '确认拆分',
      html: `
        ${note ? `<p class="dl-reason">${esc(note)}</p>` : ''}
        <p>${esc(pv.message)}</p>
        <div class="dl-kicker">将拆出的出现位置（${(pv.occurrences || []).length}）</div>
        <ul>${(pv.occurrences || []).map((o) => `<li class="dl-keep">${esc(o.name)}${o.group_name ? ` <span class="dl-reason">（${esc(o.group_name)}）</span>` : ''}</li>`).join('')}</ul>
        <p class="dl-reason">原本体保留其余 ${pv.remaining} 个出现位置；新概念为「${esc(pv.new_entity_name)}」。应用前自动保存版本快照（Ctrl+Z 可撤销）。</p>`,
      onConfirm: async (_v, h) => {
        try {
          await api(`/api/maps/${mapId}/entity-split`, {
            method: 'POST', body: { entity_id: concept.entity.id, occurrence_ids: occurrenceIds, name: name || null },
          });
        } catch (err) { h.error(err.message); return; }
        h.close();
        await refreshAfterChange({ message: `已拆分出独立概念「${pv.new_entity_name}」（Ctrl+Z 可撤销）` });
      },
    });
  }

  async function saveRelationEdit(rid) {
    const type = $('#edit-rel-type').value;
    const explanation = $('#edit-rel-expl').value;
    const cur = state.relDetail && state.relDetail.id === rid ? state.relDetail : null;
    if (cur && cur.type === type && cur.explanation === explanation) { toast('关系内容没有变化'); return; }
    try {
      await api(`/api/maps/${state.currentMapId}/relations/${rid}`, { method: 'PATCH', body: { type, explanation } });
      state.chainCache.delete(rid);
      state.causalCache.delete(rid);
      await refreshAfterChange({ message: '已保存关系的修改（讲解缓存已失效，可按 Ctrl+Z 撤销）', keepSelection: true });
    } catch (err) { toast(err.message, 'error'); }
  }

  async function requestDeleteConcept(cid, name) {
    const mapId = state.currentMapId;
    if (!mapId) return;
    let preview;
    try {
      preview = await api(`/api/maps/${mapId}/concepts/${cid}/delete-preview`);
    } catch (err) { toast(err.message, 'error'); return; }
    const relList = (preview.relations || []).map((r) => (
      `<li>${esc(r.source_name)} —[${esc(r.label || r.type)}]→ ${esc(r.target_name)}</li>`
    )).join('');
    const docs = (preview.documents || []).map((d) => `<span class="doc-tag">${esc(d.title)}</span>`).join(' ');
    openDialog({
      title: `删除概念「${preview.concept.name}」？`,
      danger: true,
      confirmText: '确认删除',
      html: `
        <p>${esc(preview.message)}</p>
        ${preview.relations.length ? `<div class="dl-kicker">将同时删除 ${preview.relations.length} 条相连关系：</div><ul>${relList}</ul>` : ''}
        <p class="dl-reason">${preview.ref_count ? `还会移除 ${preview.ref_count} 个指向它的传送门引用。` : ''}${preview.documents && preview.documents.length ? `它来自：${docs}（只移除来源记录，不会删除资料文件）。` : ''}</p>`,
      onConfirm: async (_v, h) => {
        const res = await api(`/api/maps/${mapId}/concepts/${cid}?confirm=true`, { method: 'DELETE' });
        h.close();
        await refreshAfterChange({
          message: `已删除概念「${name}」，同时删除 ${res.relations_deleted || 0} 条关系、${res.refs_deleted || 0} 个传送门引用（Ctrl+Z 可撤销）`,
        });
      },
    });
  }

  async function requestDeleteRelation(rid) {
    const mapId = state.currentMapId;
    if (!mapId) return;
    let preview;
    try {
      preview = await api(`/api/maps/${mapId}/relations/${rid}/delete-preview`);
    } catch (err) { toast(err.message, 'error'); return; }
    const rel = preview.relation || {};
    openDialog({
      title: '删除这条关系？',
      danger: true,
      confirmText: '确认删除',
      html: `
        <p>${esc(preview.message)}</p>
        <p><b>${esc(rel.source_name)}</b> —[${esc(rel.label || rel.type)}]→ <b>${esc(rel.target_name)}</b></p>
        ${rel.explanation ? `<p class="dl-reason">${esc(rel.explanation)}</p>` : ''}
        ${rel.user_edited ? '<p class="dl-reason">这条关系是手动编辑过的。</p>' : ''}`,
      onConfirm: async (_v, h) => {
        await api(`/api/maps/${mapId}/relations/${rid}?confirm=true`, { method: 'DELETE' });
        h.close();
        await refreshAfterChange({ message: '已删除关系（Ctrl+Z 可撤销）' });
      },
    });
  }

  function groupFields() {
    return [{ key: 'name', label: '分组名称', placeholder: '例如：酸碱盐', maxlength: 60 }];
  }

  async function openNewGroupDialog() {
    if (!state.currentMapId) return;
    openDialog({
      title: '新建分组',
      fields: groupFields(),
      confirmText: '创建',
      onConfirm: async (v, h) => {
        const name = (v.name || '').trim();
        if (!name) { h.error('请填写分组名称'); return; }
        await api(`/api/maps/${state.currentMapId}/groups`, { method: 'POST', body: { name } });
        h.close();
        await refreshAfterChange({ message: `已新建分组「${name}」；可在概念编辑里把概念放进来`, keepSelection: true });
      },
    });
  }

  async function renameGroupDialog(gid) {
    const g = (state.graph.groups || []).find((x) => x.id === gid);
    if (!g) return;
    openDialog({
      title: '重命名分组',
      fields: [{ key: 'name', label: '分组名称', value: g.name, maxlength: 60 }],
      confirmText: '保存',
      onConfirm: async (v, h) => {
        const name = (v.name || '').trim();
        if (!name) { h.error('请填写分组名称'); return; }
        await api(`/api/maps/${state.currentMapId}/groups/${gid}`, { method: 'PATCH', body: { name } });
        h.close();
        await refreshAfterChange({ message: `已把分组「${g.name}」重命名为「${name}」（Ctrl+Z 可撤销）`, keepSelection: true });
      },
    });
  }

  async function requestDeleteGroup(gid) {
    const mapId = state.currentMapId;
    if (!mapId) return;
    let preview;
    try {
      preview = await api(`/api/maps/${mapId}/groups/${gid}/delete-preview`);
    } catch (err) { toast(err.message, 'error'); return; }
    const members = (preview.members || []).map((m) => `<li>${esc(m.name)}</li>`).join('');
    openDialog({
      title: `删除分组「${preview.group.name}」？`,
      danger: true,
      confirmText: '确认删除',
      html: `<p>${esc(preview.message)}</p>${preview.members.length ? `<div class="dl-kicker">组内概念（不会被删除）：</div><ul>${members}</ul>` : ''}`,
      onConfirm: async (_v, h) => {
        const res = await api(`/api/maps/${mapId}/groups/${gid}?confirm=true`, { method: 'DELETE' });
        h.close();
        await refreshAfterChange({ message: `已删除分组「${preview.group.name}」，${res.released || 0} 个概念回到未分组（Ctrl+Z 可撤销）`, keepSelection: true });
      },
    });
  }

  function openCreateConceptDialog({ x = null, y = null } = {}) {
    if (!state.currentMapId) { toast('请先打开一张脑图', 'error'); return; }
    openDialog({
      title: x !== null ? '在画布这里新建概念' : '新建概念',
      fields: [
        { key: 'name', label: '概念名称', maxlength: 60, placeholder: '例如：物质的量' },
        { key: 'definition', label: '解释（可选）', type: 'textarea', placeholder: '这个概念是什么意思' },
        { key: 'group', label: '放入分组（可选）', type: 'select', options: [] },
      ],
      confirmText: '创建',
      onConfirm: async (v, h) => {
        const name = (v.name || '').trim();
        if (!name) { h.error('请填写概念名称'); return; }
        const body = { name, definition: v.definition || '' };
        let created;
        if (v.group) body.group_id = Number(v.group);
        else if (x !== null && y !== null) { body.x = x; body.y = y; }
        created = await api(`/api/maps/${state.currentMapId}/concepts`, { method: 'POST', body });
        h.close();
        await refreshAfterChange({ message: `已新建概念「${name}」（Ctrl+Z 可撤销）` });
        if (created && created.id) await selectNode(created.id, { focus: true });
      },
    });
    const sel = document.querySelector('[data-dialog-field="group"]');
    if (sel) sel.innerHTML = groupOptionsHtml('');
  }

  function openCreateRelationDialog() {
    if (!state.currentMapId) { toast('请先打开一张脑图', 'error'); return; }
    const nodes = state.graph.nodes || [];
    if (nodes.length < 2) { toast('至少需要两个概念才能新建关系', 'error'); return; }
    const opts = nodes.map((n) => `<option value="${n.id}">${esc(n.name)}</option>`).join('');
    const selNode = selectedConcept();
    const allowed = relationTypesForGraph();
    const allowedEntries = Object.entries(allowed);
    const defaultType = allowed.related ? 'related' : (allowedEntries[0] ? allowedEntries[0][0] : '');
    openDialog({
      title: '新建关系',
      fields: [
        { key: 'source_id', label: '起点概念', type: 'select', options: nodes.map((n) => ({ value: String(n.id), label: n.name })), value: selNode ? String(selNode.id) : String(nodes[0].id) },
        { key: 'target_id', label: '终点概念', type: 'select', options: nodes.map((n) => ({ value: String(n.id), label: n.name })), value: String((selNode ? (nodes.find((n) => n.id !== selNode.id) || nodes[0]) : nodes[1]).id) },
        { key: 'type', label: '关系类型', type: 'select', options: allowedEntries.map(([type, meta]) => ({ value: type, label: `${meta.label}（${meta.desc || type}）` })), value: defaultType },
        { key: 'explanation', label: '为什么有这条关系（可选）', type: 'textarea', placeholder: '例如：盐由酸碱中和生成' },
      ],
      confirmText: '创建关系',
      onConfirm: async (v, h) => {
        const sourceId = Number(v.source_id);
        const targetId = Number(v.target_id);
        if (sourceId === targetId) { h.error('不能把概念连接到它自己'); return; }
        if (!v.type) { h.error('请选择关系类型'); return; }
        const created = await api(`/api/maps/${state.currentMapId}/relations`, {
          method: 'POST',
          body: { source_id: sourceId, target_id: targetId, type: v.type, explanation: v.explanation || '' },
        });
        h.close();
        await refreshAfterChange({ message: '已新建关系（Ctrl+Z 可撤销）' });
        if (created && created.id) await selectEdge(created.id, { focus: true });
      },
    });
    void opts;
  }

  /* ================================================================ 剪贴板（同名节点） */

  function copyNode() {
    const node = selectedConcept();
    if (!node) { toast('请先选中一个概念，再按 Ctrl+Shift+C 复制同名节点', 'error'); return; }
    state.clipboard = {
      kind: 'node', name: node.name, definition: node.definition || '', context: node.context || '',
    };
    toast(`已复制同名节点「${node.name}」（与原概念无关联）：把鼠标移到画布目标位置，按 Ctrl+V 粘贴`);
  }

  async function pasteClipboard() {
    if (!state.editMode) { toast('按 E 进入编辑模式后再粘贴', 'error'); return; }
    if (!state.currentMapId) { toast('请先打开一张脑图', 'error'); return; }
    const clip = state.clipboard;
    if (!clip || clip.kind !== 'node') { toast('剪贴板是空的：先选中一个概念，按 Ctrl+Shift+C 复制同名节点', 'error'); return; }
    const pos = cursorModelPos();
    try {
      const created = await api(`/api/maps/${state.currentMapId}/concepts`, {
        method: 'POST',
        body: { name: clip.name, definition: clip.definition || '', context: clip.context || '', x: pos.x, y: pos.y },
      });
      await refreshAfterChange({ message: `已粘贴同名节点「${clip.name}」（与原概念没有关系，搜索时可按分组区分；Ctrl+Z 可撤销）` });
      if (created && created.id) await selectNode(created.id);
    } catch (err) { toast(err.message, 'error'); }
  }

  function cutConcept() {
    if (!state.editMode) { toast('按 E 进入编辑模式后再剪切', 'error'); return; }
    const node = selectedConcept();
    if (!node) { toast('请先选中一个概念', 'error'); return; }
    state.clipboard = { kind: 'node', name: node.name, definition: node.definition || '', context: node.context || '' };
    requestDeleteConcept(node.id, node.name);
  }

  async function setEditMode(on) {
    if (on && !state.currentMapId) { toast('先打开或新建一张脑图', 'error'); return; }
    if (on && (state.review || state.overviewOpen)) { toast('请先返回画布再进入编辑模式', 'error'); return; }
    if (on === state.editMode) return;
    state.editMode = on;
    document.body.classList.toggle('edit-mode', on);
    updateGraphChrome();
    renderGroupPanel();
    renderEditPanels();
    if (state.selected) {
      if (state.selected.kind === 'node') selectNode(state.selected.id);
      else if (state.selected.kind === 'edge') selectEdge(state.selected.id);
    }
    if (on) {
      toast('已进入编辑模式：双击空白处新建概念，选中概念或关系后在右侧编辑；按 E 退出');
      await materializeAutoGroups();
    } else {
      toast('已退出编辑模式（修改已保存在脑图中，仍可随时撤销）');
    }
  }

  function renderEditPanels() {
    const hasMap = !!state.currentMapId;
    const overlay = !!state.review || state.overviewOpen;
    $('#edit-toolbar').classList.toggle('hidden', !(hasMap && state.graph.nodes.length && !overlay && state.editMode));
    $('#group-panel').classList.toggle('hidden', !(hasMap && state.editMode && !overlay));
    $('#edit-badge').classList.toggle('hidden', !state.editMode);
    const btn = $('#btn-edit-toggle');
    if (btn) {
      btn.classList.toggle('active', state.editMode);
      btn.textContent = state.editMode ? '✓ 编辑中' : '✎ 编辑';
      btn.disabled = !hasMap || overlay;
    }
    renderGroupPanel();
  }

  async function materializeAutoGroups() {
    const L = state.layout;
    if (!L || !state.graph.nodes.length || !state.currentMapId) return;
    const groups = (L.clusters || []).filter((c) => (
      !c.persistentId && !c.isolated && !c.pinned && c.nodeIds && c.nodeIds.length
    )).map((c) => ({ name: c.name || c.hubName || '分组', hub_id: c.hub, node_ids: c.nodeIds }));
    if (!groups.length) return;
    try {
      const res = await api(`/api/maps/${state.currentMapId}/groups/materialize`, { method: 'POST', body: { groups } });
      if (res && res.created > 0) {
        await refreshAfterChange({
          message: `已把自动分组固定为 ${res.created} 个可编辑分组（改名 / 删除 / 移入概念都会记入撤销历史）`,
          keepSelection: !!state.selected,
        });
      }
    } catch (err) { toast(`固定分组失败：${err.message}`, 'error'); }
  }

  function renderGroupPanel() {
    const list = $('#group-list');
    if (!list) return;
    const groups = state.graph.groups || [];
    list.innerHTML = groups.length ? groups.map((g) => `
      <li class="group-item" data-group-id="${g.id}">
        <span class="group-dot" aria-hidden="true"></span>
        <span class="group-name" title="${esc(g.name)}">${esc(g.name)}</span>
        <span class="group-meta">${g.member_count} 个</span>
        <button class="tree-act" type="button" data-group-regen="${g.id}" title="局部重生成：整理分组（先预览再应用）">✦</button>
        <button class="tree-act" type="button" data-group-rename="${g.id}" title="重命名分组">✎</button>
        <button class="tree-act danger" type="button" data-group-delete="${g.id}" title="删除分组（需确认）">🗑</button>
      </li>`).join('') : '<li class="group-empty">还没有固定分组；进入编辑模式会自动把当前自动分组固化下来。</li>';
  }

  /* ================================================================ 脑图简介页 */

  async function openOverview(mapId) {
    const target = mapId || state.currentMapId;
    if (!target) { toast('先打开一张脑图或导入资料', 'error'); return; }
    if (target !== state.currentMapId) await openMap(target);
    if (!state.currentMapId) return;
    try {
      state.mapInfo = await api(`/api/maps/${state.currentMapId}`);
      state.overviewOpen = true;
      renderOverview();
      updateGraphChrome();
    } catch (err) { toast(err.message, 'error'); }
  }

  function closeOverview() {
    state.overviewOpen = false;
    updateGraphChrome();
  }

  function statusPill(status) {
    if (status === 'committed') return '<span class="pill ok">已入库</span>';
    if (status === 'awaiting_review') return '<span class="pill todo">待审阅</span>';
    if (status === 'awaiting_type') return '<span class="pill todo">待确认类型</span>';
    if (status === 'paused_limit') return '<span class="pill todo">已达上限暂停</span>';
    if (status === 'queued' || status === 'running') return '<span class="pill run">处理中</span>';
    if (status === 'failed') return '<span class="pill fail">失败</span>';
    return `<span class="pill">${esc(status || '未知')}</span>`;
  }

  function importMetaLine(imp) {
    const bits = [];
    if (imp.chunk_total) bits.push(`已完成 ${imp.chunk_done || 0} / ${imp.chunk_total} 段`);
    else if (imp.status === 'queued' || imp.status === 'running') bits.push('准备分块…');
    if (imp.status === 'awaiting_type') bits.push('已识别资料类型，等待确认后开始生成');
    if (imp.status === 'paused_limit') bits.push('已达生成上限，等待你决定追加额度或提前结束');
    if (imp.updated_at) bits.push(`更新于 ${formatTime(imp.updated_at)}`);
    if (imp.error) bits.push(imp.error);
    return bits.join(' · ');
  }

  function importActionButtons(imp) {
    const btns = [];
    if (imp.status === 'awaiting_review') btns.push(`<button class="btn primary small" type="button" data-import-view="${imp.id}" data-import-mode="review">去审阅</button>`);
    if (['failed', 'queued', 'running', 'awaiting_type', 'paused_limit'].includes(imp.status)) {
      const label = imp.status === 'failed' ? '查看并继续'
        : imp.status === 'awaiting_type' ? '确认类型'
          : imp.status === 'paused_limit' ? '查看并决定' : '查看进度';
      btns.push(`<button class="btn ghost small" type="button" data-import-view="${imp.id}" data-import-mode="progress">${label}</button>`);
    }
    if (imp.status === 'failed') {
      btns.push(`<button class="btn ghost small" type="button" data-import-resume="${imp.id}">从断点继续</button>`);
      btns.push(`<button class="btn ghost small" type="button" data-import-retry="${imp.id}">重新抽取</button>`);
    }
    return btns.join('');
  }

  const LAYOUT_MODE_LABELS = {
    islands: '主题岛（知识点）',
    'course-flow': '学习主干（课程）',
    'question-dag': '分层前置（问题）',
  };

  function typeBodyHtml(info) {
    const gt = info.graph_type || 'knowledge';
    const rows = [];
    const mode = (state.layout && state.layout.mode) || (gt === 'course' ? 'course-flow' : gt === 'question' ? 'question-dag' : 'islands');
    rows.push(`<div class="ov-type-row"><span class="ov-k">图类型</span><span class="ov-v"><b>${esc(graphTypeLabel(gt))}</b> <span class="muted">· ${esc(typeSourceLabel(info.type_source, info.type_evidence))}</span></span></div>`);
    rows.push(`<div class="ov-type-row"><span class="ov-k">布局模式</span><span class="ov-v">${esc(LAYOUT_MODE_LABELS[mode] || mode)}${state.layout && state.layout.degraded ? ' <span class="origin-tag unverified">结构不符，暂用主题岛</span>' : ''}</span></div>`);
    if (state.layout && state.layout.degraded) {
      rows.push(`<div class="ov-type-row"><span class="ov-k">降级提示</span><span class="ov-v" style="color:#a14b3a">${esc(degradeText(gt))}</span></div>`);
    }
    const tev = info.type_evidence || {};
    const clsHtml = classificationHtml(tev);
    if (clsHtml) rows.push(`<div class="ov-type-row"><span class="ov-k">识别依据</span><span class="ov-v">${clsHtml}</span></div>`);
    rows.push(`<div class="ov-type-row"><span class="ov-k">学习者参数</span><span class="ov-v">${esc(learnerSummary(info.learner_profile))}</span></div>`);
    const lim = info.limits || {};
    const limBits = [];
    if (lim.max_nodes !== undefined && lim.max_nodes !== null) limBits.push(`最多 ${lim.max_nodes} 个节点`);
    if (lim.max_cost !== undefined && lim.max_cost !== null) limBits.push(`费用上限 ¥${lim.max_cost}`);
    rows.push(`<div class="ov-type-row"><span class="ov-k">生成上限</span><span class="ov-v">${limBits.length ? esc(limBits.join(' · ')) : '按类型默认'}</span></div>`);
    return rows.join('');
  }

  /* ================================================================ 历史版本（检查点） */

  const VERSION_REASON_LABELS = {
    manual: '手动保存',
    before_regenerate: '整图重新生成前',
    before_merge_maps: '合并脑图前',
    before_entity_merge: '合并概念前',
    before_entity_split: '拆分概念前',
    before_local_regen: '局部重生成前',
    before_doc_removal: '移除资料贡献前',
    before_restore: '恢复版本前自动备份',
  };

  function versionReasonLabel(v) {
    const r = String((v && v.reason) || 'manual');
    return VERSION_REASON_LABELS[r] || (v && v.auto ? '自动检查点' : '手动保存');
  }

  function versionRowHtml(v) {
    return `
      <li class="ov-item ver-item" data-version-id="${v.id}">
        <div class="ov-item-top">
          <span class="ov-item-title">${esc(v.label || versionReasonLabel(v))}</span>
          <span class="doc-tag ${v.auto ? 'ver-auto' : 'ver-manual'}">${esc(versionReasonLabel(v))}</span>
        </div>
        <div class="ov-item-meta">${formatTime(v.created_at)} · ${v.node_count} 个概念 · ${v.edge_count} 条关系 · ${v.group_count} 个分组</div>
        <div class="ov-item-actions">
          <button class="btn ghost small" type="button" data-ver-restore="${v.id}">恢复到此版本</button>
          <button class="btn ghost danger small" type="button" data-ver-delete="${v.id}">删除</button>
        </div>
      </li>`;
  }

  function versionsListHtml(versions) {
    if (!versions.length) return '<li class="ov-empty">还没有历史版本。可以点「保存当前版本」手动保存一个检查点；整图重新生成、合并脑图、合并 / 拆分概念、局部重生成应用、移除资料贡献与恢复版本前都会自动保存。</li>';
    return versions.map((v) => versionRowHtml(v)).join('');
  }

  async function loadVersions() {
    if (!state.currentMapId) return [];
    try {
      const data = await api(`/api/maps/${state.currentMapId}/versions`);
      return data.versions || [];
    } catch (err) { toast(err.message, 'error'); return []; }
  }

  async function refreshVersionsUi() {
    const versions = await loadVersions();
    const ul = $('#overview-versions');
    if (ul) ul.innerHTML = versionsListHtml(versions);
    const dlgList = $('#ver-list');
    if (dlgList) dlgList.innerHTML = versionsListHtml(versions);
    return versions;
  }

  async function openVersionsDialog() {
    if (!state.currentMapId) return;
    const versions = await loadVersions();
    openDialog({
      title: '历史版本',
      html: `
        <div class="ver-new-row">
          <input id="ver-new-label" class="input" type="text" maxlength="80" placeholder="给当前状态起个名字（可选），例如：重排前的版本" aria-label="新版本名称">
          <button id="ver-save-btn" class="btn primary small" type="button">保存当前版本</button>
        </div>
        <p class="field-hint">恢复前会先自动保存「恢复前自动备份」检查点，并把这次恢复记入撤销历史（Ctrl+Z 可撤回恢复）。自动检查点保留最近 30 个，手动保存不限。</p>
        <ul id="ver-list" class="ov-list">${versionsListHtml(versions)}</ul>`,
      hideCancel: true,
      confirmText: '关闭',
      onConfirm: (_v, h) => h.close(),
    });
  }

  function saveVersionDialog() {
    if (!state.currentMapId) return;
    openDialog({
      title: '保存当前版本',
      html: '<p class="field-hint">把当前脑图的完整快照保存为一个命名检查点，之后可在「历史版本」里一键恢复。</p>',
      fields: [{ key: 'label', label: '版本名称（可选）', value: '', placeholder: '例如：整理分组前', maxlength: 80 }],
      confirmText: '保存版本',
      onConfirm: async (v, h) => {
        try {
          await api(`/api/maps/${state.currentMapId}/versions`, { method: 'POST', body: { label: (v.label || '').trim() } });
        } catch (err) { h.error(err.message); return; }
        h.close();
        toast('已保存当前版本');
        await refreshVersionsUi();
        if (state.overviewOpen) {
          try { state.mapInfo = await api(`/api/maps/${state.currentMapId}`); renderOverview(); } catch { /* 忽略 */ }
        }
      },
    });
  }

  async function restoreVersionFlow(versionId) {
    if (!state.currentMapId) return;
    const versions = await loadVersions();
    const ver = versions.find((x) => Number(x.id) === Number(versionId));
    if (!ver) { toast('历史版本不存在（可能已被删除）', 'error'); return; }
    openDialog({
      title: '恢复到此版本',
      html: `
        <p>确定要把脑图恢复到版本 <b>${esc(ver.label || versionReasonLabel(ver))}</b>（${formatTime(ver.created_at)} · ${ver.node_count} 个概念 / ${ver.edge_count} 条关系 / ${ver.group_count} 个分组）吗？</p>
        <p>当前状态会先自动保存为「恢复前自动备份」检查点，随后整图替换为该版本的快照；这次恢复会记入撤销历史，<b>Ctrl+Z 可撤回恢复</b>。恢复后画布会重新计算布局。</p>`,
      confirmText: '恢复到此版本',
      onConfirm: async (_v, h) => {
        try {
          await api(`/api/maps/${state.currentMapId}/versions/${versionId}/restore`, { method: 'POST', body: { confirm: true } });
        } catch (err) { h.error(err.message); return; }
        h.close();
        state.view.focus = null;
        state.view.stack = [];
        await refreshAfterChange({ layout: true });
        toast(`已恢复到版本「${ver.label || versionReasonLabel(ver)}」（恢复前已自动备份，Ctrl+Z 可撤回恢复）`);
        await refreshVersionsUi();
      },
    });
  }

  async function deleteVersionFlow(versionId) {
    if (!state.currentMapId) return;
    const versions = await loadVersions();
    const ver = versions.find((x) => Number(x.id) === Number(versionId));
    openDialog({
      title: '删除历史版本',
      html: `<p>确定要删除版本 <b>${esc((ver && (ver.label || versionReasonLabel(ver))) || `#${versionId}`)}</b> 吗？删除后无法恢复该检查点（不影响当前脑图内容）。</p>`,
      confirmText: '删除',
      danger: true,
      onConfirm: async (_v, h) => {
        try {
          await api(`/api/maps/${state.currentMapId}/versions/${versionId}`, { method: 'DELETE' });
        } catch (err) { h.error(err.message); return; }
        h.close();
        toast('已删除历史版本');
        await refreshVersionsUi();
      },
    });
  }

  function renderOverview() {
    const info = state.mapInfo;
    if (!info) return;
    $('#overview-title').textContent = info.title || '未命名脑图';
    const folder = info.folder ? `文件夹「${info.folder.name}」` : '未放入文件夹';
    $('#overview-kicker').textContent = `脑图简介 · ${graphTypeLabel(info.graph_type || 'knowledge')}`;
    $('#overview-meta').textContent = `${folder} · 创建于 ${formatTime(info.created_at)} · 最近更新 ${formatTime(info.updated_at)}`;
    $('#overview-desc').textContent = info.description || '（还没有填写简介，点右上角“编辑名称与简介”补充）';
    const gCount = (info.groups || []).length;
    $('#overview-stats').innerHTML = `
      <div class="ov-stat"><b>${info.node_count ?? state.graph.nodes.length}</b><span>概念</span></div>
      <div class="ov-stat"><b>${info.edge_count ?? state.graph.edges.length}</b><span>关系</span></div>
      <div class="ov-stat"><b>${gCount}</b><span>分组</span></div>
      <div class="ov-stat"><b>${(info.documents || []).length}</b><span>资料贡献</span></div>`;
    // 图类型与学习者参数
    const tb = $('#overview-type-body');
    if (tb) {
      tb.innerHTML = typeBodyHtml(info);
      bindEvidenceLinks(tb);
    }
    // 文档贡献
    const docs = info.documents || [];
    $('#overview-doc-count').textContent = `${docs.length} 份`;
    $('#overview-docs').innerHTML = docs.length ? docs.map((d) => `
      <li class="ov-item">
        <div class="ov-item-top">
          <span class="ov-item-title">${esc(d.title)}</span>
          ${d.filename ? `<span class="doc-tag">${esc(d.filename)}</span>` : ''}
        </div>
        <div class="ov-item-meta">贡献 ${d.node_count} 个概念 · ${d.relation_count} 条关系 · 关联于 ${formatTime(d.added_at)}</div>
        <div class="ov-item-actions">
          <button class="btn ghost danger small" type="button" data-remove-doc="${d.id}">移除这篇资料的贡献</button>
        </div>
      </li>`).join('') : '<li class="ov-empty">还没有资料贡献。点右上角“导入资料到这张图”添加。</li>';
    // 导入记录
    const imports = info.imports || [];
    $('#overview-import-count').textContent = `${imports.length} 条`;
    $('#overview-imports').innerHTML = imports.length ? imports.map((imp) => `
      <li class="ov-item">
        <div class="ov-item-top">
          <span class="ov-item-title">${esc(imp.document_title || '未命名资料')}</span>
          ${statusPill(imp.status)}
        </div>
        <div class="ov-item-meta">${esc(importMetaLine(imp))}</div>
        ${importActionButtons(imp) ? `<div class="ov-item-actions">${importActionButtons(imp)}</div>` : ''}
      </li>`).join('') : '<li class="ov-empty">还没有导入记录。</li>';
    const verEl = $('#overview-versions');
    if (verEl) verEl.innerHTML = versionsListHtml(info.versions || []);
    updateHistoryUi(info.history);
  }

  function overviewChangeTypeDialog() {
    const info = state.mapInfo;
    if (!info) return;
    const cur = info.graph_type || 'knowledge';
    const types = (state.meta && state.meta.graph_types) || [
      { key: 'knowledge', label: '知识点' }, { key: 'course', label: '课程' }, { key: 'question', label: '问题' },
    ];
    const modeOf = { knowledge: '主题岛', course: '学习主干', question: '分层前置' };
    openDialog({
      title: '修改脑图类型',
      html: `
        <p>当前类型：<b>${esc(graphTypeLabel(cur))}</b>（${esc(typeSourceLabel(info.type_source, info.type_evidence))}）。</p>
        <p>切换类型后会<b>切换布局模式</b>（${types.map((t) => `${esc(t.label)} → ${esc(modeOf[t.key] || '')}`).join('；')}），并<b>清除已钉住的节点坐标</b>；<b>不会自动重新生成</b>，现有内容可能不符合新类型的结构（可随后点「重新生成」按新结构重建）。</p>
        <p class="dl-reason">此操作会记入撤销历史（Ctrl+Z 可撤销）；类型来源记为「用户选择」。</p>`,
      fields: [{
        key: 'graph_type', label: '新的图类型', type: 'select', value: cur,
        options: types.map((t) => ({ value: t.key, label: `${t.label} — ${GRAPH_TYPE_DESC[t.key] || ''}` })),
      }],
      confirmText: '确认修改类型',
      onConfirm: async (v, h) => {
        const gt = v.graph_type;
        if (!gt || gt === cur) { h.error('请选择与当前不同的类型'); return; }
        try {
          await api(`/api/maps/${state.currentMapId}`, { method: 'PATCH', body: { graph_type: gt, type_confirm: true } });
        } catch (err) { h.error(err.message); return; }
        h.close();
        await refreshAfterChange({ layout: true, message: `已将脑图类型改为「${graphTypeLabel(gt)}」：已切换布局并清除钉住坐标（不会自动重新生成）` });
        if (state.overviewOpen) {
          try { state.mapInfo = await api(`/api/maps/${state.currentMapId}`); renderOverview(); } catch { /* 忽略 */ }
        }
      },
    });
  }

  function overviewEditLearnerDialog() {
    const info = state.mapInfo;
    if (!info) return;
    const gt = info.graph_type || 'knowledge';
    openDialog({
      title: '编辑学习者参数',
      html: `<p class="field-hint">按图保存；决定图的深度与表达，不会触发重新生成。${gt === 'question' ? '问题类型必须填写「已有知识」。' : ''}</p>
        ${learnerFieldsHtml('ovl', info.learner_profile || {})}
        <div class="section-label" style="margin-top:10px">生成上限</div>
        ${limitsFieldsHtml('ovl', info.limits || {})}`,
      confirmText: '保存',
      onConfirm: async (_v, h) => {
        const learner = readLearnerForm('ovl');
        if (gt === 'question' && !learner.known) { h.error('问题类型需要填写「已有知识」：请写下学习者已经掌握的内容（可写“无”）。'); return; }
        const nodesEl = document.getElementById('ovl-max-nodes');
        const costEl = document.getElementById('ovl-max-cost');
        const limits = {};
        if (nodesEl) limits.max_nodes = nodesEl.value !== '' ? Math.round(Number(nodesEl.value)) : null;
        if (costEl) limits.max_cost = costEl.value !== '' ? Number(costEl.value) : null;
        try {
          await api(`/api/maps/${state.currentMapId}`, { method: 'PATCH', body: { learner_profile: learner, limits } });
        } catch (err) { h.error(err.message); return; }
        h.close();
        state.mapInfo = await api(`/api/maps/${state.currentMapId}`);
        renderOverview();
        toast('已保存学习者参数');
      },
    });
  }

  async function overviewEditDialog() {
    const info = state.mapInfo;
    if (!info) return;
    openDialog({
      title: '编辑名称与简介',
      fields: [
        { key: 'title', label: '脑图标题', value: info.title, maxlength: 80 },
        { key: 'description', label: '简介', type: 'textarea', value: info.description || '', placeholder: '这张脑图讲了什么？导入了哪些资料？' },
        { key: 'folder', label: '所在文件夹', type: 'select', options: [] },
      ],
      confirmText: '保存',
      onConfirm: async (v, h) => {
        const title = (v.title || '').trim();
        if (!title) { h.error('请填写脑图标题'); return; }
        await api(`/api/maps/${state.currentMapId}`, {
          method: 'PATCH',
          body: { title, description: v.description || '', folder_id: v.folder ? Number(v.folder) : null },
        });
        h.close();
        await loadTree();
        state.mapInfo = await api(`/api/maps/${state.currentMapId}`);
        renderOverview();
        toast('已保存脑图简介');
      },
    });
    const sel = document.querySelector('[data-dialog-field="folder"]');
    if (sel) sel.innerHTML = folderOptionsHtml(info.folder_id ?? '', { includeNone: true, noneLabel: '（不在文件夹）' });
  }

  async function requestRemoveDoc(docId) {
    const mapId = state.currentMapId;
    if (!mapId) return;
    let pv;
    try {
      pv = await api(`/api/maps/${mapId}/documents/${docId}/removal-preview`);
    } catch (err) { toast(err.message, 'error'); return; }
    const s = pv.summary || {};
    const delC = (pv.concepts || []).filter((c) => c.action === 'delete');
    const keepC = (pv.concepts || []).filter((c) => c.action === 'keep');
    const delR = (pv.relations || []).filter((r) => r.action === 'delete');
    const keepR = (pv.relations || []).filter((r) => r.action === 'keep');
    const html = `
      <p>将移除资料「<b>${esc(pv.document.title)}</b>」对这张脑图的贡献：删除 <b>${s.concepts_delete ?? delC.length}</b> 个只来自它的概念、<b>${s.relations_delete ?? delR.length}</b> 条只来自它的关系；保留 <b>${s.concepts_keep ?? keepC.length}</b> 个概念、<b>${s.relations_keep ?? keepR.length}</b> 条关系。资料本身不会被删除，只解除它与这张图的关联。</p>
      ${delC.length ? `<div class="dl-kicker">将删除的概念（${delC.length}）</div><ul>${delC.map((c) => `<li class="dl-del">${esc(c.name)}</li>`).join('')}</ul>` : ''}
      ${keepC.length ? `<div class="dl-kicker">将保留的概念（${keepC.length}）</div><ul>${keepC.map((c) => `<li class="dl-keep">${esc(c.name)} <span class="dl-reason">— ${esc((c.reasons || []).join('；'))}</span></li>`).join('')}</ul>` : ''}
      ${delR.length ? `<div class="dl-kicker">将删除的关系（${delR.length}）</div><ul>${delR.map((r) => `<li class="dl-del">${esc(r.source_name)} —[${esc(r.label || r.type)}]→ ${esc(r.target_name)}</li>`).join('')}</ul>` : ''}
      ${keepR.length ? `<div class="dl-kicker">将保留的关系（${keepR.length}）</div><ul>${keepR.map((r) => `<li class="dl-keep">${esc(r.source_name)} —[${esc(r.label || r.type)}]→ ${esc(r.target_name)} <span class="dl-reason">— ${esc((r.reasons || []).join('；'))}</span></li>`).join('')}</ul>` : ''}
      <p class="dl-reason">此操作可用 Ctrl+Z 撤销。</p>`;
    openDialog({
      title: '移除这份资料的贡献？',
      html,
      danger: true,
      confirmText: '确认移除贡献',
      onConfirm: async (_v, h) => {
        const res = await api(`/api/maps/${mapId}/documents/${docId}/remove?confirm=true`, { method: 'POST' });
        h.close();
        await refreshAfterChange({
          layout: true,
          message: `已移除「${pv.document.title}」的贡献：删除 ${res.concepts_delete ?? 0} 个概念、${res.relations_delete ?? 0} 条关系，保留 ${res.concepts_keep ?? 0} 个概念（Ctrl+Z 可撤销）`,
        });
        if (state.overviewOpen) {
          state.mapInfo = await api(`/api/maps/${mapId}`);
          renderOverview();
        }
      },
    });
  }

  /* ================================================================ 设置（模型） */

  async function openSettingsModal() {
    const modal = $('#settings-modal');
    const errEl = $('#settings-error');
    errEl.classList.add('hidden');
    errEl.textContent = '';
    $('#settings-api-key').value = '';
    $('#settings-save').disabled = false;
    modal.classList.remove('hidden');
    try {
      const s = await api('/api/settings');
      $('#settings-base-url').value = s.base_url || '';
      $('#settings-model').value = s.model || '';
      $('#settings-chain-model').value = s.chain_model || '';
      $('#settings-key-hint').textContent = s.api_key_configured
        ? `已配置 API Key（${s.api_key_hint || '已配置'}）；留空保存不会修改它。`
        : '尚未配置 API Key。';
      $('#settings-mode-note').textContent = s.mock
        ? '当前是演示模式（mock）：模型名暂不生效；把 .env 的 ULTIMIND_MOCK 改为 0 并重启服务后才会真正调用模型。'
        : '模型修改保存后立即生效，无需重启服务。';
    } catch (err) {
      errEl.textContent = err.message;
      errEl.classList.remove('hidden');
    }
  }

  function closeSettingsModal() {
    $('#settings-modal').classList.add('hidden');
  }

  async function saveSettings() {
    const errEl = $('#settings-error');
    errEl.classList.add('hidden');
    errEl.textContent = '';
    const body = {
      base_url: $('#settings-base-url').value.trim(),
      model: $('#settings-model').value.trim(),
      chain_model: $('#settings-chain-model').value.trim(),
    };
    const key = $('#settings-api-key').value.trim();
    if (key) body.api_key = key;
    const btn = $('#settings-save');
    btn.disabled = true;
    try {
      const saved = await api('/api/settings', { method: 'PUT', body });
      closeSettingsModal();
      try { state.status = await api('/api/status'); renderStatus(); } catch { /* 忽略 */ }
      const chain = saved.chain_model || saved.model;
      toast(`设置已保存：生成模型 ${saved.model} · 思维链模型 ${chain}`);
    } catch (err) {
      errEl.textContent = err.message;
      errEl.classList.remove('hidden');
    } finally {
      btn.disabled = false;
    }
  }

  /* ================================================================ 导入：弹窗、进度、审阅 */

  // 整图重新生成：用这张脑图关联的全部来源资料重新抽取，审阅确认后整图替换（可 Ctrl+Z 撤销）
  async function requestRegenerate() {
    const mapId = state.currentMapId;
    if (!mapId) return;
    let info;
    try { info = await api(`/api/maps/${mapId}`); } catch (err) { toast(err.message, 'error'); return; }
    state.mapInfo = info;
    const docs = info.documents || [];
    if (!docs.length) { toast('这张脑图还没有来源资料（可能是手动创建的），无法重新生成', 'error'); return; }
    const pending = (info.imports || []).find((i) => i.kind === 'regenerate' && ['queued', 'running', 'awaiting_review', 'paused_limit'].includes(i.status));
    if (pending) {
      if (pending.status === 'awaiting_review') { closeOverview(); openReview(pending.id); return; }
      $('#progress-modal').classList.remove('hidden');
      openProgressModal(pending.id);
      return;
    }
    const running = (info.imports || []).find((i) => ['queued', 'running'].includes(i.status));
    if (running) { toast('这张脑图还有正在处理的导入任务，请等待完成后再重新生成', 'error'); return; }
    const modelName = state.status && state.status.mode === 'live' ? (state.status.model || '当前模型') : '演示模式（mock）';
    const docList = docs.map((d) => `「${esc(d.title)}」`).join('、');
    const curType = info.graph_type || 'knowledge';
    const types = (state.meta && state.meta.graph_types) || [
      { key: 'knowledge', label: '知识点' }, { key: 'course', label: '课程' }, { key: 'question', label: '问题' },
    ];
    const curCls = classificationHtml(info.type_evidence || {});
    openDialog({
      title: '重新生成这张脑图？',
      html: `
        <p>将用这张脑图已关联的 <b>${docs.length}</b> 份来源资料（${docList}）按当前模型 <b>${esc(modelName)}</b> 重新抽取，完成后进入审阅页。</p>
        <div class="classify-box">
          <div class="ov-type-row"><span class="ov-k">当前图类型</span><span class="ov-v"><b>${esc(graphTypeLabel(curType))}</b> <span class="muted">· ${esc(typeSourceLabel(info.type_source, info.type_evidence))}</span></span></div>
          ${curCls ? `<div class="evidence-list">${curCls}</div>` : ''}
          <label class="field"><span class="field-label">重新生成使用的图类型</span>
            <select id="regen-type" class="input select">${types.map((t) => `<option value="${esc(t.key)}" ${t.key === curType ? 'selected' : ''}>${esc(t.label)} — ${esc(GRAPH_TYPE_DESC[t.key] || '')}</option>`).join('')}</select></label>
          <p class="field-hint">改成其他类型会按新类型的提示词、校验与布局重建，并清除已钉住的坐标；类型来源记为「用户选择」。</p>
          <span class="field-label">思考档位</span>
          <div id="regen-reasoning" class="seg reasoning-seg" role="group" aria-label="思考档位"></div>
          <p class="field-hint">档位越高思考越充分，速度更慢、费用更高；默认关闭，灰掉的档位表示当前模型不支持。</p>
          <span class="field-label">学习者参数</span>
          ${learnerFieldsHtml('regen', info.learner_profile || {})}
          <span class="field-label" style="margin-top:4px">生成上限（可选）</span>
          ${limitsFieldsHtml('regen', info.limits || {})}
        </div>
        <p>确认后，新结果会<b>整图替换</b>这张脑图现有的概念、关系、分组与讲解缓存（标题、简介、所在文件夹不变）；整次替换记为一步，可用 <b>Ctrl+Z</b> 撤销恢复旧图。</p>
        <p class="dl-reason">处理过程支持断点续传；期间可以点“收起”让它在后台继续。</p>`,
      fields: [{
        key: 'prompt', label: '附加提示词（可选）', type: 'textarea', value: '',
        placeholder: '例如：整理成三大分支；概念名更简洁；重点保留因果关系；避免两条线重叠…',
      }],
      confirmText: '开始重新生成',
      onConfirm: async (v, h) => {
        const sel = document.getElementById('regen-type');
        const graphType = (sel && sel.value) || curType;
        const learner = readLearnerForm('regen');
        if (graphType === 'question' && !learner.known) {
          h.error('问题类型需要填写「已有知识」：请写下学习者已经掌握的内容（可写“无”），用于确定前置知识展开到哪里。');
          return;
        }
        const limits = readLimitsForm('regen', graphType);
        const body = { prompt: (v.prompt || '').trim(), graph_type: graphType, learner_profile: learner };
        if (limits) body.limits = limits;
        if (graphType !== curType) body.type_source = 'user';
        if (state.regenReasoning && state.regenReasoning !== 'off') body.reasoning = state.regenReasoning;
        let payload;
        try {
          payload = await api(`/api/maps/${mapId}/regenerate`, { method: 'POST', body });
        } catch (err) { h.error(err.message); return; }
        h.close();
        closeOverview();
        toast('已开始重新生成这张脑图');
        $('#progress-modal').classList.remove('hidden');
        openProgressModal(payload.import_id);
      },
    });
    state.regenReasoning = 'off';
    const paintRegenReasoning = () => {
      const el = document.getElementById('regen-reasoning');
      if (el) el.innerHTML = reasoningSegHtml(state.regenReasoning, state.caps.data);
    };
    paintRegenReasoning();
    ensureCaps(genModel()).then(paintRegenReasoning);
  }

  function syncImportDestUi() {
    const existing = $('#import-dest-existing').checked;
    $('#import-map-select').disabled = !existing;
    $('#import-new-map-title').disabled = existing;
    $('#import-folder-select').disabled = existing;
    if (state.importContext && state.importContext.classified) updateImportTypeLock();
  }

  function selectedMapForImport() {
    const maps = state.tree.maps || [];
    const raw = $('#import-map-select').value;
    return maps.find((m) => String(m.id) === String(raw)) || null;
  }

  function updateImportTypeLock() {
    const ctx = state.importContext;
    if (!ctx || !ctx.classified) return;
    const existing = $('#import-dest-existing').checked;
    const map = existing ? selectedMapForImport() : null;
    const locked = map && map.graph_type ? map.graph_type : null;
    ctx.lockedType = locked;
    if (locked) {
      ctx.graphType = locked;
      ctx.typeSource = 'user';
    }
    renderImportTypeOptions();
    syncImportTypePanels();
  }

  function renderImportTypeOptions() {
    const ctx = state.importContext;
    const box = $('#import-type-options');
    if (!box) return;
    const types = (state.meta && state.meta.graph_types) || [
      { key: 'knowledge', label: '知识点' }, { key: 'course', label: '课程' }, { key: 'question', label: '问题' },
    ];
    const cls = ctx.classification || {};
    const locked = ctx.lockedType;
    box.innerHTML = types.map((t) => {
      const on = ctx.graphType === t.key;
      const disabled = !!locked && locked !== t.key;
      const suggested = cls.graph_type === t.key ? '（自动识别建议）' : '';
      return `
        <label class="classify-option ${on ? 'on' : ''} ${disabled ? 'disabled' : ''}">
          <span><input type="radio" name="import-type" value="${esc(t.key)}" ${on ? 'checked' : ''} ${disabled ? 'disabled' : ''}> <b>${esc(t.label)}${suggested}</b></span>
          <em>${esc(GRAPH_TYPE_DESC[t.key] || '')}</em>
        </label>`;
    }).join('');
    box.querySelectorAll('input[name="import-type"]').forEach((input) => {
      input.addEventListener('change', () => {
        if (!input.checked) return;
        showImportError('');
        const ctx2 = state.importContext;
        ctx2.graphType = input.value;
        const suggested = ctx2.classification && ctx2.classification.graph_type;
        ctx2.typeSource = (suggested && suggested === input.value) ? 'auto' : 'user';
        renderImportTypeOptions();
        syncImportTypePanels();
      });
    });
    const note = $('#import-classify-note');
    if (note) {
      if (locked) {
        note.textContent = `已按目标脑图类型锁定为「${graphTypeLabel(locked)}」`;
      } else if (ctx.classification) {
        const cls2 = ctx.classification;
        const conf = typeof cls2.confidence === 'number' ? `（置信度 ${Math.round(cls2.confidence * 100)}%）` : '';
        note.textContent = ctx.typeSource === 'user'
          ? `已改为「${graphTypeLabel(ctx.graphType)}」（自动识别建议：${graphTypeLabel(cls2.graph_type)}${conf}）`
          : `自动识别为「${graphTypeLabel(ctx.graphType)}」${conf}；可手动改类型`;
      } else {
        note.textContent = '';
      }
    }
    const lockedNote = $('#import-type-locked-note');
    if (lockedNote) {
      lockedNote.classList.toggle('hidden', !locked);
      lockedNote.textContent = locked
        ? `这张脑图已经是「${graphTypeLabel(locked)}」类型，不能混入其他类型的资料；如需换类型请先在简介页修改脑图类型。`
        : '';
    }
    const ev = $('#import-type-evidence');
    if (ev) {
      ev.innerHTML = ctx.classification ? classificationHtml(ctx.classification) : '';
      bindEvidenceLinks(ev);
    }
  }

  function syncImportTypePanels() {
    const ctx = state.importContext;
    const gt = ctx.graphType || 'knowledge';
    const knownReq = $('#import-known-required');
    if (knownReq) knownReq.classList.toggle('hidden', gt !== 'question');
  }

  function resetImportModal() {
    ['#import-classify', '#import-learner', '#import-advanced'].forEach((s) => {
      const el = $(s);
      if (el) el.classList.add('hidden');
    });
    state.importReasoning = 'off';
    const clsEl = $('#import-classify-note');
    if (clsEl) clsEl.textContent = '';
    const ev = $('#import-type-evidence');
    if (ev) ev.innerHTML = '';
    const opts = $('#import-type-options');
    if (opts) opts.innerHTML = '';
    const lockedNote = $('#import-type-locked-note');
    if (lockedNote) lockedNote.classList.add('hidden');
    const known = $('#import-known');
    if (known) known.value = '';
    const methods = $('#import-methods');
    if (methods) methods.value = '';
    const ld = learnerDefaults();
    const fillSelect = (sel, arr, cur, labels) => {
      const el = $(sel);
      if (!el) return;
      el.innerHTML = arr.map((v) => `<option value="${esc(v)}" ${String(cur || '') === String(v) ? 'selected' : ''}>${esc(labels && labels[v] !== undefined ? labels[v] : (v || '不指定'))}</option>`).join('');
    };
    fillSelect('#import-goal', ld.goals, ld.defaults.goal || '理解');
    fillSelect('#import-detail', ld.details, ld.defaults.detail || '标准');
    fillSelect('#import-stage', ld.stages, '', { '': '不指定' });
    const goal = $('#import-goal');
    if (goal) goal.value = ld.defaults.goal || '理解';
    const detail = $('#import-detail');
    if (detail) detail.value = ld.defaults.detail || '标准';
    const stage = $('#import-stage');
    if (stage) stage.value = '';
    const mn = $('#import-max-nodes');
    if (mn) mn.value = '';
    const mc = $('#import-max-cost');
    if (mc) mc.value = '';
    const sub = $('#import-submit');
    if (sub) sub.textContent = '识别类型';
  }

  function openImportModal({ mapId = null, fromOverview = false } = {}) {
    state.importContext = {
      fromOverview, busy: false, classified: false, classification: null,
      graphType: 'knowledge', typeSource: 'auto', lockedType: null,
    };
    const maps = state.tree.maps || [];
    const wanted = mapId || state.currentMapId;
    const sel = $('#import-map-select');
    sel.innerHTML = maps.length
      ? maps.map((m) => `<option value="${m.id}" ${m.id === wanted ? 'selected' : ''}>${esc(m.title)}（${m.node_count} 概念）</option>`).join('')
      : '<option value="">（还没有脑图，请新建）</option>';
    $('#import-folder-select').innerHTML = folderOptionsHtml('', { includeNone: true, noneLabel: '（不放入文件夹）' });
    $('#import-dest-existing').disabled = maps.length === 0;
    const useExisting = maps.length > 0;
    $('#import-dest-existing').checked = useExisting;
    $('#import-dest-new').checked = !useExisting;
    $('#import-error').classList.add('hidden');
    $('#import-error').textContent = '';
    $('#import-name').value = '';
    $('#import-file').value = '';
    $('#import-text').value = '';
    $('#import-prompt').value = '';
    $('#import-new-map-title').value = '';
    resetImportModal();
    syncImportDestUi();
    $('#import-submit').disabled = false;
    $('#import-modal').classList.remove('hidden');
    // 延后聚焦标题框，但不要抢走用户已经点进弹窗其他输入框的焦点（否则快速填表时文字会落错地方）
    setTimeout(() => {
      const ae = document.activeElement;
      const modal = $('#import-modal');
      if (!ae || ae === document.body || !modal.contains(ae)) $('#import-name').focus();
    }, 30);
  }

  function closeImportModal() {
    $('#import-modal').classList.add('hidden');
  }

  function showImportError(message) {
    const el = $('#import-error');
    el.textContent = message || '';
    el.classList.toggle('hidden', !message);
  }

  function importFormValues() {
    const title = $('#import-name').value.trim();
    const file = $('#import-file').files[0];
    const text = $('#import-text').value.trim();
    const prompt = ($('#import-prompt').value || '').trim();
    const existing = $('#import-dest-existing').checked;
    let mapId = null;
    let newMapTitle = null;
    let folderId = null;
    if (existing) {
      const raw = $('#import-map-select').value;
      if (!raw) return { error: '请选择要导入到的现有脑图，或改选“新建脑图”' };
      mapId = Number(raw);
    } else {
      newMapTitle = $('#import-new-map-title').value.trim();
      if (!newMapTitle) return { error: '请填写新建脑图的标题，或改选“现有脑图”' };
      const f = $('#import-folder-select').value;
      folderId = f ? Number(f) : null;
    }
    if (!file && text.length < 20) return { error: '请选择一个文件，或粘贴至少 20 个字符的文本' };
    return { title, file, text, prompt, existing, mapId, newMapTitle, folderId };
  }

  async function classifyImportInModal() {
    const ctx = state.importContext;
    const vals = importFormValues();
    if (vals.error) { showImportError(vals.error); return false; }
    showImportError('');
    const btn = $('#import-submit');
    btn.disabled = true;
    btn.textContent = '正在识别资料类型…';
    try {
      let cls;
      if (vals.file) {
        // 文件此时尚未上传：先按文件名与提示词预判，正式生成时以后端读取到的完整正文为准
        cls = await api('/api/classify', {
          method: 'POST',
          body: { title: vals.title || vals.file.name, text: `${vals.file.name}\n${vals.prompt || ''}` },
        });
      } else {
        cls = await api('/api/classify', { method: 'POST', body: { title: vals.title, text: vals.text } });
      }
      ctx.classification = cls;
      ctx.classified = true;
      const existingMap = vals.existing ? selectedMapForImport() : null;
      const locked = existingMap && existingMap.graph_type ? existingMap.graph_type : null;
      ctx.lockedType = locked;
      ctx.graphType = locked || cls.graph_type || 'knowledge';
      ctx.typeSource = locked ? 'user' : 'auto';
      ['#import-classify', '#import-learner', '#import-advanced'].forEach((s) => {
        const el = $(s);
        if (el) el.classList.remove('hidden');
      });
      renderImportTypeOptions();
      syncImportTypePanels();
      await refreshImportReasoning();
      btn.textContent = '按以上设置开始生成';
      return true;
    } catch (err) {
      showImportError(err.message);
      btn.textContent = '识别类型';
      return false;
    } finally {
      btn.disabled = false;
    }
  }

  async function submitImport() {
    const ctx = state.importContext;
    if (ctx.busy) return;
    if (!ctx.classified) {
      await classifyImportInModal();
      return;
    }
    const vals = importFormValues();
    if (vals.error) { showImportError(vals.error); return; }
    const graphType = ctx.graphType || 'knowledge';
    const learner = readLearnerForm('import');
    if (graphType === 'question' && !learner.known) {
      showImportError('问题类型需要填写「已有知识」：请写下学习者已经掌握的内容（可写“无”），用于确定前置知识展开到哪里。');
      return;
    }
    const limits = readLimitsForm('import', graphType);
    const reasoning = state.importReasoning && state.importReasoning !== 'off' ? state.importReasoning : '';
    showImportError('');
    ctx.busy = true;
    const btn = $('#import-submit');
    btn.disabled = true;
    btn.textContent = vals.file && /\.(png|jpe?g)$/i.test(vals.file.name) ? '正在识别图片文字…' : '正在提交…';
    try {
      let payload;
      if (vals.file) {
        const form = new FormData();
        form.append('file', vals.file);
        if (vals.title) form.append('title', vals.title);
        form.append('map_id', vals.existing ? String(vals.mapId) : '');
        form.append('new_map_title', vals.existing ? '' : vals.newMapTitle);
        form.append('folder_id', vals.existing ? '' : (vals.folderId === null ? '' : String(vals.folderId)));
        if (vals.prompt) form.append('prompt', vals.prompt);
        form.append('graph_type', graphType);
        form.append('type_source', ctx.typeSource || 'auto');
        if (ctx.classification) form.append('classification', JSON.stringify(ctx.classification));
        form.append('learner_profile', JSON.stringify(learner));
        if (limits) form.append('limits', JSON.stringify(limits));
        if (reasoning) form.append('reasoning', reasoning);
        payload = await api('/api/imports', { method: 'POST', body: form });
      } else {
        const body = {
          title: vals.title, text: vals.text, prompt: vals.prompt,
          map_id: vals.existing ? vals.mapId : null,
          new_map_title: vals.existing ? null : vals.newMapTitle,
          folder_id: vals.existing ? null : vals.folderId,
          graph_type: graphType,
          type_source: ctx.typeSource || 'auto',
          classification: ctx.classification || null,
          learner_profile: learner,
        };
        if (limits) body.limits = limits;
        if (reasoning) body.reasoning = reasoning;
        payload = await api('/api/imports/text', { method: 'POST', body });
      }
      closeImportModal();
      toast('已开始生成，可以关闭进度窗口让它在后台继续');
      await loadTree();
      openProgressModal(payload.import_id);
    } catch (err) {
      showImportError(err.message);
    } finally {
      ctx.busy = false;
      btn.disabled = false;
      btn.textContent = ctx.classified ? '按以上设置开始生成' : '识别类型';
    }
  }

  async function importSample() {
    setBusy(true, '正在载入示例并开始整理…');
    try {
      const body = state.currentMapId ? { map_id: state.currentMapId } : {};
      const payload = await api('/api/imports/sample', { method: 'POST', body });
      if (payload.already_exists) {
        await loadTree();
        setBusy(false);
        toast('示例文档已经存在于脑图中，已为你打开');
        if (payload.map_id) await openMap(payload.map_id);
        return;
      }
      setBusy(false);
      await loadTree();
      openProgressModal(payload.import_id);
    } catch (err) {
      toast(err.message, 'error');
      setBusy(false);
    }
  }

  function stopProgressPoll() {
    if (state.progress.timer) { clearInterval(state.progress.timer); state.progress.timer = null; }
  }

  function openProgressModal(importId) {
    stopProgressPoll();
    state.progress.id = importId;
    state.progress.bundle = null;
    state.progress.confirm = null;
    $('#progress-modal').classList.remove('hidden');
    renderProgress();
    const tick = async () => {
      let bundle;
      try {
        bundle = await api(`/api/imports/${importId}`);
      } catch (err) {
        if (state.progress.id === importId) {
          const el = $('#progress-error');
          if (el) { el.textContent = err.message; el.classList.remove('hidden'); }
        }
        return;
      }
      if (state.progress.id !== importId) return;
      const prevStatus = state.progress.bundle && state.progress.bundle.status;
      state.progress.bundle = bundle;
      if (!(bundle.status === 'awaiting_type' && prevStatus === 'awaiting_type')) renderProgress();
      if (bundle.status === 'failed') {
        stopProgressPoll();
        loadTree().catch(() => {});
        loadDocs().catch(() => {});
        if (state.overviewOpen) { api(`/api/maps/${state.currentMapId}`).then((info) => { state.mapInfo = info; renderOverview(); }).catch(() => {}); }
      } else if (bundle.status === 'awaiting_review' || bundle.status === 'committed') {
        stopProgressPoll();
        onProgressDone(bundle);
      } else if (bundle.status === 'paused_limit' || bundle.status === 'awaiting_type') {
        stopProgressPoll();
        loadTree().catch(() => {});
        loadDocs().catch(() => {});
        if (state.overviewOpen) { api(`/api/maps/${state.currentMapId}`).then((info) => { state.mapInfo = info; renderOverview(); }).catch(() => {}); }
      } else {
        loadTree().catch(() => {});
      }
    };
    state.progress.timer = setInterval(tick, 700);
    tick();
  }

  async function onProgressDone(bundle) {
    const modalOpen = !$('#progress-modal').classList.contains('hidden');
    if (bundle.status === 'awaiting_review') {
      if (modalOpen && state.progress.id === bundle.id) {
        $('#progress-modal').classList.add('hidden');
        state.progress.id = null;
        state.progress.bundle = null;
        try { await Promise.all([loadTree(), loadDocs()]); } catch { /* 忽略 */ }
        if (state.overviewOpen) {
          try { state.mapInfo = await api(`/api/maps/${state.currentMapId}`); renderOverview(); } catch { /* 忽略 */ }
        }
        openReviewFromBundle(bundle);
        toast(bundle.kind === 'regenerate'
          ? `「${bundle.map_title}」重新生成完成（${bundle.chunk_done}/${bundle.chunk_total} 段），请审阅`
          : `「${bundle.title}」抽取完成（${bundle.chunk_done}/${bundle.chunk_total} 段），请审阅`);
      } else {
        try { await Promise.all([loadTree(), loadDocs()]); } catch { /* 忽略 */ }
        if (state.overviewOpen) {
          try { state.mapInfo = await api(`/api/maps/${state.currentMapId}`); renderOverview(); } catch { /* 忽略 */ }
        }
        toast(bundle.kind === 'regenerate'
          ? `「${bundle.map_title}」重新生成完成，可在简介页导入记录里审阅`
          : `「${bundle.title}」抽取完成，可在文档库或简介页审阅`);
      }
    } else if (bundle.status === 'committed') {
      try { await Promise.all([loadTree(), loadDocs()]); } catch { /* 忽略 */ }
      if (state.currentMapId === bundle.map_id) refreshAfterChange().catch(() => {});
    }
  }

  function hideProgressModal() {
    $('#progress-modal').classList.add('hidden');
    // 不停止轮询：让任务在后台继续，完成后会刷新列表 / 在弹窗仍可见时自动进审阅
  }

  function stageText(bundle) {
    if (bundle.status === 'queued') return '已排队，等待开始…';
    if (bundle.status === 'running') {
      if (bundle.stage === 'merging') return '正在合并各段结果、折叠重复写法…';
      return '正在逐段抽取概念与关系…';
    }
    if (bundle.status === 'awaiting_type') return '已识别资料类型，等待你确认后开始生成';
    if (bundle.status === 'paused_limit') return '已达到生成上限，已暂停，等待你决定追加额度或提前结束';
    if (bundle.status === 'awaiting_review') return '抽取完成，等待你审阅';
    if (bundle.status === 'committed') return '已入库到脑图';
    if (bundle.status === 'failed') return bundle.stage === 'interrupted' ? '处理被中断' : '处理中断了';
    return String(bundle.status || '');
  }

  function renderProgress() {
    const id = state.progress.id;
    const b = state.progress.bundle;
    if (!id) return;
    const allBtns = ['#progress-resume', '#progress-retry', '#progress-discard', '#progress-review', '#progress-add-cost', '#progress-add-nodes', '#progress-stop', '#progress-confirm-type'];
    if (!b) {
      $('#progress-title').textContent = '正在整理脑图';
      $('#progress-doc-title').textContent = '正在读取导入状态…';
      $('#progress-doc-meta').textContent = '';
      $('#progress-stage').textContent = '加载中…';
      $('#progress-count').textContent = '';
      $('#progress-bar').style.width = '0%';
      $('#progress-error').classList.add('hidden');
      $('#progress-note').textContent = '';
      allBtns.forEach((s) => $(s).classList.add('hidden'));
      $('#progress-pause').classList.add('hidden');
      $('#progress-pause').innerHTML = '';
      $('#progress-hide').classList.remove('hidden');
      return;
    }
    const status = b.status;
    $('#progress-title').textContent = status === 'failed' ? '整理中断了'
      : status === 'awaiting_review' ? '整理完成'
        : status === 'paused_limit' ? '已暂停：达到生成上限'
          : status === 'awaiting_type' ? '请确认资料类型' : '正在整理脑图';
    $('#progress-doc-title').textContent = b.title || '未命名资料';
    $('#progress-doc-meta').textContent = `目标脑图：${b.map_title || '—'} · 图类型：${graphTypeLabel(b.graph_type)} · 约 ${b.text_length || 0} 字`;
    $('#progress-stage').textContent = stageText(b);
    const total = Math.max(0, Number(b.chunk_total) || 0);
    const done = Math.max(0, Math.min(total || Number(b.chunk_done) || 0, Number(b.chunk_done) || 0));
    const pct = (status === 'awaiting_review' || status === 'committed')
      ? 100
      : total ? Math.round((done / total) * 100) : (status === 'queued' ? 0 : 4);
    $('#progress-bar').style.width = `${pct}%`;
    $('#progress-count').textContent = total ? `第 ${done} / ${total} 段` : '';
    const errEl = $('#progress-error');
    if (status === 'failed') {
      const meta = b.meta || {};
      const failedAt = (meta.failed_chunk !== undefined && meta.failed_chunk !== null) ? `（出错片段：第 ${Number(meta.failed_chunk) + 1} 段）` : '';
      errEl.textContent = `${b.error || '处理失败'}${failedAt}`;
      errEl.classList.remove('hidden');
    } else {
      errEl.classList.add('hidden');
      errEl.textContent = '';
    }
    const pauseEl = $('#progress-pause');
    if (status === 'paused_limit') {
      const p = b.pause || (b.meta && b.meta.pause) || {};
      const reason = p.reason === 'nodes' ? '节点数达到上限' : '费用达到上限';
      pauseEl.innerHTML = `
        <b>已达到生成上限，任务已暂停（不会静默截断）</b>
        <div>原因：${esc(p.message || reason)}（${esc(reason)}）</div>
        <div>费用：已用 ¥${esc(Number(p.spent || 0).toFixed(4))}${p.max_cost !== undefined && p.max_cost !== null ? ` / 上限 ¥${esc(p.max_cost)}` : ''}${p.cap !== undefined && p.cap !== null ? ` · 追加后本次上限 ¥${esc(p.cap)}` : ''}</div>
        <div>节点：已生成 ${esc(p.nodes ?? '—')}${p.max_nodes !== undefined && p.max_nodes !== null ? ` / 上限 ${esc(p.max_nodes)}` : ''}</div>
        <div>进度：已完成 ${esc(p.done ?? done)} / ${esc(p.total ?? total)} 段。可追加费用或节点额度继续，或提前结束并审阅已生成部分。</div>`;
      pauseEl.classList.remove('hidden');
    } else if (status === 'awaiting_type') {
      const cls = b.classification || {};
      const types = (state.meta && state.meta.graph_types) || [
        { key: 'knowledge', label: '知识点' }, { key: 'course', label: '课程' }, { key: 'question', label: '问题' },
      ];
      const draft = state.progress.confirm || (state.progress.confirm = { graphType: b.graph_type || cls.graph_type || 'knowledge' });
      const prof = b.learner_profile || {};
      const lim = b.limits || {};
      const gt = draft.graphType;
      pauseEl.innerHTML = `
        <b>请先确认资料类型（未确认不会启动抽取）</b>
        <div class="ov-type-row" style="margin-top:4px"><span class="ov-k">自动识别</span><span class="ov-v">${esc(graphTypeLabel(cls.graph_type || b.graph_type))}${typeof cls.confidence === 'number' ? `（置信度 ${Math.round(cls.confidence * 100)}%）` : ''}；可手动改类型</span></div>
        <div class="evidence-list">${classificationHtml(cls)}</div>
        <div id="ptype-options" class="classify-options">${types.map((t) => `
          <label class="classify-option ${gt === t.key ? 'on' : ''}">
            <span><input type="radio" name="ptype-type" value="${esc(t.key)}" ${gt === t.key ? 'checked' : ''}> <b>${esc(t.label)}${cls.graph_type === t.key ? '（自动识别建议）' : ''}</b></span>
            <em>${esc(GRAPH_TYPE_DESC[t.key] || '')}</em>
          </label>`).join('')}</div>
        <div style="margin-top:6px"><span class="field-label">学习者参数</span>${learnerFieldsHtml('ptype', prof)}</div>
        <div style="margin-top:6px"><span class="field-label">生成上限（可选）</span>${limitsFieldsHtml('ptype', lim)}</div>`;
      pauseEl.classList.remove('hidden');
      const syncKnownReq = () => {
        const req = pauseEl.querySelector('.learner-known-required');
        if (req) req.classList.toggle('hidden', draft.graphType !== 'question');
      };
      syncKnownReq();
      pauseEl.querySelectorAll('input[name="ptype-type"]').forEach((input) => {
        input.addEventListener('change', () => {
          if (!input.checked) return;
          draft.graphType = input.value;
          pauseEl.querySelectorAll('.classify-option').forEach((lab) => {
            const radio = lab.querySelector('input[name="ptype-type"]');
            lab.classList.toggle('on', !!radio && radio.checked);
          });
          syncKnownReq();
        });
      });
      bindEvidenceLinks(pauseEl);
    } else {
      pauseEl.classList.add('hidden');
      pauseEl.innerHTML = '';
      if (status !== 'queued' && status !== 'running') state.progress.confirm = null;
    }
    const running = status === 'queued' || status === 'running';
    $('#progress-note').textContent = running
      ? '可以点“收起”让它在后台继续；中途报错或服务中断时，已完成的片段会保留，可一键继续处理。'
      : status === 'failed'
        ? '已完成的片段已保存：“继续处理”只补做未完成的片段；“重新抽取”会清空检查点从头开始。'
        : status === 'awaiting_review' ? '审阅页可以取消勾选不想保留的概念 / 关系，或整份放弃。'
          : status === 'paused_limit' ? '追加额度后会从中断处继续；提前结束会用已完成片段合并进入审阅，并标出未完成的片段。'
            : status === 'awaiting_type' ? '确认类型与参数后才会开始抽取；也可以放弃本次导入。' : '';
    $('#progress-resume').classList.toggle('hidden', status !== 'failed');
    $('#progress-retry').classList.toggle('hidden', status !== 'failed');
    $('#progress-discard').classList.toggle('hidden', !['failed', 'awaiting_review', 'paused_limit', 'awaiting_type'].includes(status));
    $('#progress-review').classList.toggle('hidden', status !== 'awaiting_review');
    $('#progress-add-cost').classList.toggle('hidden', status !== 'paused_limit');
    $('#progress-add-nodes').classList.toggle('hidden', status !== 'paused_limit');
    $('#progress-stop').classList.toggle('hidden', status !== 'paused_limit');
    $('#progress-confirm-type').classList.toggle('hidden', status !== 'awaiting_type');
    $('#progress-hide').classList.remove('hidden');
    $('#progress-resume').textContent = total && done >= total ? '继续处理（重新合并结果）' : (done > 0 ? `继续处理（从第 ${done + 1} 段起）` : '继续处理');
  }

  async function postResumeLimit(id, body, okMsg) {
    try {
      const res = await api(`/api/imports/${id}/resume-limit`, { method: 'POST', body });
      if (okMsg) toast(okMsg);
      if (res && res.status === 'awaiting_review') {
        $('#progress-modal').classList.add('hidden');
        state.progress.id = null;
        state.progress.bundle = null;
        await Promise.allSettled([loadTree(), loadDocs()]);
        openReviewFromBundle(res);
        return;
      }
      $('#progress-modal').classList.remove('hidden');
      openProgressModal(id);
    } catch (err) { toast(err.message, 'error'); }
  }

  function promptAddLimit(kind) {
    const id = state.progress.id;
    if (!id) return;
    const p = (state.progress.bundle && state.progress.bundle.pause) || {};
    const isCost = kind === 'cost';
    openDialog({
      title: isCost ? '追加费用额度' : '追加节点额度',
      html: `<p>${isCost
        ? `当前已用约 ¥${Number(p.spent || 0).toFixed(4)}${p.max_cost !== undefined && p.max_cost !== null ? `（上限 ¥${p.max_cost}）` : ''}。追加后会从中断处继续抽取。`
        : `当前已生成 ${p.nodes ?? '—'} 个节点${p.max_nodes !== undefined && p.max_nodes !== null ? `（上限 ${p.max_nodes}）` : ''}。追加后会从中断处继续抽取。`}</p>`,
      fields: [{ key: 'extra', label: isCost ? '追加金额（元）' : '追加节点数', value: isCost ? '0.2' : '10' }],
      confirmText: '追加并继续',
      onConfirm: async (v, h) => {
        const num = Number(v.extra);
        if (!Number.isFinite(num) || num <= 0) { h.error('请输入大于 0 的数值'); return; }
        h.close();
        if (isCost) await postResumeLimit(id, { extra_cost: num }, `已追加费用额度 ¥${num}，继续生成`);
        else await postResumeLimit(id, { extra_nodes: Math.round(num) }, `已追加 ${Math.round(num)} 个节点额度，继续生成`);
      },
    });
  }

  function requestStopLimit() {
    const id = state.progress.id;
    if (!id) return;
    openDialog({
      title: '提前结束并审阅已生成部分？',
      html: '<p>将停止继续调用模型，用已完成的片段合并进入审阅；结果会标记「因上限提前结束」，并列出未完成的片段。审阅确认后才会入库。</p>',
      confirmText: '停止并审阅',
      onConfirm: async (_v, h) => {
        h.close();
        await postResumeLimit(id, { stop: true }, '已停止生成，用已完成部分进入审阅');
      },
    });
  }

  async function confirmTypeFromProgress() {
    const id = state.progress.id;
    const b = state.progress.bundle;
    if (!id || !b || b.status !== 'awaiting_type') return;
    const draft = state.progress.confirm || {};
    const graphType = draft.graphType || b.graph_type || 'knowledge';
    const learner = readLearnerForm('ptype');
    if (graphType === 'question' && !learner.known) {
      toast('问题类型需要填写「已有知识」：请写下学习者已经掌握的内容（可写“无”）', 'error');
      return;
    }
    const limits = readLimitsForm('ptype', graphType);
    const body = { graph_type: graphType, learner_profile: learner };
    if (limits) body.limits = limits;
    if (b.prompt) body.prompt = b.prompt;
    if (state.importReasoning && state.importReasoning !== 'off') body.reasoning = state.importReasoning;
    const btn = $('#progress-confirm-type');
    btn.disabled = true;
    try {
      await api(`/api/imports/${id}/confirm-type`, { method: 'POST', body });
      toast('已确认类型，开始生成');
      openProgressModal(id);
    } catch (err) {
      toast(err.message, 'error');
    } finally {
      btn.disabled = false;
    }
  }

  async function resumeImport(id) {
    try {
      await api(`/api/imports/${id}/resume`, { method: 'POST' });
      toast('已从断点继续处理，只补做未完成的片段');
      $('#progress-modal').classList.remove('hidden');
      openProgressModal(id);
    } catch (err) { toast(err.message, 'error'); }
  }

  async function retryImport(id) {
    try {
      await api(`/api/imports/${id}/retry`, { method: 'POST' });
      toast('已清空检查点，从头重新抽取');
      $('#progress-modal').classList.remove('hidden');
      openProgressModal(id);
    } catch (err) { toast(err.message, 'error'); }
  }

  function requestDiscardImport(id, { onDone = null } = {}) {
    openDialog({
      title: '放弃本次导入？',
      html: '<p>将删除这次导入任务及其审阅提案；如果这份资料还没有入库到任何脑图，资料本身也会从文档库移除。</p>',
      danger: true,
      confirmText: '确认放弃',
      onConfirm: async (_v, h) => {
        let res;
        try {
          res = await api(`/api/imports/${id}`, { method: 'DELETE' });
        } catch (err) {
          h.error(err.message);
          return;
        }
        h.close();
        stopProgressPoll();
        if (state.progress.id === id) { state.progress.id = null; state.progress.bundle = null; }
        $('#progress-modal').classList.add('hidden');
        toast(`已放弃本次导入${res.document_deleted ? '，未入库的资料也已移除' : ''}`);
        await Promise.allSettled([loadTree(), loadDocs()]);
        if (state.overviewOpen) { try { state.mapInfo = await api(`/api/maps/${state.currentMapId}`); renderOverview(); } catch { /* 忽略 */ } }
        if (onDone) await onDone();
        else if (state.currentMapId) refreshAfterChange().catch(() => {});
      },
    });
  }

  async function viewImport(importId, mode = null) {
    try {
      const bundle = await api(`/api/imports/${importId}`);
      if (bundle.status === 'awaiting_review' && mode !== 'progress') { openReviewFromBundle(bundle); return; }
      if (bundle.status === 'committed') { toast('这次导入已经入库'); return; }
      if (bundle.status === 'awaiting_review') { openProgressModal(importId); return; }
      $('#progress-modal').classList.remove('hidden');
      openProgressModal(importId);
    } catch (err) { toast(err.message, 'error'); }
  }

  /* ================================================================ 审阅页 */

  function openReviewFromBundle(bundle) {
    if (!bundle) return;
    if (bundle.status === 'failed') { openProgressModal(bundle.id); return; }
    if (bundle.status !== 'awaiting_review') {
      toast('这次导入当前不在待审阅状态', 'error');
      return;
    }
    clearSelection({ silent: true });
    state.overviewOpen = false;
    state.review = {
      importId: bundle.id, mapId: bundle.map_id, mapTitle: bundle.map_title,
      kind: bundle.kind || 'import', documentIds: bundle.document_ids || [],
      docId: bundle.document_id, title: bundle.title || '未命名资料', filename: bundle.filename || '',
      error: bundle.error || '', status: bundle.status, stage: bundle.stage,
      chunkDone: bundle.chunk_done, chunkTotal: bundle.chunk_total,
      warnings: bundle.warnings || [],
      groups: bundle.groups || [],
      entry: bundle.entry || '',
      graphType: bundle.graph_type || 'knowledge',
      typeSource: bundle.type_source || 'default',
      typeEvidence: bundle.type_evidence || {},
      classification: bundle.classification || null,
      learnerProfile: bundle.learner_profile || {},
      limits: bundle.limits || {},
      incomplete: !!bundle.incomplete,
      incompleteFragments: bundle.incomplete_fragments || [],
      pause: bundle.pause || null,
      solver: bundle.solver || null,
      concepts: (bundle.concepts || []).map((c) => ({ ...c, _on: true })),
      relations: (bundle.relations || []).map((r) => ({ ...r, _on: true, _auto: false })),
      suggestions: (bundle.review_suggestions || []).map((sg) => ({ ...sg, names: Array.isArray(sg.names) ? sg.names.slice() : [] })),
    };
    renderReview();
    updateGraphChrome();
  }

  async function openReview(importId) {
    setBusy(true, '正在读取抽取结果…');
    try {
      const bundle = await api(`/api/imports/${importId}`);
      if (bundle.status === 'awaiting_review') {
        openReviewFromBundle(bundle);
      } else if (bundle.status === 'failed' || bundle.status === 'queued' || bundle.status === 'running') {
        openProgressModal(importId);
      } else {
        toast('这次导入已经入库');
      }
    } catch (err) {
      toast(err.message, 'error');
    } finally {
      setBusy(false);
    }
  }

  function selectedReview() {
    const review = state.review;
    const concepts = review.concepts.filter((c) => c._on);
    const names = new Set(concepts.map((c) => normKey(c.name)));
    const relations = review.relations.filter((r) => r._on && names.has(normKey(r.source)) && names.has(normKey(r.target)));
    return { concepts, relations };
  }

  function renderReview() {
    const review = state.review;
    if (!review) return;
    const failed = !!review.error || review.status === 'failed';
    const isRegen = review.kind === 'regenerate';
    const gtype = review.graphType || 'knowledge';
    $('#review-view').classList.remove('hidden');
    $('#review-kicker').textContent = failed
      ? (isRegen ? '重新生成失败' : '抽取失败')
      : (isRegen ? '审阅重新生成结果' : '审阅抽取结果');
    $('#review-title').textContent = isRegen ? `重新生成「${review.mapTitle || ''}」` : (review.title || '未命名资料');
    const sourceText = isRegen ? `${(review.documentIds || []).length} 份来源资料` : (review.filename || '粘贴的文本');
    const groupCount = (review.groups || []).length;
    const planText = groupCount
      ? ` · 规划为 ${groupCount} 个主题分组${review.entry ? `（入口：${review.entry}）` : ''}`
      : '';
    const typeText = `图类型：${graphTypeLabel(gtype)}（${typeSourceLabel(review.typeSource, review.classification || review.typeEvidence)}）`;
    $('#review-meta').textContent = failed
      ? (isRegen ? '这张脑图没有成功重新生成，原因见下方' : '这份资料没有成功抽取，原因见下方')
      : `${typeText} · 目标脑图：${review.mapTitle || '—'} · 来源：${sourceText} · 已完成 ${review.chunkDone}/${review.chunkTotal} 段 · 共抽取 ${review.concepts.length} 个概念、${review.relations.length} 条关系${planText} · 取消勾选不想保留的部分；「相关」关系不画线，会记入概念详情的相关概念`;
    // 类型 / 识别依据 / 学习者参数 / 结构摘要 / 提前结束 / 附带解题
    const infoEl = $('#review-type-info');
    if (infoEl) {
      if (failed) {
        infoEl.innerHTML = '';
        infoEl.classList.add('hidden');
      } else {
        const rows = [];
        rows.push(`<div class="ov-type-row"><span class="ov-k">图类型</span><span class="ov-v"><b>${esc(graphTypeLabel(gtype))}</b> <span class="muted">· ${esc(typeSourceLabel(review.typeSource, review.classification || review.typeEvidence))}</span></span></div>`);
        const tev = (review.typeEvidence && Object.keys(review.typeEvidence).length) ? review.typeEvidence : (review.classification || {});
        const clsHtml = classificationHtml(tev);
        if (clsHtml) rows.push(`<div class="ov-type-row"><span class="ov-k">识别依据</span><span class="ov-v">${clsHtml}</span></div>`);
        rows.push(`<div class="ov-type-row"><span class="ov-k">学习者参数</span><span class="ov-v">${esc(learnerSummary(review.learnerProfile))}</span></div>`);
        if (gtype === 'course') {
          const trunk = review.concepts.filter((c) => c.role === 'trunk').length;
          const branch = review.concepts.filter((c) => c.role === 'branch').length;
          rows.push(`<div class="ov-type-row"><span class="ov-k">结构摘要</span><span class="ov-v">主干 ${trunk} 个 · 侧枝 ${branch} 个</span></div>`);
        } else if (gtype === 'question') {
          const cnt = (k) => review.concepts.filter((c) => (c.node_kind || 'concept') === k).length;
          const boundary = review.concepts.filter((c) => c.mastery === 'known').length;
          const stemBits = cnt('stem_group') ? `题干组 ${cnt('stem_group')} · ` : '';
          const condBits = cnt('condition') ? ` · 条件 ${cnt('condition')}` : '';
          rows.push(`<div class="ov-type-row"><span class="ov-k">结构摘要</span><span class="ov-v">${stemBits}题目 ${cnt('question')} · 答案 ${cnt('answer')} · 步骤 ${cnt('step')}${condBits} · 知识 ${cnt('concept')} · 已掌握边界 ${boundary}</span></div>`);
        }
        if (review.incomplete) {
          const frags = review.incompleteFragments || [];
          const fragText = frags.length
            ? frags.map((f) => (typeof f === 'string' ? f : `第 ${f.index_1based || ((f.index ?? 0) + 1)} 段${f.title ? `（${f.title}）` : ''}`)).join('、')
            : '—';
          rows.push(`<div class="ov-type-row"><span class="ov-k">提前结束</span><span class="ov-v" style="color:#a14b3a">因达到上限提前结束，仅用已完成片段合并；未完成片段（${frags.length}）：${esc(fragText)}</span></div>`);
        }
        infoEl.innerHTML = rows.join('');
        infoEl.classList.remove('hidden');
        bindEvidenceLinks(infoEl);
      }
    }
    const suggestionNotes = new Set((review.suggestions || []).map((sg) => String(sg.note || '').replace(/。$/, '')));
    const warnings = (review.warnings || []).filter((w) => !suggestionNotes.has(String(w || '').replace(/。$/, '')));
    $('#review-warnings').classList.toggle('hidden', failed || warnings.length === 0);
    $('#review-warnings').innerHTML = warnings.map((w) => `<div>· ${esc(w)}</div>`).join('');
    renderReviewSuggestions(failed);
    $('#review-error').classList.toggle('hidden', !failed);
    document.querySelector('.review-body').classList.toggle('hidden', failed);
    if (failed) {
      $('#review-error').innerHTML = `
        <div class="error-title">没能完成${isRegen ? '重新生成' : '抽取'}</div>
        <p>${esc(review.error || '未知错误')}</p>
        <p class="muted">进度：已完成 ${review.chunkDone || 0} / ${review.chunkTotal || 0} 段。${isRegen ? '旧脑图没有被改动，来源资料完好' : '资料已保留在文档库中'}：可以点“继续处理”从断点接着抽取，或点“重新抽取”从头开始；也可以放弃本次${isRegen ? '重新生成' : '导入'}。</p>`;
    } else {
      renderReviewLists();
    }
    $('#review-resume').classList.toggle('hidden', !failed);
    $('#review-retry').classList.toggle('hidden', !failed);
    $('#review-confirm').classList.toggle('hidden', failed);
    $('#review-confirm').textContent = isRegen ? '确认替换当前脑图' : '确认入库';
    $('#review-discard').textContent = isRegen ? '放弃本次重新生成' : '放弃本次导入';
    $('#review-selection').textContent = failed ? `已完成 ${review.chunkDone || 0} / ${review.chunkTotal || 0} 段` : selectionSummary();
    updateGraphChrome();
  }

  // v0.8：审阅页「整合建议移除」勾选卡片（勾选 = 从本次入库中取消保留该概念，与下方概念列表双向同步）
  function reviewSuggestionConceptIndex(review, name) {
    const key = normKey(name);
    return review.concepts.findIndex((c) => normKey(c.name) === key);
  }

  function reviewSuggestionsHtml(review) {
    return (review.suggestions || []).map((sg, si) => {
      const names = Array.isArray(sg.names) ? sg.names : [];
      const items = names.map((name) => {
        const idx = reviewSuggestionConceptIndex(review, name);
        const c = idx >= 0 ? review.concepts[idx] : null;
        const checked = !!(c && !c._on);
        return `<label class="review-sug-item${c ? '' : ' gone'}${checked ? ' checked' : ''}">
          <input type="checkbox" data-sug-index="${si}" data-concept-index="${idx}" ${checked ? 'checked' : ''} ${c ? '' : 'disabled'}>
          <span>${esc(name)}</span>${c ? '' : '<span class="muted">（已不在本次提案中）</span>'}
        </label>`;
      }).join('');
      const present = names.filter((n) => reviewSuggestionConceptIndex(review, n) >= 0).length;
      const removed = names.filter((n) => {
        const idx = reviewSuggestionConceptIndex(review, n);
        return idx >= 0 && !review.concepts[idx]._on;
      }).length;
      return `<div class="review-sug" data-sug="${si}">
        <div class="review-sug-head">
          <span class="review-sug-title">💡 ${esc(sg.title || '整合建议')}</span>
          <span class="review-sug-hint">勾选即从本次入库中移除（等同于在下方取消勾选该概念）</span>
          <span class="review-sug-actions">
            <button class="link-btn" type="button" data-sug-all="${si}" ${present ? '' : 'disabled'}>全部移除</button>
            <button class="link-btn" type="button" data-sug-none="${si}" ${removed ? '' : 'disabled'}>全部保留</button>
          </span>
        </div>
        <div class="review-sug-items">${items}</div>
        <div class="review-sug-status">已按建议移除 ${removed} / ${names.length} 项</div>
      </div>`;
    }).join('');
  }

  function renderReviewSuggestions(failed) {
    const review = state.review;
    const el = $('#review-suggestions');
    if (!el || !review) return;
    const list = review.suggestions || [];
    const show = !failed && list.length > 0;
    el.classList.toggle('hidden', !show);
    el.innerHTML = show ? reviewSuggestionsHtml(review) : '';
  }

  // 设置审阅概念是否保留，并同步关系（与手动勾选概念共用一套联动规则）
  function setReviewConceptOn(index, on) {
    const review = state.review;
    const concept = review && review.concepts[index];
    if (!concept) return;
    concept._on = !!on;
    const key = normKey(concept.name);
    const touches = (r) => normKey(r.source) === key || normKey(r.target) === key;
    if (!on) {
      // 取消概念：连带取消它名下还勾着的关系，并记下是被自动取消的（勾回概念时恢复）
      review.relations.forEach((r) => {
        if (touches(r) && r._on) { r._on = false; r._auto = true; }
      });
    } else {
      // 勾回概念：自动恢复「之前被这个概念连带取消」且两端都已重新勾上的关系；用户手动取消过的不动
      const onNames = new Set(review.concepts.filter((c) => c._on).map((c) => normKey(c.name)));
      review.relations.forEach((r) => {
        if (touches(r) && r._auto && !r._on
          && onNames.has(normKey(r.source)) && onNames.has(normKey(r.target))) {
          r._on = true;
          r._auto = false;
        }
      });
    }
  }

  function selectionSummary() {
    const { concepts, relations } = selectedReview();
    const hidden = relations.filter((r) => relMeta(r.type).on_graph === false).length;
    const suffix = hidden ? `（其中 ${hidden} 条「相关」不画线，记入概念详情）` : '';
    const review = state.review;
    let kindSuffix = '';
    if (review && review.graphType === 'question') {
      const cnt = (k) => concepts.filter((c) => (c.node_kind || 'concept') === k).length;
      const stemBits = cnt('stem_group') ? `题干组 ${cnt('stem_group')} · ` : '';
      const condBits = cnt('condition') ? ` · 条件 ${cnt('condition')}` : '';
      kindSuffix = `（${stemBits}题目 ${cnt('question')} · 答案 ${cnt('answer')} · 步骤 ${cnt('step')}${condBits} · 知识 ${cnt('concept')}）`;
    } else if (review && review.graphType === 'course') {
      const trunk = concepts.filter((c) => c.role === 'trunk').length;
      kindSuffix = `（主干 ${trunk} · 侧枝 ${concepts.length - trunk}）`;
    }
    if (review && review.kind === 'regenerate') {
      return `将用 ${concepts.length} 个概念、${relations.length} 条关系替换当前脑图${kindSuffix}${suffix}`;
    }
    return `将入库 ${concepts.length} 个概念、${relations.length} 条关系${kindSuffix}${suffix}`;
  }

  function renderReviewLists() {
    const review = state.review;
    const gtype = review.graphType || 'knowledge';
    const conceptsEl = $('#review-concepts');
    const relationsEl = $('#review-relations');
    const scrollC = conceptsEl.scrollTop;
    const scrollR = relationsEl.scrollTop;
    const onNames = new Set(review.concepts.filter((c) => c._on).map((c) => normKey(c.name)));
    conceptsEl.innerHTML = review.concepts.length ? review.concepts.map((c, i) => {
      const kind = c.node_kind || 'concept';
      const kindBadge = gtype === 'knowledge' ? '' : `<span class="kind-badge ${esc(kind)}">${esc(nodeKindLabel(kind))}</span>`;
      const roleBadge = c.role === 'trunk' ? '<span class="kind-badge trunk">主干</span>'
        : c.role === 'branch' ? '<span class="kind-badge branch">侧枝</span>' : '';
      const masteryBadge = c.mastery === 'known' ? '<span class="kind-badge boundary">已掌握边界</span>' : '';
      const evHtml = evidenceItemsHtml(c.evidence || []);
      return `
      <li class="review-item ${c._on ? '' : 'off'}">
        <input type="checkbox" data-kind="concept" data-index="${i}" ${c._on ? 'checked' : ''} aria-label="保留概念 ${esc(c.name)}">
        <div class="review-item-main">
          <div class="review-item-title">${esc(c.name)}${kindBadge}${roleBadge}${masteryBadge}${c.group ? `<span class="review-group">${esc(c.group)}</span>` : ''}<span class="review-origin">${originTag(c.origin || 'ai')}</span></div>
          ${c.alias ? `<div class="review-item-context">别名：${esc(c.alias)}</div>` : ''}
          ${c.definition ? `<div class="review-item-desc">${esc(c.definition)}</div>` : ''}
          ${c.context ? `<div class="review-item-context">语境：${esc(c.context)}</div>` : ''}
          ${evHtml ? `<div class="review-item-evidence">${evHtml}</div>` : ''}
        </div>
      </li>`;
    }).join('') : '<li class="muted" style="padding:12px">没有抽取到概念</li>';
    relationsEl.innerHTML = review.relations.length ? review.relations.map((r, i) => {
      const endpointsOn = onNames.has(normKey(r.source)) && onNames.has(normKey(r.target));
      const checked = r._on && endpointsOn;
      const meta = relMeta(r.type);
      const evHtml = evidenceItemsHtml(r.evidence || []);
      return `
        <li class="review-item ${checked ? '' : 'off'} ${endpointsOn ? '' : 'disabled'}">
          <input type="checkbox" data-kind="relation" data-index="${i}" ${checked ? 'checked' : ''} ${endpointsOn ? '' : 'disabled'}
                 aria-label="保留关系 ${esc(r.source)} ${esc(r.target)}">
          <div class="review-item-main">
            <div class="rel-row">
              <span>${esc(r.source)}</span>
              <span class="type-chip" style="--chip:${esc(meta.color)}">${esc(meta.label)}</span>
              <span class="arrow">${meta.directed ? '→' : '↔'}</span>
              <span>${esc(r.target)}</span>
              ${meta.on_graph === false ? '<span class="review-note">不画线 · 记入概念详情</span>' : ''}
              <span class="review-origin">${originTag(r.origin || 'ai')}</span>
            </div>
            ${r.explanation ? `<div class="review-item-desc">${esc(r.explanation)}</div>` : ''}
            ${evHtml ? `<div class="review-item-evidence">${evHtml}</div>` : ''}
          </div>
        </li>`;
    }).join('') : '<li class="muted" style="padding:12px">没有抽取到关系</li>';
    bindEvidenceLinks(conceptsEl);
    bindEvidenceLinks(relationsEl);
    const { concepts, relations } = selectedReview();
    $('#review-concept-count').textContent = `已选 ${concepts.length} / ${review.concepts.length}`;
    $('#review-relation-count').textContent = `已选 ${relations.length} / ${review.relations.length}`;
    $('#review-confirm').disabled = concepts.length === 0;
    $('#review-selection').textContent = selectionSummary();
    if ((review.suggestions || []).length) {
      const sugEl = $('#review-suggestions');
      if (sugEl && !sugEl.classList.contains('hidden')) sugEl.innerHTML = reviewSuggestionsHtml(review);
    }
    conceptsEl.scrollTop = scrollC;
    relationsEl.scrollTop = scrollR;
  }

  function onReviewChange(evt) {
    const input = evt.target.closest('input[type="checkbox"]');
    if (!input || !state.review) return;
    const review = state.review;
    if (input.dataset.sugIndex !== undefined) {
      // 审阅页「整合建议移除」卡片里的勾选：勾选 = 移除（取消保留），取消勾选 = 恢复保留
      if (input.disabled) return;
      setReviewConceptOn(Number(input.dataset.conceptIndex), !input.checked);
      renderReviewLists();
      return;
    }
    const index = Number(input.dataset.index);
    if (input.dataset.kind === 'concept') {
      setReviewConceptOn(index, input.checked);
    } else {
      review.relations[index]._on = input.checked;
      review.relations[index]._auto = false;   // 手动勾选 / 取消后不再自动恢复
    }
    renderReviewLists();
  }

  function onReviewSuggestionClick(evt) {
    const review = state.review;
    if (!review) return;
    const allBtn = evt.target.closest('[data-sug-all]');
    const noneBtn = evt.target.closest('[data-sug-none]');
    if (!allBtn && !noneBtn) return;
    const si = Number((allBtn || noneBtn).dataset.sugAll ?? (allBtn || noneBtn).dataset.sugNone);
    const sg = (review.suggestions || [])[si];
    if (!sg) return;
    const wantOn = !!noneBtn;
    (sg.names || []).forEach((name) => {
      const idx = reviewSuggestionConceptIndex(review, name);
      if (idx >= 0) setReviewConceptOn(idx, wantOn);
    });
    renderReviewLists();
  }

  async function confirmReview() {
    const review = state.review;
    if (!review) return;
    const { concepts, relations } = selectedReview();
    if (!concepts.length) { toast('至少保留一个概念', 'error'); return; }
    const btn = $('#review-confirm');
    btn.disabled = true;
    const isRegen = review.kind === 'regenerate';
    setBusy(true, isRegen ? `正在替换「${review.mapTitle}」…` : `正在写入「${review.mapTitle}」…`);
    try {
      const res = await api(`/api/imports/${review.importId}/confirm`, {
        method: 'POST',
        body: {
          concepts: concepts.map(({ name, definition, context, full_text, group, node_kind, role, mastery, alias, origin, evidence }) => ({
            name, definition, context, full_text: full_text || '', group: group || '',
            node_kind: node_kind || null, role: role || null, mastery: mastery || null,
            alias: alias || null, origin: origin || null, evidence: evidence || null,
          })),
          relations: relations.map(({ source, target, type, explanation, origin, evidence }) => ({
            source, target, type, explanation, origin: origin || null, evidence: evidence || null,
          })),
        },
      });
      const s = res.stats || {};
      let msg;
      if (isRegen) {
        msg = `已用新结果替换「${review.mapTitle}」：${s.concepts_added || 0} 个概念、${s.relations_added || 0} 条关系`;
        if (s.groups_created) msg += `、${s.groups_created} 个主题分组`;
        if (s.variants_folded) msg += `（折叠写法差异 ${s.variants_folded} 个）`;
        if (s.relations_skipped) msg += `，跳过 ${s.relations_skipped} 条重复或无效关系`;
        msg += '；旧图已归档，Ctrl+Z 可撤销恢复';
      } else {
        msg = `已入库到「${review.mapTitle}」：新增 ${s.concepts_added || 0} 个概念、${s.relations_added || 0} 条关系`;
        if (s.groups_created) msg += `、${s.groups_created} 个主题分组`;
        if (s.concepts_reused) msg += `，复用 ${s.concepts_reused} 个已有概念`;
        if (s.variants_folded) msg += `（折叠写法差异 ${s.variants_folded} 个）`;
        if (s.relations_skipped) msg += `，跳过 ${s.relations_skipped} 条重复或无效关系`;
        if (s.evidence_verified) msg += `（原文证据 ${s.evidence_verified} 条）`;
      }
      const targetMap = review.mapId;
      closeReview();
      await Promise.allSettled([loadTree(), loadDocs()]);
      if (state.currentMapId === targetMap) await refreshAfterChange({ layout: true });
      else await openMap(targetMap, { layout: true });
      toast(msg);
    } catch (err) {
      toast(err.message, 'error');
    } finally {
      setBusy(false);
      btn.disabled = false;
    }
  }

  async function discardReview() {
    const review = state.review;
    if (!review) return;
    requestDiscardImport(review.importId, {
      onDone: async () => {
        closeReview();
        if (state.currentMapId === review.mapId) await refreshAfterChange();
      },
    });
  }

  function closeReview() {
    state.review = null;
    $('#review-view').classList.add('hidden');
    updateGraphChrome();
  }

  async function retryFromReview() {
    const review = state.review;
    if (!review) return;
    const id = review.importId;
    closeReview();
    await retryImport(id);
  }

  async function resumeFromReview() {
    const review = state.review;
    if (!review) return;
    const id = review.importId;
    closeReview();
    await resumeImport(id);
  }

  /* ================================================================ 合并脑图 */

  async function openMergeModal() {
    if (!state.currentMapId) { toast('先打开一张脑图', 'error'); return; }
    try { await loadTree(); } catch { /* 忽略 */ }
    const others = (state.tree.maps || []).filter((m) => m.id !== state.currentMapId);
    const target = (state.tree.maps || []).find((m) => m.id === state.currentMapId);
    state.merge = { preview: null, selected: new Set(), applying: false };
    $('#merge-target-line').textContent = `目标脑图：「${target ? target.title : ''}」——其他脑图合并进来后，来源脑图本身与资料都不会被删除，合并结果可用 Ctrl+Z 撤销。`;
    $('#merge-sources').innerHTML = others.length ? others.map((m) => `
      <li><label class="merge-source">
        <input type="checkbox" data-merge-source="${m.id}">
        <span>${esc(m.title)}</span>
        <span class="merge-source-meta">${m.node_count} 概念 · ${m.edge_count} 关系 · ${m.doc_count} 资料${m.folder_id ? ' · 在文件夹中' : ''}</span>
      </label></li>`).join('') : '<li class="ov-empty">还没有其他脑图可以合并。</li>';
    $('#merge-result').classList.add('hidden');
    $('#merge-result').innerHTML = '';
    $('#merge-preview-btn').disabled = !others.length;
    $('#merge-preview-btn').textContent = '生成合并预览';
    $('#merge-apply-btn').disabled = true;
    $('#merge-apply-btn').textContent = '应用合并';
    $('#merge-use-ai').checked = true;
    $('#merge-modal').classList.remove('hidden');
  }

  function closeMergeModal() {
    $('#merge-modal').classList.add('hidden');
  }

  async function runMergePreview() {
    const ids = [...document.querySelectorAll('[data-merge-source]:checked')].map((el) => Number(el.dataset.mergeSource));
    if (!ids.length) { toast('请先勾选至少一张要合并进来的脑图', 'error'); return; }
    const btn = $('#merge-preview-btn');
    btn.disabled = true;
    btn.textContent = '正在生成预览…';
    try {
      const preview = await api(`/api/maps/${state.currentMapId}/merge-preview`, {
        method: 'POST',
        body: { source_ids: ids, use_ai: $('#merge-use-ai').checked },
      });
      state.merge = { preview, selected: new Set(), applying: false };
      renderMergePreview();
      toast('合并预览已生成：请勾选要当作同一概念折叠的候选（默认全部不合并）');
    } catch (err) {
      toast(err.message, 'error');
    } finally {
      btn.disabled = false;
      btn.textContent = '重新生成预览';
    }
  }

  function updateMergeApplyBtn() {
    const btn = $('#merge-apply-btn');
    if (!btn) return;
    const mp = state.merge && state.merge.preview;
    btn.disabled = !mp || state.merge.applying;
    if (!mp) btn.textContent = '应用合并';
    else {
      const n = state.merge.selected.size;
      btn.textContent = state.merge.applying ? '正在合并…' : (n ? `应用合并（合并已勾选 ${n} 对）` : '应用合并（不合并任何候选）');
    }
  }

  function renderMergePreview() {
    const box = $('#merge-result');
    const mp = state.merge && state.merge.preview;
    if (!mp) { box.classList.add('hidden'); box.innerHTML = ''; updateMergeApplyBtn(); return; }
    const sum = mp.summary || {};
    const cc = sum.candidate_counts || {};
    const kindLabel = { same_name: '同名', near_name: '近名', ai: 'AI 建议' };
    const cands = mp.candidates || [];
    const candHtml = cands.length ? cands.map((c) => {
      const on = state.merge.selected.has(c.key);
      const conf = (c.confidence !== undefined && c.confidence !== null) ? `置信度 ${Math.round(Number(c.confidence) * 100)}% · ` : '';
      return `<label class="merge-cand ${on ? 'on' : ''}">
        <input type="checkbox" data-cand-key="${esc(c.key)}" ${on ? 'checked' : ''}>
        <div>
          <div class="merge-cand-names"><span class="merge-kind ${c.kind === 'ai' ? 'ai' : c.kind === 'near_name' ? 'near' : c.kind === 'same_name' ? 'same' : ''}">${kindLabel[c.kind] || esc(c.kind)}</span>「${esc(c.a.name)}」<span class="muted">（${esc(c.a.map_title)}）</span> ↔ 「${esc(c.b.name)}」<span class="muted">（${esc(c.b.map_title)}）</span></div>
          <div class="merge-cand-sub">${conf}${esc(c.reason || '')}</div>
        </div></label>`;
    }).join('') : '<div class="ov-empty">没有发现同名 / 近名或 AI 建议的候选概念对。应用合并会把来源脑图的概念作为新概念逐个加入。</div>';
    box.innerHTML = `
      <div class="merge-summary">目标「${esc(mp.target.title)}」当前 <b>${sum.target_concept_count ?? 0}</b> 个概念；来源 <b>${(mp.sources || []).length}</b> 张脑图共 <b>${sum.source_concept_count ?? 0}</b> 个概念、<b>${sum.source_relation_count ?? 0}</b> 条关系；将新关联 <b>${sum.documents_to_link ?? 0}</b> 份资料、复制/匹配 <b>${sum.groups_to_copy ?? 0}</b> 个来源分组。候选：同名 ${cc.same_name || 0} · 近名 ${cc.near_name || 0} · AI 建议 ${cc.ai || 0}。</div>
      <p class="field-hint">同名不一定代表同一概念：候选默认<b>全部不勾选</b>；只有你勾选的对才会被当作同一概念折叠，其余都作为新概念逐个加入。</p>
      ${(mp.warnings || []).length ? `<div class="merge-warn">${mp.warnings.map((w) => `· ${esc(w)}`).join('<br>')}</div>` : ''}
      <div class="merge-cands">${candHtml}</div>`;
    box.classList.remove('hidden');
    updateMergeApplyBtn();
  }

  async function applyMerge() {
    const mp = state.merge && state.merge.preview;
    if (!mp || state.merge.applying) return;
    state.merge.applying = true;
    updateMergeApplyBtn();
    try {
      const res = await api(`/api/maps/${state.currentMapId}/merge`, {
        method: 'POST',
        body: { preview_id: mp.preview_id, selected_keys: [...state.merge.selected] },
      });
      const s = res.stats || {};
      closeMergeModal();
      const parts = [`新增 ${s.concepts_added || 0} 个概念`, `折叠进已有概念 ${s.concepts_merged_into_existing || 0} 个`];
      if (s.concepts_folded) parts.push(`写法折叠 ${s.concepts_folded} 个`);
      parts.push(`新增 ${s.relations_added || 0} 条关系`);
      if (s.relations_merged) parts.push(`合并重复关系 ${s.relations_merged} 条`);
      if (s.relations_skipped) parts.push(`跳过自环 ${s.relations_skipped} 条`);
      await refreshAfterChange({ layout: true });
      toast(`合并完成：${parts.join('，')}；可按 Ctrl+Z 撤销`, '', null, 5200);
    } catch (err) {
      toast(err.message, 'error');
      state.merge.applying = false;
      updateMergeApplyBtn();
    }
  }

  /* ================================================================ 文档库 */

  async function loadDocs() {
    try {
      const data = await api('/api/documents');
      state.docs = data.documents || [];
    } catch (err) {
      toast(`读取文档库失败：${err.message}`, 'error');
      return;
    }
    const countEl = $('#doclib-count');
    if (countEl) countEl.textContent = String(state.docs.length);
    renderDoclib();
    if (state.doclib.open && state.doclib.selectedId) {
      const exists = state.docs.some((d) => d.id === state.doclib.selectedId);
      if (!exists) {
        state.doclib.selectedId = null;
        state.doclib.detail = null;
        renderDocDetail();
      }
    }
  }

  function docStatus(doc) {
    const linked = doc.maps || [];
    const imps = doc.imports || [];
    if (linked.length) return { key: 'in', label: '已入库', pill: 'ok' };
    if (imps.some((i) => i.status === 'awaiting_review')) return { key: 'pending', label: '待审阅', pill: 'todo' };
    if (imps.some((i) => i.status === 'awaiting_type')) return { key: 'pending', label: '待确认类型', pill: 'todo' };
    if (imps.some((i) => i.status === 'paused_limit')) return { key: 'pending', label: '已达上限暂停', pill: 'todo' };
    if (imps.some((i) => i.status === 'queued' || i.status === 'running')) return { key: 'pending', label: '处理中', pill: 'run' };
    if (imps.some((i) => i.status === 'failed')) return { key: 'pending', label: '抽取失败', pill: 'fail' };
    return { key: 'pending', label: '未入库', pill: 'todo' };
  }

  function docImportPill(status) {
    if (status === 'committed') return { cls: 'ok', label: '已入库' };
    if (status === 'failed') return { cls: 'fail', label: '失败' };
    if (status === 'awaiting_review') return { cls: 'todo', label: '待审阅' };
    if (status === 'awaiting_type') return { cls: 'todo', label: '待确认类型' };
    if (status === 'paused_limit') return { cls: 'todo', label: '已达上限暂停' };
    return { cls: 'run', label: '处理中' };
  }

  function docHasUnfinished(doc) {
    const imps = doc.imports || [];
    return imps.some((i) => ['awaiting_review', 'awaiting_type', 'paused_limit', 'queued', 'running', 'failed'].includes(i.status));
  }

  function renderDoclib() {
    if (!$('#doclib-modal')) return;
    const list = $('#doclib-list');
    const tabs = document.querySelectorAll('.doclib-tab');
    tabs.forEach((t) => t.classList.toggle('active', t.dataset.docFilter === state.doclib.filter));
    const docs = (state.docs || []).filter((doc) => {
      const st = docStatus(doc);
      if (state.doclib.filter === 'in') return st.key === 'in';
      if (state.doclib.filter === 'pending') return st.key !== 'in' || docHasUnfinished(doc);
      return true;
    });
    $('#doclib-empty').classList.toggle('hidden', docs.length > 0);
    list.innerHTML = docs.map((doc) => {
      const st = docStatus(doc);
      const linked = doc.maps || [];
      const mapBits = linked.length ? linked.map((m) => `「${esc(m.title)}」`).join('') : '';
      const extra = linked.length > 2 ? ` 等 ${linked.length} 张图` : '';
      const active = doc.id === state.doclib.selectedId ? 'active' : '';
      const bits = [];
      if (mapBits) bits.push(`<span>已入${mapBits}${extra}</span>`);
      else {
        const waiting = (doc.imports || []).find((i) => i.status !== 'committed');
        if (waiting) bits.push(`<span>${esc(waiting.map_title || '')}${waiting.chunk_total ? ` · ${waiting.chunk_done}/${waiting.chunk_total} 段` : ''}</span>`);
      }
      return `<li class="doclib-item ${active}" data-doc-id="${doc.id}">
        <div class="doclib-item-title">${esc(doc.title)}</div>
        <div class="doclib-item-meta"><span class="pill ${st.pill}">${st.label}</span>${bits.join('')}</div>
      </li>`;
    }).join('');
  }

  async function openDoclib() {
    state.doclib.open = true;
    state.doclib.filter = 'all';
    $('#doclib-modal').classList.remove('hidden');
    await loadDocs();
    renderDoclib();
    if (state.doclib.selectedId) await loadDocDetail(state.doclib.selectedId);
    else { state.doclib.detail = null; renderDocDetail(); }
  }

  function closeDoclib() {
    state.doclib.open = false;
    $('#doclib-modal').classList.add('hidden');
  }

  async function loadDocDetail(docId) {
    state.doclib.selectedId = docId;
    renderDoclib();
    try {
      state.doclib.detail = await api(`/api/documents/${docId}`);
    } catch (err) {
      toast(err.message, 'error');
      state.doclib.detail = null;
    }
    if (state.doclib.selectedId === docId) renderDocDetail();
  }

  function renderDocDetail() {
    const box = $('#doclib-detail');
    if (!box) return;
    const d = state.doclib.detail;
    if (!d) {
      box.innerHTML = '<div class="doclib-placeholder muted">点击左侧一份资料，查看它入库到了哪些脑图、全部导入记录，或把同一份资料再导入另一张脑图。</div>';
      return;
    }
    const linked = d.maps || [];
    const mapLinks = linked.length ? linked.map((m) => (
      m.deleted_at
        ? `<span class="doc-map-link deleted" title="脑图已删除">「${esc(m.title)}」（已删除）</span>`
        : `<button class="doc-map-link" type="button" data-goto-map="${m.id}">打开「${esc(m.title)}」 →</button>`
    )).join('') : '<span class="muted">这份资料还没有入库到任何脑图</span>';
    const st = docStatus({ maps: linked.filter((m) => !m.deleted_at), imports: d.imports || [] });
    const imports = d.imports || [];
    const importItems = imports.length ? imports.map((imp) => {
      const actions = [];
      if (imp.status === 'awaiting_review') actions.push(`<button class="btn primary small" type="button" data-doc-review="${imp.id}">去审阅</button>`);
      if (['failed', 'queued', 'running', 'awaiting_type', 'paused_limit'].includes(imp.status)) {
        const lbl = imp.status === 'failed' ? '查看并继续'
          : imp.status === 'awaiting_type' ? '确认类型'
            : imp.status === 'paused_limit' ? '查看并决定' : '查看进度';
        actions.push(`<button class="btn ghost small" type="button" data-doc-progress="${imp.id}">${lbl}</button>`);
      }
      if (imp.status === 'failed' && !imp.map_deleted) actions.push(`<button class="btn ghost small" type="button" data-doc-resume="${imp.id}">从断点继续</button>`);
      if (!imp.map_deleted) actions.push(`<button class="btn ghost small" type="button" data-goto-map="${imp.map_id}">打开脑图</button>`);
      const pill = docImportPill(imp.status);
      return `<li class="doc-import-item">
        <span class="pill ${pill.cls}">${pill.label}</span>
        <b>${esc(imp.map_title || '—')}</b>
        <span class="muted">${esc(importMetaLine({ ...imp, updated_at: imp.updated_at }))}</span>
        <span class="doc-import-actions">${actions.join('')}</span>
      </li>`;
    }).join('') : '<li class="ov-empty">还没有导入记录。</li>';
    const allMaps = state.tree.maps || [];
    const mapOptions = allMaps.map((m) => `<option value="${m.id}">${esc(m.title)}</option>`).join('');
    box.innerHTML = `
      <div class="doclib-detail-title">${esc(d.title)}</div>
      <div class="doclib-item-meta" style="margin-top:6px">
        <span class="pill ${st.pill}">${st.label}</span>
        <span>${d.filename ? esc(d.filename) : '粘贴的文本'} · 约 ${d.text_length || 0} 字 · 创建于 ${formatTime(d.created_at)}</span>
      </div>
      <section class="doclib-section">
        <span class="section-label">入库到了哪些脑图（${linked.filter((m) => !m.deleted_at).length}）</span>
        <div class="doc-map-links">${mapLinks}</div>
      </section>
      <section class="doclib-section">
        <span class="section-label">全部导入记录（${imports.length}）</span>
        <ul class="doc-import-list">${importItems}</ul>
      </section>
      <section class="doclib-section">
        <span class="section-label">把这份资料再导入另一张脑图</span>
        <div class="doc-import-form">
          <div class="row">
            <select id="doc-import-map" class="input select" aria-label="选择现有脑图">
              <option value="">（新建脑图…）</option>${mapOptions}
            </select>
            <input id="doc-import-title" class="input" type="text" maxlength="80" placeholder="新建脑图的标题（选择现有脑图时忽略）">
          </div>
          <div class="row">
            <select id="doc-import-folder" class="input select" aria-label="新脑图所在文件夹">${folderOptionsHtml('', { includeNone: true, noneLabel: '（新脑图不放入文件夹）' })}</select>
            <button id="doc-import-submit" class="btn primary small" type="button">开始导入</button>
          </div>
          <textarea id="doc-import-prompt" class="textarea prompt-input" rows="2" maxlength="2000" placeholder="附加提示词（可选）：例如只抽取与某主题相关的概念、概念名不超过 6 个字…" style="margin-top:8px"></textarea>
          <p class="field-hint">同一份资料可以导入多张脑图；已入库到某张图时不能重复导入同一张图。</p>
        </div>
      </section>
      <div class="doc-actions">
        <button id="doc-delete" class="btn ghost danger small" type="button">删除这份资料</button>
      </div>`;
  }

  async function submitDocImport() {
    const docId = state.doclib.selectedId;
    if (!docId) return;
    const mapSel = $('#doc-import-map').value;
    const title = $('#doc-import-title').value.trim();
    const folderSel = $('#doc-import-folder').value;
    const prompt = ($('#doc-import-prompt') ? $('#doc-import-prompt').value : '').trim();
    let body;
    // 不预先指定类型：后端分类后返回 awaiting_type，进度弹窗里确认类型与参数后才开始抽取
    if (mapSel) body = { map_id: Number(mapSel), prompt };
    else {
      if (!title) { toast('请填写新脑图的标题，或选择一张现有脑图', 'error'); return; }
      body = { new_map_title: title, folder_id: folderSel ? Number(folderSel) : null, prompt };
    }
    const btn = $('#doc-import-submit');
    btn.disabled = true;
    try {
      const payload = await api(`/api/documents/${docId}/imports`, { method: 'POST', body });
      closeDoclib();
      await loadTree();
      toast('已识别资料类型，请确认后开始生成');
      openProgressModal(payload.import_id);
    } catch (err) {
      toast(err.message, 'error');
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  async function requestDeleteDoc(docId) {
    try {
      await api(`/api/documents/${docId}`, { method: 'DELETE' });
    } catch (err) {
      if (err.status === 409) {
        openDialog({ title: '暂时不能删除这份资料', html: `<p>${esc(err.message)}</p>`, confirmText: '知道了', hideCancel: true, onConfirm: (_v, h) => h.close() });
      } else toast(err.message, 'error');
      return;
    }
    toast('已删除资料');
    state.doclib.selectedId = null;
    state.doclib.detail = null;
    await Promise.allSettled([loadDocs(), loadTree()]);
    renderDocDetail();
  }

  /* ================================================================ v0.6 Phase 5：解题思路面板 / 解题记录 / 变更预览 */

  function reasoningLabel(level) {
    const key = String(level || 'off').toLowerCase();
    const list = (state.meta && state.meta.reasoning_levels) || [];
    const hit = list.find((r) => r.key === key);
    return hit ? hit.label : (REASONING_FALLBACK[key] || key);
  }

  async function refreshMapInfoQuiet() {
    if (!state.currentMapId) return;
    try { state.mapInfo = await api(`/api/maps/${state.currentMapId}`); } catch { /* 忽略 */ }
  }

  /* ---------------- 思考档位：模型能力探测与选择器 ---------------- */

  function genModel() {
    return (state.status && state.status.model) || '';
  }

  async function ensureCaps(model, { force = false } = {}) {
    const target = String(model || '').trim();
    if (!target) return null;
    if (!force && state.caps.model === target && state.caps.data) return state.caps.data;
    try {
      let caps = await api(`/api/capabilities?model=${encodeURIComponent(target)}`);
      if (caps && !caps.probed && !caps.mock && !caps.hidden) {
        try { caps = await api('/api/capabilities/probe', { method: 'POST', body: { model: target } }); } catch { /* 探测失败保留缓存结果 */ }
      }
      state.caps = { model: target, data: caps || null };
      return state.caps.data;
    } catch {
      return state.caps.model === target ? state.caps.data : null;
    }
  }

  function levelUnsupported(caps, level) {
    if (!caps || !caps.levels) return false;
    const info = caps.levels[level];
    return !!(info && info.supported === false);
  }

  function reasoningSegHtml(current, caps) {
    return REASONING_LEVELS.map((lv) => {
      const bad = levelUnsupported(caps, lv);
      const info = caps && caps.levels ? caps.levels[lv] : null;
      const title = bad ? ((info && info.reason) || '当前模型不支持该档位') : reasoningLabel(lv);
      return `<button class="seg-btn${lv === current ? ' active' : ''}${bad ? ' unsupported' : ''}" type="button" data-reasoning="${lv}" title="${esc(title)}"${bad ? ' aria-disabled="true"' : ''}>${esc(reasoningLabel(lv))}</button>`;
    }).join('');
  }

  // 统一处理档位分段按钮点击：不支持的档位置灰并提示，不允许选中
  function onReasoningClick(evt, caps, onPick) {
    const btn = evt.target.closest('[data-reasoning]');
    if (!btn) return false;
    const lv = btn.dataset.reasoning;
    if (levelUnsupported(caps, lv)) {
      const info = caps && caps.levels ? caps.levels[lv] : null;
      toast((info && info.reason) || '当前模型不支持这个思考档位，请换一档或关闭', 'error');
      return true;
    }
    onPick(lv);
    return true;
  }

  async function refreshImportReasoning() {
    const caps = await ensureCaps(genModel());
    const el = $('#import-reasoning');
    if (el) el.innerHTML = reasoningSegHtml(state.importReasoning, caps);
  }

  /* ================================================================ AI 助手面板（提问 + 改图） */

  function abortAiStream() {
    const ai = state.ai;
    if (ai && ai.abort) { try { ai.abort.abort(); } catch { /* 忽略 */ } }
    if (ai) { ai.abort = null; ai.sending = false; }
  }

  function aiWelcomeHtml() {
    return `<div class="ai-msg ai-msg-assistant ai-msg-welcome">
      <div class="ai-bubble">
        <p>你好，我是这张脑图的 AI 助手。</p>
        <ul class="ai-tips">
          <li><b>提问（只读）</b>：例如「「工作记忆」是什么？」「这张图的主干怎么学？」</li>
          <li><b>改图（直接落图）</b>：例如「把「工作记忆」改名为「短时记忆」」「添加概念「容量限制」到「基础」分组」「把「认知负荷」标记为已掌握」「删除概念「xxx」」「把「A」和「B」合并」「把「A」移到分组「基础」」「把「A」转为小概念」「重新生成这张图」</li>
        </ul>
        <p class="muted">每条改图指令 = 一步撤销，写入前自动保存版本快照；「预览模式」开启时只校验不写入。</p>
      </div>
    </div>`;
  }

  function aiActionRowHtml(a) {
    const ok = a && a.ok !== false;
    const icon = ok ? '✓' : '✕';
    return `<li class="ai-action${ok ? '' : ' failed'}"><span class="ai-action-icon">${icon}</span><span>${esc((a && a.summary) || (a && a.op) || '')}</span></li>`;
  }

  function aiMessageHtml(m, idx) {
    if (m.role === 'user') {
      return `<div class="ai-msg ai-msg-user"><div class="ai-bubble">${esc(m.content || '').replace(/\n/g, '<br>')}</div></div>`;
    }
    const bits = [];
    if (m.mode === 'edit') bits.push('<span class="ai-tag edit">改图</span>');
    else if (m.mode === 'ask') bits.push('<span class="ai-tag ask">提问</span>');
    if (m.preview) bits.push('<span class="ai-tag preview">预览</span>');
    const actions = Array.isArray(m.actions) ? m.actions : [];
    const actionsHtml = actions.length ? `<ul class="ai-actions">${actions.map(aiActionRowHtml).join('')}</ul>` : '';
    let undoHtml = '';
    if (m.edit_id && !m.preview) {
      if (m.undone) undoHtml = '<div class="ai-undo-row"><span class="muted">↶ 已撤销这次修改</span></div>';
      else undoHtml = `<div class="ai-undo-row"><span class="ai-changed">已改动 ${m.changed_count || actions.length} 处</span><button class="btn ghost small" type="button" data-ai-undo="${m.edit_id}" data-ai-msg="${idx}">↶ 撤销这次修改</button></div>`;
    } else if (m.preview && m.changed_count) {
      undoHtml = `<div class="ai-undo-row"><span class="muted">预览：校验通过 ${m.changed_count} 处改动，未写入脑图</span></div>`;
    }
    const trace = Array.isArray(m.explore_trace) ? m.explore_trace.filter(Boolean) : [];
    const traceHtml = trace.length
      ? `<div class="ai-trace"><div class="ai-trace-head">查看范围扩展过程</div>${trace.map((t) => `<div class="ai-trace-line">↳ ${esc(String(t))}</div>`).join('')}</div>`
      : '';
    const scopeLabel = m.mode === 'ask' ? '查看范围：' : '相关概念：';
    const concepts = (m.concept_ids || []).length
      ? `<div class="ai-concepts"><span class="muted">${scopeLabel}</span>${m.concept_ids.map((cid) => {
        const n = nodeById(cid);
        return n ? `<button class="concept-chip" type="button" data-ai-node="${cid}">${esc(n.name)}</button>` : '';
      }).join('')}</div>` : '';
    const body = m.streaming
      ? `${esc(m.content || '').replace(/\n/g, '<br>')}${m.content ? '' : '<span class="mini-spinner"></span>'}`
      : esc(m.content || '').replace(/\n/g, '<br>');
    const errHtml = m.error ? `<div class="ai-error">${esc(m.error)}</div>` : '';
    return `<div class="ai-msg ai-msg-assistant${m.error ? ' is-error' : ''}">
      <div class="ai-bubble">
        ${bits.length ? `<div class="ai-msg-head">${bits.join('')}</div>` : ''}
        ${traceHtml}
        <div class="ai-text">${body}</div>
        ${errHtml}
        ${actionsHtml}
        ${undoHtml}
        ${concepts}
      </div>
    </div>`;
  }

  function renderAiMessages({ forceBottom = false } = {}) {
    const el = $('#ai-messages');
    if (!el) return;
    const ai = state.ai;
    // 流式输出时只在用户本来就在底部附近才跟随；用户往上滑看历史时不把他拽回底部
    const prevTop = el.scrollTop;
    const stick = forceBottom || (el.scrollHeight - prevTop - el.clientHeight) <= 48;
    if (!ai.messages.length) {
      el.innerHTML = ai.welcome ? aiWelcomeHtml() : '<div class="ai-empty muted">还没有消息。在下方输入问题或改图指令开始对话。</div>';
    } else {
      el.innerHTML = (ai.welcome ? aiWelcomeHtml() : '') + ai.messages.map(aiMessageHtml).join('');
    }
    scheduleMath(el);
    el.scrollTop = stick ? el.scrollHeight : prevTop;
  }

  function renderAiControls() {
    const ai = state.ai;
    const sel = $('#ai-chat-select');
    if (sel) {
      const opts = ['<option value="">（新对话）</option>'].concat((ai.chats || []).map((c) => (
        `<option value="${c.id}" ${Number(ai.chatId) === Number(c.id) ? 'selected' : ''}>${esc(c.title || '对话')}（${c.message_count || 0}）</option>`
      )));
      sel.innerHTML = opts.join('');
      sel.value = ai.chatId ? String(ai.chatId) : '';
    }
    const focusEl = $('#ai-focus');
    if (focusEl) {
      if (ai.focus && ai.focus.id) {
        focusEl.classList.remove('hidden');
        focusEl.innerHTML = `<span class="ai-focus-label">当前聚焦</span><span class="ai-focus-name" title="AI 默认只读这个概念和与它直接相连 / 相关的概念">${esc(ai.focus.name || `#${ai.focus.id}`)}</span><span class="ai-focus-hint">只读它和相邻概念</span><button class="link-btn" type="button" data-ai-focus-clear title="取消聚焦，改回按问题关键词匹配全图">取消聚焦</button>`;
      } else {
        focusEl.classList.add('hidden');
        focusEl.innerHTML = '';
      }
    }
    document.querySelectorAll('#ai-mode [data-ai-mode]').forEach((b) => {
      b.classList.toggle('active', b.dataset.aiMode === ai.mode);
    });
    const seg = $('#ai-reasoning');
    if (seg) seg.innerHTML = reasoningSegHtml(ai.reasoning, ai.caps);
    const pv = $('#ai-preview');
    if (pv) pv.checked = !!ai.preview;
    const hint = $('#ai-hint');
    if (hint) {
      hint.textContent = ai.mode === 'ask'
        ? '提问模式：只读，不会改动脑图。'
        : ai.mode === 'edit'
          ? '改图模式：AI 只输出原子操作，服务端校验后整批提交；每条指令可一键撤销。'
          : '自动判断：提问只读，改图才落图；改图会自动保存版本并可一键撤销。';
    }
    const sendBtn = $('#ai-send');
    if (sendBtn) {
      sendBtn.disabled = !!ai.sending;
      sendBtn.textContent = ai.sending ? '生成中…' : '发送';
    }
  }

  async function loadAiChats() {
    const mapId = state.currentMapId;
    if (!mapId) return;
    try {
      const list = await api(`/api/maps/${mapId}/ai/chats`);
      if (state.currentMapId !== mapId) return;
      state.ai.chats = Array.isArray(list) ? list : [];
    } catch { state.ai.chats = []; }
    renderAiControls();
  }

  function normalizeAiMessages(msgs) {
    return (msgs || []).map((m) => {
      const out = { role: m.role, content: m.content || '', actions: [], edit_id: null, changed_count: 0, preview: false, mode: '', concept_ids: [], explore_trace: [], streaming: false, error: '', undone: false };
      const act = m.actions;
      if (act && !Array.isArray(act) && typeof act === 'object') {
        out.actions = Array.isArray(act.actions) ? act.actions : [];
        out.edit_id = act.edit_id || null;
        out.changed_count = act.changed_count || out.actions.length;
        out.preview = !!act.preview;
        if (act.import_id) out.import_id = act.import_id;
        if (act.mode) out.mode = act.mode;
        if (Array.isArray(act.concept_ids)) out.concept_ids = act.concept_ids;
        if (Array.isArray(act.explore_trace)) out.explore_trace = act.explore_trace;
        if (out.actions.some((a) => a && a.op === 'regenerate')) out.mode = 'edit';
      } else if (Array.isArray(act)) {
        out.actions = act;
      }
      if (m.role === 'assistant' && out.actions.length) out.mode = 'edit';
      if (m.role === 'assistant' && m.mode) out.mode = m.mode;
      return out;
    });
  }

  async function loadAiChat(chatId) {
    const mapId = state.currentMapId;
    if (!mapId || !chatId) return;
    try {
      const data = await api(`/api/maps/${mapId}/ai/chats/${chatId}`);
      if (state.currentMapId !== mapId || Number(state.ai.chatId) !== Number(chatId)) return;
      state.ai.messages = normalizeAiMessages(data.messages || []);
      state.ai.welcome = false;
      renderAiMessages({ forceBottom: true });
      const lastScope = [...state.ai.messages].reverse().find((m) => m.role === 'assistant' && (m.concept_ids || []).length);
      applyAiScopeHighlight(lastScope ? lastScope.concept_ids : []);
    } catch (err) { toast(err.message, 'error'); }
  }

  async function openAiPanel({ chatId = null } = {}) {
    if (!state.currentMapId) { toast('请先打开一张脑图', 'error'); return; }
    if (state.ai.mapId !== state.currentMapId) {
      abortAiStream();
      state.ai = freshAiState();
      state.ai.mapId = state.currentMapId;
    }
    state.ai.open = true;
    state.panelMode = 'ai';
    updateNavUi();
    $('#detail-empty').classList.add('hidden');
    hidePanelContainersExcept('#ai-panel');
    const panel = $('#ai-panel');
    panel.classList.remove('hidden');
    $('#detail-panel').classList.add('open');
    const cur = state.ai;
    const selNode = (state.selected && state.selected.kind === 'node') ? nodeById(state.selected.id) : null;
    if (selNode) cur.focus = { id: Number(selNode.id), name: selNode.name || '' };
    cur.capsLoading = true;
    renderAiControls();
    renderAiMessages({ forceBottom: true });
    const [, caps] = await Promise.all([loadAiChats(), ensureCaps(genModel())]);
    cur.caps = caps;
    cur.capsLoading = false;
    renderAiControls();
    if (chatId) {
      cur.chatId = chatId;
      cur.welcome = false;
      await loadAiChat(chatId);
    } else if (cur.chatId && !cur.messages.length) {
      await loadAiChat(cur.chatId);
    } else {
      applyAiScopeHighlight(cur.scopeIds || []);
    }
    setTimeout(() => { const inp = $('#ai-input'); if (inp) inp.focus(); }, 30);
  }

  function closeAiPanel() {
    abortAiStream();
    state.ai.open = false;
    const keepScope = state.ai.scopeIds || [];
    applyAiScopeHighlight([]);
    state.ai.scopeIds = keepScope;   // 记住本次查看范围，重新打开同一对话时恢复高亮
    if (state.panelMode === 'ai') restoreDetailPanel();
  }

  async function aiNewChat() {
    const mapId = state.currentMapId;
    if (!mapId) return;
    abortAiStream();
    try {
      const c = await api(`/api/maps/${mapId}/ai/chats`, { method: 'POST', body: { title: '新对话' } });
      state.ai.chatId = c.id;
      state.ai.messages = [];
      state.ai.welcome = true;
      applyAiScopeHighlight([]);
      await loadAiChats();
      renderAiMessages({ forceBottom: true });
      renderAiControls();
      const inp = $('#ai-input'); if (inp) inp.focus();
    } catch (err) { toast(err.message, 'error'); }
  }

  async function aiUndoEdit(editId, msgIdx = null) {
    const mapId = state.currentMapId;
    if (!mapId || !editId) return;
    try {
      await api(`/api/maps/${mapId}/ai/undo`, { method: 'POST', body: { edit_id: Number(editId) } });
      if (msgIdx !== null && state.ai.messages[msgIdx]) state.ai.messages[msgIdx].undone = true;
      state.ai.messages.forEach((m) => { if (m.edit_id && Number(m.edit_id) === Number(editId)) m.undone = true; });
      await refreshAfterChange({ keepSelection: false });
      renderAiMessages();
      toast('已撤销这次 AI 编辑（回到编辑前）');
    } catch (err) { toast(err.message, 'error'); }
  }

  async function aiSend() {
    const ai = state.ai;
    const mapId = state.currentMapId;
    if (!mapId) { toast('请先打开一张脑图', 'error'); return; }
    if (ai.sending) return;
    const input = $('#ai-input');
    const text = (input ? input.value : '').trim();
    if (!text) { toast('请输入问题或改图要求', 'error'); return; }
    if (ai.mapId !== mapId) { state.ai = freshAiState(); state.ai.mapId = mapId; }
    const cur = state.ai;
    if (!cur.focus && state.selected && state.selected.kind === 'node') {
      const selNode = nodeById(state.selected.id);
      if (selNode) { cur.focus = { id: Number(selNode.id), name: selNode.name || '' }; renderAiControls(); }
    }
    cur.welcome = false;
    cur.messages.push({ role: 'user', content: text, actions: [] });
    const placeholder = { role: 'assistant', content: '', actions: [], streaming: true, mode: cur.mode === 'auto' ? '' : cur.mode, concept_ids: [], explore_trace: [], error: '' };
    cur.messages.push(placeholder);
    if (input) input.value = '';
    cur.sending = true;
    cur.abort = new AbortController();
    renderAiMessages({ forceBottom: true });
    renderAiControls();
    const requestId = (window.crypto && crypto.randomUUID) ? crypto.randomUUID() : `req-${Date.now()}-${Math.random().toString(16).slice(2)}`;
    const baseSeq = (state.graph && typeof state.graph.seq === 'number') ? state.graph.seq : ((state.mapInfo && state.mapInfo.history && state.mapInfo.history.cursor) || null);
    const focusId = (cur.focus && cur.focus.id) ? Number(cur.focus.id) : null;
    const body = {
      message: text,
      mode: cur.mode === 'auto' ? null : cur.mode,
      chat_id: cur.chatId || null,
      reasoning: cur.reasoning && cur.reasoning !== 'off' ? cur.reasoning : null,
      preview: !!cur.preview,
      base_seq: baseSeq,
      request_id: requestId,
      focus_concept_id: focusId,
    };
    let needsRefresh = false;
    let importId = null;
    try {
      await apiStream(`/api/maps/${mapId}/ai/chat/stream`, body, {
        signal: cur.abort.signal,
        onEvent: (ev) => {
          if (!ev || typeof ev !== 'object') return;
          const type = ev.type;
          if (type === 'start') {
            if (ev.chat_id) cur.chatId = ev.chat_id;
            if (ev.mode) placeholder.mode = ev.mode;
            if (Array.isArray(ev.concept_ids) && ev.concept_ids.length) {
              placeholder.concept_ids = ev.concept_ids;
              applyAiScopeHighlight(ev.concept_ids);
            }
            renderAiMessages();
          } else if (type === 'explore') {
            const msg = ev.message || '';
            if (msg) placeholder.explore_trace = [...(placeholder.explore_trace || []), msg];
            if (Array.isArray(ev.concept_ids)) {
              placeholder.concept_ids = ev.concept_ids;
              applyAiScopeHighlight(ev.concept_ids);
            }
            renderAiMessages();
          } else if (type === 'delta') {
            placeholder.content = (placeholder.content || '') + (ev.text || '');
            renderAiMessages();
          } else if (type === 'actions') {
            placeholder.actions = Array.isArray(ev.actions) ? ev.actions : [];
            placeholder.changed_count = ev.changed_count || placeholder.actions.length;
            placeholder.edit_id = ev.edit_id || null;
            placeholder.preview = !!ev.preview;
            placeholder.import_id = ev.import_id || null;
            placeholder.mode = 'edit';
            renderAiMessages();
          } else if (type === 'done') {
            placeholder.streaming = false;
            placeholder.content = ev.reply || placeholder.content || '';
            placeholder.mode = ev.mode || placeholder.mode;
            placeholder.actions = Array.isArray(ev.actions) ? ev.actions : placeholder.actions;
            placeholder.changed_count = ev.changed_count || 0;
            placeholder.edit_id = ev.edit_id || null;
            placeholder.preview = !!ev.preview;
            placeholder.import_id = ev.import_id || null;
            placeholder.concept_ids = Array.isArray(ev.concept_ids) ? ev.concept_ids : placeholder.concept_ids;
            if (Array.isArray(ev.explore_trace)) placeholder.explore_trace = ev.explore_trace;
            if (Array.isArray(ev.concept_ids) && ev.concept_ids.length && placeholder.mode === 'ask') applyAiScopeHighlight(ev.concept_ids);
            if (ev.chat_id) cur.chatId = ev.chat_id;
            if (typeof ev.seq === 'number') state.graph.seq = ev.seq;
            if (ev.edit_id && !ev.preview && ev.changed_count > 0) needsRefresh = true;
            if (ev.import_id) importId = ev.import_id;
            renderAiMessages();
          } else if (type === 'error') {
            placeholder.streaming = false;
            placeholder.error = ev.message || 'AI 请求失败';
            renderAiMessages();
          }
        },
      });
      if (placeholder.streaming) {
        placeholder.streaming = false;
        if (!placeholder.content) placeholder.error = placeholder.error || 'AI 没有返回内容，请重试';
        renderAiMessages();
      }
    } catch (err) {
      placeholder.streaming = false;
      if (err && err.name === 'AbortError') placeholder.error = '已取消';
      else placeholder.error = err.message || String(err);
      renderAiMessages();
    } finally {
      cur.sending = false;
      cur.abort = null;
      renderAiControls();
      loadAiChats();
    }
    if (needsRefresh) {
      await refreshAfterChange({ keepSelection: false });
      renderAiMessages();
      toast('AI 已修改脑图（可点消息里的「撤销这次修改」或 Ctrl+Z 还原）');
    }
    if (importId) {
      toast('AI 已触发整图重新生成，正在后台处理');
      $('#progress-modal').classList.remove('hidden');
      openProgressModal(importId);
    }
  }

  function bindAiPanelEvents() {
    const panel = $('#ai-panel');
    if (!panel) return;
    panel.addEventListener('click', async (evt) => {
      const modeBtn = evt.target.closest('[data-ai-mode]');
      if (modeBtn) {
        state.ai.mode = modeBtn.dataset.aiMode || 'auto';
        renderAiControls();
        return;
      }
      if (evt.target.closest('#ai-close')) { closeAiPanel(); return; }
      if (evt.target.closest('#ai-new-chat')) { await aiNewChat(); return; }
      if (evt.target.closest('[data-ai-focus-clear]')) {
        state.ai.focus = null;
        renderAiControls();
        toast('已取消聚焦：之后的提问改回按问题关键词匹配全图');
        return;
      }
      if (evt.target.closest('#ai-send')) { await aiSend(); return; }
      const undoBtn = evt.target.closest('[data-ai-undo]');
      if (undoBtn) {
        await aiUndoEdit(Number(undoBtn.dataset.aiUndo), undoBtn.dataset.aiMsg !== undefined ? Number(undoBtn.dataset.aiMsg) : null);
        return;
      }
      const nodeBtn = evt.target.closest('[data-ai-node]');
      if (nodeBtn) { selectNode(Number(nodeBtn.dataset.aiNode), { focus: true }); return; }
      if (onReasoningClick(evt, state.ai.caps, (lv) => { state.ai.reasoning = lv; renderAiControls(); })) return;
    });
    panel.addEventListener('change', async (evt) => {
      if (evt.target.id === 'ai-chat-select') {
        const val = evt.target.value;
        if (!val) { await aiNewChat(); return; }
        abortAiStream();
        state.ai.chatId = Number(val);
        state.ai.messages = [];
        state.ai.welcome = false;
        renderAiMessages();
        await loadAiChat(Number(val));
        return;
      }
      if (evt.target.id === 'ai-preview') {
        state.ai.preview = !!evt.target.checked;
        renderAiControls();
      }
    });
    panel.addEventListener('keydown', (evt) => {
      if (evt.target && evt.target.id === 'ai-input' && evt.key === 'Enter' && (evt.ctrlKey || evt.metaKey)) {
        evt.preventDefault();
        aiSend();
      }
    });
  }

  function groupNameById(gid) {
    if (gid === null || gid === undefined || gid === '') return '未分组';
    const g = (state.graph.groups || []).find((x) => Number(x.id) === Number(gid));
    return g ? g.name : `分组 #${gid}`;
  }

  function pvFieldRow(label, before, after) {
    return `<div class="pv-diff">
      <div class="pv-diff-label">${esc(label)}</div>
      <div class="pv-diff-body">
        <div class="pv-before"><span class="pv-diff-mark">前</span><span>${esc(before || '（空）')}</span></div>
        <div class="pv-after"><span class="pv-diff-mark">后</span><span>${esc(after || '（空）')}</span></div>
      </div>
    </div>`;
  }

  function regenOpHtml(op) {
    if (!op || typeof op !== 'object') return `<li class="pv-op"><pre class="pv-raw">${esc(JSON.stringify(op))}</pre></li>`;
    const kind = op.kind || '';
    const kindLabel = { concept: '概念', relation: '关系', group: '分组' }[kind] || kind;
    if (op.op === 'add') {
      if (kind === 'concept') {
        const bits = [];
        if (op.mastery === 'known') bits.push('<span class="kind-badge boundary">已掌握边界</span>');
        if (op.role === 'branch') bits.push('<span class="kind-badge branch">侧枝</span>');
        else if (op.role === 'trunk') bits.push('<span class="kind-badge trunk">主干</span>');
        if (op.group_id) bits.push(`<span class="muted">分组：${esc(groupNameById(op.group_id))}</span>`);
        return `<li class="pv-op pv-add"><div class="pv-op-head"><span class="pv-tag add">+ 新增</span><span class="kind-badge">${esc(nodeKindLabel(op.node_kind || 'concept'))}</span><b>${esc(op.name || '')}</b>${bits.join('')}</div>${op.definition ? `<div class="pv-op-def">${esc(op.definition)}</div>` : ''}</li>`;
      }
      if (kind === 'relation') {
        const meta = relMeta(op.type);
        return `<li class="pv-op pv-add"><div class="pv-op-head"><span class="pv-tag add">+ 新增</span><span class="kind-badge">关系</span><b>${esc(op.source || '')}</b><span class="type-chip" style="--chip:${esc(meta.color)}">${esc(meta.label)}</span><b>${esc(op.target || '')}</b></div>${op.explanation ? `<div class="pv-op-def">${esc(op.explanation)}</div>` : ''}</li>`;
      }
    }
    if (op.op === 'update') {
      const after = op.after || {};
      const before = op.before || {};
      const rows = [];
      if ('name' in after) rows.push(pvFieldRow('名称', before.name || '', after.name || ''));
      if ('definition' in after) rows.push(pvFieldRow('解释', before.definition || '', after.definition || ''));
      if ('context' in after) rows.push(pvFieldRow('语境', before.context || '', after.context || ''));
      if ('mastery' in after) rows.push(pvFieldRow('掌握状态', before.mastery === 'known' ? '已掌握' : '未标记', after.mastery === 'known' ? '已掌握' : '未标记'));
      if ('group_id' in after) {
        const fmt = (v, fallbackName) => (v === null || v === undefined || v === '' ? '未分组' : (fallbackName || groupNameById(v)));
        rows.push(pvFieldRow('所属分组', fmt(before.group_id, before.group_name), fmt(after.group_id, after.group_name)));
      }
      const title = kind === 'group' ? `分组「${esc(before.name || '')}」` : `${esc(kindLabel)}「${esc(op.name || '')}」`;
      return `<li class="pv-op pv-update"><div class="pv-op-head"><span class="pv-tag update">~ 修改</span><span class="kind-badge">${esc(kindLabel)}</span><b>${title}</b></div>${rows.join('') || '<div class="pv-op-def muted">（无字段差异）</div>'}</li>`;
    }
    if (op.op === 'delete') {
      if (kind === 'concept') return `<li class="pv-op pv-delete"><div class="pv-op-head"><span class="pv-tag delete">− 删除</span><span class="kind-badge">概念</span><b>${esc(op.name || '')}</b></div>${op.definition ? `<div class="pv-op-def">${esc(op.definition)}</div>` : ''}</li>`;
      if (kind === 'relation') {
        const meta = relMeta(op.type);
        return `<li class="pv-op pv-delete"><div class="pv-op-head"><span class="pv-tag delete">− 删除</span><span class="kind-badge">关系</span><b>${esc(op.source || '')}</b><span class="type-chip" style="--chip:${esc(meta.color)}">${esc(meta.label)}</span><b>${esc(op.target || '')}</b></div></li>`;
      }
    }
    return `<li class="pv-op"><pre class="pv-raw">${esc(JSON.stringify(op))}</pre></li>`;
  }

  function openChangePreview(regen) {
    state.preview = { regen, applying: false, error: '', applied: null };
    state.panelMode = 'preview';
    updateNavUi();
    $('#detail-empty').classList.add('hidden');
    hidePanelContainersExcept('#preview-panel');
    const panel = $('#preview-panel');
    panel.classList.remove('hidden');
    $('#detail-panel').classList.add('open');
    $('#detail-panel').scrollTop = 0;
    renderPreviewPanel();
  }

  function closePreviewPanel() {
    state.preview = { regen: null, applying: false, error: '', applied: null };
    restoreDetailPanel();
  }

  function renderPreviewPanel() {
    const el = $('#preview-panel');
    if (!el) return;
    const pv = state.preview;
    const regen = pv.regen;
    if (!regen) { el.innerHTML = ''; return; }
    const prop = regen.proposal || {};
    const ops = Array.isArray(prop.ops) ? prop.ops : [];
    const summary = prop.summary || { add: 0, update: 0, delete: 0 };
    const applied = regen.status === 'applied' || !!pv.applied;
    const counts = (pv.applied && pv.applied.counts) || prop.applied_counts || null;
    const groups = [['add', '新增', 'add'], ['update', '修改', 'update'], ['delete', '删除', 'delete']];
    const opsHtml = groups.map(([key, label, cls]) => {
      const list = ops.filter((op) => op && op.op === key);
      if (!list.length) return '';
      return `<div class="pv-group pv-group-${cls}">
        <div class="pv-group-head"><span>${label}</span><em>${list.length}</em></div>
        <ul class="pv-ops">${list.map(regenOpHtml).join('')}</ul>
      </div>`;
    }).join('');
    const notes = [...(prop.notes || []), ...(prop.apply_notes || [])].filter(Boolean);
    const notesHtml = notes.length ? `<div class="pv-notes"><div class="section-label">说明</div><ul>${notes.map((n) => `<li>${esc(n)}</li>`).join('')}</ul></div>` : '';
    const reasonText = prop.reason || regen.instruction || '';
    const metaBits = [
      regen.kind_label || regen.kind || '',
      regen.model ? `模型 ${regen.model}` : '',
      regen.reasoning ? `思考强度 ${reasoningLabel(regen.reasoning)}` : '',
      regen.created_at ? formatTime(regen.created_at) : '',
    ].filter(Boolean);
    const version = pv.applied && pv.applied.version;
    const appliedHtml = applied ? `<div class="pv-applied">✓ 已应用到脑图${counts ? `：新增 ${counts.add || 0}、修改 ${counts.update || 0}、删除 ${counts.delete || 0}` : ''}${version ? ` · 已自动保存版本快照「${esc(version.label || '')}」` : ''}（Ctrl+Z 可撤销）</div>` : '';
    el.innerHTML = `
      <div class="panel-head">
        <div class="panel-head-main">
          <div class="detail-kicker">变更预览 · ${esc(regen.kind_label || regen.kind || '')}</div>
          <h2 class="detail-title">${esc(prop.title || regen.kind_label || '变更预览')}</h2>
        </div>
        <button class="icon-btn" type="button" data-pv-action="close" title="关闭（Esc）" aria-label="关闭变更预览">×</button>
      </div>
      <div class="sol-meta">${metaBits.map((b) => `<span>${esc(b)}</span>`).join('')}</div>
      <div class="pv-banner">先预览影响范围；点「应用变更」后才会写入脑图，并自动保存版本快照、记入撤销历史（Ctrl+Z 可撤销）。</div>
      ${reasonText ? `<p class="pv-reason">${esc(reasonText)}</p>` : ''}
      <div class="pv-summary" data-pv-summary>
        <span class="pv-chip add">+ ${Number(summary.add || 0)} 新增</span>
        <span class="pv-chip update">~ ${Number(summary.update || 0)} 修改</span>
        <span class="pv-chip delete">− ${Number(summary.delete || 0)} 删除</span>
      </div>
      ${appliedHtml}
      ${opsHtml || '<div class="pv-empty">这份提案没有任何变更。</div>'}
      ${notesHtml}
      ${pv.error ? `<div class="section-error" id="pv-error">${esc(pv.error)}</div>` : ''}
      <div class="pv-actions">
        ${applied ? '' : `<button class="btn primary" type="button" data-pv-action="apply" ${(pv.applying || !ops.length) ? 'disabled' : ''}>${pv.applying ? '应用中…' : '应用变更'}</button>`}
        ${applied ? '' : `<button class="btn ghost" type="button" data-pv-action="discard" ${pv.applying ? 'disabled' : ''}>放弃</button>`}
        <button class="btn ghost" type="button" data-pv-action="close">${applied ? '关闭' : '取消'}</button>
      </div>`;
  }

  async function applyChangePreview() {
    const pv = state.preview;
    if (!pv.regen || pv.applying) return;
    pv.applying = true;
    pv.error = '';
    renderPreviewPanel();
    try {
      const res = await api(`/api/local-regens/${pv.regen.id}/apply`, { method: 'POST' });
      pv.applying = false;
      pv.applied = res;
      if (res.regen) pv.regen = res.regen;
      await refreshAfterChange({ layout: true });
      renderPreviewPanel();
      const c = res.counts || {};
      toast(`已应用变更：新增 ${c.add || 0}、修改 ${c.update || 0}、删除 ${c.delete || 0}（已自动保存版本快照，Ctrl+Z 可撤销）`);
    } catch (err) {
      pv.applying = false;
      pv.error = (err && err.message) || String(err);
      renderPreviewPanel();
      toast(pv.error, 'error');
    }
  }

  async function discardChangePreview() {
    const pv = state.preview;
    if (!pv.regen || pv.applying) return;
    if (pv.applied) { closePreviewPanel(); return; }
    try {
      await api(`/api/local-regens/${pv.regen.id}`, { method: 'DELETE' });
      toast('已放弃变更提案（脑图未修改）');
      closePreviewPanel();
    } catch (err) { toast(err.message, 'error'); }
  }

  async function runLocalRegen(kind, target, instruction = '') {
    const mapId = state.currentMapId;
    if (!mapId) return;
    setBusy(true, '正在生成变更提案…');
    try {
      const regen = await api(`/api/maps/${mapId}/local-regen`, { method: 'POST', body: { kind, target, instruction } });
      if (regen.status === 'failed') { toast(`生成变更提案失败：${regen.error || '模型调用失败'}`, 'error'); return; }
      openChangePreview(regen);
    } catch (err) { toast(err.message, 'error'); }
    finally { setBusy(false); }
  }

  function promptLocalRegen(kind, target, label) {
    const titles = { concept_explain: '重新生成解释', concept_prereqs: '补充前置知识', group: '整理分组' };
    const hints = {
      concept_explain: '模型会给出一个新的解释作为变更提案；在右侧「变更预览」里确认后才会改写脑图。',
      concept_prereqs: '模型会列出图中尚未出现的直接前置知识（新增概念与 requires 关系）；先预览再应用。',
      group: '模型会建议把组外相关概念并入、把不合适的成员移出，以及分组名是否更准确；先预览再应用。',
    };
    openDialog({
      title: `${titles[kind] || '局部重生成'}：${label}`,
      html: `<p class="field-hint">${esc(hints[kind] || '')}</p>`,
      fields: [{ key: 'instruction', label: '补充要求（可选）', type: 'textarea', placeholder: '例如：更通俗、加入生活例子、只补充最直接的前置…' }],
      confirmText: '生成变更提案',
      onConfirm: (v, h) => {
        const instruction = (v.instruction || '').trim();
        h.close();
        runLocalRegen(kind, target, instruction);
      },
    });
  }

  /* ================================================================ 保存（Ctrl+S） */

  function saveCurrent() {
    if (!state.currentMapId) { toast('还没有打开的脑图', 'error'); return; }
    savePositions();
    toast('已保存当前脑图的布局位置（写入本地存档）');
  }

  /* ================================================================ 事件绑定 */

  function handleEscape() {
    if (!$('#dialog-modal').classList.contains('hidden')) { closeDialog(); return; }
    if (!$('#merge-modal').classList.contains('hidden')) { closeMergeModal(); return; }
    if (!$('#doclib-modal').classList.contains('hidden')) { closeDoclib(); return; }
    if (!$('#settings-modal').classList.contains('hidden')) { closeSettingsModal(); return; }
    if (!$('#import-modal').classList.contains('hidden')) { closeImportModal(); return; }
    if (!$('#progress-modal').classList.contains('hidden')) { hideProgressModal(); return; }
    if (!$('#review-view').classList.contains('hidden')) { closeReview(); return; }
    if (state.overviewOpen) { closeOverview(); return; }
    if (state.panelMode === 'ai' && !$('#ai-panel').classList.contains('hidden')) { closeAiPanel(); return; }
    if (state.panelMode === 'preview' && !$('#preview-panel').classList.contains('hidden')) { closePreviewPanel(); return; }
    if (state.view.focus) { exitFocus(); return; }
    if (!$('#search-results').classList.contains('hidden')) { closeSearchResults(); return; }
    if (state.editMode) { setEditMode(false); return; }
    if (state.view.stack.length) { viewBack(); return; }
    clearSelection();
  }

  function bindEvents() {
    // 顶栏 / 侧栏
    $('#btn-new-folder').addEventListener('click', () => promptNewFolder(null));
    $('#btn-new-map').addEventListener('click', createNewMap);
    $('#btn-doclib').addEventListener('click', openDoclib);

    $('#btn-settings').addEventListener('click', openSettingsModal);
    $('#settings-close').addEventListener('click', closeSettingsModal);
    $('#settings-cancel').addEventListener('click', closeSettingsModal);
    $('#settings-save').addEventListener('click', saveSettings);
    $('#settings-modal').addEventListener('click', (evt) => { if (evt.target.id === 'settings-modal') closeSettingsModal(); });
    $('#tree-root').addEventListener('click', async (evt) => {
      const t = evt.target.closest('[data-open-map],[data-map-overview],[data-map-rename],[data-map-delete],[data-toggle-folder],[data-new-folder],[data-rename-folder],[data-delete-folder]');
      if (!t) return;
      if (t.dataset.openMap) { await openMap(Number(t.dataset.openMap)); return; }
      if (t.dataset.mapOverview) { await openOverview(Number(t.dataset.mapOverview)); return; }
      if (t.dataset.mapRename) {
        const m = state.tree.maps.find((x) => x.id === Number(t.dataset.mapRename));
        if (m) openMapEditDialog(m);
        return;
      }
      if (t.dataset.mapDelete) { await requestDeleteMap(Number(t.dataset.mapDelete)); return; }
      if (t.dataset.toggleFolder) {
        const id = Number(t.dataset.toggleFolder);
        if (state.collapse.has(id)) state.collapse.delete(id);
        else state.collapse.add(id);
        renderTree();
        return;
      }
      if (t.dataset.newFolder) { promptNewFolder(Number(t.dataset.newFolder)); return; }
      if (t.dataset.renameFolder) { promptRenameFolder(Number(t.dataset.renameFolder)); return; }
      if (t.dataset.deleteFolder) { requestDeleteFolder(Number(t.dataset.deleteFolder)); return; }
    });

    // 空态
    $('#empty-import').addEventListener('click', () => openImportModal({ mapId: state.currentMapId }));
    $('#empty-sample').addEventListener('click', importSample);
    $('#empty-newmap').addEventListener('click', () => {
      if (state.currentMapId && state.mapInfo) openOverview(state.currentMapId);
      else createNewMap();
    });

    // 画布工具
    $('#btn-edit-toggle').addEventListener('click', () => setEditMode(!state.editMode));
    $('#btn-undo').addEventListener('click', doUndo);
    $('#btn-redo').addEventListener('click', doRedo);
    $('#edit-new-concept').addEventListener('click', () => openCreateConceptDialog({}));
    $('#edit-new-relation').addEventListener('click', openCreateRelationDialog);
    $('#group-new').addEventListener('click', openNewGroupDialog);
    $('#group-list').addEventListener('click', (evt) => {
      const reg = evt.target.closest('[data-group-regen]');
      if (reg) {
        const g = (state.graph.groups || []).find((x) => x.id === Number(reg.dataset.groupRegen));
        if (g) promptLocalRegen('group', { group_id: g.id }, g.name);
        return;
      }
      const ren = evt.target.closest('[data-group-rename]');
      if (ren) { renameGroupDialog(Number(ren.dataset.groupRename)); return; }
      const del = evt.target.closest('[data-group-delete]');
      if (del) { requestDeleteGroup(Number(del.dataset.groupDelete)); }
    });
    $('#btn-ai').addEventListener('click', () => openAiPanel());
    $('#btn-overview').addEventListener('click', () => openOverview(state.currentMapId));
    $('#btn-merge').addEventListener('click', openMergeModal);
    $('#btn-versions').addEventListener('click', () => openVersionsDialog());
    $('#btn-nav-back').addEventListener('click', () => viewBack());
    const detailBackBtn = $('#detail-back');
    if (detailBackBtn) detailBackBtn.addEventListener('click', () => viewBack());
    $('#btn-focus').addEventListener('click', () => focusOnSelected());
    $('#btn-fold').addEventListener('click', () => toggleFold());
    $('#btn-hide-known').addEventListener('click', () => toggleHideKnown());
    $('#btn-exit-focus').addEventListener('click', () => exitFocus());
    $('#btn-relayout').addEventListener('click', () => {
      if (!state.graph.nodes.length) return;
      renderGraph({ layout: true });
      if (state.cy) state.cy.animate({ fit: { padding: 56 }, duration: 260 });
    });
    $('#btn-fit').addEventListener('click', () => { if (state.cy) state.cy.animate({ fit: { padding: 56 }, duration: 240 }); });
    $('#btn-zoom-in').addEventListener('click', () => {
      const cy = state.cy; if (!cy) return;
      zoomTargetBy(1.25, { x: cy.width() / 2, y: cy.height() / 2 });
    });
    $('#btn-zoom-out').addEventListener('click', () => {
      const cy = state.cy; if (!cy) return;
      zoomTargetBy(1 / 1.25, { x: cy.width() / 2, y: cy.height() / 2 });
    });

    // 详情面板
    $('#detail-content').addEventListener('click', async (evt) => {
      const actionBtn = evt.target.closest('[data-action]');
      if (actionBtn) {
        const action = actionBtn.dataset.action;
        const sel = state.selected;
        if (action === 'show-chain') { const edge = currentEdge(); if (edge) loadThoughtChain(edge, false); return; }
        if (action === 'show-causal') { const edge = currentEdge(); if (edge) loadCausalAnalysis(edge, false); return; }
        if (action === 'regen-chain') { const edge = currentEdge(); if (edge) loadThoughtChain(edge, true); return; }
        if (action === 'regen-causal') { const edge = currentEdge(); if (edge) loadCausalAnalysis(edge, true); return; }
        if (action === 'save-concept' && sel && sel.kind === 'node') { await saveConceptEdit(sel.id); return; }
        if (action === 'delete-concept' && sel && sel.kind === 'node') { const c = nodeById(sel.id); if (c) await requestDeleteConcept(sel.id, c.name); return; }
        if (action === 'duplicate-node') { copyNode(); return; }
        if (action === 'focus-path') { focusOnSelected(); return; }
        if (action === 'fold-toggle') { toggleFold(); return; }
        if (action === 'exit-focus') { exitFocus(); return; }
        if (action === 'merge-entity') { await openMergeEntityDialog(); return; }
        if (action === 'split-entity') { await openSplitEntityDialog(state.conceptDetail); return; }
        if (action === 'save-relation' && sel && sel.kind === 'edge') { await saveRelationEdit(sel.id); return; }
        if (action === 'delete-relation' && sel && sel.kind === 'edge') { await requestDeleteRelation(sel.id); return; }
        if ((action === 'regen-explain' || action === 'regen-prereqs') && sel && sel.kind === 'node') {
          const c = (state.conceptDetail && state.conceptDetail.id === sel.id) ? state.conceptDetail : nodeById(sel.id);
          const cname = c ? c.name : `概念 #${sel.id}`;
          if (action === 'regen-explain') promptLocalRegen('concept_explain', { concept_id: sel.id }, cname);
          else promptLocalRegen('concept_prereqs', { concept_id: sel.id }, cname);
          return;
        }
        if (action === 'reset-curve' && sel && sel.kind === 'edge') {
          try {
            await patchRelationCurve(sel.id, null);
            const rel = await api(`/api/relations/${sel.id}`);
            state.relDetail = { ...rel, source: edgeById(sel.id) ? edgeById(sel.id).source : rel.source, target: edgeById(sel.id) ? edgeById(sel.id).target : rel.target };
            openDetail(renderRelationDetail(state.relDetail));
            toast('已恢复自动排线弧度（Ctrl+Z 可撤销）');
          } catch (err) { toast(err.message, 'error'); }
          return;
        }
        return;
      }
      const nodeEl = evt.target.closest('[data-node-id]');
      if (nodeEl && nodeEl.dataset.nodeId) { selectNode(Number(nodeEl.dataset.nodeId), { focus: true }); return; }
      const relEl = evt.target.closest('[data-relation-id]');
      if (relEl) selectEdge(Number(relEl.dataset.relationId), { focus: true });
    });

    // 变更预览面板
    $('#preview-panel').addEventListener('click', async (evt) => {
      const btn = evt.target.closest('[data-pv-action]');
      if (!btn) return;
      const act = btn.dataset.pvAction;
      if (act === 'close') { closePreviewPanel(); return; }
      if (act === 'apply') { await applyChangePreview(); return; }
      if (act === 'discard') { await discardChangePreview(); }
    });

    // 简介页
    $('#overview-view').addEventListener('click', async (evt) => {
      if (evt.target.closest('#overview-back')) { closeOverview(); return; }
      if (evt.target.closest('#overview-import')) { openImportModal({ mapId: state.currentMapId, fromOverview: true }); return; }
      if (evt.target.closest('#overview-merge')) { openMergeModal(); return; }
      if (evt.target.closest('#overview-regenerate')) { requestRegenerate(); return; }
      if (evt.target.closest('#overview-edit')) { overviewEditDialog(); return; }
      if (evt.target.closest('#overview-change-type')) { overviewChangeTypeDialog(); return; }
      if (evt.target.closest('#overview-edit-learner')) { overviewEditLearnerDialog(); return; }
      if (evt.target.closest('#overview-delete')) { if (state.currentMapId) requestDeleteMap(state.currentMapId); return; }
      if (evt.target.closest('#overview-save-version')) { saveVersionDialog(); return; }
      const vr = evt.target.closest('[data-ver-restore]');
      if (vr) { restoreVersionFlow(Number(vr.dataset.verRestore)); return; }
      const vd = evt.target.closest('[data-ver-delete]');
      if (vd) { deleteVersionFlow(Number(vd.dataset.verDelete)); return; }
      if (evt.target.closest('#overview-undo')) { doUndo(); return; }
      if (evt.target.closest('#overview-redo')) { doRedo(); return; }
      const rm = evt.target.closest('[data-remove-doc]');
      if (rm) { requestRemoveDoc(Number(rm.dataset.removeDoc)); return; }
      const iv = evt.target.closest('[data-import-view]');
      if (iv) { viewImport(Number(iv.dataset.importView), iv.dataset.importMode || null); return; }
      const ir = evt.target.closest('[data-import-resume]');
      if (ir) { resumeImport(Number(ir.dataset.importResume)); return; }
      const it = evt.target.closest('[data-import-retry]');
      if (it) { retryImport(Number(it.dataset.importRetry)); }
    });

    // 审阅页
    $('#review-view').addEventListener('change', onReviewChange);
    $('#review-view').addEventListener('click', onReviewSuggestionClick);
    $('#review-confirm').addEventListener('click', confirmReview);
    $('#review-discard').addEventListener('click', discardReview);
    $('#review-back').addEventListener('click', closeReview);
    $('#review-retry').addEventListener('click', retryFromReview);
    $('#review-resume').addEventListener('click', resumeFromReview);

    // 导入弹窗
    $('#btn-import')?.addEventListener('click', () => openImportModal());
    $('#import-submit').addEventListener('click', submitImport);
    $('#import-cancel').addEventListener('click', closeImportModal);
    $('#modal-close').addEventListener('click', closeImportModal);
    $('#import-modal').addEventListener('click', (evt) => { if (evt.target.id === 'import-modal') closeImportModal(); });
    document.querySelectorAll('input[name="import-dest"]').forEach((el) => el.addEventListener('change', syncImportDestUi));
    $('#import-reasoning').addEventListener('click', (evt) => {
      onReasoningClick(evt, state.caps.data, (lv) => { state.importReasoning = lv; refreshImportReasoning(); });
    });

    // 进度弹窗
    $('#progress-close').addEventListener('click', hideProgressModal);
    $('#progress-hide').addEventListener('click', hideProgressModal);
    $('#progress-resume').addEventListener('click', () => { if (state.progress.id) resumeImport(state.progress.id); });
    $('#progress-retry').addEventListener('click', () => { if (state.progress.id) retryImport(state.progress.id); });
    $('#progress-review').addEventListener('click', () => {
      const id = state.progress.id;
      if (!id) return;
      $('#progress-modal').classList.add('hidden');
      viewImport(id, 'review');
    });
    $('#progress-discard').addEventListener('click', () => {
      const id = state.progress.id;
      if (!id) return;
      requestDiscardImport(id, {
        onDone: () => { if (state.currentMapId) refreshAfterChange().catch(() => {}); },
      });
    });
    $('#progress-add-cost').addEventListener('click', () => promptAddLimit('cost'));
    $('#progress-add-nodes').addEventListener('click', () => promptAddLimit('nodes'));
    $('#progress-stop').addEventListener('click', requestStopLimit);
    $('#progress-confirm-type').addEventListener('click', confirmTypeFromProgress);
    $('#progress-modal').addEventListener('click', (evt) => {
      if (evt.target.id === 'progress-modal') hideProgressModal();
    });

    // 合并弹窗
    $('#merge-close').addEventListener('click', closeMergeModal);
    $('#merge-cancel').addEventListener('click', closeMergeModal);
    $('#merge-modal').addEventListener('click', (evt) => { if (evt.target.id === 'merge-modal') closeMergeModal(); });
    $('#merge-preview-btn').addEventListener('click', runMergePreview);
    $('#merge-apply-btn').addEventListener('click', applyMerge);
    $('#merge-result').addEventListener('change', (evt) => {
      const input = evt.target.closest('[data-cand-key]');
      if (!input || !state.merge) return;
      const key = input.dataset.candKey;
      if (input.checked) state.merge.selected.add(key);
      else state.merge.selected.delete(key);
      const label = input.closest('.merge-cand');
      if (label) label.classList.toggle('on', input.checked);
      updateMergeApplyBtn();
    });

    // 文档库
    $('#doclib-close').addEventListener('click', closeDoclib);
    $('#doclib-modal').addEventListener('click', (evt) => { if (evt.target.id === 'doclib-modal') closeDoclib(); });
    $('#doclib-tabs').addEventListener('click', (evt) => {
      const tab = evt.target.closest('[data-doc-filter]');
      if (!tab) return;
      state.doclib.filter = tab.dataset.docFilter;
      renderDoclib();
    });
    $('#doclib-list').addEventListener('click', (evt) => {
      const item = evt.target.closest('[data-doc-id]');
      if (!item) return;
      const id = Number(item.dataset.docId);
      state.doclib.selectedId = id;
      state.doclib.detail = null;
      renderDoclib();
      loadDocDetail(id);
    });
    $('#doclib-detail').addEventListener('click', async (evt) => {
      const goto = evt.target.closest('[data-goto-map]');
      if (goto) { const id = Number(goto.dataset.gotoMap); closeDoclib(); await openMap(id); return; }
      const rev = evt.target.closest('[data-doc-review]');
      if (rev) { const id = Number(rev.dataset.docReview); closeDoclib(); await openReview(id); return; }
      const prog = evt.target.closest('[data-doc-progress]');
      if (prog) { const id = Number(prog.dataset.docProgress); closeDoclib(); await viewImport(id, 'progress'); return; }
      const res = evt.target.closest('[data-doc-resume]');
      if (res) { const id = Number(res.dataset.docResume); closeDoclib(); await resumeImport(id); return; }
      if (evt.target.closest('#doc-import-submit')) { await submitDocImport(); return; }
      if (evt.target.closest('#doc-delete')) { if (state.doclib.selectedId) await requestDeleteDoc(state.doclib.selectedId); }
    });

    // 通用对话框
    $('#dialog-body').addEventListener('click', async (evt) => {
      if (evt.target.closest('#ver-save-btn')) {
        const input = $('#ver-new-label');
        const label = input ? input.value.trim() : '';
        try {
          await api(`/api/maps/${state.currentMapId}/versions`, { method: 'POST', body: { label } });
          if (input) input.value = '';
          toast('已保存当前版本');
          await refreshVersionsUi();
        } catch (err) { toast(err.message, 'error'); }
        return;
      }
      const vr = evt.target.closest('[data-ver-restore]');
      if (vr) { const id = Number(vr.dataset.verRestore); closeDialog(); await restoreVersionFlow(id); return; }
      const vd = evt.target.closest('[data-ver-delete]');
      if (vd) { const id = Number(vd.dataset.verDelete); closeDialog(); await deleteVersionFlow(id); }
    });
    $('#dialog-fields').addEventListener('click', (evt) => {
      if (!evt.target.closest('#regen-reasoning')) return;
      onReasoningClick(evt, state.caps.data, (lv) => {
        state.regenReasoning = lv;
        const el = document.getElementById('regen-reasoning');
        if (el) el.innerHTML = reasoningSegHtml(state.regenReasoning, state.caps.data);
      });
    });
    $('#dialog-cancel').addEventListener('click', closeDialog);
    $('#dialog-x').addEventListener('click', closeDialog);
    $('#dialog-confirm').addEventListener('click', confirmDialog);
    $('#dialog-modal').addEventListener('click', (evt) => { if (evt.target.id === 'dialog-modal') closeDialog(); });
    $('#dialog-modal').addEventListener('keydown', (evt) => {
      if (evt.key === 'Enter' && evt.target && evt.target.tagName !== 'TEXTAREA') {
        evt.preventDefault();
        confirmDialog();
      }
    });

    // 全局键盘：编辑、撤销重做、剪贴板、视角移动、搜索
    document.addEventListener('keydown', (evt) => {
      const t = evt.target;
      const tag = (t && t.tagName ? t.tagName : '').toLowerCase();
      const typing = tag === 'input' || tag === 'textarea' || tag === 'select' || (t && t.isContentEditable);
      if (evt.key === 'Escape') {
        if (typing && t && t.closest && !t.closest('#dialog-modal') && !t.closest('#import-modal') && !t.closest('#merge-modal') && !t.closest('#settings-modal')) {
          if (t.blur) t.blur();
          return;
        }
        handleEscape();
        return;
      }
      if (typing) return;
      if (modalOpen()) return;
      if (evt.altKey && evt.key === 'ArrowLeft') {
        evt.preventDefault();
        if (!overlayOpen()) viewBack();
        return;
      }
      const key = evt.key.length === 1 ? evt.key.toLowerCase() : evt.key;
      const mod = evt.ctrlKey || evt.metaKey;
      if (mod) {
        if (key === 'z') { evt.preventDefault(); if (evt.shiftKey) doRedo(); else doUndo(); return; }
        if (key === 'y') { evt.preventDefault(); doRedo(); return; }
        if (key === 's') { evt.preventDefault(); saveCurrent(); return; }
        if (key === 'k') { evt.preventDefault(); focusSearch(); return; }
        if (key === 'c' && evt.shiftKey) { evt.preventDefault(); copyNode(); return; }
        if (key === 'v') { evt.preventDefault(); pasteClipboard(); return; }
        if (key === 'x') { evt.preventDefault(); cutConcept(); return; }
        return;
      }
      if (key === '/') { evt.preventDefault(); focusSearch(); return; }
      if (key === 'z') {
        evt.preventDefault();
        // 审阅 / 简介 / 弹窗 / AI 面板打开时不响应 Z，避免对看不见的底层选中关系发请求
        if (overlayOpen() || state.panelMode === 'ai' || state.panelMode === 'preview') return;
        const edge = currentEdge();
        if (!edge) { toast('先选中一条关系，再按 Z 生成思维链', 'error'); return; }
        loadThoughtChain(edge, false);
        return;
      }
      if (key === 'e') { evt.preventDefault(); setEditMode(!state.editMode); return; }
      if (key === 'w' || key === 'a' || key === 's' || key === 'd') {
        if (overlayOpen() || !state.cy || !state.currentMapId) return;
        evt.preventDefault();
        state.panKeys.add(key);
        startPanLoop();
        return;
      }
      if (key === 'Delete' || key === 'Backspace') {
        if (!state.editMode || overlayOpen()) return;
        const sel = state.selected;
        if (!sel) return;
        if (sel.kind === 'node') {
          const n = nodeById(sel.id);
          if (n) { evt.preventDefault(); requestDeleteConcept(sel.id, n.name); }
        } else if (sel.kind === 'edge') {
          evt.preventDefault();
          requestDeleteRelation(sel.id);
        }
      }
    });
    document.addEventListener('keyup', (evt) => {
      const key = evt.key.length === 1 ? evt.key.toLowerCase() : evt.key;
      state.panKeys.delete(key);
    });
    window.addEventListener('blur', () => state.panKeys.clear());

    bindAiPanelEvents();
    bindCurveHandle();
    bindSearchEvents();
  }

  function bindSearchEvents() {
    const input = $('#graph-search');
    const list = $('#search-results');
    input.addEventListener('input', updateSearch);
    input.addEventListener('focus', () => {
      if (input.value.trim() && state.search.results.length) {
        state.search.active = 0;
        renderSearchResults();
      }
    });
    input.addEventListener('keydown', (evt) => {
      const results = state.search.results;
      const max = Math.min(results.length, 9);
      if (evt.key === 'ArrowDown') {
        if (!max) return;
        evt.preventDefault();
        state.search.active = (state.search.active + 1) % max;
        renderSearchResults();
      } else if (evt.key === 'ArrowUp') {
        if (!max) return;
        evt.preventDefault();
        state.search.active = (state.search.active - 1 + max) % max;
        renderSearchResults();
      } else if (evt.key === 'Enter') {
        if (!results.length) return;
        evt.preventDefault();
        const idx = state.search.active >= 0 ? Math.min(state.search.active, results.length - 1) : 0;
        chooseSearchResult(results[idx].node.id);
      } else if (evt.key === 'Escape') {
        evt.preventDefault();
        evt.stopPropagation();
        clearSearch();
      }
    });
    $('#search-clear').addEventListener('click', () => {
      clearSearch({ keepFocus: true });
      input.focus();
    });
    list.addEventListener('mousedown', (evt) => {
      const item = evt.target.closest('[data-search-id]');
      if (!item) return;
      evt.preventDefault();
      chooseSearchResult(Number(item.dataset.searchId));
    });
    list.addEventListener('mousemove', (evt) => {
      const item = evt.target.closest('[data-search-id]');
      if (!item) return;
      const idx = [...list.querySelectorAll('[data-search-id]')].indexOf(item);
      if (idx >= 0 && idx !== state.search.active) {
        state.search.active = idx;
        list.querySelectorAll('[data-search-id]').forEach((li, i) => li.classList.toggle('active', i === idx));
      }
    });
    document.addEventListener('mousedown', (evt) => {
      if (!evt.target.closest || !evt.target.closest('.search-box')) closeSearchResults();
    });
  }

  /* ================================================================ 初始化 */

  async function init() {
    bindEvents();
    bindCyContainerEvents();
    initMathRendering();
    try {
      const [status, meta] = await Promise.all([api('/api/status'), api('/api/meta'), loadLayoutConfig()]);
      state.status = status;
      state.meta = meta;
      renderStatus();
      renderLegend();
    } catch (err) {
      toast(err.message, 'error');
    }
    try {
      await Promise.all([loadTree(), loadDocs()]);
    } catch (err) {
      toast(`读取脑图列表失败：${err.message}`, 'error');
    }
    let wanted = null;
    try { wanted = Number(localStorage.getItem(CUR_MAP_KEY)) || null; } catch { /* 忽略 */ }
    const maps = state.tree.maps || [];
    const target = (wanted && maps.find((m) => m.id === wanted)) || maps[0] || null;
    if (target) {
      await openMap(target.id);
    } else {
      state.currentMapId = null;
      updateGraphChrome();
      renderEmptyState();
    }
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
  else init();
})();
