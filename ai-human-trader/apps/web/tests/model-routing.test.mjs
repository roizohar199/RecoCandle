// Run from apps/web with node --test tests/model-routing.test.mjs
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { runnerImport } from 'vite';

// The language store reads localStorage during module initialization.
Object.defineProperty(globalThis, 'localStorage', { value: { getItem: () => null }, configurable: true });
const { module: { ModelRouting } } = await runnerImport('./src/ModelRouting.tsx');
const initial = {
  day: '2026-12-14', used: 14, limit: 30, available: 1, next_at: null,
  primary: null, final: null, review: null, reason: 'idle', at: null,
};
const mini = 'gpt-4.1-mini-2025-04-14';
const astra = 'gpt-6.2-astra';
const dynamic = {
  remaining_usd: 20.15, period_end: '2026-12-19T00:00:00Z', sessions_left: 5,
  mini_reserve_usd: 8.15, mini_cost_usd: 0.0018, astra_cost_usd: 0.04,
  projected_calls_left: 300, extra_today: 8, reason: null,
};
const render = (data, language = 'en') => renderToStaticMarkup(createElement(ModelRouting, {
  language, data: { ...initial, ...data },
})).replace(/<[^>]+>/g, '');

test('separates the persisted quota from the next Israel-time slot', () => {
  const text = render({ available: 0, reason: 'paced', next_at: '2026-12-14T18:30:00Z' }, 'he');
  assert.match(text, /פניות ל־Astra 14\/30/);
  assert.match(text, /זמינות כעת 0/);
  assert.match(text, /14\/12,? 20:30:00/);
  assert.match(text, /להמשך יום המסחר/);
  assert.doesNotMatch(text, /מודל ההחלטה/);
  assert.match(render({ used: 30, reason: 'daily_limit', available: 0 }), /Daily Astra quota used up/);
});

test('shows the model that confirmed a breakout after Mini WAIT', () => {
  const text = render({ at: '2026-12-14T18:04:15Z', primary: mini, review: 'SELL',
    final: astra, reason: 'review_accepted' }, 'he');
  assert.match(text, /20:04:15/);
  assert.match(text, /מודל ראשון GPT-4.1 Mini/);
  assert.match(text, /בדיקת Astra SELL/);
  assert.match(text, /מודל ההחלטה Astra LOW/);
  assert.match(text, /אישר את כיוון הפריצה/);
});

test('identifies temporary priority for post-WAIT breakouts and review restrictions', () => {
  assert.match(render({ review_priority: true }), /temporarily reserved for a breakout review after WAIT/);
  assert.match(render({ review_priority: true }, 'he'), /שמורה כעת לבדיקת פריצה אחרי WAIT/);
  assert.doesNotMatch(render({ review_priority: false }), /temporarily reserved/);
  assert.match(render({ reason: 'policy_mini' }), /prefers Mini for breakouts/);
  assert.match(render({ reason: 'review_blocked' }, 'he'), /כבר אינה עומדת בתנאי הבדיקה/);
});

test('shows priority review availability even while ordinary Astra requests are waiting', () => {
  const data = { dynamic, available: 0, next_at: '2026-12-14T20:14:00Z',
    review_available: 1, review_priority: true, review_count: 0 };
  const text = render(data, 'he');
  assert.match(text, /פניות רגילות זמינות כעת 0/);
  assert.match(text, /22:14:00/);
  assert.match(text, /בדיקת פריצה אחרי WAIT של GPT/);
  assert.match(text, /זמינה כעת · בעדיפות/);
  assert.match(text, /פניות לבדיקה היום 0/);
  assert.doesNotMatch(text, /הפנייה הזמינה שמורה/);
  assert.match(render(data), /Available now · Priority/);
  assert.doesNotMatch(render({ ...data, review_priority: false }), /Priority/);
});

test('keeps review counts and estimated Israel times distinct from regular slots', () => {
  const data = { dynamic, available: 0, next_at: '2026-12-14T20:14:00Z',
    review_available: 0, review_next_at: '2026-12-14T20:06:00Z', review_count: 4 };
  const text = render(data);
  assert.match(text, /Next regular slot · Israel time.*22:14:00/);
  assert.match(text, /Next review slot · Israel time.*22:06:00/);
  assert.match(text, /Review calls today 4/);
  assert.match(render({ ...data, review_next_at: null }, 'he'), /אינה זמינה כעת/);
  assert.doesNotMatch(render({ dynamic }), /Breakout review after GPT|Review calls today/);
});

test('shows migrated usage separately from the exhausted daily quota', () => {
  const usage = { used: 102, available: 0, reason: 'idle' };
  const text = render(usage, 'he');
  assert.match(text, /30\/30/);
  assert.match(text, /המכסה היומית כבר נוצלה · 102 פניות, כולל קריאות מהגרסה הקודמת/);
  assert.match(render(usage), /Daily quota already used up · 102 calls, including calls from the previous version/);
  assert.doesNotMatch(render({ ...usage, used: 30 }), /previous version/);
});

test('shows a dynamic estimate separately from actual calls and current availability', () => {
  const data = { dynamic, used: 102, limit: 110, available: 1 };
  const text = render(data, 'he');
  assert.match(text, /מכסה דינמית/);
  assert.match(text, /פניות היום 102/);
  assert.match(text, /פניות נוספות להיום לפי הערכה 8/);
  assert.match(text, /זמינות כעת 1/);
  assert.match(text, /יתרת הטבה משוערת \$20\.15/);
  assert.match(text, /שמור ל־Mini \$8\.15/);
  assert.match(text, /ימי מסחר שנותרו כולל היום 5/);
  assert.match(text, /פניות Astra משוערות עד סוף התקופה 300/);
  assert.match(text, /Astra \$0\.0400 · Mini \$0\.0018/);
  assert.match(text, /19\/12,? 02:00:00/);
  assert.doesNotMatch(text, /המכסה היומית כבר נוצלה|הגרסה הקודמת|המועד הבא/);
  assert.match(render(data), /Estimated Astra calls left this cycle 300/);
});

test('explains a zero dynamic allocation without assuming a fixed daily cap', () => {
  const data = { used: 102, limit: 102, available: 0,
    dynamic: { ...dynamic, projected_calls_left: 0, extra_today: 0, reason: 'mini_reserve' } };
  assert.match(render(data), /Remaining credit reserved for Mini scans/);
  assert.match(render(data, 'he'), /יתרת התקציב שמורה לסריקות של Mini/);
  assert.doesNotMatch(render(data), /previous version|Daily Astra quota used up|Next slot/);
  for (const [reason, message] of Object.entries({
    market_closed: 'Outside trading hours', budget_limit: 'API budget insufficient',
    budget_renewal: 'New credit verification pending', budget_pacing: 'Waiting for the next budget window',
    paced: 'Saving Astra calls for later in the session',
  })) {
    assert.ok(render({ ...data, dynamic: { ...data.dynamic, reason } }).includes(message));
    assert.ok(render({ reason }).includes(message));
  }
});

test('distinguishes review outcomes, budget refusal and unknown states', () => {
  assert.match(render({ primary: mini, review: 'WAIT', reason: 'review_wait' }), /Astra also returned WAIT/);
  assert.match(render({ primary: mini, review: 'BUY', reason: 'review_mismatch' }), /did not confirm/);
  assert.match(render({ primary: mini, review: 'ERROR', reason: 'review_timeout' }), /review timed out/);
  const blocked = render({ primary: mini, reason: 'budget_limit' });
  assert.match(blocked, /API budget insufficient/);
  assert.doesNotMatch(blocked, /Astra review|Next slot/);
  assert.match(render({ reason: 'new_code' }), /Reason unavailable/);
});

test('an unverified renewal is not displayed as a zero-dollar grant', () => {
  const waiting = render({ dynamic: { ...dynamic, remaining_usd: 0, reason: 'budget_renewal' } }, 'he');
  assert.match(waiting, /יתרת ההטבה החדשה ממתינה לאימות/);
  assert.doesNotMatch(waiting, /יתרת הטבה משוערת|\$0\.00/);
});
