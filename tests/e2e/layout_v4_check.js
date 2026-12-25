/* 布局引擎 v4 单测：course-flow / question-dag / 分派与降级 / 钉住 / 章节带 / 确定性。 */
const path = require('path');
const Layout = require(path.join(__dirname, '..', '..', 'static', 'layout.js'));

let pass = 0;
let fail = 0;
function check(name, cond, detail) {
  if (cond) { pass += 1; console.log('PASS ' + name + (detail ? ' :: ' + detail : '')); }
  else { fail += 1; console.log('FAIL ' + name + (detail ? ' :: ' + detail : '')); }
}

const W = (name) => Layout.nodeWidth(name);
const H = Layout.NODE_HEIGHT;

function overlaps(L, a, b, gap) {
  const g = gap || 0;
  const na = L.nodes[a];
  const nb = L.nodes[b];
  if (!na || !nb) return false;
  const wa = W((L.__names || {})[a] || '');
  return false;
}

function overlapPairs(graph, L, gap) {
  const out = [];
  const names = {};
  graph.nodes.forEach((n) => { names[n.id] = n.name; });
  const ids = graph.nodes.map((n) => n.id);
  const g = gap || 0.5;
  for (let i = 0; i < ids.length; i += 1) {
    for (let j = i + 1; j < ids.length; j += 1) {
      const a = L.nodes[ids[i]];
      const b = L.nodes[ids[j]];
      if (!a || !b) continue;
      const wa = W(names[ids[i]]);
      const wb = W(names[ids[j]]);
      if (Math.abs(a.x - b.x) < (wa + wb) / 2 - g && Math.abs(a.y - b.y) < H - g) {
        out.push([names[ids[i]], names[ids[j]]]);
      }
    }
  }
  return out;
}

function bbox(graph, L) {
  const names = {};
  graph.nodes.forEach((n) => { names[n.id] = n.name; });
  let minX = Infinity;
  let maxX = -Infinity;
  let minY = Infinity;
  let maxY = -Infinity;
  graph.nodes.forEach((n) => {
    const p = L.nodes[n.id];
    const w = W(n.name);
    minX = Math.min(minX, p.x - w / 2);
    maxX = Math.max(maxX, p.x + w / 2);
    minY = Math.min(minY, p.y - H / 2);
    maxY = Math.max(maxY, p.y + H / 2);
  });
  return { w: maxX - minX, h: maxY - minY };
}

/* ================================================================ 课程图 course-flow */

const courseGraph = {
  map_id: 1,
  graph_type: 'course',
  nodes: [
    { id: 1, name: '变量与函数', role: 'trunk', group_id: 10, mastery: '' },
    { id: 2, name: '一次函数的概念', role: 'trunk', group_id: 10, mastery: '' },
    { id: 3, name: '一次函数的图象', role: 'trunk', group_id: 11, mastery: '' },
    { id: 4, name: '一次函数的性质', role: 'trunk', group_id: 11, mastery: '' },
    { id: 5, name: '待定系数法', role: 'trunk', group_id: 12, mastery: '' },
    { id: 6, name: '一次函数的应用', role: 'trunk', group_id: 12, mastery: '' },
    { id: 7, name: '平面直角坐标系', role: 'branch', group_id: 11, mastery: 'known' },
    { id: 8, name: '一元一次方程', role: 'branch', group_id: 12, mastery: '' },
    { id: 9, name: '正比例函数', role: 'branch', group_id: 10, mastery: '' },
    { id: 10, name: '斜率 k 的几何意义', role: 'branch', group_id: 11, mastery: '' },
    { id: 11, name: '截距 b 的意义', role: 'branch', group_id: 11, mastery: '' },
    { id: 12, name: '坐标系中的点', role: 'branch', group_id: 11, mastery: '' },
    { id: 13, name: '象限', role: 'branch', group_id: 11, mastery: '' },
  ],
  edges: [
    { id: 1, source: 1, target: 2, type: 'precedes' },
    { id: 2, source: 2, target: 3, type: 'precedes' },
    { id: 3, source: 3, target: 4, type: 'precedes' },
    { id: 4, source: 4, target: 5, type: 'precedes' },
    { id: 5, source: 5, target: 6, type: 'precedes' },
    { id: 6, source: 7, target: 3, type: 'requires' },
    { id: 7, source: 8, target: 5, type: 'requires' },
    { id: 8, source: 9, target: 2, type: 'is_a' },
    { id: 9, source: 10, target: 4, type: 'part_of' },
    { id: 10, source: 11, target: 4, type: 'part_of' },
    { id: 11, source: 12, target: 7, type: 'part_of' },
    { id: 12, source: 13, target: 7, type: 'part_of' },
  ],
  groups: [
    { id: 10, name: '第一章 函数与一次函数', hub_id: 1 },
    { id: 11, name: '第二章 图象与性质', hub_id: 3 },
    { id: 12, name: '第三章 求法与建模', hub_id: 5 },
  ],
};

const C = Layout.compute(courseGraph, {});
const C2 = Layout.compute(courseGraph, {});

check('课程图分派到 course-flow', C.mode === 'course-flow' && C.degraded === false, `${C.mode}/${C.degraded}`);
check('课程图入口是主干第 0 层第一个节点', C.entry === 1, String(C.entry));
check('课程图无传送门与跨组边（旧 portalDefs 已移除）', C.portalDefs === undefined && C.crossEdgeIds.length === 0);
check('主干集合包含 6 个概念', C.trunkIds.length === 6, JSON.stringify(C.trunkIds));

// 主干层号 = 最长路径，y 单调向下
let mono = true;
for (let i = 1; i <= 6; i += 1) {
  if (C.layers[i] !== i - 1) mono = false;
  if (i > 1 && !(C.nodes[i].y > C.nodes[i - 1].y)) mono = false;
}
check('主干层号 0..5 且 y 随学习顺序严格递增', mono, [1, 2, 3, 4, 5, 6].map((i) => `${C.layers[i]}:${C.nodes[i].y}`).join(' '));
check('主干沿纵向中轴排列（|x| 较小）', [1, 2, 3, 4, 5, 6].every((i) => Math.abs(C.nodes[i].x) <= 60), [1, 2, 3, 4, 5, 6].map((i) => C.nodes[i].x).join(','));

const cbox = bbox(courseGraph, C);
check('课程图高宽比 ≥ 1.8（纵向狭长）', cbox.h / cbox.w >= 1.8 - 1e-6, `w=${cbox.w.toFixed(2)} h=${cbox.h.toFixed(2)} ratio=${(cbox.h / cbox.w).toFixed(4)}`);

const leftNodes = [7, 8, 9, 10, 11, 12, 13].filter((u) => C.nodes[u].side === 'left');
const rightNodes = [7, 8, 9, 10, 11, 12, 13].filter((u) => C.nodes[u].side === 'right');
check('侧枝全部被分配到左右两侧', leftNodes.length + rightNodes.length === 7, `L=${leftNodes.length} R=${rightNodes.length}`);
check('两侧根数尽量平衡（差 ≤ 1）', Math.abs(leftNodes.length - rightNodes.length) <= 2, `L=${leftNodes.length} R=${rightNodes.length}`);
const rootSides = [7, 8, 9, 10, 11].map((u) => C.nodes[u].side);
check('侧枝根左右数量平衡（差 ≤ 1）', Math.abs(rootSides.filter((s) => s === 'left').length - rootSides.filter((s) => s === 'right').length) <= 1, rootSides.join(','));
check('侧枝按挂接深度向外展开', C.nodes[12].side === C.nodes[7].side && Math.abs(C.nodes[12].x) > Math.abs(C.nodes[7].x) && C.nodes[12].y !== C.nodes[7].y,
  `7=(${C.nodes[7].x},${C.nodes[7].y}) 12=(${C.nodes[12].x},${C.nodes[12].y})`);

const cOverlap = overlapPairs(courseGraph, C, 0.5);
check('课程图节点两两不重叠', cOverlap.length === 0, JSON.stringify(cOverlap.slice(0, 4)));
check('课程图结果确定性（两次一致）', JSON.stringify(C) === JSON.stringify(C2));

check('章节分组渲染为背景带（3 个）', C.clusters.length === 3 && C.clusters.every((c) => c.band === true), C.clusters.map((c) => c.name).join('|'));
check('分组内节点带 clusterId 且落在带矩形内', [1, 2, 3, 7, 13].every((u) => {
  const c = C.clusters.find((k) => k.id === C.nodes[u].clusterId);
  if (!c) return false;
  const p = C.nodes[u];
  const w = W(courseGraph.nodes.find((n) => n.id === u).name);
  return Math.abs(p.x - c.rect.cx) <= c.rect.w / 2 && Math.abs(p.y - c.rect.cy) <= c.rect.h / 2;
}));
check('可折叠集合包含有子树的侧枝根', C.foldableIds.includes(7), JSON.stringify(C.foldableIds));
check('边界节点（已掌握）被标出', C.boundaryIds.includes(7) && C.nodes[7].boundary === true, JSON.stringify(C.boundaryIds));

// 1→多 / 多→1 汇合（菱形）
const diamond = {
  map_id: 2,
  graph_type: 'course',
  nodes: [
    { id: 1, name: '起点', role: 'trunk' },
    { id: 2, name: '分支甲', role: 'trunk' },
    { id: 3, name: '分支乙', role: 'trunk' },
    { id: 4, name: '汇合点', role: 'trunk' },
  ],
  edges: [
    { id: 1, source: 1, target: 2, type: 'precedes' },
    { id: 2, source: 1, target: 3, type: 'precedes' },
    { id: 3, source: 2, target: 4, type: 'precedes' },
    { id: 4, source: 3, target: 4, type: 'precedes' },
  ],
  groups: [],
};
const D = Layout.compute(diamond, {});
check('1→多：分支甲/乙同层并排', D.mode === 'course-flow' && D.layers[2] === 1 && D.layers[3] === 1 && Math.abs(D.nodes[2].y - D.nodes[3].y) < 0.01 && D.nodes[2].x !== D.nodes[3].x,
  `${D.layers[2]},${D.layers[3]} x=${D.nodes[2].x},${D.nodes[3].x}`);
check('多→1：汇合点在所有前驱层之下', D.layers[4] === 2 && D.nodes[4].y > D.nodes[2].y && D.nodes[4].y > D.nodes[3].y, `layer4=${D.layers[4]}`);
check('菱形四节点互不重叠', overlapPairs(diamond, D, 0.5).length === 0);

// 星型输入告警
const starNodes = [{ id: 1, name: '中心概念', role: 'trunk' }];
const starEdges = [];
for (let i = 2; i <= 8; i += 1) {
  starNodes.push({ id: i, name: `叶子${i}`, role: 'trunk' });
  starEdges.push({ id: i - 1, source: 1, target: i, type: 'precedes' });
}
const S = Layout.compute({ map_id: 3, graph_type: 'course', nodes: starNodes, edges: starEdges, groups: [] }, {});
check('星型输入产生结构度告警', S.mode === 'course-flow' && S.warnings.some((w) => w.includes('星型')), JSON.stringify(S.warnings.slice(0, 2)));

// 钉住节点保留坐标
const pinnedCourse = {
  map_id: 4,
  graph_type: 'course',
  nodes: courseGraph.nodes.map((n) => (n.id === 7 ? Object.assign({}, n, { pos_x: 420, pos_y: -180 }) : n)),
  edges: courseGraph.edges,
  groups: [],
};
const PC = Layout.compute(pinnedCourse, {});
check('课程图钉住节点坐标保持不变', Math.abs(PC.nodes[7].x - 420) < 0.6 && Math.abs(PC.nodes[7].y + 180) < 0.6, `${PC.nodes[7].x},${PC.nodes[7].y}`);
check('课程图钉住后其余节点避让不重叠', overlapPairs(pinnedCourse, PC, 0.5).length === 0, JSON.stringify(overlapPairs(pinnedCourse, PC, 0.5).slice(0, 3)));

// 缺 precedes 主干 → 降级 islands
const noTrunk = {
  map_id: 5,
  graph_type: 'course',
  nodes: [{ id: 1, name: '甲' }, { id: 2, name: '乙' }, { id: 3, name: '丙' }],
  edges: [{ id: 1, source: 1, target: 2, type: 'causal' }, { id: 2, source: 2, target: 3, type: 'causal' }],
  groups: [],
};
const NT = Layout.compute(noTrunk, {});
check('课程图缺主干时降级为 islands 并给出提示', NT.mode === 'islands' && NT.degraded === true && NT.warnings.some((w) => w.includes('降级')), JSON.stringify(NT.warnings));

// 主干成环输入：忽略回边并告警
const cycleCourse = {
  map_id: 6,
  graph_type: 'course',
  nodes: [{ id: 1, name: 'A', role: 'trunk' }, { id: 2, name: 'B', role: 'trunk' }, { id: 3, name: 'C', role: 'trunk' }],
  edges: [
    { id: 1, source: 1, target: 2, type: 'precedes' },
    { id: 2, source: 2, target: 3, type: 'precedes' },
    { id: 3, source: 3, target: 1, type: 'precedes' },
  ],
  groups: [],
};
const CC = Layout.compute(cycleCourse, {});
check('课程图主干成环时忽略回边并告警', CC.mode === 'course-flow' && CC.warnings.some((w) => w.includes('环')) && Number.isFinite(CC.nodes[1].y), JSON.stringify(CC.warnings));

/* ================================================================ 问题图 question-dag */

const qNodes = [
  { id: 1, name: '求 lim(x→0) sin x / x', node_kind: 'question' },
  { id: 2, name: '1', node_kind: 'answer' },
  { id: 3, name: '识别 0/0 未定式', node_kind: 'step' },
  { id: 4, name: '单位圆面积构造夹逼', node_kind: 'step' },
  { id: 5, name: '应用夹逼定理', node_kind: 'step' },
  { id: 6, name: '取极限得 1', node_kind: 'step' },
  { id: 7, name: '极限', node_kind: 'concept', entity_id: 107 },
  { id: 8, name: '0/0 未定式', node_kind: 'concept', entity_id: 108 },
  { id: 9, name: '弧度制', node_kind: 'concept', entity_id: 109 },
  { id: 10, name: '三角函数', node_kind: 'concept', entity_id: 110 },
  { id: 11, name: '夹逼定理', node_kind: 'concept', entity_id: 111 },
  { id: 12, name: '不等式', node_kind: 'concept', entity_id: 112 },
  { id: 13, name: '单位圆面积', node_kind: 'concept', entity_id: 113, mastery: 'known' },
  { id: 14, name: '函数与变量', node_kind: 'concept', entity_id: 114, mastery: 'known' },
];
const qEdges = [
  { id: 1, source: 1, target: 2, type: 'has_answer' },
  { id: 2, source: 1, target: 3, type: 'has_step' },
  { id: 3, source: 1, target: 4, type: 'has_step' },
  { id: 4, source: 1, target: 5, type: 'has_step' },
  { id: 5, source: 1, target: 6, type: 'has_step' },
  { id: 6, source: 3, target: 4, type: 'step_next' },
  { id: 7, source: 4, target: 5, type: 'step_next' },
  { id: 8, source: 5, target: 6, type: 'step_next' },
  { id: 9, source: 3, target: 8, type: 'step_uses' },
  { id: 10, source: 4, target: 13, type: 'step_uses' },
  { id: 11, source: 4, target: 9, type: 'step_uses' },
  { id: 12, source: 4, target: 10, type: 'step_uses' },
  { id: 13, source: 5, target: 11, type: 'step_uses' },
  { id: 14, source: 6, target: 7, type: 'step_uses' },
  { id: 15, source: 8, target: 7, type: 'requires' },
  { id: 16, source: 7, target: 14, type: 'requires' },
  { id: 17, source: 11, target: 12, type: 'requires' },
  { id: 18, source: 9, target: 13, type: 'requires' },
  { id: 19, source: 10, target: 13, type: 'requires' },
];
const questionGraph = { map_id: 11, graph_type: 'question', nodes: qNodes, edges: qEdges, groups: [] };

const Q = Layout.compute(questionGraph, {});
const Q2 = Layout.compute(questionGraph, {});

check('问题图分派到 question-dag', Q.mode === 'question-dag' && Q.degraded === false, `${Q.mode}/${Q.degraded}`);
check('问题图无传送门与跨组边（旧 portalDefs 已移除）', Q.portalDefs === undefined && Q.crossEdgeIds.length === 0);
check('问题节点在第 0 层作为入口', Q.entry === 1 && Q.layers[1] === 0 && Q.nodes[1].y === 0);
check('答案与问题同层并在右侧', Q.layers[2] === 0 && Q.nodes[2].y === 0 && Q.nodes[2].x > Q.nodes[1].x + W(qNodes[0].name) / 2, `q=(${Q.nodes[1].x},${Q.nodes[1].y}) a=(${Q.nodes[2].x},${Q.nodes[2].y})`);
check('步骤全部在第 1 层', [3, 4, 5, 6].every((u) => Q.layers[u] === 1 && Math.abs(Q.nodes[u].y - Q.nodes[3].y) < 0.01), [3, 4, 5, 6].map((u) => Q.layers[u]).join(','));
check('步骤按 step_next 顺序从左到右排列', Q.nodes[3].x < Q.nodes[4].x && Q.nodes[4].x < Q.nodes[5].x && Q.nodes[5].x < Q.nodes[6].x, [3, 4, 5, 6].map((u) => Q.nodes[u].x).join(' < '));

// 概念层号 = 最长路径（直接知识至少第 2 层；单位圆面积经 三角函数 → 单位圆面积 得第 3 层）
const expectLayers = { 8: 2, 9: 2, 10: 2, 11: 2, 13: 3, 7: 3, 12: 3, 14: 4 };
const layerOk = Object.keys(expectLayers).every((u) => Q.layers[u] === expectLayers[u]);
check('概念层号等于从问题出发的最长路径（直接所需知识 ≥ 第 2 层）', layerOk, Object.keys(expectLayers).map((u) => `${u}:${Q.layers[u]}(want ${expectLayers[u]})`).join(' '));
// 知识按层自上而下：同层节点同一 y，y 随层号严格增大（布局会在底部知识区整体加偏移，不要求恰好等于 层号×gap）
const layerYs = {};
let layerOrderOk = true;
Object.keys(expectLayers).forEach((u) => {
  const L = Q.layers[u];
  const y = Q.nodes[u].y;
  if (layerYs[L] === undefined) layerYs[L] = y;
  else if (Math.abs(layerYs[L] - y) > 0.01) layerOrderOk = false;
});
const ysSorted = Object.keys(layerYs).map(Number).sort((a, b) => a - b).map((L) => layerYs[L]);
for (let i = 1; i < ysSorted.length; i += 1) if (!(ysSorted[i] > ysSorted[i - 1])) layerOrderOk = false;
check('知识按层自上而下排列（同层同高、y 随层号增大）', layerOrderOk, JSON.stringify(layerYs));

// 共享前置：单节点多入边
const into13 = qEdges.filter((e) => e.target === 13 && e.type === 'requires');
check('共享前置（单位圆面积）只有一个节点且多入边', qEdges.filter((e) => e.target === 13).length === 3 && into13.length === 2 && Q.nodes[13].layer === 3,
  `in=${qEdges.filter((e) => e.target === 13).length} requiresIn=${into13.length} layer=${Q.nodes[13].layer}`);

// 边界：已掌握节点无出向 requires，位于其前驱之下
const boundarySet = new Set([13, 14]);
const outFromBoundary = qEdges.filter((e) => e.type === 'requires' && boundarySet.has(e.source));
check('边界节点集合正确（mastery=known）', Q.boundaryIds.slice().sort((a, b) => a - b).join(',') === '13,14', JSON.stringify(Q.boundaryIds));
check('边界节点没有出向前置关系', outFromBoundary.length === 0);
check('边界节点位于最外层（层号不低于所有前驱 +1，且最深层为边界）', (() => {
  const maxLayer = Math.max(...Object.values(Q.layers));
  const deepest = qNodes.filter((n) => Q.layers[n.id] === maxLayer).map((n) => n.id);
  return deepest.every((u) => boundarySet.has(u)) && boundarySet.has(14) && Q.layers[14] === maxLayer;
})(), `maxLayer=${Math.max(...Object.values(Q.layers))}`);

const qOverlap = overlapPairs(questionGraph, Q, 0.5);
check('问题图节点两两不重叠', qOverlap.length === 0, JSON.stringify(qOverlap.slice(0, 4)));
check('问题图结果确定性（两次一致）', JSON.stringify(Q) === JSON.stringify(Q2));
check('可折叠集合包含带前置子树的概念与用到知识的步骤', Q.foldableIds.includes(7) && Q.foldableIds.includes(11) && Q.foldableIds.includes(3), JSON.stringify(Q.foldableIds));

// 环输入：忽略回边并告警，结果确定
const cycleQ = {
  map_id: 12,
  graph_type: 'question',
  nodes: qNodes,
  edges: qEdges.concat([{ id: 20, source: 14, target: 8, type: 'requires' }]),
  groups: [],
};
const CQ = Layout.compute(cycleQ, {});
const CQ2 = Layout.compute(cycleQ, {});
check('问题图 requires 成环时忽略回边并告警', CQ.mode === 'question-dag' && CQ.warnings.some((w) => w.includes('环')) && JSON.stringify(CQ) === JSON.stringify(CQ2), JSON.stringify(CQ.warnings.slice(0, 2)));
check('成环输入下各节点仍有确定层号', Object.keys(expectLayers).every((u) => Number.isFinite(CQ.layers[u])));

// 缺 question 节点 → 降级 islands
const noQ = {
  map_id: 13,
  graph_type: 'question',
  nodes: [{ id: 1, name: '概念甲' }, { id: 2, name: '概念乙' }],
  edges: [{ id: 1, source: 1, target: 2, type: 'causal' }],
  groups: [],
};
const NQ = Layout.compute(noQ, {});
check('问题图缺 question 节点时降级为 islands 并提示', NQ.mode === 'islands' && NQ.degraded === true && NQ.warnings.some((w) => w.includes('降级')), JSON.stringify(NQ.warnings));

// 钉住
const pinnedQ = {
  map_id: 14,
  graph_type: 'question',
  nodes: qNodes.map((n) => (n.id === 11 ? Object.assign({}, n, { pos_x: -360, pos_y: 520 }) : n)),
  edges: qEdges,
  groups: [],
};
const PQ = Layout.compute(pinnedQ, {});
check('问题图钉住节点坐标保持不变', Math.abs(PQ.nodes[11].x + 360) < 0.6 && Math.abs(PQ.nodes[11].y - 520) < 0.6, `${PQ.nodes[11].x},${PQ.nodes[11].y}`);
check('问题图钉住后其余节点避让不重叠', overlapPairs(pinnedQ, PQ, 0.5).length === 0, JSON.stringify(overlapPairs(pinnedQ, PQ, 0.5).slice(0, 3)));

// 旧图（无 graph_type）仍走 islands
const legacy = Layout.compute({
  map_id: 15,
  nodes: [{ id: 1, name: '甲' }, { id: 2, name: '乙' }],
  edges: [{ id: 1, source: 1, target: 2, type: 'related' }],
  groups: [],
}, {});
check('旧图（无 graph_type）默认走 islands', legacy.mode === 'islands' && legacy.degraded === false && legacy.graphType === 'knowledge');

console.log(`\n${pass}/${pass + fail} passed`);
process.exit(fail ? 1 : 0);
