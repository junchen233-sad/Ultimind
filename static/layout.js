/* Ultimind 网状脑图布局引擎：纯函数、无 DOM 依赖（浏览器挂到 window.UltimindLayout，Node 里可直接 require 做测试）。
 *
 * 设计目标：
 *   1. 入口枢纽：按加权度数选出全图入口（高频枢纽），它所在的分组摆在正中；
 *   2. 局部分组：Louvain 模块度社区发现（可被 layout.config.json 的 groups 显式覆盖），
 *      每组是一个「岛」，内部以组内枢纽为中心做径向树布局，保证不重叠；
 *   3. 岛间摆放：按跨组联系强度从入口岛向外贪心落位 + 压实，岛与岛不重叠；
 *   4. 跨组关系：直接画真实连线（v0.7 起取消旧「传送门」标记）；crossEdgeIds 供前端区分跨组边。
 *   5. 小概念（display='small'）：不参与聚类 / 主干 / 分层，统一由 attachSmallNodes 贴着引用者
 *      右侧摆放并避让已有节点；已拖动（钉住坐标）的小概念保持原位。
 *
 * 返回结构：
 *   {
 *     entry, clusters: [{id, name, hub, hubName, nodeIds, color, rect}],
 *     nodes: { [id]: {x, y, clusterId, role, layer, nodeKind, boundary} },
 *     crossEdgeIds: [rid...],
 *     warnings: [string...]
 *   }
 */
(function (root, factory) {
  if (typeof module === 'object' && module.exports) module.exports = factory();
  else root.UltimindLayout = factory();
})(typeof self !== 'undefined' ? self : this, function () {
  'use strict';

  const NODE_HEIGHT = 34;

  const DEFAULTS = {
    gamma: 1.0,               // Louvain 分辨率：越大分组越多越细
    entry: null,              // 入口概念名或 id；null = 自动取加权度数最高
    groups: null,             // 显式分组 [{name, hub?, nodes:[概念名或 id...]}]；null = 自动社区发现
    clusterNames: {},         // 覆盖分组标题，key 为组内枢纽概念名（或“游离概念”）
    ringRadius: 96,           // 组内第一圈半径
    ringStep: 76,             // 每深一层增加的半径
    maxDepth: 2,              // 组内径向树最多展开到第几圈（更深的节点挂到第 2 圈，避免长链把岛拉长）
    nodeGapX: 18,             // 同组节点水平最小间距
    nodeGapY: 14,             // 同组节点垂直最小间距
    clusterPadding: 30,       // 分组容器内边距（需与前端 compound padding 一致）
    clusterGap: 46,           // 分组容器之间的最小间距
    structuralWeight: 1.3,    // 结构性关系（上下位/组成/因果/推导/制度）在聚类里的权重
    // ---- 课程图 course-flow ----
    courseLayerGap: 124,      // 主干层间距（纵向）
    courseNodeGapX: 34,       // 同层主干节点水平间距
    courseBranchGap: 74,      // 侧枝第一列离主干中轴的水平距离（从主干最大半宽起算）
    courseBranchDepthGap: 44, // 侧枝相邻两列之间的水平间距
    courseBranchGapY: 18,     // 侧枝同列节点垂直间距
    courseMinAspect: 1.8,     // 课程图目标高宽比（高/宽）
    // ---- 问题图 question-dag ----
    questionLayerGap: 132,    // 层间距（纵向）
    questionNodeGapX: 34,     // 同层节点水平间距
    questionAnswerGap: 84,    // 答案节点与问题节点的水平间距
    questionBlockGap: 96,     // 多个小问组纵向堆叠时的组间距
  };

  // 分组配色：line 用于边框/标题/枢纽，fill 用于分组容器与枢纽节点底色
  const PALETTE = [
    { line: '#3f6ea8', fill: '#ecf2fa' },
    { line: '#b86a3c', fill: '#faf0e6' },
    { line: '#3e8a72', fill: '#e9f4ef' },
    { line: '#8060ad', fill: '#f2eef9' },
    { line: '#a9842c', fill: '#f9f2e1' },
    { line: '#b2567a', fill: '#f9ecf1' },
    { line: '#3f8a9e', fill: '#e9f3f6' },
    { line: '#72864a', fill: '#f1f4e7' },
    { line: '#a35a4e', fill: '#f9eeeb' },
    { line: '#5f7191', fill: '#eef1f5' },
  ];
  const ISOLATED_COLOR = { line: '#9a958a', fill: '#f3f1ea' };

  const STRUCTURAL_TYPES = { part_of: 1, is_a: 1, causal: 1, derives: 1, institutional: 1 };

  /* ---------------------------------------------------------------- 工具 */

  // 节点宽度：短标题（≤20 字）尽量一行放下；更长的标题在 186px 内换行（两行 26 字以内不会溢出 34px 高度）
  const NODE_MAX_W = 186;
  function nodeWidth(name) {
    const units = [...String(name ?? '')].reduce((acc, ch) => acc + (/[\u0000-\u00ff]/.test(ch) ? 0.56 : 1), 0);
    return Math.round(Math.min(NODE_MAX_W, Math.max(50, units * 12.0 + 20)));
  }

  function mergeConfig(userConfig) {
    const cfg = Object.assign({}, DEFAULTS);
    if (userConfig && typeof userConfig === 'object') {
      Object.keys(userConfig).forEach((k) => {
        if (userConfig[k] !== undefined && userConfig[k] !== null) cfg[k] = userConfig[k];
      });
    }
    if (!Array.isArray(cfg.groups) || !cfg.groups.length) cfg.groups = null;
    if (!cfg.clusterNames || typeof cfg.clusterNames !== 'object') cfg.clusterNames = {};
    return cfg;
  }

  /* ---------------------------------------------------------------- Louvain 社区发现 */

  function louvain(nodeIds, adj, gamma) {
    const sorted0 = nodeIds.slice().sort((a, b) => (a < b ? -1 : a > b ? 1 : 0));
    let G = new Map();
    sorted0.forEach((u) => {
      const row = new Map();
      const nbrs = adj.get(u);
      if (nbrs) nbrs.forEach((w, v) => { if (v !== u) row.set(v, w); });
      G.set(u, row);
    });
    let member = new Map(sorted0.map((u) => [u, u]));

    for (let level = 0; level < 40; level += 1) {
      const cur = [...G.keys()].sort((a, b) => (a < b ? -1 : a > b ? 1 : 0));
      const kdeg = new Map();
      let m2 = 0;
      cur.forEach((u) => {
        let s = 0;
        G.get(u).forEach((w) => { s += w; });
        kdeg.set(u, s);
        m2 += s;
      });
      if (m2 <= 0) break;

      const comm = new Map(cur.map((u) => [u, u]));
      const tot = new Map(kdeg);
      let improved = true;
      let passes = 0;
      while (improved && passes < 100) {
        improved = false;
        passes += 1;
        for (const u of cur) {
          const cu = comm.get(u);
          const ku = kdeg.get(u);
          tot.set(cu, tot.get(cu) - ku);
          const gu = G.get(u);
          const neigh = new Map();
          gu.forEach((w, v) => {
            if (v === u) return;
            const c = comm.get(v);
            neigh.set(c, (neigh.get(c) || 0) + w);
          });
          let best = cu;
          let bestGain = (neigh.get(cu) || 0) - (gamma * ku * tot.get(cu)) / m2;
          neigh.forEach((w, c) => {
            if (c === cu) return;
            const gain = w - (gamma * ku * tot.get(c)) / m2;
            if (gain > bestGain + 1e-9) { bestGain = gain; best = c; }
          });
          comm.set(u, best);
          tot.set(best, tot.get(best) + ku);
          if (best !== cu) improved = true;
        }
      }
      const uniq = [...new Set(comm.values())].sort((a, b) => (a < b ? -1 : a > b ? 1 : 0));
      const remap = new Map(uniq.map((c, i) => [c, i]));
      cur.forEach((u) => comm.set(u, remap.get(comm.get(u))));
      for (const [orig, curKey] of member) member.set(orig, comm.get(curKey));
      if (uniq.length === cur.length) break;

      const newG = new Map();
      for (let i = 0; i < uniq.length; i += 1) newG.set(i, new Map());
      for (const u of cur) {
        const cu = comm.get(u);
        const target = G.get(u);
        if (!target) continue;
        const row = newG.get(cu);
        target.forEach((w, v) => {
          const cv = comm.get(v);
          row.set(cv, (row.get(cv) || 0) + w);
        });
      }
      G = newG;
    }
    return member;
  }

  /* ---------------------------------------------------------------- 组内径向树布局 */

  /**
   * 在一个分组内以 hub 为根做 BFS 树 → 按叶子数分配角度 → 逐层定半径（有碰撞就外扩）。
   * 返回 { pos: Map(id -> {x,y}), minX, minY, maxX, maxY }，坐标以 hub 为原点。
   */
  function layoutCluster(cluster, nameOf, widthOf, adj, wdeg, cfg) {
    const members = new Set(cluster.nodeIds);
    const hub = cluster.hub;
    const children = new Map();
    for (const u of cluster.nodeIds) children.set(u, []);
    const depth = new Map([[hub, 0]]);
    const order = [hub];

    for (let qi = 0; qi < order.length; qi += 1) {
      const u = order[qi];
      const nbrs = [];
      const row = adj.get(u);
      if (row) {
        row.forEach((w, v) => { if (members.has(v) && !depth.has(v)) nbrs.push([v, w]); });
      }
      nbrs.sort((a, b) => (b[1] - a[1]) || (wdeg.get(b[0]) - wdeg.get(a[0])) || (a[0] - b[0]));
      for (const [v] of nbrs) {
        if (depth.has(v)) continue;
        depth.set(v, depth.get(u) + 1);
        children.get(u).push(v);
        order.push(v);
      }
    }
    // 理论上同组连通；若有落单节点（例如显式分组把不相连的概念放在一起），挂到枢纽下
    for (const u of cluster.nodeIds) {
      if (!depth.has(u)) {
        depth.set(u, 1);
        children.get(hub).push(u);
        order.push(u);
      }
    }
    // 限制树深：超过 maxDepth 的节点改挂到第 maxDepth-1 层的祖先下（放在最外圈），避免二度链把岛拉长
    const maxDepth = Math.max(1, Math.floor(cfg.maxDepth) || 2);
    const parentOf = new Map([[hub, null]]);
    for (const u of order) {
      if (u === hub) continue;
      for (const p of children.keys()) {
        if (children.get(p).includes(u)) { parentOf.set(u, p); break; }
      }
    }
    let reparented = false;
    for (const u of order) {
      if (u === hub || depth.get(u) <= maxDepth) continue;
      let a = parentOf.get(u);
      while (a !== null && a !== hub && depth.get(a) !== maxDepth - 1) a = parentOf.get(a);
      if (a === null) a = hub;
      parentOf.set(u, a);
      depth.set(u, maxDepth);
      reparented = true;
    }
    if (reparented) {
      for (const u of order) children.set(u, []);
      for (const u of order) {
        if (u === hub) continue;
        const p = parentOf.get(u);
        children.get(p === null ? hub : p).push(u);
      }
      // 子节点仍按「关系权重高、总度数高」优先，保证角度分配顺序稳定
      for (const u of order) {
        const ch = children.get(u);
        if (ch.length < 2) continue;
        const wOf = (v) => (adj.get(u) && adj.get(u).get(v)) || 0;
        ch.sort((a, b) => (wOf(b) - wOf(a)) || ((wdeg.get(b) || 0) - (wdeg.get(a) || 0)) || (a - b));
      }
    }

    const leaves = new Map();
    const countLeaves = (u) => {
      const ch = children.get(u);
      if (!ch.length) { leaves.set(u, 1); return 1; }
      let sum = 0;
      for (const c of ch) sum += countLeaves(c);
      leaves.set(u, sum);
      return sum;
    };
    countLeaves(hub);

    const angle = new Map();
    const assignSpan = (u, mid, span) => {
      angle.set(u, mid);
      const ch = children.get(u);
      if (!ch.length) return;
      let tot = 0;
      for (const c of ch) tot += leaves.get(c);
      let start = mid - span / 2;
      for (const c of ch) {
        const s = (span * leaves.get(c)) / tot;
        assignSpan(c, start + s / 2, s);
        start += s;
      }
    };
    const rootChildren = children.get(hub);
    let rootTot = 0;
    for (const c of rootChildren) rootTot += leaves.get(c);
    let cursor = -Math.PI / 2; // 从正上方开始顺时针分配
    for (const c of rootChildren) {
      const s = (Math.PI * 2 * leaves.get(c)) / rootTot;
      assignSpan(c, cursor + s / 2, s);
      cursor += s;
    }

    const byDepth = [];
    for (const u of order) {
      const d = depth.get(u);
      if (!byDepth[d]) byDepth[d] = [];
      byDepth[d].push(u);
    }

    const pos = new Map([[hub, { x: 0, y: 0 }]]);
    let prevR = 0;
    for (let d = 1; d < byDepth.length; d += 1) {
      const layer = byDepth[d];
      if (!layer || !layer.length) continue;
      let need = 0;
      for (const u of layer) need += widthOf(u) + cfg.nodeGapX;
      need /= Math.PI * 2;
      let r = Math.max(prevR + cfg.ringStep, need, cfg.ringRadius);
      let placed = false;
      for (let iter = 0; iter < 240; iter += 1) {
        const cand = layer.map((u) => ({
          u,
          x: r * Math.cos(angle.get(u)),
          y: r * Math.sin(angle.get(u)),
          w: widthOf(u),
        }));
        let clash = false;
        for (const c of cand) {
          for (const [v, p] of pos) {
            if (Math.abs(c.x - p.x) < (c.w + widthOf(v)) / 2 + cfg.nodeGapX
              && Math.abs(c.y - p.y) < NODE_HEIGHT + cfg.nodeGapY) { clash = true; break; }
          }
          if (clash) break;
          for (const o of cand) {
            if (o === c) continue;
            if (Math.abs(c.x - o.x) < (c.w + o.w) / 2 + cfg.nodeGapX
              && Math.abs(c.y - o.y) < NODE_HEIGHT + cfg.nodeGapY) { clash = true; break; }
          }
          if (clash) break;
        }
        if (!clash) {
          for (const c of cand) pos.set(c.u, { x: c.x, y: c.y });
          placed = true;
          break;
        }
        r += 8;
      }
      if (!placed) {
        for (const u of layer) pos.set(u, { x: r * Math.cos(angle.get(u)), y: r * Math.sin(angle.get(u)) });
      }
      prevR = r;
    }

    let minX = Infinity;
    let minY = Infinity;
    let maxX = -Infinity;
    let maxY = -Infinity;
    pos.forEach((p, u) => {
      const hw = widthOf(u) / 2;
      minX = Math.min(minX, p.x - hw);
      maxX = Math.max(maxX, p.x + hw);
      minY = Math.min(minY, p.y - NODE_HEIGHT / 2);
      maxY = Math.max(maxY, p.y + NODE_HEIGHT / 2);
    });
    return { pos, minX, minY, maxX, maxY };
  }

  /* ---------------------------------------------------------------- 入口与聚类 */

  function pickEntry(nodeIds, wdeg, deg, cfg, nameToId) {
    if (cfg.entry !== null && cfg.entry !== undefined && cfg.entry !== '') {
      const byName = nameToId.get(String(cfg.entry));
      if (byName !== undefined) return byName;
      const byId = Number(cfg.entry);
      if (Number.isFinite(byId) && nodeIds.includes(byId)) return byId;
    }
    let best = nodeIds[0];
    for (const u of nodeIds) {
      const a = wdeg.get(u) || 0;
      const b = wdeg.get(best) || 0;
      if (a > b + 1e-9 || (Math.abs(a - b) <= 1e-9 && (deg.get(u) || 0) > (deg.get(best) || 0))
        || (Math.abs(a - b) <= 1e-9 && (deg.get(u) || 0) === (deg.get(best) || 0) && u < best)) {
        best = u;
      }
    }
    return best;
  }

  function buildClusters(nodeIds, adj, cfg, nameToId, warnings, persistentGroups, pinnedIds) {
    const nodeSet = new Set(nodeIds);
    const pinnedSet = pinnedIds || new Set();
    const groups = []; // {name?, explicitNodeIds:Set, id}
    const assigned = new Set(pinnedSet);   // 钉住坐标的节点不参与自动聚类/显式分组

    // 1) 持久分组（用户在编辑模式里命名 / 移入移出的分组，来自 graph.groups + node.group_id）
    for (const g of persistentGroups || []) {
      if (!g || !Array.isArray(g.nodeIds)) continue;
      const ids = [];
      for (const u of g.nodeIds) {
        if (nodeSet.has(u) && !assigned.has(u)) { assigned.add(u); ids.push(u); }
      }
      if (!ids.length) continue;
      let hub;
      if (g.hub !== undefined && g.hub !== null && ids.includes(g.hub)) hub = g.hub;
      groups.push({ name: g.name ? String(g.name) : '', explicit: true, nodeIds: ids, hub, persistentId: g.id, pinned: false });
    }

    // 2) layout.config.json 的显式分组（只收留尚未被持久分组 / 钉住节点占用的概念）
    if (cfg.groups) {
      cfg.groups.forEach((g, gi) => {
        if (!g || !Array.isArray(g.nodes)) return;
        const ids = [];
        for (const raw of g.nodes) {
          let id = nameToId.get(String(raw).trim());
          if (id === undefined) {
            const n = Number(raw);
            if (Number.isInteger(n) && nodeIds.includes(n)) id = n;
          }
          if (id === undefined) { warnings.push(`显式分组「${g.name || gi}」里的概念「${raw}」不存在`); continue; }
          if (assigned.has(id)) continue;
          assigned.add(id);
          ids.push(id);
        }
        if (!ids.length) return;
        let hub;
        if (g.hub !== undefined && g.hub !== null) {
          hub = nameToId.get(String(g.hub).trim());
          if (hub === undefined) { const n = Number(g.hub); if (Number.isInteger(n)) hub = n; }
          if (hub === undefined || !ids.includes(hub)) hub = undefined;
        }
        groups.push({ name: g.name ? String(g.name) : '', explicit: true, nodeIds: ids, hub, persistentId: null, pinned: false });
      });
    }

    // 3) 钉住坐标的节点（手动新建 / 粘贴的同名节点）：各自成为固定位置的小岛，不参与自动分组
    for (const u of nodeIds) {
      if (!pinnedSet.has(u)) continue;
      if (groups.some((g) => g.nodeIds.includes(u))) continue;
      assigned.add(u);
      groups.push({ name: '未分组', explicit: true, nodeIds: [u], hub: u, persistentId: null, pinned: true });
    }

    const rest = nodeIds.filter((u) => !assigned.has(u));
    let restGroups = [];
    if (rest.length) {
      const louv = louvain(rest, adj, cfg.gamma);
      const bucket = new Map();
      rest.forEach((u) => {
        const c = louv.get(u);
        if (!bucket.has(c)) bucket.set(c, []);
        bucket.get(c).push(u);
      });
      restGroups = [...bucket.keys()].sort((a, b) => (a < b ? -1 : a > b ? 1 : 0)).map((c) => {
        const ids = bucket.get(c).sort((a, b) => a - b);
        return { name: '', explicit: false, nodeIds: ids, hub: undefined, persistentId: null, pinned: false };
      });
    }
    return groups.concat(restGroups);
  }

  /* ---------------------------------------------------------------- 岛间摆放 */

  function rectOverlap(a, b, gap) {
    return Math.abs(a.cx - b.cx) < (a.w + b.w) / 2 + gap && Math.abs(a.cy - b.cy) < (a.h + b.h) / 2 + gap;
  }

  function placeClusters(clusters, centerIdx, crossWeights, cfg) {
    const n = clusters.length;
    const placed = new Map(); // idx -> {cx, cy, w, h}
    const boxOf = (i) => clusters[i].box; // {w, h}
    // 钉住坐标的小岛（粘贴的同名节点 / 手动新建概念）预先固定在自己的坐标上，其余岛绕开它们摆放
    clusters.forEach((c, i) => {
      if (c.fixed) placed.set(i, { cx: c.fixed.x, cy: c.fixed.y, w: c.box.w, h: c.box.h });
    });
    const c0 = clusters[centerIdx];
    if (!placed.has(centerIdx)) placed.set(centerIdx, { cx: 0, cy: 0, w: c0.box.w, h: c0.box.h });
    const order = [];
    const remaining = new Set(
      Array.from({ length: n }, (_, i) => i).filter((i) => !placed.has(i))
    );

    while (remaining.size) {
      let pick = -1;
      let bestW = -1;
      for (const i of remaining) {
        let w = 0;
        placed.forEach((_, j) => { w += crossWeights.get(i * n + j) || 0; });
        const size = clusters[i].nodeIds.length;
        if (w > bestW + 1e-9 || (Math.abs(w - bestW) <= 1e-9 && pick >= 0
          && (size > clusters[pick].nodeIds.length || (size === clusters[pick].nodeIds.length && i < pick)))) {
          bestW = w;
          pick = i;
        }
      }
      remaining.delete(pick);
      order.push(pick);

      // 期望落点：已放置邻居的加权质心
      let sx = 0;
      let sy = 0;
      let sw = 0;
      placed.forEach((p, j) => {
        const w = crossWeights.get(pick * n + j) || 0;
        if (w > 0) { sx += p.cx * w; sy += p.cy * w; sw += w; }
      });
      const desired = sw > 0 ? { x: sx / sw, y: sy / sw } : { x: 0, y: 0 };
      const box = { w: clusters[pick].box.w, h: clusters[pick].box.h };
      const gap = cfg.clusterGap;

      let chosen = null;
      let bestCost = Infinity;
      const step = 16;
      for (let r = 0; r <= 3200; r += step) {
        const angleCount = r === 0 ? 1 : 24;
        for (let ai = 0; ai < angleCount; ai += 1) {
          const ang = (ai / angleCount) * Math.PI * 2;
          const cx = desired.x + r * Math.cos(ang);
          const cy = desired.y + r * Math.sin(ang);
          const cand = { cx, cy, w: box.w, h: box.h };
          let bad = false;
          for (const p of placed.values()) {
            if (rectOverlap(cand, p, gap)) { bad = true; break; }
          }
          if (bad) continue;
          const cost = r + 0.1 * Math.hypot(cx, cy);
          if (cost < bestCost - 1e-9) { bestCost = cost; chosen = cand; }
        }
        if (chosen && r > bestCost) break;
      }
      if (!chosen) chosen = { cx: desired.x + 4000, cy: desired.y, w: box.w, h: box.h };
      placed.set(pick, chosen);
    }

    // 压实：反复把非中心岛往邻居质心 / 原点方向轻推，碰到别的岛就停
    const ids = [...placed.keys()];
    for (let round = 0; round < 60; round += 1) {
      let moved = false;
      for (const i of ids) {
        if (i === centerIdx || clusters[i].fixed) continue;
        const cur = placed.get(i);
        let sx = 0;
        let sy = 0;
        let sw = 0;
        placed.forEach((p, j) => {
          if (j === i) return;
          const w = (crossWeights.get(i * n + j) || 0) + 0.15;
          sx += p.cx * w; sy += p.cy * w; sw += w;
        });
        const tx = sx / sw;
        const ty = sy / sw;
        const dx = tx - cur.cx;
        const dy = ty - cur.cy;
        const dist = Math.hypot(dx, dy);
        if (dist < 1) continue;
        const ux = dx / dist;
        const uy = dy / dist;
        let steps = Math.min(10, Math.floor(dist / 6));
        while (steps > 0) {
          const nx = cur.cx + ux * 6 * steps;
          const ny = cur.cy + uy * 6 * steps;
          const cand = { cx: nx, cy: ny, w: cur.w, h: cur.h };
          let bad = false;
          for (const [j, p] of placed) {
            if (j !== i && rectOverlap(cand, p, cfg.clusterGap)) { bad = true; break; }
          }
          if (!bad) { cur.cx = nx; cur.cy = ny; moved = true; break; }
          steps -= 1;
        }
      }
      if (!moved) break;
    }
    return placed;
  }

  /* ---------------------------------------------------------------- 通用小工具（新布局模式） */

  function meanOf(arr) {
    if (!arr.length) return 0;
    let s = 0;
    for (const v of arr) s += v;
    return s / arr.length;
  }

  function inferGraphType(graph) {
    const t = String((graph && graph.graph_type) || 'knowledge').toLowerCase();
    return (t === 'course' || t === 'question') ? t : 'knowledge';
  }

  /** 保留钉住节点的固定坐标；其余节点若与钉住节点重叠则水平推开（只动未钉住的节点）。 */
  function applyPinnedPositions(nodes, pinnedIds, nodeMeta, widthOf) {
    if (!pinnedIds || !pinnedIds.size) return;
    const GAPX = 24;
    const GAPY = 14;
    pinnedIds.forEach((u) => {
      const meta = nodeMeta.get(u);
      if (nodes[u] && meta) {
        nodes[u].x = Math.round(Number(meta.pos_x) * 10) / 10;
        nodes[u].y = Math.round(Number(meta.pos_y) * 10) / 10;
      }
    });
    const ids = Object.keys(nodes).map(Number).sort((a, b) => a - b);
    const pinned = ids.filter((u) => pinnedIds.has(u));
    for (let round = 0; round < 36; round += 1) {
      let moved = false;
      for (const p of pinned) {
        const a = nodes[p];
        const aw = widthOf(p);
        for (const q of ids) {
          if (pinnedIds.has(q)) continue;
          const b = nodes[q];
          const bw = widthOf(q);
          const dx = b.x - a.x;
          const dy = b.y - a.y;
          const ox = (aw + bw) / 2 + GAPX - Math.abs(dx);
          const oy = NODE_HEIGHT + GAPY - Math.abs(dy);
          if (ox > 0 && oy > 0) {
            const dir = dx === 0 ? (q > p ? 1 : -1) : (dx > 0 ? 1 : -1);
            b.x = Math.round((b.x + dir * ox) * 10) / 10;
            moved = true;
          }
        }
      }
      if (!moved) break;
    }
  }

  /**
   * 小概念（display='small'）出现节点：默认贴着引用它的概念右侧摆放并避让已有节点；
   * 已拖动的（pos_x/pos_y 有值）保持原位。anchor 优先取 auto_key 末尾的引用者 id，其次取相邻节点。
   */
  function attachSmallNodes(res, ctx, smallIds, allNodeIds) {
    if (!smallIds.length) return res;
    const nodeMeta = ctx.nodeMeta;
    const edges = ctx.rawEdges || ctx.edges;
    const widthOf = (id) => nodeWidth(ctx.nameOf.get(id));
    const SMALL_W = 26;
    const SMALL_H = 16;
    const SMALL_GAP = 6;
    const isSmall = new Set(smallIds);
    const rects = [];
    allNodeIds.forEach((u) => {
      if (isSmall.has(u)) return;
      const p = res.nodes[u];
      if (p) rects.push({ id: u, cx: p.x, cy: p.y, w: widthOf(u), h: NODE_HEIGHT });
    });

    const anchorOf = (u) => {
      const meta = nodeMeta.get(u) || {};
      const key = String(meta.auto_key || '');
      const m = key.match(/:(\d+)$/);
      if (m) {
        const c = Number(m[1]);
        if (c !== u && res.nodes[c]) return c;
      }
      for (const e of edges) {
        if (e.source === u && res.nodes[e.target] && !isSmall.has(e.target)) return e.target;
        if (e.target === u && res.nodes[e.source] && !isSmall.has(e.source)) return e.source;
      }
      const gid = meta.group_id;
      if (gid !== null && gid !== undefined) {
        const same = allNodeIds.filter((v) => {
          if (isSmall.has(v) || !res.nodes[v]) return false;
          const mm = nodeMeta.get(v) || {};
          return mm.group_id !== null && mm.group_id !== undefined && Number(mm.group_id) === Number(gid);
        }).sort((a, b) => a - b);
        if (same.length) return same[0];
      }
      const normals = allNodeIds.filter((v) => !isSmall.has(v) && res.nodes[v]).sort((a, b) => a - b);
      return normals.length ? normals[0] : null;
    };

    const overlaps = (r) => rects.some((q) => q.id !== r.id
      && Math.abs(q.cx - r.cx) < (q.w + r.w) / 2 + SMALL_GAP
      && Math.abs(q.cy - r.cy) < (q.h + r.h) / 2 + SMALL_GAP);

    const byAnchor = new Map();
    for (const u of smallIds.slice().sort((a, b) => a - b)) {
      const anchor = anchorOf(u);
      if (anchor === null || anchor === undefined) continue;
      if (!byAnchor.has(anchor)) byAnchor.set(anchor, []);
      byAnchor.get(anchor).push(u);
    }
    byAnchor.forEach((list, anchor) => {
      const ap = res.nodes[anchor];
      const aInfo = ap;
      const aw = widthOf(anchor);
      const n = list.length;
      list.forEach((u, i) => {
        const meta = nodeMeta.get(u) || {};
        const hasPin = meta.pos_x !== null && meta.pos_x !== undefined && meta.pos_y !== null && meta.pos_y !== undefined
          && Number.isFinite(Number(meta.pos_x)) && Number.isFinite(Number(meta.pos_y));
        let x;
        let y;
        if (hasPin) {
          x = Number(meta.pos_x);
          y = Number(meta.pos_y);
        } else {
          x = ap.x + aw / 2 + 18 + SMALL_W / 2;
          y = ap.y + (i - (n - 1) / 2) * (SMALL_H + SMALL_GAP);
          let guard = 0;
          while (overlaps({ id: u, cx: x, cy: y, w: SMALL_W, h: SMALL_H }) && guard < 80) {
            y += SMALL_H + SMALL_GAP;
            if (guard % 10 === 9) x += SMALL_W + SMALL_GAP;
            guard += 1;
          }
        }
        const px = Math.round(x * 10) / 10;
        const py = Math.round(y * 10) / 10;
        const kind = String(meta.node_kind || 'concept');
        const node = {
          id: u, x: px, y: py, role: 'member', layer: aInfo.layer || 0, nodeKind: kind,
          boundary: String(meta.mastery || '') === 'known', anchorId: anchor,
        };
        if (aInfo.clusterId !== undefined) { node.clusterId = aInfo.clusterId; node.clusterIdx = aInfo.clusterIdx; }
        if (res.mode === 'course-flow') { node.trunk = false; node.side = aInfo.side || ''; node.role = 'branch'; }
        if (res.mode === 'question-dag') {
          node.role = kind === 'answer' ? 'answer' : (kind === 'step' ? 'step' : 'member');
        }
        res.nodes[u] = node;
        if (res.layers) res.layers[u] = node.layer;
        rects.push({ id: u, cx: px, cy: py, w: SMALL_W, h: SMALL_H });
      });
    });
    return res;
  }

  function recenterX(pos, nodeIds, widthOf) {
    let minX = Infinity;
    let maxX = -Infinity;
    for (const u of nodeIds) {
      const p = pos.get(u);
      if (!p) continue;
      const w = widthOf(u);
      minX = Math.min(minX, p.x - w / 2);
      maxX = Math.max(maxX, p.x + w / 2);
    }
    if (!Number.isFinite(minX) || !Number.isFinite(maxX)) return;
    const shift = -(minX + maxX) / 2;
    if (Math.abs(shift) < 0.05) return;
    for (const u of nodeIds) {
      const p = pos.get(u);
      if (p) p.x += shift;
    }
  }

  /* ---------------------------------------------------------------- 课程图：course-flow（D5） */

  function computeCourseFlow(ctx) {
    const { cfg, warnings, nodeIds, nameOf, nodeMeta, pinnedIds, graph, edges } = ctx;
    const widthOf = (id) => nodeWidth(nameOf.get(id));
    const precedes = edges.filter((e) => e.type === 'precedes');
    const trunkSet = new Set();
    for (const u of nodeIds) {
      if (String((nodeMeta.get(u) || {}).role || '') === 'trunk') trunkSet.add(u);
    }
    for (const e of precedes) { trunkSet.add(e.source); trunkSet.add(e.target); }
    if (precedes.length === 0 || trunkSet.size < 2) {
      warnings.push('课程图缺少学习顺序主干（precedes 关系不足 2 个概念），已降级为知识点岛布局。');
      return null;
    }
    const trunkIds = nodeIds.filter((u) => trunkSet.has(u)).sort((a, b) => a - b);
    const tEdges = precedes.filter((e) => trunkSet.has(e.source) && trunkSet.has(e.target));

    // 去环：DFS 找回边并忽略
    const adjOut = new Map(trunkIds.map((u) => [u, []]));
    for (const e of tEdges) adjOut.get(e.source).push(e);
    for (const u of trunkIds) adjOut.get(u).sort((a, b) => (a.target - b.target) || (a.id - b.id));
    const color = new Map();
    const kept = [];
    const back = [];
    const dfs = (u) => {
      color.set(u, 1);
      for (const e of adjOut.get(u)) {
        const c = color.get(e.target) || 0;
        if (c === 1) { back.push(e); continue; }
        kept.push(e);
        if (c === 0) dfs(e.target);
      }
      color.set(u, 2);
    };
    for (const u of trunkIds) if (!color.get(u)) dfs(u);
    if (back.length) {
      warnings.push(`课程图主干存在环，已忽略回边：${back.slice(0, 4).map((e) => `${nameOf.get(e.source)} → ${nameOf.get(e.target)}`).join('、')}。`);
    }

    // 拓扑序 + 最长路径层号
    const indeg = new Map(trunkIds.map((u) => [u, 0]));
    const outK = new Map(trunkIds.map((u) => [u, []]));
    for (const e of kept) {
      outK.get(e.source).push(e.target);
      indeg.set(e.target, indeg.get(e.target) + 1);
    }
    const layer = new Map(trunkIds.map((u) => [u, 0]));
    const ready = trunkIds.filter((u) => indeg.get(u) === 0).sort((a, b) => a - b);
    const topo = [];
    while (ready.length) {
      const u = ready.shift();
      topo.push(u);
      for (const v of outK.get(u).slice().sort((a, b) => a - b)) {
        layer.set(v, Math.max(layer.get(v), layer.get(u) + 1));
        indeg.set(v, indeg.get(v) - 1);
        if (indeg.get(v) === 0) { ready.push(v); ready.sort((a, b) => a - b); }
      }
    }
    for (const u of trunkIds) if (!topo.includes(u)) topo.push(u);

    const byLayer = new Map();
    for (const u of topo) {
      const l = layer.get(u);
      if (!byLayer.has(l)) byLayer.set(l, []);
      byLayer.get(l).push(u);
    }
    const maxLayer = Math.max(0, ...trunkIds.map((u) => layer.get(u)));
    const preds = new Map(trunkIds.map((u) => [u, []]));
    const succs = new Map(trunkIds.map((u) => [u, []]));
    for (const e of kept) { preds.get(e.target).push(e.source); succs.get(e.source).push(e.target); }
    const orderX = new Map();
    const gapX = cfg.courseNodeGapX;
    const placeLayer = (list) => {
      let total = 0;
      for (const u of list) total += widthOf(u);
      total += gapX * Math.max(0, list.length - 1);
      let cur = -total / 2;
      for (const u of list) {
        const w = widthOf(u);
        orderX.set(u, cur + w / 2);
        cur += w + gapX;
      }
    };
    for (let l = 0; l <= maxLayer; l += 1) {
      const list = (byLayer.get(l) || []).slice();
      if (l > 0) {
        list.sort((a, b) => {
          const ba = meanOf(preds.get(a).map((p) => orderX.get(p) || 0));
          const bb = meanOf(preds.get(b).map((p) => orderX.get(p) || 0));
          return (ba - bb) || (a - b);
        });
      } else {
        list.sort((a, b) => a - b);
      }
      byLayer.set(l, list);
      placeLayer(list);
    }
    // 反向按后继重心微调一次，再统一重排横坐标
    for (let l = maxLayer - 1; l >= 0; l -= 1) {
      const list = (byLayer.get(l) || []).slice();
      list.sort((a, b) => {
        const sa = succs.get(a);
        const sb = succs.get(b);
        const ba = sa.length ? meanOf(sa.map((p) => orderX.get(p) || 0)) : (orderX.get(a) || 0);
        const bb = sb.length ? meanOf(sb.map((p) => orderX.get(p) || 0)) : (orderX.get(b) || 0);
        return (ba - bb) || (a - b);
      });
      byLayer.set(l, list);
      placeLayer(list);
    }
    for (let l = 0; l <= maxLayer; l += 1) placeLayer(byLayer.get(l) || []);

    const trunkPos = new Map();
    for (let l = 0; l <= maxLayer; l += 1) {
      for (const u of byLayer.get(l) || []) {
        trunkPos.set(u, { x: orderX.get(u), y: l * cfg.courseLayerGap, layer: l });
      }
    }

    // 侧枝挂接：从主干出发沿非 precedes 关系做 BFS（无边权，按边 id 稳定）
    const branchIds = nodeIds.filter((u) => !trunkSet.has(u)).sort((a, b) => a - b);
    const branchSet = new Set(branchIds);
    const und = new Map(nodeIds.map((u) => [u, []]));
    for (const e of edges) {
      // 侧枝之间只忽略学习顺序边，其余关系（requires/part_of/is_a/...）都可用于挂接成树
      if (e.type === 'precedes' && branchSet.has(e.source) && branchSet.has(e.target)) continue;
      und.get(e.source).push({ v: e.target, type: e.type, id: e.id });
      und.get(e.target).push({ v: e.source, type: e.type, id: e.id });
    }
    for (const u of nodeIds) und.get(u).sort((a, b) => (a.id - b.id) || (a.v - b.v));
    const parentOf = new Map();
    const childrenOf = new Map();
    for (const u of nodeIds) childrenOf.set(u, []);
    const visited = new Set(trunkIds);
    const queue = trunkIds.slice().sort((a, b) => (trunkPos.get(a).layer - trunkPos.get(b).layer) || (a - b));
    for (let qi = 0; qi < queue.length; qi += 1) {
      const u = queue[qi];
      for (const link of und.get(u)) {
        const v = link.v;
        if (visited.has(v) || !branchSet.has(v)) continue;
        visited.add(v);
        parentOf.set(v, u);
        childrenOf.get(u).push(v);
        queue.push(v);
      }
    }
    const orphans = branchIds.filter((u) => !visited.has(u));
    if (orphans.length) {
      warnings.push(`存在未连接到主干的侧枝概念：${orphans.slice(0, 6).map((u) => nameOf.get(u)).join('、')}，已挂在主干末端。`);
      const anchorList = (byLayer.get(maxLayer) || []).slice().sort((a, b) => a - b);
      const anchor = anchorList[0] !== undefined ? anchorList[0] : trunkIds[0];
      for (const u of orphans) {
        parentOf.set(u, anchor);
        childrenOf.get(anchor).push(u);
        visited.add(u);
      }
    }
    for (const u of nodeIds) childrenOf.set(u, (childrenOf.get(u) || []).slice().sort((a, b) => a - b));

    const roots = branchIds.filter((u) => parentOf.has(u) && trunkSet.has(parentOf.get(u)));
    const leaves = new Map();
    const countLeaves = (u) => {
      const ch = childrenOf.get(u) || [];
      if (!ch.length) { leaves.set(u, 1); return 1; }
      let s = 0;
      for (const c of ch) s += countLeaves(c);
      leaves.set(u, s);
      return s;
    };
    for (const r of roots) countLeaves(r);

    // 左右分配：按挂接主干节点的层与纵坐标排序，根数少的一侧优先（两侧根数尽量平衡）
    const sortedRoots = roots.slice().sort((a, b) => {
      const pa = trunkPos.get(parentOf.get(a));
      const pb = trunkPos.get(parentOf.get(b));
      return (pa.layer - pb.layer) || (pa.y - pb.y) || (a - b);
    });
    const sideOf = new Map();
    const sideCount = { left: 0, right: 0 };
    for (const r of sortedRoots) {
      const side = sideCount.left <= sideCount.right ? 'left' : 'right';
      sideOf.set(r, side);
      sideCount[side] += 1;
    }
    const nodeSide = new Map();
    const depthOf = new Map();
    const mark = (u, side, d) => {
      nodeSide.set(u, side);
      depthOf.set(u, d);
      for (const c of childrenOf.get(u) || []) mark(c, side, d + 1);
    };
    for (const r of sortedRoots) mark(r, sideOf.get(r), 1);

    const pos = new Map();
    trunkPos.forEach((p, u) => pos.set(u, { x: p.x, y: p.y }));
    let trunkHalf = 0;
    for (const u of trunkIds) trunkHalf = Math.max(trunkHalf, widthOf(u) / 2);
    const slotH = NODE_HEIGHT + cfg.courseBranchGapY;
    const treeGap = 10;
    for (const side of ['left', 'right']) {
      const sideRoots = sortedRoots.filter((r) => sideOf.get(r) === side);
      if (!sideRoots.length) continue;
      const colW = new Map();
      for (const u of branchIds) {
        if (nodeSide.get(u) !== side) continue;
        const d = depthOf.get(u);
        colW.set(d, Math.max(colW.get(d) || 0, widthOf(u)));
      }
      const maxD = Math.max(...[...colW.keys()]);
      const colX = new Map();
      let cursor = trunkHalf + cfg.courseBranchGap;
      for (let d = 1; d <= maxD; d += 1) {
        const w = colW.get(d) || 0;
        colX.set(d, cursor + w / 2);
        cursor += w + cfg.courseBranchDepthGap;
      }
      let yCur = -Infinity;
      for (const r of sideRoots) {
        const span = leaves.get(r) * slotH;
        // 侧枝树尽量贴近挂接主干节点的纵坐标；同侧多棵树冲突时依次下推
        const attachY = pos.get(parentOf.get(r)).y;
        const idealTop = attachY - span / 2;
        const top = yCur === -Infinity ? idealTop : Math.max(idealTop, yCur);
        const placeNode = (u, topY) => {
          const ch = childrenOf.get(u) || [];
          const mySpan = leaves.get(u) * slotH;
          const y = topY + mySpan / 2;
          const x = (side === 'left' ? -1 : 1) * colX.get(depthOf.get(u));
          pos.set(u, { x, y });
          let cTop = topY;
          for (const c of ch) {
            const cs = leaves.get(c) * slotH;
            placeNode(c, cTop);
            cTop += cs;
          }
        };
        placeNode(r, top);
        yCur = top + span + treeGap;
      }
    }

    const bboxOf = () => {
      let minX = Infinity;
      let maxX = -Infinity;
      let minY = Infinity;
      let maxY = -Infinity;
      for (const u of nodeIds) {
        const p = pos.get(u);
        if (!p) continue;
        const w = widthOf(u);
        minX = Math.min(minX, p.x - w / 2);
        maxX = Math.max(maxX, p.x + w / 2);
        minY = Math.min(minY, p.y - NODE_HEIGHT / 2);
        maxY = Math.max(maxY, p.y + NODE_HEIGHT / 2);
      }
      return { minX, maxX, minY, maxY, w: maxX - minX, h: maxY - minY };
    };
    let box = bboxOf();
    const minAspect = cfg.courseMinAspect || 1.8;
    if (box.w > 0 && box.h / box.w < minAspect) {
      if (!pinnedIds.size) {
        const span = box.h - NODE_HEIGHT;
        if (span > 1) {
          const needH = minAspect * box.w;
          const f = Math.min(3.5, Math.max(1, (needH - NODE_HEIGHT) / span));
          const cy = (box.minY + box.maxY) / 2;
          for (const u of nodeIds) {
            const p = pos.get(u);
            if (p) p.y = cy + (p.y - cy) * f;
          }
          box = bboxOf();
        }
      }
      if (box.w > 0 && box.h / box.w < minAspect - 1e-6) {
        warnings.push(`课程图高宽比 ${(box.h / box.w).toFixed(2)} 未达到 ${minAspect}，已尽量拉长层间距。`);
      }
    }
    if (!pinnedIds.size) recenterX(pos, nodeIds, widthOf);

    // 入口：优先配置 / graph.entry（须在主干内），否则主干第 0 层第一个节点
    let entryId;
    if (cfg.entry !== null && cfg.entry !== undefined && cfg.entry !== '') {
      const byName = ctx.nameToId.get(String(cfg.entry));
      const byId = Number(cfg.entry);
      if (byName !== undefined && trunkSet.has(byName)) entryId = byName;
      else if (Number.isFinite(byId) && trunkSet.has(byId)) entryId = byId;
    }
    if (entryId === undefined && graph && graph.entry && graph.entry.id !== undefined) {
      const ge = Number(graph.entry.id);
      if (trunkSet.has(ge)) entryId = ge;
    }
    if (entryId === undefined) {
      const l0 = (byLayer.get(0) || []).slice().sort((a, b) => a - b);
      entryId = l0.length ? l0[0] : trunkIds[0];
    }

    const nodes = {};
    for (const u of nodeIds) {
      const p = pos.get(u) || { x: 0, y: 0 };
      const meta = nodeMeta.get(u) || {};
      nodes[u] = {
        id: u,
        x: Math.round(p.x * 10) / 10,
        y: Math.round(p.y * 10) / 10,
        role: u === entryId ? 'entry' : (trunkSet.has(u) ? 'trunk' : 'branch'),
        trunk: trunkSet.has(u),
        layer: trunkSet.has(u) ? layer.get(u) : (depthOf.get(u) || 0),
        side: trunkSet.has(u) ? '' : (nodeSide.get(u) || ''),
        nodeKind: String(meta.node_kind || 'concept'),
        boundary: String(meta.mastery || '') === 'known',
      };
    }
    applyPinnedPositions(nodes, pinnedIds, nodeMeta, widthOf);

    // 分组作为章节背景带
    const groups = Array.isArray(graph.groups) ? graph.groups : [];
    const clusters = [];
    let ci = 0;
    const pad = cfg.clusterPadding;
    for (const g of groups) {
      if (!g || g.id === undefined || g.id === null) continue;
      const gid = Number(g.id);
      const members = nodeIds.filter((u) => {
        const meta = nodeMeta.get(u);
        return meta && meta.group_id !== null && meta.group_id !== undefined && Number(meta.group_id) === gid;
      });
      if (!members.length) continue;
      let minX = Infinity;
      let maxX = -Infinity;
      let minY = Infinity;
      let maxY = -Infinity;
      for (const u of members) {
        const p = nodes[u];
        const w = widthOf(u);
        minX = Math.min(minX, p.x - w / 2);
        maxX = Math.max(maxX, p.x + w / 2);
        minY = Math.min(minY, p.y - NODE_HEIGHT / 2);
        maxY = Math.max(maxY, p.y + NODE_HEIGHT / 2);
      }
      const rect = {
        cx: (minX + maxX) / 2,
        cy: (minY + maxY) / 2,
        w: (maxX - minX) + pad * 2,
        h: (maxY - minY) + pad * 2,
      };
      const color = PALETTE[ci % PALETTE.length];
      let hub;
      if (g.hub_id !== null && g.hub_id !== undefined && members.includes(Number(g.hub_id))) hub = Number(g.hub_id);
      if (hub === undefined) hub = members[0];
      const cid = `g${ci}`;
      clusters.push({
        id: cid, idx: ci, name: g.name ? String(g.name) : '', label: `${g.name || '章节'} · ${members.length}`,
        hub, hubName: nameOf.get(hub), nodeIds: members.slice(), color,
        isEntry: false, isolated: false, persistentId: gid, pinned: false, fixed: null,
        rect, band: true,
      });
      members.forEach((u) => {
        nodes[u].clusterId = cid;
        nodes[u].clusterIdx = ci;
      });
      ci += 1;
    }

    // 分组带去重叠：按上边界排序，若与上方组带重叠则把下方组带下推（同时补足高度以继续包住自己的成员）
    if (clusters.length > 1) {
      const bandGap = 10;
      const order = clusters.slice().sort((a, b) => {
        const ta = a.rect.cy - a.rect.h / 2;
        const tb = b.rect.cy - b.rect.h / 2;
        return (ta - tb) || ((a.persistentId || 0) - (b.persistentId || 0));
      });
      for (let pass = 0; pass < 8; pass += 1) {
        let moved = false;
        for (let i = 0; i < order.length; i += 1) {
          for (let j = i + 1; j < order.length; j += 1) {
            const A = order[i].rect;
            const B = order[j].rect;
            const overlapX = Math.abs(A.cx - B.cx) < (A.w + B.w) / 2 + bandGap;
            const overlapY = Math.abs(A.cy - B.cy) < (A.h + B.h) / 2 + bandGap;
            if (!overlapX || !overlapY) continue;
            const shift = (A.cy + A.h / 2) + bandGap - (B.cy - B.h / 2);
            if (shift > 0.5) {
              const oldBottom = B.cy + B.h / 2;
              B.cy += shift;
              B.h = Math.max(B.h, (oldBottom + shift) - (B.cy - B.h / 2));
              moved = true;
            }
          }
        }
        if (!moved) break;
      }
    }

    const degAll = new Map(nodeIds.map((u) => [u, 0]));
    for (const e of edges) {
      degAll.set(e.source, (degAll.get(e.source) || 0) + 1);
      degAll.set(e.target, (degAll.get(e.target) || 0) + 1);
    }
    const stars = nodeIds.filter((u) => degAll.get(u) > 5);
    if (stars.length) {
      warnings.push(`存在结构度超过 5 的节点：${stars.slice(0, 4).map((u) => nameOf.get(u)).join('、')}，课程图可能呈星型，建议增加中间分支。`);
    }

    const layers = {};
    for (const u of nodeIds) layers[u] = nodes[u].layer;
    const boundaryIds = nodeIds.filter((u) => nodes[u].boundary);
    const foldableIds = branchIds.filter((u) => (childrenOf.get(u) || []).length > 0);
    // 折叠映射（纯视图辅助）：每个可折叠侧枝 → 其子树全部后代（不含自身）
    const foldMap = {};
    for (const u of foldableIds) {
      const desc = [];
      const seen = new Set([u]);
      const stack = (childrenOf.get(u) || []).slice();
      while (stack.length) {
        const v = stack.pop();
        if (seen.has(v)) continue;
        seen.add(v);
        desc.push(v);
        for (const c of childrenOf.get(v) || []) stack.push(c);
      }
      if (desc.length) foldMap[u] = desc.sort((a, b) => a - b);
    }

    return {
      config: cfg,
      mode: 'course-flow',
      graphType: 'course',
      degraded: false,
      entry: entryId,
      entryClusterId: null,
      clusters,
      nodes,
      crossEdgeIds: [],
      trunkIds,
      layers,
      boundaryIds,
      foldableIds,
      foldMap,
      warnings,
    };
  }

  /* ---------------------------------------------------------------- 问题图：question-dag（D4，v0.7 多小问纵向堆叠） */

  /**
   * 问题图布局（v0.7）：每个小问 = 1 个 question 短标题 + 自己的 answer 短结论 + 自己的 step_next 步骤链；
   * 多组小问纵向堆叠（每组占一段水平带，互不重叠）；只被一个小问用到的概念放在该小问下方；
   * 被 ≥2 个小问（含 requires 传播）用到的共享知识放在最底部公共区，按前置关系分层。
   */
  /* ---------------------------------------------------------------- 新问题图：题干组 → 小问 → 直线步骤链 → 答案 */

  function stemQuestionTopology(ctx) {
    const { nodeMeta, rawEdges } = ctx;
    const allIds = [...nodeMeta.keys()].map(Number).filter((x) => Number.isFinite(x)).sort((a, b) => a - b);
    const metaOf = (u) => nodeMeta.get(u) || {};
    const kindOf = (u) => String(metaOf(u).node_kind || 'concept');
    const displayOf = (u) => String(metaOf(u).display || 'normal');
    const isNormal = (u) => displayOf(u) === 'normal';
    const stemGroups = allIds.filter((u) => isNormal(u) && kindOf(u) === 'stem_group');
    if (!stemGroups.length) return null;
    const questions = allIds.filter((u) => isNormal(u) && kindOf(u) === 'question');
    const answers = allIds.filter((u) => isNormal(u) && kindOf(u) === 'answer');
    const steps = allIds.filter((u) => isNormal(u) && kindOf(u) === 'step');
    const derivedConds = allIds.filter((u) => isNormal(u) && kindOf(u) === 'condition');
    const concepts = allIds.filter((u) => isNormal(u) && kindOf(u) === 'concept');
    const smalls = allIds.filter((u) => displayOf(u) === 'small');
    const qSet = new Set(questions), stepSet = new Set(steps), aSet = new Set(answers), cSet = new Set(derivedConds);
    const edges = rawEdges || ctx.edges || [];

    const qStem = new Map();
    for (const e of edges) {
      if (e.type === 'contains_question' && stemGroups.includes(e.source) && qSet.has(e.target) && !qStem.has(e.target)) {
        qStem.set(e.target, e.source);
      }
    }
    for (const q of questions) if (!qStem.has(q)) qStem.set(q, stemGroups[0]);

    const firstStep = new Map();
    const nextOut = new Map(steps.map((s) => [s, []]));
    for (const e of edges) {
      if (e.type === 'has_step' && qSet.has(e.source) && stepSet.has(e.target) && !firstStep.has(e.source)) firstStep.set(e.source, e.target);
      if (e.type === 'step_next' && stepSet.has(e.source)) nextOut.get(e.source).push(e.target);
    }
    for (const s of steps) nextOut.get(s).sort((a, b) => a - b);
    const branch = new Map();
    const mainSteps = new Set();
    for (const q of questions) {
      const seq = [];
      let answer = null;
      let cur = firstStep.get(q);
      const seen = new Set();
      while (cur !== undefined && stepSet.has(cur) && !seen.has(cur)) {
        seen.add(cur);
        seq.push(cur);
        mainSteps.add(cur);
        const nxt = (nextOut.get(cur) || []).find((v) => (stepSet.has(v) && !seen.has(v)) || aSet.has(v));
        if (nxt === undefined) break;
        if (aSet.has(nxt)) { answer = nxt; break; }
        cur = nxt;
      }
      if (answer === null) {
        for (const e of edges) {
          if (e.type === 'step_next' && e.source === q && aSet.has(e.target)) { answer = e.target; break; }
        }
      }
      branch.set(q, { steps: seq, answer });
    }

    const condMain = new Map();
    const condDerives = new Map();
    for (const e of edges) {
      if (e.type !== 'step_uses' || !stepSet.has(e.source) || !cSet.has(e.target)) continue;
      if (mainSteps.has(e.source)) {
        if (!condMain.has(e.target)) condMain.set(e.target, e.source);
      } else {
        if (!condDerives.has(e.target)) condDerives.set(e.target, []);
        condDerives.get(e.target).push(e.source);
      }
    }
    for (const c of derivedConds) if (condDerives.has(c)) condDerives.get(c).sort((a, b) => a - b);

    const smallAnchor = new Map();
    for (const s of smalls) {
      const key = String(metaOf(s).auto_key || '');
      const m = key.match(/^(qs|qh):(\d+):(\d+)$/);
      let stepId = m ? Number(m[2]) : null;
      let condId = m ? Number(m[3]) : null;
      if (stepId === null) {
        for (const e of edges) {
          if (e.type === 'step_uses' && e.target === s && stepSet.has(e.source)) { stepId = e.source; break; }
          if (e.type === 'step_uses' && e.source === s && stepSet.has(e.target)) { stepId = e.target; break; }
        }
      }
      const hidden = m ? m[1] === 'qh' : (stepId !== null && !mainSteps.has(stepId));
      smallAnchor.set(s, { stepId, condId, hidden });
    }
    return { ctx, allIds, metaOf, kindOf, displayOf, stemGroups, questions, answers, steps,
      derivedConds, concepts, smalls, qSet, stepSet, aSet, cSet, edges,
      qStem, branch, mainSteps, condMain, condDerives, smallAnchor };
  }

  function computeStemQuestionDag(ctx) {
    const topo = stemQuestionTopology(ctx);
    if (!topo) return null;
    const { cfg, warnings, nodeMeta, pinnedIds } = ctx;
    const { allIds, metaOf, kindOf, stemGroups, questions, answers,
      steps, derivedConds, concepts, smalls, qSet, aSet, cSet, edges, qStem, branch, mainSteps,
      condMain, condDerives, smallAnchor } = topo;
    const STEM_W = 118;
    const widthOf = (u) => (kindOf(u) === 'stem_group' ? STEM_W : nodeWidth(ctx.nameOf.get(u)));
    const pos = new Map();
    const layer = new Map();
    const smallInfo = new Map();
    const placedConds = new Set();
    const placedDerives = new Set();
    const STEP_GAP_X = cfg.questionStepGapX || 64;
    const STEM_Q_GAP = cfg.questionStemGap || 96;
    const BRANCH_GAP_Y = cfg.questionBranchGapY || 124;
    const LOOP_Y = cfg.questionLoopGapY || 92;
    const DERIVE_DY = cfg.questionDeriveGapY || 80;
    const BLOCK_GAP = cfg.questionBlockGap || 140;
    const qLeft = STEM_W / 2 + STEM_Q_GAP;
    let cursorY = 0;

    for (const sg of stemGroups) {
      const sgQuestions = questions.filter((q) => qStem.get(q) === sg);
      const rows = [];
      let rowY = cursorY;
      let blockBottom = cursorY;
      for (const q of sgQuestions) {
        const qw = widthOf(q);
        pos.set(q, { x: qLeft + qw / 2, y: rowY });
        layer.set(q, 1);
        const info = branch.get(q) || { steps: [], answer: null };
        let cursorRight = qLeft + qw + STEP_GAP_X;
        let stepIdx = 0;
        for (const s of info.steps) {
          const w = widthOf(s);
          pos.set(s, { x: cursorRight + w / 2, y: rowY });
          layer.set(s, 2 + stepIdx);
          cursorRight += w + STEP_GAP_X;
          stepIdx += 1;
        }
        if (info.answer !== null && info.answer !== undefined) {
          const a = info.answer;
          const w = widthOf(a);
          pos.set(a, { x: cursorRight + w / 2, y: rowY });
          layer.set(a, 2 + stepIdx);
        }
        let branchBottom = rowY + NODE_HEIGHT / 2;
        // 派生条件小圈（DEC-11 / DEC-37）：主步骤 S 在上，派生条件 C 在右下，推导步骤 D 在左下，
        // S→C 与 D→C 两条边围成一个小三角回路；D 的隐藏小概念贴在 D 左侧。多个派生条件纵向错层，
        // 避免与相邻主步骤的小圈重叠。
        const RING_STEP_Y = DERIVE_DY + NODE_HEIGHT + 40;
        for (const s of info.steps) {
          const conds = derivedConds.filter((c) => condMain.get(c) === s);
          conds.forEach((c, ci) => {
            const sp = pos.get(s);
            const cy = rowY + LOOP_Y + ci * RING_STEP_Y;
            const cx = sp.x + 58;
            pos.set(c, { x: cx, y: cy });
            layer.set(c, 2);
            placedConds.add(c);
            branchBottom = Math.max(branchBottom, cy + NODE_HEIGHT / 2);
            const derivs = condDerives.get(c) || [];
            derivs.forEach((d, di) => {
              if (pos.has(d)) return;
              const dy = cy + DERIVE_DY + di * (NODE_HEIGHT + 34);
              pos.set(d, { x: sp.x - 55, y: dy });
              layer.set(d, 3);
              placedDerives.add(d);
              branchBottom = Math.max(branchBottom, dy + NODE_HEIGHT / 2);
            });
          });
        }
        // 小概念：主步骤旁默认可见；推导步骤旁默认隐藏，但先占位
        const nearDerives = steps.filter((d) => pos.has(d) && !mainSteps.has(d)
          && pos.get(d).y > rowY && pos.get(d).y < branchBottom + 60);
        const anchorIds = [...new Set([...info.steps, ...nearDerives])];
        const smallsByAnchor = new Map();
        for (const sm of smalls) {
          const a = smallAnchor.get(sm) || {};
          if (a.stepId !== null && anchorIds.includes(a.stepId)) {
            if (!smallsByAnchor.has(a.stepId)) smallsByAnchor.set(a.stepId, []);
            smallsByAnchor.get(a.stepId).push({ sm, a });
          }
        }
        for (const [aid, list] of smallsByAnchor) {
          const ap = pos.get(aid);
          if (!ap) continue;
          const aw = widthOf(aid);
          const isMain = mainSteps.has(aid);
          list.forEach(({ sm, a }, idx) => {
            const k = list.length;
            let sx, sy;
            if (isMain) {
              sx = ap.x + (idx - (k - 1) / 2) * 28;
              sy = ap.y + NODE_HEIGHT / 2 + 20;
            } else {
              sx = ap.x - aw / 2 - 26 - (idx % 2) * 22;
              sy = ap.y + (idx - (k - 1) / 2) * 20;
            }
            pos.set(sm, { x: sx, y: sy });
            layer.set(sm, isMain ? 2 : 3);
            smallInfo.set(sm, { anchorId: aid, condId: a.condId, hiddenByDefault: !!a.hidden || !isMain });
            branchBottom = Math.max(branchBottom, sy + NODE_HEIGHT / 2);
          });
        }
        rows.push(rowY);
        blockBottom = Math.max(blockBottom, branchBottom);
        rowY = branchBottom + BRANCH_GAP_Y;
      }
      for (const c of derivedConds) {
        if (placedConds.has(c)) continue;
        const cy = (rows.length ? rows[rows.length - 1] : cursorY) + LOOP_Y;
        pos.set(c, { x: (placedConds.size % 3) * 170 - 170, y: cy });
        layer.set(c, 2);
        placedConds.add(c);
        blockBottom = Math.max(blockBottom, cy + NODE_HEIGHT / 2);
      }
      for (const d of steps) {
        if (mainSteps.has(d) || placedDerives.has(d)) continue;
        const dy = blockBottom + 34;
        pos.set(d, { x: (d % 4) * 170 - 260, y: dy });
        layer.set(d, 3);
        placedDerives.add(d);
        blockBottom = Math.max(blockBottom, dy + NODE_HEIGHT / 2);
      }
      const sgY = rows.length ? (rows[0] + rows[rows.length - 1]) / 2 : cursorY;
      pos.set(sg, { x: 0, y: sgY });
      layer.set(sg, 0);
      cursorY = blockBottom + BLOCK_GAP;
    }

    let cy = cursorY + 20;
    const perRow = Math.max(3, Math.min(6, Math.ceil(Math.sqrt(concepts.length))));
    concepts.forEach((u, i) => {
      const col = i % perRow;
      const row = Math.floor(i / perRow);
      pos.set(u, { x: (col - (perRow - 1) / 2) * 220, y: cy + row * 72 });
      layer.set(u, 4 + row);
    });

    const nodes = {};
    for (const u of allIds) {
      if (!pos.has(u)) continue;
      const p = pos.get(u);
      const kind = kindOf(u);
      const meta = metaOf(u);
      const info = smallInfo.get(u);
      const node = {
        id: u,
        x: Math.round(p.x * 10) / 10,
        y: Math.round(p.y * 10) / 10,
        role: kind === 'stem_group' ? 'stem' : (kind === 'answer' ? 'answer' : (kind === 'step' ? 'step' : 'member')),
        layer: layer.get(u) || 0,
        nodeKind: kind,
        boundary: String(meta.mastery || '') === 'known',
      };
      if (info) {
        node.anchorId = info.anchorId;
        node.condId = info.condId;
        node.hiddenByDefault = !!info.hiddenByDefault;
      }
      nodes[u] = node;
    }
    if (pinnedIds && pinnedIds.size) applyPinnedPositions(nodes, pinnedIds, nodeMeta, widthOf);
    const layers = {};
    for (const u of allIds) if (nodes[u]) layers[u] = nodes[u].layer;
    const boundaryIds = allIds.filter((u) => nodes[u] && nodes[u].boundary);
    // 折叠映射（纯视图辅助，沿用 v0.6 大图导航）：
    // 知识概念 → requires 前置子树；步骤 → 用到的知识概念及其 requires 前置子树。
    const conceptSet = new Set(concepts);
    const stepSet = new Set(steps);
    const foldAdj = new Map(allIds.map((u) => [u, []]));
    for (const e of edges) {
      if (e.type === 'requires' && conceptSet.has(e.source) && conceptSet.has(e.target)) foldAdj.get(e.source).push(e.target);
      if (e.type === 'step_uses' && stepSet.has(e.source) && conceptSet.has(e.target)) foldAdj.get(e.source).push(e.target);
    }
    const foldableSet = new Set();
    for (const u of allIds) if (foldAdj.get(u).length) foldableSet.add(u);
    const foldableIds = [...foldableSet].sort((a, b) => a - b);
    const foldMap = {};
    for (const u of foldableIds) {
      const desc = [];
      const seen = new Set([u]);
      const stack = (foldAdj.get(u) || []).slice();
      while (stack.length) {
        const v = stack.pop();
        if (seen.has(v)) continue;
        seen.add(v);
        desc.push(v);
        for (const w of foldAdj.get(v) || []) stack.push(w);
      }
      if (desc.length) foldMap[u] = desc.sort((a, b) => a - b);
    }
    return {
      config: cfg,
      mode: 'question-dag',
      graphType: 'question',
      degraded: false,
      entry: stemGroups[0] !== undefined ? stemGroups[0] : questions[0],
      entryClusterId: null,
      clusters: [],
      nodes,
      crossEdgeIds: [],
      trunkIds: [],
      layers,
      boundaryIds,
      foldableIds,
      foldMap,
      warnings,
      _smallHandled: true,
    };
  }

  function computeQuestionDag(ctx) {
    const { cfg, warnings, nodeIds, nameOf, nodeMeta, pinnedIds, edges } = ctx;
    if ([...nodeMeta.values()].some((m) => m && m.node_kind === 'stem_group' && (m.display || 'normal') === 'normal')) {
      return computeStemQuestionDag(ctx);
    }
    const widthOf = (id) => nodeWidth(nameOf.get(id));
    const kindOf = (u) => {
      const k = String((nodeMeta.get(u) || {}).node_kind || 'concept');
      return (k === 'question' || k === 'answer' || k === 'step') ? k : 'concept';
    };
    const questions = nodeIds.filter((u) => kindOf(u) === 'question').sort((a, b) => a - b);
    if (!questions.length) {
      warnings.push('问题图缺少 question 节点，已降级为知识点岛布局。');
      return null;
    }
    const answers = nodeIds.filter((u) => kindOf(u) === 'answer').sort((a, b) => a - b);
    const steps = nodeIds.filter((u) => kindOf(u) === 'step').sort((a, b) => a - b);
    const concepts = nodeIds.filter((u) => kindOf(u) === 'concept').sort((a, b) => a - b);
    const qSet = new Set(questions);
    const aSet = new Set(answers);
    const stepSet = new Set(steps);
    const conceptSet = new Set(concepts);
    const qIndex = new Map(questions.map((q, i) => [q, i]));

    // 1) 归属：答案 → 小问（has_answer）；步骤 → 小问（has_step + step_next 链传播）
    const ansOwner = new Map();
    for (const e of edges) {
      if (e.type === 'has_answer' && qSet.has(e.source) && aSet.has(e.target) && !ansOwner.has(e.target)) ansOwner.set(e.target, e.source);
    }
    for (const a of answers) if (!ansOwner.has(a)) ansOwner.set(a, questions[0]);

    const stepOwner = new Map();
    for (const e of edges) {
      if (e.type === 'has_step' && qSet.has(e.source) && stepSet.has(e.target) && !stepOwner.has(e.target)) stepOwner.set(e.target, e.source);
    }
    const stepNextOut = new Map(steps.map((u) => [u, []]));
    const stepNextIn = new Map(steps.map((u) => [u, []]));
    for (const e of edges) {
      if (e.type === 'step_next' && stepSet.has(e.source) && stepSet.has(e.target)) {
        stepNextOut.get(e.source).push(e.target);
        stepNextIn.get(e.target).push(e.source);
      }
    }
    for (const u of steps) { stepNextOut.get(u).sort((a, b) => a - b); stepNextIn.get(u).sort((a, b) => a - b); }
    let changed = true;
    while (changed) {
      changed = false;
      for (const u of steps) {
        const o = stepOwner.get(u);
        if (o === undefined) continue;
        for (const v of stepNextOut.get(u)) {
          if (!stepOwner.has(v)) { stepOwner.set(v, o); changed = true; }
        }
      }
    }
    changed = true;
    while (changed) {
      changed = false;
      for (const u of steps) {
        if (stepOwner.has(u)) continue;
        const nexts = (stepNextOut.get(u) || []).filter((v) => stepOwner.has(v));
        if (nexts.length) { stepOwner.set(u, stepOwner.get(nexts[0])); changed = true; }
      }
    }
    for (const u of steps) if (!stepOwner.has(u)) stepOwner.set(u, questions[0]);
    const stepsOf = new Map(questions.map((q) => [q, []]));
    for (const u of steps) stepsOf.get(stepOwner.get(u)).push(u);
    const answersOf = new Map(questions.map((q) => [q, []]));
    for (const a of answers) answersOf.get(ansOwner.get(a)).push(a);

    const orderSteps = (list) => {
      const set = new Set(list);
      const out = [];
      const seen = new Set();
      const walk = (start) => {
        let cur = start;
        while (cur !== undefined && set.has(cur) && !seen.has(cur)) {
          seen.add(cur);
          out.push(cur);
          const nxt = (stepNextOut.get(cur) || []).filter((v) => set.has(v) && !seen.has(v));
          cur = nxt.length ? nxt[0] : undefined;
        }
      };
      const heads = list.filter((u) => !(stepNextIn.get(u) || []).some((p) => set.has(p) && p !== u)).sort((a, b) => a - b);
      for (const h of heads) walk(h);
      for (const u of list.slice().sort((a, b) => a - b)) if (!seen.has(u)) walk(u);
      return out;
    };

    // 2) 概念前置关系去环（DFS 忽略回边）
    const reqEdges = edges.filter((e) => e.type === 'requires' && conceptSet.has(e.source) && conceptSet.has(e.target));
    const keptReq = [];
    {
      const color = new Map();
      const adj = new Map(concepts.map((u) => [u, []]));
      for (const e of reqEdges) adj.get(e.source).push(e);
      for (const u of concepts) adj.get(u).sort((a, b) => (a.target - b.target) || (a.id - b.id));
      const back = [];
      const dfs = (u) => {
        color.set(u, 1);
        for (const e of adj.get(u)) {
          const c = color.get(e.target) || 0;
          if (c === 1) { back.push(e); continue; }
          keptReq.push(e);
          if (c === 0) dfs(e.target);
        }
        color.set(u, 2);
      };
      for (const u of concepts) if (!color.get(u)) dfs(u);
      if (back.length) {
        warnings.push(`问题图的前置关系存在环，布局已忽略回边：${back.slice(0, 4).map((e) => `${nameOf.get(e.source)} → ${nameOf.get(e.target)}`).join('、')}。`);
      }
    }
    const keptOut = new Map(concepts.map((u) => [u, []]));
    const keptIn = new Map(concepts.map((u) => [u, []]));
    for (const e of keptReq) { keptOut.get(e.source).push(e.target); keptIn.get(e.target).push(e.source); }

    // 3) 概念归属：step_uses → 哪些小问用到；再沿 requires 传播给前置概念
    const users = new Map(concepts.map((u) => [u, new Set()]));
    for (const e of edges) {
      if (e.type !== 'step_uses' || !stepSet.has(e.source) || !conceptSet.has(e.target)) continue;
      const owner = stepOwner.get(e.source);
      if (owner !== undefined) users.get(e.target).add(qIndex.get(owner));
    }
    changed = true;
    while (changed) {
      changed = false;
      for (const u of concepts) {
        const su = users.get(u);
        if (!su.size) continue;
        for (const v of keptOut.get(u)) {
          const sv = users.get(v);
          for (const qi of su) { if (!sv.has(qi)) { sv.add(qi); changed = true; } }
        }
      }
    }
    const shared = [];
    const privateOf = new Map(questions.map((q) => [q, []]));
    for (const u of concepts) {
      const su = users.get(u);
      if (su && su.size >= 2) shared.push(u);
      else if (su && su.size === 1) privateOf.get(questions[[...su][0]]).push(u);
      else shared.push(u); // 没有任何小问用到的概念也放公共区，避免丢失
    }

    // 4) 摆放
    const gapX = cfg.questionNodeGapX;
    const layerGap = cfg.questionLayerGap;
    const blockGap = cfg.questionBlockGap || 96;
    const pos = new Map();
    const layer = new Map();

    const layerWithin = (subset) => {
      const set = new Set(subset);
      const indeg = new Map(subset.map((u) => [u, 0]));
      for (const e of keptReq) {
        if (set.has(e.source) && set.has(e.target)) indeg.set(e.target, indeg.get(e.target) + 1);
      }
      const ready = subset.filter((u) => indeg.get(u) === 0).sort((a, b) => a - b);
      const lay = new Map(subset.map((u) => [u, 0]));
      const seen = new Set();
      while (ready.length) {
        const u = ready.shift();
        seen.add(u);
        for (const v of keptOut.get(u)) {
          if (!set.has(v)) continue;
          lay.set(v, Math.max(lay.get(v), lay.get(u) + 1));
          indeg.set(v, indeg.get(v) - 1);
          if (indeg.get(v) === 0) { ready.push(v); ready.sort((a, b) => a - b); }
        }
      }
      for (const u of subset) if (!seen.has(u)) lay.set(u, lay.get(u) || 0);
      return lay;
    };

    // 摆一组概念（按 requires 分层、每层水平排开并尽量对齐前置重心）；返回最底部 y
    const placeConceptSet = (subset, centerX, topY, baseLayer) => {
      if (!subset.length) return topY - NODE_HEIGHT / 2;
      const set = new Set(subset);
      const lay = layerWithin(subset);
      const byL = new Map();
      for (const u of subset) {
        const l = lay.get(u) || 0;
        if (!byL.has(l)) byL.set(l, []);
        byL.get(l).push(u);
      }
      let bottom = topY - NODE_HEIGHT / 2;
      [...byL.keys()].sort((a, b) => a - b).forEach((l) => {
        const list = byL.get(l).slice();
        const anchorX = (u) => {
          const ps = (keptIn.get(u) || []).filter((p) => set.has(p) && pos.has(p));
          return ps.length ? meanOf(ps.map((p) => pos.get(p).x)) : centerX;
        };
        list.sort((a, b) => {
          const ba = anchorX(a);
          const bb = anchorX(b);
          if (Math.abs(ba - bb) > 1e-6) return ba - bb;
          const ea = String((nodeMeta.get(a) || {}).entity_id ?? '');
          const eb = String((nodeMeta.get(b) || {}).entity_id ?? '');
          if (ea !== eb) return ea < eb ? -1 : 1;
          return a - b;
        });
        let total = 0;
        for (const u of list) total += widthOf(u);
        total += gapX * Math.max(0, list.length - 1);
        let cur = centerX - total / 2;
        const y = topY + l * layerGap;
        for (const u of list) {
          const w = widthOf(u);
          pos.set(u, { x: cur + w / 2, y });
          layer.set(u, baseLayer + l);
          cur += w + gapX;
        }
        bottom = Math.max(bottom, y + NODE_HEIGHT / 2);
      });
      return bottom;
    };

    // 多个小问：逐组纵向堆叠
    let cursorBottom = -Infinity;
    for (const q of questions) {
      const y0 = cursorBottom === -Infinity ? 0 : (cursorBottom + blockGap + NODE_HEIGHT / 2);
      const qw = widthOf(q);
      pos.set(q, { x: 0, y: y0 });
      layer.set(q, 0);
      let rightEdge = qw / 2;
      for (const a of answersOf.get(q)) {
        const w = widthOf(a);
        const cx = rightEdge + cfg.questionAnswerGap + w / 2;
        pos.set(a, { x: cx, y: y0 });
        layer.set(a, 0);
        rightEdge = cx + w / 2;
      }
      let blockBottom = y0 + NODE_HEIGHT / 2;
      const sList = orderSteps(stepsOf.get(q));
      if (sList.length) {
        let total = 0;
        for (const u of sList) total += widthOf(u);
        total += gapX * (sList.length - 1);
        let cur = -total / 2;
        const y = y0 + layerGap;
        for (const u of sList) {
          const w = widthOf(u);
          pos.set(u, { x: cur + w / 2, y });
          layer.set(u, 1);
          cur += w + gapX;
        }
        blockBottom = Math.max(blockBottom, y + NODE_HEIGHT / 2);
      }
      const priv = privateOf.get(q) || [];
      if (priv.length) {
        const top = blockBottom + layerGap;
        blockBottom = Math.max(blockBottom, placeConceptSet(priv, 0, top, 2));
      }
      cursorBottom = blockBottom;
    }
    if (shared.length) {
      placeConceptSet(shared, 0, cursorBottom + blockGap + NODE_HEIGHT / 2, 2);
    }

    if (!pinnedIds.size) recenterX(pos, nodeIds, widthOf);

    const q0 = questions[0];
    const nodes = {};
    for (const u of nodeIds) {
      const p = pos.get(u) || { x: 0, y: 0 };
      const kind = kindOf(u);
      const meta = nodeMeta.get(u) || {};
      nodes[u] = {
        id: u,
        x: Math.round(p.x * 10) / 10,
        y: Math.round(p.y * 10) / 10,
        role: u === q0 ? 'entry' : (kind === 'answer' ? 'answer' : kind === 'step' ? 'step' : 'member'),
        layer: layer.get(u) || 0,
        nodeKind: kind,
        boundary: String(meta.mastery || '') === 'known',
      };
    }
    applyPinnedPositions(nodes, pinnedIds, nodeMeta, widthOf);

    const degAll = new Map(nodeIds.map((u) => [u, 0]));
    for (const e of edges) {
      degAll.set(e.source, (degAll.get(e.source) || 0) + 1);
      degAll.set(e.target, (degAll.get(e.target) || 0) + 1);
    }
    const stars = nodeIds.filter((u) => degAll.get(u) > 5);
    if (stars.length) {
      warnings.push(`存在结构度超过 5 的节点：${stars.slice(0, 4).map((u) => nameOf.get(u)).join('、')}，问题图可能过于集中，建议拆分中间步骤或知识节点。`);
    }

    const layers = {};
    for (const u of nodeIds) layers[u] = nodes[u].layer;
    const boundaryIds = nodeIds.filter((u) => nodes[u].boundary);
    const foldableSet = new Set();
    for (const e of keptReq) foldableSet.add(e.source);
    for (const e of edges) {
      if (e.type === 'step_uses' && stepSet.has(e.source) && conceptSet.has(e.target)) foldableSet.add(e.source);
    }
    const foldableIds = [...foldableSet].sort((a, b) => a - b);
    // 折叠映射（纯视图辅助）：概念 → 其 requires 子树（全部前置）；步骤 → 用到的知识及其 requires 子树
    const foldAdj = new Map(nodeIds.map((u) => [u, []]));
    for (const e of keptReq) foldAdj.get(e.source).push(e.target);
    for (const e of edges) {
      if (e.type === 'step_uses' && stepSet.has(e.source) && conceptSet.has(e.target)) foldAdj.get(e.source).push(e.target);
    }
    const foldMap = {};
    for (const u of foldableIds) {
      const desc = [];
      const seen = new Set([u]);
      const stack = (foldAdj.get(u) || []).slice();
      while (stack.length) {
        const v = stack.pop();
        if (seen.has(v)) continue;
        seen.add(v);
        desc.push(v);
        for (const w of foldAdj.get(v) || []) stack.push(w);
      }
      if (desc.length) foldMap[u] = desc.sort((a, b) => a - b);
    }

    return {
      config: cfg,
      mode: 'question-dag',
      graphType: 'question',
      degraded: false,
      entry: q0,
      entryClusterId: null,
      clusters: [],
      nodes,
      crossEdgeIds: [],
      trunkIds: [],
      layers,
      boundaryIds,
      foldableIds,
      foldMap,
      warnings,
    };
  }

  /* ---------------------------------------------------------------- 主入口（按 graph_type 分派） */

  function computeIslands(ctx, degraded) {
    const { cfg, warnings, nodeIds, nameOf, nameToId, nodeMeta, pinnedIds, graph, adj, wdeg, deg, edges } = ctx;
    const active = new Set(nodeIds);
    const widthOf = (id) => nodeWidth(nameOf.get(id));
    // 持久分组：来自 graph.groups + node.group_id（编辑模式里可改名 / 删除 / 移入移出）
    const persistentGroups = [];
    (Array.isArray(graph && graph.groups) ? graph.groups : []).forEach((g) => {
      if (!g || g.id === undefined || g.id === null) return;
      const gid = Number(g.id);
      const ids = nodeIds.filter((u) => {
        const meta = nodeMeta.get(u);
        return meta && meta.group_id !== null && meta.group_id !== undefined
          && Number(meta.group_id) === gid && !pinnedIds.has(u);
      });
      if (!ids.length) return;
      let hub;
      if (g.hub_id !== null && g.hub_id !== undefined) {
        const hid = Number(g.hub_id);
        if (ids.includes(hid)) hub = hid;
      }
      persistentGroups.push({ id: gid, name: g.name ? String(g.name) : '', hub, nodeIds: ids });
    });

    const entry = pickEntry(nodeIds, wdeg, deg, cfg, nameToId);

    // 1) 分组：持久分组 / 显式 groups 优先，钉住坐标的节点单独成岛，其余节点走 Louvain
    let clusters = buildClusters(nodeIds, adj, cfg, nameToId, warnings, persistentGroups, pinnedIds);
    clusters.forEach((c) => {
      if (!c.pinned) return;
      const raw = nodeMeta.get(c.hub);
      c.fixed = { x: Number(raw.pos_x), y: Number(raw.pos_y) };
    });

    // 游离节点（完全没有关系、且未被显式分组收留、也不是钉住的）合并成一个“游离概念”岛
    const isolated = [];
    nodeIds.forEach((u) => {
      if ((deg.get(u) || 0) === 0 && !pinnedIds.has(u)) isolated.push(u);
    });
    let isolatedCluster = null;
    if (isolated.length) {
      const isoSetAll = new Set(isolated);
      const kept = new Set();
      clusters.forEach((c) => {
        if (!c.explicit) return;
        c.nodeIds.forEach((u) => { if (isoSetAll.has(u)) kept.add(u); });
      });
      const restIso = isolated.filter((u) => !kept.has(u));
      if (restIso.length) {
        const restSet = new Set(restIso);
        clusters.forEach((c) => { c.nodeIds = c.nodeIds.filter((u) => !restSet.has(u)); });
        isolatedCluster = { name: '', explicit: false, nodeIds: restIso, hub: undefined, isolated: true };
        clusters = clusters.filter((c) => c.nodeIds.length);
        clusters.push(isolatedCluster);
      }
    }

    // 2) 每个岛选枢纽、定标题、排内部布局
    const entryCluster = clusters.find((c) => c.nodeIds.includes(entry));
    clusters.forEach((c) => {
      c.isolated = !!c.isolated;
      if (c.hub !== undefined && !c.nodeIds.includes(c.hub)) c.hub = undefined;
      if (c.hub === undefined) {
        if (c === entryCluster) c.hub = entry;
        else if (c.isolated) c.hub = c.nodeIds.slice().sort((a, b) => a - b)[0];
        else {
          let best = c.nodeIds[0];
          let bestScore = -1;
          const mem = new Set(c.nodeIds);
          c.nodeIds.forEach((u) => {
            let s = 0;
            (adj.get(u) || new Map()).forEach((w, v) => { if (mem.has(v)) s += w; });
            if (s > bestScore + 1e-9 || (Math.abs(s - bestScore) <= 1e-9 && u < best)) { bestScore = s; best = u; }
          });
          c.hub = best;
        }
      }
      const hubName = nameOf.get(c.hub);
      const autoName = c.isolated && c.nodeIds.length > 1 ? '游离概念' : hubName;
      const override = cfg.clusterNames[hubName] || cfg.clusterNames[autoName];
      c.hubName = hubName;
      c.name = (c.name && c.name.trim()) || override || autoName;
    });

    // 分组排序：入口岛在前；其余按规模降序、标题、最小 id 保证确定性
    clusters.sort((a, b) => {
      const ae = a === entryCluster ? 1 : 0;
      const be = b === entryCluster ? 1 : 0;
      if (ae !== be) return be - ae;
      if (a.nodeIds.length !== b.nodeIds.length) return b.nodeIds.length - a.nodeIds.length;
      const an = a.name < b.name ? -1 : a.name > b.name ? 1 : 0;
      if (an) return an;
      return Math.min(...a.nodeIds) - Math.min(...b.nodeIds);
    });

    let colorCursor = 0;
    clusters.forEach((c, idx) => {
      c.idx = idx;
      c.id = `c${idx}`;
      c.isEntry = c === entryCluster;
      const neutral = c.isolated || c.pinned;
      c.color = neutral ? ISOLATED_COLOR : PALETTE[colorCursor % PALETTE.length];
      if (!neutral) colorCursor += 1;
      c.label = `${c.name} · ${c.nodeIds.length}`;
      const layout = layoutCluster(c, nameOf, widthOf, adj, wdeg, cfg);
      c.localPos = layout.pos;
      const pad = cfg.clusterPadding;
      c.localBox = {
        cx: (layout.minX + layout.maxX) / 2,
        cy: (layout.minY + layout.maxY) / 2,
        w: layout.maxX - layout.minX + pad * 2,
        h: layout.maxY - layout.minY + pad * 2,
      };
      c.box = { w: c.localBox.w, h: c.localBox.h };
    });

    // 3) 岛间摆放
    const clusterOf = new Map();
    clusters.forEach((c) => c.nodeIds.forEach((u) => clusterOf.set(u, c.idx)));
    const n = clusters.length;
    const crossWeights = new Map();
    const crossEdgeIds = [];
    for (const e of edges) {
      const s = e.source;
      const t = e.target;
      const a = clusterOf.get(s);
      const b = clusterOf.get(t);
      if (a === undefined || b === undefined || a === b) continue;
      crossEdgeIds.push(e.id);
      crossWeights.set(a * n + b, (crossWeights.get(a * n + b) || 0) + 1);
      crossWeights.set(b * n + a, (crossWeights.get(b * n + a) || 0) + 1);
    }
    const centerIdx = entryCluster ? entryCluster.idx : 0;
    // v0.7：跨组关系直接画真实连线（不再用传送门标记），岛间距略放宽避免连线贴岛
    const placed = placeClusters(clusters, centerIdx, crossWeights, Object.assign({}, cfg, { clusterGap: cfg.clusterGap + 40 }));

    // 4) 汇总节点坐标
    const nodes = {};
    clusters.forEach((c) => {
      const p = placed.get(c.idx);
      const dx = p.cx - c.localBox.cx;
      const dy = p.cy - c.localBox.cy;
      c.rect = { cx: p.cx, cy: p.cy, w: c.box.w, h: c.box.h };
      c.nodeIds.forEach((u) => {
        const lp = c.localPos.get(u);
        let role = 'member';
        if (u === entry) role = 'entry';
        else if (u === c.hub) role = 'hub';
        else if (c.isolated) role = 'isolated';
        const meta = nodeMeta.get(u) || {};
        nodes[u] = {
          id: u,
          x: Math.round((lp.x + dx) * 10) / 10,
          y: Math.round((lp.y + dy) * 10) / 10,
          clusterId: c.id,
          clusterIdx: c.idx,
          role,
          layer: 0,
          nodeKind: String(meta.node_kind || 'concept'),
          boundary: String(meta.mastery || '') === 'known',
        };
      });
    });

    const layers = {};
    for (const u of nodeIds) layers[u] = 0;
    const boundaryIds = nodeIds.filter((u) => nodes[u].boundary);
    const foldableIds = clusters.map((c) => c.id);

    return {
      config: cfg,
      mode: 'islands',
      graphType: ctx.graphType,
      degraded: !!degraded,
      entry,
      clusters: clusters.map((c) => ({
        id: c.id, idx: c.idx, name: c.name, label: c.label, hub: c.hub, hubName: c.hubName,
        nodeIds: c.nodeIds.slice(), color: c.color, isEntry: c.isEntry, isolated: !!c.isolated,
        persistentId: c.persistentId === undefined ? null : c.persistentId,
        pinned: !!c.pinned, fixed: c.fixed || null, rect: c.rect,
      })),
      entryClusterId: entryCluster ? `c${entryCluster.idx}` : null,
      nodes,
      crossEdgeIds,
      trunkIds: [],
      layers,
      boundaryIds,
      foldableIds,
      foldMap: {},
      warnings,
    };
  }

  function compute(graph, userConfig) {
    const cfg = mergeConfig(userConfig);
    const warnings = [];
    const rawNodes = (graph && graph.nodes) || [];
    const rawEdges = (graph && graph.edges) || [];
    const nodeIds = [];
    const nameOf = new Map();
    const nameToId = new Map();
    const nodeMeta = new Map();
    const pinnedIds = new Set();
    for (const n of rawNodes) {
      if (n == null || n.id === undefined) continue;
      const id = Number(n.id);
      if (!Number.isFinite(id)) continue;
      nodeIds.push(id);
      nameOf.set(id, String(n.name ?? id));
      nodeMeta.set(id, n);
      const key = String(n.name ?? '').trim();
      if (key && !nameToId.has(key)) nameToId.set(key, id);
      const px = n.pos_x === null || n.pos_x === undefined ? NaN : Number(n.pos_x);
      const py = n.pos_y === null || n.pos_y === undefined ? NaN : Number(n.pos_y);
      if (Number.isFinite(px) && Number.isFinite(py)) pinnedIds.add(id);
    }
    const active = new Set(nodeIds);

    const adj = new Map(); // 加权无向邻接（collapse 多重边）
    const wdeg = new Map();
    const deg = new Map(); // 原始关系条数（重数）
    nodeIds.forEach((id) => { adj.set(id, new Map()); wdeg.set(id, 0); deg.set(id, 0); });
    const edges = [];
    for (const e of rawEdges) {
      if (!e) continue;
      const s = Number(e.source);
      const t = Number(e.target);
      if (!active.has(s) || !active.has(t) || s === t) continue;
      edges.push({ id: e.id, source: s, target: t, type: String(e.type || '') });
      deg.set(s, deg.get(s) + 1);
      deg.set(t, deg.get(t) + 1);
      const sw = STRUCTURAL_TYPES[e.type] ? cfg.structuralWeight : 1.0;
      adj.get(s).set(t, (adj.get(s).get(t) || 0) + sw);
      adj.get(t).set(s, (adj.get(t).get(s) || 0) + sw);
      wdeg.set(s, (wdeg.get(s) || 0) + sw);
      wdeg.set(t, (wdeg.get(t) || 0) + sw);
    }

    const graphType = inferGraphType(graph);
    // 小概念（display='small'）不参与聚类 / 主干 / 分层，布局完成后再贴着引用者摆放；
    // hidden（题干条件本体）只作数据记录，不进布局与画布；指向小概念的关系端点先映射回本体的正常出现节点。
    const smallIds = [];
    const layoutIds = [];
    for (const id of nodeIds) {
      const meta = nodeMeta.get(id) || {};
      const disp = String(meta.display || 'normal');
      if (disp === 'small') smallIds.push(id);
      else if (disp === 'hidden') continue;
      else layoutIds.push(id);
    }
    const smallSet = new Set(smallIds);
    const layoutSet = new Set(layoutIds);
    const baseByEntity = new Map();
    for (const id of layoutIds) {
      const meta = nodeMeta.get(id) || {};
      if (meta.entity_id === null || meta.entity_id === undefined) continue;
      const eid = Number(meta.entity_id);
      const cur = baseByEntity.get(eid);
      if (cur === undefined) baseByEntity.set(eid, id);
      else if (Number((nodeMeta.get(cur) || {}).auto_created || 0) && !Number(meta.auto_created || 0)) baseByEntity.set(eid, id);
    }
    const smallBase = new Map();
    for (const id of smallIds) {
      const meta = nodeMeta.get(id) || {};
      if (meta.entity_id === null || meta.entity_id === undefined) continue;
      const base = baseByEntity.get(Number(meta.entity_id));
      if (base !== undefined) smallBase.set(id, base);
    }
    const resolveId = (u) => (smallSet.has(u) ? (smallBase.get(u) !== undefined ? smallBase.get(u) : u) : u);
    const layoutEdges = [];
    const edgeSeen = new Set();
    for (const e of edges) {
      const es = resolveId(e.source);
      const et = resolveId(e.target);
      if (es === et || !layoutSet.has(es) || !layoutSet.has(et)) continue;
      const key = es + '>' + et + ':' + e.type;
      if (edgeSeen.has(key)) continue;
      edgeSeen.add(key);
      layoutEdges.push({ id: e.id, source: es, target: et, type: e.type });
    }
    if (!layoutIds.length) {
      const res = {
        config: cfg, mode: 'islands', graphType, degraded: false, entry: null, clusters: [], nodes: {},
        crossEdgeIds: [], trunkIds: [], layers: {}, boundaryIds: [], foldableIds: [], foldMap: {}, warnings,
      };
      return attachSmallNodes(res, { cfg, warnings, nodeIds: [], nameOf, nameToId, nodeMeta, pinnedIds, graph, graphType, adj, wdeg, deg, edges: layoutEdges, rawEdges: edges }, smallIds, nodeIds);
    }
    const ctx = { cfg, warnings, nodeIds: layoutIds, nameOf, nameToId, nodeMeta, pinnedIds, graph, graphType, adj, wdeg, deg, edges: layoutEdges, rawEdges: edges };
    let res;
    if (graphType === 'course') res = computeCourseFlow(ctx) || computeIslands(ctx, true);
    else if (graphType === 'question') {
      res = computeQuestionDag(ctx) || computeIslands(ctx, true);
      if (res && res._smallHandled) {
        delete res._smallHandled;
        return res;
      }
    } else res = computeIslands(ctx, false);
    return attachSmallNodes(res, ctx, smallIds, nodeIds);
  }

  return {
    NODE_HEIGHT,
    DEFAULTS,
    PALETTE,
    nodeWidth,
    mergeConfig,
    compute,
  };
});
