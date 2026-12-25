import { Fragment, useEffect, useState, type ReactNode } from 'react';
import { CalendarDays } from 'lucide-react';
import { dailyRows, readJournal, type PerformanceRow } from './performanceRows';
import { learningText, Money, type Language } from './learningText';

type Props = {
  archive: PerformanceRow[];
  archiveEnd: string;
  today: string;
  revision: string;
  reconciled?: number;
  language: Language;
  selector: ReactNode;
};

export function DailyPerformance({ archive, archiveEnd, today, revision, language, selector, reconciled }: Props) {
  const { t } = learningText(language);
  const [journal, setJournal] = useState<PerformanceRow[] | null>(null);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    const controller = new AbortController();
    let retry: number;
    async function load() {
      try {
        const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(12000)]);
        const rows = await readJournal(archiveEnd, signal);
        if (!controller.signal.aborted) { setJournal(rows); setFailed(false); }
      } catch {
        if (controller.signal.aborted) return;
        setFailed(true);
        retry = window.setTimeout(load, 15000);
      }
    }
    void load();
    return () => { controller.abort(); window.clearTimeout(retry); };
  }, [archiveEnd, revision, today]);

  return <section className="panel historical-study daily-pnl" aria-labelledby="daily-pnl-title">
    <div className="panel-heading">
      <h2 id="daily-pnl-title"><CalendarDays size={17} />{t('Daily NQ profit and loss', 'רווח והפסד יומי ב־NQ')}</h2>
      {selector}
    </div>
    {failed && <p className="notice error" role="status">{journal
      ? t('Refresh failed. Showing the previous snapshot.', 'העדכון נכשל. מוצגים נתוני העדכון האחרון.')
      : t('Journal unavailable. Retrying automatically.', 'היומן אינו זמין. מנסה שוב אוטומטית.')}</p>}
    {!journal && !failed && <p className="brain-note" role="status">{t('Loading the journal…', 'טוען את יומן העסקאות…')}</p>}
    {journal && <PerformanceTable rows={dailyRows(archive, journal, today)} today={today} language={language} />}
    {journal && archiveEnd && <p className="brain-note">
      {t('Reconciled archive through', 'הארכיון כולל את התוצאות עד')} <bdi dir="ltr">{archiveEnd}</bdi>
      {!!reconciled && <> · {t('Additional closes verified against fills', 'סגירות נוספות שאומתו מול הביצועים')} · {reconciled}</>}
      {' · '}{t('Later dates come from the entry journal.', 'התאריכים הבאים מתעדכנים מיומן הכניסות.')}
    </p>}
  </section>;
}

function rate(day: PerformanceRow) {
  return day.closed ? (100 * day.wins / day.closed).toFixed(1) + '%' : '—';
}

export function DayBreakdown({ row, language }: { row: PerformanceRow; language: Language }) {
  const { t } = learningText(language);
  const detail = row.detail;
  if (!detail) return null;
  return <div className="day-breakdown">
    <div>{row.wins} {t('wins', 'עסקאות ברווח')} · <Money amount={detail.winsCents / 100} />
      {' · '}{t('Average win', 'רווח ממוצע')} <Money amount={row.wins ? detail.winsCents / 100 / row.wins : null} /></div>
    <div>{row.losses} {t('losses', 'עסקאות בהפסד')} · <Money amount={detail.lossesCents / 100} />
      {' · '}{t('Average loss', 'הפסד ממוצע')} <Money amount={row.losses ? detail.lossesCents / 100 / row.losses : null} /></div>
    <div>{t('Before fees by trade size', 'לפני עמלות לפי כמות חוזים')}</div>
    {Object.entries(detail.sizes).map(([size, group]) => <div key={size}>
      {size === 'unknown' ? t('Unknown size', 'כמות לא ידועה') : size === '1' ? t('1 contract', 'חוזה אחד')
        : <>{size} {t('contracts', 'חוזים')}</>} · {group.count} {t('trades', 'עסקאות')} · <Money amount={group.cents / 100} />
    </div>)}
    {row.net_count > 0 && <div>{t('Estimated fees', 'עמלות משוערות')} <Money amount={-detail.feesCents / 100} />
      {' · '}{t('Estimated net', 'נטו משוער')} <Money amount={row.net_usd} />
      {row.net_count < row.closed && <> · {t('Only trades with known size', 'רק עסקאות בכמות ידועה')} · {row.net_count}</>}</div>}
    {row.entries > row.closed && <div>{t('Excluded for missing results', 'כניסות ללא תוצאה שלא נכללו בחישוב')} · {row.entries - row.closed}</div>}
  </div>;
}

export function PerformanceTable({ rows, today, language }: {
  rows: PerformanceRow[]; today: string; language: Language;
}) {
  const { t } = learningText(language);
  const current = rows.find(row => row.key === today)!;
  const [expanded, setExpanded] = useState<string | null>(null);
  const previous = rows.find(row => row.key < today && row.entries);
  const closed = rows.reduce((n, row) => n + row.closed, 0);
  const entries = rows.reduce((n, row) => n + row.entries, 0);
  const cents = rows.reduce((n, row) => n + Math.round(row.gross_usd * 100), 0);
  const days = rows.filter(row => row.entries > 0).length;
  return <>
    <dl className="brain-metrics">
      <div><dt>{t('Today before fees', 'היום לפני עמלות')}</dt>
        <dd><Money amount={current.closed ? current.gross_usd : null} /></dd>
        <small>{!current.entries ? t('No recorded entries', 'אין כניסות ביומן')
          : <>{t('Closed with results', 'סגירות עם תוצאה')} · {current.closed}</>}</small></div>
      <div><dt>{t('Previous trading day before fees', 'יום המסחר הקודם לפני עמלות')}</dt>
        <dd><Money amount={previous?.closed ? previous.gross_usd : null} /></dd>
        <small><bdi dir="ltr">{previous?.key ?? '—'}</bdi></small></div>
      <div><dt>{t('Total before fees', 'סה״כ לפני עמלות')}</dt>
        <dd><Money amount={closed ? cents / 100 : null} /></dd>
        <small>{t('Days with entries', 'ימים עם כניסות')} · {days}</small></div>
      <div><dt>{t('Known results / entries', 'תוצאות ידועות מתוך כניסות')}</dt>
        <dd><bdi dir="ltr">{closed}/{entries}</bdi></dd>
        <small>{t('Missing results', 'ללא תוצאה')} · {entries - closed}</small></div>
    </dl>
    <div className="table-scroll" tabIndex={0} role="region" aria-label={t('Daily results', 'תוצאות לפי תאריך')}>
      <table aria-labelledby="daily-pnl-title">
        <thead><tr>
          <th>{t('Israel date', 'תאריך בישראל')}</th><th>{t('Before fees', 'לפני עמלות')}</th>
          <th>{t('Estimated net', 'נטו משוער')}</th><th>{t('Closed / entries', 'נסגרו מתוך כניסות')}</th>
          <th>{t('Wins', 'רווח')}</th><th>{t('Losses', 'הפסד')}</th><th>{t('Flat', 'איזון')}</th>
          <th>{t('Win rate', 'הצלחה')}</th>
        </tr></thead>
        <tbody>{rows.map(row => <Fragment key={row.key}><tr>
          <th scope="row"><bdi dir="ltr">{row.key}</bdi>
            {row.detail && <button type="button" aria-expanded={expanded === row.key}
              aria-label={t('Breakdown for ', 'פירוט ליום ') + row.key}
              onClick={() => setExpanded(expanded === row.key ? null : row.key)}>
              {expanded === row.key ? t('Hide', 'הסתר') : t('Details', 'פירוט')}</button>}
            {row.key === today && <small>{t('Today', 'היום')}</small>}</th>
          <td><Money amount={row.closed ? row.gross_usd : null} /></td>
          <td><Money amount={row.net_usd} />
            {row.net_count < row.closed && <small>{row.net_count
              ? <>{t('Partial', 'חלקי')} · <bdi dir="ltr">{row.net_count}/{row.closed}</bdi></>
              : t('Quantity missing', 'חסרה כמות')}</small>}</td>
          <td><bdi dir="ltr">{row.closed}/{row.entries}</bdi></td>
          <td>{row.wins}</td><td>{row.losses}</td><td>{row.flat}</td><td><bdi dir="ltr">{rate(row)}</bdi></td>
        </tr>
          {expanded === row.key && row.detail && <tr><td colSpan={8}>
            <DayBreakdown row={row} language={language} />
          </td></tr>}
        </Fragment>)}</tbody>
      </table>
    </div>
    <p className="brain-note">{t('Recorded NQ trades by decision date in Israel. Only known results count. Win rate is based on P&L before fees.',
      'עסקאות NQ מהיומן לפי תאריך ההחלטה בישראל. הסכומים ואחוז ההצלחה מבוססים על סגירות עם תוצאה ידועה. הצלחה נמדדת לפני עמלות.')}{' '}
      {t('Net uses recorded fees or an estimate of $3.10 per contract round trip. Partial net covers only the indicated trades.',
        'הנטו מחושב לפי עמלה מתועדת או אומדן של 3.10 דולר לחוזה לסיבוב. נטו חלקי כולל רק את העסקאות שמספרן מצוין.')}</p>
  </>;
}
