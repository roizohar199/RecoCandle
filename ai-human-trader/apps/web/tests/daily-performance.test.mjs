import assert from 'node:assert/strict';
import { test } from 'node:test';
import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { runnerImport } from 'vite';

const { Response, AbortController } = globalThis;
Object.defineProperty(globalThis, 'localStorage', { value: { getItem: () => null }, configurable: true });
const { module: { groupJournal, dailyRows, israelDay, readJournal } } = await runnerImport('./src/performanceRows.ts');
const { module: { PerformanceTable, DayBreakdown } } = await runnerImport('./src/DailyPerformance.tsx');
const { module: { HistoricalLearning } } = await runnerImport('./src/HistoricalLearning.tsx');
const sample = { id: 'a', symbol: 'CME_MINI:NQH2027', quantity: 1, closed: true,
  gross_pnl_usd: 150, decided_at: '2026-12-14T21:59:59Z' };
const old = { ...sample, id: 'old', decided_at: '2026-12-11T10:00:00+02:00' };
const day = '2026-12-15';
const markup = (component, props) => renderToStaticMarkup(createElement(component, props)).replace(/<[^>]+>/g, '');

test('Israel calendar handles winter, summer and UTC timestamps independently of browser time zone', () => {
  assert.equal(israelDay(sample.decided_at), '2026-12-14');
  assert.equal(israelDay('2026-12-14T22:00:00Z'), '2026-12-15');
  assert.equal(israelDay('2026-07-09T21:00:00Z'), '2026-07-10');
  assert.equal(israelDay('2026-07-09T23:59:59+03:00'), '2026-07-09');
});

test('count by result sign, not exit type, ignore open and missing results, MNQ, duplicate IDs', () => {
  const rows = groupJournal([sample, sample, { ...sample, id: 'b', gross_pnl_usd: -50, quantity: 2 },
    { ...sample, id: 'c', gross_pnl_usd: 0, quantity: null }, { ...sample, id: 'd', closed: false },
    { ...sample, id: 'e', gross_pnl_usd: null }, { ...sample, id: 'f', symbol: 'CME_MINI:MNQH2027' },
    { ...sample, id: 'g', quantity: 0, exit_kind: 'Stop Loss', gross_pnl_usd: 10 }]);
  assert.deepEqual(rows, [{ key: '2026-12-14', entries: 6, closed: 4, wins: 2, losses: 1, flat: 1,
    gross_usd: 110, net_count: 2, net_usd: 90.7, detail: {
      winsCents: 16000, lossesCents: -5000, feesCents: 930, sizes: {
        1: { count: 1, cents: 15000 }, 2: { count: 1, cents: -5000 }, unknown: { count: 2, cents: 1000 },
      },
    } }]);
  assert.match(markup(DayBreakdown, { row: rows[0], language: 'he' }), /רק עסקאות בכמות ידועה/);
});

test('more wins than losses can still lose when the two larger positions dominate', () => {
  const [row] = groupJournal([ ...Array(11).fill(150), 275, ...Array(6).fill(-150), -165, -780, -1040, null ]
    .map((gross_pnl_usd, i) => ({ ...sample, gross_pnl_usd, id: String(i), quantity: i >= 19 ? 4 : 1 })));
  assert.equal(row.net_usd, -1043.7);
  assert.equal(row.detail.sizes[1].cents, 86000);
  assert.equal(row.detail.sizes[4].cents, -182000);
  const detail = markup(DayBreakdown, { row, language: 'he' });
  for (const field of ['160.42', '320.56', '83.70', '4 חוזים', '1,043.70', 'נכללו בחישוב · 1']) {
    assert.ok(detail.includes(field), detail);
  }
});

test('prefer reconciled archive over raw journal on a covered date and list newest first', () => {
  const archive = groupJournal([{ ...old, gross_pnl_usd: -35 }]);
  const rows = dailyRows(archive, groupJournal([old, sample]), day);
  assert.deepEqual(rows.map(r => r.key), [day, '2026-12-14', '2026-12-11']);
  assert.equal(rows[2].gross_usd, -35);
  assert.equal(rows[0].closed, 0);
  assert.equal(rows[0].net_usd, null);
  assert.equal(dailyRows([], groupJournal([sample]), '2026-12-14').length, 1);
});

test('walk pages until the historical sample, tolerating overlap at page boundaries', async t => {
  const pages = [[sample], [sample, { ...sample, id: 'b' }, old]];
  const calls = [];
  t.mock.method(globalThis, 'fetch', async url => {
    calls.push(url);
    return Response.json({ entries: pages.shift(), has_more: true });
  });
  const rows = await readJournal('2026-12-11', new AbortController().signal);
  assert.deepEqual(calls, ['/api/lean/entries?page=1', '/api/lean/entries?page=2']);
  assert.equal(rows.length, 1);
  assert.equal(rows[0].closed, 2);
  assert.equal(rows[0].net_usd, 293.80);
});

test('an unreadable later page cannot report a partial day as complete', async t => {
  t.mock.method(globalThis, 'fetch', async url => url.endsWith('1') ?
    Response.json({ entries: [sample], has_more: true }) : new Response('', { status: 503 }));
  await assert.rejects(() => readJournal('', new AbortController().signal), /unavailable/);
});

test('date is the default, even when other research groupings are available', () => {
  const study = { end: '2026-12-11', groups: { day: groupJournal([old]), side: [{ key: 'BUY' }] } };
  const text = markup(HistoricalLearning, { study, language: 'he', today: day, revision: '1' });
  assert.match(text, /רווח והפסד יומי/);
  assert.match(text, /תאריך בישראל/);
  assert.match(text, /כיוון/);
  assert.match(markup(HistoricalLearning, { language: 'en', today: day, revision: '0' }), /Daily NQ profit/);
});

test('net subset is clearly labeled, missing results are not losses or zero profit', () => {
  const rows = dailyRows([], groupJournal([sample, { ...sample, id: 'other', quantity: null }]), day);
  const text = markup(PerformanceTable, { rows, today: day, language: 'he' });
  assert.match(text, /אין כניסות ביומן/);
  assert.match(text, /חלקי · 1\/2/);
  assert.match(text, /\+\$146\.90/);
  assert.match(text, /100\.0%/);
  assert.match(markup(PerformanceTable, { rows, today: day, language: 'en' }), /Partial · 1\/2/);
});
