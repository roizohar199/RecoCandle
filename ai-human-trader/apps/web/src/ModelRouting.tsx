import { usd } from './i18n';
import { learningText, timestamp, type Language } from './learningText';

interface DynamicQuota {
  remaining_usd: number;
  period_end: string;
  sessions_left: number;
  mini_reserve_usd: number;
  astra_cost_usd: number;
  mini_cost_usd: number;
  mini_seconds?: number;
  projected_calls_left: number;
  extra_today: number;
  reason: string | null;
}

export interface RoutingState {
  day: string;
  used: number;
  limit: number;
  available: number;
  review_priority?: boolean;
  review_available?: 0 | 1;
  review_next_at?: string | null;
  review_count?: number;
  dynamic?: DynamicQuota | null;
  next_at: string | null;
  primary: string | null;
  review: 'BUY' | 'SELL' | 'WAIT' | 'ERROR' | null;
  final: string | null;
  reason: string;
  at: string | null;
}

const reasons: Record<string, [string, string]> = {
  idle: ['Awaiting the first analysis', 'ממתין לניתוח הראשון'],
  no_trigger: ['No Astra trigger', 'אין איתות שמצריך בדיקת Astra'],
  mini_first: ['Mini checked the 15s breakout first', 'Mini בדק ראשון את הפריצה ב־15 שניות'],
  breakout: ['Astra checked a breakout', 'Astra בדק פריצה'],
  impulse: ['Astra checked a strong price move', 'Astra בדק תנועת מחיר חזקה'],
  absorption: ['Astra checked absorption', 'Astra בדק ספיגה'],
  cooldown: ['Waiting between Astra calls', 'המתנה בין פניות ל־Astra'],
  daily_limit: ['Daily Astra quota used up', 'מכסת Astra היומית נוצלה'],
  mini_reserve: ['Remaining credit reserved for Mini scans', 'יתרת התקציב שמורה לסריקות של Mini'],
  market_closed: ['Outside trading hours', 'מחוץ לשעות המסחר'],
  paced: ['Saving Astra calls for later in the session', 'פניות Astra נשמרות להמשך יום המסחר'],
  duplicate: ['Astra already checked this signal', 'Astra כבר בדק את האיתות'],
  budget_limit: ['API budget insufficient for this request', 'תקציב ה־API אינו מספיק לפנייה זו'],
  budget_renewal: ['New credit verification pending', 'ממתין לאימות הזיכוי החדש'],
  budget_pacing: ['Waiting for the next budget window', 'ממתין לחלון התקציב הבא'],
  budget_deadline: ['Analysis deadline reached', 'חלף הזמן המוקצב לניתוח'],
  unavailable: ['Review unavailable', 'הבדיקה אינה זמינה'],
  review_accepted: ['Astra confirmed the breakout direction after WAIT', 'אחרי WAIT, ‏Astra אישר את כיוון הפריצה'],
  review_wait: ['Astra also returned WAIT', 'גם Astra החזיר WAIT'],
  review_mismatch: ['Astra did not confirm the breakout direction', 'Astra לא אישר את כיוון הפריצה'],
  review_timeout: ['Astra review timed out', 'בדיקת Astra לא הסתיימה בזמן'],
  review_blocked: ['Breakout no longer meets the review criteria', 'הפריצה כבר אינה עומדת בתנאי הבדיקה הנוספת'],
  policy_mini: ['The adaptive policy prefers Mini for breakouts', 'לפי כללי ההתאמה הנוכחיים יש עדיפות ל־Mini בפריצות'],
  adaptive: ['Model selected for this setup', 'המודל נבחר לפי הסטאפ'],
  no_quality: ['Breakout did not qualify for a second review', 'תנאי הפריצה לבדיקה נוספת לא התקיימו'],
  stale: ['Signal expired', 'פג תוקף האיתות'],
};

function BudgetForecast({ quota, language, balanceVerified }: {
  quota: DynamicQuota; language: Language; balanceVerified?: boolean;
}) {
  const { t } = learningText(language);
  if (balanceVerified === false || quota.reason === 'budget_renewal') return <div className="scan-line">
    <span>{t('New grant balance awaiting verification', 'יתרת ההטבה החדשה ממתינה לאימות')}</span>
  </div>;
  return <div className="scan-line">
    <span>{t('Estimated grant left', 'יתרת הטבה משוערת')} <bdi dir="ltr">{usd(quota.remaining_usd)}</bdi></span>
    <span>{t('Reserved for Mini', 'שמור ל־Mini')} <bdi dir="ltr">{usd(quota.mini_reserve_usd)}</bdi></span>
    <span>{t('Sessions left including today', 'ימי מסחר שנותרו כולל היום')} <bdi>{quota.sessions_left}</bdi></span>
    <span>{t('Estimated Astra calls left this cycle', 'פניות Astra משוערות עד סוף התקופה')}{' '}
      <bdi>{quota.projected_calls_left}</bdi></span>
    <details className="routing-costs">
      <summary>{t('Estimated cost per call', 'עלות משוערת לפנייה')}</summary>
      <bdi dir="ltr">Astra ${quota.astra_cost_usd.toFixed(4)} · Mini ${quota.mini_cost_usd.toFixed(4)}</bdi>
      {' · '}{t('Cycle ends · Israel time', 'סיום התקופה לפי שעון ישראל')}{' '}
      <time dateTime={quota.period_end} dir="ltr">{timestamp(quota.period_end)}</time>
      {quota.mini_seconds != null && <span>{' · '}{t('Routine Mini interval', 'מרווח סריקות שגרה של Mini')}{' '}
        <bdi>{quota.mini_seconds}</bdi> {t('seconds', 'שניות')}</span>}
    </details>
  </div>;
}

export function ModelRouting({ data, language, balanceVerified }: {
  data: RoutingState; language: Language; balanceVerified?: boolean;
}) {
  const { t, lang, model } = learningText(language);
  const reason = reasons[data.reason]?.[lang] ?? t('Reason unavailable', 'הסיבה אינה זמינה');
  const { dynamic } = data;
  const migrated = !dynamic && data.used > data.limit;
  const separateReview = data.review_available != null;
  return <section className="panel scan-status model-routing" aria-label={t('Model selection', 'בחירת המודלים')}>
    <div className="scan-line">
      {dynamic ? <>
        <strong>{t('Astra · Dynamic quota', 'Astra · מכסה דינמית')}</strong>
        <span>{t('Calls today', 'פניות היום')} <bdi>{data.used}</bdi></span>
        <span>{t('Estimated calls left today', 'פניות נוספות להיום לפי הערכה')} <bdi>{dynamic.extra_today}</bdi></span>
      </> : <strong>{t('Astra calls', 'פניות ל־Astra')} <bdi dir="ltr">{Math.min(data.used, data.limit)}/{data.limit}</bdi></strong>}
      {migrated && <span className="routing-reason">
        {t('Daily quota already used up', 'המכסה היומית כבר נוצלה')} · <bdi>{data.used}</bdi>
        {t(' calls, including calls from the previous version', ' פניות, כולל קריאות מהגרסה הקודמת')}
      </span>}
      <span>{t('Trading day', 'יום מסחר')} <bdi>{data.day}</bdi></span>
      <span>{separateReview ? t('Regular calls available now', 'פניות רגילות זמינות כעת') : t('Available now', 'זמינות כעת')}{' '}
        <bdi>{data.available}</bdi></span>
      {dynamic?.reason && reasons[dynamic.reason] && <span className="routing-reason">{reasons[dynamic.reason][lang]}</span>}
      {!separateReview && data.review_priority && <span className="routing-reason">
        {t('Current slot temporarily reserved for a breakout review after WAIT',
          'הפנייה הזמינה שמורה כעת לבדיקת פריצה אחרי WAIT')}
      </span>}
      {data.next_at && <span>{separateReview
        ? t('Next regular slot · Israel time', 'זמינות רגילה צפויה לפי שעון ישראל')
        : t('Next slot · Israel time', 'המועד הבא לפי שעון ישראל')}
        <time dateTime={data.next_at} dir="ltr">{timestamp(data.next_at)}</time></span>}
    </div>
    {separateReview && <div className="scan-line">
      <strong>{t('Breakout review after GPT returns WAIT', 'בדיקת פריצה אחרי WAIT של GPT')}</strong>
      {data.review_available === 1
        ? <span className="routing-reason">{data.review_priority
          ? t('Available now · Priority', 'זמינה כעת · בעדיפות') : t('Available now', 'זמינה כעת')}</span>
        : data.review_next_at
          ? <span>{t('Next review slot · Israel time', 'זמינות צפויה לפי שעון ישראל')}
            <time dateTime={data.review_next_at} dir="ltr">{timestamp(data.review_next_at)}</time></span>
          : <span>{t('Currently unavailable', 'אינה זמינה כעת')}</span>}
      {data.review_count != null &&
        <span>{t('Review calls today', 'פניות לבדיקה היום')} <bdi>{data.review_count}</bdi></span>}
    </div>}
    {dynamic && <BudgetForecast quota={dynamic} language={language} balanceVerified={balanceVerified} />}
    <div className="scan-line">
      <span>{t('Last selection', 'בחירה אחרונה')}{data.at &&
        <time dateTime={data.at} dir="ltr">{timestamp(data.at)}</time>}</span>
      {data.primary && <span>{t('First model', 'מודל ראשון')} <bdi>{model(data.primary)}</bdi></span>}
      {data.review && <span>{t('Astra review', 'בדיקת Astra')} <bdi>{data.review}</bdi></span>}
      {data.final && <span>{t('Decision model', 'מודל ההחלטה')} <bdi>{model(data.final)}</bdi></span>}
      <span className="routing-reason">{reason}</span>
    </div>
  </section>;
}
