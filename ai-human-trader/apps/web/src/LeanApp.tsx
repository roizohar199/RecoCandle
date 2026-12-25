import { useEffect, useRef, useState } from 'react';
import { Bell, BellOff, BrainCircuit, CandlestickChart, Gamepad2, Radio, Square } from 'lucide-react';
import { Chart, ChartAttribution } from './Chart';
import { EntryHistory, useJournal } from './EntryHistory';
import { TradingRoom } from './TradingRoom';
import './tradingRoom.css';
import { ChartRiskRow, LastTicketIssue, ProtectionNotice, riskFault, type ChartRisk, type ExecutionSkip, type RiskView } from './EntryRisk';
import { Formula26Status, type Formula26State } from './Formula26';
import { GrantVerification } from './GrantVerification';
import { Learning } from './Learning';
import { TimeMachineReport } from './TimeMachineReport';
import { ModelRouting, type RoutingState } from './ModelRouting';
import { QuantInfluence, QuantStatus, type QuantDecision, type QuantState } from './QuantStatus';
import { RoiSignals, type RoiState } from './RoiSignals';
import { adaptiveStatuses, learningText, type Language } from './learningText';
import type { AnalysisBudget } from './GrantVerification';
import { number } from './i18n';
import { frames } from './model';
import type { Candle, Frame } from './model';
import { useDesk } from './store';

type Mode = 'stopped' | 'observe' | 'desktop' | 'desktop_continuous';
type Venue = 'tradingview' | 'ninjatrader';
type DesktopPermission = NotificationPermission | 'unsupported';
type DesktopAlerts = { enabled: boolean; status: 'active' | 'off' | 'blocked' | 'checking' | 'error'; sent?: boolean };

function notificationPermission(): DesktopPermission {
  return typeof Notification === 'undefined' ? 'unsupported' : Notification.permission;
}

interface AdaptivePolicy {
  status: 'active' | 'gathering' | 'disabled' | 'unavailable';
  day: string;
  published: string;
  models: Record<string, string>;
  rule: 'baseline' | 'drift' | 'breadth' | 'pullback_repeat';
  version: number;
  simulation_rule: string;
  ideas?: { id: string; title: string; side: 'BUY' | 'SELL'; pattern: string; timeframe: string }[];
  brackets?: { active: boolean; status: string; version: number };
}

export interface MarketView extends RiskView {
  receivedAt: number;
  roi_nq?: RoiState | null;
  mode: Mode;
  execution_venue?: Venue;
  ninja_execution?: { available: boolean; connected: boolean; account?: string | null; quantity?: number | null;
    pending: boolean };
  source: string | null;
  fresh: boolean;
  instrument: string;
  expiry: string;
  ai_ready: boolean;
  desktop_enabled: boolean;
  desktop_alerts?: DesktopAlerts | null;
  last_ticket_skip?: ExecutionSkip | null;
  signal: 'BUY' | 'SELL' | 'WAIT' | null;
  price: number | null;
  adaptive?: AdaptivePolicy | null;
  analysis_budget?: AnalysisBudget | null;
  model_routing?: RoutingState | null;
  quant_engine?: QuantState | null;
  last_analysis?: { model?: string; execution_block?: string | null;
    quant_decision?: QuantDecision;
    es_decision?: { action: string; effect: string | null } } | null;
  es_feed?: { expiry: string; fresh: boolean; ready: boolean };
  history?: { status: 'waiting' | 'partial' | 'loaded'; minutes: number;
    closed_bars: Record<'1m' | '5m' | '15m' | '1h', number> };
  local_scan?: { active: boolean; trades: number; matches: number; error: boolean };
  recent_waits?: { at: string; source: string; model: string | null; reason: string | null; es_effect?: string;
    quant_decision?: QuantDecision }[];
  equities?: {
    configured_symbols: number;
    fresh_symbols: number;
    sending_to_ai: boolean;
    source: string;
    unavailable: boolean;
  } | null;
  last_equity_analysis?: { snapshot_at: string; tickers: string[]; signal: 'BUY' | 'SELL' | 'WAIT' } | null;
  entry_strategy?: 'chart' | 'absorption' | 'both';
  formula26?: Formula26State | null;
  prior_high?: {
    status: string;
    last_attempt: { session: string; result: string } | null;
  } | null;
  last_absorption_review?: {
    candidate: { side: 'BUY' | 'SELL'; level: number; confirmed_at: number };
    action: 'BUY' | 'SELL' | 'WAIT' | null;
    model: string | null;
  } | null;
  entry_review_version?: number | null;
  entry_review_error?: boolean;
  filings?: {
    ready: boolean;
    fresh_issuers: number;
    configured_issuers: number;
    recent: { symbol: string; form: string; first_observed_at: string }[];
  } | null;
  charts: Record<Frame, Candle[]>;
}

const statusText: Record<string, [string, string]> = {
  ...adaptiveStatuses,
  ninja_waiting_for_bridge: ['Waiting for the NinjaTrader execution bridge', 'ממתין לחיבור הביצוע של NinjaTrader'],
  ninja_checking_protection: ['Checking NinjaTrader protective orders', 'בודק את פקודות ההגנה ב־NinjaTrader'],
  ninja_protection_error: ['Check the NinjaTrader protective orders', 'בדוק את פקודות ההגנה ב־NinjaTrader'],
  ninja_account_changed: ['NinjaTrader account or execution session changed', 'חשבון NinjaTrader או חיבור הביצוע השתנה'],
  waiting_for_setup: ['Awaiting setup', 'ממתין להגדרה'],
  waiting_for_quotes: ['Awaiting fresh quotes', 'ממתין לציטוטים עדכניים'],
  waiting_for_breakout_confirmation: ['Waiting for 15-second breakout confirmation', 'ממתין לאישור פריצה ב־15 שניות'],
  waiting_for_short_reversal_confirmation: ['Short reversal needs a 15-second close below the preceding low',
    'היפוך לשורט ממתין לסגירת נר 15 שניות מתחת לשפל הנר הקודם'],
  waiting_for_breakout_price: ['Price is more than 4 points past the breakout level',
    'מחיר הכניסה התרחק יותר מ־4 נקודות מרמת הפריצה'],
  waiting_for_retry_confirmation: ['Waiting for a new 15-second break after two stops',
    'ממתין לפריצה חדשה ב־15 שניות אחרי שני סטופים'],
  sim101_overnight_model_entry: ['Sim101 model entry skipped until 09:30 New York time',
    'כניסת מודל ב־Sim101 סוננה עד 09:30 שעון ניו יורק'],
  stopped: ['Stopped', 'עצור'],
  analyzing: ['Analyzing', 'מנתח'],
  watching: ['Watching', 'צופה'],
  analysis_unavailable: ['OpenAI unavailable. Retrying…', 'OpenAI לא זמין. מנסה שוב…'],
  budget_pacing: ['Waiting for the next model review', 'ממתין לבדיקת המודל הבאה'],
  budget_deadline: ['Older decision discarded', 'ההחלטה לא התקבלה בזמן'],
  budget_limit: ['Analysis paused by the API cap', 'הניתוח מושהה לפי תקרת ה־API'],
  budget_renewal: ['Awaiting verification of the new grant', 'ממתין לאימות זיכוי החודש החדש'],
  desktop_arming: ['Switch to the TradingView chart now', 'עבור עכשיו לגרף ב־TradingView'],
  desktop_armed: ['TradingView armed', 'המסחר ב־TradingView דרוך'],
  desktop_waiting_for_chart: ['Waiting for the TradingView chart in the foreground', 'ממתין שגרף TradingView יחזור לחזית'],
  desktop_checking: ['Verifying the TradingView chart and trade button', 'מאמת את הגרף וכפתור המסחר ב־TradingView'],
  desktop_clicked: ['Clicked. Check Orders in TradingView.', 'הכפתור נלחץ. בדוק את הפקודה ב־TradingView.'],
  desktop_waiting_for_orders_panel: ['Waiting for Orders → All in TradingView', 'ממתין לתצוגת Orders → All ב־TradingView'],
  desktop_waiting_for_ticket: ['Checking that the order ticket closed', 'מוודא שחלונית הפקודה נסגרה'],
  desktop_waiting_for_quantity: ['Waiting for a fresh chart selection of 1–5 contracts', 'ממתין לבחירת כמות בגרף של 1–5 חוזים'],
  desktop_waiting_for_order: ['Waiting for confirmation in TradingView Orders', 'ממתין לאישור הפקודה ב־TradingView'],
  desktop_waiting_for_flat: ['Waiting for the position and working orders to close', 'ממתין לסגירת הפוזיציה והפקודות הפעילות'],
  desktop_waiting_for_next_candle: ['Waiting for the next one-minute candle', 'ממתין לנר הדקה הבא'],
  desktop_blocked: ['Waiting for a TradingView fix', 'ממתין לתיקון ב־TradingView'],
  desktop_uncertain: ['Click outcome unknown. Check Orders before rearming.', 'תוצאת הלחיצה לא ידועה. בדוק פקודות לפני הפעלה נוספת.'],
};

function EntryPolicy({ policy, armed, language, indicator, risk, lastSkip }: {
  policy: AdaptivePolicy; armed: boolean; language: Language; indicator: boolean;
  risk: ChartRisk;
  lastSkip?: ExecutionSkip | null;
}) {
  const { t, model, setup, side } = learningText(language);
  const labels = {
    active: t('Validated checks', 'בדיקות שעברו אימות'),
    gathering: t('Gathering evidence · Default checks', 'איסוף נתונים · בדיקות ברירת מחדל'),
    disabled: t('Adaptive checks disabled', 'ההתאמה האוטומטית כבויה'),
    unavailable: t('Adaptive checks unavailable', 'מצב ההתאמה אינו זמין'),
  };
  const filters = {
    baseline: t('Default entry checks', 'בדיקות כניסה רגילות'),
    drift: t('Skip adverse price moves over one point', 'דילוג אם המחיר הורע ביותר מנקודה'),
    breadth: t('Skip longs when ≤25% of stocks rise and shorts when ≥75% rise',
      'דילוג על לונג כשעד 25% מהמניות עולות ועל שורט כש־75% ומעלה עולות'),
    pullback_repeat: t('One short pullback per 5-minute bar', 'שורט אחד בתיקון מגמה בכל נר של 5 דקות'),
  };
  const bracketStates: Record<string, string> = {
    gathering: t('Gathering evidence', 'איסוף נתונים'),
    validating: t('Under validation', 'באימות'),
    rolled_back: t('Rolled back', 'חזרה לגרסה הקודמת'),
    disabled: t('Disabled', 'כבוי'),
    unavailable: t('Unavailable', 'לא זמין'),
    rejected: t('Rejected', 'נדחה'),
  };
  const { ideas, brackets } = policy;
  const models = Object.entries(policy.models ?? {}).filter(([id]) => !indicator || id !== 'absorption');
  return <section className="panel entry-policy">
    <h2>{t('TradingView entry checks', 'בדיקות כניסה ב־TradingView')}</h2>
    <span className={'brain-state ' + policy.status}>{labels[policy.status]}</span>
    {!armed && <span>{t('Trading not armed', 'המסחר אינו דרוך')}</span>}
    {policy.status === 'active' && <>
      <span>{t('Entry filter', 'מסנן כניסה')} · {filters[policy.rule]}</span>
      <span>{t('Version', 'גרסה')} {policy.version} · <bdi>{policy.day}</bdi></span>
      <div className="entry-policy-models">
        <strong>{t('Confirming model', 'מודל מאשר')}</strong>
        {models.map(([id, selected]) => <span key={id}>{setup(id)} · <bdi>{model(selected)}</bdi></span>)}
        <span>{indicator ? t('ROI NQ uses the confirmed triangle', 'הכניסה ב־ROI NQ נקבעת לפי המשולש המאושר')
          : models.length ? t('Other setups use the default model selection', 'בשאר הסטאפים נשמרת בחירת ברירת המחדל')
          : t('Default model selection for all setups', 'בחירת ברירת המחדל לכל הסטאפים')}</span>
      </div>
    </>}
    {ideas && <div className="entry-policy-row">
      <strong>{t('Validated setups', 'סטאפים מאומתים')}</strong>
      {ideas.length ? ideas.map(idea => <span key={idea.id} title={idea.title}>
        <bdi>{language === 'he' && idea.title ? idea.title : [setup(idea.pattern), side(idea.side), idea.timeframe].join(' · ')}</bdi>
      </span>) : <span className="muted">{t('No new setups selected', 'טרם נבחרו סטאפים חדשים')}</span>}
    </div>}
    {brackets?.status && <div className="entry-policy-row">
      <strong>{t('Stop and target', 'סטופ ויעד')}</strong>
      {brackets.active ? <>
        <span className="brain-state active">{t('Dynamic · Validated separately', 'דינמיים · עברו אימות נפרד')}</span>
        <span>{t('Market order ticket with stop and target attached before submission',
          'טופס פקודת Market עם סטופ ויעד מצורפים לפני השליחה')}</span>
      </> : <>
        <span>{risk.risk_limit_usd != null ? t('Fixed exits subject to the trade risk limit', 'יציאות קבועות בכפוף לתקרת הסיכון לעסקה')
          : t('Existing chart preset', 'תבנית הפקודה הקיימת בגרף')}</span>
        <span className="muted">{t('Dynamic levels', 'רמות דינמיות')} · {bracketStates[brackets.status] ?? t('Inactive', 'לא פעילות')}</span>
      </>}
      <span className="muted">{t('Version', 'גרסה')} {brackets.version}</span>
    </div>}
    <ChartRiskRow risk={risk} armed={armed} language={language} />
    <LastTicketIssue skip={lastSkip} language={language} />
  </section>;
}

const priorHighStatus: Record<string, [string, string]> = {
  waiting_for_quotes: statusText.waiting_for_quotes,
  wrong_contract: ['Check the dated NQ contract', 'יש לבדוק את חודש החוזה של NQ'],
  outside_session: ['Outside regular hours', 'מחוץ לשעות המסחר הרגילות'],
  incomplete_session: ['Missing data since the open', 'חסרים נתונים מתחילת המסחר'],
  calendar_unavailable: ['Session calendar unavailable', 'לוח המסחר אינו זמין'],
  cache_error: ['Could not load or save the price range', 'שגיאה בקריאה או בשמירה של טווח המחירים'],
  conflicting_previous: ['Previous session ranges disagree', 'נתוני הטווח של אתמול סותרים זה את זה'],
  insufficient_previous: ['Missing prior session range', 'חסר טווח המחירים של אתמול'],
  watching: ['Watching for a false breakout', 'ממתין לפריצת שווא'],
  no_signal: ['Entry window ended without a signal', 'חלון הכניסה הסתיים ללא איתות'],
  missing_confirmation: ['Missing 15s candles', 'חסרים נרות של 15 שניות'],
  rejected: ['No confirmation on the 15s close', 'נר 15 שנ׳ לא אישר את האיתות'],
  confirmed: ['Signal confirmed on the 15s close', 'נר 15 שנ׳ אישר את האיתות'],
  expired: ['Signal expired', 'תוקף האיתות פג'],
};

const priorHighAttempt: Record<string, [string, string]> = {
  ...adaptiveStatuses,
  wrong_layout: ['Check the TradingView layout', 'יש לבדוק את ה־Layout ב־TradingView'],
  wrong_preset: ['Check the order preset', 'יש לבדוק את תבנית הפקודה'],
  already_attempted: ['Already attempted this session', 'כבר היה ניסיון כניסה באותו יום מסחר'],
  review_error: ['Entry record unavailable', 'רישום הכניסה אינו זמין'],
  expired: priorHighStatus.expired,
  blocked: ['Entry blocked', 'הכניסה נחסמה'],
  dispatched: ['Entry clicked, fill unverified', 'כפתור הכניסה נלחץ, המילוי טרם אומת'],
  filled: ['Fill confirmed', 'המילוי אומת'],
};

function problemDetail(detail: string | null, language: 'he' | 'en') {
  if (language === 'en') return detail ?? 'Check that the chart and both Market buttons are visible.';
  if (detail?.includes('covered or unavailable')) return 'סגור תפריט או חלון שמכסה את כפתור הקנייה או המכירה בגרף.';
  if (detail?.includes('preset and quantity')) return 'החזר בגרף את תבנית הפקודה והכמות שהיו בזמן הדריכה.';
  if (detail?.includes('preset')) return 'בחר את אותה תבנית Market בכפתורי הקנייה והמכירה.';
  if (detail?.toLowerCase().includes('quantity')) return 'הצג את הכמות ואת כפתורי הקנייה והמכירה בגרף.';
  if (detail?.startsWith('Keep one chart')) return 'השאר גלוי גרף אחד של החוזה שבחרת.';
  return 'ודא שהגרף וכפתורי הקנייה והמכירה גלויים ב־TradingView.';
}

function ScanStatus({ snapshot, language }: { snapshot: MarketView; language: Language }) {
  const t = (en: string, he: string) => language === 'he' ? he : en;
  const { local_scan: scan, history, recent_waits: waits = [] } = snapshot;
  if (!scan || !history) return null;
  const source = (name: string) => name === 'local' ? t('Local trigger', 'זיהוי מקומי')
    : name === 'confirmation' ? t('Second review', 'אימות נוסף')
    : name === 'absorption' ? t('Absorption', 'ספיגה') : t('Chart', 'גרף');
  const { model } = learningText(language);
  return <section className="panel scan-status" aria-label={t('Scan and history', 'סריקה והיסטוריה')}>
    <div className="scan-line">
      <span className={scan.error ? 'scan-error' : ''}>
        <span className={'status-dot ' + (scan.active && snapshot.fresh ? 'is-green' : '')} />
        {scan.error ? t('Local scan failed', 'תקלה בסריקה המקומית')
          : !scan.active ? t('Local scan inactive', 'סריקה מקומית לא פעילה')
          : snapshot.fresh ? t('Local scan active', 'סריקה מקומית פעילה')
          : t('Waiting for fresh quotes', 'ממתין לציטוטים עדכניים')}
      </span>
      <span>{t('Local triggers since start', 'זיהויים מקומיים מההפעלה')} <bdi>{scan.matches}</bdi></span>
      <span>{history.status === 'waiting' ? t('Waiting for NinjaTrader history', 'ממתין להיסטוריה מ־NinjaTrader')
        : <>{history.status === 'loaded' ? t('History loaded', 'היסטוריה נטענה') : t('Partial history', 'היסטוריה חלקית')}
          {' · '}<bdi>{history.minutes}</bdi> {t('minute bars', 'נרות דקה')}
          {' · '}<bdi>{history.closed_bars['1h']}</bdi> {t('hourly bars', 'נרות שעה')}</>}</span>
    </div>
    {waits.length > 0 && <details className="scan-waits">
      <summary>{t('Recent WAIT decisions', 'סיבות להמתנה')} · <bdi>WAIT</bdi>
        {' · '}<bdi>{waits.length}</bdi></summary>
      <ol>{waits.map((item) => <li key={item.at + item.source}>
        <time dir="ltr" dateTime={item.at}>{new Date(item.at).toLocaleTimeString('en-GB', { timeZone: 'Asia/Jerusalem' })}</time>
        <bdi>{model(item.model)}</bdi><span>{source(item.source)}</span>
        <span><bdi>{item.reason || t('No reason returned', 'לא התקבלה סיבה מהמודל')}</bdi>
          {item.es_effect && <><br />ES · <bdi>{item.es_effect}</bdi></>}
          <QuantInfluence decision={item.quant_decision} language={language} /></span>
      </li>)}</ol>
    </details>}
    {waits.length > 0 && <p>{t('Last WAIT', 'המתנה אחרונה')} · <bdi>{model(waits[0].model)}</bdi>
      {' · '}<bdi>{waits[0].reason || t('No reason returned', 'לא התקבלה סיבה מהמודל')}</bdi></p>}
  </section>;
}

function FaultPopup({ title, detail, close, permission, delay = 0 }: {
  title: string;
  detail: string;
  close: string;
  permission: DesktopPermission;
  delay?: number;
}) {
  const [ready, setReady] = useState(delay === 0);
  const [dismissed, setDismissed] = useState(false);
  useEffect(() => {
    if (!ready) {
      const timer = setTimeout(() => setReady(true), delay);
      return () => clearTimeout(timer);
    }
    if (!dismissed && permission === 'granted' && !document.hasFocus()) {
      try {
        const notification = new Notification(title, { body: detail, tag: 'aht-fault' });
        return () => notification.close();
      }
      catch { /* The console popup remains available when desktop notifications fail. */ }
    }
  }, [title, detail, permission, ready, delay, dismissed]);
  if (!ready || dismissed) return null;
  return <aside className="notice error lean-fault-popup" role="alert">
    <div><strong>{title}</strong><p>{detail}</p></div>
    <button type="button" className="btn secondary" onClick={() => setDismissed(true)}>{close}</button>
  </aside>;
}

async function request(path: string, mode?: Mode, venue?: Venue, account?: string, quantity?: number): Promise<MarketView> {
  const result = await fetch('/api/lean/' + path, {
    method: mode ? 'POST' : 'GET',
    headers: mode ? { 'Content-Type': 'application/json' } : undefined,
    body: mode ? JSON.stringify({ mode, venue, account, quantity }) : undefined,
    cache: 'no-store',
  });
  const body = await result.json();
  if (!result.ok) throw new Error(body.detail ?? 'Workstation unavailable');
  return { ...body, receivedAt: Date.now() } as MarketView;
}

export default function LeanApp() {
  const [language, setLanguage] = useState<'he' | 'en'>(() =>
    new URLSearchParams(location.search).get('lang') === 'en' ? 'en' : 'he');
  const [view, setView] = useState(() => new URLSearchParams(location.search).get('view'));
  const learning = view === 'learning';
  const room = view === 'room';
  const [snapshot, setSnapshot] = useState<MarketView | null>(null);
  const [historyPage, setHistoryPage] = useState(1);
  const journal = useJournal(room ? 1 : historyPage, snapshot?.entry_review_version);
  const [frame, setFrame] = useState<Frame>('1m');
  const [message, setMessage] = useState('');
  const [connectionError, setConnectionError] = useState(false);
  const [busy, setBusy] = useState(false);
  const controlRevision = useRef(0);
  const [permission, setPermission] = useState(notificationPermission);
  const [notificationHelp, setNotificationHelp] = useState(false);
  const [notificationBusy, setNotificationBusy] = useState(false);
  const [notificationMessage, setNotificationMessage] = useState('');
  const t = (en: string, he: string) => language === 'he' ? he : en;
  const riskWarning = snapshot && riskFault(snapshot, language);
  const protection = riskWarning?.locked;
  const closedReview = riskWarning?.closedReview;
  const status = (value: string) => value === 'adaptive_protection' && closedReview
    ? t('Post-trade checks', 'בדיקות אחרי סגירת העסקה')
    : statusText[value]?.[language === 'he' ? 1 : 0] ?? value;
  const fault: { title: string; detail: string; delay?: number } | null = closedReview ? null
    : snapshot?.execution_venue === 'ninjatrader' &&
      (snapshot.status === 'ninja_protection_error' || snapshot.desktop_result === 'desktop_uncertain') ? {
      title: status('ninja_protection_error'),
      detail: t('Check the selected account position and orders in NinjaTrader Control Center.',
        'בדוק את הפוזיציה והפקודות של החשבון שנבחר ב־Control Center של NinjaTrader.'),
    }
    : protection ? riskWarning
    : snapshot?.desktop_result === 'desktop_uncertain' ? {
    title: t('TradingView order outcome unknown', 'תוצאת הפקודה ב־TradingView אינה ידועה'),
    detail: t('Check Orders → All. After verifying the outcome, stop and arm the bot again.',
      'בדוק את Orders → All. אחרי אימות תוצאת הפקודה, לחץ עצור ודרוך מחדש.'),
  } : snapshot?.desktop_result === 'desktop_blocked' ? {
    title: status('desktop_blocked'), detail: problemDetail(snapshot.desktop_detail, language),
  } : riskWarning ? riskWarning : snapshot?.status === 'analysis_unavailable' ? {
    title: status('analysis_unavailable'),
    detail: t('Check the internet connection and OpenAI API availability.', 'בדוק את חיבור האינטרנט ואת הזמינות של OpenAI API.'),
  } : snapshot?.status === 'budget_limit' || snapshot?.status === 'budget_renewal' ? {
    title: status(snapshot.status),
    detail: t('The bot is monitoring existing orders. New analysis requires a verified balance.',
      'הבוט עוקב אחר הפקודות הקיימות. ניתוח חדש דורש יתרת קרדיט מאומתת.'),
  } : snapshot?.status === 'desktop_waiting_for_ticket' ? {
    title: t('TradingView order ticket is still open', 'חלונית הפקודה ב־TradingView עדיין פתוחה'),
    detail: t('Check the ticket for a manual draft. Once the pane is closed and Orders → All is visible, scanning resumes automatically.',
      'בדוק אם יש טיוטה ידנית. הסריקה תתחדש אוטומטית אחרי סגירת החלונית וחזרה לתצוגת Orders → All.'),
    delay: 6000,
  } : snapshot?.status === 'desktop_waiting_for_orders_panel' ? {
    title: status('desktop_waiting_for_orders_panel'),
    detail: t('Open the account panel. Close any alert covering the Orders tab and select All.',
      'פתח את חלונית החשבון, סגור התראה שמכסה את לשונית Orders ובחר All.'),
    delay: 16000,
  } : null;

  useEffect(() => {
    document.documentElement.lang = language;
    document.documentElement.dir = language === 'he' ? 'rtl' : 'ltr';
    useDesk.setState({ language });
  }, [language]);

  function selectView(next: 'learning' | 'room' | null) {
    const url = new URL(location.href);
    if (next) url.searchParams.set('view', next);
    else url.searchParams.delete('view');
    history.replaceState(history.state, '', url);
    setView(next);
  }

  useEffect(() => {
    let active = true;
    let timer: ReturnType<typeof setTimeout>;
    async function refresh() {
      // A poll started before Stop or a new session must not restore an obsolete warning.
      const revision = controlRevision.current;
      try {
        const next = await request('state');
        if (active && revision === controlRevision.current) {
          setSnapshot(next);
          setConnectionError(false);
        }
      } catch {
        if (active && revision === controlRevision.current) setConnectionError(true);
      } finally {
        if (active) timer = setTimeout(refresh, 1000);
      }
    }
    void refresh();
    return () => { active = false; clearTimeout(timer); };
  }, []);

  async function changeMode(mode: Mode, venue?: Venue, account?: string, quantity?: number) {
    controlRevision.current++;
    setBusy(true);
    setMessage('');
    try {
      const next = await request('control', mode, venue, account, quantity);
      controlRevision.current++;
      setSnapshot(next);
      setConnectionError(false);
    } catch (error) { setMessage((error as Error).message); }
    finally { setBusy(false); }
  }

  async function openNotifications() {
    setNotificationMessage('');
    if (snapshot?.desktop_alerts) {
      setNotificationHelp((visible) => !visible);
      return;
    }
    const current = notificationPermission();
    setPermission(current);
    if (current !== 'default') {
      setNotificationHelp((visible) => !visible);
      return;
    }
    try { setPermission(await Notification.requestPermission()); }
    catch { setPermission(notificationPermission()); }
    setNotificationHelp(true);
  }

  async function configureAlerts(action: 'enable' | 'disable' | 'test') {
    setNotificationBusy(true);
    setNotificationMessage('');
    try {
      const reply = await fetch('/api/lean/desktop-alerts/' + action, { method: 'POST' });
      if (!reply.ok) throw new Error();
      const value: DesktopAlerts = await reply.json();
      controlRevision.current++;
      setSnapshot((current) => current && { ...current, desktop_alerts: value });
      if (action === 'test') {
        setNotificationMessage(value.sent ? t('Test alert sent to Windows.', 'התראת בדיקה נשלחה ל־Windows.')
          : t('Windows did not accept the test alert.', 'Windows לא קיבל את התראת הבדיקה.'));
      }
    } catch {
      setNotificationMessage(t('Could not update desktop alerts.', 'לא ניתן לעדכן את התראות המחשב.'));
    } finally {
      setNotificationBusy(false);
    }
  }

  function renderStatus() {
    if (!snapshot) return null;
    const desktopAlerts = snapshot.desktop_alerts;
    const alertState = connectionError ? 'error' : desktopAlerts?.status ??
      (permission === 'granted' ? 'active' : permission === 'denied' ? 'blocked' : 'off');
    const alertLabel = {
      active: desktopAlerts ? t('Desktop alerts active', 'התראות במחשב פעילות')
        : t('Browser alerts active', 'התראות דפדפן פעילות'),
      off: t('Desktop alerts off', 'התראות במחשב כבויות'),
      blocked: t('Desktop alerts blocked', 'התראות במחשב חסומות'),
      checking: t('Checking desktop alerts', 'בודק התראות במחשב'),
      error: t('Desktop alerts unavailable', 'התראות במחשב אינן זמינות'),
    }[alertState];
    const quote = snapshot.price === null ? '—' : number(snapshot.price);
    const armed = snapshot.mode === 'desktop' || snapshot.mode === 'desktop_continuous';
    const latestFiling = snapshot.filings?.recent[0];
    const sweep = snapshot.prior_high;
    const attempt = sweep?.last_attempt;
    const locale = language === 'he' ? 1 : 0;
    const detector = sweep && (priorHighStatus[sweep.status]?.[locale] ?? t('Status unavailable', 'המצב אינו זמין'));
    const paused = connectionError ? t('Disconnected', 'החיבור נותק')
      : protection ? status('adaptive_protection')
      : snapshot.mode === 'stopped' ? status('stopped') : null;
    const quotes = !snapshot.fresh ? status('waiting_for_quotes') : null;
    const hold = paused ?? (!armed ? t('Observation only', 'תצפית בלבד') : quotes);
    return <main className={'workspace lean-workspace' + (room ? ' room-workspace' : '')}>
      <div className="section-heading">
        <div><h1>{room ? t('Trading room', 'חדר מסחר') : learning ? t('Bot brain', 'המוח של הבוט') : t('Market desk', 'מסוף מסחר')}</h1>
          <p>{connectionError ? t('Last update unavailable', 'לא ניתן לאמת את מצב הבוט')
            : closedReview ? status('adaptive_protection')
            : protection ? t('New entries blocked', 'כניסות חדשות חסומות')
            : snapshot.mode === 'desktop_continuous' ? t('Continuous trading armed', 'מסחר רציף דרוך')
            : learning ? (armed ? status('desktop_armed')
              : snapshot.mode === 'stopped' ? t('Bot stopped', 'הבוט עצור') : t('Bot observing', 'הבוט בתצפית'))
              : t('Current chart and AI decision', 'גרף שוק והחלטת הבוט')}
            {learning && !closedReview && <>{' · '}{status(snapshot.status)}</>}</p></div>
        <div className="workspace-actions">
          {!learning && snapshot.ninja_execution?.available && <div role="group" aria-label={t('Execution venue', 'פלטפורמת ביצוע')}>
            <button className={`btn ${snapshot.execution_venue === 'ninjatrader' ? 'secondary' : 'primary'}`}
              type="button" aria-pressed={snapshot.execution_venue !== 'ninjatrader'}
              disabled={busy || connectionError || armed || snapshot.ninja_execution.pending}
              onClick={() => void changeMode('stopped', 'tradingview')}>TradingView</button>
            <button className={`btn ${snapshot.execution_venue === 'ninjatrader' ? 'primary' : 'secondary'}`}
              type="button" aria-pressed={snapshot.execution_venue === 'ninjatrader'}
              disabled={busy || connectionError || armed || snapshot.ninja_execution.pending}
              onClick={() => void changeMode('stopped', 'ninjatrader')}>NinjaTrader</button>
          </div>}
          <button className={`btn desktop-alert-button ${alertState}`} type="button" aria-expanded={notificationHelp}
            onClick={() => void openNotifications()}>
            {alertState === 'active' ? <Bell size={15} aria-hidden="true" /> : <BellOff size={15} aria-hidden="true" />}
            {alertLabel}
          </button>
          {!learning && snapshot.desktop_enabled && !armed && <button className="btn secondary"
            disabled={busy || connectionError || !snapshot.ai_ready || (snapshot.execution_venue === 'ninjatrader' &&
              (!snapshot.ninja_execution?.connected || !snapshot.ninja_execution.account || snapshot.ninja_execution.pending))}
            onClick={() => void changeMode('desktop_continuous', undefined,
              snapshot.execution_venue === 'ninjatrader' ? snapshot.ninja_execution?.account ?? undefined : undefined,
              snapshot.execution_venue === 'ninjatrader' ? snapshot.ninja_execution?.quantity ?? 1 : undefined)}>
            {snapshot.execution_venue === 'ninjatrader' ? t('Arm continuous trading in NinjaTrader', 'דרוך מסחר רציף ב־NinjaTrader')
              : t('Arm continuous trading in TradingView', 'דרוך מסחר רציף ב־TradingView')}
          </button>}
          {snapshot.mode === 'stopped' ? !learning && <button className="btn primary" disabled={busy || connectionError || !snapshot.ai_ready}
            onClick={() => void changeMode('observe')}>
            <Radio size={16} />{t('Observe', 'צפייה')}</button>
            : <button className="btn secondary" disabled={busy} onClick={() => void changeMode('stopped')}>
            <Square size={15} />{learning ? t('Stop bot', 'עצור את הבוט') : t('Stop', 'עצור')}</button>}
        </div>
      </div>
      {!learning && !connectionError && snapshot.execution_venue === 'ninjatrader' && <p role="status">
        {snapshot.ninja_execution?.account ? <><bdi>{snapshot.ninja_execution.account}</bdi>{' · '}
          {snapshot.ninja_execution.connected ? t('Connected', 'מחובר')
            : t('Waiting for account connection', 'ממתין לחיבור החשבון')}</>
          : t('Waiting for the execution bridge on the dated NQ chart', 'ממתין לגשר הביצוע בגרף חוזה NQ')}
        {snapshot.ninja_execution?.quantity != null && <> · {t('NQ contracts', 'כמות חוזי NQ')}{' '}
          <bdi>{snapshot.ninja_execution.quantity}</bdi></>}
      </p>}
      {notificationHelp && (desktopAlerts ? <div className="notice">
        <span>{alertState === 'active'
          ? t('Alerts work with the tab closed while the bot is running.', 'ההתראות מגיעות גם כשהכרטיסייה סגורה, כל עוד הבוט פועל.')
          : alertState === 'blocked' ? t('Check notifications for Windows PowerShell in Windows Settings.',
            'בדוק שההתראות עבור Windows PowerShell מותרות בהגדרות Windows.') : alertLabel}</span>
        <button type="button" className="btn secondary" disabled={notificationBusy || connectionError}
          onClick={() => void configureAlerts(desktopAlerts.enabled ? 'disable' : 'enable')}>
          {desktopAlerts.enabled ? t('Turn off', 'כבה התראות') : t('Turn on', 'הפעל התראות')}
        </button>
        {desktopAlerts.enabled && <button type="button" className="btn secondary"
          disabled={notificationBusy || connectionError} onClick={() => void configureAlerts('test')}>
          {t('Send test alert', 'שלח התראת בדיקה')}
        </button>}
        {notificationMessage && <span role="status">{notificationMessage}</span>}
      </div> : <p className="notice" role="status">
        {permission === 'granted' ? t('Keep this tab open to receive alerts in the background.',
          'השאר את כרטיסיית המסוף פתוחה כדי לקבל התראות ברקע.')
          : permission === 'denied' ? t('Notifications are blocked. Open Site information next to the address and allow Notifications.',
            'ההתראות חסומות. פתח את פרטי האתר ליד שורת הכתובת ואפשר התראות.')
            : permission === 'unsupported' ? t('Open the console at 127.0.0.1:8765 in a regular Chrome or Edge window to enable desktop alerts.',
              'פתח את המסוף ב־127.0.0.1:8765 בחלון רגיל של Chrome או Edge להפעלת התראות במחשב.')
              : t('Allow notifications when prompted by the browser.', 'בחר ״אפשר״ בבקשת ההרשאה של הדפדפן.')}
      </p>)}
      {message && <div role="alert" className="notice error">{message}</div>}
      {connectionError && <div role="alert" className="notice error">{t('Connection to the local server lost', 'החיבור לשרת המקומי נותק')}</div>}
      {(!closedReview || !connectionError) && <ProtectionNotice warning={riskWarning} />}
      {room && <TradingRoom snapshot={snapshot} language={language} disconnected={connectionError}
        status={connectionError ? t('Disconnected', 'החיבור נותק') : status(snapshot.status)}
        warning={fault?.title ?? riskWarning?.title} journal={journal} frame={frame} setFrame={setFrame}
        openDesk={() => selectView(null)} openBrain={() => selectView('learning')} />}
      {!room && snapshot.adaptive && !connectionError && <EntryPolicy policy={snapshot.adaptive} armed={armed} language={language}
        risk={snapshot} lastSkip={snapshot.last_ticket_skip ?? snapshot.last_execution_skip}
        indicator={snapshot.roi_nq?.source === 'indicator'} />}
      {!room && !connectionError && snapshot.instrument === 'NQ' && <QuantStatus data={snapshot.quant_engine} language={language} />}
      {!room && !connectionError && snapshot.last_analysis?.quant_decision && <section className="panel entry-policy">
        <QuantInfluence decision={snapshot.last_analysis.quant_decision} language={language} />
      </section>}
      {learning && <Learning language={language} />}
      <div hidden={learning || room}>
      <section className="panel">
        <div className="panel-heading">
          <h2><CandlestickChart size={18} /><span dir="ltr">{snapshot.instrument} {snapshot.expiry}</span></h2>
          <span className="muted source"><span className={'status-dot ' + (snapshot.fresh ? 'is-green' : '')} />
            {snapshot.source ?? t('No feed', 'אין פיד')}</span>
        </div>
        <div className="chart-toolbar">
          <div className="segmented">
            {frames.map((value) => <button key={value} type="button" aria-pressed={frame === value}
              className={frame === value ? 'selected' : ''} onClick={() => setFrame(value)}>{value}</button>)}
          </div>
          <strong dir="ltr">{quote}</strong>
        </div>
        <Chart key={frame} candles={snapshot.charts[frame]} levels={{}} position={[]}
          showVwap={false} showLevels={false} />
        <div className="quote-strip" aria-live="polite">
          <span>{status(snapshot.status)}</span>
          <b>{snapshot.signal ?? (snapshot.desktop_result === 'desktop_clicked' ? snapshot.desktop_detail : '—')}</b>
        </div>
      </section>
      <ScanStatus snapshot={snapshot} language={language} />
      {snapshot.model_routing && !connectionError && <ModelRouting data={snapshot.model_routing} language={language}
        balanceVerified={snapshot.analysis_budget?.authorized} />}
      {snapshot.roi_nq?.source === 'indicator' && <RoiSignals data={snapshot.roi_nq} language={language}
        expiry={snapshot.expiry} receivedAt={snapshot.receivedAt} disconnected={connectionError} />}
      {snapshot.analysis_budget && <GrantVerification key={snapshot.analysis_budget.period_end}
        budget={snapshot.analysis_budget} language={language} lastModel={snapshot.last_analysis?.model}
        onVerified={(budget) => setSnapshot((current) => current?.analysis_budget?.period_end === budget.period_end
          ? { ...current, analysis_budget: budget } : current)} />}
      {snapshot.equities && <p className="lean-setup">
        {t('Nasdaq stocks', 'מניות Nasdaq')} · <bdi>{snapshot.equities.source}</bdi> · {snapshot.equities.unavailable
          ? t('Feed unavailable', 'הפיד אינו זמין')
          : <><bdi>{snapshot.equities.fresh_symbols}/{snapshot.equities.configured_symbols}</bdi> {t('fresh', 'מעודכנות')}
            {' · '}{snapshot.equities.sending_to_ai ? t('AI context enabled', 'משולבות בניתוח') : t('Local only', 'צפייה מקומית')}</>}
      </p>}
      {snapshot.last_equity_analysis && <p className="lean-setup">
        {t('Last analysis with stocks', 'ניתוח אחרון שכלל מניות')} ·{' '}
        <bdi>{snapshot.last_equity_analysis.tickers.join(', ')}</bdi> ·{' '}
        <bdi>{new Date(snapshot.last_equity_analysis.snapshot_at).toLocaleTimeString(language === 'he' ? 'he-IL' : 'en-US')}</bdi>{' · '}
        <bdi>{snapshot.last_equity_analysis.signal}</bdi>
      </p>}
      {snapshot.es_feed && <p className="lean-setup">
        <bdi>ES {snapshot.es_feed.expiry}</bdi> · {snapshot.es_feed.ready
          ? t('Live context for AI', 'נתונים חיים לניתוח')
          : snapshot.es_feed.fresh ? t('Building price history', 'צובר היסטוריית מחיר')
            : t('Waiting for fresh data', 'ממתין לנתונים עדכניים')}
        {snapshot.last_analysis?.es_decision?.effect && <> ·
          {' '}<bdi>{snapshot.last_analysis.es_decision.action}</bdi> ·
          {' '}<bdi>{snapshot.last_analysis.es_decision.effect}</bdi></>}
      </p>}
      {snapshot.roi_nq?.source !== 'indicator' && (snapshot.entry_strategy === 'absorption' || snapshot.entry_strategy === 'both') &&
        <p className="lean-setup">
          {snapshot.entry_strategy === 'both' ? t('Chart and NQ absorption', 'גרף וספיגת NQ')
            : t('NQ absorption only', 'ספיגת NQ בלבד')}
          {snapshot.last_absorption_review && <> · {t('Last absorption review', 'בדיקת ספיגה אחרונה')}{' '}
            <bdi>{new Date(snapshot.last_absorption_review.candidate.confirmed_at * 1000)
              .toLocaleTimeString(language === 'he' ? 'he-IL' : 'en-US', { timeZone: 'Asia/Jerusalem' })}</bdi>
            {' · '}<bdi>{snapshot.last_absorption_review.action ?? '—'}</bdi></>}
        </p>}
      <Formula26Status data={snapshot.formula26} language={language} paused={paused ?? quotes}
        expired={snapshot.last_analysis?.execution_block === 'formula26_expired'} />
      {sweep && <details className="lean-setup">
        <summary>
          {t('Prior high false breakout short', 'שורט בפריצת שווא של שיא אתמול')} · {hold ?? detector}
        </summary>
        <p>{t('Orders go to the selected TradingView account, including live accounts.',
          'הפקודות נשלחות לחשבון שנבחר ב־TradingView, גם אם הוא חשבון אמיתי.')}</p>
        {hold && hold !== detector && <p>{t('Last detector status', 'מצב הזיהוי האחרון')} · {detector}</p>}
        <p>{attempt ? <>{t('Last attempt', 'ניסיון אחרון')} · <bdi>{attempt.session}</bdi> ·{' '}
          {priorHighAttempt[attempt.result]?.[locale] ?? t('Result unavailable', 'התוצאה אינה זמינה')}</>
          : t('No entry attempt recorded', 'טרם תועד ניסיון כניסה')}</p>
      </details>}
      {snapshot.filings && <p className="lean-setup">
        <bdi>SEC EDGAR</bdi> · {snapshot.filings.ready ? t('Monitoring', 'מעקב פעיל') :
          <><bdi>{snapshot.filings.fresh_issuers}/{snapshot.filings.configured_issuers}</bdi> {t('issuers updated', 'חברות עודכנו')}</>}
        {latestFiling && <> · {t('Detected', 'זוהה')} <bdi>{latestFiling.symbol} {latestFiling.form}</bdi> ·{' '}
          <bdi>{new Date(latestFiling.first_observed_at).toLocaleTimeString(language === 'he' ? 'he-IL' : 'en-US')}</bdi></>}
      </p>}
      {snapshot.desktop_result && snapshot.desktop_result !== snapshot.status &&
        <p className="lean-setup">{status(snapshot.desktop_result)}</p>}
      {snapshot.desktop_detail && snapshot.desktop_result === 'desktop_blocked' &&
        <p className="lean-setup">{problemDetail(snapshot.desktop_detail, language)}</p>}
      {!snapshot.ai_ready && <p className="lean-setup">
        {t('OpenAI and data permission are configured in .env.', 'מגדירים OpenAI והרשאת נתונים בקובץ ‎.env.')}
      </p>}
      <p className="study-link"><a href={'/?view=entry-drift&lang=' + language} target="_blank" rel="noreferrer">
        {t('One-point entry drift · observation results', 'פער של נקודה בכניסה · תוצאות התצפית')}
      </a></p>
      {snapshot.entry_review_version != null && <EntryHistory language={language}
        page={room ? 1 : historyPage} setPage={setHistoryPage} journal={journal}
        revision={snapshot.entry_review_version} writeError={snapshot.entry_review_error ?? false} />}
      {!learning && <TimeMachineReport language={language} />}
      </div>
    </main>;
  }

  return <>
    <header className={'topbar lean-navigation' + (room ? ' room-topbar' : '')}>
      <div className="brand"><span className="brand-icon"><CandlestickChart size={21} /></span>
        <strong>AI HUMAN TRADER</strong></div>
      <nav aria-label={t('Workstation', 'סביבת עבודה')}>
        <button type="button" aria-current={!learning && !room ? 'page' : undefined} onClick={() => selectView(null)}>
          <CandlestickChart size={16} />{t('Market desk', 'מסוף מסחר')}</button>
        <button type="button" aria-current={room ? 'page' : undefined} onClick={() => selectView('room')}>
          <Gamepad2 size={17} />{t('Trading room', 'חדר מסחר')}</button>
        <button type="button" aria-current={learning ? 'page' : undefined} onClick={() => selectView('learning')}>
          <BrainCircuit size={16} />{t('Bot brain', 'המוח של הבוט')}</button>
      </nav>
      <div className="topbar-end">
        <button className="icon-btn language" onClick={() => setLanguage(language === 'he' ? 'en' : 'he')}
          aria-label={t('Switch to Hebrew', 'מעבר לאנגלית')}>{language === 'he' ? 'EN' : 'עב'}</button>
      </div>
    </header>
    {snapshot ? renderStatus() : <main className="workspace lean-workspace" role="status">
      {connectionError ? t('The local server is unavailable. Retrying…', 'השרת המקומי אינו זמין. מנסה להתחבר שוב…')
        : t('Connecting to the workstation…', 'מתחבר למסוף…')}
    </main>}
    <footer className="statusbar"><ChartAttribution /></footer>
    {fault && <FaultPopup key={(snapshot?.shift_recovery?.order_id ?? '') + fault.title + fault.detail} title={fault.title} detail={fault.detail}
      close={t('Close', 'סגור')} permission={snapshot?.desktop_alerts ? 'unsupported' : permission} delay={fault.delay} />}
  </>;
}
