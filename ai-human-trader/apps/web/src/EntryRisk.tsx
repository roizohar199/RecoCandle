import { Clock3, TriangleAlert } from 'lucide-react';
import { number, usd } from './i18n';
import { adaptiveStatuses, learningText, timestamp, type Language } from './learningText';

interface RiskCheck {
  quantity: number | null;
  stop_ticks: number | null;
  target_ticks: number | null;
  planned_risk_usd: number | null;
  reference_price?: number | null;
  fill_price?: number | null;
  stop_price?: number | null;
  target_price?: number | null;
}

interface FillAlignment {
  status: string;
  reason?: string | null;
  exact_at_close?: boolean;
  fill_price: number;
  stop_price: number;
  target_price: number;
  actual_stop_price: number;
  actual_target_price: number;
}

export interface RiskEvidence {
  fill_alignment?: FillAlignment | null;
  risk_plan?: RiskCheck | null;
  risk_fill?: (RiskCheck & {
    issue?: string | null;
    shift_ticks?: number | null;
    link_method?: string;
    stop_order_id?: string;
    target_order_id?: string;
  }) | null;
}

export interface ChartRisk {
  nq_fixed_30?: boolean;
  fill_anchored_nq?: boolean;
  nq_quote_gap_ticks?: number;
  risk_limit_usd?: number;
  chart_quantity?: number | null;
  quantity_conflict?: boolean;
  fixed_stop_ticks?: number | null;
  fixed_target_ticks?: number | null;
  fixed_planned_risk_usd?: number | null;
}

// Before binding, the server's single-contract limit is not a chart selection.
const legacyNqLimits = [250, 316.20, 474.30, 632.40] as const;
const oneTickNqLimits = [250, 326.20, 489.30, 652.40, 815.50] as const;

function nqLimits(risk: ChartRisk) {
  return risk.nq_quote_gap_ticks === 1 ? oneTickNqLimits : legacyNqLimits;
}

function tradeLimit(risk: ChartRisk, quantity: number | null | undefined) {
  if (!risk.nq_fixed_30) return risk.risk_limit_usd;
  const limits = nqLimits(risk);
  if (quantity == null || !Number.isInteger(quantity) || quantity < 1 || quantity > limits.length) return undefined;
  return risk.risk_limit_usd ?? limits[quantity - 1];
}

const issues: Record<string, [string, string]> = {
  risk_limit: ['The total risk at the fill exceeds the limit for this trade.', 'הסיכון הכולל לפי מחיר המילוי חורג מהתקרה לעסקה.'],
  wrong_quantity: ['The order quantity differs from the planned quantity.', 'כמות החוזים בפקודה שונה מהכמות המתוכננת.'],
  missing_brackets: ['The bot could not verify both active exit orders.', 'הבוט לא הצליח לאמת ששתי פקודות היציאה פעילות.'],
  bracket_link: ['The bot could not confirm that both the stop and target belong to this entry.',
    'הבוט לא הצליח לאמת שהסטופ והיעד שייכים לכניסה הזו.'],
  price_mismatch: ['The stop or target differs from the plan.', 'הסטופ או היעד שונה מהמתוכנן.'],
  unverified_order: ['The bot could not identify the entry order with certainty.', 'הבוט לא הצליח לזהות בוודאות את פקודת הכניסה.'],
  panel_unavailable: ['The bot could not read the Orders panel.', 'הבוט לא הצליח לקרוא את טבלת הפקודות.'],
};

function issueText(issue: string | null, language: Language) {
  const { t, lang } = learningText(language);
  return issues[issue ?? '']?.[lang] ?? t('The bot could not verify the exits.', 'הבוט לא הצליח לאמת את פקודות היציאה.');
}

export interface ExecutionSkip {
  at: string;
  reason: string;
  ticket_issue?: string | null;
  quote_gap_ticks?: number;
  stress_risk_usd?: number;
  limit_usd?: number;
}

const orderColumns = 'Symbol, Side, Type, Qty, Status, Order ID, Avg Fill Price, Stop Price, Limit Price, Stop Loss, Take Profit';
const ticketIssues: Record<string, [string, string]> = {
  empty_orders: ['Open Orders → All and check the column settings. The bot could not confirm the empty grid.',
    'הבוט לא הצליח לאמת שטבלת הפקודות ריקה. פתח את Orders → All ובדוק את הגדרות העמודות.'],
  ticket_quote: ['The bot could not verify the ticket price. Check the Buy and Sell quotes.',
    'הבוט לא הצליח לאמת את המחיר בכרטיס הפקודה. בדוק את ציטוטי הקנייה והמכירה.'],
  columns: [`In Orders → All, show ${orderColumns}. Also show Placing Time or both Filled Qty and Remaining Qty.`,
    `ב־Orders → All הצג את העמודות ${orderColumns}. הוסף את Placing Time או את שתי העמודות Filled Qty ו־Remaining Qty.`],
  draft_open: ['A draft was already open.', 'כרטיס פקודה כבר היה פתוח.'],
  open_timeout: ['The order ticket did not open in time. Check the Trade panel.',
    'כרטיס הפקודה לא נפתח בזמן. בדוק את חלונית Trade.'],
  market_tab: ['Check that the Market tab is available.', 'ודא שלשונית Market זמינה בכרטיס הפקודה.'],
  quantity: ['Choose 1–5 contracts on the chart and check that the order ticket shows the same quantity.',
    'בחר 1–5 חוזים בגרף וודא שבכרטיס הפקודה מופיעה אותה כמות.'],
  side: ['The order direction could not be verified. Check the Buy and Sell controls.',
    'הבוט לא הצליח לאמת את כיוון הפקודה. בדוק את כפתורי Buy ו־Sell.'],
  tick_value: ['Check the contract and its tick value in USD.', 'בדוק את החוזה ואת שווי הטיק בדולרים.'],
  exit_switches: ['Expand Exits and check the stop and target switches.',
    'פתח את Exits ובדוק את מתגי הסטופ והיעד.'],
  exit_units: ['Check that both exits use ticks.', 'ודא שהסטופ והיעד מוגדרים בטיקים.'],
  exit_fields: ['Check that both exit distances and USD amounts are visible.',
    'ודא שמרחקי הסטופ והיעד והסכומים בדולרים גלויים.'],
  stop_edit: ['The stop distance could not be set. Check the Stop loss field.',
    'הבוט לא הצליח להגדיר את מרחק הסטופ. בדוק את שדה Stop loss.'],
  target_edit: ['The target distance could not be set. Check the Take profit field.',
    'הבוט לא הצליח להגדיר את מרחק היעד. בדוק את שדה Take profit.'],
  stop_verify: ['The stop could not be verified. Check its ticks and USD amount.',
    'אימות הסטופ נכשל. בדוק את מספר הטיקים ואת הסכום בדולרים.'],
  target_verify: ['The target could not be verified. Check its ticks and USD amount.',
    'אימות היעד נכשל. בדוק את מספר הטיקים ואת הסכום בדולרים.'],
  submit_button: ['The order button could not be verified. Check its contract, direction and quantity.',
    'אימות כפתור הפקודה נכשל. בדוק את החוזה, הכיוון והכמות שמופיעים עליו.'],
  panel_changed: ['Orders changed during preparation. Check positions and working orders.',
    'טבלת הפקודות השתנתה בזמן ההכנה. בדוק פוזיציות ופקודות פעילות.'],
  ticket_changed: ['The ticket changed during preparation. Check the selected chart.',
    'כרטיס הפקודה השתנה בזמן ההכנה. בדוק את הגרף שנבחר.'],
  expired: ['The signal expired during preparation. Wait for a new signal.',
    'תוקף האיתות פג בזמן הכנת הפקודה. המתן לאיתות חדש.'],
  dispatch_guard: ['The final check failed. Check the chart and order ticket in TradingView.',
    'הבדיקה האחרונה לפני השליחה נכשלה. בדוק את הגרף ואת כרטיס הפקודה ב־TradingView.'],
  risk_limit: ['Check the total risk for all contracts using the stop distance and latest quote.',
    'בדוק את הסיכון הכולל לכל החוזים לפי מרחק הסטופ והציטוט העדכני.'],
  unavailable: ['Ticket information was unavailable. Check that TradingView is in English and visible.',
    'נתוני כרטיס הפקודה לא היו זמינים. ודא ש־TradingView באנגלית ובחזית.'],
};

function ticketDetail(skip: ExecutionSkip | null | undefined, language: Language) {
  if (!skip?.ticket_issue || !['adaptive_bracket', 'risk_limit'].includes(skip.reason)) return null;
  const { quote_gap_ticks: gap, stress_risk_usd: stress, limit_usd: cap } = skip;
  if (skip.reason === 'risk_limit' && gap != null && stress != null && cap != null && stress > cap) {
    return learningText(language).t(
      `Quote gap of ${gap} tick${gap === 1 ? '' : 's'}. Estimated risk ${usd(stress)} exceeded the ${usd(cap)} limit.`,
      `פער של ${gap === 1 ? 'טיק אחד' : gap + ' טיקים'} בין הציטוטים. הסיכון המשוער ${usd(stress)} חרג מהתקרה ${usd(cap)}.`);
  }
  return ticketIssues[skip.ticket_issue]?.[learningText(language).lang] ?? null;
}

export function LastTicketIssue({ skip, language }: { skip?: ExecutionSkip | null; language: Language }) {
  const detail = ticketDetail(skip, language);
  if (!skip || !detail) return null;
  const { t } = learningText(language);
  return <div className="entry-policy-row">
    <strong>{t('Last ticket check failure', 'כשל אחרון בבדיקת הפקודה')}</strong>
    <time dir="ltr" dateTime={skip.at}>{timestamp(skip.at)}</time>
    <span>{detail}</span>
  </div>;
}

export interface RiskView extends ChartRisk {
  status: string;
  desktop_result: string | null;
  desktop_detail: string | null;
  fill_alignment?: FillAlignment | null;
  shift_recovery?: {
    phase: 'open' | 'checking_flat' | 'closed' | 'resumed';
    reason: string;
    order_id: string;
    verified_closed: boolean;
  } | null;
  ticket_cleanup?: { shift_recovery_pending?: boolean; link_watch_active?: boolean } | null;
  last_execution_skip?: ExecutionSkip | null;
}

const alignmentReasons: Record<string, [string, string]> = {
  time_limit: ['The time window for adjusting the exits expired.', 'חלון הזמן לעדכון פקודות היציאה הסתיים.'],
  manual_input: ['The bot could not rule out keyboard or mouse activity.', 'הבוט לא הצליח לשלול שימוש במקלדת או בעכבר.'],
  ticket_unverified: ['The bot could not verify the original order ticket.', 'הבוט לא הצליח לאמת את כרטיס הפקודה המקורי.'],
  editor_unavailable: ['The editor for both exits was unavailable.', 'חלונית העריכה המשותפת לסטופ וליעד לא הייתה זמינה.'],
  editor_unverified: ['The bot could not verify both fields in the position editor.',
    'הבוט לא הצליח לאמת את שני שדות היציאה בחלונית העריכה.'],
  submit_unconfirmed: ['The bot could not confirm that TradingView applied both changes.',
    'הבוט לא קיבל אישור ששני השינויים נקלטו ב־TradingView.'],
  book_unavailable: ['The bot could not confirm fresh bid and ask prices inside both exit ranges.',
    'הבוט לא הצליח לאמת שמחירי הקנייה והמכירה עדכניים ונמצאים בטווח היציאות המקורי והמתוקן.'],
  ledger_changed: ['The order table changed during verification.', 'טבלת הפקודות השתנתה במהלך הבדיקה.'],
  chart_changed: ['The selected chart changed.', 'הגרף שנבחר השתנה.'],
  provider_error: ['TradingView data could not be read.', 'הבוט לא הצליח לקרוא את נתוני TradingView.'],
  guard_cancelled: ['A safety check interrupted the adjustment.', 'בדיקת בטיחות עצרה את עדכון היציאות.'],
};

const recoverySteps: Record<string, [string, string]> = {
  waiting_feed: ['The bot will recheck the chart and resume automatically when fresh NinjaTrader data is ready.',
    'לאחר קבלת נתונים עדכניים מ־NinjaTrader הבוט יאמת שוב את הגרף ויחזור לסרוק אוטומטית.'],
  checking_flat: ['The bot is checking for any remaining positions or working orders.',
    'הבוט בודק אם נותרו פוזיציות או פקודות פעילות.'],
  checking_ticket: ['The bot is checking that its order ticket closed.', 'הבוט מוודא שחלונית הפקודה שלו נסגרה.'],
  ticket_open: ['Check whether the ticket is still open. Close the empty ticket using ×.',
    'בדוק אם חלונית הפקודה עדיין פתוחה. אם היא ריקה, סגור אותה ב־×.'],
  ticket_mismatch: ['Check the open ticket for a manual draft. The bot will leave it untouched.',
    'בדוק אם בחלונית הפתוחה יש טיוטה ידנית. הבוט ישאיר אותה כפי שהיא.'],
  pending_journal: ['The bot is waiting for the journal to save the trade.', 'הבוט ממתין לשמירת העסקה ביומן.'],
  panel_unavailable: ['Open Orders → All in TradingView and leave the full table visible.',
    'פתח את Orders → All ב־TradingView והשאר את טבלת הפקודות גלויה.'],
  chart_unavailable: ['Bring the original TradingView chart to the foreground.',
    'החזר את הגרף המקורי ב־TradingView לחזית.'],
  chart_changed: ['Restore the original chart, preset and quantity in TradingView.',
    'החזר את הגרף המקורי, התבנית והכמות ב־TradingView.'],
  cleanup_error: ['The bot could not confirm that the order ticket closed. Check the ticket and Orders → All.',
    'הבוט לא הצליח לאמת שחלונית הפקודה נסגרה. בדוק את החלונית ואת Orders → All.'],
};

interface RiskMessage {
  locked: boolean;
  title: string;
  detail: string;
  closedReview?: true;
}

export function ProtectionNotice({ warning }: { warning: RiskMessage | null }) {
  if (!warning?.locked) return null;
  return <div className={warning.closedReview ? 'notice protection-warning' : 'notice error protection-warning'}
    role={warning.closedReview ? 'status' : undefined}>
    {warning.closedReview ? <Clock3 size={22} aria-hidden="true" /> : <TriangleAlert size={24} aria-hidden="true" />}
    <div><strong>{warning.title}</strong><p>{warning.detail}</p></div>
  </div>;
}

function alignmentLines(alignment: FillAlignment, language: Language) {
  const { t, lang } = learningText(language);
  const fill = number(alignment.fill_price);
  const pair = (stop: number, target: number) => t(
    `SL ${number(stop)} and TP ${number(target)}`, `סטופ ${number(stop)} ויעד ${number(target)}`);
  const initial = pair(alignment.actual_stop_price, alignment.actual_target_price);
  const expected = pair(alignment.stop_price, alignment.target_price);
  const outcome = alignment.status === 'verified'
      ? t('Both exits were verified at 30/30.', 'שתי פקודות היציאה אומתו במרחק 30/30.')
      : alignment.status === 'closed' && alignment.exact_at_close
        ? t('30/30 was confirmed only on the final closed orders.', 'המרחקים 30/30 אומתו רק אחרי סגירת העסקה.')
        : alignment.status === 'closed'
      ? t('The trade closed before 30/30 could be confirmed.', 'העסקה נסגרה לפני שאומתה התאמה ל־30/30.')
      : t('The bot has not confirmed 30/30.', 'הבוט טרם אימת התאמה ל־30/30.');
  const reason = alignment.status !== 'verified' && alignment.reason &&
    Object.hasOwn(alignmentReasons, alignment.reason) && alignmentReasons[alignment.reason][lang];
  return [
    t(`Fill ${fill}. Initially observed ${initial}.`, `מחיר המילוי ${fill}. בקריאה הראשונה נצפו ${initial}.`),
    t(`30/30 from the fill requires ${expected}.`, `לפי המילוי נדרשים ${expected} ל־30/30.`),
    outcome,
    ...(reason ? [reason] : []),
  ];
}

export function riskFault(view: RiskView, language: Language): RiskMessage | null {
  const { t, lang } = learningText(language);
  if (view.quantity_conflict && !['adaptive_protection', 'desktop_uncertain'].includes(view.desktop_result ?? view.status)) {
    const qty = view.chart_quantity;
    return {
      locked: true,
      title: t('Order quantity changed during preparation', 'הכמות השתנתה בזמן הכנת הפקודה'),
      detail: t(
        `No order sent. Close the draft. Restore the original chart quantity (${qty}) or change the selection on the chart once the draft is closed. Scanning resumes automatically.`,
        `לא נשלחה פקודה. סגור את הטיוטה. לאחר הסגירה החזר בגרף את הכמות המקורית (${qty}) או שנה את הכמות בגרף. הסריקה תתחדש אוטומטית.`),
    };
  }
  if (view.status === 'adaptive_protection' || view.desktop_result === 'adaptive_protection') {
    const recovering = view.ticket_cleanup?.shift_recovery_pending === true;
    const alignment = view.fill_alignment;
    const recovery = view.shift_recovery;
    if (view.ticket_cleanup?.link_watch_active && view.desktop_detail === 'bracket_link') {
      return {
        locked: true, title: adaptiveStatuses.adaptive_protection[lang],
        detail: t('Check the position, quantity and both exits in Orders → All. The bot is rechecking the original orders. No new entry will be sent during verification.',
          'בדוק את הפוזיציה, הכמות, הסטופ והיעד ב־Orders → All. הבוט ממשיך לבדוק את הפקודות המקוריות. כניסות חדשות חסומות בזמן האימות.'),
      };
    }
    // The journal can show a closed trade before the latest grid is safe.
    // Only the server can confirm closure and authorize a quiet follow-up.
    if (recovering && alignment?.status === 'closed' && recovery?.phase === 'closed'
      && recovery.verified_closed === true && typeof recovery.order_id === 'string' && recovery.order_id.trim()
      && !view.quantity_conflict && (!view.desktop_result || view.desktop_result === 'adaptive_protection')
      && view.status !== 'desktop_uncertain' && ['price_mismatch', 'risk_limit'].includes(view.desktop_detail ?? '')
      && Object.hasOwn(recoverySteps, recovery.reason)) {
      return {
        locked: true, closedReview: true,
        title: t('Trade closed. New entries paused.', 'העסקה נסגרה. הכניסות מושהות.'),
        detail: recoverySteps[recovery.reason][lang],
      };
    }
    if (recovering && recovery?.reason === 'recheck_after_feed') {
      return {
        locked: true, title: adaptiveStatuses.adaptive_protection[lang],
        detail: t('NinjaTrader reconnected. Check the position and exits in Orders → All. The bot is verifying closure again.',
          'הפיד של NinjaTrader התחבר מחדש. בדוק את הפוזיציה והיציאות ב־Orders → All. הבוט מאמת מחדש את הסגירה.'),
      };
    }
    if (recovering && ['orders_changed', 'feed_reset'].includes(recovery?.reason ?? '')) {
      return {
        locked: true, title: adaptiveStatuses.adaptive_protection[lang],
        detail: (recovery?.reason === 'feed_reset'
          ? t('The feed changed during verification.', 'חיבור הנתונים השתנה במהלך האימות.')
          : t('The order table changed during verification.', 'טבלת הפקודות השתנתה במהלך האימות.'))
          + ' ' + t('Check all positions and working orders in Orders → All.',
            'בדוק את כל הפוזיציות והפקודות הפעילות ב־Orders → All.'),
      };
    }
    const issue = recovering && (!view.desktop_detail || view.desktop_detail === 'price_mismatch')
      ? null : issueText(view.desktop_detail, language);
    const shift = alignment ? alignmentLines(alignment, language).join(' ') : recovering && t(
      'At the fill, the stop and target distances shifted from the fixed 30/30 ticks.',
      'במילוי הפקודה השתנו המרחקים לסטופ וליעד לעומת התכנון הקבוע של 30/30 טיקים.');
    const inspect = alignment && !['verified', 'closed'].includes(alignment.status)
      ? t('Manually check the position, quantity and both original exit orders in Orders → All.',
        'בדוק ידנית את הפוזיציה, הכמות ושתי פקודות היציאה המקוריות ב־Orders → All.')
      : t('Check the position, quantity, stop and target in Orders → All.',
        'בדוק את הפוזיציה, הכמות, הסטופ והיעד ב־Orders → All.');
    const next = recovering ? t(
      'The bot will resume scanning automatically only after it confirms the position is closed and no active orders remain.',
      'הבוט יחדש את הסריקה אוטומטית רק אחרי שיוודא שהפוזיציה נסגרה ושאין פקודות פעילות.')
      : t('Resolve the issue before stopping and rearming the bot.', 'אחרי שפתרת את הבעיה, לחץ עצור ודרוך מחדש.');
    return {
      locked: true, title: adaptiveStatuses.adaptive_protection[lang],
      detail: [issue, shift, inspect, next].filter(Boolean).join(' '),
    };
  }
  if (view.status === 'risk_limit' || view.status === 'adaptive_bracket') {
    const skip = view.last_execution_skip;
    const detail = skip?.reason === view.status ? ticketDetail(skip, language) : null;
    const draft = t('Review and close any open draft without submitting it.',
      'אם נשארה טיוטה פתוחה, בדוק וסגור אותה בלי לשלוח.');
    if (view.status === 'risk_limit') {
      const limit = skip?.reason === 'risk_limit' && skip.limit_usd != null
        ? skip.limit_usd : tradeLimit(view, view.chart_quantity);
      const cap = limit == null
        ? t('Check the risk limit for the selected quantity.', 'בדוק את תקרת הסיכון לכמות שבחרת.')
        : t(`Planned risk for the entire trade must stay within ${usd(limit)}.`,
          `תקרת הסיכון המתוכנן היא ${usd(limit)} לכל החוזים בעסקה יחד.`);
      const message = detail && (skip?.ticket_issue !== 'risk_limit' || skip.stress_risk_usd != null)
        ? detail : [cap, detail].filter(Boolean).join(' ');
      return {
        locked: false, title: adaptiveStatuses.risk_limit[lang],
        detail: detail ? message + ' ' + draft : message,
      };
    }
    return {
      locked: false, title: adaptiveStatuses.adaptive_bracket[lang],
      detail: (detail ?? t('Check the quantity and both exits in ticks.',
        'ודא שהכמות נכונה ושהסטופ והיעד מוגדרים בטיקים.')) + ' ' + draft,
    };
  }
  return null;
}

export function RiskNote({ language }: { language: Language }) {
  const { t } = learningText(language);
  return <p className="muted">{t(
    'For each contract, the estimate includes $3.10 in round-trip fees and one tick of slippage on the stop. Actual losses can exceed the limit.',
    'לכל חוזה האומדן כולל עמלה של $3.10 לכניסה וליציאה יחד והחלקה של טיק אחד בסטופ. ההפסד בפועל עלול להיות גבוה מהתקרה.')}</p>;
}

export function ChartRiskRow({ risk, armed, language }: { risk: ChartRisk; armed: boolean; language: Language }) {
  const { t, lang } = learningText(language);
  const { fixed_stop_ticks: stop, fixed_target_ticks: target,
    fixed_planned_risk_usd: total } = risk;
  const quantity = armed ? risk.chart_quantity : null;
  const limit = tradeLimit(risk, quantity);
  if (limit == null && !risk.nq_fixed_30) return null;
  const planReady = limit != null && quantity != null && stop != null && target != null && total != null;
  return <div className="entry-policy-row">
    <strong>{t('Risk limit per trade', 'תקרת סיכון לעסקה')}</strong>
    {limit == null ? <>
      <span>{t('Total by contract count', 'תקרה כוללת לפי מספר החוזים')}</span>
      {nqLimits(risk).map((amount, index) => <bdi dir="ltr" key={index}>{index + 1} NQ · {usd(amount)}</bdi>)}
    </> : <span><bdi dir="ltr">{usd(limit).replace(/\.00$/, '')}</bdi> {t('across all contracts', 'לכל החוזים יחד')}</span>}
    <span>{quantity == null || limit == null
      ? t('Choose 1–5 contracts on the chart', 'בחר 1–5 חוזים בגרף')
      : <>{t('Chart quantity', 'כמות בגרף')} · <bdi dir="ltr">{quantity}</bdi></>}</span>
    {risk.nq_fixed_30 && risk.fill_anchored_nq === true && <span>
      {t('Fixed NQ exits · 30/30 check against the actual fill', 'יציאות NQ קבועות · בדיקת 30/30 לפי מחיר המילוי בפועל')}
    </span>}
    {planReady && <>
      <span>{t('Fixed exits', 'יציאות קבועות')} · <bdi dir="ltr">SL {stop} · TP {target}</bdi> {t('ticks', 'טיקים')}
        {risk.nq_fixed_30 && stop === 30 && target === 30 && t(' (7.5 points each way)', ' (7.5 נקודות לכל צד)')}</span>
      <span>{t('Total planned risk', 'סיכון מתוכנן לכל העסקה')} · <bdi dir="ltr">{usd(total)}</bdi></span>
      {risk.nq_fixed_30 && risk.nq_quote_gap_ticks === 1 && quantity > 1 && stop === 30 && target === 30
        && Math.round((limit - total) * 100) === 500 * quantity && <span>
          {t('Allowance for a one-tick quote gap', 'מרווח לפער של טיק אחד בין הציטוטים')} · <bdi dir="ltr">{usd(limit - total)}</bdi>
        </span>}
      {stop < 30 && <span>{t('The fixed stop was shortened to keep the trade within the limit.',
        'הסטופ הקבוע קוצר כדי לעמוד בתקרת הסיכון לעסקה.')}</span>}
    </>}
    <details>
      <summary>{t('Risk calculation and TradingView settings', 'חישוב הסיכון והגדרות TradingView')}</summary>
      {risk.nq_fixed_30 && <p>{t(
        'The ticket sets the stop and target at 30 ticks each (7.5 points). The fill price can change the actual distances. Validated dynamic exits retain their own limits.',
        'בכרטיס הפקודה הסטופ והיעד הקבועים הם 30 טיקים לכל צד (7.5 נקודות). מחיר המילוי עשוי לשנות את המרחק בפועל. תקרות הסיכון ליציאות דינמיות נשארות ללא שינוי.')}</p>}
      {risk.nq_fixed_30 && risk.nq_quote_gap_ticks === 1 && <p>{t(
        'For 2–5 NQ contracts with fixed exits, the limit allows a one-tick difference between NinjaTrader and the TradingView ticket. A larger gap blocks entry.',
        'ב־2–5 חוזי NQ עם יציאות קבועות, התקרה מאפשרת פער של טיק אחד בין הציטוט של NinjaTrader לכרטיס הפקודה ב־TradingView. פער גדול יותר חוסם את הכניסה.')}</p>}
      <p>{t('Select 1–5 contracts on the TradingView chart. Before each entry the bot reads your selection, matches its new ticket to it and verifies both again before sending.',
        'בגרף TradingView בוחרים 1–5 חוזים. לפני כל כניסה הבוט קורא את הבחירה, מתאים לה את הכרטיס שפתח ובודק שוב את הכמות בגרף ובכרטיס לפני השליחה.')}</p>
      <RiskNote language={language} />
      <p>{t('Set TradingView to English.', 'בחר אנגלית ב־TradingView.')} {ticketIssues.columns[lang]}</p>
      <p>{t('Without Placing Time, the bot compares the complete lists of order IDs before and after submission and checks the quantities.',
        'כשאין Placing Time, הבוט משווה את כל מזהי הפקודות לפני השליחה ואחריה ובודק את הכמויות.')}</p>
    </details>
  </div>;
}

export function EntryRisk({ evidence, language }: { evidence?: RiskEvidence | null; language: Language }) {
  const { risk_plan: plan, risk_fill: fill, fill_alignment: alignment } = evidence ?? {};
  if (!plan && !fill && !alignment) return null;
  const warning = fill?.issue || (alignment && alignment.status !== 'verified');
  const { t } = learningText(language);
  const row = (label: string, check: RiskCheck) => <p>
    {label} · <bdi dir="ltr">{usd(check.planned_risk_usd)}</bdi><br />
    {t('Qty', 'כמות')} {check.quantity ?? '—'} · <bdi dir="ltr">SL {check.stop_ticks ?? '—'} · TP {check.target_ticks ?? '—'}</bdi> {t('ticks', 'טיקים')}
    {(check.fill_price != null || check.reference_price != null) && <>
      <br />{check.fill_price != null ? t('Fill', 'מילוי') : t('Reference', 'מחיר ייחוס')}{' '}
      <bdi dir="ltr">{number(check.fill_price ?? check.reference_price)}</bdi>
      <br /><bdi dir="ltr">SL {number(check.stop_price)} · TP {number(check.target_price)}</bdi>
    </>}
  </p>;
  return <details className="entry-risk">
    <summary className={warning ? 'negative' : undefined}>
      {warning ? t('Risk warning', 'התראת סיכון') : t('Est. risk', 'אומדן סיכון')}{' '}
      <bdi dir="ltr">{usd((fill ?? plan)?.planned_risk_usd)}</bdi>
    </summary>
    {fill?.issue && <p className="negative">{issueText(fill.issue, language)}</p>}
    {alignment && <p>{alignmentLines(alignment, language).map(line => <span key={line}>{line}<br /></span>)}</p>}
    {plan && row(t('Before submission', 'לפני השליחה'), plan)}
    {fill && row(t('At the fill', 'לפי המילוי'), fill)}
    {fill?.link_method === 'order_ids' && fill.stop_order_id && fill.target_order_id && <p>
      {t('Exit order IDs at verification', 'מזהי פקודות היציאה בזמן האימות')}<br />
      <bdi dir="ltr">SL #{fill.stop_order_id}</bdi><br />
      <bdi dir="ltr">TP #{fill.target_order_id}</bdi>
    </p>}
    {typeof fill?.shift_ticks === 'number' && fill.shift_ticks !== 0 && <p>
      {t('Change in stop distance', 'שינוי במרחק לסטופ')}{' '}
      <bdi dir="ltr">{fill.shift_ticks > 0 ? '+' : ''}{fill.shift_ticks}</bdi> {t('ticks', 'טיקים')}
    </p>}
    <RiskNote language={language} />
  </details>;
}
