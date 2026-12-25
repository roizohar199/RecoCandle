import { useEffect, useState } from 'react';
import { learningText, type Language } from './learningText';
import { EntryRisk, type RiskEvidence } from './EntryRisk';
import { Formula26Badge, type Formula26Evidence } from './Formula26';
import { FillQualityEntry, FillQualitySummary, type FillQualityDetail } from './FillQuality';
import { QuantInfluence, type QuantDecision } from './QuantStatus';

export interface Entry {
  id: string;
  decided_at: string;
  order_id: string;
  symbol: string;
  side: 'BUY' | 'SELL';
  decision_model?: string | null;
  execution_venue?: string | null;
  execution_account?: string | null;
  quantity?: number | null;
  credit_remaining_usd?: number | null;
  setup: string | null;
  reason: string | null;
  closed: boolean;
  exit_kind: string | null;
  gross_pnl_usd: number | null;
  entry_fill_price?: number | null;
  stop_price?: number | null;
  target_price?: number | null;
  exit_fill_price?: number | null;
  exit_stop_trigger?: number | null;
  stop_slippage_usd?: number | null;
  execution_observation?: (RiskEvidence & {
    es_decision?: { action: string; effect: string | null };
    quant_decision?: QuantDecision;
    execution_venue?: string | null;
    execution_account?: string | null;
    native_protection?: { verified?: boolean; stop_order_id?: string | null; target_order_id?: string | null;
      legs?: { fill: { price: number }; stop?: number | null; target?: number | null; exit?: { price: number } | null }[] };
    manual_exit?: {
      order_type?: string;
      verified_flat_reads?: number;
      before_activation?: boolean;
      cancelled_stop_id?: string;
      cancelled_target_id?: string;
      ticket_return?: { close_requested: boolean };
    };
  }) | null;
  exit_order_id?: string | null;
  breakout_confirmation?: { level: number; bar_closed_at: number };
  absorption_confirmation?: { level: number; confirmed_at: number; absorption_delta: number };
  formula26_confirmation?: Formula26Evidence | null;
  fill_quality?: FillQualityDetail | null;
}

type ExecutionSource = Pick<Entry, 'execution_venue' | 'execution_account' | 'execution_observation'>;
type Attempt = Pick<Entry, 'symbol' | 'side' | 'decided_at' | 'setup'> & ExecutionSource & {
  dispatch_id: string;
  bridge_outcome?: { stage: string; reason: string | null; at: string };
};
interface EntryPage { entries: Entry[]; has_more: boolean; unconfirmed_dispatches?: Attempt[] }

const bridgeOutcomes: Record<string, [string, string]> = {
  queued: ['Waiting for the NinjaTrader bridge', 'ממתין לגשר NinjaTrader'],
  handed_off: ['Sent to the bridge, awaiting acknowledgement', 'נמסר לגשר, טרם התקבל אישור מ־NinjaTrader'],
  ack_missing: ['No acknowledgement received from NinjaTrader', 'לא התקבל אישור קבלה מ־NinjaTrader'],
  submitted: ['NinjaTrader submitted the order; fill unconfirmed', 'NinjaTrader שלח את הפקודה, המילוי טרם אומת'],
  no_bridge_poll: ['The bridge did not collect the order in time', 'הגשר לא אסף את הפקודה בזמן'],
  handoff_expired: ['The order expired before handoff', 'תוקף הפקודה פג לפני המסירה לגשר'],
  command_expired: ['The command expired before submission', 'תוקף הפקודה פג לפני השליחה ב־NinjaTrader'],
  invalid_deadline: ['The command deadline was invalid', 'זמן התוקף של הפקודה לא היה תקין'],
  breakout_extension: ['Price moved more than 4 points from the breakout', 'המחיר התרחק יותר מארבע נקודות מהפריצה'],
  breakout_confirmation: ['Breakout confirmation no longer valid', 'אישור הפריצה כבר לא היה בתוקף'],
  stale_quote: ['The market quote was stale at handoff', 'הציטוט לא היה טרי במועד המסירה לגשר'],
  stale_decision: ['The decision expired at handoff', 'תוקף ההחלטה פג במועד המסירה לגשר'],
  bridge_not_ready: ['NinjaTrader bridge was not ready', 'גשר NinjaTrader לא היה מוכן'],
  bridge_inactive: ['NinjaTrader bridge was inactive', 'גשר NinjaTrader לא היה פעיל'],
  account_busy: ['The account already had an order or position', 'לחשבון כבר הייתה פקודה או פוזיציה'],
  account_not_flat: ['NinjaTrader found an open order or position', 'NinjaTrader זיהה פקודה או פוזיציה פתוחה'],
  prior_trade_active: ['The previous trade was still being reconciled', 'העסקה הקודמת עדיין הייתה בבדיקה'],
  binding_changed: ['The account, quantity or connection changed', 'החשבון, הכמות או החיבור השתנו'],
  selection_changed: ['NinjaTrader received a different account, quantity or connection', 'NinjaTrader קיבל חשבון, כמות או חיבור שונים'],
  execution_disabled: ['Order execution was disabled before handoff', 'הביצוע הופסק לפני המסירה לגשר'],
  entry_rejected: ['NinjaTrader rejected the entry order', 'NinjaTrader דחה את פקודת הכניסה'],
  entry_cancelled: ['NinjaTrader cancelled the entry order', 'NinjaTrader ביטל את פקודת הכניסה'],
  submit_exception: ['NinjaTrader encountered a submission error', 'התרחשה שגיאה בעת השליחה ב־NinjaTrader'],
};

function venueLabel(row: ExecutionSource) {
  const venue = row.execution_venue ?? row.execution_observation?.execution_venue;
  if (venue === 'ninjatrader' || venue === 'ninjatrader_sim101') return 'NinjaTrader';
  return venue === 'tradingview' ? 'TradingView' : null;
}

export function UnconfirmedDispatches({ attempts, language }: { attempts?: Attempt[]; language: Language }) {
  const { t, lang, setup } = learningText(language);
  if (!attempts?.length) return null;
  const time = new Intl.DateTimeFormat(language === 'he' ? 'he-IL' : 'en-US', {
    dateStyle: 'short', timeStyle: 'medium', timeZone: 'Asia/Jerusalem',
  });
  return <details className="lean-setup">
    <summary>{t('Recent attempts without a confirmed fill', 'ניסיונות שליחה אחרונים ללא מילוי מאומת')} ({attempts.length})</summary>
    <p>{t('Check the order history in the execution platform. Results include confirmed fills.',
      'אפשר לבדוק את היסטוריית הפקודות בפלטפורמת הביצוע. התוצאות כוללות מילויים מאומתים.')}</p>
    {attempts.map(a => <p key={a.dispatch_id}>
      <bdi>{time.format(new Date(a.decided_at))}</bdi> · <bdi>{a.symbol}</bdi> · {a.side === 'BUY'
        ? t('Long', 'לונג') : t('Short', 'שורט')} · {setup(a.setup)}
      {venueLabel(a) && <> · <bdi>{venueLabel(a)}</bdi></>}
      {a.execution_account && <> · <bdi>{a.execution_account}</bdi></>}
      {a.bridge_outcome && <> · {bridgeOutcomes[a.bridge_outcome.reason ?? a.bridge_outcome.stage]?.[lang]
        ?? t('Bridge status', 'מצב הגשר') + ' ' + (a.bridge_outcome.reason ?? a.bridge_outcome.stage)}</>}
    </p>)}
  </details>;
}

// One request per journal revision, shared between the desk and the visual room.
export function useJournal(page: number, revision: number | null | undefined) {
  const [reply, setReply] = useState<{ page: number; revision: number; data: EntryPage | null } | null>(null);
  useEffect(() => {
    if (revision == null) return;
    const stop = new AbortController();
    fetch(`/api/lean/entries?page=${page}`, { signal: stop.signal, cache: 'no-store' })
      .then((response) => {
        if (!response.ok) throw new Error('History unavailable');
        return response.json() as Promise<EntryPage>;
      })
      .then((data) => { if (!stop.signal.aborted) setReply({ page, revision, data }); })
      .catch(() => { if (!stop.signal.aborted) setReply({ page, revision, data: null }); });
    return () => stop.abort();
  }, [page, revision]);
  const current = reply?.page === page && reply.revision === revision ? reply : null;
  return { data: current?.data ?? null, readError: current?.data === null };
}

export function EntryHistory({ language, revision, writeError, page, setPage, journal }: {
  language: Language;
  revision: number;
  writeError: boolean;
  page: number;
  setPage: (page: number) => void;
  journal: ReturnType<typeof useJournal>;
}) {
  const { data, readError } = journal;
  const { t } = learningText(language);

  return <section className="panel lean-entry-history" aria-labelledby="entry-history-title">
    <div className="panel-heading"><h2 id="entry-history-title">{t('Entry history', 'היסטוריית כניסות')}</h2></div>
    <FillQualitySummary language={language} revision={revision} />
    <UnconfirmedDispatches attempts={data?.unconfirmed_dispatches} language={language} />
    {(readError || writeError) && <p className="notice error" role="alert">
      {writeError ? t('The latest entry could not be saved.', 'לא ניתן היה לשמור את הכניסה האחרונה.')
        : t('Entry history could not be loaded.', 'לא ניתן היה לטעון את היסטוריית הכניסות.')}
    </p>}
    {data ? (data.entries.length ? <EntryHistoryTable entries={data.entries} language={language} />
      : <p className="lean-setup">{t('Confirmed entries will appear here.', 'כניסות שאומתו יופיעו כאן.')}</p>)
      : !readError && <p className="lean-setup">{t('Loading entries…', 'טוען כניסות…')}</p>}
    {(page > 1 || data?.has_more) && <div className="workspace-actions lean-entry-pages">
      <button className="btn secondary" type="button" disabled={page === 1} onClick={() => setPage(page - 1)}>
        {t('Newer', 'חדשות יותר')}</button>
      <bdi>{page}</bdi>
      <button className="btn secondary" type="button" disabled={!data?.has_more} onClick={() => setPage(page + 1)}>
        {t('Older', 'ישנות יותר')}</button>
    </div>}
  </section>;
}

export function EntryHistoryTable({ entries, language }: { entries: Entry[]; language: Language }) {
  const { t, model, setup } = learningText(language);
  const formatTime = new Intl.DateTimeFormat(language === 'he' ? 'he-IL' : 'en-US', {
    dateStyle: 'short', timeStyle: 'short', timeZone: 'Asia/Jerusalem',
  });
  const formatUsd = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD', signDisplay: 'exceptZero' });
  const formatCredit = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD' });

  function exitLabel(entry: Entry) {
    if (!entry.closed && (entry.execution_observation?.risk_fill?.issue === 'bracket_link' ||
      entry.execution_observation?.native_protection?.verified === false))
      return t('Filled, exits unverified', 'הכניסה בוצעה, היציאות טרם אומתו');
    if (!entry.closed) return t('Awaiting exit', 'ממתין ליציאה');
    switch (entry.exit_kind?.toLowerCase()) {
      case 'manual': {
        const label = t('Manual close', 'סגירה ידנית');
        const proof = entry.execution_observation?.manual_exit;
        if (proof?.verified_flat_reads !== 2 || proof.order_type !== 'Market' || !entry.exit_order_id)
          return label;
        return <details className="manual-exit-proof">
          <summary>{label}</summary>
          <div>{t('Closing Market order', 'פקודת שוק לסגירה')} <bdi>{entry.exit_order_id}</bdi>
            {entry.exit_fill_price != null && <bdi> @ {entry.exit_fill_price.toFixed(2)}</bdi>}</div>
          {proof.cancelled_stop_id && proof.cancelled_target_id && <div>
            {t('Cancelled', 'בוטלו')} <bdi>SL {proof.cancelled_stop_id} · TP {proof.cancelled_target_id}</bdi>
          </div>}
          <div>{t('Two checks confirmed no position or active orders.', 'בשתי בדיקות לא נמצאו פוזיציה או פקודות פעילות.')}</div>
          {proof.before_activation && <div>{t('Closed before both exits were verified active.',
            'העסקה נסגרה לפני ששתי היציאות אומתו כפעילות.')}</div>}
          {proof.ticket_return && <div>{proof.ticket_return.close_requested
            ? t('Ticket closed after a bot request.', 'החלונית נסגרה לאחר בקשת הבוט.')
            : t('Ticket gone without a bot request.', 'החלונית נסגרה ללא בקשת הבוט.')}</div>}
        </details>;
      }
      case 'take profit':
        return <bdi title={t('Closed by the take-profit order', 'נסגר בפקודת יעד')}>TP</bdi>;
      case 'mixed':
        return t('Multiple exit types', 'סגירות מסוגים שונים');
      case 'stop loss':
        return <bdi title={typeof entry.stop_slippage_usd === 'number'
          ? t(
            `Stop ${entry.exit_stop_trigger}, fill ${entry.exit_fill_price}. Execution slippage: ${formatCredit.format(Math.abs(entry.stop_slippage_usd))}${entry.stop_slippage_usd > 0 ? ' adverse' : entry.stop_slippage_usd < 0 ? ' favorable' : ''}`,
            `סטופ ${entry.exit_stop_trigger}, מילוי ${entry.exit_fill_price}. החלקה בביצוע ${formatCredit.format(Math.abs(entry.stop_slippage_usd))}${entry.stop_slippage_usd > 0 ? ' לרעת העסקה' : entry.stop_slippage_usd < 0 ? ' לטובת העסקה' : ''}`,
          )
          : t('Closed by the stop-loss order', 'נסגר בפקודת סטופ')}>SL</bdi>;
      default:
        return t('Unverified', 'לא אומת');
    }
  }

  return <div className="table-scroll">
    <table>
      <thead><tr>
        <th>{t('Decision time', 'שעת החלטה')}</th><th>{t('Trade', 'עסקה')}</th>
        <th>{t('Model or rule', 'מודל או כלל')}</th>
        <th title={t('Bot API quota remaining after the decision', 'יתרת מכסת ה־API של הבוט אחרי ההחלטה')}>
          {t('Credit after decision', 'יתרת קרדיט אחרי החלטה')}
        </th>
        <th>{t('Setup', 'סטאפ')}</th>
        <th>{t('Exit type', 'אופן הסגירה')}</th>
        <th>{t('Why the bot entered', 'למה הבוט נכנס')}</th>
        <th>{t('Result before fees', 'תוצאה לפני עמלות')}</th><th>{t('Order ID', 'מזהה פקודה')}</th>
      </tr></thead>
      <tbody>{entries.map((entry) => <tr key={entry.id}>
        <td><bdi>{formatTime.format(new Date(entry.decided_at))}</bdi></td>
        <td>{entry.side === 'BUY' ? t('Long', 'לונג') : t('Short', 'שורט')} <bdi>{entry.symbol.split(':').at(-1)}</bdi>
          {venueLabel(entry) && <div><bdi>{venueLabel(entry)}</bdi>
            {(entry.execution_account ?? entry.execution_observation?.execution_account) &&
              <> · <bdi>{entry.execution_account ?? entry.execution_observation?.execution_account}</bdi></>}</div>}
        </td>
        <td><bdi>{model(entry.decision_model ?? null)}</bdi></td>
        <td>{typeof entry.credit_remaining_usd === 'number'
          ? <bdi>{formatCredit.format(entry.credit_remaining_usd)}</bdi> : '—'}</td>
        <td title={entry.absorption_confirmation ? t(
          `Confirmed at ${formatTime.format(new Date(entry.absorption_confirmation.confirmed_at * 1000))}, level ${entry.absorption_confirmation.level}, delta ${entry.absorption_confirmation.absorption_delta}`,
          `אישור ב־${formatTime.format(new Date(entry.absorption_confirmation.confirmed_at * 1000))}, רמה ${entry.absorption_confirmation.level}, דלתא ${entry.absorption_confirmation.absorption_delta}`,
        ) : entry.breakout_confirmation && t(
          `15-second candle closed at ${formatTime.format(new Date(entry.breakout_confirmation.bar_closed_at * 1000))}, level ${entry.breakout_confirmation.level}`,
          `נר 15 שניות נסגר ב־${formatTime.format(new Date(entry.breakout_confirmation.bar_closed_at * 1000))}, רמת פריצה ${entry.breakout_confirmation.level}`,
        )}>
          {entry.absorption_confirmation ? t('NQ absorption · 1m confirmed', 'ספיגת NQ · אישור דקה')
            : entry.setup === 'prior_high_short' ? t('Prior high false breakout short', 'שורט בפריצת שווא של שיא אתמול')
              : setup(entry.setup ?? (entry.decision_model === 'validated_setup' ? 'validated_setup' : null))}
          {entry.breakout_confirmation && t(' · 15s confirmed', ' · אישור 15 שנ׳')}
          {entry.formula26_confirmation && <> <Formula26Badge data={entry.formula26_confirmation} language={language} /></>}
        </td>
        <td>{exitLabel(entry)}
          <EntryRisk evidence={entry.execution_observation} language={language} />
          {entry.fill_quality && <FillQualityEntry quality={entry.fill_quality} language={language} />}
        </td>
        <td className="lean-entry-reason" dir="auto">{entry.reason ?? '—'}
          <QuantInfluence decision={entry.execution_observation?.quant_decision} language={language} />
          {entry.execution_observation?.es_decision?.effect &&
            <div><bdi>ES · {entry.execution_observation.es_decision.action}</bdi> ·{' '}
              <bdi>{entry.execution_observation.es_decision.effect}</bdi></div>}
        </td>
        <td>{entry.gross_pnl_usd === null ? (entry.closed ? t('See Trade history', 'ראה Trade history')
          : t('Entry confirmed', 'כניסה אומתה')) : <bdi>{formatUsd.format(entry.gross_pnl_usd)}</bdi>}</td>
        <td><bdi>{entry.order_id}</bdi>
          {entry.entry_fill_price != null && <details>
            <summary>{t('Execution details', 'פרטי ביצוע')}</summary>
            <div>{t('Entry fill', 'מילוי כניסה')} <bdi>{entry.entry_fill_price.toFixed(2)}</bdi>
              {entry.quantity != null && <> · {t('Contracts', 'חוזים')} <bdi>{entry.quantity}</bdi></>}</div>
            {entry.stop_price != null && <div>SL <bdi>{entry.stop_price.toFixed(2)}</bdi></div>}
            {entry.target_price != null && <div>TP <bdi>{entry.target_price.toFixed(2)}</bdi></div>}
            {entry.exit_fill_price != null && <div>{t('Exit fill', 'מילוי יציאה')} <bdi>{entry.exit_fill_price.toFixed(2)}</bdi>
              {entry.exit_order_id && <> · <bdi>{entry.exit_order_id}</bdi></>}</div>}
            {(entry.execution_observation?.native_protection?.legs?.length ?? 0) > 1 &&
              <ul>{entry.execution_observation?.native_protection?.legs?.map((leg, index) => <li key={index}>
                <bdi>{leg.fill.price.toFixed(2)}</bdi>{leg.stop != null && <> · SL <bdi>{leg.stop.toFixed(2)}</bdi></>}
                {leg.target != null && <> · TP <bdi>{leg.target.toFixed(2)}</bdi></>}
                {leg.exit != null && <> · {t('Exit', 'יציאה')} <bdi>{leg.exit.price.toFixed(2)}</bdi></>}
              </li>)}</ul>}
          </details>}
        </td>
      </tr>)}</tbody>
    </table>
  </div>;
}
