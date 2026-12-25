import assert from 'node:assert/strict';
import { test } from 'node:test';
import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { runnerImport } from 'vite';

Object.defineProperty(globalThis, 'localStorage', { value: { getItem: () => null }, configurable: true });
const { module: { QuantStatus } } = await runnerImport('./src/QuantStatus.tsx');
const state = { enabled: true, status: 'ready', version: 'v1', trained: 4, registered: 26, filters: 0 };
const latest = { setup: 'breakout', side: 'SHORT', p_tp: 0.515, ev: -2.5, action: 'DEFER',
  at: '2026-12-22T14:30:00Z', reason: 'unvalidated', train_n: 43 };
const render = (data, language = 'he') => renderToStaticMarkup(createElement(QuantStatus, { language, data }));

test('distinguishes a historical prior from a model with independent training', () => {
  const html = render({ ...state, latest: { ...latest, estimate: 'historical_prior', train_n: 0,
    reason: 'insufficient_history', uncertainty: 0.63, regime: 'trend', volatility: 'low' } });
  assert.match(html, /אומדן היסטורי בלבד/);
  assert.match(html, /מגמה.*תנודתיות נמוכה.*0.63/);
  assert.doesNotMatch(html, /נחסם במנוע/);
});

test('distinguishes a negative score from an actual veto', () => {
  const html = render({ ...state, latest: { ...latest, model_reason: 'nonpositive_ev' } });
  assert.match(html, /דוגמאות לאימון.*43/);
  assert.match(html, /מתחת לסף המודל/);
  assert.doesNotMatch(html, /נחסם במנוע/);
});

test('missing or stale state cannot claim that the engine is ready', () => {
  assert.match(render(undefined), /מנוע כמותי טרם נטען/);
  assert.match(render(null, 'en'), /not loaded yet/);
  assert.match(render({ ...state, enabled: false }), /כבוי/);
  const unready = render({ ...state, status: 'unavailable', latest });
  assert.match(unready, /אינו זמין/);
  assert.doesNotMatch(unready, /active|פעיל|51.5%/);
});

test('distinguishes green engine readiness from filtering and execution', () => {
  const html = render(state);
  assert.match(html, /role="status"/);
  assert.match(html, /brain-state active">מנוע כמותי פעיל/);
  assert.match(html, /ללא חסימת כניסות/);
  assert.match(html, /4\/26/);
  assert.doesNotMatch(html, /<button|דרוך|בדיקה כמותית אחרונה/);
  assert.match(render({ ...state, filters: 2 }), /סינון פעיל ב־2 שילובי/);
});

test('reports the last estimate with setup, direction, Israel time and a non-blocking reason', () => {
  const html = render({ ...state, latest });
  assert.match(html, /פריצה.*שורט/);
  assert.match(html, /16:30:00/);
  assert.match(html, /לפי כללי הכניסה הרגילים.*טרם אומת/);
  assert.match(html, /51.5%/);
  assert.match(html, /תוחלת נטו לחוזה.*-\$2\.50/);
  assert.doesNotMatch(html, /נחסם|בוצע/);
});

test('omits missing estimates but preserves measured zeros', () => {
  const noScore = render({ ...state, latest: { ...latest, setup: 'roi_nq', reason: 'insufficient_history',
    p_tp: null, ev: null } });
  assert.match(noScore, /ROI NQ.*אין מספיק דוגמאות/);
  assert.doesNotMatch(noScore, /תוחלת|הסתברות|\$0|%/);
  const rejected = render({ ...state, filters: 1, latest: { ...latest, side: 'LONG', action: 'REJECT',
    reason: 'below_threshold', p_tp: 0, ev: 0 } }, 'en');
  assert.match(rejected, /Breakout.*Long.*Filtered by Quant.*Below the probability threshold/);
  assert.match(rejected, /0\.0%.*Expected net per contract.*\$0\.00/);
  const passed = render({ ...state, filters: 1, latest: { ...latest, action: 'PASS', reason: 'accepted' } });
  assert.match(passed, /עבר בדיקה כמותית/);
  assert.doesNotMatch(passed, /בוצע|נפתחה|נשלחה/);
});
