import assert from 'node:assert/strict';
import { test } from 'node:test';
import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { runnerImport } from 'vite';

Object.defineProperty(globalThis, 'localStorage', { value: { getItem: () => null }, configurable: true });
const { module: { EntryHistoryTable, UnconfirmedDispatches } } = await runnerImport('./src/EntryHistory.tsx');
const { module: { groupJournal } } = await runnerImport('./src/performanceRows.ts');

const trade = {
  id: 'entry', order_id: '100', symbol: 'NQH2027', quantity: 1, side: 'SELL',
  decided_at: '2026-12-16T21:18:47Z', closed: true, exit_kind: 'Manual', gross_pnl_usd: 45,
};
function cells(overrides, language = 'en') {
  const html = renderToStaticMarkup(createElement(EntryHistoryTable, { entries: [{ ...trade, ...overrides }], language }));
  return Array.from(html.matchAll(/<td[^>]*>(.*?)<\/td>/gs), m => m[1].replace(/<[^>]+>/g, ''));
}

test('attempts and fills with unverified protection are distinct from completed trades', () => {
  const attempts = [{ ...trade, dispatch_id: 'dispatch', setup: 'other' }];
  const html = renderToStaticMarkup(createElement(UnconfirmedDispatches, { attempts, language: 'he' }));
  assert.match(html, /ללא מילוי מאומת/);
  assert.match(html, /NQH2027/);
  assert.doesNotMatch(html, /45\.00/);
  assert.equal(renderToStaticMarkup(createElement(UnconfirmedDispatches, { attempts: [], language: 'he' })), '');
  const row = cells({ closed: false, gross_pnl_usd: null, execution_observation: {
    risk_fill: { issue: 'bracket_link', quantity: 4, fill_price: 27538.50, planned_risk_usd: null },
  } }, 'he');
  assert.match(row[5], /היציאות טרם אומתו/);
});

test('manual closes display their own label and signed gross P&L in both languages', () => {
  for (const [language, label] of [['he', 'סגירה ידנית'], ['en', 'Manual close']]) {
    for (const [gross, expected] of [[45, '+$45.00'], [-20, '-$20.00'], [0, '$0.00']]) {
      const row = cells({ gross_pnl_usd: gross }, language);
      assert.equal(row[5], label);
      assert.equal(row[7], expected);
    }
  }
});

test('the common journal shows the execution platform, chosen account and fill prices', () => {
  const row = cells({ execution_venue: 'ninjatrader', execution_account: 'Eval-42', entry_fill_price: 27500,
    stop_price: 27507.50, target_price: 27492.50, exit_fill_price: 27495.50, exit_order_id: '101' });
  assert.match(row[1], /NinjaTrader.*Eval-42/);
  assert.match(row[8], /Entry fill 27500\.00.*SL 27507\.50.*TP 27492\.50.*Exit fill 27495\.50.*101/);
  assert.match(cells({ execution_venue: 'tradingview' })[1], /TradingView/);
});

test('only explicitly confirmed manual exits are labeled manual', () => {
  assert.equal(cells({ exit_kind: 'Take Profit' })[5], 'TP');
  assert.equal(cells({ exit_kind: 'Stop Loss' })[5], 'SL');
  assert.equal(cells({ exit_kind: 'Market' })[5], 'Unverified');
  assert.equal(cells({ exit_kind: null, gross_pnl_usd: null }, 'he')[5], 'לא אומת');
  assert.equal(cells({ closed: false, gross_pnl_usd: null }, 'he')[5], 'ממתין ליציאה');
});

test('manual exit distinguishes the closing fill from the ticket disappearing', () => {
  const evidence = { order_type: 'Market', verified_flat_reads: 2, before_activation: true,
    cancelled_stop_id: '202', cancelled_target_id: '203', ticket_return: { close_requested: false } };
  const record = { exit_order_id: '204', exit_fill_price: 28059.75, execution_observation: { manual_exit: evidence } };
  const he = cells(record, 'he')[5];
  assert.match(he, /סגירה ידנית.*204.*28059.75.*SL 202.*TP 203.*לפני ששתי היציאות.*ללא בקשת הבוט/);
  evidence.ticket_return.close_requested = true;
  assert.match(cells(record)[5], /after a bot request/);
  assert.equal(cells({ ...record, exit_kind: 'Stop Loss' })[5], 'SL');
  evidence.verified_flat_reads = 1;
  assert.equal(cells(record)[5], 'Manual close');
});

test('only reversals with explicit 2.6 evidence carry the level badge', () => {
  const reversal = { setup: 'reversal' };
  const formula26_confirmation = { kind: 'candle', level: 24500.25, high: 24490.25, low: 24464.25, confirmed_at: 1797271455 };
  assert.equal(cells(reversal)[4], 'Reversal');
  assert.equal(cells({ ...reversal, formula26_confirmation: null }, 'he')[4], 'היפוך');
  assert.equal(cells({ ...reversal, formula26_confirmation })[4], 'Reversal 2.6 · Candle 24,500.25');
  assert.equal(cells({ ...reversal, formula26_confirmation }, 'he')[4], 'היפוך 2.6 · נר 24,500.25');
});

test('daily totals include verified manual exits once, with fees per contract', () => {
  const loss = { ...trade, id: 'second', order_id: '200', quantity: 4, gross_pnl_usd: -100 };
  assert.deepEqual(groupJournal([trade, loss, trade]), [{
    key: '2026-12-16', entries: 2, closed: 2, wins: 1, losses: 1, flat: 0,
    gross_usd: -55, net_count: 2, net_usd: -70.5,
    detail: { winsCents: 4500, lossesCents: -10000, feesCents: 1550,
      sizes: { 1: { count: 1, cents: 4500 }, 4: { count: 1, cents: -10000 } } },
  }]);
});

test('confirmed dynamic 2.6 entries show their own peak, timing and price evidence', () => {
  const evidence = { kind: 'swing', level: 24500.25, high: 24490.25, low: 24464.25, confirmed_at: 1797271455 };
  const turn = { peak: 24500.5, trigger_last: 24499.5, trigger_bid: 24499.25, trigger_at: 1797271456.1,
    drop_last_ticks: 4, drop_bid_ticks: 3, quiet_ms: 280 };
  const data = { setup: 'reversal', formula26_confirmation: { ...evidence, turn } };
  const row = cells(data);
  assert.match(row[4], /2\.6 · Downswing 24,500\.25.*Dynamic entry.*15s reversal.*Peak 24,500\.50.*280 ms/);
  assert.match(row[4], /Last 4 · Bid 3.*Tick confirmation at.*Last 24,499\.50 · Bid 24,499\.25/);
  assert.match(cells(data, 'he')[4], /כניסה דינמית · אישור בטיקים.*שיא התנועה.*ירידה מהשיא בטיקים/);
  assert.equal(row[5], 'Manual close');
  for (const proof of [null, {}, { ...turn, trigger_bid: null }]) {
    assert.doesNotMatch(cells({ ...data, formula26_confirmation: { ...evidence, turn: proof } })[4],
      /Dynamic entry|undefined|NaN/);
  }
});
