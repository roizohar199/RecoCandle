import { memo, useEffect, useState } from 'react';
import { BookOpen, FlaskConical, GitBranch, History, Layers, ListChecks } from 'lucide-react';
import { usd } from './i18n';
import { DailyLearning } from './DailyLearning';
import { exclusionReason, LearningCoverage, type Coverage } from './LearningCoverage';
import { HistoricalLearning, type HistoricalStudy } from './HistoricalLearning';
import { israelDay } from './performanceRows';
import { adaptiveStatuses, learningText, Money, timestamp, type Language, type Side } from './learningText';
import './learning.css';

interface Rule {
  id: string;
  title: string;
  title_en?: string;
  status: 'gathering' | 'rejected' | 'passed' | 'active' | 'rolled_back';
  stage: 'screen' | 'waiting' | 'monitor' | 'confirm';
  window_days: number;
  window_sample: number;
  window_changed: number;
  sample: number;
  changed: number;
  avoided_losses: number;
  missed_winners: number;
  delta_usd: number;
  net_usd: number;
  drawdown_usd: number;
  reason: string;
  reason_en?: string;
}
interface Decision {
  decision_id: string;
  decided_at: string;
  setup: string | null;
  side: Side;
  model: string | null;
  stock_count: number;
  stock_directions?: Record<string, 'up' | 'down' | 'flat'>;
  adverse_points: number | null;
  status: 'pending' | 'closed' | 'invalid' | 'wait';
  invalid_reason?: string | null;
  eligible: boolean | null;
  block: string | null;
  net_usd: number | null;
  tight_net_usd: number | null;
  reason: string | null;
  elapsed_ms: number;
  linked_fill: boolean;
  exit_kind: string | null;
  follow: { status: 'closed' | 'invalid'; markout_ticks: number | null } | null;
}
interface Score { trades: number; wins: number; net_usd: number }
interface Report {
  enabled: boolean;
  healthy: boolean;
  error: string | null;
  generated_at: string;
  through_day: string;
  method: string;
  method_en?: string;
  historical?: HistoricalStudy | null;
  coverage?: Coverage | null;
  totals: {
    decisions: number; wait: number; signals: number; blocked: number; pending: number; invalid: number;
    closed: number; days: number; stocks: number; linked_fills: number;
  };
  history: {
    entries: number; closed: number; with_model: number; with_fill: number; with_fee_data: number;
    net_usd: number | null; gross_usd: number | null;
    groups: { setup: string; side: Side; trades: number; wins: number; gross_usd: number }[];
  };
  forward: { baseline_usd: number; adaptive_usd: number; difference_usd: number };
  recent: Decision[];
  groups: (Score & { setup: string; side: Side; model: string })[];
  rejected: Score;
  evaluation: {
    baseline: { trades: number; net_usd: number; drawdown_usd: number };
    days: number;
    active: string;
    version: number;
    rules: Rule[];
    events: { day: string; version: number; action: 'promote' | 'rollback'; rule: string; reason: string; reason_en?: string }[];
    requirements: string;
    requirements_en?: string;
    minimum_days: number;
    minimum_sample: number;
    minimum_changed: number;
  };
}

const blocks: Record<string, [string, string]> = {
  ...adaptiveStatuses,
  breakout_confirmation: ['Unconfirmed breakout', 'פריצה ללא אישור'],
  breakout_extension: ['Beyond the breakout distance', 'המחיר התרחק מהפריצה'],
  short_reversal_confirmation: ['Unconfirmed short reversal', 'היפוך לשורט ללא אישור'],
  same_side_stop: ['Repeated stops', 'סטופים חוזרים באותו כיוון'],
  absorption_rejected: ['Absorption declined', 'איתות הספיגה נדחה'],
  stale_quote: ['Stale quote', 'ציטוט ישן'], stale_decision: ['Expired decision', 'תוקף ההחלטה פג'],
  prior_high_priority: ['Prior high took priority', 'קדימות לפריצת שווא של שיא אתמול'],
  continuity_lost: ['Feed gap', 'נתק בפיד'],
};
const statuses = {
  gathering: ['Gathering data', 'איסוף נתונים'], passed: ['Passed screening', 'עבר סינון ראשוני'],
  active: ['Selected in tests', 'נבחר בבדיקות'], rolled_back: ['Rolled back', 'בוטל בסימולציה'],
  rejected: ['Declined', 'נדחה'],
};
const stages = {
  screen: ['Screening', 'סינון'], monitor: ['Monitoring', 'מעקב'], confirm: ['Validation', 'אימות'],
  waiting: ['Another rule is under review', 'בהמתנה לבדיקת כלל אחר'],
};
const results = {
  pending: ['Pending', 'ממתין לתוצאה'], closed: ['Closed', 'נסגר'], invalid: ['Incomplete', 'נתונים חסרים'],
  wait: ['No entry', 'ללא כניסה'],
};

function DecisionContext({ row, language }: { row: Decision; language: Language }) {
  const t = (en: string, he: string) => language === 'he' ? he : en;
  const stocks = Object.entries(row.stock_directions ?? {});
  const labels = { up: t('Up', 'עלו'), down: t('Down', 'ירדו'), flat: t('Flat', 'ללא שינוי') };
  const points = row.adverse_points;
  if (!stocks.length && points == null) return <>{row.stock_count}</>;
  return <details>
    <summary>{row.stock_count} · {t('Details', 'פירוט')}</summary>
    <p>{stocks.length ? <>{t('15s direction', 'כיוון ב־15 שנ׳')} · <bdi dir="ltr">{stocks.length}/{row.stock_count}</bdi></>
      : t('15s direction unavailable', 'אין נתוני כיוון ל־15 שנ׳')}</p>
    {(['up', 'down', 'flat'] as const).map((direction) => {
      const symbols = stocks.filter(([, change]) => change === direction).map(([name]) => name);
      return symbols.length ? <p key={direction}>{labels[direction]} · <bdi dir="ltr">{symbols.join(', ')}</bdi></p> : null;
    })}
    {points != null && <p>{t('From input to response', 'מהקלט עד התשובה')} · {points === 0
      ? t('No price change', 'ללא שינוי במחיר')
      : <><bdi>{Math.abs(points).toFixed(2)}</bdi> {points > 0
        ? t('points adverse', 'נקודות לרעת העסקה') : t('points favorable', 'נקודות לטובת העסקה')}</>}</p>}
  </details>;
}

export function LearningReport({ report, language }: { report: Report; language: Language }) {
  const { totals, evaluation, history, groups, rejected, recent, forward } = report;
  const { baseline, rules, events } = evaluation;
  const missingQuantity = history.closed - (history.with_fee_data ?? 0);
  const { lang, t, side, setup, model } = learningText(language);
  const ruleName = (id: string) => {
    if (id === 'baseline') return t('Fixed 30/30', 'סטופ ויעד של 30 טיקים');
    const rule = rules.find((item) => item.id === id);
    return rule ? t(rule.title_en ?? id, rule.title) : id;
  };
  return <>
    {(!report.healthy || report.error) && <p className="notice error" role="status">
      {t('Data collection is interrupted. The report may be incomplete.', 'איסוף הנתונים נקטע. ייתכן שחסרים נתונים בדוח.')}
      {report.error && <bdi>{report.error}</bdi>}</p>}
    {report.coverage && <section className="panel">
      <div className="panel-heading">
        <h2><BookOpen size={17} />{t('Journal and simulation today', 'יומן וסימולציה להיום')}</h2>
        <span className="muted">{t('New York date', 'תאריך בניו יורק')} <bdi>{report.coverage.day}</bdi></span>
      </div>
      <LearningCoverage data={report.coverage} language={language} />
    </section>}
    <HistoricalLearning study={report.historical?.version === 1 ? report.historical : undefined}
      language={language} today={israelDay(report.generated_at)}
      revision={[history.entries, history.closed, history.gross_usd, history.with_fee_data, history.net_usd].join('/')} />
    <DailyLearning language={language} ruleName={ruleName} />
    <section className="panel">
      <div className="panel-heading">
        <h2><GitBranch size={17} />{t('Simulation version', 'גרסת הסימולציה')} {evaluation.version} · {ruleName(evaluation.active)}</h2>
        <span className="muted">{t('Updated in Israel time', 'עודכן בשעון ישראל')} <bdi dir="ltr">{timestamp(report.generated_at)}</bdi></span>
      </div>
      <dl className="brain-metrics">
        <div><dt>{t('Decisions', 'החלטות')}</dt><dd>{totals.decisions}</dd><small>WAIT · {totals.wait}</small></div>
        <div><dt>{t('Signals', 'איתותים')}</dt><dd>{totals.signals}</dd><small>{t('Blocked', 'נחסמו')} · {totals.blocked}</small></div>
        <div><dt>{t('Closed simulations', 'סימולציות שנסגרו')}</dt><dd>{totals.closed}</dd>
          <small>{t('Pending', 'ממתינות')} · {totals.pending}</small></div>
        <div><dt>{t('With stock data', 'החלטות עם מניות')}</dt><dd>{totals.stocks}</dd>
          <small>{t('Linked fills', 'מילויים שקושרו')} · {totals.linked_fills}</small></div>
      </dl>
      {totals.invalid > 0 && <p className="brain-note">{t('Excluded due to missing data', 'נפסלו עקב נתונים חסרים')} · {totals.invalid}</p>}
      {groups.length > 0 && <div className="brain-summary">
        <strong>{t('Simulated net through today', 'נטו בסימולציה כולל היום')}</strong>
        <span>{t('Fixed 30/30', 'קבוע 30/30')} <Money amount={forward.baseline_usd} /></span>
        <span>{t('Rule at decision time', 'הכלל בזמן ההחלטה')} <Money amount={forward.adaptive_usd} /></span>
        <span>{t('Difference', 'הפרש')} <Money amount={forward.difference_usd} /></span>
      </div>}
    </section>

    <section className="panel">
      <div className="panel-heading">
        <h2><FlaskConical size={17} />{t('Rule comparisons', 'השוואת כללים בסימולציה')}</h2>
        <span className="muted">{t('Through', 'עד')} <bdi>{report.through_day}</bdi> · {t('New York time', 'שעון ניו יורק')}</span>
      </div>
      <div className="brain-summary">
        {baseline.trades ? <>
          <strong>{t('Fixed 30/30', 'בסיס קבוע של 30/30')}</strong>
          <span>{t('Days', 'ימים')} · {evaluation.days}</span><span>{t('Trades', 'עסקאות')} · {baseline.trades}</span>
          <span>{t('Net', 'נטו')} <Money amount={baseline.net_usd} /></span>
          <span>{t('Max drawdown', 'ירידה מרבית משיא')} <bdi dir="ltr">{usd(baseline.drawdown_usd)}</bdi></span>
        </> : <p>{t('The first comparison needs eligible signals with outcomes from a completed day.',
          'ההשוואה הראשונה תופיע כשיהיו איתותים שעברו את הסינון ויש להם תוצאות מיום שהסתיים.')}</p>}
      </div>
      {rules.map((rule) => <article key={rule.id} className="brain-rule">
        <div>
          <h3>{ruleName(rule.id)} <span className={'brain-state ' + rule.status}>{statuses[rule.status]?.[lang]}</span></h3>
          <p>{t(rule.reason_en ?? '', rule.reason)}</p>
          <small className="brain-progress">{stages[rule.stage]?.[lang]}{rule.stage !== 'waiting' && <>
            {' · '}{t('days', 'ימים')} <bdi dir="ltr">{rule.window_days}/{evaluation.minimum_days}</bdi>
            {' · '}{t('cases', 'מקרים')} <bdi dir="ltr">{rule.window_sample}/{evaluation.minimum_sample}</bdi>
            {' · '}{t('changes', 'שינויים')} <bdi dir="ltr">{rule.window_changed}/{evaluation.minimum_changed}</bdi>
          </>}</small>
        </div>
        <dl>
          <div><dt>{t('Changed / tested', 'שינויים מתוך בדיקות')}</dt><dd><bdi dir="ltr">{rule.changed} / {rule.sample}</bdi></dd></div>
          <div><dt>{t('Losses avoided', 'הפסדים שנחסכו')}</dt><dd>{rule.sample ? rule.avoided_losses : '—'}</dd></div>
          <div><dt>{t('Winners missed', 'רווחיות שהוחמצו')}</dt><dd>{rule.sample ? rule.missed_winners : '—'}</dd></div>
          <div><dt>{t('Net change', 'הפרש נטו')}</dt><dd><Money amount={rule.sample ? rule.delta_usd : null} /></dd></div>
        </dl>
      </article>)}
      <details className="brain-note">
        <summary>{t('How rules advance or roll back', 'מתי כלל עובר לשלב הבא ומתי חוזרים לגרסה קודמת')}</summary>
        <p>{t(evaluation.requirements_en ?? '', evaluation.requirements)}</p>
        <p>{t('Each stage has its own counters. Money and trade outcomes include all evaluated days.',
          'לכל שלב ספירה נפרדת. הסכומים ותוצאות העסקאות מצטברים מכל הימים שנבדקו.')}</p>
        <p>{t(report.method_en ?? '', report.method)}</p>
        {baseline.trades > 0 && <div className="table-scroll"><table>
          <thead><tr><th>{t('Rule', 'כלל')}</th><th>{t('Net', 'נטו')}</th><th>{t('Max drawdown', 'ירידה מרבית משיא')}</th></tr></thead>
          <tbody>{rules.map((r) => <tr key={r.id}><td>{ruleName(r.id)}</td>
            <td><Money amount={r.sample ? r.net_usd : null} /></td>
            <td><bdi dir="ltr">{r.sample ? usd(r.drawdown_usd) : '—'}</bdi></td>
          </tr>)}</tbody>
        </table></div>}
      </details>
    </section>

    <section className="panel">
      <div className="panel-heading"><h2><History size={17} />{t('Simulation changes', 'שינויים בסימולציה')}</h2></div>
      {!events.length && <p className="brain-note">{t('No version changes yet.', 'טרם הוחלפה גרסה.')}</p>}
      {events.toReversed().map((event) => <div key={event.version} className="brain-note">
        <strong><bdi>{event.day}</bdi> · {t('Version', 'גרסה')} {event.version} · {event.action === 'promote'
          ? t('Selected', 'נבחר הכלל') : t('Rolled back', 'בוטל הכלל')} {ruleName(event.rule)}</strong>
        <p>{t(event.reason_en ?? '', event.reason)}</p>
      </div>)}
    </section>

    <section className="panel">
      <div className="panel-heading"><h2><Layers size={17} />{t('Simulated results by setup', 'תוצאות הסימולציה לפי סטאפ')}</h2>
        <span className="muted">{t('Fixed 30/30 · through today', 'קבוע 30/30 · כולל היום')}</span></div>
      {!!groups.length && <div className="table-scroll"><table>
        <thead><tr><th>{t('Setup', 'סטאפ')}</th><th>{t('Side', 'כיוון')}</th><th>{t('Model', 'מודל')}</th>
          <th>{t('Winners / trades', 'רווחיות מתוך סך העסקאות')}</th><th>{t('Net', 'נטו')}</th></tr></thead>
        <tbody>{groups.map((group) => <tr key={[group.setup, group.side, group.model].join('/')}>
          <td>{setup(group.setup)}</td><td>{side(group.side)}</td><td><bdi>{model(group.model)}</bdi></td>
          <td><bdi dir="ltr">{group.wins} / {group.trades}</bdi></td><td><Money amount={group.net_usd} /></td>
        </tr>)}</tbody>
      </table></div>}
      <p className="brain-note">{groups.length ? t('Eligible signals only.', 'הטבלה כוללת רק איתותים שעברו את הסינון.')
        : t('Waiting for the first eligible result.', 'ממתינים לתוצאה הראשונה של איתות שעבר את הסינון.')}
        {' '}{t('If blocked signals had been taken', 'אילו נכנסנו באיתותים שנחסמו')} ·{' '}
        {t('Winners / trades', 'רווחיות מתוך סך העסקאות')} <bdi dir="ltr">{rejected.wins} / {rejected.trades}</bdi>
        {' · '}{t('Net', 'נטו')} <Money amount={rejected.trades ? rejected.net_usd : null} />
      </p>
    </section>

    <section className="panel">
      <div className="panel-heading"><h2><ListChecks size={17} />{t('Recent decisions', 'החלטות אחרונות')}</h2>
        <span className="muted">{t('Simulation · Israel time', 'סימולציה · שעון ישראל')}</span></div>
      {!recent.length ? <p className="brain-note">{t('New decisions will appear here, including WAIT.',
        'החלטות חדשות יופיעו כאן, כולל החלטות להמתין.')}</p> : <div className="table-scroll"><table>
        <thead><tr><th>{t('Time', 'מועד')}</th><th>{t('Model', 'מודל')}</th><th>{t('Setup', 'סטאפ')}</th>
          <th>{t('Stocks', 'מניות')}</th><th>{t('Status', 'מצב')}</th>
          <th>{t('Fixed net', 'נטו קבוע')}</th><th>{t('Tight net', 'נטו דינמי קצר')}</th>
          <th>{t('After 30s', 'אחרי 30 שנ׳')}</th></tr></thead>
        <tbody>{recent.map((row) => <tr key={row.decision_id}>
          <td><bdi dir="ltr">{timestamp(row.decided_at)}</bdi></td><td><bdi>{model(row.model)}</bdi>
            {Number.isFinite(row.elapsed_ms) && <small><bdi dir="ltr">{(row.elapsed_ms / 1000).toFixed(2)} s</bdi></small>}</td>
          <td>{side(row.side)} {row.setup && row.setup !== 'wait' && setup(row.setup)}
            {row.reason && <details><summary>{t('Reason', 'סיבה')}</summary><p dir="auto">{row.reason}</p></details>}</td>
          <td><DecisionContext row={row} language={language} /></td><td>{results[row.status]?.[lang]}
            {row.status === 'invalid' && row.invalid_reason && <small>{exclusionReason(row.invalid_reason, language)}</small>}
            {row.eligible === false && row.side !== 'WAIT' && <small>{t('Blocked', 'נחסם')}{row.block && <> · {blocks[row.block]?.[lang] ?? row.block}</>}</small>}
            {row.linked_fill && <small>{t('Linked to journal', 'קושר ליומן')}</small>}
          </td>
          <td><Money amount={row.net_usd} />{row.exit_kind && <small>{row.exit_kind === 'time_exit'
            ? t('Time exit', 'סגירה בזמן') : row.exit_kind}</small>}</td><td><Money amount={row.tight_net_usd} /></td>
          <td><bdi dir="ltr">{row.follow?.status === 'closed' && row.follow.markout_ticks != null
            ? (row.follow.markout_ticks > 0 ? '+' : '') + row.follow.markout_ticks : '—'}</bdi></td>
        </tr>)}</tbody>
      </table><p className="brain-note">{t('The last column shows ticks 30 seconds after the fixed exit. Positive values favor the original direction.',
        'העמודה האחרונה מציגה את השינוי בטיקים 30 שניות אחרי היציאה הקבועה. ערך חיובי מציין תנועה בכיוון העסקה.')}</p></div>}
    </section>

    <section className="panel brain-history">
      <div className="panel-heading"><h2><BookOpen size={17} />{t('Original entry journal', 'יומן הכניסות המקורי')}</h2>
        <span>{t('Separate from simulation', 'בנפרד מהסימולציה')}</span></div>
      <dl className="brain-metrics">
        <div><dt>{t('Recorded entries', 'כניסות שנרשמו')}</dt><dd>{history.entries}</dd>
          <small>{t('Known model', 'מודל ידוע')} · {history.with_model}</small></div>
        <div><dt>{t('Closed', 'נסגרו')}</dt><dd>{history.closed}</dd>
          <small>{t('Known fill price', 'מחיר מילוי ידוע')} · {history.with_fill}</small></div>
        <div><dt>{t('Before fees', 'לפני עמלות')}</dt><dd><Money amount={history.closed ? history.gross_usd : null} /></dd></div>
        <div><dt>{t('Estimated net', 'נטו משוער')}</dt><dd>{history.net_usd == null && missingQuantity > 0
          ? t('Unavailable', 'לא זמין') : <Money amount={history.net_usd} />}</dd>
          <small>{t('Known quantity', 'כמות ידועה')} · <bdi dir="ltr">{history.with_fee_data ?? 0}/{history.closed}</bdi></small></div>
      </dl>
      <p className="brain-note">{missingQuantity > 0
        ? t(`Cannot estimate total fees because ${missingQuantity} closed entries lack a contract quantity.`,
          `חסרה כמות החוזים ב־${missingQuantity} עסקאות סגורות ולכן אי אפשר לאמוד את סך העמלות.`)
        : t('Estimated net deducts $3.10 per contract.', 'האומדן מנכה 3.10 דולר לחוזה.')}
        {' '}{t('This view shows the original records. The historical study includes separate checks against execution records.',
          'כאן מוצגות רשומות היומן המקוריות. המחקר ההיסטורי כולל גם הצלבה עם נתוני ביצוע.')}</p>
      {history.groups?.length > 0 && <details className="brain-note">
        <summary>{t('Journal by setup and side', 'יומן לפי סטאפ וכיוון')}</summary>
        <div className="table-scroll"><table>
          <thead><tr><th>{t('Setup', 'סטאפ')}</th><th>{t('Side', 'כיוון')}</th>
            <th>{t('Winners / trades', 'רווחיות מתוך סך העסקאות')}</th><th>{t('Before fees', 'לפני עמלות')}</th></tr></thead>
          <tbody>{history.groups.map((group) => <tr key={[group.setup, group.side].join('/')}>
            <td>{setup(group.setup)}</td><td>{side(group.side)}</td>
            <td><bdi dir="ltr">{group.wins} / {group.trades}</bdi></td><td><Money amount={group.gross_usd} /></td>
          </tr>)}</tbody>
        </table></div>
      </details>}
    </section>
  </>;
}

export const Learning = memo(function Learning({ language }: { language: Language }) {
  const t = (en: string, he: string) => language === 'he' ? he : en;
  const [report, setReport] = useState<Report | null>(null);
  const [offline, setOffline] = useState(false);
  useEffect(() => {
    const stop = new AbortController();
    let timer: number;
    async function refresh() {
      try {
        const response = await fetch('/api/lean/learning', {
          cache: 'no-store', signal: AbortSignal.any([stop.signal, AbortSignal.timeout(8000)]),
        });
        if (!response.ok) throw new Error('Report unavailable');
        const data: Report = await response.json();
        if (typeof data.enabled !== 'boolean' || (data.enabled && (!data.totals || !data.history || !data.rejected || !data.forward ||
          !data.evaluation?.baseline || !Array.isArray(data.evaluation.rules) || !Array.isArray(data.evaluation.events) ||
          !Array.isArray(data.recent) || !Array.isArray(data.groups)))) throw new Error('Invalid report');
        if (!stop.signal.aborted) { setReport(data); setOffline(false); }
      } catch {
        if (!stop.signal.aborted) setOffline(true);
      } finally {
        if (!stop.signal.aborted) timer = window.setTimeout(refresh, 30000);
      }
    }
    void refresh();
    return () => { stop.abort(); window.clearTimeout(timer); };
  }, []);

  return <div className="brain">
    <div className="analysis-state">
      <span className="analysis-icon"><FlaskConical size={20} /></span>
      <div><strong>{t('How learning affects entries', 'איך הלמידה משפיעה על הכניסות')}</strong>
        <span>{t('When trading is armed, validated filters and model choices can block entries in the selected TradingView account, including a live account.',
          'כשהמסחר דרוך, מסננים ובחירות מודל שעברו אימות יכולים לחסום כניסה בחשבון שנבחר ב־TradingView, גם בחשבון אמיתי.')}</span>
        <span>{t('New setups can trigger orders after passing both historical and independent forward tests. Dynamic stops and targets require separate validation.',
          'סטאפים חדשים יכולים להוביל לפקודה אחרי שעברו בקטסט ובדיקה עצמאית על נתונים חדשים. סטופ ויעד דינמיים דורשים אימות נפרד.')}</span>
        <span>{t('Local simulations send no orders. Each signal is tested separately and simulated trades may overlap.',
          'הסימולציות המקומיות אינן שולחות פקודות. כל איתות נבדק בנפרד וייתכנו עסקאות מדומות חופפות.')}</span></div>
    </div>
    {offline && <p className="notice error" role="status">{report
      ? t('Update failed. Showing the last available report.', 'העדכון נכשל. מוצג הדוח האחרון שהתקבל.')
      : t('Learning report unavailable. Retrying automatically.', 'דוח הלמידה אינו זמין. המערכת תנסה שוב אוטומטית.')}</p>}
    {!report && !offline && <p role="status">{t('Loading report…', 'טוען דוח למידה…')}</p>}
    {report && (report.enabled ? <LearningReport report={report} language={language} />
      : <p role="status">{t('Local learning is disabled.', 'הלמידה המקומית כבויה.')}</p>)}
  </div>;
});
