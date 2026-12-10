// Nous card contract: subscription windows render as bars with an inline
// forecast marker; Money/Free quota are not bars; balance lives in the header.
const assert = require('node:assert/strict');
const {renderWidget} = require('./widget_renderer.cjs');

function nodes(tree, predicate) {
  if (!tree || typeof tree !== 'object') return [];
  if (Array.isArray(tree)) return tree.flatMap((x) => nodes(x, predicate));
  return [...(predicate(tree) ? [tree] : []), ...nodes(tree.props?.children, predicate)];
}
function primaryText(tree) {
  if (tree == null) return '';
  if (typeof tree !== 'object') return String(tree);
  if (Array.isArray(tree)) return tree.map(primaryText).join(' ');
  return primaryText(tree.props?.children);
}

let cases = 0;
for (const mode of ['clean', 'dense']) {
  for (const provider of [
    {account_balances: [{currency: 'USD', total_balance: 12.34}],
     windows: [{label: 'Money', used_percent: 70}, {label: 'Free quota', used_percent: null}]},
    {windows: []},
    {unavailable_reason: 'fetch-error', windows: [{label: 'Today', used_percent: 10}]},
  ]) {
    const tree = renderWidget({id: 'nous', component: 'row', mode, provider});
    // Money and Free quota never become bars; nothing else -> no bars at all.
    assert.equal(nodes(tree, (n) => n.props?.role === 'progressbar').length, 0);
    assert.equal(nodes(tree, (n) => n.type === 'input').length, 0);
    assert(!primaryText(tree).includes('Free quota'));
    assert(!primaryText(tree).includes('GET /api'));
    assert(!primaryText(tree).includes('Balance denominator'));
    if (provider.account_balances) assert(primaryText(tree).includes('$12.34'));
    cases++;
  }
}

const record = {
  account_balances: [{currency: 'USD', total_balance: 12.34}],
  windows: [
    {label: 'Money', used_percent: 70},
    {label: 'Free quota', used_percent: null},
    {label: 'Today', used_percent: 25.9, reset_at: new Date(Date.now() + 6 * 3_600_000).toISOString(),
     forecast: {projected_remaining: 47.6, verdict: 'fits', pace_unit: 'hour',
       rate_percent_per_hour: 2, safe_rate_per_hour: 12.35, span_hours: 3,
       observed_at: new Date().toISOString()}},
  ],
};
const nous = renderWidget({id: 'nous', component: 'row', provider: record});
const codex = renderWidget({id: 'openai-codex', component: 'row',
  provider: {windows: [{label: 'Session', used_percent: 50}]}});
const nousBars = nodes(nous, (n) => n.props?.role === 'progressbar');
const codexBar = nodes(codex, (n) => n.props?.role === 'progressbar')[0];
assert.equal(nousBars.length, 1);
assert.equal(nousBars[0].props.className, codexBar.props.className);
assert.equal(nousBars[0].props.children.props.className, codexBar.props.children.props.className);
assert.equal(Math.round(nousBars[0].props['aria-valuenow']), 74);
assert(primaryText(nous).includes('→ 47.6%'));
const chip = renderWidget({id: 'nous', component: 'chip', provider: record});
assert(nodes(chip, (n) => n.type === 'Tip').some((n) => primaryText(n.props.label).includes('→ 47.6%')));
console.log(`${cases} empty/money/unavailable renders + gauge bar, inline forecast and Codex shared-bar parity passed`);