import { usd } from './i18n';
import { learningText, timestamp, type Language } from './learningText';

interface QuantLearning {
  through: string;
  updated_at: string;
  status: string;
  trained: number;
  calibrated: number;
  pending_days?: string[];
  groups: {
    key: string;
    n: number;
    days: number;
    tp: number;
    sl: number;
    timeout: number;
    state: 'insufficient' | 'trained' | 'calibrated';
    calibration_n: number;
    test_n: number;
    brier_raw: number | null;
    brier_calibrated: number | null;
    reason: string;
    archive_n: number;
    archive_state?: 'insufficient' | 'trained' | 'calibrated';
    detector_n?: number;
    detector_state?: 'insufficient' | 'trained' | 'calibrated';
  }[];
}

export interface QuantState {
  enabled: boolean;
  advisory?: boolean;
  version: string;
  trained: number;
  registered: number;
  filters: number;
  status: 'ready' | 'disabled' | 'unavailable';
  learning?: QuantLearning | null;
  latest?: {
    setup: string;
    side: 'LONG' | 'SHORT';
    p_tp: number | null;
    ev: number | null;
    action: 'PASS' | 'REJECT' | 'DEFER';
    reason: string;
    at: string;
    train_n: number;
    model_reason?: string;
    estimate?: 'pair' | 'historical_prior' | 'unavailable';
    calibrated?: boolean;
    archive?: { source: string; n: number; p_tp: number; ev: number; calibrated: boolean } | null;
    detector?: { source: string; n: number; p_tp: number; ev: number; calibrated: boolean } | null;
    uncertainty?: number | null;
    regime?: string;
    volatility?: string;
  } | null;
}

const reasons: Record<string, [string, string]> = {
  insufficient_history: ['Too few examples', 'אין מספיק דוגמאות לאימון'],
  feature_gap: ['Missing market inputs', 'חסרים נתוני שוק'],
  unvalidated: ['Model awaiting validation', 'המודל טרם אומת'],
  nonpositive_ev: ['Expected net is not positive', 'התוחלת נטו אינה חיובית'],
  below_threshold: ['Below the probability threshold', 'ההסתברות מתחת לסף'],
  unsupported: ['No model for this setup and side', 'אין מודל לסטאפ ולכיוון הזה'],
  out_of_scope: ['Outside model scope', 'מחוץ לתחום המודל'],
  stale: ['Stale inputs', 'הנתונים התיישנו'],
  invalid_model: ['Invalid model', 'מודל לא תקין'],
  unavailable: ['Model unavailable', 'המודל אינו זמין'],
};

const regimes: Record<string, [string, string]> = {
  trend: ['Trending', 'מגמה'], range: ['Range', 'דשדוש'], choppy: ['Choppy', 'תנועה לא יציבה'],
  expanding: ['Expanding momentum', 'מומנטום מתרחב'], mean_reverting: ['Mean reversion', 'חזרה לממוצע'],
};
const volatility: Record<string, [string, string]> = {
  high: ['High volatility', 'תנודתיות גבוהה'], low: ['Low volatility', 'תנודתיות נמוכה'],
  normal: ['Normal volatility', 'תנודתיות רגילה'],
};

const learningReasons: Record<string, [string, string]> = {
  no_samples: ['No exact samples', 'אין דוגמאות מדויקות'],
  insufficient_history: reasons.insufficient_history,
  need_calibration: ['More calibration data needed', 'חסרות דוגמאות לכיול'],
  need_test: ['More test data needed', 'חסרות דוגמאות לבדיקה'],
  calibration_not_better: ['Calibration did not improve the score', 'הכיול לא שיפר את הציון'],
  verified: ['Calibration verified on test data', 'הכיול אומת על נתוני בדיקה'],
};

function setupTitle(id: string, setup: (id: string) => string) {
  return id === 'formula26' ? '2.6' : id === 'roi_nq' ? 'ROI NQ' : setup(id);
}

function brier(value: number | null) {
  return value != null && Number.isFinite(value) ? value.toFixed(4) : '—';
}

function probability(value: number | null) {
  return value != null && value >= 0 && value <= 1 ? (value * 100).toFixed(1) + '%' : null;
}

function LearningDetails({ report, language }: { report: QuantLearning; language: Language }) {
  const { lang, t, setup } = learningText(language);
  const { groups, status } = report;
  const hasDetector = groups?.some(g => (g.detector_n ?? 0) > 0);
  const title = t('Learning by setup and side', 'למידה לפי סטאפ וכיוון');
  const progress = status === 'running' ? t('Updating', 'בעדכון')
    : status === 'failed' ? t('Update failed', 'העדכון נכשל')
    : status === 'waiting' ? t('Waiting for data', 'ממתין לנתונים')
    : t('No current report', 'אין דוח עדכני');
  if (!groups?.length) return <span className="muted">{title} · {progress}</span>;
  const states = {
    insufficient: t('Insufficient data', 'אין מספיק נתונים'),
    trained: t('Trained', 'אומן'),
    calibrated: t('Calibrated', 'כויל'),
  };
  return <details className="historical-study min-w-0 basis-full">
    <summary>{title} · {status !== 'ready' && <>{progress} · {t('Last report', 'דוח אחרון')} · </>}
      {t('Trained', 'אומנו')} <bdi dir="ltr">{report.trained}/{groups.length}</bdi> ·{' '}
      {t('Calibrated', 'כוילו')} <bdi dir="ltr">{report.calibrated}/{groups.length}</bdi> ·{' '}
      {t('Data through', 'נתונים עד')} <bdi dir="ltr">{report.through || '—'}</bdi>
    </summary>
    {!!report.pending_days?.length && <p className="muted">
      {t('Awaiting tick history', 'ממתין להשלמת טיקים')} · <bdi dir="ltr">{report.pending_days.join(', ')}</bdi>
    </p>}
    <p className="muted py-1">{t('Updated', 'עודכן')} <time dir="ltr" dateTime={report.updated_at}>{timestamp(report.updated_at)}</time> ·{' '}
      {t('Lower Brier scores are better. Historical TradingView simulations are counted separately from exact NinjaTrader samples.',
        'ציון ברייר נמוך יותר מעיד על שגיאה קטנה יותר בהסתברות ליעד. החלטות הבוט עם מילוי מדומה בטיקים נספרות בנפרד מהשחזורים הטכניים.')}</p>
    <p className="muted">{t('Outcomes use simulated 30/30 fills. Calibration measures forecast error only.',
      'התוצאות מבוססות על מילוי מדומה עם 30/30. בדיקת הכיול מודדת את דיוק ההסתברות בלבד.')}</p>
    <div className="table-scroll" role="region" tabIndex={0} aria-label={title}>
      <table aria-label={title} className="tabular-nums [&_thead_th]:z-10">
        <thead><tr>
          <th scope="col" className="start-0 z-20!">{t('Setup and side', 'סטאפ וכיוון')}</th>
          <th scope="col">{t('Status', 'מצב')}</th>
          <th scope="col">{t('NT samples', 'דוגמאות NT')}</th>
          <th scope="col">{t('Days', 'ימים')}</th>
          <th scope="col">TP</th><th scope="col">SL</th><th scope="col">{t('Timeout', 'תם הזמן')}</th>
          <th scope="col">{t('Calibration n', 'דוגמאות לכיול')}</th>
          <th scope="col">{t('Test n', 'דוגמאות לבדיקה')}</th>
          <th scope="col">{t('Raw Brier', 'ברייר לפני כיול')}</th>
          <th scope="col">{t('Calibrated Brier', 'ברייר אחרי כיול')}</th>
          <th scope="col">{t('TradingView archive', 'ארכיון TradingView')}</th>
          {hasDetector && <th scope="col">{t('NT detector replay', 'שחזור טכני בטיקים')}</th>}
        </tr></thead>
        <tbody>{groups.map(group => {
          const [id, direction] = group.key.split(':');
          const side = direction === 'LONG' ? t('Long', 'לונג') : direction === 'SHORT' ? t('Short', 'שורט') : '—';
          return <tr key={group.key}>
            <th scope="row" className="sticky start-0 max-w-36 bg-(--panel) whitespace-normal!">
              <bdi>{setupTitle(id, setup)}</bdi> · {side}
            </th>
            <td>{states[group.state]}
              <small className="muted block max-w-48 whitespace-normal">{learningReasons[group.reason]?.[lang] ?? group.reason}</small>
            </td>
            <td>{group.n}</td><td>{group.days}</td><td>{group.tp}</td><td>{group.sl}</td><td>{group.timeout}</td>
            <td>{group.calibration_n}</td><td>{group.test_n}</td>
            <td>{brier(group.brier_raw)}</td><td>{brier(group.brier_calibrated)}</td>
            <td>{group.archive_n}{group.archive_n > 0 && group.archive_state &&
              <small className="muted block">{states[group.archive_state]}</small>}</td>
            {hasDetector && <td>{group.detector_n ?? 0}{!!group.detector_n && group.detector_state &&
              <small className="muted block">{states[group.detector_state]}</small>}</td>}
          </tr>;
        })}</tbody>
      </table>
    </div>
  </details>;
}

export interface QuantDecision {
  model: string | null;
  action: string;
  key: string | null;
  score: { p_tp: number; ev_usd: number; n: number; calibrated: boolean } | null;
  effect: string | null;
}

export function QuantInfluence({ decision, language }: { decision?: QuantDecision; language: Language }) {
  const { t, model, setup } = learningText(language);
  if (!decision) return null;
  const { score, effect, key } = decision;
  const [name, direction] = (key ?? '').split(':');
  return <span className="block whitespace-normal">
    <strong>{t('Quant input', 'שיקול כמותי')}</strong> · <bdi>{model(decision.model)} · {decision.action}</bdi>
    {score && <>{' · '}{setup(name)} · {direction === 'LONG' ? t('Long', 'לונג') : t('Short', 'שורט')}
      {' · '}<bdi dir="ltr">TP {(score.p_tp * 100).toFixed(1)}% · EV {usd(score.ev_usd)}</bdi>
      {' · '}{score.calibrated ? t('Calibrated', 'מכויל') : t('Uncalibrated', 'ללא כיול')}</>}
    <br /><bdi>{effect || t('Attribution unavailable', 'ייחוס ההשפעה אינו זמין')}</bdi>
  </span>;
}

export function QuantStatus({ data, language }: { data?: QuantState | null; language: Language }) {
  const { t } = learningText(language);
  if (!data?.enabled || data.status !== 'ready') {
    const label = !data ? t('Quant engine not loaded yet', 'מנוע כמותי טרם נטען')
      : data.status === 'unavailable' ? t('Quant engine unavailable', 'המנוע הכמותי אינו זמין')
      : t('Quant engine off', 'המנוע הכמותי כבוי');
    return <p className="lean-setup" role="status">{label}</p>;
  }

  return <section className="panel entry-policy">
    <QuantSummary data={data} language={language} />
    {data.learning && <LearningDetails report={data.learning} language={language} />}
  </section>;
}

function QuantSummary({ data, language }: { data: QuantState; language: Language }) {
  const { lang, t, setup } = learningText(language);
  const { latest, filters } = data;
  const reason = latest?.reason === 'unvalidated' && latest.estimate === 'pair' && latest.calibrated
    ? t('Entry filtering awaits validation', 'סינון הכניסות טרם אומת')
    : latest && reasons[latest.reason]?.[lang];
  const estimate = latest && probability(latest.p_tp);
  const archive = latest?.archive;
  const replay = latest?.detector;
  const detector = replay?.source === 'nt_detector_proxy' && replay.n > 0 ? probability(replay.p_tp) : null;
  const technical = archive?.source === 'tv_1s_technical_proxy' && archive.n > 0 ? probability(archive.p_tp) : null;
  return <div className="entry-policy-row" role="status" aria-atomic="true">
    <strong className="brain-state active">{t('Quant engine active', 'מנוע כמותי פעיל')}</strong>
    {data.advisory && <span>{t('Advises GPT and Astra', 'מייעץ ל־GPT ול־Astra')}</span>}
    <span>{filters === 0 ? t('No entries blocked by Quant', 'ללא חסימת כניסות')
      : filters === 1 ? t('Filtering active for one setup and side pair', 'סינון פעיל בשילוב אחד של סטאפ וכיוון')
      : t(`Filtering active for ${filters} setup and side pairs`, `סינון פעיל ב־${filters} שילובי סטאפ וכיוון`)}</span>
    <span className="muted">{t('Trained models loaded', 'מודלים מאומנים שנטענו')} <bdi dir="ltr">{data.trained}/{data.registered}</bdi></span>
    {latest && <div className="entry-policy-row">
      <strong>{t('Last quant check', 'בדיקה כמותית אחרונה')}</strong>
      <time dir="ltr" dateTime={latest.at}>{timestamp(latest.at)}</time>
      <span><bdi>{setupTitle(latest.setup, setup)}</bdi> · {latest.side === 'LONG' ? t('Long', 'לונג') : t('Short', 'שורט')}</span>
      <span>{t('Training examples', 'דוגמאות לאימון')} <bdi dir="ltr">{latest.train_n}</bdi></span>
      {latest.estimate === 'historical_prior' &&
        <strong>{t('Historical estimate only', 'אומדן היסטורי בלבד')}</strong>}
      {latest.estimate === 'pair' && estimate && typeof latest.calibrated === 'boolean' &&
        <span>{latest.calibrated ? t('Calibrated estimate', 'אומדן מכויל') : t('Uncalibrated estimate', 'אומדן ללא כיול')}</span>}
      {latest.regime && regimes[latest.regime] && <span>{regimes[latest.regime][lang]}</span>}
      {latest.volatility && volatility[latest.volatility] && <span>{volatility[latest.volatility][lang]}</span>}
      {latest.uncertainty != null && Number.isFinite(latest.uncertainty) &&
        <span>{t('Uncertainty (0–1)', 'אי־ודאות (0–1)')} <bdi dir="ltr">{latest.uncertainty.toFixed(2)}</bdi></span>}
      {latest.action === 'DEFER' && latest.reason === 'unvalidated' && estimate && latest.model_reason &&
        <span>{latest.model_reason === 'accepted' ? t('Would pass the model cutoff', 'האיתות עובר את סף המודל')
          : t('Below the model cutoff', 'האיתות מתחת לסף המודל')}</span>}
      <span>{latest.action === 'REJECT' ? t('Filtered by Quant', 'נחסם במנוע הכמותי')
        : latest.action === 'PASS' ? t('Passed quant check', 'עבר בדיקה כמותית')
        : t('Standard entry rules apply', 'לפי כללי הכניסה הרגילים')}{reason && <> · {reason}</>}</span>
      {estimate && <span>{technical && latest.estimate === 'pair' && 'NinjaTrader · '}
        {t('Estimated TP probability', 'הסתברות משוערת ל־TP')} <bdi dir="ltr">{estimate}</bdi></span>}
      {Number.isFinite(latest.ev) &&
        <span>{t('Expected net per contract', 'תוחלת נטו לחוזה')} <bdi dir="ltr">{usd(latest.ev)}</bdi></span>}
      {technical && <span className="muted">{t('TradingView technical estimate', 'אומדן טכני מ־TradingView')} ·{' '}
        <bdi dir="ltr">TP {technical}</bdi></span>}
      {detector && <span className="muted">{t('NT detector replay', 'שחזור טכני בטיקים')} ·{' '}
        <bdi dir="ltr">TP {detector}</bdi></span>}
    </div>}
  </div>;
}
