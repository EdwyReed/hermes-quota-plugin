// Regression guard for the Nous card layout:
//  - Money and Free quota are not bars; the USD balance sits in the header.
//  - One bar per subscription window (Today / This week / This month).
//  - Forecast is a small inline "→ N%" marker on the same row, not paragraphs,
//    confidence labels or detail lists.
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

const future = (hours) => new Date(Date.now() + hours * 3_600_000).toISOString();
const provider = {
  account_balances: [{currency: 'USD', total_balance: 12.34}],
  windows: [
    {label: 'Money', used_percent: 70},
    {label: 'Free quota', used_percent: null},
    {label: 'Today', used_percent: 25.9, reset_at: future(6),
     forecast: {projected_percent: 52.4, verdict: 'fits', sample_count: 8,
       local_rate_percent_per_hour: 2.5}},
    {label: 'This week', used_percent: 22.2, reset_at: future(7 * 24),
     forecast: {projected_percent: 74.5, verdict: 'fits', sample_count: 14,
       local_rate_percent_per_hour: 0.125}},
    {label: 'This month', used_percent: 8.75, reset_at: future(28 * 24),
     forecast: {projected_percent: 18.4, verdict: 'fits', sample_count: 15,
       local_rate_percent_per_hour: 0.0625}},
  ],
};

for (const mode of ['clean', 'dense']) {
  const tree = renderWidget({id: 'nous', component: 'row', mode, provider});
  const text = primaryText(tree);
  for (const label of ['Today', 'This week', 'This month']) {
    assert(text.includes(label), `${mode}: missing ${label}`);
  }
  assert(!text.includes('Free quota'), `${mode}: Free quota must be gone`);
  assert(!text.includes('Money'), `${mode}: Money must not be a bar/label here`);
  assert(text.includes('$12.34'), `${mode}: balance value missing from header`);
  const bars = nodes(tree, (n) => n.props?.role === 'progressbar');
  assert.equal(bars.length, 3, `${mode}: bars`);
  // Today's remaining bar + the inline projection marker with its local pace.
  assert.equal(Math.round(bars[0].props['aria-valuenow']), 74);
  assert(text.includes('→ 47.6% (2.5%/h)'), `${mode}: inline forecast marker/pace missing`);
  // Weekly/monthly windows state their pace per day, not per hour.
  assert(text.includes('→ 25.5% (3.0%/d)'), `${mode}: weekly pace missing`);
  assert(text.includes('→ 81.6% (1.5%/d)'), `${mode}: monthly pace missing`);
  // No long-form extras anywhere in the visible row.
  for (const noise of ['confidence', 'samples', 'низкая', 'Projected']) {
    assert(!text.includes(noise), `${mode}: unexpected text ${noise}`);
  }
  // Layout A keeps reset times visible in both modes.
  assert.equal(nodes(tree, (n) => 'data-window-reset' in (n.props || {})).length, 3);

  const codex = renderWidget({id: 'openai-codex', component: 'row', mode,
    provider: {windows: [{label: 'Session', used_percent: 50, reset_at: future(3),
      forecast: {projected_percent: 80, verdict: 'fits', local_rate_percent_per_hour: 1.0}}],
      details: ['Session: прогноз ≈80.0% (впишется), сейчас осталось ≈50.0%', 'Plan notes']}});
  const codexBar = nodes(codex, (n) => n.props?.role === 'progressbar')[0];
  assert.equal(bars[0].props.className, codexBar.props.className, 'shared bar styling');
  // The marker is not Nous-only: every provider's bar carries it, with pace.
  assert(primaryText(codex).includes('→ 20% (1.0%/h)'), `${mode}: codex forecast marker missing`);
  // ...but the long forecast sentence belongs to CLI output, not the card.
  assert(!primaryText(codex).includes('прогноз'), `${mode}: forecast sentence leaked into card`);
}
console.log('Nous card: balance in header, 3 gauge bars, inline forecast markers');
