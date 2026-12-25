import { useState } from 'react';
import { ChartNoAxesCombined } from 'lucide-react';
import { learningText, Money, type Language } from './learningText';
import { DailyPerformance } from './DailyPerformance';
import type { PerformanceRow } from './performanceRows';

export interface HistoricalStudy {
  version: 1;
  start: string;
  end: string;
  entries: number;
  closed: number;
  unknown: number;
  known_model: number;
  reconciled: number;
  gross_usd: number;
  net_count: number;
  net_usd: number | null;
  fee_observed: number;
  coverage_15s: number;
  coverage_1m: number;
  coverage_5m: number;
  price_matches?: number;
  price_comparable?: number;
  clock_sensitive?: number;
  clock_comparable?: number;
  weaknesses?: {
    setup: string; side: 'BUY' | 'SELL'; model: string; trades: number; losses: number;
    gross_usd: number; confirmed_15s: number; covered_15s: number;
  }[];
  groups: Record<string, PerformanceRow[]>;
}

const dimensions = {
  day: ['Date in Israel', 'תאריך בישראל'],
  side: ['Direction', 'כיוון'],
  setup: ['Setup', 'סטאפ'],
  setup_side: ['Setup and direction', 'סטאפ וכיוון'],
  model: ['Decision model', 'מודל ההחלטה'],
  hour: ['Hour in Israel', 'שעה בישראל'],
  session: ['New York session', 'שלב המסחר בניו יורק'],
  confirmation: ['15s confirmation', 'אישור 15 שניות'],
  trend: ['5m direction', 'כיוון ב־5 דקות'],
};

const categories: Record<string, [string, string]> = {
  unknown: ['Unrecorded', 'לא תועד'],
  missing: ['Missing data', 'נתונים חסרים'],
  open: ['Open · 09:30–10:30', 'פתיחה · 09:30–10:30'],
  midday: ['Midday · 10:30–15:00', 'אמצע היום · 10:30–15:00'],
  close: ['Close · 15:00–16:00', 'סגירה · 15:00–16:00'],
  overnight: ['Outside regular hours', 'מחוץ לשעות הרגילות'],
  confirmed: ['Confirmed', 'עם אישור'],
  unconfirmed: ['Unconfirmed', 'ללא אישור'],
  aligned: ['With the move', 'עם כיוון התנועה'],
  opposed: ['Against the move', 'נגד כיוון התנועה'],
  flat: ['Unchanged', 'ללא שינוי'],
};

export function HistoricalLearning({ study, language, today, revision }: {
  study?: HistoricalStudy; language: Language; today: string; revision: string;
}) {
  const [selection, setSelection] = useState('day');
  const { lang, t, side, setup, model } = learningText(language);
  const options = Object.entries(dimensions).filter(([key]) => key === 'day' || study?.groups[key]?.length);
  const [dimension, title] = options.find(([key]) => key === selection) ?? options[0];
  const selector = options.length > 1 && <label>{t('Group by', 'הצג לפי')}
    <select value={dimension} onChange={e => setSelection(e.currentTarget.value)}>
      {options.map(([key, names]) => <option value={key} key={key}>{names[lang]}</option>)}
    </select>
  </label>;
  if (dimension === 'day' || !study) {
    return <DailyPerformance language={language} selector={selector} archive={study?.groups.day ?? []} reconciled={study?.reconciled}
      archiveEnd={study?.groups.day?.length ? study.end : ''} revision={revision} today={today} />;
  }
  const count = (key: string) => study.groups.confirmation?.find(row => row.key === key)?.entries ?? 0;
  function label(key: string) {
    if (dimension === 'setup') return setup(key);
    if (dimension === 'model' && key !== 'unknown') return model(key);
    if (dimension === 'side' || dimension === 'setup_side') {
      const [name, direction] = dimension === 'side' ? ['', key] : key.split('/');
      if (direction === 'BUY' || direction === 'SELL') {
        return name ? [setup(name), side(direction)].join(' · ') : side(direction);
      }
    }
    return categories[key]?.[lang] ?? key;
  }

  return <section className="panel historical-study">
    <div className="panel-heading">
      <h2><ChartNoAxesCombined size={17} />{t('Historical NQ trades', 'מחקר עסקאות עבר ב־NQ')}</h2>
      <span className="muted"><bdi dir="ltr">{study.start} – {study.end}</bdi> · {t('Israel time', 'שעון ישראל')}</span>
    </div>
    <dl className="brain-metrics">
      <div><dt>{t('Recorded entries', 'כניסות מתועדות')}</dt><dd>{study.entries}</dd>
        <small>{t('Known model', 'מודל ידוע')} · {study.known_model}</small></div>
      <div><dt>{t('Known outcomes', 'תוצאות סגירה ידועות')}</dt><dd>{study.closed}</dd>
        <small>{t('Missing outcome', 'ללא תוצאת סגירה')} · {study.unknown}</small></div>
      <div><dt>{t('Gross P&L', 'תוצאה לפני עמלות')}</dt><dd><Money amount={study.closed ? study.gross_usd : null} /></dd>
        <small>{t('All known outcomes', 'כל הסגירות הידועות')} · {study.closed}</small></div>
      <div><dt>{t('Estimated net · subset', 'נטו משוער · מדגם חלקי')}</dt><dd><Money amount={study.net_count ? study.net_usd : null} /></dd>
        <small>{t('Known quantity', 'כמות ידועה')} · <bdi dir="ltr">{study.net_count}/{study.closed}</bdi></small></div>
    </dl>
    <div className="brain-summary">
      {selector}
      <span>{t('For generating ideas only. These trades do not count toward forward validation.',
        'העסקאות משמשות להצעת רעיונות בלבד. הן אינן נספרות באימות על נתונים חדשים.')}</span>
    </div>
    {dimension && <div className="table-scroll">
      <table aria-label={title[lang]}>
        <thead><tr>
          <th>{title[lang]}</th><th>{t('Closed / entries', 'נסגרו מתוך כניסות')}</th>
          <th>{t('Wins', 'רווח')}</th><th>{t('Losses', 'הפסד')}</th><th>{t('Flat', 'איזון')}</th>
          <th>{t('Gross P&L', 'ברוטו')}</th><th>{t('Trades with net', 'סגירות עם נטו')}</th>
          <th>{t('Subset net', 'נטו חלקי')}</th>
        </tr></thead>
        <tbody>{study.groups[dimension].map(row => <tr key={row.key}>
          <th scope="row"><bdi>{label(row.key)}</bdi></th>
          <td><bdi dir="ltr">{row.closed}/{row.entries}</bdi></td>
          <td>{row.wins}</td><td>{row.losses}</td><td>{row.flat}</td>
          <td><Money amount={row.closed ? row.gross_usd : null} /></td><td>{row.net_count}</td>
          <td><Money amount={row.net_count ? row.net_usd : null} /></td>
        </tr>)}</tbody>
      </table>
    </div>}
    {!!study.weaknesses?.length && <details className="daily-section">
      <summary>{t('Groups with gross losses', 'קבוצות שהפסידו לפני עמלות')} · {study.weaknesses.length}
        <span>{t('At least 3 closed trades per group', 'לפחות 3 סגירות בכל קבוצה')}</span>
      </summary>
      <div className="table-scroll"><table>
        <thead><tr><th>{t('Setup', 'סטאפ')}</th><th>{t('Direction', 'כיוון')}</th>
          <th>{t('Model', 'מודל')}</th><th>{t('Losses / closed', 'הפסדים מתוך סגירות')}</th>
          <th>{t('Gross P&L', 'ברוטו')}</th><th>{t('15s confirmations / covered', 'אישורי 15 שניות מתוך עסקאות עם כיסוי')}</th>
        </tr></thead>
        <tbody>{study.weaknesses.map(w => <tr key={[w.setup, w.side, w.model].join('/')}>
          <th scope="row">{setup(w.setup)}</th><td>{side(w.side)}</td>
          <td><bdi>{w.model === 'unknown' ? categories.unknown[lang] : model(w.model)}</bdi></td>
          <td><bdi dir="ltr">{w.losses}/{w.trades}</bdi></td><td><Money amount={w.gross_usd} /></td>
          <td>{w.covered_15s ? <bdi dir="ltr">{w.confirmed_15s}/{w.covered_15s}</bdi> : '—'}</td>
        </tr>)}</tbody>
      </table></div>
    </details>}
    <details className="daily-section">
      <summary>{t('Tick coverage and fees', 'כיסוי הטיקים והעמלות')}
        <span>{t('15s confirmation', 'אישור 15 שניות')} · {count('confirmed')} {t('confirmed', 'עם אישור')} ·{' '}
          {count('unconfirmed')} {t('unconfirmed', 'ללא אישור')} · {count('missing')} {t('missing data', 'ללא נתונים')}</span>
      </summary>
      <p>{t('NinjaTrader tick reconstruction with the historical time adjustment', 'שחזור מטיקים של NinjaTrader עם תיקון השעון ההיסטורי')}
        {' · '}<bdi dir="ltr">15s {study.coverage_15s}/{study.entries}</bdi>
        {' · '}<bdi dir="ltr">1m {study.coverage_1m}/{study.entries}</bdi>
        {' · '}<bdi dir="ltr">5m {study.coverage_5m}/{study.entries}</bdi>.
        {study.price_comparable != null && study.price_comparable > 0 && study.price_matches != null && <>
          {' '}{t('Price matches among recorded input prices', 'התאמות מחיר מתוך מחירי הקלט שנשמרו')} ·{' '}
          <bdi dir="ltr">{study.price_matches}/{study.price_comparable}</bdi>.
        </>}
        {study.clock_comparable != null && study.clock_comparable > 0 && study.clock_sensitive != null && <>
          {' '}{t('Omitting the 3-second clock adjustment changes the 15s confirmation in',
            'ללא תיקון השעון של 3 שניות, תוצאת האישור ב־15 שניות משתנה ב־')}{' '}
          <bdi dir="ltr">{study.clock_sensitive}/{study.clock_comparable}</bdi> {t('comparable entries.', 'כניסות שניתן להשוות.')}
        </>}
        {' '}{t('The original stock snapshots are missing. This history cannot establish the impact of the stocks.',
          'נתוני המניות המקוריים ברגע ההחלטה חסרים. אי אפשר לקבוע מכאן איך המניות השפיעו על התוצאה.')}</p>
      <p>{t('Additional outcomes checked against execution records', 'סגירות נוספות שאומתו מול רשומות ביצוע')} · {study.reconciled}.
        {' '}{t('Wins and losses use gross P&L. The net column covers only trades with known quantities.',
          'ספירת הרווחים וההפסדים מבוססת על ברוטו. הנטו מחושב רק לסגירות עם כמות ידועה.')}{' '}
        {t('Recorded fees', 'עמלה מתועדת')} · {study.fee_observed}.{' '}
        {t('Estimated at $3.10 per round trip per contract', 'עמלה משוערת של 3.10 דולר לחוזה לסיבוב')} · {study.net_count - study.fee_observed}.</p>
    </details>
  </section>;
}
