import { useEffect, useState } from 'react';
import { CalendarDays } from 'lucide-react';
import { usd } from './i18n';
import { LearningCoverage, type Coverage } from './LearningCoverage';
import { learningText, Money, timestamp, type Language, type Side } from './learningText';

interface Trial {
  trades: number;
  wins: number;
  days: number;
  net_usd: number;
  drawdown_usd: number;
  missing?: number;
  positive_days?: number;
  excluding_best_usd?: number;
  tp?: number;
  sl?: number;
}
interface Idea {
  id: string;
  title: string;
  title_en?: string;
  rationale: string;
  rationale_en?: string;
  description: string;
  description_en: string;
  side: Side;
  source: string;
  created_day: string;
  status: 'collecting' | 'testing' | 'passed' | 'rejected' | 'paused';
  backtest: Trial;
  paper: Trial;
  native?: Trial;
}
interface Route {
  setup: string;
  model: string | null;
  candidate?: string | null;
  pairs: number;
  disagreements?: number;
  days: number;
  mini_net_usd: number;
  astra_net_usd: number;
  reason: string;
  reason_en: string;
  status: 'gathering' | 'validating' | 'active' | 'rolled_back';
}
interface Daily {
  day: string;
  coverage?: Coverage | null;
  generated_at: string;
  provisional: boolean;
  decisions: number;
  closed: number;
  blocked: number;
  invalid: number;
  source: 'journal' | 'simulation' | 'none';
  research_days: number;
  weaknesses: {
    setup: string; side: Side; model: string; trades: number; losses: number;
    net_usd: number; reason: string; reason_en: string;
  }[];
  ideas: Idea[];
  promoted_ids?: string[];
  brackets?: {
    status: Route['status']; pairs: number; days: number; changed: number; missing: number;
    dynamic_net_usd: number; base_net_usd: number; delta_usd: number;
    window: { sample: number; days: number; changed: number; missing: number };
  };
  router: Route[];
  routed: Trial & { skipped: number; unavailable: number };
  changes: { text: string; text_en: string }[];
  cost: { attempts: number; reserved_usd: number; max_usd: number; reason: string | null };
  rules: { active: string; version: number };
  methodology: string;
  methodology_en: string;
}
interface Archive { days: string[]; report: Daily | null }
interface Options { language: Language; ruleName: (id: string) => string }

const progress = {
  collecting: ['Collecting data', 'איסוף נתונים'], testing: ['In testing', 'בבדיקה'],
  passed: ['Passed forward test', 'עבר בדיקת פייפר'], rejected: ['Rejected', 'נדחה'], paused: ['Paused', 'מושהה'],
  gathering: ['Collecting pairs', 'איסוף השוואות'], validating: ['Validating', 'באימות'],
  active: ['Validated', 'עבר אימות'], rolled_back: ['Rolled back', 'חזרה לברירת המחדל'],
};
const costMessages: Record<string, [string, string]> = {
  no_sample: ['Insufficient examples to ask a model.', 'אין די דוגמאות לפנייה למודל.'],
  unavailable: ['Model access unavailable.', 'אין גישה למודלים.'],
  budget: ['Insufficient budget for another request.', 'אין מספיק תקציב לבקשה נוספת.'],
  limited: ['The experiment limit was reached.', 'הניסוי הגיע למכסה שלו.'],
  provider_error: ['The model request failed.', 'הפנייה למודל נכשלה.'],
};
const dollars = new Intl.NumberFormat('en-US', {
  style: 'currency', currency: 'USD', minimumFractionDigits: 2, maximumFractionDigits: 4,
});

function TrialResult({ trial, language }: { trial: Trial; language: Language }) {
  const { t } = learningText(language);
  return <>
    {trial.trades ? <>
      <strong><Money amount={trial.net_usd} /></strong>
      <small>{t('Winners', 'רווחיות')} <bdi dir="ltr">{trial.wins}/{trial.trades}</bdi> · {t('Days', 'ימים')} {trial.days}</small>
      {trial.positive_days != null && <small>{t('Profitable days', 'ימים רווחיים')} · {trial.positive_days}</small>}
      {trial.excluding_best_usd != null && <small>{t('Without best day', 'ללא היום הטוב ביותר')} <Money amount={trial.excluding_best_usd} /></small>}
      {trial.tp != null && trial.sl != null && <small><bdi dir="ltr">TP {trial.tp} · SL {trial.sl}</bdi>
        {trial.tp + trial.sl < trial.trades && <> · {t('Timed exits', 'יציאות בזמן')} {trial.trades - trial.tp - trial.sl}</>}
      </small>}
      <small>{t('Max drawdown', 'ירידה מרבית משיא')} <bdi dir="ltr">{usd(trial.drawdown_usd)}</bdi></small>
    </> : <small>{t('No completed matches', 'אין עסקאות תואמות שנסגרו')}</small>}
    {!!trial.missing && <small>{t('Missing data', 'נתונים חסרים')} · {trial.missing}</small>}
  </>;
}

function ProposalTests({ report, language }: { report: Daily; language: Language }) {
  const { lang, t, model, side } = learningText(language);
  const { ideas, research_days } = report;
  return <details className="daily-section">
    <summary>{t('Proposed setups', 'סטאפים מוצעים')} · {ideas.length}
      <span>{t('Validated for trading', 'אושרו למסחר')} · {report.promoted_ids?.length ?? 0}</span>
    </summary>
    <p>{t('Available historical days', 'ימי היסטוריה זמינים')} · {research_days}.{' '}
      {t('After the historical test, two local measurements track new signals. The WAIT column tests 30/30 until an exit when the primary model waited.',
        'אחרי הבקטסט הבוט מודד איתותים חדשים בשתי דרכים מקומיות. עמודת WAIT בודקת 30/30 עד סטופ או יעד רק כשהמודל הראשי המתין.')}</p>
    {ideas.length ? <div className="table-scroll"><table>
      <thead><tr><th>{t('Setup and source', 'סטאפ ומקור')}</th>
        <th>{t('Backtest net', 'נטו בבקטסט')}</th><th>{t('Forward net · 180s', 'נטו עד 180 שניות')}</th>
        <th>{t('WAIT net · TP/SL', 'נטו ב־WAIT עד TP/SL')}</th>
        <th>{t('Forward status · 180s', 'מצב בדיקת 180 שניות')}</th></tr></thead>
      <tbody>{ideas.map(idea => <tr key={idea.id}>
        <td className="daily-text">
          <strong><bdi>{t(idea.title_en ?? idea.title, idea.title)}</bdi></strong>
          {report.promoted_ids?.includes(idea.id) && <span className="brain-state active">
            {t('Validated for trading', 'עבר אימות למסחר')}</span>}
          <small>{!idea.title?.includes(side(idea.side)) && <>{side(idea.side)} · </>}
            <bdi>{model(idea.source)}</bdi> · <bdi>{idea.created_day}</bdi></small>
          <details><summary>{t('Conditions and rationale', 'תנאי הכניסה והסיבה')}</summary>
            <p>{t(idea.description_en, idea.description)}</p>
            <p><bdi>{t(idea.rationale_en ?? idea.rationale, idea.rationale)}</bdi></p>
          </details>
        </td>
        <td><TrialResult trial={idea.backtest} language={language} /></td>
        <td><TrialResult trial={idea.paper} language={language} /></td>
        <td>{idea.native ? <TrialResult trial={idea.native} language={language} /> : '—'}</td>
        <td><span className={'brain-state ' + idea.status}>{progress[idea.status]?.[lang]}</span></td>
      </tr>)}</tbody>
    </table></div> : <p>{t('No proposals in this report.', 'אין הצעות בדוח הזה.')}</p>}
    <p>{t('Each test must independently reach 15 closed trades across at least 5 days, with 3 profitable days, positive net after costs even without the best day and at most one missing outcome per ten closed trades.',
      'בכל בדיקה בנפרד נדרשות לפחות 15 עסקאות סגורות על פני 5 ימים לפחות, 3 ימים רווחיים, נטו חיובי אחרי עלויות גם ללא היום הטוב ביותר ולכל היותר תוצאה חסרה אחת לכל עשר עסקאות סגורות.')}</p>
    <p>{t('Only the armed desk can submit orders. Validated setups appear above the report after passing all checks.',
      'רק מסחר דרוך יכול לשלוח פקודות לחשבון שבחרת ב־TradingView. סטאפים שעברו את כל הבדיקות מוצגים מעל הדוח.')}</p>
  </details>;
}

function ModelSelection({ report, language }: { report: Daily; language: Language }) {
  const { lang, t, setup, model } = learningText(language);
  const { router, routed } = report;
  return <details className="daily-section">
    <summary>{t('Model by setup', 'בחירת מודל לפי סטאפ')}
      <span>{t('Validated on the report date', 'בחירות מאומתות לתאריך הדוח')} · {router.filter(r => r.model && r.status === 'active').length}</span>
    </summary>
    <p>{t('Each pair compares the models on the recorded setup and side, using the original simulated fill. A model that does not confirm both scores zero. The default selector stays in place until validation succeeds.',
      'שני המודלים נבדקים על אותו מחיר מילוי מדומה. מודל שלא אישר את הסטאפ ואת הכיוון שתועדו מקבל אפס באותה השוואה. עד להשלמת האימות נשמרת ברירת המחדל.')}</p>
    <p>{t('For TradingView entries, a second check is required only when a different model proposed the trade. Both models share 8 seconds. The selected model can confirm the same setup and side or skip the entry.',
      'בכניסה ב־TradingView נדרש אישור נוסף רק אם מודל אחר הציע את העסקה. לשני המודלים יחד יש 8 שניות. המודל הנבחר יכול לאשר את אותו סטאפ וכיוון או לוותר על הכניסה.')}</p>
    {router.length ? <div className="table-scroll"><table>
      <thead><tr>
        <th>{t('Setup', 'סטאפ')}</th><th>{t('Confirming model', 'מודל מאשר')}</th>
        <th>{t('Pairs / days', 'השוואות וימים')}</th>
        <th>GPT-4.1 Mini · {t('Simulated net', 'נטו מדומה')}</th><th>Astra · {t('Simulated net', 'נטו מדומה')}</th>
        <th>{t('Why', 'סיבה')}</th>
      </tr></thead>
      <tbody>{router.map(r => <tr key={r.setup}>
        <td>{setup(r.setup)}</td>
        <td><bdi>{r.model ? model(r.model) : t('Default', 'ברירת מחדל')}</bdi>
          <small><span className={'brain-state ' + r.status}>{progress[r.status]?.[lang]}</span>
            {r.status === 'validating' && r.candidate && <> <bdi>{model(r.candidate)}</bdi></>}</small></td>
        <td><bdi dir="ltr">{r.pairs} / {r.days}</bdi>
          {r.disagreements != null && <small>{t('Differences', 'הבדלים')} · {r.disagreements}</small>}</td>
        <td><Money amount={r.pairs ? r.mini_net_usd : null} /></td>
        <td><Money amount={r.pairs ? r.astra_net_usd : null} /></td>
        <td className="daily-text">{t(r.reason_en, r.reason)}</td>
      </tr>)}</tbody>
    </table></div> : <p>{t('No comparisons available yet.', 'עדיין אין השוואות זמינות.')}</p>}
    <div className="daily-forward">
      <strong>{t('Forward paper results', 'תוצאות הבחירה בפייפר מבודד')}</strong>
      <TrialResult trial={routed} language={language} />
      <small>{t('Skipped', 'דילוגים')} · {routed.skipped}</small>
      <small>{t('Unavailable', 'ללא נתונים')} · {routed.unavailable}</small>
    </div>
  </details>;
}

export function DailyReport({ report, language, ruleName }: Options & { report: Daily }) {
  const { t, lang, model, setup, side } = learningText(language);
  const { changes, weaknesses, cost, rules, brackets } = report;
  const finding = weaknesses[0];
  const source = {
    journal: t('Trade journal', 'יומן עסקאות'), simulation: t('Simulation', 'סימולציה'),
    none: t('No observations', 'אין תצפיות'),
  };
  return <>
    <div className="brain-summary">
      <strong>{source[report.source]}{report.provisional && <> · {t('Preliminary report', 'דוח ראשוני')}</>}</strong>
      <span>{report.source === 'journal' ? t('Trades with fee data', 'עסקאות עם כמות ידועה') : t('Decisions', 'החלטות')} · {report.decisions}</span>
      <span>{t('Closed', 'נסגרו')} · {report.closed}</span>
      {report.source !== 'journal' && <>
        <span>{t('Blocked', 'נחסמו')} · {report.blocked}</span>
        <span>{t('Incomplete', 'נתונים חסרים')} · {report.invalid}</span>
      </>}
    </div>
    {report.coverage && <details className="daily-section">
      <summary>{t('Journal and simulation', 'יומן וסימולציה')}
        {report.coverage.closed > 0 && <> · <bdi dir="ltr">{report.coverage.comparable}/{report.coverage.closed}</bdi></>}
      </summary>
      <LearningCoverage data={report.coverage} language={language} />
    </details>}
    <div className="daily-changes">
      {finding && <div className="daily-finding">
        <strong>{t('Weakness', 'חולשה שזוהתה')}</strong>
        <span>{setup(finding.setup)} · {side(finding.side)} · <bdi>{model(finding.model)}</bdi></span>
        <span>{t('Losses', 'הפסדים')} <bdi dir="ltr">{finding.losses}/{finding.trades}</bdi></span>
        <span>{t('Net', 'נטו')} <Money amount={finding.net_usd} /></span>
      </div>}
      <strong>{t('What changed that day', 'מה השתנה באותו יום')}</strong>
      <small>{t('Simulation version', 'גרסת הסימולציה')} {rules.version} · {ruleName(rules.active)}</small>
      {changes.length ? <ul>{changes.map((change, i) => <li key={i}>{t(change.text_en, change.text)}</li>)}</ul>
        : <p>{t('No changes recorded for this day.', 'לא נרשמו שינויים ביום הזה.')}</p>}
    </div>
    <details className="daily-section">
      <summary>{t('Weaknesses found', 'חולשות שזוהו')} · {weaknesses.length}</summary>
      {weaknesses.length ? <div className="table-scroll"><table>
        <thead><tr><th>{t('Setup', 'סטאפ')}</th><th>{t('Model', 'מודל')}</th>
          <th>{t('Losses / trades', 'הפסדים מתוך עסקאות')}</th><th>{t('Net', 'נטו')}</th>
          <th>{t('Finding', 'ממצא')}</th></tr></thead>
        <tbody>{weaknesses.map(w => <tr key={[w.setup, w.side, w.model].join('/')}>
          <td>{setup(w.setup)} · {side(w.side)}</td><td><bdi>{model(w.model)}</bdi></td>
          <td><bdi dir="ltr">{w.losses} / {w.trades}</bdi></td><td><Money amount={w.net_usd} /></td>
          <td className="daily-text">{t(w.reason_en, w.reason)}</td>
        </tr>)}</tbody>
      </table></div> : <p>{t('No weaknesses identified in the available sample.', 'לא זוהו חולשות במדגם הזמין.')}</p>}
    </details>
    <ProposalTests report={report} language={language} />
    {brackets && <details className="daily-section">
      <summary>{t('Dynamic exits vs. 30/30', 'יציאות דינמיות מול 30/30')}
        <span>{progress[brackets.status]?.[lang]}</span>
      </summary>
      <div className="brain-summary">
        <strong>{t('Paired fills', 'מילויים להשוואה')} · {brackets.pairs}</strong>
        <span>{t('Fixed net', 'נטו קבוע')} <Money amount={brackets.base_net_usd} /></span>
        <span>{t('Dynamic net', 'נטו דינמי')} <Money amount={brackets.dynamic_net_usd} /></span>
        <span>{t('Difference', 'הפרש')} <Money amount={brackets.delta_usd} /></span>
        <span>{t('Missing', 'חסרות')} · {brackets.missing}</span>
      </div>
      <p>{t('Current sample', 'במדגם הנוכחי')} · {brackets.window.days} {t('days', 'ימים')} ·
        {' '}{brackets.window.sample} {t('pairs', 'השוואות')} · {brackets.window.changed} {t('changed', 'תוצאות שונות')} ·
        {' '}{brackets.window.missing} {t('missing', 'חסרות')}</p>
      <p>{t('Two separate samples must each show a robust improvement after costs over 5 or more days, with 30 pairs and 10 changed outcomes. Simulated orders use one NQ and no time exit.',
        'נדרש שיפור אחרי עלויות בשני מדגמים נפרדים. בכל מדגם נדרשים לפחות 5 ימים, 30 השוואות ו־10 תוצאות שונות. הבדיקה מדמה חוזה NQ אחד עד יעד או סטופ.')}</p>
    </details>}
    <ModelSelection report={report} language={language} />
    <details className="daily-section">
      <summary>{t('Method and daily experiment budget', 'שיטת הבדיקה ותקציב הניסוי היומי')}
        <span><bdi dir="ltr">{dollars.format(cost.reserved_usd)} / {dollars.format(cost.max_usd)}</bdi></span>
      </summary>
      <p>{t('Model requests', 'פניות למודלים')} · {cost.attempts}. {cost.reason && costMessages[cost.reason]?.[lang]}</p>
      <p>{t('The reserved amount is a conservative upper bound within the monthly budget. Actual charges may differ.',
        'הסכום המשוריין הוא אומדן מרבי מתוך התקציב החודשי. החיוב בפועל עשוי להיות שונה.')}</p>
      <p>{t(report.methodology_en, report.methodology)}</p>
    </details>
  </>;
}

export function DailyLearning({ language, ruleName }: Options) {
  const { t } = learningText(language);
  const [day, setDay] = useState('');
  const [archive, setArchive] = useState<Archive & { selection: string }>();
  const [failedDay, setFailedDay] = useState<string | null>(null);
  useEffect(() => {
    const stop = new AbortController();
    let timer: number;
    async function refresh() {
      try {
        const response = await fetch('/api/lean/learning/daily' + (day ? '?day=' + encodeURIComponent(day) : ''), {
          cache: 'no-store', signal: AbortSignal.any([stop.signal, AbortSignal.timeout(8000)]),
        });
        if (!response.ok) throw new Error('Report unavailable');
        const data: Archive = await response.json();
        const r = data.report;
        if (!Array.isArray(data.days) || (r !== null && (!r.day || (day && r.day !== day) || !r.cost || !r.rules ||
          !r.routed || !Array.isArray(r.weaknesses) || !Array.isArray(r.changes) || !Array.isArray(r.router) ||
          !Array.isArray(r.ideas) || r.ideas.some(i => !i?.backtest || !i.paper)))) throw new Error('Invalid daily report');
        if (!stop.signal.aborted) {
          setArchive({ ...data, selection: day });
          setFailedDay(null);
        }
      } catch {
        if (!stop.signal.aborted) setFailedDay(day);
      } finally {
        if (!stop.signal.aborted) timer = window.setTimeout(refresh, 60000);
      }
    }
    void refresh();
    return () => { stop.abort(); window.clearTimeout(timer); };
  }, [day]);
  const report = archive?.selection === day ? archive.report : undefined;
  const days = archive?.days ?? [];
  return <section className="panel brain-daily">
    <div className="panel-heading">
      <h2><CalendarDays size={17} />{t('Daily learning report', 'דוח למידה יומי')}</h2>
      {report && <span className="muted">{t('Updated in Israel time', 'עודכן בשעון ישראל')} <bdi dir="ltr">{timestamp(report.generated_at)}</bdi></span>}
      <label>{t('New York date', 'תאריך בניו יורק')}
        <select value={day} onChange={e => setDay(e.currentTarget.value)}>
          <option value="">{t('Latest', 'אחרון')}{days.length > 0 && ' · ' + days[0]}</option>
          {days.filter((date, i) => i > 0 || date === day).map(date => <option key={date} value={date}>{date}</option>)}
          {day && !days.includes(day) && <option value={day}>{day}</option>}
        </select>
      </label>
    </div>
    {failedDay === day && <p className="notice error" role="status">{report
      ? t('Update failed. Showing the last copy of this report.', 'העדכון נכשל. מוצג העותק האחרון של הדוח שנבחר.')
      : t('Daily report unavailable. Retrying automatically.', 'הדוח היומי אינו זמין. המערכת תנסה שוב אוטומטית.')}</p>}
    {!report && failedDay !== day && <p className="brain-note" role="status">{report === null
      ? t('No report available for this day yet.', 'עדיין אין דוח ליום הזה.')
      : t('Loading daily report…', 'טוען דוח יומי…')}</p>}
    {report && <DailyReport key={report.day} report={report} language={language} ruleName={ruleName} />}
  </section>;
}
