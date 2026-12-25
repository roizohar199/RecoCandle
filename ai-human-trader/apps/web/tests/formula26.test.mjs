import assert from 'node:assert/strict';
import { test } from 'node:test';
import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { runnerImport } from 'vite';

Object.defineProperty(globalThis, 'localStorage', { value: { getItem: () => null }, configurable: true });
const { module: { Formula26Status } } = await runnerImport('./src/Formula26.tsx');
const levels = [{ kind: 'candle', level: 24500.25 }, { kind: 'swing', level: 24508.5 }];
const review = { ...levels[1], model: 'gpt-4.1-mini', action: 'SELL', approved: true, at: '2026-12-14T18:04:15Z' };
const base = { enabled: true, status: 'watching', levels, last_review: null };
const dynamic = { ...base, mode: 'dynamic_ticks', max_distance_points: 10, touch_points: 0.5, tick_ready: true };
const turn = { peak: 24508.5, trigger_last: 24507.5, trigger_bid: 24507.25, trigger_at: 1797271456.1,
  drop_last_ticks: 4, drop_bid_ticks: 3, quiet_ms: 280 };
const render = (data, props = {}) => renderToStaticMarkup(createElement(Formula26Status, {
  data, language: 'en', ...props,
})).replace(/<[^>]+>/g, '');

test('absent or disabled setup renders nothing and a pause hides stale signals', () => {
  for (const data of [undefined, null, { ...base, enabled: false }]) assert.equal(render(data), '');
  const paused = render({ ...base, status: 'candidate', last_review: review }, { paused: 'Disconnected' });
  assert.match(paused, /Disconnected/);
  assert.doesNotMatch(paused, /SELL|Ready|24,500/);
});

test('distinguishes data readiness, resistance levels, reversal and pending model review', () => {
  assert.match(render({ ...base, status: 'warming' }), /Waiting for 15m candles/);
  assert.match(render({ ...base, levels: [] }), /Waiting for a resistance level/);
  assert.match(render(base), /2\.6 · Short at resistance.*Waiting for a 15s reversal.*Candle 24,500\.25.*Downswing 24,508\.50/);
  const candidate = render({ ...base, status: 'candidate' }, { language: 'he' });
  assert.match(candidate, /שורט בהתנגדות.*מוכן לבדיקת המודל.*נר 24,500\.25.*מהלך ירידה 24,508\.50/);
  assert.doesNotMatch(candidate, /אישר|SELL/);
  assert.match(render({ ...base, status: 'error' }), /Check unavailable/);
});

test('model approval is separate from execution and expired entries are labeled', () => {
  const reviewed = { ...base, status: 'reviewed', last_review: review };
  const text = render(reviewed);
  assert.match(text, /Last review.*20:04:15.*Downswing 24,508\.50.*GPT-4\.1 Mini SELL.*Model approved the signal.*Entry history/);
  assert.doesNotMatch(text, /Fill confirmed|Entry confirmed|Order sent/);
  const expired = render(reviewed, { language: 'he', expired: true });
  assert.match(expired, /המודל אישר את האיתות.*הכניסה נחסמה/);
  assert.doesNotMatch(expired, /היסטוריית הכניסות/);
  for (const action of ['WAIT', 'SELL']) {
    const denied = render({ ...reviewed, last_review: { ...review, action, approved: false } });
    assert.match(denied, /2\.6 signal not approved/);
    assert.doesNotMatch(denied, /Model approved|Entry history/);
  }
});

test('only a complete backend configuration identifies dynamic mode and the two distinct ranges', () => {
  for (const data of [base, { ...dynamic, mode: 'classic' }, { ...dynamic, mode: undefined },
    { ...dynamic, max_distance_points: undefined }, { ...dynamic, touch_points: undefined },
    { ...dynamic, tick_ready: undefined }]) {
    assert.doesNotMatch(render(data), /Dynamic|Touch within|tick-confirmed/);
  }
  const he = render(dynamic, { language: 'he' });
  assert.match(he, /כניסה דינמית עד 10 נקודות מתחת להתנגדות.*נגיעה עד 0.5 נקודה מהרמה.*דחייה בנרות 15 שניות ולירידה בטיקים/);
  assert.match(render(dynamic), /Dynamic entry up to 10 points.*Touch within 0\.5 points.*15s rejection.*tick-confirmed/);
  assert.match(render({ ...dynamic, max_distance_points: 8 }), /Dynamic entry up to 8 points/);
});

test('tick collection, rejection, model approval and a blocked dynamic signal remain distinct', () => {
  assert.match(render({ ...dynamic, status: 'warming' }), /Waiting for 15m candles/);
  assert.match(render({ ...dynamic, tick_ready: false }), /Collecting ticks/);
  assert.match(render({ ...dynamic, levels: [] }), /Waiting for a resistance level/);
  const candidate = render({ ...dynamic, status: 'candidate' });
  assert.match(candidate, /15s rejection and drop confirmed by ticks.*Awaiting model review/);
  assert.doesNotMatch(candidate, /SELL|approved|Entry history/);
  const reviewed = { ...dynamic, status: 'reviewed', last_review: { ...review, turn } };
  assert.match(render(reviewed), /Last 4 · Bid 3.*GPT-4\.1 Mini SELL.*Model approved the signal/);
  const paused = render(reviewed, { paused: 'Disconnected' });
  assert.match(paused, /Disconnected/);
  assert.doesNotMatch(paused, /24,500|approved|Last 4|SELL/);
  const expired = render(reviewed, { language: 'he', expired: true });
  assert.match(expired, /ירידה מהשיא בטיקים.*המודל אישר את האיתות.*הכניסה נחסמה.*הירידה נחלשה/);
  assert.doesNotMatch(expired, /היסטוריית הכניסות/);
  assert.doesNotMatch(render({ ...base, status: 'reviewed', last_review: review }, { expired: true }), /decline/);
});
