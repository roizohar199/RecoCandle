import { number } from './i18n';
import { learningText, timestamp, type Language } from './learningText';

export interface RoiState {
  source: 'indicator' | 'local_model';
  last_contact_at: string | null;
  error?: boolean;
  recent: {
    confirmed_at: number;
    received_at?: string;
    side: 'BUY' | 'SELL';
    level: number;
    expiry: string;
    status: string;
    explanation?: string | null;
  }[];
}

const results: Record<string, [string, string]> = {
  waiting: ['Waiting for entry checks', 'ממתין לבדיקות כניסה'],
  observe: ['Observation only', 'תצפית בלבד'],
  stopped: ['Bot stopped', 'הבוט עצור'],
  expired: ['Signal expired, no order sent', 'תוקף האיתות פג, לא נשלחה פקודה'],
  late: ['Signal arrived late, no order sent', 'האיתות הגיע באיחור, לא נשלחה פקודה'],
  wrong_contract: ['Contract mismatch', 'החוזה שונה מחוזה הבוט'],
  chart_unavailable: ['TradingView chart unavailable', 'גרף TradingView אינו זמין'],
  busy: ['Position or order already active', 'יש פוזיציה או פקודה פעילה'],
  stale_quote: ['Stale quote', 'הציטוט התיישן'],
  price_reversed: ['Price reversed', 'המחיר שינה כיוון'],
  blocked: ['Entry blocked', 'הכניסה נחסמה'],
  duplicate: ['Duplicate signal', 'איתות כפול'],
  dispatched: ['Click sent, fill unverified', 'הכפתור נלחץ, המילוי טרם אומת'],
  filled: ['Fill confirmed', 'מילוי הכניסה אומת'],
  closed: ['Trade closed', 'העסקה נסגרה'],
  cancelled: ['Cancelled', 'בוטל'],
  uncertain: ['Outcome unknown, check Orders', 'התוצאה לא ידועה, בדוק את Orders'],
  review_error: ['Could not verify the entry log', 'לא ניתן לאמת את יומן הכניסות'],
  unarmed: ['Trading not armed', 'המסחר אינו דרוך'],
  wrong_layout: ['TradingView layout mismatch', 'פריסת TradingView אינה תואמת'],
  waiting_for_order: ['Awaiting order confirmation', 'ממתין לאישור הפקודה'],
  rejected: ['Rejected', 'נדחה'],
  same_minute: ['Entry already attempted this minute', 'כבר היה ניסיון כניסה בדקה זו'],
  feed_reset: ['Feed reset', 'הפיד אותחל מחדש'],
};

const israelTime = (seconds: number) => timestamp(new Date(seconds * 1000).toISOString());

export function RoiSignals({ data, language, expiry, receivedAt, disconnected }: {
  data: RoiState; language: Language; expiry: string; receivedAt: number; disconnected: boolean;
}) {
  const { t, side, lang } = learningText(language);
  const status = (key: string) => results[key]?.[lang] ?? t('Status unavailable', 'המצב אינו זמין');
  const contact = data.last_contact_at;
  const age = contact ? receivedAt - Date.parse(contact) : Infinity;
  const fresh = !disconnected && age >= -2000 && age <= 45000;
  const signals = [...data.recent].sort((a, b) => b.confirmed_at - a.confirmed_at);
  const latest = signals[0];
  return <section className="panel scan-status" aria-label="ROI NQ">
    <div className="scan-line">
      <span className={fresh ? '' : 'scan-error'}>
        <span className={'status-dot ' + (fresh ? 'is-green' : '')} />
        <strong>ROI NQ</strong>
        {disconnected ? t('Desk disconnected', 'אין חיבור למסוף')
          : !contact ? t('Waiting for NinjaTrader indicator', 'ממתין לחיבור האינדיקטור ב־NinjaTrader')
          : fresh ? t('Indicator connected', 'האינדיקטור מחובר')
          : t('Check the indicator connection', 'יש לבדוק את חיבור האינדיקטור')}
      </span>
      <span>{t('Bot contract', 'חוזה הבוט')} <bdi>NQ {expiry}</bdi></span>
      {contact && <span>{t('Last contact · Israel time', 'קשר אחרון · שעון ישראל')} <bdi dir="ltr">{timestamp(contact)}</bdi></span>}
    </div>
    {data.error && <div className="notice error" role="alert">{t(
      'Could not save the ROI NQ log. Verify Orders in TradingView.',
      'שמירת יומן ROI NQ נכשלה. בדוק את הפקודות ב־TradingView.')}</div>}
    <p>{t('The confirmed triangle sets the direction. Entry checks still apply. AI only explains the signal.',
      'המשולש המאושר קובע את הכיוון בכפוף לבדיקות הכניסה. המודל מסביר בלבד.')}</p>
    {!latest ? <p>{fresh ? t('Waiting for a confirmed triangle.', 'ממתין למשולש מאושר.')
      : t('No confirmed triangles received yet.', 'טרם התקבל משולש מאושר.')}</p> :
      <details className="scan-waits roi-signals">
        <summary>{t('Signal history', 'היסטוריית איתותים')} · <bdi>{signals.length}</bdi>
          {' · '}{t('Latest', 'אחרון')} <bdi dir="ltr">{israelTime(latest.confirmed_at)}</bdi>
          {latest.expiry !== expiry && <> · <bdi>NQ {latest.expiry}</bdi></>}
          {' · '}{side(latest.side)} · {status(latest.status)}</summary>
        <div className="table-scroll"><table>
          <thead><tr>
            <th>{t('Confirmation · Israel time', 'שעת אישור בישראל')}</th>
            <th>{t('Received · Israel time', 'שעת קבלה בישראל')}</th>
            <th>{t('Contract', 'חוזה')}</th><th>{t('Direction', 'כיוון')}</th>
            <th>{t('Level', 'רמה')}</th><th>{t('Execution status', 'מצב ביצוע')}</th>
            <th>{t('Explanation', 'הסבר')}</th>
          </tr></thead>
          <tbody>{signals.map((signal, index) => <tr key={index}>
            <td><bdi dir="ltr">{israelTime(signal.confirmed_at)}</bdi></td>
            <td><bdi dir="ltr">{signal.received_at ? timestamp(signal.received_at) : '—'}</bdi></td>
            <td><bdi>NQ {signal.expiry}</bdi></td>
            <td>{side(signal.side)}</td><td><bdi>{number(signal.level)}</bdi></td>
            <td>{status(signal.status)}</td><td dir="auto">{signal.explanation || '—'}</td>
          </tr>)}</tbody>
        </table></div>
      </details>}
  </section>;
}
