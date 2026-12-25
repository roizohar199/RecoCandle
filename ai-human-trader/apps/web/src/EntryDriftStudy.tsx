import { useEffect, useState } from 'react';

interface Quote {
  bid: number | null;
  ask: number | null;
  quote_at: string | null;
  observed_at: string | null;
}

interface Entry {
  order_id: string;
  symbol: string;
  side: 'BUY' | 'SELL';
  input: Quote | null;
  decision: Quote | null;
  click: Quote | null;
  adverse_points: number | null;
  decision_to_click_points: number | null;
  would_skip: boolean | null;
  outcome: 'settled' | 'pending' | 'unknown' | 'ungradeable';
  net_usd: number | null;
}

interface Metrics {
  observed_entries: number;
  measurable_entries: number;
  ungradeable_entries: number;
  pending_exits: number;
  unknown_outcomes: number;
  closed_compared: number;
  would_skip_entries: number;
  avoided_losses: number;
  missed_winners: number;
  avoided_loss_usd: number;
  missed_profit_usd: number;
  baseline_net_usd: number;
  filtered_net_usd: number;
  delta_net_usd: number;
}

interface Group extends Metrics {
  after_decision_return: Metrics;
  recent_entries: Entry[];
}

interface Study {
  enabled: boolean;
  regular_mode: string;
  journal_error: boolean;
  unmatched_dispatches: number;
  threshold_points: number;
  fee_per_contract_usd: number;
  capture_started_at: string | null;
  chart: Group;
  roi: Group;
}

const usd = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD', signDisplay: 'exceptZero' });
const fee = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD' });
const points = new Intl.NumberFormat('en-US', { signDisplay: 'exceptZero', maximumFractionDigits: 2 });
const price = new Intl.NumberFormat('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const dateTime = new Intl.DateTimeFormat('en-GB', {
  timeZone: 'Asia/Jerusalem', year: 'numeric', month: '2-digit', day: '2-digit',
  hour: '2-digit', minute: '2-digit', second: '2-digit', fractionalSecondDigits: 3,
});

function timestamp(value: string | null) {
  const ms = value ? Date.parse(value) : NaN;
  return Number.isFinite(ms) ? dateTime.format(ms) : '—';
}

function QuoteCell({ quote, he }: { quote: Quote | null; he: boolean }) {
  if (!quote) return <td>—</td>;
  return <td>
    <bdi dir="ltr">{quote.bid == null ? '—' : price.format(quote.bid)} / {quote.ask == null ? '—' : price.format(quote.ask)}</bdi>
    <small>{he ? 'דגימה' : 'Sampled'} <bdi dir="ltr">{timestamp(quote.observed_at)}</bdi></small>
    <small>{he ? 'ציטוט' : 'Feed tick'} <bdi dir="ltr">{timestamp(quote.quote_at)}</bdi></small>
  </td>;
}

function Money({ value }: { value: number | null }) {
  return <bdi dir="ltr" className={value != null && value !== 0 ? (value > 0 ? 'positive' : 'negative') : undefined}>
    {value == null ? '—' : usd.format(value)}
  </bdi>;
}

export default function EntryDriftStudy() {
  const he = new URLSearchParams(location.search).get('lang') !== 'en';
  const t = (en: string, hebrew: string) => he ? hebrew : en;
  const [view, setView] = useState<{ data: Study; at: string } | null>(null);
  const [offline, setOffline] = useState(false);
  const [group, setGroup] = useState<'chart' | 'roi'>('chart');
  const study = view?.data;
  const data = study?.[group];
  const title = t('One-point entry drift', 'פער של נקודה בכניסה');

  useEffect(() => {
    document.documentElement.lang = he ? 'he' : 'en';
    document.documentElement.dir = he ? 'rtl' : 'ltr';
    document.title = title;
  }, [he, title]);

  useEffect(() => {
    const stop = new AbortController();
    let timer: number;
    async function refresh() {
      try {
        const response = await fetch('/api/lean/entry-drift-observation', {
          cache: 'no-store', signal: AbortSignal.any([stop.signal, AbortSignal.timeout(6000)]),
        });
        if (!response.ok) throw new Error('Study unavailable');
        const latest: Study = await response.json();
        if (!latest.chart || !latest.roi) throw new Error('Study unavailable');
        if (!stop.signal.aborted) {
          setView({ data: latest, at: new Date().toISOString() });
          setOffline(false);
        }
      } catch {
        if (!stop.signal.aborted) setOffline(true);
      } finally {
        if (!stop.signal.aborted) timer = window.setTimeout(refresh, 10000);
      }
    }
    void refresh();
    return () => { stop.abort(); window.clearTimeout(timer); };
  }, []);

  const hasResult = Boolean(data?.closed_compared);
  return <main className="workspace lean-workspace drift-study">
    <nav><a href="/">{t('Trading desk', 'מסוף המסחר')}</a>
      <a href="/short-retest.html">{t('Short setup studies', 'תצפיות על סטאפים בשורט')}</a>
      <a href={'/?view=entry-drift&lang=' + (he ? 'en' : 'he')} hrefLang={he ? 'en' : 'he'}>{he ? 'English' : 'עברית'}</a></nav>
    <header className="section-heading"><div><h1>{title}</h1>
      <p>{t('Observation only. Orders follow the current strategy.', 'תצפית בלבד. הפקודות נשלחות לפי כללי המסחר הקיימים.')}</p>
    </div></header>
    {offline && <p className="notice error" role="status">{view
      ? t('Updates interrupted. Showing the last successful reading.', 'העדכונים נפסקו. מוצגים הנתונים מהקריאה האחרונה שהצליחה.')
      : t('Observation data unavailable. Reconnecting…', 'נתוני התצפית אינם זמינים. מנסה להתחבר מחדש…')}</p>}
    {!study && !offline && <p role="status">{t('Loading observations…', 'טוען את נתוני התצפית…')}</p>}
    {study && data && <>
      {study.journal_error && <p className="notice error" role="status">{t(
        'The bot is retrying a journal write. Some clicks or fills may be missing from this report.',
        'הבוט מנסה שוב לשמור ביומן. ייתכן שחסרים בדוח לחיצות או מילויים.'
      )}</p>}
      <p className="drift-rule">{t(
        `The rule would skip a long if the Ask rose by more than ${study.threshold_points} NQ point, or a short if the Bid fell by more than ${study.threshold_points} point, from model input to the TradingView click. A move exactly at the threshold passes.`,
        `הכלל היה מדלג על לונג אם ה־Ask עלה ביותר מ־${study.threshold_points} נקודת NQ, או על שורט אם ה־Bid ירד ביותר מ־${study.threshold_points} נקודה, בין שליחת הנתונים למודל ללחיצה ב־TradingView. תנועה ששווה בדיוק לסף עוברת.`
      )}</p>
      <p className="drift-state">{!study.enabled
        ? t('Quote recording is unavailable on this terminal.', 'תיעוד הציטוטים אינו פעיל במסוף הזה.')
        : study.regular_mode === 'stopped'
          ? t('Recording is configured. The regular bot is stopped.', 'תיעוד הציטוטים מוגדר. הבוט הרגיל עצור.')
          : study.regular_mode === 'observe'
            ? t('Recording is configured. The regular bot is in observation mode.', 'תיעוד הציטוטים מוגדר. הבוט הרגיל במצב צפייה.')
            : study.regular_mode === 'desktop_continuous' || study.regular_mode === 'desktop'
              ? t('Recording is configured. The regular bot is armed.', 'תיעוד הציטוטים מוגדר. הבוט הרגיל דרוך.')
              : t('Quote recording is configured.', 'תיעוד הציטוטים מוגדר.')}</p>
      <p className="drift-time">{study.capture_started_at && <>{t('Observation start', 'תחילת התצפית')}{' '}
        <bdi>{timestamp(study.capture_started_at)}</bdi>{' · '}</>}{t('Last update', 'עדכון אחרון')}{' '}
        <bdi>{timestamp(view.at)}</bdi>{' · '}{t('Israel time', 'שעון ישראל')}</p>
      {study.unmatched_dispatches > 0 && <p className="drift-time">{t(
        'Clicks awaiting a matched fill across both strategies', 'לחיצות שעדיין לא שויכו למילוי בשתי האסטרטגיות יחד'
      )} {study.unmatched_dispatches}</p>}
      <div className="control-row drift-scopes" role="group" aria-label={t('Entry strategy', 'אסטרטגיית כניסה')}>
        <button type="button" className={'btn ' + (group === 'chart' ? 'primary' : 'secondary')}
          aria-pressed={group === 'chart'} onClick={() => setGroup('chart')}>{t('Chart strategy', 'אסטרטגיית הגרף')}</button>
        <button type="button" className={'btn ' + (group === 'roi' ? 'primary' : 'secondary')}
          aria-pressed={group === 'roi'} onClick={() => setGroup('roi')}>{t('RoiNQ absorption', 'ספיגת RoiNQ')}</button>
      </div>
      <section className="panel" aria-labelledby="drift-results">
        <div className="panel-heading"><h2 id="drift-results">{t('Results after fees', 'תוצאות אחרי עמלות')}</h2></div>
        <div className="drift-body">
          {!hasResult && <p>{data.observed_entries === 0
            ? t('Waiting for the first confirmed entry with a recording.', 'ממתין לכניסה מאומתת ראשונה עם תיעוד ציטוטים.')
            : t('The comparison needs a measurable entry with a verified exit and P&L.', 'ההשוואה ממתינה לכניסה עם ציטוטים תקינים ותוצאה כספית מאומתת.')}</p>}
          <dl className="drift-totals">
            <div><dt>{t('Losses avoided', 'הפסדים שהיו נחסכים')}</dt><dd>{hasResult ? data.avoided_losses : '—'}</dd>
              {hasResult && <small><bdi>{fee.format(data.avoided_loss_usd)}</bdi></small>}</div>
            <div><dt>{t('Winners missed', 'עסקאות מרוויחות שהיו מתפספסות')}</dt><dd>{hasResult ? data.missed_winners : '—'}</dd>
              {hasResult && <small><bdi>{fee.format(data.missed_profit_usd)}</bdi></small>}</div>
            <div><dt>{t('Net difference', 'הפרש נטו')}</dt><dd><Money value={hasResult ? data.delta_net_usd : null} /></dd></div>
            <div><dt>{t('Current bot, net', 'הבוט הנוכחי, נטו')}</dt><dd><Money value={hasResult ? data.baseline_net_usd : null} /></dd></div>
            <div><dt>{t('With filter, net', 'עם הסינון, נטו')}</dt><dd><Money value={hasResult ? data.filtered_net_usd : null} /></dd></div>
          </dl>
          <p>{t('The comparison uses', 'ההשוואה מבוססת על')} <b>{data.closed_compared}</b> {t('settled trades. Estimated round-trip commission per contract', 'עסקאות סגורות. העמלה המשוערת לחוזה לכניסה וליציאה יחד היא')} <bdi>{fee.format(study.fee_per_contract_usd)}</bdi>.</p>
          <p>{t('Both totals use the same verified fills. A skipped trade contributes $0 to the filtered result.', 'שני הסכומים מחושבים מאותו מדגם מילויים מאומתים. עסקה שהכלל היה מדלג עליה תורמת אפס לתוצאה עם הסינון.')}</p>
          <p>{t('Recorded entries', 'כניסות שתועדו')} {data.observed_entries} · {t('measurable', 'עם ציטוטים תקינים')} {data.measurable_entries} · {t('would skip', 'היו מסוננות')} {data.would_skip_entries} · {t('pending exit', 'ממתינות לסגירה')} {data.pending_exits} · {t('unknown outcome', 'תוצאה לא ידועה')} {data.unknown_outcomes} · {t('incomplete quote evidence', 'תיעוד ציטוטים לא תקין או חסר')} {data.ungradeable_entries}</p>
          <details><summary>{t('Measure from receipt of the decision to the click', 'השוואה מקבלת החלטת המודל ועד הלחיצה')}</summary>
            {data.after_decision_return.closed_compared > 0 ? <p>
              {t('Closed trades', 'עסקאות סגורות')} {data.after_decision_return.closed_compared} · {t('losses avoided', 'הפסדים שהיו נחסכים')} {data.after_decision_return.avoided_losses} · {t('winners missed', 'מרוויחות שהיו מתפספסות')} {data.after_decision_return.missed_winners} · {t('net difference', 'הפרש נטו')} <Money value={data.after_decision_return.delta_net_usd} />
            </p> : <p>{t('Awaiting a verified close with measurable decision and click quotes.', 'ממתין לסגירה מאומתת עם ציטוטים תקינים ברגע ההחלטה וברגע הלחיצה.')}</p>}
          </details>
        </div>
      </section>
      {data.recent_entries.length > 0 && <section className="panel" aria-labelledby="drift-quotes">
        <div className="panel-heading"><h2 id="drift-quotes">{t('NinjaTrader quotes at the latest entries', 'ציטוטי NinjaTrader בכניסות האחרונות')}</h2></div>
        <p className="drift-legend">{t('Bid / Ask comes from the latest trade tick received from NinjaTrader. A quote change between trades may be missing. “Sampled” is when the bot read the quote. “Feed tick” is the tick timestamp. Positive drift means the executable price worsened.', 'ה־Bid וה־Ask מגיעים מטיק העסקה האחרון שהתקבל מ־NinjaTrader. שינוי בציטוט בין עסקאות עשוי שלא להופיע. ״דגימה״ היא שעת הקריאה של הבוט, ו״ציטוט״ היא שעת הטיק. פער חיובי מציין שהמחיר הזמין לכניסה הורע.')}</p>
        <div className="table-scroll"><table><thead><tr>
          <th>{t('Entry / order', 'כניסה / פקודה')}</th><th>{t('Sent to model', 'שליחה למודל')}</th>
          <th>{t('Model decision', 'קבלת ההחלטה')}</th><th>{t('Just before click', 'מיד לפני הלחיצה')}</th>
          <th>{t('Input to click, pts', 'משליחה ללחיצה, נק׳')}</th><th>{t('Decision to click, pts', 'מהחלטה ללחיצה, נק׳')}</th>
          <th>{t('Filter', 'סינון')}</th><th>{t('Actual result, net', 'תוצאה בפועל, נטו')}</th>
        </tr></thead><tbody>{data.recent_entries.map((entry) => <tr key={entry.order_id}>
          <th scope="row">{entry.side === 'BUY' ? t('Long', 'לונג') : t('Short', 'שורט')} <bdi>{entry.symbol}</bdi><small><bdi>{entry.order_id}</bdi></small></th>
          <QuoteCell he={he} quote={entry.input} /><QuoteCell he={he} quote={entry.decision} /><QuoteCell he={he} quote={entry.click} />
          <td><bdi dir="ltr">{entry.adverse_points == null ? '—' : points.format(entry.adverse_points)}</bdi></td>
          <td><bdi dir="ltr">{entry.decision_to_click_points == null ? '—' : points.format(entry.decision_to_click_points)}</bdi></td>
          <td>{entry.would_skip == null ? t('Unmeasurable', 'לא מדיד') : entry.would_skip ? t('Would skip', 'הייתה מסוננת') : t('Passes', 'עוברת')}</td>
          <td>{entry.outcome === 'settled' ? <Money value={entry.net_usd} /> : entry.outcome === 'pending'
            ? t('Awaiting exit', 'ממתינה לסגירה') : entry.outcome === 'unknown' ? t('Unknown outcome', 'תוצאה לא ידועה') : t('Outside comparison', 'מחוץ להשוואה')}</td>
        </tr>)}</tbody></table></div>
      </section>}
    </>}
  </main>;
}
