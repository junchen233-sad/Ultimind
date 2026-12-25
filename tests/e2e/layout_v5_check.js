/* 布局引擎 v5 单测：折叠映射 foldMap（纯视图辅助，不改变布局坐标）。
 * 覆盖：课程侧枝子树 / 问题图 requires + step_uses 子树 / 知识点分组折叠映射为空 / 确定性。
 */
const path = require('path');
const Layout = require(path.join(__dirname, '..', '..', 'static', 'layout.js'));

let pass = 0;
let fail = 0;
function check(name, cond, detail) {
  if (cond) { pass += 1; console.log('PASS ' + name + (detail ? ' :: ' + detail : '')); }
  else { fail += 1; console.log('FAIL ' + name + (detail ? ' :: ' + detail : '')); }
}

/* ================================================================ 课程图：侧枝子树 */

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
check('课程图输出 foldMap 对象', C.foldMap && typeof C.foldMap === 'object' && !Array.isArray(C.foldMap));
const cFold = C.foldMap || {};
check('课程图折叠键都是可折叠的侧枝（不含主干）', Object.keys(cFold).every((k) => C.foldableIds.includes(Number(k)) && !C.trunkIds.includes(Number(k))),
  JSON.stringify(Object.keys(cFold)));
check('平面直角坐标系折叠子树 = 坐标系中的点 + 象限', JSON.stringify(cFold[7]) === JSON.stringify([12, 13]), JSON.stringify(cFold[7]));
check('折叠映射不含自身', Object.entries(cFold).every(([k, v]) => !v.includes(Number(k))));
check('叶子侧枝没有折叠项', !cFold[12] && !cFold[13] && !cFold[8]);
check('折叠映射后代按 id 升序', Object.values(cFold).every((v) => v.every((x, i) => i === 0 || v[i - 1] < x)));
check('课程图 foldMap 不改变坐标（两次结果一致）', JSON.stringify(C) === JSON.stringify(C2));

/* ================================================================ 问题图：requires + step_uses 子树 */

const qGraph = {
  map_id: 2,
  graph_type: 'question',
  nodes: [
    { id: 1, name: '求极限', node_kind: 'question', mastery: '' },
    { id: 2, name: '步骤①', node_kind: 'step', mastery: '' },
    { id: 3, name: '步骤②', node_kind: 'step', mastery: '' },
    { id: 4, name: '夹逼定理', node_kind: 'concept', mastery: '' },
    { id: 5, name: '不等式', node_kind: 'concept', mastery: 'known' },
    { id: 6, name: '绝对值', node_kind: 'concept', mastery: 'known' },
    { id: 7, name: '极限', node_kind: 'concept', mastery: '' },
    { id: 8, name: '答案 1', node_kind: 'answer', mastery: '' },
  ],
  edges: [
    { id: 1, source: 1, target: 2, type: 'has_step' },
    { id: 2, source: 1, target: 3, type: 'has_step' },
    { id: 3, source: 2, target: 3, type: 'step_next' },
    { id: 4, source: 2, target: 4, type: 'step_uses' },
    { id: 5, source: 4, target: 5, type: 'requires' },
    { id: 6, source: 5, target: 6, type: 'requires' },
    { id: 7, source: 1, target: 8, type: 'has_answer' },
  ],
  groups: [],
};
const Q = Layout.compute(qGraph, {});
check('问题图分派到 question-dag', Q.mode === 'question-dag', Q.mode);
const qFold = Q.foldMap || {};
check('夹逼定理折叠子树 = 不等式 + 绝对值（沿 requires 传递）', JSON.stringify(qFold[4]) === JSON.stringify([5, 6]), JSON.stringify(qFold[4]));
check('不等式折叠子树 = 绝对值', JSON.stringify(qFold[5]) === JSON.stringify([6]), JSON.stringify(qFold[5]));
check('步骤②折叠子树 = 夹逼定理及其 requires 子树', JSON.stringify(qFold[2]) === JSON.stringify([4, 5, 6]), JSON.stringify(qFold[2]));
check('问题节点 / 答案 / 无下级概念没有折叠项', !qFold[1] && !qFold[8] && !qFold[7] && !qFold[6]);
check('问题图折叠键都属于 foldableIds', Object.keys(qFold).every((k) => Q.foldableIds.includes(Number(k))), JSON.stringify(Object.keys(qFold)));

/* ================================================================ 知识点图：按分组折叠，foldMap 为空 */

const kGraph = {
  map_id: 3,
  graph_type: 'knowledge',
  nodes: [
    { id: 1, name: '光合作用', group_id: 20, mastery: '' },
    { id: 2, name: '光反应', group_id: 20, mastery: '' },
    { id: 3, name: '暗反应', group_id: 21, mastery: '' },
    { id: 4, name: 'ATP', group_id: 21, mastery: 'known' },
  ],
  edges: [
    { id: 1, source: 2, target: 1, type: 'part_of' },
    { id: 2, source: 1, target: 3, type: 'derives' },
    { id: 3, source: 2, target: 4, type: 'derives' },
  ],
  groups: [
    { id: 20, name: '概述与光反应', hub_id: 1 },
    { id: 21, name: '暗反应', hub_id: 3 },
  ],
};
const K = Layout.compute(kGraph, {});
check('知识点图分派到 islands', K.mode === 'islands', K.mode);
check('知识点图 foldMap 为空（按分组折叠）', K.foldMap && Object.keys(K.foldMap).length === 0, JSON.stringify(K.foldMap));
check('知识点图 foldableIds 即分组岛 id', K.foldableIds.length === K.clusters.length && K.foldableIds.every((id) => K.clusters.some((c) => c.id === id)),
  `${K.foldableIds.join(',')} / ${K.clusters.map((c) => c.id).join(',')}`);
check('知识点图每个分组岛都有成员节点（折叠后可显示 +N）', K.clusters.every((c) => Array.isArray(c.nodeIds) && c.nodeIds.length > 0),
  K.clusters.map((c) => `${c.id}:${c.nodeIds.length}`).join(' '));

/* ================================================================ 空图 / 降级：foldMap 始终存在 */

const E = Layout.compute({ map_id: 4, graph_type: 'knowledge', nodes: [], edges: [] }, {});
check('空图 foldMap 为空对象', E.foldMap && Object.keys(E.foldMap).length === 0);
const D = Layout.compute({ map_id: 5, graph_type: 'question', nodes: [{ id: 1, name: '无题目', node_kind: 'concept' }], edges: [] }, {});
check('降级为 islands 时 foldMap 仍为空对象', D.degraded === true && D.foldMap && Object.keys(D.foldMap).length === 0, `${D.mode}/${D.degraded}`);

console.log(`\n${pass}/${pass + fail} passed`);
if (fail) process.exit(1);
