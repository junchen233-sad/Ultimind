/* 布局引擎 v3 单测：持久分组、钉住坐标节点、引用不影响布局、确定性。 */
const path = require('path');
const Layout = require(path.join(__dirname, '..', '..', 'static', 'layout.js'));

let pass = 0, fail = 0;
function check(name, cond, detail) {
  if (cond) { pass++; console.log('PASS ' + name + (detail ? ' :: ' + detail : '')); }
  else { fail++; console.log('FAIL ' + name + (detail ? ' :: ' + detail : '')); }
}

const graph = {
  map_id: 1,
  nodes: [
    { id: 1, name: '概念一', group_id: 10, pos_x: null, pos_y: null },
    { id: 2, name: '概念二', group_id: 10, pos_x: null, pos_y: null },
    { id: 3, name: '概念三', group_id: 10, pos_x: null, pos_y: null },
    { id: 4, name: '概念四', group_id: null, pos_x: null, pos_y: null },
    { id: 5, name: '概念五', group_id: null, pos_x: null, pos_y: null },
    { id: 6, name: '钉住概念', group_id: null, pos_x: 500, pos_y: -300 },
    { id: 7, name: '孤立概念', group_id: null, pos_x: null, pos_y: null },
    { id: 8, name: '钉住且带组', group_id: 10, pos_x: -240, pos_y: 180 },
  ],
  edges: [
    { id: 1, source: 1, target: 2, type: 'related' },
    { id: 2, source: 2, target: 3, type: 'related' },
    { id: 3, source: 4, target: 5, type: 'causal' },
    { id: 4, source: 2, target: 4, type: 'related' },
    { id: 5, source: 6, target: 1, type: 'related' },
    { id: 6, source: 8, target: 5, type: 'related' },
  ],
  groups: [{ id: 10, name: '手动组', hub_id: 1 }],
  refs: [{ id: 1, concept_id: 1, x: 300, y: 200, concept_name: '概念一' }],
};

const L = Layout.compute(graph, {});
const L2 = Layout.compute(graph, {});

// 1. 持久分组
const g10 = L.clusters.find((c) => c.persistentId === 10);
check('持久分组成为固定岛', !!g10, g10 ? JSON.stringify({ name: g10.name, hub: g10.hub, nodeIds: g10.nodeIds, label: g10.label }) : 'missing');
check('持久分组包含 group_id 匹配且未钉住的成员', !!g10 && JSON.stringify(g10.nodeIds.slice().sort((a, b) => a - b)) === JSON.stringify([1, 2, 3]));
check('持久分组使用指定枢纽', !!g10 && g10.hub === 1);
check('持久分组标题使用分组名', !!g10 && String(g10.label).includes('手动组'));

// 2. 钉住的节点各自成岛并固定在给定坐标
const pinned6 = L.clusters.find((c) => c.pinned && c.nodeIds.includes(6));
const pinned8 = L.clusters.find((c) => c.pinned && c.nodeIds.includes(8));
check('钉住节点单独成岛（pinned=true）', !!pinned6 && !!pinned8);
check('钉住节点的岛预置 fixed 坐标', !!pinned6 && pinned6.fixed && pinned6.fixed.x === 500 && pinned6.fixed.y === -300, pinned6 ? JSON.stringify(pinned6.fixed) : '');
check('钉住且带 group_id 的节点不参与手动分组', !!pinned8 && !!g10 && !g10.nodeIds.includes(8));
const n6 = L.nodes[6];
check('钉住节点最终坐标等于给定坐标', !!n6 && Math.abs(n6.x - 500) < 0.6 && Math.abs(n6.y + 300) < 0.6, n6 ? `${n6.x},${n6.y}` : 'missing');
const n8 = L.nodes[8];
check('第二个钉住节点坐标也固定', !!n8 && Math.abs(n8.x + 240) < 0.6 && Math.abs(n8.y - 180) < 0.6, n8 ? `${n8.x},${n8.y}` : 'missing');
check('钉住的岛 rect 中心与坐标一致', !!pinned6 && !!pinned6.rect && Math.abs(pinned6.rect.cx - 500) < 0.6 && Math.abs(pinned6.rect.cy + 300) < 0.6, pinned6 && pinned6.rect ? `${pinned6.rect.cx},${pinned6.rect.cy}` : '');

// 3. 其余自动分组 / 游离概念
const auto = L.clusters.find((c) => !c.persistentId && !c.pinned && c.nodeIds.includes(4) && c.nodeIds.includes(5));
check('未分组节点仍由自动聚类成岛', !!auto);
const iso = L.clusters.find((c) => c.isolated);
check('孤立节点归入游离岛', !!iso && iso.nodeIds.includes(7) && !iso.nodeIds.includes(6));

// 4. 岛之间不重叠（含钉住岛）
function overlap(a, b) {
  return a.x1 < b.x2 - 0.5 && b.x1 < a.x2 - 0.5 && a.y1 < b.y2 - 0.5 && b.y1 < a.y2 - 0.5;
}
let anyOverlap = null;
for (let i = 0; i < L.clusters.length; i++) for (let j = i + 1; j < L.clusters.length; j++) {
  if (overlap(L.clusters[i].rect, L.clusters[j].rect)) anyOverlap = [L.clusters[i].name, L.clusters[j].name];
}
check('岛之间互不重叠（含固定岛）', !anyOverlap, anyOverlap ? JSON.stringify(anyOverlap) : '');

// 5. 删掉手动分组后不再有固定分组
const L3 = Layout.compute(Object.assign({}, graph, { groups: [] }), {});
check('移除 groups 后不再有持久分组', !L3.clusters.some((c) => c.persistentId !== null && c.persistentId !== undefined));

// 6. 确定性
check('相同输入两次计算结果完全一致', JSON.stringify(L) === JSON.stringify(L2));

// 7. refs 不影响布局节点集合
check('refs 不进入布局节点', Object.keys(L.nodes).length === graph.nodes.length && !L.nodes[100]);

// 8. 无坐标节点时不应有 pinned 岛
const L4 = Layout.compute(Object.assign({}, graph, { nodes: graph.nodes.map((n) => Object.assign({}, n, { pos_x: null, pos_y: null })), groups: [] }), {});
check('无钉住坐标时没有 pinned 岛', !L4.clusters.some((c) => c.pinned));

console.log(`\n${pass}/${pass + fail} passed`);
process.exit(fail ? 1 : 0);
