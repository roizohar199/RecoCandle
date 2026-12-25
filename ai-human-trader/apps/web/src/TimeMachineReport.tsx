import { useEffect, useState } from 'react';
import { learningText, Money, type Language } from './learningText';

interface Result {
  setup: string;
  side: 'BUY' | 'SELL';
  cohort: string;
  observed: number;
  matched: number;
  SL_saved: number;
  TP_missed: number;
  now_net_usd: number;
  confirm_net_usd: number;
  actual_paired_trades: number;
  paired_actual_net_usd: number | null;
  paired_now_net_usd: number | null;
  paired_confirm_net_usd: number | null;
}

interface View {
  days: string[];
  report: { session_day: string; contract: string; unattributed_wait: number; rows: Result[] } | null;
  daily: {
    day: string | null;
    priority: { setup: string; side: 'BUY' | 'SELL'; trades: number; net_usd: number; replay_net_usd: number } | null;
    changes: { text: string; text_en: string }[];
    policy: { status: string; rule: string; models: Record<string, string>; ideas: unknown[] };
  };
}

function setupName(value: string, label: (value: string | null) => string) {
  return value === 'roi_nq' ? 'ROI NQ v11' : value === 'formula26' ? '2.6' : label(value);
}

interface AbsorptionRow {
  version: 'A' | 'B' | 'C';
  candidates: number;
  opened: number;
  closed: number;
  unknown: number;
  TP: number;
  SL: number;
  TIMEOUT: number;
  tp_ratio: number | null;
  net_usd: number;
  mean_usd: number | null;
  max_drawdown_usd: number;
}

interface RetestComparison {
  opened: number;
  missing_exit: number;
  missing_flow: number;
  baseline: Pick<AbsorptionRow, 'closed' | 'TP' | 'SL' | 'TIMEOUT' | 'net_usd'>;
  confirmed: RetestComparison['baseline'];
  sl_saved: number;
  tp_missed: number;
  delta_usd: number;
}

interface AbsorptionView {
  threshold: number;
  days: { day: string; symbol: string; rows: AbsorptionRow[]; retest_30s?: RetestComparison | null }[];
  retest_30s?: RetestComparison;
  missing: { day: string; available?: number; expected?: number }[];
  total: AbsorptionRow[];
  test: AbsorptionRow[];
}

function RetestReport({ data, language }: { data: RetestComparison; language: Language }) {
  const { t } = learningText(language);
  const matched = data.baseline.closed;
  return <>
    <h4>{t('Retest · last 30 seconds', 'ריטסט · 30 השניות האחרונות')}</h4>
    <p>{t('Matched baseline trades', 'עסקאות בסיס שניתנות להשוואה')} <bdi>{matched}/{data.opened}</bdi>
      {' · '}{t('Missing exit', 'יציאה חסרה')} {data.missing_exit}
      {' · '}{t('Missing flow', 'נתוני ספיגה חסרים')} {data.missing_flow}</p>
    {matched > 0 && <>
      <p>{t('SL saved', 'סטופים שנחסכו')} {data.sl_saved} · {t('TP missed', 'יעדים שהתפספסו')} {data.tp_missed}
        {' · '}{t('Net difference', 'הפרש נטו')} <Money amount={data.delta_usd} /></p>
      <div className="table-scroll"><table>
        <thead><tr><th>{t('Entry', 'כניסה')}</th><th>{t('Trades', 'עסקאות')}</th>
          <th>TP</th><th>SL</th><th>{t('Timeout', 'יציאה בזמן')}</th><th>{t('Net', 'נטו')}</th></tr></thead>
        <tbody>{([data.baseline, data.confirmed]).map((row, index) => <tr key={index}>
          <td>{index === 0 ? t('Regular 30/30', 'רגילה 30/30') : t('Second half confirmed', 'אישור בחצי השני')}</td>
          <td>{row.closed}</td><td>{row.TP}</td><td>{row.SL}</td><td>{row.TIMEOUT}</td>
          <td><Money amount={row.net_usd} /></td>
        </tr>)}</tbody>
      </table></div>
    </>}
  </>;
}

export function AbsorptionReport({ language, data }: { language: Language; data: AbsorptionView }) {
  const { t } = learningText(language);
  const [period, setPeriod] = useState('total');
  const day = data.days.find(item => item.day === period);
  const rows = period === 'test' ? data.test : period === 'total' ? data.total : day?.rows ?? [];
  const retest = period === 'total' ? data.retest_30s : day?.retest_30s;
  const names = { A: t('A · Baseline', 'A · בסיס'), B: 'B · Wilson', C: t('C · Logistic', 'C · רגרסיה') };
  return <section className="lean-setup" aria-label="Absorption + Retest">
    <div className="panel-heading">
      <h3>ROI NQ · {t('Absorption + Retest', 'ספיגה וריטסט')}</h3>
      <select aria-label={t('Absorption period', 'תקופת השוואת הספיגה')} value={period}
        onChange={event => setPeriod(event.target.value)}>
        <option value="total">{t('New sessions', 'סשנים חדשים')} ({data.days.length})</option>
        <option value="test">{t('Original test', 'המבחן המקורי')} · 07–23.12.2026</option>
        {[...data.days].reverse().map(item => <option key={item.day} value={item.day}>
          {item.day} · {item.symbol}
        </option>)}
      </select>
    </div>
    <p>{t('Local simulation · 1 NQ · 30/30 · Frozen entry threshold', 'סימולציה מקומית · חוזה NQ אחד · 30/30 · סף כניסה קפוא')}
      {' '}<Money amount={data.threshold} /> · {t('New York time', 'שעון ניו יורק')}</p>
    {!data.days.length && period === 'total' ? <p>{t('Waiting for a complete session.', 'ממתין לסשן מלא.')}</p> :
      <div className="table-scroll"><table>
        <thead><tr>
          <th>{t('Version', 'גרסה')}</th><th>{t('Opened / candidates', 'כניסות / מועמדים')}</th>
          <th>{t('Closed', 'נסגרו')}</th><th>{t('Missing exits', 'יציאה חסרה')}</th>
          <th>TP</th><th>SL</th><th>{t('Timeout', 'יציאה בזמן')}</th><th>TP / (TP + SL)</th>
          <th>{t('Net', 'נטו')}</th><th>{t('Per trade', 'לעסקה')}</th>
          <th>{t('Max drawdown', 'ירידה מרבית')}</th>
        </tr></thead>
        <tbody>{rows.map(row => <tr key={row.version}>
          <td>{names[row.version]}</td><td><bdi>{row.opened}/{row.candidates}</bdi></td>
          <td>{row.closed}</td><td>{row.unknown}</td><td>{row.TP}</td><td>{row.SL}</td><td>{row.TIMEOUT}</td>
          <td>{row.tp_ratio == null ? '—' : (row.tp_ratio * 100).toFixed(1) + '%'}</td>
          <td><Money amount={row.closed ? row.net_usd : null} /></td><td><Money amount={row.mean_usd} /></td>
          <td><Money amount={row.closed ? row.max_drawdown_usd : null} /></td>
        </tr>)}</tbody>
      </table></div>}
    {retest && <RetestReport data={retest} language={language} />}
    {rows.some(row => row.unknown > 0) && <p>{t('Net and drawdown use known exits only.',
      'הנטו והירידה המרבית מחושבים רק על עסקאות עם יציאה ידועה.')}</p>}
    {data.missing.length > 0 && <details>
      <summary>{t('Waiting for tick data', 'ממתין להשלמת טיקים')} ({data.missing.length})</summary>
      {data.missing.map(item => <div key={item.day}><bdi>{item.day}
        {item.expected ? ' · ' + item.available + '/' + item.expected : ''}</bdi></div>)}
    </details>}
  </section>;
}

interface FourWayDay {
  day: string;
  matched: number;
  original: number;
  missing: number;
  rows: {
    version: 'fixed' | 'dynamic' | 'confirmation' | 'early';
    opened: number;
    no_entry: number;
    TP: number;
    SL: number;
    Early_Stop: number;
    net_usd: number;
    delta_usd: number;
  }[];
  weak: {
    pairs: number;
    sl_saved: number;
    tp_missed: number;
    new_sl: number;
    new_tp: number;
    skipped: number;
    base_usd: number;
    confirmed_usd: number;
    delta_usd: number;
  };
}

interface FourWayView {
  start: string;
  days: FourWayDay[];
  total: FourWayDay;
  missing: { day: string; reason: string }[];
}

export function FourWayReport({ language, data }: { language: Language; data: FourWayView }) {
  const { t } = learningText(language);
  const [period, setPeriod] = useState('all');
  const selected = data.days.find(item => item.day === period) ?? data.total;
  const weak = selected.weak;
  const titles = {
    fixed: '30/30', dynamic: t('Dynamic exits', 'יציאות דינמיות'),
    confirmation: t('Tick confirmation', 'אישור בטיקים'), early: 'Early Stop',
  };
  return <section className="lean-setup" aria-label={t('NQ comparison', 'השוואת NQ')}>
    <div className="panel-heading">
      <h3>NQ · {t('Entry and exit comparison', 'השוואת כניסות ויציאות')}</h3>
      <select aria-label={t('Comparison period', 'תקופת ההשוואה')} value={selected.day}
        onChange={event => setPeriod(event.target.value)}>
        <option value="all">{t('All new sessions', 'כל הסשנים החדשים')} ({data.days.length})</option>
        {[...data.days].reverse().map(item => <option key={item.day} value={item.day}>{item.day}</option>)}
      </select>
    </div>
    <p>{t('Frozen rules · 1 NQ · 30/30 baseline · New York sessions from', 'כללים קפואים · חוזה NQ אחד · בסיס 30/30 · סשנים לפי ניו יורק מ־')}
      {' '}<bdi>{data.start}</bdi></p>
    {weak.pairs > 0 ? <>
      <p>{t('Weak entries · comparable signals', 'כניסות חלשות · איתותים מדידים')} <bdi>{weak.pairs}</bdi>
        {' · '}{t('SL saved', 'סטופים שנחסכו')} <bdi>{weak.sl_saved}</bdi>
        {' · '}{t('TP missed', 'יעדים שהתפספסו')} <bdi>{weak.tp_missed}</bdi>
        {' · '}{t('Skipped', 'דילוגים')} <bdi>{weak.skipped}</bdi></p>
      <p>{t('Net after costs · Immediate', 'נטו אחרי עלויות · כניסה מיידית')} <Money amount={weak.base_usd} />
        {' · '}{t('Confirmed', 'עם אישור')} <Money amount={weak.confirmed_usd} />
        {' · '}{t('Difference', 'הפרש')} <Money amount={weak.delta_usd} /></p>
    </> : <p>{t('Waiting for measurable weak entries.', 'ממתין לכניסות חלשות עם נתונים מספיקים להשוואה.')}</p>}
    {selected.original > 0 && <p>{t('Comparable in all four versions', 'מדידים בכל ארבע הגרסאות')}
      {' '}<bdi>{selected.matched}/{selected.original}</bdi>
      {' · '}{t('Missing data', 'חסר מידע')} <bdi>{selected.missing}</bdi></p>}
    {selected.matched > 0 && <div className="table-scroll"><table>
      <thead><tr>
        <th>{t('Version', 'גרסה')}</th><th>{t('Entries', 'כניסות')}</th>
        <th>{t('Skipped', 'דילוגים')}</th><th>TP</th><th>SL</th><th>Early Stop</th>
        <th>{t('Net after costs', 'נטו אחרי עלויות')}</th><th>{t('Difference vs 30/30', 'הפרש מול 30/30')}</th>
      </tr></thead>
      <tbody>{selected.rows.map(row => <tr key={row.version}>
        <td>{titles[row.version]}</td><td>{row.opened}</td><td>{row.no_entry}</td>
        <td>{row.TP}</td><td>{row.SL}</td><td>{row.Early_Stop}</td>
        <td><Money amount={row.net_usd} /></td><td><Money amount={row.version === 'fixed' ? null : row.delta_usd} /></td>
      </tr>)}</tbody>
    </table></div>}
    {data.missing.length > 0 && <details>
      <summary>{t('Sessions awaiting data', 'סשנים שממתינים לנתונים')} ({data.missing.length})</summary>
      {data.missing.map(item => <p key={item.day}><bdi>{item.day}</bdi> · {item.reason === 'no_signals'
        ? t('No saved structural tickets', 'אין תוכניות יציאה מבניות שמורות')
        : t('Incomplete ticks', 'כיסוי טיקים חלקי')}</p>)}
    </details>}
  </section>;
}

export function TimeMachineReport({ language }: { language: Language }) {
  const { t, setup, side } = learningText(language);
  const [day, setDay] = useState('');
  const [cohort, setCohort] = useState('approved');
  const [view, setView] = useState<View | null>(null);
  const [absorption, setAbsorption] = useState<AbsorptionView | null>(null);
  const [comparison, setComparison] = useState<FourWayView | null>(null);
  const [error, setError] = useState(false);
  useEffect(() => {
    const stop = new AbortController();
    function refresh() {
      fetch('/time-machine-four-way.json', { signal: stop.signal, cache: 'no-store' })
        .then(response => response.ok ? response.json() as Promise<FourWayView> : null)
        .then(data => { if (!stop.signal.aborted) setComparison(data); })
        .catch(() => { if (!stop.signal.aborted) setComparison(null); });
      fetch('/time-machine-absorption.json', { signal: stop.signal, cache: 'no-store' })
        .then(response => response.ok ? response.json() as Promise<AbsorptionView> : null)
        .then(data => { if (!stop.signal.aborted) setAbsorption(data); })
        .catch(() => { if (!stop.signal.aborted) setAbsorption(null); });
      fetch('/api/lean/time-machine' + (day ? '?day=' + encodeURIComponent(day) : ''),
        { signal: stop.signal, cache: 'no-store' })
        .then(response => {
          if (!response.ok) throw new Error('Time Machine unavailable');
          return response.json() as Promise<View>;
        })
        .then(data => { if (!stop.signal.aborted) { setView(data); setError(false); } })
        .catch(() => { if (!stop.signal.aborted) setError(true); });
    }
    refresh();
    const timer = window.setInterval(refresh, 60_000);
    return () => { window.clearInterval(timer); stop.abort(); };
  }, [day]);

  const daily = view?.daily;
  const rows = view?.report?.rows.filter(row => row.cohort === cohort) ?? [];
  return <section className="panel lean-entry-history" aria-labelledby="time-machine-title">
    <div className="panel-heading"><h2 id="time-machine-title">Time Machine</h2>
      {view?.days.length ? <select aria-label={t('Trading session in New York', 'סשן מסחר לפי ניו יורק')}
        value={day} onChange={event => setDay(event.target.value)}>
        <option value="">{t('Latest session', 'הסשן האחרון')}</option>
        {view.days.map(value => <option key={value} value={value}>{value}</option>)}
      </select> : null}
    </div>
    {error && <p className="lean-setup" role="status">{t('The report is currently unavailable.', 'הדוח אינו זמין כרגע.')}</p>}
    {view && !view.report && !error && <p className="lean-setup">
      {t('The first report will appear after a session with enough NinjaTrader data.',
        'הדוח הראשון יופיע אחרי סשן עם מספיק נתונים מ־NinjaTrader.')}
    </p>}
    {view?.report && <>
      <div className="lean-setup"><bdi>{view.report.session_day} · {view.report.contract}</bdi>
        {' · '}<select aria-label={t('Decision type', 'סוג החלטה')} value={cohort}
          onChange={event => setCohort(event.target.value)}>
          <option value="approved">{t('Approved entries', 'כניסות שאושרו')}</option>
          <option value="blocked">{t('Blocked entries', 'כניסות שנחסמו')}</option>
          <option value="wait">{t('WAIT with a recorded direction', 'WAIT עם כיוון מתועד')}</option>
        </select>
      </div>
      {rows.length ? <div className="table-scroll"><table>
        <thead><tr>
          <th>{t('Setup', 'סטאפ')}</th><th>{t('Side', 'כיוון')}</th><th>{t('Compared', 'השוואות')}</th>
          <th>{t('Stops saved', 'סטופים שנחסכו')}</th><th>{t('Targets missed', 'יעדים שהתפספסו')}</th>
          <th>{t('Immediate net', 'נטו מיידי')}</th><th>{t('Confirmed net', 'נטו עם אישור')}</th>
          <th>{t('Matched trades', 'עסקאות תואמות')}</th><th>{t('Actual net', 'נטו בפועל')}</th>
          <th>{t('Replay net, same trades: immediate / confirmed', 'נטו Replay תואם: מיידי / אישור')}</th>
        </tr></thead>
        <tbody>{rows.map(row => <tr key={row.setup + ':' + row.side}>
          <td>{setupName(row.setup, setup)}</td><td>{side(row.side)}</td>
          <td><bdi>{row.matched}/{row.observed}</bdi></td>
          <td>{row.matched ? row.SL_saved : '—'}</td><td>{row.matched ? row.TP_missed : '—'}</td>
          <td><Money amount={row.matched ? row.now_net_usd : null} /></td>
          <td><Money amount={row.matched ? row.confirm_net_usd : null} /></td>
          <td>{row.actual_paired_trades}</td><td><Money amount={row.paired_actual_net_usd} /></td>
          <td><Money amount={row.paired_now_net_usd} />{' / '}<Money amount={row.paired_confirm_net_usd} /></td>
        </tr>)}</tbody>
      </table></div> : <p className="lean-setup">{t('No signals in this group.', 'אין איתותים בקבוצה הזו.')}</p>}
      {view.report.unattributed_wait > 0 && <p className="lean-setup"><bdi>{view.report.unattributed_wait}</bdi>
        {' '}{t('WAIT decisions lack a recorded direction.', 'החלטות WAIT ללא כיוון מתועד.')}</p>}
    </>}
    {comparison && <FourWayReport data={comparison} language={language} />}
    {absorption && <AbsorptionReport data={absorption} language={language} />}
    {daily?.day && <details className="lean-setup">
      <summary>{t('Daily improvement', 'שיפור יומי')} · <bdi>{daily.day}</bdi></summary>
      {daily.priority && <p>{t('Priority for the next improvement', 'סטאפ בעדיפות לשיפור')} ·{' '}
        {setupName(daily.priority.setup, setup)} · {side(daily.priority.side)} · <bdi>{daily.priority.trades}</bdi>
        {' · '}{t('Net per contract summed over trades', 'סכום תוצאות לחוזה אחד')} <Money amount={daily.priority.net_usd} />
        {' · Replay '}<Money amount={daily.priority.replay_net_usd} />
      </p>}
      <p>{daily.policy.status === 'active' &&
        (daily.policy.rule !== 'baseline' || Object.keys(daily.policy.models).length > 0 || daily.policy.ideas.length > 0)
        ? t('Validated updates are active in the entry policy.', 'עדכונים שעברו אימות פעילים במדיניות הכניסה.')
            : t('The current data has not validated a policy change.', 'הנתונים הקיימים עדיין לא אימתו שינוי לכללי הכניסה.')}</p>
      {!!daily.changes.length && <ul>{daily.changes.map((change, index) =>
        <li key={index}>{language === 'he' ? change.text : change.text_en}</li>)}</ul>}
    </details>}
  </section>;
}
