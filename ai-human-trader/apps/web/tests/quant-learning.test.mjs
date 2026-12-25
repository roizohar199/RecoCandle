import assert from 'node:assert/strict';
import { test } from 'node:test';
import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { runnerImport } from 'vite';

Object.defineProperty(globalThis, 'localStorage', { value: { getItem: () => null }, configurable: true });
const { module: { QuantStatus } } = await runnerImport('./src/QuantStatus.tsx');
const engine = { enabled: true, status: 'ready', version: 'v1', trained: 4, registered: 26, filters: 0 };
const keys = ['breakout', 'pullback', 'reversal', 'retest', 'range', 'other', 'absorption', 'roi_nq',
  'sir', 'breaker_block', 'dalton_acceptance', 'dalton_rejection'].flatMap(id => [id + ':LONG', id + ':SHORT'])
  .concat('prior_high_short:SHORT', 'formula26:SHORT');
const groups = keys.map(key => ({ key, n: 0, days: 0, tp: 0, sl: 0, timeout: 0, state: 'insufficient',
  reason: 'no_samples', calibration_n: 0, test_n: 0, brier_raw: null, brier_calibrated: null, archive_n: 42 }));
Object.assign(groups[0], { n: 180, days: 20, tp: 105, sl: 70, timeout: 5, state: 'calibrated', reason: 'verified',
  calibration_n: 36, test_n: 32, brier_raw: 0.18842, brier_calibrated: 0, archive_n: 17 });
Object.assign(groups[1], { n: 60, days: 8, tp: 35, sl: 25, state: 'trained', reason: 'need_calibration' });
const learning = { status: 'ready', through: '2026-12-22', updated_at: '2026-12-23T04:30:00Z',
  trained: 2, calibrated: 1, groups };
const render = (data, language = 'en') =>
  renderToStaticMarkup(createElement(QuantStatus, { language, data: { ...engine, ...data } }));
const text = html => html.replace(/<[^>]+>/g, '');

test('one collapsed report covers all 26 setup and side pairs independently of filtering', () => {
  const html = render({ learning });
  assert.match(html, /<details class="[^"]+"><summary>/);
  assert.equal(html.match(/scope="row"/g).length, 26);
  assert.match(text(html), /No entries blocked by Quant.*4\/26.*Trained 2\/26 · Calibrated 1\/26.*2026-12-22/);
  assert.match(text(html), /06:30:00.*Historical TradingView simulations are counted separately.*NinjaTrader/);
  assert.match(text(html), /Breakout · Long.*Breakout · Short.*ROI NQ · Long.*2\.6 · Short/);
  assert.doesNotMatch(html, /2\.6<\/bdi> · Long|<button|Filtered by Quant/);
});

test('distinguishes exact and virtual samples, missing scores and measured zero', () => {
  const rows = render({ learning }).split('<tbody>')[1].split('</tr>');
  assert.match(rows[0], /Calibrated.*Calibration verified on test data/);
  assert.deepEqual([...rows[0].matchAll(/<td>([^<]+)<\/td>/g)].map(match => match[1]),
    ['180', '20', '105', '70', '5', '36', '32', '0.1884', '0.0000', '17']);
  assert.match(rows[1], /Trained.*More calibration data needed/);
  assert.match(rows[2], /Insufficient data.*No exact samples.*<td>0<\/td>.*<td>—<\/td><td>—<\/td><td>42<\/td>/);
});

test('Hebrew labels preserve direction, cutoff, counts and the reason calibration was withheld', () => {
  const html = render({ learning: { ...learning, groups: [groups[0],
    { ...groups[1], reason: 'calibration_not_better' }, ...groups.slice(2)] } }, 'he');
  assert.match(html, /כוילו <bdi dir="ltr">1\/26<\/bdi>.*נתונים עד.*2026-12-22/);
  assert.match(text(html), /פריצה · לונג.*אומת על נתוני בדיקה.*פריצה · שורט.*הכיול לא שיפר את הציון/);
  assert.match(text(html), /אין דוגמאות מדויקות.*2\.6 · שורט/);
});

test('missing data and non-ready reports cannot imply a fresh calibration result', () => {
  assert.doesNotMatch(render({}), /<details|Calibrated/);
  assert.doesNotMatch(render({ status: 'unavailable', learning }), /<details|Calibrated|Learning by/);
  for (const [status, label] of [['running', 'Updating'], ['waiting', 'Waiting for data'], ['failed', 'Update failed']]) {
    const empty = render({ learning: { ...learning, status, groups: [] } });
    assert.ok(empty.includes(label));
    assert.doesNotMatch(empty, /<table|Calibrated|Last report/);
    const prior = text(render({ learning: { ...learning, status } }));
    assert.ok(prior.includes(label + ' · Last report'));
  }
});

test('only a pair forecast with a measured probability gets an explicit calibration label', () => {
  const latest = { setup: 'breakout', side: 'LONG', p_tp: 0, ev: null, action: 'DEFER', estimate: 'pair',
    at: '2026-12-23T04:30:00Z', reason: 'unvalidated', train_n: 180, calibrated: true };
  assert.match(render({ latest }), /Calibrated estimate.*Standard entry rules apply.*Entry filtering awaits validation.*0\.0%/);
  assert.match(render({ latest: { ...latest, calibrated: false } }, 'he'), /אומדן ללא כיול/);
  for (const change of [{ calibrated: undefined }, { estimate: 'historical_prior' }, { p_tp: null }, { p_tp: -1 }]) {
    assert.doesNotMatch(render({ latest: { ...latest, ...change } }), /calibrated estimate/i);
  }
});

test('a TradingView archive estimate never substitutes for a missing NinjaTrader prediction', () => {
  const archive = { source: 'tv_1s_technical_proxy', n: 42, p_tp: 0.61, ev: 765.43, calibrated: true };
  const latest = { setup: 'roi_nq', side: 'LONG', action: 'DEFER', at: '2026-12-23T04:30:00Z',
    p_tp: null, ev: null, estimate: 'unavailable', reason: 'insufficient_history', train_n: 0, archive };
  const he = render({ latest }, 'he');
  assert.match(he, /אומדן טכני מ־TradingView.*TP 61\.0%/);
  assert.doesNotMatch(he, /765|תוחלת|משוערת ל־TP|מכויל/);
  const both = render({ latest: { ...latest, estimate: 'pair', train_n: 180, p_tp: 0.53 } });
  assert.match(both, /NinjaTrader · Estimated TP probability.*53\.0%.*TradingView technical estimate.*TP 61\.0%/);
  for (const change of [{ n: 0 }, { source: 'unknown' }, { p_tp: 2 }, { p_tp: null }]) {
    assert.doesNotMatch(render({ latest: { ...latest, archive: { ...archive, ...change } } }), /TradingView|%/);
  }
});

test('detector tapes, trading setup history and delayed replays remain visibly distinct', () => {
  const latest = { setup: 'absorption', side: 'LONG', action: 'DEFER', at: '2026-12-23T04:30:00Z',
    p_tp: null, ev: null, estimate: 'unavailable', reason: 'insufficient_history', train_n: 0,
    detector: { source: 'nt_detector_proxy', n: 262, p_tp: 0.41, ev: 555.55 } };
  const one = { ...groups[2], detector_n: 262, detector_state: 'calibrated',
    archive_state: 'trained' };
  const output = text(render({ latest, learning: { ...learning, status: 'waiting',
    pending_days: ['2026-12-18'], groups: [one] } }));
  assert.match(output, /NT detector replay.*TP 41\.0%/);
  assert.match(output, /Awaiting tick history.*2026-12-18/);
  assert.match(output, /No exact samples.*42Trained.*262Calibrated/);
  assert.doesNotMatch(output, /555|Expected net per contract/);
});
