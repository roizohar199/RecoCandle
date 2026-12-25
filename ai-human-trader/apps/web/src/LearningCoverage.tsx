import { learningText, Money, timestamp, type Language, type Side } from './learningText';

export interface Coverage {
  day: string;
  closed: number;
  matched: number;
  comparable: number;
  invalid: number;
  pending: number;
  unmatched: number;
  reasons: Record<string, number>;
  last_invalid_at: string | null;
  comparable_since_invalid?: number;
  gross_usd: number;
  execution_venues?: Record<string, { trades: number; gross_usd: number }>;
  weaknesses?: { setup: string; side: Side; model: string; trades: number; losses: number; gross_usd: number }[];
}

const exclusions: Record<string, [string, string]> = {
  feed_gap: ['Gap in quotes', 'פער ברצף הציטוטים'],
  feed_timeout: ['Quote timeout', 'הציטוט הבא לא הגיע בזמן'],
  entry_timeout: ['No timely entry quote', 'ציטוט הכניסה לא הגיע בזמן'],
  restart: ['Restart', 'הפעלה מחדש'],
  shutdown: ['Shutdown', 'כיבוי'],
  out_of_order: ['Out-of-order quotes', 'ציטוטים מחוץ לסדר'],
  invalid_quote: ['Invalid quote', 'ציטוט לא תקין'],
  invalid_exit_quote: ['Invalid exit quote', 'ציטוט יציאה לא תקין'],
};

export function exclusionReason(code: string, language: Language) {
  return exclusions[code]?.[language === 'he' ? 1 : 0] ?? code;
}

export function LearningCoverage({ data, language }: { data: Coverage; language: Language }) {
  const { t, setup, side, model } = learningText(language);
  const finding = data.weaknesses?.[0];
  if (!data.closed) return <p className="brain-note">{t('No closed NQ trades with a recorded result for this date.',
    'אין עדיין עסקאות NQ סגורות עם תוצאה ביומן לתאריך הזה.')}</p>;
  return <>
    <div className="brain-summary">
      <strong>{t('Journal before fees', 'יומן לפני עמלות')} <Money amount={data.gross_usd} /></strong>
      <span>{t('Closed NQ trades with a valid 30/30 simulation', 'עסקאות NQ סגורות עם סימולציית 30/30 תקינה')}{' '}
        <bdi dir="ltr">{data.comparable}/{data.closed}</bdi></span>
      {data.invalid > 0 && <span>{t('Excluded simulations', 'סימולציות שנפסלו')} · {data.invalid}</span>}
      {data.pending > 0 && <span>{t('Pending', 'ממתינות לתוצאה')} · {data.pending}</span>}
      {data.unmatched > 0 && <span>{t('Unlinked trades', 'עסקאות ללא קישור להחלטה')} · {data.unmatched}</span>}
    </div>
    {Object.entries(data.execution_venues ?? {}).some(([venue]) => venue !== 'unrecorded') &&
      <div className="brain-summary">{Object.entries(data.execution_venues ?? {}).map(([venue, stats]) =>
        <span key={venue}>{venue === 'ninjatrader' ? 'NinjaTrader' : venue === 'tradingview' ? 'TradingView' :
          t('Venue unrecorded', 'פלטפורמה לא תועדה')} · <bdi>{stats.trades}</bdi> · <Money amount={stats.gross_usd} /></span>)}</div>}
    {data.invalid > 0 && <div className="brain-note">
      <strong>{t('Journal results are kept even when a simulation is excluded.',
        'תוצאות העסקאות נשמרות ביומן גם כשהסימולציה נפסלת.')}</strong>
      <p>{Object.entries(data.reasons).map(([code, count]) =>
        `${exclusionReason(code, language)} (${count})`).join(' · ')}</p>
      {data.last_invalid_at && <p>{t('Last excluded decision · Israel time', 'מועד ההחלטה האחרונה שמדידתה נפסלה · שעון ישראל')}{' '}
        <bdi dir="ltr">{timestamp(data.last_invalid_at)}</bdi>
        {data.comparable_since_invalid != null && <> · {t('Valid simulations since then', 'סימולציות תקינות מאז')} {data.comparable_since_invalid}</>}
      </p>}
    </div>}
    {finding && <div className="daily-section">
      <div className="daily-finding">
        <strong>{t('Journal result to review', 'תוצאה שכדאי לבדוק ביומן')}</strong>
        <span>{setup(finding.setup)} · {side(finding.side)} · <bdi>{model(finding.model)}</bdi></span>
        <span>{t('Losses', 'הפסדים')} <bdi dir="ltr">{finding.losses}/{finding.trades}</bdi></span>
        <span>{t('Before fees', 'לפני עמלות')} <Money amount={finding.gross_usd} /></span>
      </div>
      <small>{t('This finding alone does not change trading rules.', 'הממצא לבדו אינו משנה את כללי המסחר.')}</small>
    </div>}
  </>;
}
