import assert from 'node:assert/strict';
import { test } from 'node:test';
import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { runnerImport } from 'vite';

Object.defineProperty(globalThis, 'localStorage', { value: { getItem: () => null }, configurable: true });
const { module: { ChartRiskRow, EntryRisk, LastTicketIssue, ProtectionNotice, riskFault } } = await runnerImport('./src/EntryRisk.tsx');
const plan = { quantity: 1, stop_ticks: 30, target_ticks: 30, planned_risk_usd: 158.1 };

test('an ongoing link check keeps the warning without requesting rearm', () => {
  const view = { status: 'adaptive_protection', desktop_detail: 'bracket_link',
    ticket_cleanup: { link_watch_active: true } };
  const fault = riskFault(view, 'he');
  assert.equal(fault.locked, true);
  assert.match(fault.detail, /הבוט ממשיך לבדוק/);
  assert.doesNotMatch(fault.detail, /דרוך מחדש/);
});

test('a size conflict names the original chart quantity without hiding post-fill protection', () => {
  for (const qty of [1, 2, 3, 4, 5]) {
    const view = { status: 'desktop_waiting_for_quantity', quantity_conflict: true, chart_quantity: qty };
    const fault = riskFault(view, 'he');
    assert.equal(fault.locked, true);
    assert.ok(fault.detail.includes('(' + qty + ')'));
    assert.match(riskFault(view, 'en').detail, /No order sent/);
    assert.match(riskFault({ ...view, desktop_result: 'adaptive_protection' }, 'en').detail, /Orders/);
  }
});
const render = (evidence, language = 'en') =>
  renderToStaticMarkup(createElement(EntryRisk, { evidence, language })).replace(/<[^>]+>/g, '');

const shiftedLong = {
  fill_price: 27381.25, actual_stop_price: 27374, actual_target_price: 27389,
  stop_price: 27373.75, target_price: 27388.75,
};

const closedShift = {
  status: 'adaptive_protection', desktop_result: 'adaptive_protection', desktop_detail: 'price_mismatch',
  ticket_cleanup: { shift_recovery_pending: true },
  fill_alignment: { status: 'closed', fill_price: 27601.5, actual_stop_price: 27593, actual_target_price: 27608,
    stop_price: 27594, target_price: 27609, exact_at_close: false, reason: 'time_limit' },
  shift_recovery: { order_id: '3955939159', phase: 'closed', reason: 'ticket_open', verified_closed: true },
};

test('the red banner stays for a live or ambiguous order, then clears as closure checks progress', () => {
  const banner = (view) => renderToStaticMarkup(createElement(ProtectionNotice, { warning: riskFault(view, 'he') }));
  const changed = (recovery) => banner({ ...closedShift, shift_recovery: { ...closedShift.shift_recovery, ...recovery } });
  assert.match(changed({ phase: 'open', verified_closed: false }), /notice error protection-warning/);
  assert.match(banner(closedShift), /class="notice protection-warning" role="status"/);
  assert.doesNotMatch(banner(closedShift), /error|alert|בדוק עכשיו/);
  assert.match(changed({ reason: 'orders_changed', verified_closed: false }), /notice error protection-warning/);
  assert.equal(banner({ status: 'desktop_armed' }), '');
});

test('a confirmed closing fill turns the alarm into a quiet follow-up without granting entry', () => {
  for (const language of ['he', 'en']) {
    const he = language === 'he';
    for (const reason of ['ticket_open', 'checking_ticket', 'ticket_mismatch', 'checking_flat', 'pending_journal',
      'panel_unavailable', 'chart_unavailable', 'chart_changed', 'cleanup_error', 'waiting_feed']) {
      const view = { ...closedShift, shift_recovery: { ...closedShift.shift_recovery, reason } };
      const notice = riskFault(view, language);
      assert.equal(notice.locked, true);
      assert.equal(notice.closedReview, true);
      assert.match(notice.title, he ? /העסקה נסגרה.*מושהות/ : /Trade closed.*paused/);
      assert.ok(notice.detail);
      assert.doesNotMatch(notice.detail, /stop and arm|rearm|בדוק עכשיו|דרוך|undefined/);
      if (reason === 'ticket_mismatch') assert.match(notice.detail, he ? /טיוטה ידנית/ : /manual draft/);
      if (reason === 'panel_unavailable') assert.match(notice.detail, /Orders → All/);
    }
    const resumed = { ...closedShift, status: 'desktop_armed', desktop_result: null, ticket_cleanup: null,
      shift_recovery: { ...closedShift.shift_recovery, phase: 'resumed', reason: 'verified' } };
    assert.equal(riskFault(resumed, language), null);
    const history = render({ risk_plan: plan, fill_alignment: closedShift.fill_alignment }, language);
    assert.match(history, /27,601\.50.*27,593\.00.*27,608\.00.*27,594\.00.*27,609\.00/);
    assert.match(history, he ? /העסקה נסגרה לפני.*חלון הזמן/ : /trade closed before.*time window/);
  }
});

test('incomplete or conflicting evidence never quiets the protection alarm', () => {
  const recovery = closedShift.shift_recovery;
  const changed = (partial) => ({ shift_recovery: { ...recovery, ...partial } });
  for (const override of [
    { shift_recovery: null }, { ticket_cleanup: null }, { quantity_conflict: true }, { fill_alignment: null },
    { desktop_detail: 'wrong_quantity' }, { desktop_result: 'desktop_uncertain' }, { status: 'desktop_uncertain' },
    { fill_alignment: { ...closedShift.fill_alignment, status: 'pending' } },
    changed({ verified_closed: false }), changed({ verified_closed: 'true' }), changed({ order_id: ' ' }),
    changed({ phase: 'checking_flat' }), changed({ phase: 'open' }), changed({ phase: 'resumed' }), changed({ reason: 'verified' }),
    changed({ reason: 'unknown' }), changed({ reason: 'orders_changed' }), changed({ reason: 'feed_reset' }),
    changed({ reason: 'recheck_after_feed', verified_closed: false }),
  ]) {
    const fault = riskFault({ ...closedShift, ...override }, 'he');
    assert.equal(fault.locked, true);
    assert.equal(fault.closedReview, undefined);
    assert.match(fault.title, /חסם כניסות נוספות/);
    assert.match(fault.detail, /Orders → All/);
  }
});

test('a failed exit adjustment explains its cause in both the open-position alert and history', () => {
  for (const language of ['en', 'he']) {
    const pending = { ...closedShift.fill_alignment, status: 'pending', reason: undefined };
    const base = render({ risk_plan: plan, fill_alignment: pending }, language);
    for (const reason of ['time_limit', 'manual_input', 'ticket_unverified', 'editor_unavailable', 'editor_unverified',
      'submit_unconfirmed', 'book_unavailable', 'ledger_changed', 'chart_changed', 'provider_error', 'guard_cancelled']) {
      const fill_alignment = { ...pending, reason };
      const history = render({ risk_plan: plan, fill_alignment }, language);
      const fault = riskFault({ ...closedShift, fill_alignment }, language);
      assert.ok(history.length > base.length);
      assert.ok(!history.includes(reason));
      assert.ok(!fault.detail.includes(reason));
      if (reason === 'time_limit') assert.match(fault.detail, language === 'he' ? /חלון הזמן/ : /time window/);
    }
    assert.equal(render({ risk_plan: plan, fill_alignment: { ...pending, reason: 'new_reason' } }, language), base);
    const verified = { ...pending, status: 'verified', reason: 'time_limit' };
    assert.doesNotMatch(render({ risk_plan: plan, fill_alignment: verified }, language), /חלון הזמן|time window/);
  }
});

test('a shifted NQ pair distinguishes first observed prices from required levels in history and the lock', () => {
  for (const status of ['pending', 'unknown', 'unavailable']) {
    const fill_alignment = { ...shiftedLong, status };
    const view = { status: 'adaptive_protection', desktop_detail: 'risk_limit', fill_alignment,
      ticket_cleanup: { shift_recovery_pending: true } };
    for (const lang of ['en', 'he']) {
      const he = lang === 'he';
      const fault = riskFault(view, lang);
      assert.ok(fault.locked);
      assert.match(fault.detail, he ? /חורג מהתקרה/ : /exceeds the limit/);
      assert.match(fault.detail, he ? /בדוק ידנית.*המקוריות.*Orders → All/ : /Manually check.*original exit orders.*Orders → All/);
      assert.match(fault.detail, he ? /אחרי שיוודא/ : /only after it confirms/);
      const history = render({ risk_plan: plan, fill_alignment }, lang);
      assert.match(history, he ? /התראת סיכון/ : /Risk warning/);
      for (const text of [history, fault.detail]) {
        assert.match(text, /27,381\.25.*27,374\.00.*27,389\.00.*27,373\.75.*27,388\.75/);
        assert.match(text, he ? /טרם אימת התאמה ל־30\/30/ : /has not confirmed 30\/30/);
        assert.doesNotMatch(text, /were verified|אומתו במרחק/);
      }
    }
    assert.equal(riskFault({ ...view, status: 'watching' }, 'en'), null);
  }
});

test('a verified short keeps both historical price pairs, while an early close never claims verification', () => {
  for (const status of ['verified', 'closed']) {
    const fill_alignment = { status, fill_price: 27327, actual_stop_price: 27334.75,
      actual_target_price: 27319.75, stop_price: 27334.5, target_price: 27319.5 };
    const view = { status: 'adaptive_protection', fill_alignment };
    for (const lang of ['he', 'en']) {
      const he = lang === 'he';
      const history = render({ risk_fill: plan, fill_alignment }, lang);
      assert.match(history, /27,327\.00.*27,334\.75.*27,319\.75.*27,334\.50.*27,319\.50/);
      const fault = riskFault(view, lang);
      assert.doesNotMatch(fault.detail, /Manually check|בדוק ידנית/);
      for (const text of [history, fault.detail]) {
        if (status === 'verified') {
          assert.match(text, he ? /אומתו במרחק 30\/30/ : /were verified at 30\/30/);
        } else {
          assert.match(text, he ? /העסקה נסגרה לפני/ : /trade closed before/);
          assert.doesNotMatch(text, /were verified|אומתו במרחק/);
        }
      }
    }
  }
});

test('older entries show no risk check and missing exit data is not estimated from the draft', () => {
  assert.equal(render(undefined), '');
  assert.equal(render({ bracket_plan: plan }), '');
  const text = render({ risk_plan: plan, risk_fill: {
    quantity: 1, stop_ticks: null, target_ticks: null, planned_risk_usd: null, issue: 'missing_brackets',
  } });
  assert.match(text, /^Risk warning —/);
  assert.match(text, /both active exit orders/);
  assert.match(text, /Before submission · \$158\.10/);
  assert.match(text, /At the fill · —.*SL — · TP —/);
});

test('only a complete ID match shows both exit IDs under the fill', () => {
  const risk_fill = { ...plan, link_method: 'order_ids', stop_order_id: '102', target_order_id: '103' };
  assert.match(render({ risk_fill }, 'he'), /מזהי פקודות היציאה בזמן האימות.*SL #102.*TP #103/);
  assert.match(render({ risk_fill }), /Exit order IDs at verification.*SL #102.*TP #103/);
  assert.doesNotMatch(render({ risk_fill: { ...risk_fill, target_order_id: undefined } }), /#102/);
  assert.doesNotMatch(render({ risk_fill: { ...risk_fill, link_method: undefined } }), /#102/);
});

test('shows both snapshots, stop distance change and the cost assumptions separately from P&L', () => {
  const evidence = { risk_plan: plan, risk_fill: {
    quantity: 1, stop_ticks: 32, target_ticks: 28, planned_risk_usd: 168.1, shift_ticks: 2, issue: null,
    fill_price: 26000, stop_price: 25992, target_price: 26007,
  } };
  const he = render(evidence, 'he');
  assert.match(he, /^אומדן סיכון \$168\.10/);
  assert.match(he, /לפני השליחה · \$158\.10.*SL 30 · TP 30/);
  assert.match(he, /לפי המילוי · \$168\.10.*SL 32 · TP 28/);
  assert.match(he, /מילוי 26,000\.00.*SL 25,992\.00 · TP 26,007\.00/);
  assert.match(he, /שינוי במרחק לסטופ \+2 טיקים/);
  assert.match(he, /\$3\.10.*טיק אחד.*גבוה מהתקרה/);
  assert.match(render(evidence), /Actual losses can exceed the limit/);
  assert.doesNotMatch(render({ risk_plan: plan }), /At the fill/);
});

test('pre-submit alerts distinguish a skipped draft from the risk cap and a post-submit lock', () => {
  assert.equal(riskFault({ status: 'desktop_armed' }, 'he'), null);
  const draft = riskFault({ status: 'adaptive_bracket' }, 'en');
  assert.equal(draft.locked, false);
  assert.match(draft.detail, /close any open draft/);
  const cap = riskFault({ status: 'risk_limit', risk_limit_usd: 250 }, 'he');
  assert.equal(cap.locked, false);
  assert.match(cap.detail, /\$250.*לכל החוזים בעסקה יחד/);
  for (const code of ['risk_limit', 'wrong_quantity', 'missing_brackets', 'price_mismatch', 'unverified_order',
    'panel_unavailable', 'unknown_reason', null]) {
    const locked = riskFault({ status: 'watching', desktop_result: 'adaptive_protection', desktop_detail: code }, 'he');
    assert.equal(locked.locked, true);
    assert.match(locked.title, /חסם כניסות נוספות/);
    assert.match(locked.detail, /Orders → All/);
    assert.doesNotMatch(locked.detail, /_|undefined/);
  }
  assert.match(riskFault({ status: 'adaptive_protection', desktop_detail: 'risk_limit' }, 'en').detail, /exceeds the limit/);
});

test('a recoverable 30/30 shift keeps the protection lock and explains both conditions for automatic scanning', () => {
  for (const view of [
    { status: 'watching', desktop_result: 'adaptive_protection', desktop_detail: 'price_mismatch' },
    { status: 'adaptive_protection', desktop_result: null, desktop_detail: 'risk_limit' },
    { status: 'adaptive_protection', desktop_result: 'adaptive_protection', desktop_detail: null },
  ]) {
    for (const language of ['en', 'he']) {
      const he = language === 'he';
      const fault = riskFault({ ...view, ticket_cleanup: { shift_recovery_pending: true } }, language);
      assert.equal(fault.locked, true);
      assert.match(fault.title, he ? /TradingView.*חסם כניסות נוספות/ : /TradingView.*New entries are blocked/);
      assert.match(fault.detail, he ? /במילוי הפקודה.*30\/30 טיקים/ : /At the fill.*shifted.*30\/30 ticks/);
      assert.match(fault.detail, he ? /בדוק.*הכמות.*הסטופ והיעד.*Orders → All/ : /Check.*quantity.*stop and target.*Orders → All/);
      assert.match(fault.detail, he ? /אוטומטית.*שיוודא שהפוזיציה נסגרה ושאין פקודות פעילות/
        : /resume scanning automatically.*confirms the position is closed and no active orders remain/);
      assert.doesNotMatch(fault.detail, /stopping|rearm|עצור|דרוך|could not verify|לא הצליח לאמת/);
      if (view.desktop_detail === 'risk_limit') {
        assert.match(fault.detail, he ? /חורג מהתקרה/ : /exceeds the limit/);
      }
    }
  }
});

test('automatic recovery requires both a protection lock and an explicit boolean from the server', () => {
  for (const language of ['en', 'he']) {
    const view = { status: 'adaptive_protection', desktop_detail: 'price_mismatch' };
    const ordinary = riskFault(view, language);
    assert.equal(ordinary.locked, true);
    assert.match(ordinary.detail, language === 'he' ? /עצור ודרוך מחדש/ : /stopping and rearming/);
    for (const ticket_cleanup of [null, {}, { shift_recovery_pending: false }, { shift_recovery_pending: 'true' }]) {
      assert.deepEqual(riskFault({ ...view, ticket_cleanup }, language), ordinary);
    }
    const ticket_cleanup = { shift_recovery_pending: true };
    assert.equal(riskFault({ status: 'watching', ticket_cleanup }, language), null);
    const skipped = { status: 'risk_limit' };
    assert.deepEqual(riskFault({ ...skipped, ticket_cleanup }, language), riskFault(skipped, language));
  }
});

const skip = { at: '2026-12-16T04:56:13Z', reason: 'adaptive_bracket', ticket_issue: 'stop_verify' };
const lastIssue = (snapshot, language = 'en') =>
  renderToStaticMarkup(createElement(LastTicketIssue, { skip: snapshot, language })).replace(/<[^>]+>/g, ' ');

test('a blocked quote gap shows the measured risk and the cap at the decision', () => {
  const blocked = { ...skip, reason: 'risk_limit', ticket_issue: 'risk_limit', quote_gap_ticks: 2,
    stress_risk_usd: 672.40, limit_usd: 652.40 };
  assert.match(lastIssue(blocked, 'he'), /2 טיקים.*\$672\.40.*\$652\.40/);
  const fault = riskFault({ status: 'risk_limit', risk_limit_usd: 250, last_execution_skip: blocked }, 'en');
  assert.match(fault.detail, /2 ticks.*\$672\.40.*\$652\.40/);
  assert.doesNotMatch(fault.detail, /\$250/);
});

test('missing columns and chart help describe both supported ways of verifying orders', () => {
  const event = { ...skip, ticket_issue: 'columns' };
  for (const language of ['he', 'en']) {
    const help = renderToStaticMarkup(createElement(ChartRiskRow, { risk: { risk_limit_usd: 250 }, armed: false, language }));
    const fault = riskFault({ status: event.reason, last_execution_skip: event }, language);
    assert.equal(fault.locked, false);
    for (const text of [help, fault.detail, lastIssue(event, language)]) {
      assert.match(text, /Orders → All.*Qty.*Order ID.*Avg Fill Price.*Stop Price.*Limit Price.*Stop Loss.*Take Profit/);
      assert.match(text, language === 'he' ? /Placing Time או.*Filled Qty ו־Remaining Qty/
        : /Placing Time or both Filled Qty and Remaining Qty/);
      assert.doesNotMatch(text, /Update Time/);
    }
    assert.match(help, language === 'he' ? /כל מזהי הפקודות לפני השליחה ואחריה/ : /order IDs before and after submission/);
  }
});

test('unmatched exit orders lock further entries and explain the problem in history', () => {
  const view = { status: 'adaptive_bracket', last_execution_skip: { ...skip, ticket_issue: 'columns' },
    desktop_result: 'adaptive_protection', desktop_detail: 'bracket_link' };
  for (const language of ['he', 'en']) {
    const fault = riskFault(view, language);
    assert.equal(fault.locked, true);
    assert.match(fault.title, language === 'he' ? /TradingView.*חסם כניסות נוספות/ : /TradingView.*New entries are blocked/);
    const reason = language === 'he' ? /שהסטופ והיעד שייכים לכניסה הזו/ : /stop and target belong to this entry/;
    assert.match(fault.detail, reason);
    assert.match(fault.detail, /Orders → All/);
    assert.doesNotMatch(fault.detail, /Placing Time/);
    assert.match(render({ risk_fill: { ...plan, issue: 'bracket_link' } }, language), reason);
  }
});

test('chart and ticket quantity warnings are distinct from the total trade risk limit', () => {
  const view = { status: 'risk_limit', risk_limit_usd: 250 };
  const fault = (ticket_issue, lang) => riskFault({ ...view,
    last_execution_skip: { ...skip, reason: view.status, ticket_issue } }, lang).detail;
  assert.match(fault('quantity', 'he'), /1–5 חוזים.*בכרטיס הפקודה.*אותה כמות/);
  assert.match(fault('quantity', 'en'), /1–5 contracts.*order ticket.*same quantity/);
  assert.doesNotMatch(fault('quantity', 'en'), /\$250/);
  assert.match(fault('risk_limit', 'en'), /entire trade.*\$250.*all contracts/);
  assert.match(fault('risk_limit', 'he'), /\$250.*לכל החוזים בעסקה יחד.*מרחק הסטופ/);
});

test('armed risk row shows the chart quantity, fixed stop and target, and total risk from the server', () => {
  const risk = { risk_limit_usd: 250, chart_quantity: 4, fixed_stop_ticks: 10, fixed_target_ticks: 30,
    fixed_planned_risk_usd: 232.4 };
  const row = (settings, language = 'he', armed = true) =>
    renderToStaticMarkup(createElement(ChartRiskRow, { risk: settings, armed, language }));
  assert.match(row(risk), /dir="ltr">\$250<.*לכל החוזים יחד.*כמות בגרף.*dir="ltr">4</);
  assert.match(row(risk), /dir="ltr">SL 10 · TP 30<.*סיכון מתוכנן לכל העסקה.*dir="ltr">\$232\.40<.*הסטופ הקבוע קוצר/);
  assert.match(row(risk, 'en'), /Fixed exits.*SL 10 · TP 30.*Total planned risk.*\$232\.40.*stop was shortened/);
  assert.match(row(risk), /לכל חוזה.*\$3\.10.*החלקה של טיק אחד/);
  assert.match(row(risk, 'en'), /For each contract.*\$3\.10.*one tick of slippage/);
  const single = { ...risk, chart_quantity: 1, fixed_stop_ticks: 30, fixed_planned_risk_usd: 158.1 };
  assert.match(row(single), /SL 30 · TP 30.*\$158\.10/);
  assert.doesNotMatch(row(single), /הסטופ הקבוע קוצר/);
  assert.equal(row({}), '');
  assert.match(row(risk, 'he', false), /בחר 1–5 חוזים בגרף/);
  assert.doesNotMatch(row(risk, 'en', false), /SL 10|\$232\.40|stop was shortened/);
  assert.doesNotMatch(row({ ...risk, fixed_stop_ticks: null }), /SL 10|\$232\.40|הסטופ הקבוע קוצר/);
});

const nqRow = (risk, language = 'he', armed = true) =>
  renderToStaticMarkup(createElement(ChartRiskRow, { risk: { nq_fixed_30: true, ...risk }, armed, language }));

test('one-tick NQ allowance separates total planned risk from the bound cap in both languages', () => {
  for (const [qty, plan, cap] of [[2, 316.20, 326.20], [3, 474.30, 489.30], [4, 632.40, 652.40], [5, 790.50, 815.50]]) {
    const risk = { nq_fixed_30: true, nq_quote_gap_ticks: 1, risk_limit_usd: cap, chart_quantity: qty,
      fixed_stop_ticks: 30, fixed_target_ticks: 30, fixed_planned_risk_usd: plan };
    for (const lang of ['en', 'he']) {
      const html = nqRow(risk, lang);
      assert.ok(html.includes('$' + cap.toFixed(2)));
      assert.ok(html.includes('$' + plan.toFixed(2)));
      assert.ok(html.includes('$' + (qty * 5).toFixed(2)));
      assert.match(html, /SL 30 · TP 30/);
      assert.match(html, lang === 'he' ? /סיכון מתוכנן.*מרווח לפער של טיק אחד/ : /Total planned risk.*one-tick quote gap/);
      assert.ok(riskFault({ ...risk, status: 'risk_limit' }, lang).detail.includes('$' + cap.toFixed(2)));
      assert.equal(nqRow({ ...risk, risk_limit_usd: undefined }, lang), html);
    }
  }
});

test('one-tick schedule follows the active profile, preserves one contract and respects a server override', () => {
  const risk = { nq_fixed_30: true, nq_quote_gap_ticks: 1, fixed_stop_ticks: 30, fixed_target_ticks: 30 };
  const unbound = nqRow({ ...risk, chart_quantity: 4, risk_limit_usd: 250 }, 'he', false);
  assert.match(unbound, /1 NQ · \$250\.00.*2 NQ · \$326\.20.*3 NQ · \$489\.30.*4 NQ · \$652\.40/);
  const single = nqRow({ ...risk, chart_quantity: 1, fixed_planned_risk_usd: 158.10 });
  assert.match(single, /\$250<.*SL 30 · TP 30.*\$158\.10/);
  assert.doesNotMatch(single, /מרווח לפער/);
  const bound = { ...risk, chart_quantity: 4, risk_limit_usd: 640.50, fixed_planned_risk_usd: 632.40 };
  assert.match(nqRow(bound), /\$640\.50<.*SL 30 · TP 30.*\$632\.40/);
  assert.doesNotMatch(nqRow(bound), /מרווח לפער|\$652\.40/);
  assert.match(riskFault({ ...bound, status: 'risk_limit' }, 'he').detail, /\$640\.50/);
});

test('only the new fixed NQ mode describes the fill-relative check', () => {
  for (const lang of ['he', 'en']) {
    const label = lang === 'he' ? /בדיקת 30\/30 לפי מחיר המילוי בפועל/ : /30\/30 check against the actual fill/;
    assert.match(nqRow({ fill_anchored_nq: true }, lang), label);
    for (const config of [{}, { fill_anchored_nq: false }, { fill_anchored_nq: true, nq_fixed_30: false }]) {
      assert.doesNotMatch(nqRow(config, lang), label);
    }
  }
});

test('NQ uses the bound total and the same 30/30 distances at four contracts', () => {
  const risk = { risk_limit_usd: 632.4, chart_quantity: 4, fixed_stop_ticks: 30, fixed_target_ticks: 30,
    fixed_planned_risk_usd: 632.4 };
  assert.match(nqRow(risk), /\$632\.40<.*לכל החוזים יחד.*כמות בגרף.*>4<.*SL 30 · TP 30.*טיקים \(7\.5 נקודות לכל צד\).*\$632\.40/);
  assert.match(nqRow(risk, 'en'), /\$632\.40<.*across all contracts.*SL 30 · TP 30.*ticks \(7\.5 points each way\).*Validated dynamic exits/);
  assert.doesNotMatch(nqRow(risk), /קוצר|\$250/);
  assert.doesNotMatch(nqRow(risk, 'en'), /shortened|\$250/);
  const revised = { ...risk, nq_fixed_30: true, risk_limit_usd: 640.5 };
  assert.match(nqRow(revised), /\$640\.50<.*לכל החוזים יחד/);
  assert.match(riskFault({ ...revised, status: 'risk_limit' }, 'en').detail, /\$640\.50/);
});

test('unbound or unarmed NQ shows the schedule instead of a single cap or stale chart plan', () => {
  for (const lang of ['en', 'he']) {
    for (const [armed, chart_quantity] of [[false, 4], [true, null], [true, 5]]) {
      const html = nqRow({ chart_quantity, risk_limit_usd: 250, fixed_stop_ticks: 10, fixed_target_ticks: 30,
        fixed_planned_risk_usd: 232.40 }, lang, armed);
      assert.match(html, /1 NQ · \$250\.00.*2 NQ · \$316\.20.*3 NQ · \$474\.30.*4 NQ · \$632\.40/);
      assert.doesNotMatch(html, /לכל החוזים יחד|across all contracts|\$232\.40|SL 10/);
    }
    const unbound = { status: 'risk_limit', nq_fixed_30: true, risk_limit_usd: 250 };
    assert.doesNotMatch(riskFault(unbound, lang).detail, /\$250/);
  }
});

test('missing NQ cap uses the quantity schedule only when a valid quantity is bound', () => {
  for (const [qty, expected] of [[1, '$250.00'], [2, '$316.20'], [3, '$474.30'], [4, '$632.40']]) {
    const info = { nq_fixed_30: true, chart_quantity: qty };
    assert.ok(riskFault({ status: 'risk_limit', ...info }, 'he').detail.includes(expected));
    assert.ok(nqRow(info).includes(expected.replace(/\.00$/, '')));
    assert.doesNotMatch(nqRow(info), /SL 30|סיכון מתוכנן לכל העסקה/);
  }
});

test('the last ticket problem remains readable with Israel time and requires a ticket-specific skip', () => {
  assert.match(lastIssue(skip), /Last ticket check failure.*16\/12.*06:56:13.*stop could not be verified/);
  assert.match(lastIssue(skip, 'he'), /כשל אחרון.*06:56:13.*אימות הסטופ נכשל/);
  for (const omitted of [null, undefined, { ...skip, ticket_issue: null },
    { ...skip, ticket_issue: 'unknown' }, { ...skip, reason: 'breakout_confirmation' }]) {
    assert.equal(lastIssue(omitted), '');
  }
});

test('pre-submit warnings localize ticket failures and never reuse a different failure', () => {
  const codes = ['empty_orders', 'ticket_quote', 'columns', 'draft_open', 'open_timeout', 'market_tab', 'quantity',
    'side', 'tick_value', 'exit_switches', 'exit_units', 'exit_fields', 'stop_edit', 'target_edit',
    'stop_verify', 'target_verify', 'submit_button', 'panel_changed', 'ticket_changed', 'expired',
    'dispatch_guard', 'risk_limit', 'unavailable'];
  for (const ticket_issue of codes) {
    const reason = ticket_issue === 'risk_limit' ? 'risk_limit' : 'adaptive_bracket';
    const event = { ...skip, ticket_issue, reason };
    const view = { status: reason, last_execution_skip: event };
    for (const lang of ['en', 'he']) {
      const { detail, locked } = riskFault(view, lang);
      assert.equal(locked, false);
      assert.notEqual(detail, riskFault({ status: reason }, lang).detail);
      assert.match(detail, lang === 'he' ? /בלי לשלוח/ : /without submitting/);
      assert.doesNotMatch(detail, /undefined|_/);
      assert.notEqual(lastIssue(event, lang), '');
    }
  }
  const wrong = { status: 'risk_limit', last_execution_skip: skip };
  assert.equal(riskFault(wrong, 'en').detail, riskFault({ status: 'risk_limit' }, 'en').detail);
  assert.equal(riskFault({ ...wrong, status: 'watching' }, 'en'), null);
  const locked = riskFault({ ...wrong, desktop_result: 'adaptive_protection', desktop_detail: 'price_mismatch' }, 'en');
  assert.equal(locked.locked, true);
  assert.match(locked.detail, /differs from the plan/);
  assert.doesNotMatch(locked.detail, /draft/);
});
